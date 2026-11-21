from app.services.design_generator import LocalDesignGenerator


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
