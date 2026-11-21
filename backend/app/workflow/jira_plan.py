from __future__ import annotations

from pydantic import BaseModel, Field


class EngineeringTask(BaseModel):
    summary: str = Field(min_length=8, max_length=180)
    description: str = Field(min_length=8, max_length=2000)
    acceptance_criteria: list[str] = Field(min_length=1, max_length=8)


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
