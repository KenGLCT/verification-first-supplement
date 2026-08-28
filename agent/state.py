"""Agent state: shared Pydantic model passed between all pipeline stages."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field

from agent.request_plan import RequestPlan
from agent.schemas import FinalAnswer


class UserQuery(BaseModel):
    raw_text: str


class AgentState(BaseModel):
    """Shared state passed between agent pipeline stages.

    Stages update state immutably via ``state.model_copy(update={...})``.
    """

    run_id: str = Field(default_factory=lambda: str(uuid4()))
    query: UserQuery
    request_plan: RequestPlan | None = None
    database_evidence: dict[str, Any] = Field(default_factory=dict)
    document_evidence: dict[str, Any] = Field(default_factory=dict)
    evidence_packet: dict[str, Any] | None = None
    synthesis_retry_count: int = Field(default=0, ge=0, le=1)
    final_answer: FinalAnswer | None = None
