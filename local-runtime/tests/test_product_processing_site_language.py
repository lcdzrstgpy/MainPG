import pytest

from wh_local.modules.product_processing.domain.site_language import (
    resolve_site_language,
    site_language_options,
)


def test_mexico_site_defaults_to_spanish_and_is_listed() -> None:
    selected = resolve_site_language(target_site="MX")
    options = site_language_options(target_site="MX")

    assert selected["target_site"] == "MX"
    assert selected["target_site_label"] == "墨西哥站"
    assert selected["target_market"] == "Mexico"
    assert selected["target_language"] == "es"
    assert selected["language_selected_by"] == "site_default"
    assert any(site["site_code"] == "MX" for site in options["sites"])
    assert options["selected"] == selected


def test_mexico_allows_explicit_english_override_and_rejects_false_default() -> None:
    selected = resolve_site_language(
        target_site="MX",
        target_language="en",
        language_selected_by="employee_override",
    )
    assert selected["target_language"] == "en"
    assert selected["language_selected_by"] == "employee_override"

    with pytest.raises(ValueError, match="site_default language"):
        resolve_site_language(
            target_site="MX",
            target_language="en",
            language_selected_by="site_default",
        )
