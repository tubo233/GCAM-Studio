"""B5: policy catalogue, policy series and carbon-market connection view."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml import etree

from backend.app import api, config, db
from backend.app.services import (
    policy_market_index as pm_index,
    policy_markets,
    preflight,
    profiles,
    provincial_carbon,
)


# ---------------------------------------------------------------------------
# Temporary model / profile
# ---------------------------------------------------------------------------


def _socio_xml() -> str:
    def region(name: str) -> str:
        return (
            f'<region name="{name}"><demographics>'
            '<populationMiniCAM year="2025"><totalPop>1</totalPop></populationMiniCAM>'
            "</demographics></region>"
        )

    return "<scenario><world>" + "".join(region(p) for p in ("AH", "BJ")) + region("China") + "</world></scenario>"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def profile(tmp_path: Path) -> str:
    settings = config.AppSettings(gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data"))
    old = dict(vars(config.PATHS))
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    policy_markets.clear_cache()
    preflight.clear_cache()
    provincial_carbon.clear_cache()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True, exist_ok=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    config.PATHS.baseline_xml.mkdir(parents=True, exist_ok=True)
    _write(config.PATHS.baseline_xml / "modeltime.xml",
           "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>")
    _write(config.PATHS.baseline_xml / "sample.xml",
           '<scenario><world><region name="China"><CO2 name="CO2"/></region></world></scenario>')
    _write(config.PATHS.baseline_xml / "socioeconomics_CHINA_SSP2.xml", _socio_xml())
    _write(root / "exe" / "configuration_china.xml", """<Configuration><Files>
      <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>
    </Files><ScenarioComponents>
      <Value name="data">../input/gcamdata/xml/sample.xml</Value>
      <Value name="socioeconomics">../input/gcamdata/xml/socioeconomics_CHINA_SSP2.xml</Value>
    </ScenarioComponents><Strings/><Ints><Value name="stop-year">2100</Value></Ints><Bools/></Configuration>""")

    policy = config.PATHS.policy_dir
    _write(policy / "carbon_tax_10_5.xml", """<scenario><world><region name="China">
      <ghgpolicy name="CO2_LTG"><market>global</market><price-unit>1990$/tC</price-unit>
        <fixedTax year="2025">10</fixedTax><fixedTax year="2030">12.5</fixedTax>
      </ghgpolicy></region></world></scenario>""")
    _write(policy / "provincial_co2_links_2025.xml", """<scenario><world>
      <region name="AH"><ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>
        <linked-ghg-policy name="CO2_LongTerm_Link"><policy-name>CO2</policy-name><market>AH</market>
          <linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>
          <price-adjust fillout="1" year="2025">1</price-adjust>
        </linked-ghg-policy></region>
      <region name="BJ"><ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy></region>
    </world></scenario>""")
    _write(policy / "near_term.xml", """<scenario><world><region name="AH">
      <ghgpolicy name="CO2_NearTerm"><market>global</market></ghgpolicy>
    </region></world></scenario>""")
    _write(policy / "mixed.xml", """<scenario><world>
      <region name="China"><ghgpolicy name="CO2_X"><market>China</market>
        <unit>USD/tC</unit><fixedTax year="2025">0</fixedTax><fixedTax year="2030">5</fixedTax>
      </ghgpolicy></region>
      <region name="USA"><ghgpolicy name="CO2_X"><market>global</market>
        <unit>MtCO2</unit><constraint year="2025">100</constraint><constraint year="2030">0</constraint>
      </ghgpolicy></region>
      <region name="EU"><ghgpolicy name="CO2_X"><market>global</market>
        <constraint year="2025">50</constraint>
      </ghgpolicy></region>
    </world></scenario>""")
    _write(policy / "2025_target_finder.xml", """<scenario><world><region name="USA">
      <linked-ghg-policy name="CO2_LongTerm_Link"><linked-policy>CO2_LTG</linked-policy></linked-ghg-policy>
    </region></world></scenario>""")
    _write(policy / "disabled_tax.xml", """<scenario><world><region name="China">
      <ghgpolicy name="CO2_OFF"><market>global</market><fixedTax year="2025">1</fixedTax></ghgpolicy>
    </region></world></scenario>""")
    _write(policy / "forcing_target_4p5.xml", """<policy-target-runner name="forcing_4p5">
      <tax-name>CO2_LTG</tax-name><target-type>forcing</target-type>
      <target-value>4.5</target-value><first-tax-year>2025</first-tax-year>
    </policy-target-runner>""")
    external = _write(tmp_path / "external" / "external_policy.xml", """<scenario><world><region name="China">
      <ghgpolicy name="CO2_EXT"><market>China</market><fixedTax year="2025">7</fixedTax></ghgpolicy>
    </region></world></scenario>""")

    db.init_db()
    pid = profiles.create_profile("b5-policy")["id"]
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    comps = tree.find("ScenarioComponents")
    for name, value in (
        ("policy_1", "../input/policy/carbon_tax_10_5.xml"),
        ("policy_2", "../input/policy/provincial_co2_links_2025.xml"),
        ("policy_3", "../input/policy/near_term.xml"),
        ("policy_4", "../input/policy/mixed.xml"),
        ("policy_5", "../input/policy/2025_target_finder.xml"),
        ("external", str(external)),
    ):
        etree.SubElement(comps, "Value", name=name).text = value
    comps.append(etree.Comment(' <Value name="old_policy">../input/policy/disabled_tax.xml</Value> '))
    files = tree.find("Files")
    etree.SubElement(files, "Value", name="policy-target-file").text = str(policy / "forcing_target_4p5.xml")
    bools = tree.find("Bools")
    etree.SubElement(bools, "Value", name="find-path").text = "1"
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    try:
        yield pid
    finally:
        policy_markets.clear_cache()
        preflight.clear_cache()
        provincial_carbon.clear_cache()
        vars(config.PATHS).clear()
        vars(config.PATHS).update(old)


def _client() -> TestClient:
    return TestClient(api.app, client=("127.0.0.1", 50000))


def _remove_component(pid: str, name: str) -> None:
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    parent = tree.find("ScenarioComponents")
    for node in parent.findall("Value"):
        if node.get("name") == name:
            parent.remove(node)
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)


def _add_component(pid: str, name: str, value: str) -> None:
    cfg = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(cfg))
    parent = tree.find("ScenarioComponents")
    for node in parent.findall("Value"):
        if node.get("name") == name:
            parent.remove(node)
    etree.SubElement(parent, "Value", name=name).text = value
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)


def _find(items: list[dict], name: str) -> dict:
    return next(item for item in items if item["name"] == name)


# ---------------------------------------------------------------------------
# Policy catalogue + series
# ---------------------------------------------------------------------------


def test_policy_catalogue_and_series_use_the_same_overlay_file(profile):
    overlay = profiles.overlay_path(profile, "policy", "carbon_tax_10_5.xml")
    _write(overlay, """<scenario><world><region name="China">
      <ghgpolicy name="CO2_LTG"><market>global</market><price-unit>USD/tC</price-unit>
        <fixedTax year="2025">99</fixedTax><fixedTax year="2030">100</fixedTax>
      </ghgpolicy></region></world></scenario>""")
    client = _client()
    listing = client.get(f"/api/profiles/{profile}/policies")
    assert listing.status_code == 200
    data = listing.json()["data"]
    item = next(i for i in data["items"] if i["id"] == "policy:carbon_tax_10_5.xml")
    assert item["path"] == "input/policy/carbon_tax_10_5.xml"
    assert item["name"] == "carbon_tax_10_5"
    assert item["type"] == "carbon_tax"
    assert item["type_label"] == "碳税"
    assert item["enabled"] is True
    assert item["component"] == "policy_1"
    assert item["overlay"] is True
    assert item["markets"] == [{"name": "CO2_LTG", "kind": "tax", "gas": "CO2"}]
    assert item["years"] == [2025, 2030]
    assert data["find_path"] == {
        "enabled": True,
        "target_file": "input/policy/forcing_target_4p5.xml",
        "market": "CO2_LTG",
    }

    series = client.get(f"/api/profiles/{profile}/policies/series", params={"id": item["id"]})
    assert series.status_code == 200
    groups = series.json()["data"]["markets"]
    assert len(groups) == 1
    assert groups[0]["name"] == "CO2_LTG"
    assert groups[0]["region"] == "China"
    assert groups[0]["kind"] == "tax"
    assert groups[0]["unit"] == "USD/tC"
    assert groups[0]["points"] == [{"year": 2025, "value": 99}, {"year": 2030, "value": 100}]

    # Deleting the overlay must show the baseline file immediately.
    overlay.unlink()
    item2 = next(i for i in client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
                 if i["id"] == "policy:carbon_tax_10_5.xml")
    assert item2["overlay"] is False
    series2 = client.get(f"/api/profiles/{profile}/policies/series", params={"id": item2["id"]}).json()["data"]["markets"]
    assert series2[0]["unit"] == "1990$/tC"
    assert series2[0]["points"] == [{"year": 2025, "value": 10}, {"year": 2030, "value": 12.5}]


def test_parameter_cache_policy_keeps_logical_id_and_series_source(profile):
    cache = (config.PATHS.data / "profiles" / profile / "parameter-cache" / "digest"
             / "policy" / "carbon_tax_10_5.xml")
    _write(cache, """<scenario><world><region name="China">
      <ghgpolicy name="CO2_LTG"><market>global</market><price-unit>USD/tC</price-unit>
        <fixedTax year="2025">77</fixedTax>
      </ghgpolicy></region></world></scenario>""")
    _add_component(profile, "policy_1", str(cache))
    client = _client()
    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    item = next(i for i in listing if i["id"] == "policy:carbon_tax_10_5.xml")
    assert item["path"] == "input/policy/carbon_tax_10_5.xml"
    assert item["component"] == "policy_1"
    assert item["enabled"] is True
    series = client.get(f"/api/profiles/{profile}/policies/series",
                        params={"id": item["id"]}).json()["data"]["markets"]
    assert series[0]["points"] == [{"year": 2025, "value": 77}]
    items = client.get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    assert "input/policy/carbon_tax_10_5.xml" in _find(items, "CO2_LTG")["declared_in"]


def test_structure_beats_a_misleading_target_finder_filename(profile):
    listing = _client().get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    link_named_like_target = next(i for i in listing if i["id"] == "policy:2025_target_finder.xml")
    assert link_named_like_target["type"] == "linked_ghg"
    assert link_named_like_target["type_label"] == "温室气体链接"
    forcing = next(i for i in listing if i["id"] == "policy:forcing_target_4p5.xml")
    assert forcing["type"] == "forcing_target"
    disabled = next(i for i in listing if i["id"] == "policy:disabled_tax.xml")
    assert disabled["enabled"] is False
    assert disabled["component"] == "old_policy"
    external = next(i for i in listing if i["name"] == "external_policy")
    assert external["enabled"] is True
    assert external["component"] == "external"
    assert external["path"].endswith("external_policy.xml")


def test_series_split_by_market_region_kind_and_unit_keeps_zero_and_null(profile):
    client = _client()
    series = client.get(f"/api/profiles/{profile}/policies/series", params={"id": "policy:mixed.xml"})
    assert series.status_code == 200
    groups = series.json()["data"]["markets"]
    by_key = {(g["name"], g["region"], g["kind"], g["unit"]): g["points"] for g in groups}
    assert by_key[("CO2_X", "China", "tax", "USD/tC")] == [
        {"year": 2025, "value": 0}, {"year": 2030, "value": 5},
    ]
    assert by_key[("CO2_X", "USA", "cap", "MtCO2")] == [
        {"year": 2025, "value": 100}, {"year": 2030, "value": 0},
    ]
    # ``CO2_X`` is not a market this release defines, so a missing cap unit is
    # unknown rather than the built-in-CO2 convention.
    assert by_key[("CO2_X", "EU", "cap", None)] == [{"year": 2025, "value": 50}]
    assert len(groups) == 3


def test_series_uses_explicit_units_per_kind_and_point_override(profile):
    policy = _write(config.PATHS.policy_dir / "unit_edges.xml", """<scenario><world><region name="China">
      <ghgpolicy name="CO2_U"><market>global</market>
        <price-unit>USD/tC</price-unit><output-unit>MtC</output-unit>
        <fixedTax year="2025">1</fixedTax><constraint year="2025">100</constraint>
      </ghgpolicy>
      <ghgpolicy name="CO2_S"><market>global</market>
        <fixedTax year="2025" unit="U1">1</fixedTax><fixedTax year="2030" unit="U2">2</fixedTax>
      </ghgpolicy>
      <ghgpolicy name="CO2_P"><market>global</market><price-unit>DEF</price-unit>
        <fixedTax year="2025" unit="POINT">3</fixedTax><fixedTax year="2030">4</fixedTax>
      </ghgpolicy>
      <ghgpolicy name="CO2_A"><market>global</market>
        <fixedTax year="2025">5</fixedTax><price-unit>AFTER</price-unit>
        <constraint year="2025">50</constraint><output-unit>CAP_AFTER</output-unit>
      </ghgpolicy>
      <ghgpolicy name="CO2_Z"><market>global</market>
        <fixedTax year="2025">0</fixedTax><constraint year="2025">0</constraint>
      </ghgpolicy>
      <ghgpolicy name="CO2_N"><market>global</market>
        <fixedTax year="2025">NaN</fixedTax><constraint year="2025">Infinity</constraint>
      </ghgpolicy>
    </region></world></scenario>""")
    client = _client()
    response = client.get(f"/api/profiles/{profile}/policies/series",
                          params={"id": "policy:unit_edges.xml"})
    assert response.status_code == 200
    assert b"NaN" not in response.content and b"Infinity" not in response.content
    # The public JSON contract uses strict JSON: no non-finite numbers.
    json.dumps(response.json(), ensure_ascii=False, allow_nan=False)
    groups = response.json()["data"]["markets"]
    by_key = {(g["name"], g["kind"], g["unit"]): g["points"] for g in groups}
    assert by_key[("CO2_U", "tax", "USD/tC")] == [{"year": 2025, "value": 1}]
    assert by_key[("CO2_U", "cap", "MtC")] == [{"year": 2025, "value": 100}]
    assert by_key[("CO2_S", "tax", "U1")] == [{"year": 2025, "value": 1}]
    assert by_key[("CO2_S", "tax", "U2")] == [{"year": 2030, "value": 2}]
    assert by_key[("CO2_P", "tax", "POINT")] == [{"year": 2025, "value": 3}]
    assert by_key[("CO2_P", "tax", "DEF")] == [{"year": 2030, "value": 4}]
    assert by_key[("CO2_A", "tax", "AFTER")] == [{"year": 2025, "value": 5}]
    assert by_key[("CO2_A", "cap", "CAP_AFTER")] == [{"year": 2025, "value": 50}]
    # Custom market names never receive a built-in-CO2 unit.
    assert by_key[("CO2_Z", "tax", None)] == [{"year": 2025, "value": 0}]
    assert by_key[("CO2_Z", "cap", None)] == [{"year": 2025, "value": 0}]
    assert not any(group[0] == "CO2_N" for group in by_key)

    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    item = next(i for i in listing if i["id"] == "policy:unit_edges.xml")
    assert item["markets"] == [
        {"name": "CO2_U", "kind": "tax", "gas": "CO2"},
        {"name": "CO2_U", "kind": "cap", "gas": "CO2"},
        {"name": "CO2_S", "kind": "tax", "gas": "CO2"},
        {"name": "CO2_P", "kind": "tax", "gas": "CO2"},
        {"name": "CO2_A", "kind": "tax", "gas": "CO2"},
        {"name": "CO2_A", "kind": "cap", "gas": "CO2"},
        {"name": "CO2_Z", "kind": "tax", "gas": "CO2"},
        {"name": "CO2_Z", "kind": "cap", "gas": "CO2"},
        {"name": "CO2_N", "kind": "declaration", "gas": "CO2"},
    ]


def test_missing_units_only_fill_released_co2_tax_and_cap_convention(profile):
    """Evidence for the only defaults: this release's own CO2 markets.

    ``input/policy/2025_target_finder.xml`` declares ``1990$/tC`` and ``MtC``
    for CO2 / CO2_LTG linked policies and for the linked ``CO2_NearTerm``
    market; ``input/policy/global_uct.xml`` repeats ``1990$/tC`` / ``MTC`` for
    CO2.  Only those release-linked market names therefore receive a default;
    a CO2-looking substring (``NonCO2``, ``CO2e-custom``) or an unlinked
    custom ``CO2_*`` market has no release-defined unit and stays null.
    """
    _write(config.PATHS.policy_dir / "units_missing.xml", """<scenario><world><region name="China">
      <ghgpolicy name="CO2"><market>global</market>
        <fixedTax year="2025" unit="POINT">10</fixedTax><fixedTax year="2030">12</fixedTax>
        <constraint year="2030">100</constraint></ghgpolicy>
      <ghgpolicy name="CO2_LTG"><market>global</market>
        <fixedTax year="2025">11</fixedTax><constraint year="2025">101</constraint></ghgpolicy>
      <ghgpolicy name="NonCO2"><market>global</market><constraint year="2025">5</constraint></ghgpolicy>
      <ghgpolicy name="CO2e-custom"><market>global</market>
        <fixedTax year="2025">5</fixedTax></ghgpolicy>
      <ghgpolicy name="CO2_TAX"><market>global</market><fixedTax year="2025">10</fixedTax></ghgpolicy>
      <ghgpolicy name="CH4_CAP"><market>global</market><constraint year="2025">5</constraint></ghgpolicy>
      <ghgpolicy name="GHG_CAP"><market>global</market><constraint year="2025">7</constraint></ghgpolicy>
      <ghgpolicy name="CarbonPrice"><market>global</market><fixedTax year="2025">3</fixedTax></ghgpolicy>
      <policy-portfolio-standard name="CO2_RPS"><constraint year="2025">9</constraint>
      </policy-portfolio-standard>
      <ghgpolicy name="EXPLICIT"><market>global</market><price-unit>USD/tC</price-unit>
        <fixedTax year="2025">1</fixedTax><constraint year="2025">10</constraint>
      </ghgpolicy>
    </region></world></scenario>""")
    response = _client().get(
        f"/api/profiles/{profile}/policies/series", params={"id": "policy:units_missing.xml"},
    )
    groups = response.json()["data"]["markets"]
    by_key = {(g["name"], g["kind"]): g for g in groups}
    # Exact CO2: a point unit wins, its sibling year fills the tax convention,
    # and the cap gets its own kind-specific default.
    co2_tax = {
        (group["unit"], tuple(point["year"] for point in group["points"]))
        for group in groups if group["name"] == "CO2" and group["kind"] == "tax"
    }
    assert co2_tax == {("POINT", (2025,)), ("1990$/tC", (2030,))}
    assert by_key[("CO2", "cap")]["unit"] == "MTC"
    assert by_key[("CO2_LTG", "tax")]["unit"] == "1990$/tC"
    assert by_key[("CO2_LTG", "cap")]["unit"] == "MTC"
    # CO2-looking names are not evidence for a unit.
    assert by_key[("NonCO2", "cap")]["unit"] is None
    assert by_key[("CO2e-custom", "tax")]["unit"] is None
    assert by_key[("CO2_TAX", "tax")]["unit"] is None
    assert by_key[("CH4_CAP", "cap")]["unit"] is None
    assert by_key[("GHG_CAP", "cap")]["unit"] is None
    assert by_key[("CarbonPrice", "tax")]["unit"] is None
    assert by_key[("CO2_RPS", "standard")]["unit"] is None
    # Explicit XML wins over the convention and each kind keeps its own default.
    assert by_key[("EXPLICIT", "tax")]["unit"] == "USD/tC"
    assert by_key[("EXPLICIT", "cap")]["unit"] is None

    listing = _client().get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    item = next(i for i in listing if i["id"] == "policy:units_missing.xml")
    by_name = {(market["name"], market["kind"]): market for market in item["markets"]}
    # Gas display is unrelated to unit inference and is left unchanged.
    assert by_name[("NonCO2", "cap")]["gas"] == "CO2"
    assert by_name[("CO2e-custom", "tax")]["gas"] == "CO2"
    assert by_name[("CH4_CAP", "cap")]["gas"] == "CH4"


def test_negative_budget_type_and_release_linked_units(profile):
    """B5-polish: pure budgets are labelled and verified aliases get units."""
    _write(config.PATHS.policy_dir / "negative_emissions_budget_CHINA.xml", """
      <scenario><world><region name="AH">
        <policy-portfolio-standard name="negative_emiss_budget">
          <market>global</market><policyType>RES</policyType>
          <constraint year="2025">0</constraint>
          <price-unit>%</price-unit><output-unit>mil 1990$</output-unit>
        </policy-portfolio-standard>
      </region></world></scenario>""")
    _write(config.PATHS.policy_dir / "near_term_tax.xml", """
      <scenario><world><region name="China">
        <ghgpolicy name="CO2_NearTerm"><market>China</market>
          <fixedTax year="2025">53.14</fixedTax></ghgpolicy>
      </region></world></scenario>""")
    _write(config.PATHS.policy_dir / "carbon_cap_net_zero_2060_CN.xml", """
      <scenario><world>
        <region name="China">
          <ghgpolicy name="CO2_CN"><market>China</market>
            <constraint year="2040">2130.60790118459</constraint></ghgpolicy>
          <ghgpolicy name="CO2_CUSTOM_CAP"><market>global</market>
            <output-unit>MtCO2</output-unit>
            <constraint year="2040">10</constraint></ghgpolicy>
        </region>
        <region name="USA">
          <ghgpolicy name="CO2_RW"><market>global</market>
            <constraint year="2040">3675.235214</constraint></ghgpolicy>
          <ghgpolicy name="CUSTOM_CAP"><market>global</market>
            <constraint year="2040">20</constraint></ghgpolicy>
        </region>
      </world></scenario>""")

    client = _client()
    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    budget = next(i for i in listing if i["name"] == "negative_emissions_budget_CHINA")
    assert budget["type"] == "negative_emissions_budget"
    assert budget["type_label"] == "负排放预算"
    assert budget["markets"] == [
        {"name": "negative_emiss_budget", "kind": "standard", "gas": None},
    ]

    series = client.get(
        f"/api/profiles/{profile}/policies/series",
        params={"id": "policy:negative_emissions_budget_CHINA.xml"},
    ).json()["data"]["markets"]
    assert series == [{
        "name": "negative_emiss_budget", "region": "AH", "kind": "standard",
        "unit": "mil 1990$",
        "points": [{"year": 2025, "value": 0}],
    }]

    near = client.get(
        f"/api/profiles/{profile}/policies/series",
        params={"id": "policy:near_term_tax.xml"},
    ).json()["data"]["markets"]
    assert near == [{
        "name": "CO2_NearTerm", "region": "China", "kind": "tax",
        "unit": "1990$/tC",
        "points": [{"year": 2025, "value": 53.14}],
    }]

    caps = client.get(
        f"/api/profiles/{profile}/policies/series",
        params={"id": "policy:carbon_cap_net_zero_2060_CN.xml"},
    ).json()["data"]["markets"]
    # CO2_CN / CO2_RW are exact aliases linked to the built-in CO2 market with
    # output-unit MtC; an explicit unit still wins and an unknown custom name
    # stays null.
    assert {(row["name"], row["unit"]) for row in caps} == {
        ("CO2_CN", "MTC"), ("CO2_RW", "MTC"),
        ("CO2_CUSTOM_CAP", "MtCO2"), ("CUSTOM_CAP", None),
    }


def test_pure_link_file_is_listed_but_has_no_price_series(profile):
    regions = "".join(
        f'<region name="R{i:03d}"><linked-ghg-policy name="UCT_link_{i}">'
        f"<policy-name>CO2</policy-name><market>R{i:03d}</market>"
        f"<linked-policy>CO2_LTG</linked-policy>"
        f'<price-adjust fillout="1" year="2025">0.125</price-adjust>'
        f'<demand-adjust fillout="1" year="2030">0.5</demand-adjust>'
        f"</linked-ghg-policy></region>"
        for i in range(126)
    )
    _write(config.PATHS.policy_dir / "globalUCT_price_adj_1_CN.xml",
           f"<scenario><world>{regions}</world></scenario>")
    client = _client()
    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    item = next(i for i in listing if i["id"] == "policy:globalUCT_price_adj_1_CN.xml")
    assert item["type"] == "uct"
    assert item["markets"] == [{"name": "CO2_LTG", "kind": "link", "gas": "CO2"}]
    assert item["years"] == []
    series = client.get(f"/api/profiles/{profile}/policies/series",
                        params={"id": "policy:globalUCT_price_adj_1_CN.xml"})
    assert series.status_code == 200
    assert series.json()["data"]["markets"] == []
    assert b"0.125" not in series.content


# ---------------------------------------------------------------------------
# Active markets / declarations / consumers / province status
# ---------------------------------------------------------------------------


def test_markets_separate_declarations_consumers_and_provincial_status(profile):
    response = _client().get(f"/api/profiles/{profile}/markets")
    assert response.status_code == 200
    items = response.json()["data"]["items"]

    co2_ltg = _find(items, "CO2_LTG")
    assert co2_ltg["status"] == "partial"
    # AH and USA both link to CO2_LTG; the old first-evidence scan stopped at
    # AH and silently dropped USA.  linked_regions must be complete even
    # though only AH/BJ are provinces in the provincial classification.
    assert co2_ltg["linked_regions"] == ["AH", "USA"]
    assert co2_ltg["unlinked_provinces"] == ["BJ"]
    assert co2_ltg["not_applicable_provinces"] == []
    assert any(c["region"] == "AH" and c["via"] == "linked-ghg-policy"
               and c["file"] == "input/policy/provincial_co2_links_2025.xml"
               for c in co2_ltg["consumers"])
    assert "input/policy/carbon_tax_10_5.xml" in co2_ltg["declared_in"]
    assert "input/policy/provincial_co2_links_2025.xml" in co2_ltg["declared_in"]
    # The target-runner only asks for the market name; it is not a declaration.
    assert "input/policy/forcing_target_4p5.xml" not in co2_ltg["declared_in"]

    # A declaration alone is not a connection.
    near = _find(items, "CO2_NearTerm")
    assert near["status"] == "unlinked"
    assert near["consumers"] == []
    assert near["declared_in"] == ["input/policy/near_term.xml"]

    # Built-in CO2 and custom CO2_LTG must remain distinct; built-in CO2 has
    # consumers but is not expected to have province-local CO2_LTG links.
    co2 = _find(items, "CO2")
    assert co2["status"] == "linked"
    assert co2["consumers"][0]["region"] == "China"
    assert co2["not_applicable_provinces"] == ["AH", "BJ"]
    assert co2["unlinked_provinces"] == []
    assert co2["declared_in"] == []
    assert "CO2" != co2_ltg["name"]

    external = _find(items, "CO2_EXT")
    assert external["status"] == "unlinked"
    assert external["declared_in"] and external["declared_in"][0].endswith("external_policy.xml")
    assert not any(item["name"] == "CO2_OFF" for item in items)


def test_markets_aggregate_every_enabled_component_and_region(profile):
    extra = config.PATHS.extra_dir
    _write(extra / "neutral_a.xml", """<scenario><world>
      <region name="YN"><CO2 name="CO2"/><ctax-input name="CO2_X">1</ctax-input></region>
      <region name="GZ"><CO2 name="CO2"/><ctax-input name="CO2_X">1</ctax-input></region>
    </world></scenario>""")
    _write(extra / "neutral_b.xml", """<scenario><world>
      <region name="CQ"><CO2 name="CO2"/><ctax-input name="CO2_X">1</ctax-input></region>
    </world></scenario>""")
    declaration = _write(config.PATHS.policy_dir / "neutral_decl.xml", """<scenario><world>
      <region name="China"><ghgpolicy name="CO2_X"><market>global</market></ghgpolicy></region>
    </world></scenario>""")
    _add_component(profile, "neutral_a", str(extra / "neutral_a.xml"))
    _add_component(profile, "neutral_b", str(extra / "neutral_b.xml"))
    _add_component(profile, "neutral_decl", str(declaration))

    items = _client().get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    co2_x = _find(items, "CO2_X")
    assert {item["region"] for item in co2_x["consumers"]} == {"YN", "GZ", "CQ"}
    assert set(co2_x["declared_in"]) == {
        "input/policy/mixed.xml", "input/policy/neutral_decl.xml",
    }
    assert co2_x["status"] == "linked"

    # The built-in CO2 fast scan must not stop after the first region/file.
    co2 = _find(items, "CO2")
    assert {"China", "YN", "GZ", "CQ"} <= {item["region"] for item in co2["consumers"]}


def test_markets_apply_link_delete_and_override_but_keep_effective_consumers(profile):
    base = _write(config.PATHS.policy_dir / "link_base.xml", """<scenario><world>
      <region name="AH"><linked-ghg-policy name="TEMP_AH"><policy-name>CO2</policy-name>
        <linked-policy>CO2_TEMP</linked-policy><start-year>2025</start-year></linked-ghg-policy></region>
      <region name="GZ"><linked-ghg-policy name="TEMP_GZ"><policy-name>CO2</policy-name>
        <linked-policy>CO2_TEMP</linked-policy><start-year>2025</start-year></linked-ghg-policy></region>
      <region name="BJ"><linked-ghg-policy name="TEMP_BJ"><policy-name>CO2</policy-name>
        <linked-policy>CO2_TEMP</linked-policy><start-year>2025</start-year></linked-ghg-policy></region>
    </world></scenario>""")
    late = _write(config.PATHS.policy_dir / "link_late.xml", """<scenario><world>
      <region name="GZ"><linked-ghg-policy name="TEMP_GZ" delete="1">
        <linked-policy>CO2_TEMP</linked-policy></linked-ghg-policy></region>
      <region name="BJ"><linked-ghg-policy name="TEMP_BJ"><policy-name>CO2</policy-name>
        <linked-policy>CO2_OTHER</linked-policy><start-year>2025</start-year></linked-ghg-policy></region>
    </world></scenario>""")
    _add_component(profile, "link_base", str(base))
    _add_component(profile, "link_late", str(late))

    items = _client().get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    temp = _find(items, "CO2_TEMP")
    assert [item["region"] for item in temp["consumers"]] == ["AH"]
    other = _find(items, "CO2_OTHER")
    assert [item["region"] for item in other["consumers"]] == ["BJ"]


def test_region_delete_is_detected_and_drops_direct_consumers(profile):
    extra = config.PATHS.extra_dir
    data = _write(extra / "region_data.xml", """<scenario><world>
      <region name="YN"><CO2 name="CO2"/></region>
      <region name="GZ"><CO2 name="CO2"/></region>
    </world></scenario>""")
    deletion = _write(extra / "delete_region.xml",
                      '<scenario><world><region name="GZ" delete="1"/></world></scenario>')
    _add_component(profile, "region_data", str(data))
    _add_component(profile, "delete_region", str(deletion))
    items = _client().get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    regions = {item["region"] for item in _find(items, "CO2")["consumers"]}
    assert "YN" in regions
    assert "GZ" not in regions


def test_policy_detection_requires_real_nodes_beyond_the_first_256k(profile):
    extra = config.PATHS.extra_dir
    long_comment = "x" * 275_000
    late = _write(extra / "neutral_late.xml", (
        f'<?xml version="1.0" encoding="UTF-8"?><!--{long_comment}--><scenario><world>'
        '<region name="LATE"><ghgpolicy name="CO2_LATE"><market>global</market>'
        "</ghgpolicy></region></world></scenario>"
    ))
    fake = _write(extra / "neutral_carbon_tax_story.xml", (
        '<scenario><!-- <ghgpolicy name="CO2_FAKE"><fixedTax year="2025">9</fixedTax>'
        "</ghgpolicy> --><world><region name=\"R\"><socio/></region></world></scenario>"
    ))
    _add_component(profile, "neutral_late", str(late))
    _add_component(profile, "neutral_fake", str(fake))

    client = _client()
    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    late_item = next(i for i in listing if i["name"] == "neutral_late")
    assert late_item["markets"] == [{"name": "CO2_LATE", "kind": "declaration", "gas": "CO2"}]
    assert not any(i["name"] == "neutral_carbon_tax_story" for i in listing)

    items = client.get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    market = _find(items, "CO2_LATE")
    assert market["declared_in"] == ["input/extra/neutral_late.xml"]
    assert not any(item["name"] == "CO2_FAKE" for item in items)


def test_duplicate_elements_do_not_hide_later_regions(profile):
    extra = config.PATHS.extra_dir
    duplicates = "".join('<CO2 name="CO2"/><ctax-input name="CO2_DUP">1</ctax-input>'
                         for _ in range(5000))
    path = _write(extra / "dup_data.xml", (
        "<scenario><world><region name=\"China\">"
        '<ghgpolicy name="CO2_DUP"><market>global</market></ghgpolicy>'
        f"</region><region name=\"R1\">{duplicates}</region>"
        '<region name="R2"><CO2 name="CO2"/><ctax-input name="CO2_DUP">1</ctax-input></region>'
        "</world></scenario>"
    ))
    _add_component(profile, "dup_data", str(path))
    items = _client().get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    co2 = _find(items, "CO2")
    dup = _find(items, "CO2_DUP")
    assert {"R1", "R2"} <= {item["region"] for item in co2["consumers"]}
    assert {"R1", "R2"} <= {item["region"] for item in dup["consumers"]}


def test_markets_cache_hit_and_file_change_invalidation(profile, monkeypatch):
    client = _client()
    policy_markets.clear_cache()
    calls = {"n": 0}
    original = policy_markets._build_markets

    def counted(context):
        calls["n"] += 1
        return original(context)

    monkeypatch.setattr(policy_markets, "_build_markets", counted)
    first = client.get(f"/api/profiles/{profile}/markets")
    assert first.status_code == 200
    assert calls["n"] == 1
    second = client.get(f"/api/profiles/{profile}/markets")
    assert second.status_code == 200
    assert calls["n"] == 1
    assert second.json() == first.json()

    link = config.PATHS.policy_dir / "provincial_co2_links_2025.xml"
    _write(link, """<scenario><world>
      <region name="AH"><ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>
        <linked-ghg-policy name="CO2_LongTerm_Link"><policy-name>CO2</policy-name><linked-policy>CO2_LTG</linked-policy>
          <start-year>2025</start-year></linked-ghg-policy></region>
      <region name="BJ"><ghgpolicy name="CO2_LTG"><market>global</market></ghgpolicy>
        <linked-ghg-policy name="CO2_LongTerm_Link"><policy-name>CO2</policy-name><linked-policy>CO2_LTG</linked-policy>
          <start-year>2025</start-year></linked-ghg-policy></region>
    </world></scenario>""")
    third = client.get(f"/api/profiles/{profile}/markets")
    assert third.status_code == 200
    assert calls["n"] == 2
    # USA comes from the enabled 2025_target_finder.xml link and must remain;
    # the provincial fields only classify AH/BJ.
    assert _find(third.json()["data"]["items"], "CO2_LTG")["linked_regions"] == ["AH", "BJ", "USA"]


def test_markets_index_scans_each_file_once_and_expires_on_stat_change(profile, monkeypatch):
    extra = config.PATHS.extra_dir
    neutral = _write(extra / "cache_neutral.xml", """<scenario><world>
      <region name="R1"><CO2 name="CO2"/></region>
    </world></scenario>""")
    _add_component(profile, "cache_neutral", str(neutral))
    policy_markets.clear_cache()

    calls: list[str] = []
    original = policy_markets._scan_market_facts

    def counted(path, markets, later_deletes, **kwargs):
        calls.append(str(path))
        return original(path, markets, later_deletes, **kwargs)

    monkeypatch.setattr(policy_markets, "_scan_market_facts", counted)
    client = _client()
    first = client.get(f"/api/profiles/{profile}/markets")
    assert first.status_code == 200
    first_calls = list(calls)
    assert first_calls
    # The default catalogue has no standard-only names that require a follow-up.
    assert len(set(first_calls)) == len(first_calls)

    second = client.get(f"/api/profiles/{profile}/markets")
    assert second.status_code == 200
    assert calls == first_calls  # complete cached response: no re-scan

    # Size change: the per-file index and the response cache must expire.
    _write(neutral, """<scenario><world>
      <region name="R1"><CO2 name="CO2"/></region>
      <region name="R2"><CO2 name="CO2"/></region>
    </world></scenario>""")
    third = client.get(f"/api/profiles/{profile}/markets")
    assert third.status_code == 200
    assert len(calls) > len(first_calls)
    assert "R2" in {item["region"] for item in _find(third.json()["data"]["items"], "CO2")["consumers"]}
    after_size_calls = len(calls)

    # Same size, new mtime and different content: still a new cache key.
    stat = neutral.stat()
    _write(neutral, """<scenario><world>
      <region name="R3"><CO2 name="CO2"/></region>
      <region name="R2"><CO2 name="CO2"/></region>
    </world></scenario>""")
    os.utime(neutral, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    fourth = client.get(f"/api/profiles/{profile}/markets")
    assert fourth.status_code == 200
    assert len(calls) > after_size_calls
    regions = {item["region"] for item in _find(fourth.json()["data"]["items"], "CO2")["consumers"]}
    assert "R3" in regions and "R1" not in regions


def test_policy_parse_cache_hit_and_change_invalidation(profile, monkeypatch):
    client = _client()
    policy_markets.clear_cache()
    calls = {"n": 0}
    original = policy_markets._parse_policy_file

    def counted(path):
        calls["n"] += 1
        return original(path)

    monkeypatch.setattr(policy_markets, "_parse_policy_file", counted)
    assert client.get(f"/api/profiles/{profile}/policies").status_code == 200
    first_count = calls["n"]
    assert first_count > 0
    assert client.get(f"/api/profiles/{profile}/policies").status_code == 200
    assert calls["n"] == first_count

    _write(config.PATHS.policy_dir / "near_term.xml", """<scenario><world><region name="AH">
      <ghgpolicy name="CO2_NearTerm"><market>global</market></ghgpolicy>
      <ghgpolicy name="CO2_NearTerm_2"><market>global</market></ghgpolicy>
    </region></world></scenario>""")
    assert client.get(f"/api/profiles/{profile}/policies").status_code == 200
    assert calls["n"] == first_count + 1


def test_config_disable_delete_and_profile_isolation(profile):
    client = _client()
    _remove_component(profile, "policy_3")
    items = client.get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    assert not any(item["name"] == "CO2_NearTerm" for item in items)
    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    near = next(i for i in listing if i["id"] == "policy:near_term.xml")
    assert near["enabled"] is False

    # A second profile must not see the first profile's overlay.
    other = profiles.create_profile("b5-policy-other")["id"]
    overlay = profiles.overlay_path(profile, "policy", "carbon_tax_10_5.xml")
    _write(overlay, """<scenario><world><region name="China">
      <ghgpolicy name="CO2_LTG"><market>global</market><price-unit>USD/tC</price-unit>
        <fixedTax year="2025">123</fixedTax>
      </ghgpolicy></region></world></scenario>""")
    first_series = client.get(f"/api/profiles/{profile}/policies/series",
                              params={"id": "policy:carbon_tax_10_5.xml"}).json()["data"]["markets"]
    other_series = client.get(f"/api/profiles/{other}/policies/series",
                              params={"id": "policy:carbon_tax_10_5.xml"}).json()["data"]["markets"]
    assert first_series[0]["points"] == [{"year": 2025, "value": 123}]
    assert other_series[0]["points"] == [
        {"year": 2025, "value": 10}, {"year": 2030, "value": 12.5},
    ]

    # Deleting a policy file is visible and produces a Chinese 404.
    (config.PATHS.policy_dir / "near_term.xml").unlink()
    assert not any(i["id"] == "policy:near_term.xml"
                   for i in client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"])
    missing = client.get(f"/api/profiles/{profile}/policies/series", params={"id": "policy:near_term.xml"})
    assert missing.status_code == 404
    assert "未找到当前 Profile 的政策文件" in missing.json()["detail"]


# ---------------------------------------------------------------------------
# LAN / errors / scanner breadth
# ---------------------------------------------------------------------------


def test_lan_clients_can_read_and_unknown_ids_get_chinese_errors(profile):
    remote = TestClient(api.app, client=("192.168.1.77", 50000))
    listing = remote.get(f"/api/profiles/{profile}/policies")
    assert listing.status_code == 200
    assert listing.json()["data"]["items"]
    assert remote.get(f"/api/profiles/{profile}/markets").status_code == 200

    unknown = remote.get(f"/api/profiles/{profile}/policies/series", params={"id": "policy:missing.xml"})
    assert unknown.status_code == 404
    assert "未找到当前 Profile 的政策文件" in unknown.json()["detail"]
    empty = remote.get(f"/api/profiles/{profile}/policies/series", params={"id": " "})
    assert empty.status_code == 400
    assert "政策 id 不能为空" in empty.json()["detail"]
    traversal = remote.get(f"/api/profiles/{profile}/policies/series", params={"id": "../../config.xml"})
    assert traversal.status_code == 404


def test_scan_market_consumers_collects_more_than_the_preflight_sample_limit(tmp_path: Path):
    regions = "".join(
        f'<region name="R{i:02d}"><linked-ghg-policy name="CO2_LongTerm_Link">'
        f"<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>"
        f"</linked-ghg-policy></region>"
        for i in range(15)
    )
    path = _write(tmp_path / "many_links.xml", f"<scenario><world>{regions}</world></scenario>")
    scan = preflight.scan_market_consumers(path, "CO2_LTG")
    assert scan["evidence_count"] == 15
    assert len(scan["evidence"]) == 15
    assert {item["region"] for item in scan["evidence"]} == {f"R{i:02d}" for i in range(15)}



def _market_component(profile: str, name: str, regions: str) -> Path:
    path = _write(config.PATHS.baseline_xml / f"{name}.xml",
                  f"<scenario><world>{regions}</world></scenario>")
    _add_component(profile, name, str(path))
    return path


def _market_items(client: TestClient, profile: str) -> list[dict]:
    response = client.get(f"/api/profiles/{profile}/markets")
    assert response.status_code == 200
    return response.json()["data"]["items"]


@pytest.mark.parametrize(("tag", "market"), [("ctax-input", "CO2_X"), ("Non-CO2", "CO2_X"), ("CO2", "CO2")])
def test_markets_apply_direct_tombstones_by_technology_and_period(profile, tag, market):
    def region(name, *, technology="coal", year=2030, delete=False):
        flag = ' delete="1"' if delete else ""
        return (
            f'<region name="{name}"><supplysector name="power"><subsector name="thermal">'
            f'<technology name="{technology}"><period year="{year}">'
            f'<{tag} name="{market}"{flag}/></period></technology></subsector></supplysector></region>'
        )

    early = _market_component(profile, "direct_early", region("EARLY") + region("KEPT"))
    _market_component(profile, "direct_other_year", region("KEPT", year=2035))
    _market_component(profile, "direct_other_tech", region("KEPT", technology="gas"))
    _market_component(profile, "direct_delete", region("EARLY", delete=True)
                      + region("KEPT", delete=True) + region("TOMBSTONE_ONLY", delete=True))
    client = _client()

    def effective():
        item = _find(_market_items(client, profile), market)
        return {c["file"] for c in item["consumers"] if c["region"] == "KEPT"}, item["linked_regions"]

    sources, regions = effective()
    assert sources == {"input/gcamdata/xml/direct_other_year.xml", "input/gcamdata/xml/direct_other_tech.xml"}
    assert "EARLY" not in regions and "TOMBSTONE_ONLY" not in regions

    # Replaying the same physical file at its later load position restores its inputs.
    _add_component(profile, "direct_replay", str(early))
    sources, regions = effective()
    assert sources == {
        "input/gcamdata/xml/direct_early.xml", "input/gcamdata/xml/direct_other_year.xml",
        "input/gcamdata/xml/direct_other_tech.xml",
    }
    assert "EARLY" in regions and "TOMBSTONE_ONLY" not in regions


def test_public_market_removes_large_source_with_one_co2_leaf(profile):
    path = _market_component(
        profile, "one_leaf", '<region name="ONLY_TECH"><technology name="sole"><period year="2030">'
        + " " * (4 * 1024 * 1024) + '<CO2 name="CO2"/></period></technology></region>',
    )
    label = "input/gcamdata/xml/one_leaf.xml"
    client = _client()

    def evidence():
        market = _find(_market_items(client, profile), "CO2")
        return [c["region"] for c in market["consumers"] if c["file"] == label]

    assert path.stat().st_size > 4 * 1024 * 1024
    assert evidence() == ["ONLY_TECH"]
    _market_component(profile, "remove_one_leaf", '<region name="ONLY_TECH"><technology name="sole" delete="1"/></region>')
    policy_markets.clear_cache()
    assert evidence() == []


def test_public_market_matches_normalized_name_in_all_xml_attribute_spellings(profile):
    _market_component(profile, "space_standard", '<region name="DECLARE"><renewable-standard name="Shared Market"/></region>')
    _market_component(profile, "ordinary", '<region name="FIRST"><ctax-input name="Shared Market"/></region>')
    _market_component(profile, "normalized", "<region name='SECOND'><ctax-input note='>' name = 'Shared\tMarket'/></region>")
    item = _find(_market_items(_client(), profile), "Shared Market")
    assert item["linked_regions"] == ["FIRST", "SECOND"]


def test_running_model_uses_synchronous_market_scans(profile, monkeypatch):
    big = _market_component(profile, "running_model", " " * (16 * 1024**2) + '<region name="ACTIVE"><CO2 name="CO2"/></region>')
    calls = []
    original = policy_markets._read_market_xml

    def check(path, markets):
        if path == big:
            calls.append(threading.current_thread().name)
        return original(path, markets)

    monkeypatch.setattr(pm_index, "model_running", lambda: True)
    monkeypatch.setattr(policy_markets, "_read_market_xml", check)
    assert "ACTIVE" in _find(_market_items(_client(), profile), "CO2")["linked_regions"]
    assert len(calls) == 1 and not calls[0].startswith("b5-market-xml")


@pytest.mark.parametrize("padding", [0, 4 * 1024 * 1024 + 1])
@pytest.mark.parametrize(
    ("tag", "market", "delete_level"),
    [("CO2", "CO2", "technology"), ("Non-CO2", "CO2_X", "period"),
     ("ctax-input", "CO2_X", "sector"), ("CO2", "CO2", "region")],
)
def test_public_market_tombstones_preserve_membership_and_order(profile, padding, tag, market, delete_level):
    def region(name, technology, consumer):
        return (f'<region name="{name}"><supplysector name="power">'
                f'<technology name="{technology}"><period year="2030">'
                f'{consumer}</period></technology></supplysector></region>')

    def delete(name, technology):
        if delete_level == "region":
            return f'<region name="{name}" delete="1"/>'
        if delete_level == "sector":
            return (f'<region name="{name}"><supplysector name="power" delete="1"/></region>')
        if delete_level == "period":
            return region(name, technology, "").replace('year="2030"', "year='02030' delete = ' Yes '")
        return region(name, technology, "").replace(f'name="{technology}"', f"name = '{technology}' delete = '1'")

    consumer = f'<{tag} name="{market}"/>'
    mixed = f"<{tag}\n note='> in attribute'   name = ' {market} '/>"
    source = _market_component(profile, "large_exact", " " * padding +
                               region("TECH", "coal", consumer) + region("OTHER", "gas", mixed) +
                               region("TECH", "gas", mixed) + region("SOLE", "coal", consumer))
    label = "input/gcamdata/xml/large_exact.xml"

    def regions(client):
        item = _find(_market_items(client, profile), market)
        return [c["region"] for c in item["consumers"] if c["file"] == label]

    client = _client()
    assert regions(client) == ["TECH", "OTHER", "SOLE"]
    tombstone = _market_component(profile, "large_exact_delete", delete("SOLE", "coal") + delete("TECH", "coal"))
    expected = ["OTHER", "TECH"] if delete_level in {"technology", "period"} else ["OTHER"]
    assert regions(client) == expected
    policy_markets.clear_cache()
    assert regions(client) == expected
    # Reordering the same physical component sequence changes the effective
    # result. The source also previously covered the opposite deletion mask.
    _remove_component(profile, "large_exact")
    _add_component(profile, "large_exact_replay", str(source))
    assert regions(client) == ["TECH", "OTHER", "SOLE"]
    assert tombstone.is_file()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "iso-8859-1"])
def test_public_market_xml_syntax_cannot_create_or_hide_evidence(profile, encoding):
    source = config.PATHS.baseline_xml / "odd_syntax.xml"
    xml = f"""<?xml version='1.0' encoding='{encoding}'?>
    <scenario xmlns:m='urn:fixture'><world>
      <!-- <region name='COMMENT'><CO2 name='CO2'/></region> -->
      <note><![CDATA[<region name='CDATA'><CO2 name='CO2'/></region>]]></note>
      <ghgpolicy name='DECLARATION'><region name='DECLARATION'><CO2 name='CO2'/></region></ghgpolicy>
      <region name='FIRST'><CO2 name="CO2"/></region>
      <m:region name = ' Café '><region><m:CO2 note='>' name = ' C&#79;2 '/></region></m:region>
      <region name = 'MIXED' > <CO2\tname = ' CO2 '/> </region >
      <region name='BAD'><CO2 name='CO2e'/><CO2e name='CO2'/></region>
      <CO2 name='CO2'/>
    </world></scenario>"""
    source.write_bytes(xml.encode(encoding))
    _add_component(profile, "odd_syntax", str(source))
    item = _find(_market_items(_client(), profile), "CO2")
    evidence = [c for c in item["consumers"] if c["file"].endswith("/odd_syntax.xml")]
    assert [(c["region"], c["via"]) for c in evidence] == [
        ("FIRST", "CO2"), ("Café", "CO2"), ("MIXED", "CO2"), ("global", "CO2"),
    ]


def test_public_market_ignores_unrelated_mask_without_rescanning_source(profile, monkeypatch):
    source = _market_component(profile, "untouched", '<region name="HERE"><CO2 name="CO2"/></region>')
    client = _client()
    markets = _market_items(client, profile)
    original = policy_markets._scan_market_facts

    def scan(path, markets, later_deletes, **kwargs):
        assert path != source, "unrelated tombstone forced a new source scan"
        return original(path, markets, later_deletes, **kwargs)

    monkeypatch.setattr(policy_markets, "_scan_market_facts", scan)
    _market_component(profile, "irrelevant_delete", '<region name="ELSEWHERE" delete="1"/>')
    assert _market_items(client, profile) == markets


def test_markets_direct_ancestor_deletes_and_rebuild_do_not_revive_old_evidence(profile):
    _market_component(profile, "direct_before", """<region name="REBUILT">
      <CO2 name="CO2"/><ctax-input name="CO2_X"/>
    </region><region name="TECH">
      <supplysector name="power"><subsector name="thermal"><technology name="coal">
        <period year="2030"><ctax-input name="CO2_X"/></period>
        <period year="2035"><ctax-input name="CO2_X"/></period>
      </technology></subsector></supplysector>
    </region>""")
    later = _market_component(profile, "direct_rebuilt", """<region name="REBUILT" delete="true">
      <Non-CO2 name="CO2_X"/>
    </region><region name="REBUILT"><CO2 name="CO2"/></region>
    <region name="TECH"><supplysector name="power"><subsector name="thermal">
      <technology name="coal" delete="1"><period year="2030"><CO2 name="CO2"/>
      </period></technology>
      <technology name="coal"><period year="2030"><ctax-input name="CO2_X"/></period></technology>
    </subsector></supplysector></region>
    <region name="LOCAL_ONLY"><ctax-input name="CO2_X"/></region>
    <region name="LOCAL_ONLY"><ctax-input name="CO2_X" delete="1"/></region>""")
    # Larger than the legacy policy-candidate cutoff for delete-only files.
    _write(later, f'<!--{"x" * 1_048_576}-->' + later.read_text(encoding="utf-8"))
    client = _client()

    def evidence(market):
        return {(c["region"], c["via"], c["file"])
                for c in _find(_market_items(client, profile), market)["consumers"]
                if c["region"] in {"REBUILT", "TECH", "LOCAL_ONLY"}}

    label = "input/gcamdata/xml/direct_rebuilt.xml"
    assert evidence("CO2") == {("REBUILT", "CO2", label)}
    assert evidence("CO2_X") == {("TECH", "ctax-input", label)}

    # A same-size edit disables the technology tombstone on the next request.
    stat = later.stat()
    original = later.read_text(encoding="utf-8")
    previous = '<technology name="coal" delete="1"><period year="2030"><CO2 name="CO2"/>'
    replacement = '<technology name="coal" delete="0"><period year="2030"><CO2 name="CO2"/>'
    assert previous in original
    _write(later, original.replace(previous, replacement))
    os.utime(later, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    assert later.stat().st_size == stat.st_size
    assert evidence("CO2") == {("REBUILT", "CO2", label), ("TECH", "CO2", label)}
    assert evidence("CO2_X") == {("TECH", "ctax-input", label),
                                ("TECH", "ctax-input", "input/gcamdata/xml/direct_before.xml")}


@pytest.mark.parametrize("tag", ["policy-portfolio-standard", "renewable-portfolio-standard", "renewable-standard"])
def test_markets_merge_standard_declarations_without_changing_file_series(profile, tag):
    def standard(name, value):
        return f'<{tag} name="{name}"><constraint year="2030">{value}</constraint></{tag}>'

    early = _market_component(profile, "standard_early", '<region name="YY">'
                              + standard("RPS_TEST", 11) + standard("RPS_SHARED", 12) + '</region>')
    _market_component(profile, "standard_other", '<region name="ZZ">' + standard("RPS_SHARED", 21) + '</region>')
    client = _client()
    early_label = "input/gcamdata/xml/standard_early.xml"
    other_label = "input/gcamdata/xml/standard_other.xml"
    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    early_id = next(item["id"] for item in listing if item["path"] == early_label)
    assert _find(_market_items(client, profile), "RPS_SHARED")["declared_in"] == [early_label, other_label]

    _market_component(profile, "standard_delete", f'<region name="YY">'
                      f'<{tag} name="RPS_TEST" delete="1"/><{tag} name="RPS_SHARED" delete="1"/>'
                      '</region>')
    items = _market_items(client, profile)
    assert "RPS_TEST" not in {item["name"] for item in items}
    assert _find(items, "RPS_SHARED")["declared_in"] == [other_label]
    series = client.get(f"/api/profiles/{profile}/policies/series", params={"id": early_id})
    assert series.status_code == 200
    assert _find(series.json()["data"]["markets"], "RPS_TEST")["points"] == [{"year": 2030, "value": 11}]

    _add_component(profile, "standard_replay", str(early))
    assert _find(_market_items(client, profile), "RPS_TEST")["declared_in"] == [early_label]
    _market_component(profile, "standard_override", '<region name="YY">' + standard("RPS_TEST", 31) + '</region>')
    assert _find(_market_items(client, profile), "RPS_TEST")["declared_in"] == [
        "input/gcamdata/xml/standard_override.xml",
    ]

    _market_component(profile, "standard_region_delete", '<region name="YY" delete="1">'
                      + standard("RPS_DELETED_PAYLOAD", 32) + '</region>')
    _market_component(profile, "standard_region_rebuilt", '<region name="YY">'
                      + standard("RPS_NEW", 41) + standard("RPS_TRANSIENT", 42)
                      + f'<{tag} name="RPS_TRANSIENT" delete="1"/></region>')
    items = _market_items(client, profile)
    assert {"RPS_TEST", "RPS_DELETED_PAYLOAD", "RPS_TRANSIENT"}.isdisjoint(item["name"] for item in items)
    assert _find(items, "RPS_SHARED")["declared_in"] == [other_label]
    assert _find(items, "RPS_NEW")["declared_in"] == ["input/gcamdata/xml/standard_region_rebuilt.xml"]


# ---------------------------------------------------------------------------
# Persistent index: lazy catalogue, restart/scenario reuse, invalidation
# ---------------------------------------------------------------------------


def _clone_profile(source_pid: str, name: str) -> str:
    pid = profiles.create_profile(name)["id"]
    (profiles.profile_dir(pid) / "config.xml").write_bytes(
        (profiles.profile_dir(source_pid) / "config.xml").read_bytes()
    )
    return pid


def test_policies_uses_persistent_probe_and_catalogue_without_building_markets(profile, monkeypatch):
    policy_markets.clear_cache()
    preflight.clear_cache()
    provincial_carbon.clear_cache()
    pm_index.clear_memory_cache()
    pm_index.reset_stats()

    probes: list[str] = []
    parses: list[str] = []
    original_probe = policy_markets._scan_policy_presence
    original_parse = policy_markets._parse_policy_file

    def counted_probe(path):
        probes.append(str(path))
        return original_probe(path)

    def counted_parse(path):
        parses.append(str(path))
        return original_parse(path)

    def forbidden_scan(*_args, **_kwargs):
        raise AssertionError("policies must not run provincial component scans")

    def forbidden_markets(_context):
        raise AssertionError("policies must not build the market inventory")

    monkeypatch.setattr(policy_markets, "_scan_policy_presence", counted_probe)
    monkeypatch.setattr(policy_markets, "_parse_policy_file", counted_parse)
    monkeypatch.setattr(provincial_carbon, "_scan_file", forbidden_scan)
    monkeypatch.setattr(policy_markets, "_build_markets", forbidden_markets)

    client = _client()
    first = client.get(f"/api/profiles/{profile}/policies")
    assert first.status_code == 200
    assert probes and parses
    probe_count, parse_count = len(probes), len(parses)

    # Same process: in-memory catalogue/probe reuse.
    second = client.get(f"/api/profiles/{profile}/policies")
    assert second.status_code == 200
    assert second.json() == first.json()
    assert len(probes) == probe_count and len(parses) == parse_count

    # Simulated process restart: only the on-disk index remains.
    policy_markets.clear_cache()
    pm_index.clear_memory_cache()
    third = client.get(f"/api/profiles/{profile}/policies")
    assert third.status_code == 200
    assert third.json() == first.json()
    assert len(probes) == probe_count and len(parses) == parse_count
    assert pm_index.stats()["disk_hits"] > 0


def test_markets_restart_and_same_component_scenario_reuse_disk_index(profile, monkeypatch):
    policy_markets.clear_cache()
    preflight.clear_cache()
    provincial_carbon.clear_cache()
    pm_index.clear_memory_cache()

    market_calls: list[str] = []
    probe_calls: list[str] = []
    province_calls: list[str] = []
    original_market = policy_markets._scan_market_facts
    original_probe = policy_markets._scan_policy_presence
    original_scan = provincial_carbon._scan_file

    def counted_market(path, markets, later_deletes, **kwargs):
        market_calls.append(str(path))
        return original_market(path, markets, later_deletes, **kwargs)

    def counted_probe(path):
        probe_calls.append(str(path))
        return original_probe(path)

    def counted_scan(path, label):
        if str(label) == Path(path).name:
            province_calls.append(str(path))
        return original_scan(path, label)

    monkeypatch.setattr(policy_markets, "_scan_market_facts", counted_market)
    monkeypatch.setattr(policy_markets, "_scan_policy_presence", counted_probe)
    monkeypatch.setattr(provincial_carbon, "_scan_file", counted_scan)

    client = _client()
    first = client.get(f"/api/profiles/{profile}/markets")
    assert first.status_code == 200
    first_market = list(market_calls)
    first_probes = list(probe_calls)
    first_province = list(province_calls)
    assert first_market and first_probes and first_province

    # Simulated process restart: all per-file facts come back from disk.
    policy_markets.clear_cache()
    preflight.clear_cache()
    provincial_carbon.clear_cache()
    pm_index.clear_memory_cache()
    second = client.get(f"/api/profiles/{profile}/markets")
    assert second.status_code == 200
    assert second.json() == first.json()
    assert market_calls == first_market
    assert probe_calls == first_probes
    assert province_calls == first_province

    # A sibling scenario with the same physical components (different profile
    # id/overlay lookup) must reuse the same per-file records.
    other = _clone_profile(profile, "b5-perf-other")
    policy_markets.clear_cache()
    provincial_carbon.clear_cache()
    pm_index.clear_memory_cache()
    third = client.get(f"/api/profiles/{other}/markets")
    assert third.status_code == 200
    assert third.json()["data"]["items"] == first.json()["data"]["items"]
    assert market_calls == first_market
    assert probe_calls == first_probes
    assert province_calls == first_province


def test_one_changed_file_rewrites_only_its_index_record(profile):
    client = _client()
    assert client.get(f"/api/profiles/{profile}/markets").status_code == 200

    near = config.PATHS.policy_dir / "near_term.xml"
    carbon = config.PATHS.policy_dir / "carbon_tax_10_5.xml"
    near_index = pm_index.index_file(near)
    carbon_index = pm_index.index_file(carbon)
    assert near_index.is_file() and carbon_index.is_file()
    near_mtime = near_index.stat().st_mtime_ns
    carbon_mtime = carbon_index.stat().st_mtime_ns
    time.sleep(0.02)

    stat = near.stat()
    _write(near, """<scenario><world><region name="AH">
      <ghgpolicy name="CO2_NearTerm"><market>global</market></ghgpolicy>
    </region><region name="BJ">
      <ghgpolicy name="CO2_NearTerm"><market>global</market></ghgpolicy>
    </region></world></scenario>""")
    os.utime(near, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))

    policy_markets.clear_cache()
    provincial_carbon.clear_cache()
    assert client.get(f"/api/profiles/{profile}/markets").status_code == 200
    assert near_index.stat().st_mtime_ns > near_mtime
    assert carbon_index.stat().st_mtime_ns == carbon_mtime

    listing = client.get(f"/api/profiles/{profile}/policies").json()["data"]["items"]
    near_item = next(item for item in listing if item["id"] == "policy:near_term.xml")
    assert near_item["markets"] == [
        {"name": "CO2_NearTerm", "kind": "declaration", "gas": "CO2"},
    ]
    assert near_item["regions"] == ["AH", "BJ"]


def test_corrupt_and_version_expired_index_records_rebuild(profile):
    client = _client()
    first = client.get(f"/api/profiles/{profile}/markets")
    assert first.status_code == 200

    policy = config.PATHS.policy_dir / "carbon_tax_10_5.xml"
    record = pm_index.index_file(policy)
    assert record.is_file()

    record.write_text("{ this is not json", encoding="utf-8")
    policy_markets.clear_cache()
    pm_index.clear_memory_cache()
    rebuilt = client.get(f"/api/profiles/{profile}/markets")
    assert rebuilt.status_code == 200
    assert rebuilt.json() == first.json()
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["version"] == pm_index.FORMAT_VERSION
    assert payload["path"] == pm_index.canonical_path(policy)

    # A later-version record is ignored rather than trusted.
    payload["version"] = pm_index.FORMAT_VERSION + 1
    payload["sections"] = {"catalogue": {"poisoned": True}}
    record.write_text(json.dumps(payload), encoding="utf-8")
    policy_markets.clear_cache()
    pm_index.clear_memory_cache()
    recovered = client.get(f"/api/profiles/{profile}/policies")
    assert recovered.status_code == 200
    item = next(i for i in recovered.json()["data"]["items"] if i["id"] == "policy:carbon_tax_10_5.xml")
    assert item["markets"] == [{"name": "CO2_LTG", "kind": "tax", "gas": "CO2"}]
    repaired = json.loads(record.read_text(encoding="utf-8"))
    assert repaired["version"] == pm_index.FORMAT_VERSION
    assert repaired["sections"]["catalogue"]["markets"] == [
        {"name": "CO2_LTG", "kind": "tax", "gas": "CO2"},
    ]


def test_damaged_section_shape_returns_a_valid_endpoint_response(profile):
    client = _client()
    first = client.get(f"/api/profiles/{profile}/policies")
    assert first.status_code == 200

    policy = config.PATHS.policy_dir / "carbon_tax_10_5.xml"
    record = pm_index.index_file(policy)
    payload = json.loads(record.read_text(encoding="utf-8"))
    # Header (path/size/mtime/version) stays correct; only the section payload
    # is the wrong type, as seen in the field manager-unit-corrupt sample.
    assert payload["sections"]["catalogue"]["markets"]
    payload["sections"]["catalogue"] = []
    record.write_text(json.dumps(payload), encoding="utf-8")
    policy_markets.clear_cache()
    pm_index.clear_memory_cache()

    listing = client.get(f"/api/profiles/{profile}/policies")
    assert listing.status_code == 200
    item = next(i for i in listing.json()["data"]["items"] if i["id"] == "policy:carbon_tax_10_5.xml")
    assert item["markets"] == [{"name": "CO2_LTG", "kind": "tax", "gas": "CO2"}]
    series = client.get(
        f"/api/profiles/{profile}/policies/series",
        params={"id": "policy:carbon_tax_10_5.xml"},
    )
    assert series.status_code == 200
    assert series.json()["data"]["markets"][0]["points"] == [
        {"year": 2025, "value": 10}, {"year": 2030, "value": 12.5},
    ]
    rebuilt = json.loads(record.read_text(encoding="utf-8"))
    assert rebuilt["version"] == pm_index.FORMAT_VERSION
    assert rebuilt["sections"]["catalogue"]["markets"] == [
        {"name": "CO2_LTG", "kind": "tax", "gas": "CO2"},
    ]
    # The market view still answers after the damaged record is repaired.
    assert client.get(f"/api/profiles/{profile}/markets").status_code == 200


def test_find_path_disabled_skips_provincial_component_scans(profile, monkeypatch):
    cfg = profiles.profile_dir(profile) / "config.xml"
    tree = etree.parse(str(cfg))
    for node in tree.findall("./Bools/Value"):
        if node.get("name") == "find-path":
            node.text = "0"
    tree.write(str(cfg), encoding="UTF-8", xml_declaration=True, pretty_print=True)

    policy_markets.clear_cache()
    provincial_carbon.clear_cache()
    pm_index.clear_memory_cache()
    scans: list[str] = []
    original = provincial_carbon._scan_file

    def counted(path, label):
        scans.append(str(path))
        return original(path, label)

    monkeypatch.setattr(provincial_carbon, "_scan_file", counted)
    assert _client().get(f"/api/profiles/{profile}/markets").status_code == 200
    # The policy files are still scanned for the merged declaration state, but
    # the socio file is not touched because no provincial coverage is shown.
    assert not any("socioeconomics" in path.casefold() for path in scans)


def test_concurrent_markets_requests_share_file_scans(profile, monkeypatch):
    policy_markets.clear_cache()
    preflight.clear_cache()
    provincial_carbon.clear_cache()
    pm_index.clear_memory_cache()

    calls: list[str] = []
    original = policy_markets._scan_market_facts

    def slow_scan(path, markets, later_deletes, **kwargs):
        calls.append(str(path))
        time.sleep(0.02)
        return original(path, markets, later_deletes, **kwargs)

    monkeypatch.setattr(policy_markets, "_scan_market_facts", slow_scan)
    results: list[dict] = []

    def worker() -> None:
        results.append(policy_markets.list_markets(profile))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(results) == 4
    assert all(result == results[0] for result in results)
    assert calls and len(calls) == len(set(calls))


# ---------------------------------------------------------------------------
# Field-by-field regression against the 69bcd41 contract
# ---------------------------------------------------------------------------


def test_catalogue_and_markets_literal_snapshot_matches_baseline(profile):
    """Literal snapshot; only the approved CO2 unit fill differs from 69bcd41.

    The external policy id/path contains the temporary directory, so that one
    item is asserted field-by-field against a path-derived expectation instead
    of being embedded in the literal list.
    """
    client = _client()
    policies = client.get(f"/api/profiles/{profile}/policies").json()["data"]
    external_path = str(
        next(item for item in policies["items"] if item["name"] == "external_policy")["path"]
    )

    without_external = [item for item in policies["items"] if item["name"] != "external_policy"]
    assert without_external == [
        {
            "id": "policy:2025_target_finder.xml",
            "path": "input/policy/2025_target_finder.xml",
            "name": "2025_target_finder",
            "type": "linked_ghg",
            "type_label": "温室气体链接",
            "enabled": True,
            "component": "policy_5",
            "markets": [{"name": "CO2_LTG", "kind": "link", "gas": "CO2"}],
            "regions": ["USA"],
            "years": [],
            "overlay": False,
        },
        {
            "id": "policy:carbon_tax_10_5.xml",
            "path": "input/policy/carbon_tax_10_5.xml",
            "name": "carbon_tax_10_5",
            "type": "carbon_tax",
            "type_label": "碳税",
            "enabled": True,
            "component": "policy_1",
            "markets": [{"name": "CO2_LTG", "kind": "tax", "gas": "CO2"}],
            "regions": ["China"],
            "years": [2025, 2030],
            "overlay": False,
        },
        {
            "id": "policy:forcing_target_4p5.xml",
            "path": "input/policy/forcing_target_4p5.xml",
            "name": "forcing_target_4p5",
            "type": "forcing_target",
            "type_label": "辐射强迫目标",
            "enabled": True,
            "component": "find-path",
            "markets": [{"name": "CO2_LTG", "kind": "target", "gas": "CO2"}],
            "regions": [],
            "years": [2025],
            "overlay": False,
        },
        {
            "id": "policy:mixed.xml",
            "path": "input/policy/mixed.xml",
            "name": "mixed",
            "type": "carbon_tax",
            "type_label": "碳税",
            "enabled": True,
            "component": "policy_4",
            "markets": [
                {"name": "CO2_X", "kind": "tax", "gas": "CO2"},
                {"name": "CO2_X", "kind": "cap", "gas": "CO2"},
            ],
            "regions": ["China", "USA", "EU"],
            "years": [2025, 2030],
            "overlay": False,
        },
        {
            "id": "policy:near_term.xml",
            "path": "input/policy/near_term.xml",
            "name": "near_term",
            "type": "other",
            "type_label": "其他政策",
            "enabled": True,
            "component": "policy_3",
            "markets": [{"name": "CO2_NearTerm", "kind": "declaration", "gas": "CO2"}],
            "regions": ["AH"],
            "years": [],
            "overlay": False,
        },
        {
            "id": "policy:provincial_co2_links_2025.xml",
            "path": "input/policy/provincial_co2_links_2025.xml",
            "name": "provincial_co2_links_2025",
            "type": "provincial",
            "type_label": "省级覆盖",
            "enabled": True,
            "component": "policy_2",
            "markets": [{"name": "CO2_LTG", "kind": "link", "gas": "CO2"}],
            "regions": ["AH", "BJ"],
            "years": [],
            "overlay": False,
        },
        {
            "id": "policy:disabled_tax.xml",
            "path": "input/policy/disabled_tax.xml",
            "name": "disabled_tax",
            "type": "carbon_tax",
            "type_label": "碳税",
            "enabled": False,
            "component": "old_policy",
            "markets": [{"name": "CO2_OFF", "kind": "tax", "gas": "CO2"}],
            "regions": ["China"],
            "years": [2025, 2025],
            "overlay": False,
        },
    ]
    assert policies["find_path"] == {
        "enabled": True,
        "target_file": "input/policy/forcing_target_4p5.xml",
        "market": "CO2_LTG",
    }
    external = next(item for item in policies["items"] if item["name"] == "external_policy")
    assert external == {
        "id": external["id"],
        "path": external_path,
        "name": "external_policy",
        "type": "carbon_tax",
        "type_label": "碳税",
        "enabled": True,
        "component": "external",
        "markets": [{"name": "CO2_EXT", "kind": "tax", "gas": "CO2"}],
        "regions": ["China"],
        "years": [2025, 2025],
        "overlay": False,
    }
    assert external["id"].startswith("policy:external:")
    assert external_path.replace("\\", "/").endswith("/external/external_policy.xml")

    series = {
        policy_id: client.get(
            f"/api/profiles/{profile}/policies/series", params={"id": policy_id},
        ).json()["data"]["markets"]
        for policy_id in (
            "policy:carbon_tax_10_5.xml", "policy:mixed.xml", "policy:near_term.xml",
            "policy:provincial_co2_links_2025.xml", "policy:2025_target_finder.xml",
            "policy:forcing_target_4p5.xml", "policy:disabled_tax.xml",
        )
    }
    assert series["policy:carbon_tax_10_5.xml"] == [{
        "name": "CO2_LTG", "region": "China", "kind": "tax", "unit": "1990$/tC",
        "points": [{"year": 2025, "value": 10}, {"year": 2030, "value": 12.5}],
    }]
    assert series["policy:mixed.xml"] == [
        {
            "name": "CO2_X", "region": "China", "kind": "tax", "unit": "USD/tC",
            "points": [{"year": 2025, "value": 0}, {"year": 2030, "value": 5}],
        },
        {
            "name": "CO2_X", "region": "USA", "kind": "cap", "unit": "MtCO2",
            "points": [{"year": 2025, "value": 100}, {"year": 2030, "value": 0}],
        },
        {
            "name": "CO2_X", "region": "EU", "kind": "cap", "unit": None,
            "points": [{"year": 2025, "value": 50}],
        },
    ]
    assert series["policy:near_term.xml"] == []
    assert series["policy:provincial_co2_links_2025.xml"] == []
    assert series["policy:2025_target_finder.xml"] == []
    assert series["policy:forcing_target_4p5.xml"] == []
    assert series["policy:disabled_tax.xml"] == [{
        "name": "CO2_OFF", "region": "China", "kind": "tax", "unit": None,
        "points": [{"year": 2025, "value": 1}],
    }]

    markets = client.get(f"/api/profiles/{profile}/markets").json()["data"]["items"]
    assert [item["name"] for item in markets] == [
        "CO2_LTG", "CO2_X", "CO2_EXT", "CO2_NearTerm", "CO2", "CO2_LongTerm_Link",
    ]
    assert _find(markets, "CO2_LTG") == {
        "name": "CO2_LTG",
        "declared_in": [
            "input/policy/carbon_tax_10_5.xml",
            "input/policy/provincial_co2_links_2025.xml",
        ],
        "consumers": [
            {"region": "AH", "via": "linked-ghg-policy",
             "file": "input/policy/provincial_co2_links_2025.xml"},
            {"region": "USA", "via": "linked-ghg-policy",
             "file": "input/policy/2025_target_finder.xml"},
        ],
        "linked_regions": ["AH", "USA"],
        "unlinked_provinces": ["BJ"],
        "not_applicable_provinces": [],
        "status": "partial",
        "uncertain_provinces": [],
    }
    assert _find(markets, "CO2_X") == {
        "name": "CO2_X",
        "declared_in": ["input/policy/mixed.xml"],
        "consumers": [],
        "linked_regions": [],
        "unlinked_provinces": [],
        "not_applicable_provinces": ["AH", "BJ"],
        "status": "unlinked",
        "uncertain_provinces": [],
    }
    assert _find(markets, "CO2_EXT") == {
        "name": "CO2_EXT",
        "declared_in": [external_path],
        "consumers": [],
        "linked_regions": [],
        "unlinked_provinces": [],
        "not_applicable_provinces": ["AH", "BJ"],
        "status": "unlinked",
        "uncertain_provinces": [],
    }
    assert _find(markets, "CO2_NearTerm") == {
        "name": "CO2_NearTerm",
        "declared_in": ["input/policy/near_term.xml"],
        "consumers": [],
        "linked_regions": [],
        "unlinked_provinces": [],
        "not_applicable_provinces": ["AH", "BJ"],
        "status": "unlinked",
        "uncertain_provinces": [],
    }
    assert _find(markets, "CO2") == {
        "name": "CO2",
        "declared_in": [],
        "consumers": [
            {"region": "China", "via": "CO2",
             "file": "input/gcamdata/xml/sample.xml"},
        ],
        "linked_regions": ["China"],
        "unlinked_provinces": [],
        "not_applicable_provinces": ["AH", "BJ"],
        "status": "linked",
        "uncertain_provinces": [],
    }
    assert _find(markets, "CO2_LongTerm_Link") == {
        "name": "CO2_LongTerm_Link",
        "declared_in": [],
        "consumers": [],
        "linked_regions": [],
        "unlinked_provinces": [],
        "not_applicable_provinces": ["AH", "BJ"],
        "status": "unlinked",
        "uncertain_provinces": [],
    }
