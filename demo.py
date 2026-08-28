"""
End-to-end demo: verification-first decision-support agent (catalysis domain).

Code supplement for the paper "From Evidence to Intervention: Verification-First
Agents for Scientific Hypothesis Generation" (NeurIPS 2026 Workshops).

The paper studies verification-first workflows in MPCVD single-crystal diamond
growth. This demo applies the same architecture to heterogeneous catalysis,
demonstrating cross-domain portability.

Pipeline:
    plan -> retrieve DB-first -> synthesize with extended thinking
    -> verify proposition-level -> retry loop -> terminal safe synthesis

Usage:
    python demo.py                          # runs the default example query
    python demo.py "your question here"     # runs a custom query

Requires: ANTHROPIC_API_KEY set in environment (or .env file).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Ensure supplement root is on the path when run directly.
sys.path.insert(0, str(Path(__file__).parent))

# Ensure UTF-8 output across all platforms/terminals.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv()

from anthropic import Anthropic

from agent.state import AgentState, UserQuery
from agent.request_plan import RequestPlan, KnowledgeSource, RequestStatus
from agent.schemas import (
    ClaimAction,
    ClaimAssessment,
    ClaimVerificationStatus,
    ConfidenceLabel,
    EvidencePacket,
    EvidenceParcel,
    FinalAnswer,
    LLMPropositionCheck,
    ScopedAbstention,
    SynthesisOutput,
    VerificationResult,
    WorkflowOutcome,
    extract_claim_units,
    build_llm_check_payload,
    validate_citations,
)
from agent.verifier_terminal import build_terminal_synthesis
from infrastructure.mock_database import query as db_query
from infrastructure.lancedb_retrieval import retrieve

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_PROMPT_DIR = Path(__file__).resolve().parent / "agent" / "prompts"

# Model selection (defaults align with Anthropic release aliases)
_SYNTH_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")
_VERIFIER_MODEL = os.environ.get("VERIFIER_MODEL", "claude-haiku-4-5-20251001")

# Evidence limits
MAX_DB_RESULTS = int(os.environ.get("MAX_DB_RESULTS", "15"))
MAX_LIT_RESULTS = int(os.environ.get("MAX_LIT_RESULTS", "8"))

# Retry budget (paper uses a single feedback-guided revision)
MAX_RETRIES = 1

# Claim batching (paper batches claims in pairs for verification)
VERIFY_BATCH_SIZE = 2


# ---------------------------------------------------------------------------
# JSON parsing helper
# ---------------------------------------------------------------------------

def _strip_markdown_fences(raw: str) -> str:
    """Remove optional markdown code fences from LLM output."""
    raw = raw.strip()
    if raw.startswith("```"):
        raw = "\n".join(raw.split("\n")[1:])
    if raw.endswith("```"):
        raw = raw.rsplit("```", 1)[0]
    return raw.strip()


def _parse_json(raw: str, *, context: str = "LLM output") -> dict:
    """Parse JSON from LLM output with fence stripping, bracket extraction, and error handling."""
    cleaned = _strip_markdown_fences(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Fallback: extract the outermost JSON object {...}
        start_obj = cleaned.find("{")
        end_obj = cleaned.rfind("}")
        if start_obj != -1 and end_obj > start_obj:
            try:
                return json.loads(cleaned[start_obj:end_obj + 1])
            except json.JSONDecodeError:
                pass
        start_arr = cleaned.find("[")
        end_arr = cleaned.rfind("]")
        if start_arr != -1 and end_arr > start_arr:
            try:
                return json.loads(cleaned[start_arr:end_arr + 1])
            except json.JSONDecodeError:
                pass
        print(f"  [warn] Failed to parse JSON from {context}")
        raise


# ---------------------------------------------------------------------------
# 1. Request planner
# ---------------------------------------------------------------------------

def _plan_request(client: Anthropic, state: AgentState) -> AgentState:
    """Call Claude to produce a structured request plan.

    Maps the user query to task types (lookup, summarise, compare,
    generate_hypothesis) and knowledge sources (structured_data,
    internal_documents, external_literature).
    """
    system_prompt = (_PROMPT_DIR / "plan_request.md").read_text(encoding="utf-8")

    response = client.messages.create(
        model=_SYNTH_MODEL,
        max_tokens=512,
        system=system_prompt,
        messages=[{"role": "user", "content": state.query.raw_text}],
    )
    raw = response.content[0].text.strip()
    plan_data = _parse_json(raw, context="request planner")
    plan = RequestPlan.model_validate(plan_data)

    print(f"  [plan] status={plan.status}  tasks={[t.value for t in plan.tasks]}")
    print(f"         sources={[s.value for s in plan.knowledge_sources]}")
    if plan.structured_data_question:
        print(f"         db_question='{plan.structured_data_question}'")

    return state.model_copy(update={"request_plan": plan})


# ---------------------------------------------------------------------------
# 2. Evidence retrieval (DB-first, then literature grounded by DB results)
# ---------------------------------------------------------------------------

def _extract_db_anchors(db_evidence: dict) -> list[str]:
    """Extract key entity identifiers from database results for query grounding.

    When both structured data and literature are requested, DB retrieval
    executes first so returned entities ground the literature search query.
    """
    anchors: list[str] = []
    for row in db_evidence.get("evidence_rows", []):
        cid = row.get("catalyst_id")
        if cid and cid not in anchors:
            anchors.append(cid)
        for key in ("catalyst_name", "support", "active_metal", "reaction"):
            val = row.get(key)
            if val and str(val) not in anchors:
                anchors.append(str(val))
    return anchors[:10]


def _retrieve_evidence(state: AgentState) -> AgentState:
    """Route to database mock and/or document retrieval based on the plan.

    Implements DB-first retrieval: structured data is queried first and
    extracted entity anchors augment subsequent literature search queries.
    """
    plan = state.request_plan
    if plan is None or plan.status != RequestStatus.READY:
        return state

    sources = set(plan.knowledge_sources)
    db_evidence: dict = {}
    doc_evidence: dict = {}
    db_anchors: list[str] = []

    # --- Phase 1: Structured data (always first) ---
    if KnowledgeSource.STRUCTURED_DATA in sources:
        q = plan.structured_data_question or state.query.raw_text
        print(f"  [db] querying structured data: '{q}'")
        db_evidence = db_query(q)
        n = db_evidence.get("rows_returned", 0)
        print(f"       -> {n} rows returned")
        db_anchors = _extract_db_anchors(db_evidence)
        if db_anchors:
            print(f"       -> anchors for lit grounding: {db_anchors[:5]}")

    # --- Phase 2: Literature (grounded by DB results when available) ---
    def _grounded_query(base_query: str) -> str:
        """Augment the literature query with DB-derived entity anchors."""
        if not db_anchors:
            return base_query
        anchor_str = ", ".join(db_anchors[:5])
        return f"{base_query} (context: {anchor_str})"

    if KnowledgeSource.EXTERNAL_LITERATURE in sources:
        lit_query = _grounded_query(state.query.raw_text)
        print("  [lit] retrieving external literature")
        chunks = retrieve(lit_query, scope="external", limit=5)
        doc_evidence["external"] = {"chunks": chunks, "source": "external_literature"}
        print(f"       -> {len(chunks)} chunks retrieved")

    if KnowledgeSource.INTERNAL_DOCUMENTS in sources:
        lit_query = _grounded_query(state.query.raw_text)
        print("  [lit] retrieving internal documents")
        chunks = retrieve(lit_query, scope="internal", limit=3)
        doc_evidence["internal"] = {"chunks": chunks, "source": "internal_documents"}
        print(f"       -> {len(chunks)} chunks retrieved")

    return state.model_copy(update={
        "database_evidence": db_evidence,
        "document_evidence": doc_evidence,
    })


# ---------------------------------------------------------------------------
# 3. Evidence packet construction
# ---------------------------------------------------------------------------

def _build_evidence_packet(state: AgentState) -> EvidencePacket:
    """Convert raw retrieval results into a validated EvidencePacket.

    Uses typed evidence ID prefixes:
      - EV-S-NNN : structured data (database rows)
      - EV-D-NNN : internal documents
      - EV-L-NNN : external literature

    Returns an EvidencePacket carrying a SHA-256 provenance hash.
    """
    parcels: list[EvidenceParcel] = []
    ev_counter = {"D": 0, "S": 0, "L": 0}

    def _next_id(prefix: str) -> str:
        ev_counter[prefix] += 1
        return f"EV-{prefix}-{ev_counter[prefix]:03d}"

    # Database rows -> EV-S-NNN parcels.
    db = state.database_evidence
    if db.get("evidence_rows"):
        for row in db["evidence_rows"][:MAX_DB_RESULTS]:
            eid = _next_id("S")
            summary_parts = [
                f"{k}={v}" for k, v in row.items() if v is not None
            ]
            parcels.append(EvidenceParcel(
                evidence_id=eid,
                source_type="structured",
                title=f"Database record: {row.get('catalyst_id', 'unknown')}",
                text="; ".join(summary_parts),
                citation=f"Catalyst database, record {row.get('catalyst_id', '?')}",
                limitations=db.get("limitations", []),
            ))

    # Document chunks -> EV-D-NNN (internal) or EV-L-NNN (external literature).
    for scope_key, scope_data in state.document_evidence.items():
        prefix = "L" if scope_key == "external" else "D"
        for chunk in scope_data.get("chunks", [])[:MAX_LIT_RESULTS]:
            eid = _next_id(prefix)
            parcels.append(EvidenceParcel(
                evidence_id=eid,
                source_type="document",
                title=chunk.get("title", ""),
                text=chunk.get("text", ""),
                citation=chunk.get("citation", ""),
                limitations=[],
            ))

    packet = EvidencePacket(
        schema_version="1.0",
        question=state.query.raw_text,
        parcels=parcels,
        database_completeness=db.get("database_completeness", {}),
    )
    return packet


# ---------------------------------------------------------------------------
# 4. Synthesis (with extended thinking)
# ---------------------------------------------------------------------------

def _synthesize(
    client: Anthropic,
    state: AgentState,
    packet: EvidencePacket,
    *,
    revision_feedback: str | None = None,
) -> AgentState:
    """Call Claude to synthesize a cited answer from the evidence packet.

    Uses extended thinking for complex multi-source reasoning. On retry,
    prepends the verifier's feedback as targeted revision instructions.
    """
    system_prompt = (_PROMPT_DIR / "synthesize_answer.md").read_text(encoding="utf-8")

    if packet.is_empty():
        synthesis = SynthesisOutput(
            answer="No evidence was retrieved for this query.",
            citations=[],
            confidence=ConfidenceLabel.NOT_ASSESSABLE,
            confidence_basis=["No retrieval results."],
            contradictions_noted=[],
            abstention=ScopedAbstention(cannot_conclude=["Any factual claim."]),
        )
        fa = FinalAnswer(synthesis=synthesis)
        return state.model_copy(update={"final_answer": fa})

    user_content = json.dumps({
        "question": state.query.raw_text,
        "evidence": [p.model_dump(mode="json") for p in packet.parcels],
    })

    if revision_feedback:
        user_content = (
            f"REVISION INSTRUCTIONS (from the verifier -- fix these issues):\n"
            f"{revision_feedback}\n\n"
            f"Original request:\n{user_content}"
        )

    try:
        response = client.messages.create(
            model=_SYNTH_MODEL,
            max_tokens=16000,
            thinking={
                "type": "enabled",
                "budget_tokens": 8000,
            },
            system=[{"type": "text", "text": system_prompt}],
            messages=[{"role": "user", "content": user_content}],
        )
    except Exception as exc:
        print(f"  [synth] Extended thinking unavailable ({exc}), running standard generation")
        response = client.messages.create(
            model=_SYNTH_MODEL,
            max_tokens=2048,
            system=system_prompt,
            messages=[{"role": "user", "content": user_content}],
        )

    raw = ""
    for block in response.content:
        if block.type == "text":
            raw = block.text.strip()
            break

    synthesis_data = _parse_json(raw, context="synthesiser")
    synthesis = SynthesisOutput.model_validate(synthesis_data)
    fa = FinalAnswer(synthesis=synthesis)

    citation_check = validate_citations(synthesis, packet)
    print(f"  [synth] confidence={synthesis.confidence}  citations={synthesis.citations}")
    if not citation_check["valid"]:
        print(f"  [synth] citation issues: {citation_check}")

    return state.model_copy(update={
        "final_answer": fa,
    })


# ---------------------------------------------------------------------------
# 5. Claim-level verification (sentence granularity, batched)
# ---------------------------------------------------------------------------

def _build_revision_feedback(assessments: list[ClaimAssessment]) -> str:
    """Build feedback string from flagged claims for the retry loop."""
    lines: list[str] = []
    for assessment in assessments:
        if assessment.status in (
            ClaimVerificationStatus.UNSUPPORTED,
            ClaimVerificationStatus.CONTRADICTED,
        ):
            lines.append(
                f"- Claim {assessment.claim_id} ({assessment.status.value}): "
                f'"{assessment.claim_text}"'
            )
            for prop in assessment.propositions:
                if prop.status != ClaimVerificationStatus.SUPPORTED:
                    lines.append(
                        f"    * Proposition ({prop.status.value}): {prop.proposition}"
                    )
    if not lines:
        return ""
    return (
        "The following claims were flagged by the verifier. "
        "Please revise or remove them, citing only evidence that supports "
        "each proposition:\n" + "\n".join(lines)
    )


def _verify(client: Anthropic, state: AgentState, packet: EvidencePacket) -> AgentState:
    """Run the claim-level verifier with sentence-granularity extraction.

    1. Extract atomic claims (sentences) from the synthesis answer
    2. Pair each claim with its cited evidence
    3. Batch claims in pairs and send to the verifier LLM
    4. Aggregate proposition-level verdicts into claim assessments
    """
    if state.final_answer is None:
        return state

    system_prompt = (_PROMPT_DIR / "verifier_prompt.md").read_text(encoding="utf-8")
    synthesis = state.final_answer.synthesis

    # Step 1: Extract atomic claim units (one per sentence)
    claim_units = extract_claim_units(synthesis)
    claim_units_by_id = {u.claim_id: u for u in claim_units}

    if not claim_units:
        result = VerificationResult(
            status=WorkflowOutcome.PASSED,
            action=ClaimAction.ALLOW,
            claims_checked=0,
            claims_llm_checked=0,
        )
        return state.model_copy(update={
            "final_answer": state.final_answer.model_copy(update={"verification": result})
        })

    # Step 2: Build per-claim payloads with cited evidence
    payload = build_llm_check_payload(claim_units, packet)
    if not payload:
        result = VerificationResult(
            status=WorkflowOutcome.PASSED,
            action=ClaimAction.ALLOW,
            claims_checked=len(claim_units),
            claims_llm_checked=0,
        )
        return state.model_copy(update={
            "final_answer": state.final_answer.model_copy(update={"verification": result})
        })

    print(f"  [verify] {len(claim_units)} claims extracted, {len(payload)} with evidence")

    # Step 3: Batch claims in pairs and verify
    all_checks: list[dict] = []
    for batch_start in range(0, len(payload), VERIFY_BATCH_SIZE):
        batch = payload[batch_start:batch_start + VERIFY_BATCH_SIZE]
        try:
            response = client.messages.create(
                model=_VERIFIER_MODEL,
                max_tokens=2048,
                system=system_prompt,
                messages=[{"role": "user", "content": json.dumps(batch)}],
            )
            raw = response.content[0].text.strip()
            parsed = _parse_json(raw, context="verifier")
            batch_checks = parsed.get("checks", [])
            all_checks.extend(batch_checks)
        except Exception as exc:
            print(f"  [verify] batch parse error: {exc}")
            for item in batch:
                all_checks.append({
                    "claim_id": item["claim_id"],
                    "propositions": [{
                        "proposition": item["claim_text"],
                        "status": "unsupported",
                        "evidence_ids": [],
                    }],
                })

    # Step 4: Aggregate into ClaimAssessments
    assessments: list[ClaimAssessment] = []
    for check in all_checks:
        cid = check.get("claim_id", "?")
        # Lookup original claim text from extracted units
        original_text = (
            claim_units_by_id[cid].claim_text
            if cid in claim_units_by_id
            else check.get("claim_text", "")
        )

        props = check.get("propositions", [])
        parsed_props: list[LLMPropositionCheck] = []
        for p in props:
            try:
                parsed_props.append(LLMPropositionCheck.model_validate(p))
            except Exception:
                parsed_props.append(LLMPropositionCheck(
                    proposition=p.get("proposition", ""),
                    status=ClaimVerificationStatus.UNSUPPORTED,
                    evidence_ids=[],
                ))

        statuses = [p.status for p in parsed_props]
        if ClaimVerificationStatus.CONTRADICTED in statuses:
            claim_status = ClaimVerificationStatus.CONTRADICTED
        elif ClaimVerificationStatus.UNSUPPORTED in statuses:
            claim_status = ClaimVerificationStatus.UNSUPPORTED
        else:
            claim_status = ClaimVerificationStatus.SUPPORTED

        all_eids = list(dict.fromkeys(
            eid for p in parsed_props for eid in p.evidence_ids
        ))
        assessments.append(ClaimAssessment(
            claim_id=cid,
            claim_text=original_text,
            status=claim_status,
            evidence_ids=all_eids,
            propositions=parsed_props,
        ))

    # Determine overall outcome
    any_blocked = any(
        a.status in (ClaimVerificationStatus.UNSUPPORTED, ClaimVerificationStatus.CONTRADICTED)
        for a in assessments
    )

    if any_blocked:
        if state.synthesis_retry_count == 0:
            outcome = WorkflowOutcome.RETRY_TRIGGERED
        else:
            outcome = WorkflowOutcome.PARTIAL_AFTER_RETRY
        action = ClaimAction.INTERVENE
    else:
        if state.synthesis_retry_count > 0:
            outcome = WorkflowOutcome.PASSED_AFTER_RETRY
        else:
            outcome = WorkflowOutcome.PASSED
        action = ClaimAction.ALLOW

    result = VerificationResult(
        status=outcome,
        action=action,
        claims_checked=len(claim_units),
        claims_llm_checked=len(payload),
        assessments=assessments,
        retry_used=state.synthesis_retry_count > 0,
    )

    print(f"  [verify] outcome={outcome.value}  action={action.value}")
    print(f"           supported={sum(1 for a in assessments if a.status == ClaimVerificationStatus.SUPPORTED)}"
          f"  flagged={sum(1 for a in assessments if a.status != ClaimVerificationStatus.SUPPORTED)}")

    return state.model_copy(update={
        "final_answer": state.final_answer.model_copy(update={
            "verification": result,
            "citation_check": validate_citations(synthesis, packet),
        })
    })


# ---------------------------------------------------------------------------
# Main pipeline (with retry loop and terminal safe synthesis)
# ---------------------------------------------------------------------------

def run(question: str) -> None:
    """Execute the full verification-first RAG pipeline.

    Pipeline stages:
      1. Plan request (intent classification + routing)
      2. Retrieve evidence (DB-first, then grounded literature)
      3. Synthesize -> Verify loop (with one retry on failure)
      4. Terminal safe synthesis (graded abstention on persistent failure)
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        sys.exit("ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add your key.")

    client = Anthropic(api_key=api_key)
    state = AgentState(query=UserQuery(raw_text=question))

    print(f"\nQuery: {question}\n")

    # --- Stage 1: Plan ---
    print("[1/4] Planning request...")
    state = _plan_request(client, state)

    plan = state.request_plan
    if plan and plan.status != RequestStatus.READY:
        print(f"\nRequest not ready: {plan.status} -- {plan.reasons}")
        return

    # --- Stage 2: Retrieve ---
    print("\n[2/4] Retrieving evidence (DB-first)...")
    state = _retrieve_evidence(state)

    packet = _build_evidence_packet(state)
    print(f"  [packet] {len(packet.parcels)} parcels  hash={packet.packet_hash[:16]}...")
    state = state.model_copy(update={
        "evidence_packet": packet.model_dump(mode="json"),
    })

    # --- Stage 3+4: Synthesize -> Verify loop ---
    revision_feedback: str | None = None

    for attempt in range(MAX_RETRIES + 1):
        attempt_label = f"(attempt {attempt + 1}/{MAX_RETRIES + 1})"

        print(f"\n[3/4] Synthesising answer {attempt_label}...")
        state = _synthesize(client, state, packet, revision_feedback=revision_feedback)

        if state.final_answer is None:
            print("\nNo answer produced.")
            return

        print(f"\n[4/4] Verifying claims {attempt_label}...")
        state = _verify(client, state, packet)

        verification = state.final_answer.verification
        if verification is None:
            break

        if verification.status in (WorkflowOutcome.PASSED, WorkflowOutcome.PASSED_AFTER_RETRY):
            break

        if verification.status == WorkflowOutcome.RETRY_TRIGGERED and attempt < MAX_RETRIES:
            revision_feedback = _build_revision_feedback(verification.assessments)
            print("\n  [retry] Verifier flagged claims -- retrying synthesis with feedback")
            state = state.model_copy(update={"synthesis_retry_count": attempt + 1})
            continue

        break

    # --- Terminal safe synthesis (graded abstention) ---
    fa = state.final_answer
    if fa and fa.verification and fa.verification.status == WorkflowOutcome.PARTIAL_AFTER_RETRY:
        print("\n[terminal] Applying graded abstention -- keeping only supported claims...")
        terminal_synthesis = build_terminal_synthesis(
            fa.verification.assessments,
            fa.synthesis,
        )
        fa = fa.model_copy(update={"synthesis": terminal_synthesis})
        state = state.model_copy(update={"final_answer": fa})

    # --- Output ---
    if fa is None:
        print("\nNo answer produced.")
        return

    print("\n" + "=" * 70)
    print("ANSWER")
    print("=" * 70)
    print(fa.synthesis.answer)
    print(f"\nConfidence : {fa.synthesis.confidence}")
    print(f"Citations  : {', '.join(fa.synthesis.citations) or 'none'}")
    if fa.verification:
        print(f"Verification: {fa.verification.status.value}")
        if fa.verification.assessments:
            supported = sum(
                1 for a in fa.verification.assessments
                if a.status == ClaimVerificationStatus.SUPPORTED
            )
            total = len(fa.verification.assessments)
            print(f"Claims     : {supported}/{total} supported")
        if fa.verification.retry_used:
            print("Retry      : yes")
    print(f"Packet hash: {packet.packet_hash[:16]}...")
    if fa.synthesis.abstention:
        print(f"Abstention : {fa.synthesis.abstention.cannot_conclude}")
    print("=" * 70)


if __name__ == "__main__":
    default_question = (
        "Compare CER-001 and CER-003 on activity and stability, "
        "and use literature to explain the effect of La promotion."
    )
    q = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else default_question
    run(q)
