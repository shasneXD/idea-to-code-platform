from __future__ import annotations

from pydantic import BaseModel, Field


class ClarificationQuestion(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    question: str = Field(min_length=8, max_length=500)
    why_it_matters: str = Field(min_length=4, max_length=300)


class RequirementsDraft(BaseModel):
    problem: str = Field(min_length=8, max_length=1200)
    product_objective: str = Field(min_length=8, max_length=800)
    users: list[str] = Field(default_factory=list, max_length=12)
    functional_requirements: list[str] = Field(default_factory=list, max_length=30)
    non_functional_requirements: list[str] = Field(default_factory=list, max_length=20)
    pages_and_features: list[str] = Field(default_factory=list, max_length=30)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=40)
    constraints: list[str] = Field(default_factory=list, max_length=30)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    missing_information: list[str] = Field(default_factory=list, max_length=20)
    clarification_questions: list[ClarificationQuestion] = Field(default_factory=list, max_length=8)

