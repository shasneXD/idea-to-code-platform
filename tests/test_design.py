import json
from functools import partial

import httpx
import openai
import pytest

from app.config import settings
from app.services.design_generator import (
    LocalDesignGenerator,
    ModelDesignSpec,
    OpenAIDesignGenerator,
)


def test_local_design_maps_explicit_store_features_to_pages_and_flows() -> None:
    design = LocalDesignGenerator().generate(
        idea="Create a candle shop website",
        requirements={
            "users": ["Customers explore candles, buy them, wishlist, login and signup"],
            "functional_requirements": [
                "Complete a transaction, send an order confirmation email, and notify the seller"
            ],
            "pages_and_features": ["Customer can see order ID after buying"],
        },
    )
    page_ids = {page.id for page in design.pages}
    assert {"home", "catalog", "product-detail", "cart-checkout", "wishlist", "account", "order-confirmation"} <= page_ids
    assert design.user_flows
    assert design.design_system.colors["primary"] == "#8B5E3C"
    assert design.open_questions


def test_local_design_does_not_assume_an_online_store_for_an_informational_website() -> None:
    design = LocalDesignGenerator().generate(
        idea="Create a website for my community garden",
        requirements={"users": ["Local volunteers"], "functional_requirements": ["Show opening hours"]},
    )
    assert [page.id for page in design.pages] == ["home"]
    assert not design.user_flows
    assert design.responsive_behavior.mobile
    assert {state.state for state in design.states_and_errors} >= {"loading", "empty", "error"}


def _wire_design():
    design = LocalDesignGenerator().generate(idea="Create a candle shop", requirements={}).model_dump()
    for field in ("colors", "typography"):
        design["design_system"][field] = [
            {"name": k, "value": v} for k, v in design["design_system"][field].items()
        ]
    return design


def test_design_responses_request_uses_closed_schema_and_persists_token_maps(monkeypatch):
    def check_schema(node):
        if isinstance(node, list):
            for item in node:
                check_schema(item)
        if isinstance(node, dict):
            assert "maxProperties" not in node and "minProperties" not in node
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                check_schema(value)

    def respond(request):
        assert request.url.path.endswith("/responses")
        fmt = json.loads(request.content)["text"]["format"]
        assert fmt["strict"] is True
        check_schema(fmt["schema"])
        fields = fmt["schema"]["$defs"]["ModelDesignSystem"]["properties"]
        assert fields["colors"]["type"] == fields["typography"]["type"] == "array"
        return httpx.Response(200, json={
            "id": "resp_test", "object": "response", "status": "completed",
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "id": "msg_test", "content": [{"type": "output_text", "annotations": [],
                                                       "text": json.dumps(_wire_design())}]}],
        })

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(settings, "openai_api_key", "test-only")
        monkeypatch.setattr(openai, "OpenAI", partial(openai.OpenAI, http_client=client))
        design = OpenAIDesignGenerator().generate(idea="Create a candle shop", requirements={})
    assert design.design_system.colors["primary"] == "#8B5E3C"
    assert "body" in design.design_system.typography


def test_duplicate_model_tokens_do_not_silently_replace_a_value():
    wire = _wire_design()
    wire["design_system"]["colors"].append(wire["design_system"]["colors"][0])
    with pytest.raises(ValueError, match="Duplicate design token name in colors"):
        ModelDesignSpec.model_validate(wire).to_design_spec()
