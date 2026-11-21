from types import SimpleNamespace

import openai

from app.services import requirements_generator as service
from app.workflow.requirements import RequirementsDraft


def test_local_generator_asks_general_questions_for_non_shop_ideas() -> None:
    draft = service.LocalRequirementsGenerator().generate(
        idea="Build an internal incident dashboard",
        constraints=[],
        answers={},
    )
    assert len(draft.clarification_questions) == 3
    assert "first version" in draft.clarification_questions[1].question


def test_openai_generator_uses_schema_constrained_response(monkeypatch) -> None:
    expected = RequirementsDraft(
        problem="Visitors need a clear flower shop website.",
        product_objective="Help local shoppers explore the store.",
        clarification_questions=[],
    )
    calls: list[dict] = []

    class FakeResponses:
        def parse(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                output_parsed=expected,
                usage=SimpleNamespace(input_tokens=12, output_tokens=9, total_tokens=21),
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            self.responses = FakeResponses()

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(service.settings, "openai_api_key", "test-key")
    result = service.OpenAIRequirementsGenerator().generate(
        idea="Create a flower shop website",
        constraints=[],
        answers={},
    )

    assert result == expected
    assert calls[0]["text_format"] is RequirementsDraft
    assert calls[0]["model"] == service.settings.openai_model
