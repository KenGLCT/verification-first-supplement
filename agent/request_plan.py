"""Validated request-planning contract for the catalysis decision-support agent."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class RequestTask(StrEnum):
    LOOKUP = "lookup"
    SUMMARIZE = "summarize"
    COMPARE = "compare"
    GENERATE_HYPOTHESIS = "generate_hypothesis"


_CANONICAL_TASK_ORDER = (
    RequestTask.LOOKUP,
    RequestTask.SUMMARIZE,
    RequestTask.COMPARE,
    RequestTask.GENERATE_HYPOTHESIS,
)


class KnowledgeSource(StrEnum):
    GENERAL_KNOWLEDGE = "general_knowledge"
    STRUCTURED_DATA = "structured_data"
    INTERNAL_DOCUMENTS = "internal_documents"
    EXTERNAL_LITERATURE = "external_literature"


class RequestStatus(StrEnum):
    READY = "ready"
    NEEDS_CLARIFICATION = "needs_clarification"
    UNSUPPORTED_REQUEST = "unsupported_request"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    EXECUTION_FAILED = "execution_failed"


def _dedupe(values: list[StrEnum]) -> list[StrEnum]:
    return list(dict.fromkeys(values))


class RequestPlan(BaseModel):
    """Structured request plan output by the planner LLM."""

    model_config = ConfigDict(extra="forbid")

    tasks: list[RequestTask] = Field(default_factory=list)
    knowledge_sources: list[KnowledgeSource] = Field(default_factory=list)
    status: RequestStatus
    reasons: list[str] = Field(default_factory=list)
    structured_data_question: str | None = None

    @field_validator("structured_data_question")
    @classmethod
    def _normalize_structured_data_question(cls, question: str | None) -> str | None:
        if question is None:
            return None
        normalized = " ".join(question.split())
        if not normalized:
            return None
        if len(normalized) > 1000:
            raise ValueError("structured_data_question must be 1000 characters or fewer")
        return normalized

    @field_validator("reasons")
    @classmethod
    def _concise_reasons(cls, reasons: list[str]) -> list[str]:
        normalized: list[str] = []
        for reason in reasons:
            clean = reason.strip()
            if not clean:
                continue
            if len(clean) > 300:
                raise ValueError("reasons must be concise (300 characters or fewer)")
            if clean not in normalized:
                normalized.append(clean)
        return normalized

    @model_validator(mode="after")
    def _validate_status_and_dedupe(self) -> "RequestPlan":
        self.tasks = sorted(_dedupe(self.tasks), key=_CANONICAL_TASK_ORDER.index)
        self.knowledge_sources = _dedupe(self.knowledge_sources)
        if self.status is RequestStatus.READY:
            if not self.tasks or not self.knowledge_sources:
                raise ValueError("ready requests require at least one task and knowledge source")
        elif not self.reasons:
            raise ValueError("non-ready requests require at least one concise reason")
        return self
