from __future__ import annotations

from pydantic import BaseModel, Field


class ArchitectureDecision(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    rationale: str = Field(min_length=8, max_length=500)


class RepositoryFile(BaseModel):
    path: str = Field(min_length=1, max_length=240)
    purpose: str = Field(min_length=5, max_length=300)


class ImplementationStep(BaseModel):
    jira_task_key: str = Field(min_length=1, max_length=40)
    summary: str = Field(min_length=5, max_length=180)
    dependencies: list[str] = Field(default_factory=list, max_length=20)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=8)


class ArchitectureSpec(BaseModel):
    summary: str = Field(min_length=10, max_length=1000)
    frontend: str = Field(min_length=3, max_length=300)
    backend: str = Field(min_length=3, max_length=300)
    data_storage: str = Field(min_length=3, max_length=300)
    testing_strategy: list[str] = Field(min_length=1, max_length=10)
    repository_structure: list[RepositoryFile] = Field(min_length=1, max_length=30)
    decisions: list[ArchitectureDecision] = Field(min_length=1, max_length=10)
    implementation_plan: list[ImplementationStep] = Field(min_length=1, max_length=30)


class GeneratedFile(BaseModel):
    path: str = Field(min_length=1, max_length=240)
    content: str = Field(max_length=100_000)
    purpose: str = Field(min_length=3, max_length=300)


class TaskCodeChange(BaseModel):
    summary: str = Field(min_length=5, max_length=500)
    files: list[GeneratedFile] = Field(min_length=1, max_length=20)
    implementation_notes: list[str] = Field(default_factory=list, max_length=12)
