from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.services.acceptance_evidence import safe_source_path, valid_evidence_check_id

EvidenceType = Literal["source", "test_suite", "woocommerce_cart_totals", "woocommerce_variation_stock", "local_preview", "manual"]
Workstream = Literal["frontend", "backend", "database", "deployment", "testing", "other"]


class PlanningRequirement(BaseModel):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    source: str = Field(min_length=1)
    required_workstream: Workstream | None = None


class CriterionEvidence(BaseModel):
    criterion_id: str | None = None
    target: str = Field(min_length=1, max_length=240)
    evidence_type: EvidenceType
    source_paths: list[str] = Field(default_factory=list, max_length=3)
    check_id: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def validate_binding(self) -> CriterionEvidence:
        if self.source_paths and (
            self.evidence_type != "source" or len(set(self.source_paths)) != len(self.source_paths)
            or any(len(path) > 240 or not safe_source_path(path) for path in self.source_paths)
        ):
            raise ValueError("Source bindings must be distinct, safe, workspace-relative file paths.")
        if self.check_id and not valid_evidence_check_id(self.evidence_type, self.check_id):
            raise ValueError("The check ID is incompatible with this evidence type.")
        return self


class EngineeringTask(BaseModel):
    summary: str = Field(min_length=8, max_length=180)
    description: str = Field(min_length=8, max_length=2000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=8)
    acceptance_evidence: list[CriterionEvidence] = Field(default_factory=list, max_length=8)
    workstream: Workstream | None = None
    requirement_ids: list[str] = Field(default_factory=list)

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
    requirement_catalog: list[PlanningRequirement] = Field(default_factory=list)
