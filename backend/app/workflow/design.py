from __future__ import annotations

from pydantic import BaseModel, Field


class DesignSection(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    purpose: str = Field(min_length=4, max_length=300)
    components: list[str] = Field(default_factory=list, max_length=15)


class PageDesign(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=2, max_length=100)
    purpose: str = Field(min_length=4, max_length=300)
    sections: list[DesignSection] = Field(default_factory=list, max_length=20)


class DesignSystemFields(BaseModel):
    brand_direction: str = Field(min_length=4, max_length=300)
    spacing_and_shape: str = Field(min_length=4, max_length=300)
    accessibility: list[str] = Field(default_factory=list, max_length=12)


class DesignSystem(DesignSystemFields):
    colors: dict[str, str] = Field(default_factory=dict, max_length=12)
    typography: dict[str, str] = Field(default_factory=dict, max_length=8)


class UserFlow(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    steps: list[str] = Field(min_length=2, max_length=15)
    completion: str = Field(min_length=4, max_length=300)


class ResponsiveBehavior(BaseModel):
    mobile: str = Field(min_length=4, max_length=500)
    tablet: str = Field(min_length=4, max_length=500)
    desktop: str = Field(min_length=4, max_length=500)


class UiState(BaseModel):
    area: str = Field(min_length=2, max_length=100)
    state: str = Field(pattern="^(loading|empty|error|validation|success)$")
    user_feedback: str = Field(min_length=4, max_length=300)


class DesignSpecFields(BaseModel):
    summary: str = Field(min_length=8, max_length=800)
    navigation: list[str] = Field(default_factory=list, max_length=15)
    pages: list[PageDesign] = Field(min_length=1, max_length=20)
    shared_components: list[str] = Field(default_factory=list, max_length=30)
    user_flows: list[UserFlow] = Field(default_factory=list, max_length=12)
    responsive_behavior: ResponsiveBehavior
    states_and_errors: list[UiState] = Field(default_factory=list, max_length=30)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    open_questions: list[str] = Field(default_factory=list, max_length=20)


class DesignSpec(DesignSpecFields):
    design_system: DesignSystem

