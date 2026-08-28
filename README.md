# From Evidence to Intervention — Code Supplement

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.10+](https://img.shields.io/badge/Python-3.10%2B-brightgreen.svg)](requirements.txt)
[![Code style: standard](https://img.shields.io/badge/code%20style-pep8-green.svg)](https://pep8.org/)

This repository is the official **code supplement** for the paper:

> **From Evidence to Intervention: Verification-First Agents for Scientific Hypothesis Generation**
> Anonymous Authors · NeurIPS 2026 Workshops

The paper studies verification-first workflows in **microwave plasma chemical vapor deposition (MPCVD) single-crystal diamond growth**. This supplement demonstrates the same architecture in a **different scientific domain** — rare-earth and transition-metal **heterogeneous catalysis** — to illustrate cross-domain portability.

The catalysis domain serves as a held-out testbed: it mirrors the low-data, multi-lane structure of experimental physical sciences (structured experimental records + unstructured peer-reviewed literature) while demonstrating that the verification framework transfers across distinct schemas, vocabularies, and physical parameters. No production data, proprietary recipes, or cloud infrastructure is required.

---

## What This Supplement Demonstrates

The paper's production system operates on industrial MPCVD diamond growth records in a cloud environment. That infrastructure and data cannot be released. This supplement provides **standalone proxies** that preserve every architectural decision while substituting open synthetic data and lightweight local tooling:

| Production System | Supplement Proxy |
| :--- | :--- |
| MPCVD diamond growth domain | Heterogeneous catalysis domain |
| Industrial BigQuery database | In-memory SQLite over 30 synthetic catalyst records |
| LanceDB Cloud + Voyage-4 (1024-d) + cross-encoder reranker | Local ONNX cosine search (`BAAI/bge-small-en-v1.5`, 384-d) |
| Hundreds of historical reactor runs | 30 synthetic experimental records across 19 schema columns |
| Proprietary internal documents + peer-reviewed CVD literature | 14 literature/document fixtures (10 external, 4 internal) |

The **verification logic is identical**: three-status proposition-level checking, batched claim verification, feedback-guided revision, and terminal safe synthesis with graded abstention.

---

## Architecture Overview

1. **Stage 1 — Request Planning**: An LLM classifies the user's question into task types (`lookup`, `summarize`, `compare`, `generate_hypothesis`) and knowledge sources (`structured_data`, `internal_documents`, `external_literature`, `general_knowledge`), then rewrites the database portion as an executable Supervisor Query.

2. **Stage 2 — Evidence Retrieval (DB-first)**: Structured data is queried first using parameterized SQL with schema validation. Resulting entity anchors then ground subsequent literature vector search. All retrieval paths produce an `EvidencePacket` with typed identifiers (`EV-S-NNN`, `EV-D-NNN`, `EV-L-NNN`) and a SHA-256 provenance hash.

3. **Stage 3 — Cited Synthesis**: A separate LLM synthesizes a cited answer from the evidence packet using extended thinking. Every claim must cite specific evidence IDs; numbers and entities are extracted verbatim.

4. **Stage 4 — Proposition-Level Verification**: A different, smaller LLM splits each sentence into atomic propositions and classifies each as `supported`, `unsupported`, or `contradicted`. Claims are batched in pairs. Failed claims receive targeted revision feedback and one retry. Persistent failures trigger **terminal safe synthesis** — a deterministic filter that removes unverified claims and renders only supported content with graded abstention.

---

## System Requirements

- **Python**: 3.10, 3.11, or 3.12
- **Memory**: 4 GB RAM minimum
- **Disk**: ~250 MB (including venv and ONNX embedding cache)
- **Hardware Acceleration**: None required (CPU-optimized ONNX embeddings via FastEmbed)
- **API Access**: Anthropic API key for the end-to-end pipeline. **Evaluation scripts run entirely offline with zero API calls.**

---

## Installation

```bash
cd verification-agent-demo
python -m venv .venv

# Linux / macOS
source .venv/bin/activate

# Windows
.venv\Scripts\activate

pip install -r requirements.txt
```

For the end-to-end demo (not required for evaluation):
```bash
# Linux / macOS
cp .env.example .env

# Windows
copy .env.example .env
```
Add your Anthropic API key to `.env`.

---

## Evaluation (No API Key Required)

### Build the Vector Index (One-Time)

```bash
python infrastructure/build_index.py
```

### Run the Retrieval Benchmark

```bash
python eval_retrieval.py
```

This evaluates dense vector search over 14 benchmark queries (10 external literature, 4 internal documents) against expert-graded relevance judgments (grade 2 = primary target, 1 = supporting):

| Split | Chunks | Queries | MRR | NDCG@1 | NDCG@3 | NDCG@5 | P@1 | R@5 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **External Literature** | 10 | 10 | **1.000** | 0.900 | 0.956 | 0.970 | 1.000 | 1.000 |
| **Internal Documents** | 4 | 4 | **1.000** | 0.875 | 0.965 | 0.965 | 1.000 | 1.000 |
| **Combined** | 14 | 14 | **1.000** | **0.893** | **0.959** | **0.969** | **1.000** | **1.000** |

A keyword baseline is also available: `python eval_retrieval.py --backend mock`

*The supplement's high scores reflect a smaller, curated corpus (14 chunks). The metrics validate that the retrieval pipeline ranks correctly, not that the corpus covers every possible query.*

---

## End-to-End Demo (Requires API Key)

```bash
python demo.py
python demo.py "Compare CER-001 and CER-003 on activity and stability, and use literature to explain the effect of La promotion."
```

### Example Pipeline Trace

```text
Query: Compare CER-001 and CER-003 on activity and stability, and use literature to explain the effect of La promotion.

[1/4] Planning request...
  [plan] status=ready  tasks=['lookup', 'compare', 'generate_hypothesis']
         sources=['structured_data', 'external_literature']
         db_question='Return tof_s, conversion_pct, and stability_hours for CER-001 and CER-003, preserving the requested comparison.'

[2/4] Retrieving evidence (DB-first)...
  [db] querying structured data...
       -> 2 rows returned
       -> anchors for lit grounding: ['CER-001', '1% Pd/CeO2', 'CeO2', 'Pd', 'co_oxidation']
  [lit] retrieving external literature
       -> 5 chunks retrieved
  [packet] 7 parcels  hash=f79f357e9a473797...

[3/4] Synthesising answer (attempt 1/2)...
  [synth] confidence=medium  citations=['EV-S-001', 'EV-S-002']

[4/4] Verifying claims (attempt 1/2)...
  [verify] 6 claims extracted, 5 with evidence
  [verify] outcome=retry_triggered  action=intervene
           supported=2  flagged=3

  [retry] Verifier flagged claims -- retrying synthesis with feedback

[3/4] Synthesising answer (attempt 2/2)...
[4/4] Verifying claims (attempt 2/2)...
  [verify] outcome=partial_after_retry  supported=6  flagged=1

[terminal] Applying graded abstention -- keeping only supported claims...

======================================================================
ANSWER
======================================================================
- CER-001 achieved TOF of 0.48 s-1 with 120 hours stability, whereas CER-003
  reached TOF of 0.72 s-1 with 250 hours stability [EV-S-001, EV-S-002].
- Ceria surface modification with La suppresses sintering [EV-L-002].
- La promotion enhances basic site density and retards deactivation [EV-L-005].

Confidence : low
Verification: partial_after_retry
Claims     : 6/7 supported
Packet hash: f79f357e9a473797...
======================================================================
```

---

## Repository Structure

```text
verification-agent-demo/
├── demo.py                   # End-to-end 4-stage pipeline
├── eval_retrieval.py         # Offline retrieval evaluation (MRR, NDCG@k, P@k, R@k)
├── requirements.txt          # Python dependencies
├── agent/
│   ├── schemas.py            # EvidencePacket, SynthesisOutput, ClaimAssessment contracts
│   ├── state.py              # Immutable AgentState
│   ├── request_plan.py       # RequestPlan parser and normalizer
│   ├── verifier_terminal.py  # Deterministic graded-abstention renderer
│   ├── prompts/
│   │   ├── plan_request.md       # Intent & route planner system prompt
│   │   ├── synthesize_answer.md  # Cited synthesis system prompt
│   │   └── verifier_prompt.md    # Proposition-level verifier system prompt
│   └── guidance/database/    # Domain ontology and vocabulary mappings
├── data/
│   ├── catalysis_runs.json   # 30 synthetic catalyst records (19 columns)
│   ├── literature_chunks.json# 14 literature/document fixtures
│   └── embeddings.npz        # Precomputed 384-dim BGE embeddings
└── infrastructure/
    ├── build_index.py        # Vector index builder (fastembed ONNX)
    ├── lancedb_retrieval.py  # Dense cosine vector search
    ├── mock_database.py      # In-memory SQLite with parameterized queries
    └── mock_retrieval.py     # Keyword overlap baseline
```

---

## Domain Portability

This supplement is itself evidence of cross-domain transfer. To instantiate the architecture in a new domain:

1. **Data** (`data/`): Replace with your experimental records and literature chunks.
2. **Vocabulary** (`agent/guidance/`): Map your domain's natural language terms to database columns and entity ID formats.
3. **Database** (`infrastructure/mock_database.py`): Connect to your structured repository.
4. **Prompts** (`agent/prompts/`): Keep the verification logic unchanged — update only the few-shot examples to your domain's entities and measurements.

The verification contracts (`EvidenceParcel`, `ClaimAssessment`, `SynthesisOutput`) and the verifier's evidential reasoning rules are domain-agnostic.

---

## Citation

```bibtex
@inproceedings{verification_first_2026,
  title     = {From Evidence to Intervention: Verification-First Agents
               for Scientific Hypothesis Generation},
  author    = {Anonymous Authors},
  booktitle = {NeurIPS 2026 Workshops},
  year      = {2026},
}
```

---

## License

- **Source Code**: [MIT License](LICENSE)
- **Synthetic Data** (`data/catalysis_runs.json`): [CC0 1.0 Universal](https://creativecommons.org/publicdomain/zero/1.0/)
- **Literature Excerpts** (`data/literature_chunks.json`): Fair-use provisions for non-commercial reproducibility
