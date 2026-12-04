"""B5-polish: negative-emissions-budget type and verifiable series units."""
from __future__ import annotations

from pathlib import Path

from backend.app.services import ccs_policy_gate, policy_markets


def _write(tmp_path: Path, name: str, xml: str) -> Path:
    path = tmp_path / name
    path.write_text(xml, encoding="utf-8")
    return path


def _meta(path: Path) -> dict:
    return policy_markets._parse_policy_file(path)


def _groups(meta: dict) -> dict[tuple[str, str], dict]:
    return {(group["name"], group["kind"]): group for group in meta["series"]}


def _budget_china(units: str = "mil 1990$") -> str:
    return (
        "<scenario><world><region name='AH'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<market>global</market><policyType>RES</policyType>"
        "<constraint year='2025'>0</constraint>"
        "<price-unit>%</price-unit>"
        f"<output-unit>{units}</output-unit>"
        "</policy-portfolio-standard></region></world></scenario>"
    )


def test_negative_budget_china_is_recognised(tmp_path):
    meta = _meta(_write(tmp_path, "negative_emissions_budget_CHINA.xml", _budget_china()))
    assert meta["type"] == "negative_emissions_budget"
    assert policy_markets.POLICY_TYPE_LABELS[meta["type"]] == "负排放预算"
    # The explicit XML unit wins; no CO2 price/cap convention is borrowed.
    standard = _groups(meta)[("negative_emiss_budget", "standard")]
    assert standard["unit"] == "mil 1990$"
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess(
        [("policy", tmp_path / "negative_emissions_budget_CHINA.xml")],
        find_path=False,
    )["status"] == "absent"


def test_global_negative_budget_with_fixed_tax_stays_non_carbon(tmp_path):
    xml = (
        "<scenario><world><region name='USA'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<max-price fillout='1' year='1975'>1</max-price>"
        "<fixedTax year='1975'>-1</fixedTax><fixedTax year='2025'>0.1</fixedTax>"
        "<market>global</market><policyType>RES</policyType>"
        "<constraint year='2025'>0</constraint>"
        "<price-unit>%</price-unit><output-unit>mil 1990$</output-unit>"
        "</policy-portfolio-standard></region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "negative_emissions_budget.xml", xml))
    assert meta["type"] == "negative_emissions_budget"
    # A portfolio standard's constraint stays a standard series; its fixedTax
    # is not a CO2 tax curve and is not exposed as one.
    assert _groups(meta)[("negative_emiss_budget", "standard")]["unit"] == "mil 1990$"
    assert ("negative_emiss_budget", "tax") not in _groups(meta)
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess(
        [("policy", tmp_path / "negative_emissions_budget.xml")], find_path=False,
    )["status"] == "absent"


def test_budget_with_rmb_unit_keeps_the_explicit_unit(tmp_path):
    xml = _budget_china("亿元")
    meta = _meta(_write(tmp_path, "negative_emissions_budget_CNY.xml", xml))
    assert meta["type"] == "negative_emissions_budget"
    assert _groups(meta)[("negative_emiss_budget", "standard")]["unit"] == "亿元"


def test_mixed_budget_and_real_cap_keeps_carbon_type(tmp_path):
    xml = (
        "<scenario><world><region name='AH'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<market>global</market><constraint year='2025'>0</constraint>"
        "<output-unit>mil 1990$</output-unit></policy-portfolio-standard>"
        "<ghgpolicy name='CO2_X'><market>AH</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy>"
        "</region></world></scenario>"
    )
    path = _write(tmp_path, "mixed_budget_cap.xml", xml)
    assert _meta(path)["type"] == "emission_cap"
    ccs_policy_gate.clear_cache()
    result = ccs_policy_gate.assess([("policy", path)], find_path=False)
    assert result["status"] == "enabled"
    assert result["carbon_policies"] == [
        {"file": "mixed_budget_cap.xml", "type": "emission_cap"}
    ]


def test_mixed_budget_and_real_tax_keeps_carbon_type(tmp_path):
    xml = (
        "<scenario><world><region name='AH'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<market>global</market><constraint year='2025'>0</constraint>"
        "</policy-portfolio-standard>"
        "<ghgpolicy name='CO2_X'><market>AH</market>"
        "<fixedTax year='2025'>10</fixedTax></ghgpolicy>"
        "</region></world></scenario>"
    )
    path = _write(tmp_path, "mixed_budget_tax.xml", xml)
    assert _meta(path)["type"] == "carbon_tax"
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([("policy", path)], find_path=False)["status"] == "enabled"


def test_filename_does_not_override_a_real_carbon_declaration(tmp_path):
    xml = (
        "<scenario><world><region name='AH'>"
        "<ghgpolicy name='CO2_X'><market>AH</market>"
        "<fixedTax year='2025'>10</fixedTax></ghgpolicy>"
        "</region></world></scenario>"
    )
    path = _write(tmp_path, "negative_emissions_budget.xml", xml)
    assert _meta(path)["type"] == "carbon_tax"


def test_unrelated_portfolio_is_still_renewable(tmp_path):
    xml = (
        "<scenario><world><region name='AH'>"
        "<policy-portfolio-standard name='budget_standard'>"
        "<constraint year='2025'>0.2</constraint>"
        "</policy-portfolio-standard></region></world></scenario>"
    )
    assert _meta(_write(tmp_path, "rps.xml", xml))["type"] == "renewable_standard"


def test_near_term_tax_uses_the_linked_release_unit(tmp_path):
    xml = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_NearTerm'><market>China</market>"
        "<fixedTax year='2020'>0.00</fixedTax>"
        "<fixedTax year='2025'>53.14</fixedTax></ghgpolicy>"
        "</region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "spa14_tax.xml", xml))
    tax = _groups(meta)[("CO2_NearTerm", "tax")]
    assert tax["unit"] == "1990$/tC"


def test_explicit_near_term_units_win(tmp_path):
    point = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_NearTerm'><market>China</market>"
        "<fixedTax year='2025' unit='CNY/tCO2'>10</fixedTax>"
        "</ghgpolicy></region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "point.xml", point))
    assert _groups(meta)[("CO2_NearTerm", "tax")]["unit"] == "CNY/tCO2"

    policy = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_NearTerm'><market>China</market>"
        "<price-unit>USD/tC</price-unit>"
        "<fixedTax year='2025'>10</fixedTax>"
        "</ghgpolicy></region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "policy.xml", policy))
    assert _groups(meta)[("CO2_NearTerm", "tax")]["unit"] == "USD/tC"


def test_linked_co2_alias_caps_get_mtc_while_custom_markets_stay_null(tmp_path):
    xml = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_CN'><market>China</market>"
        "<constraint year='2040'>2130.6</constraint></ghgpolicy>"
        "<ghgpolicy name='CO2_RW'><market>global</market>"
        "<constraint year='2040'>3675.2</constraint></ghgpolicy>"
        "<ghgpolicy name='CO2_TAX'><market>global</market>"
        "<fixedTax year='2025'>10</fixedTax></ghgpolicy>"
        "<ghgpolicy name='CUSTOM_CAP'><market>global</market>"
        "<constraint year='2040'>12</constraint></ghgpolicy>"
        "</region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "carbon_cap_net_zero_2060_CN.xml", xml))
    groups = _groups(meta)
    # globalUCT_price_adj_1_CN.xml links both aliases to the built-in CO2
    # market with output-unit MtC, so their caps use that verified default.
    assert groups[("CO2_CN", "cap")]["unit"] == "MTC"
    assert groups[("CO2_RW", "cap")]["unit"] == "MTC"
    # No name pattern is inferred: another kind or a different custom name
    # stays genuinely unknown.
    assert groups[("CO2_TAX", "tax")]["unit"] is None
    assert groups[("CUSTOM_CAP", "cap")]["unit"] is None


def test_explicit_unit_beats_the_linked_alias_default(tmp_path):
    point = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_CN'><market>China</market>"
        "<constraint year='2040' unit='MtCO2'>2130.6</constraint>"
        "</ghgpolicy></region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "alias_point_unit.xml", point))
    assert _groups(meta)[("CO2_CN", "cap")]["unit"] == "MtCO2"

    policy = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_RW'><market>global</market>"
        "<output-unit>MtCO2e</output-unit>"
        "<constraint year='2040'>3675.2</constraint>"
        "</ghgpolicy></region></world></scenario>"
    )
    meta = _meta(_write(tmp_path, "alias_declared_unit.xml", policy))
    assert _groups(meta)[("CO2_RW", "cap")]["unit"] == "MtCO2e"


def test_built_in_co2_units_are_unchanged(tmp_path):
    xml = (
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2'><market>global</market>"
        "<fixedTax year='2025'>10</fixedTax>"
        "<constraint year='2030'>100</constraint></ghgpolicy>"
        "<ghgpolicy name='CO2_LTG'><market>global</market>"
        "<fixedTax year='2025'>11</fixedTax>"
        "<constraint year='2030'>101</constraint></ghgpolicy>"
        "</region></world></scenario>"
    )
    groups = _groups(_meta(_write(tmp_path, "builtin.xml", xml)))
    assert groups[("CO2", "tax")]["unit"] == "1990$/tC"
    assert groups[("CO2", "cap")]["unit"] == "MTC"
    assert groups[("CO2_LTG", "tax")]["unit"] == "1990$/tC"
    assert groups[("CO2_LTG", "cap")]["unit"] == "MTC"


def test_gate_does_not_build_the_market_inventory(tmp_path, monkeypatch):
    path = _write(tmp_path, "cap.xml", (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2_SC'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy>"
        "</region></world></scenario>"
    ))

    def boom(*_args, **_kwargs):
        raise AssertionError("preflight must not build the slow market inventory")

    monkeypatch.setattr(policy_markets, "list_markets", boom)
    ccs_policy_gate.clear_cache()
    assert ccs_policy_gate.assess([("policy", path)], find_path=False)["status"] == "enabled"
