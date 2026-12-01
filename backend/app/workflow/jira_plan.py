from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

EvidenceType = Literal["source", "test_suite", "woocommerce_cart_totals", "woocommerce_variation_stock", "local_preview", "manual"]


class CriterionEvidence(BaseModel):
    criterion_id: str | None = None
    target: str = Field(min_length=1, max_length=240)
    evidence_type: EvidenceType


class EngineeringTask(BaseModel):
    summary: str = Field(min_length=8, max_length=180)
    description: str = Field(min_length=8, max_length=2000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=8)
    acceptance_evidence: list[CriterionEvidence] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def evidence_matches_criteria(self) -> EngineeringTask:
        if self.acceptance_evidence and len(self.acceptance_evidence) != len(self.acceptance_criteria):
            raise ValueError("Provide one evidence requirement for each task criterion, in order.")
        return self


class UserStory(BaseModel):
    summary: str = Field(min_length=8, max_length=180)
    description: str = Field(min_length=8, max_length=2000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=10)
    tasks: list[EngineeringTask] = Field(min_length=1, max_length=8)


class JiraPlan(BaseModel):
    epic_summary: str = Field(min_length=8, max_length=180)
    epic_description: str = Field(min_length=8, max_length=3000)
    stories: list[UserStory] = Field(min_length=1, max_length=12)
    planning_notes: list[str] = Field(default_factory=list, max_length=12)
