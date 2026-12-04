"""B11 provincial onshore CO2 storage capacity hints."""
from __future__ import annotations

import codecs
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from lxml import etree

from backend.tests.test_run_pipeline import model  # noqa: F401  (pytest fixture)
from backend.app import api, config, main
from backend.app.services import (
    ccs_policy_gate, ccs_storage, gcam_run, preflight, profiles, r_build,
)

ORIGINAL_YN = {
    "grade 1": "0.46",
    "grade 2": "31.67",
    "grade 3": "0.86",
    "grade 4": "16.6",
    "grade 5": "3.67",
    "grade 6": "0.18",
}
ORIGINAL_GZ = {
    "grade 1": "0.16",
    "grade 2": "108.4",
    "grade 3": "22.04",
    "grade 4": "14.42",
    "grade 5": "2.21",
    "grade 6": "1.41",
}
TENFOLD_YN = {
    "grade 1": "4.60",
    "grade 2": "316.70",
    "grade 3": "8.60",
    "grade 4": "166.0",
    "grade 5": "36.70",
    "grade 6": "1.80",
}


def _grades(grades: dict[str, str]) -> str:
    return "".join(
        f"<grade name='{name}'><available>{value}</available></grade>"
        for name, value in grades.items()
    )


def _region(name: str, grades: dict[str, str], *, market: str | None = None,
            unit: str | None = "MtC", resource: str = "onshore carbon-storage",
            delete: bool = False) -> str:
    """One region/resource declaration; ``market=None`` omits the market."""
    market_value = name if market is None else market
    market_xml = "" if market_value is None else f"<market>{market_value}</market>"
    unit_xml = "" if unit is None else f"<output-unit>{unit}</output-unit>"
    delete_attr = " delete='1'" if delete else ""
    body = "" if delete else (
        f"<subresource name='onshore carbon-storage'>{_grades(grades)}</subresource>"
    )
    return (
        f"<region name='{name}'><resource name='{resource}'{delete_attr}>"
        f"{unit_xml}{market_xml}{body}</resource></region>"
    )


def _scenario(*regions: str) -> str:
    return "<scenario><world>" + "".join(regions) + "</world></scenario>"


def _write_source(pid: str, text: str, name: str = "Cstorage_CHINA.xml") -> Path:
    path = config.PATHS.baseline_xml / name
    path.write_text(text, encoding="utf-8")
    return path


def _write_overlay(pid: str, text: str, name: str = "Cstorage_CHINA.xml") -> Path:
    path = profiles.overlay_path(pid, "xml", name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _add_component(pid: str, name: str = "Cstorage_CHINA.xml",
                   component: str = "carbon_storage") -> None:
    config_path = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(config_path))
    parent = tree.find("ScenarioComponents")
    if parent is None:
        parent = etree.SubElement(tree.getroot(), "ScenarioComponents")
    node = etree.SubElement(parent, "Value", name=component)
    node.text = f"../input/gcamdata/xml/{name}"
    tree.write(str(config_path), encoding="UTF-8", xml_declaration=True,
               pretty_print=True)


def _install_original(pid: str) -> None:
    _write_source(pid, _scenario(_region("YN", ORIGINAL_YN), _region("GZ", ORIGINAL_GZ)))
    _add_component(pid)
    preflight.clear_cache()


CARBON_CAP_XML = (
    "<scenario><world><region name='SC'>"
    "<ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
    "<constraint year='2025'>96.8</constraint></ghgpolicy>"
    "</region></world></scenario>"
)


def _install_carbon_policy(pid: str, xml: str = CARBON_CAP_XML,
                           name: str = "carbon_policy.xml",
                           component: str = "carbon_policy") -> None:
    _write_source(pid, xml, name=name)
    _add_component(pid, name=name, component=component)
    preflight.clear_cache()


def _ccs(pid: str) -> dict:
    return api.api_run_preflight(pid)["data"]["ccs_storage"]


def _by_region(ccs: dict) -> dict[str, dict]:
    return {row["region"]: row for row in ccs["provinces"]}


def test_run_preflight_exposes_provincial_ccs_storage(model):
    _install_original(model)
    body = api.api_run_preflight(model)
    ccs = body["data"]["ccs_storage"]

    assert ccs["status"] == "available"
    rows = _by_region(ccs)
    assert set(rows) == {"YN", "GZ"}
    yunnan = rows["YN"]
    assert set(yunnan) == {
        "region", "market", "available", "unit", "source_files",
        "reference_available", "risk",
    }
    assert yunnan["market"] == "YN"
    assert yunnan["available"] == 53.44
    assert yunnan["unit"] == "MtC"
    assert yunnan["source_files"] == ["Cstorage_CHINA.xml"]
    assert yunnan["reference_available"] == 53.44
    assert yunnan["risk"] == "historical_exhaustion"
    assert rows["GZ"]["available"] == 148.64
    assert rows["GZ"]["reference_available"] == 148.64
    assert rows["GZ"]["risk"] == "historical_exhaustion"


def _enable_find_path(pid: str, stop_year: str = "2030") -> None:
    _write_source(
        pid,
        _scenario("<region name='SC'><CO2 name='CO2'/></region>"),
        name="b11_co2.xml",
    )
    _add_component(pid, name="b11_co2.xml", component="co2_consumer")
    config_path = profiles.profile_dir(pid) / "config.xml"
    tree = etree.parse(str(config_path))
    for group, name, value in (
        ("Bools", "find-path", "1"),
        ("Ints", "stop-year", stop_year),
    ):
        parent = tree.find(group)
        if parent is None:
            parent = etree.SubElement(tree.getroot(), group)
        etree.SubElement(parent, "Value", name=name).text = value
    target = config.PATHS.baseline_xml / "b11_target.xml"
    target.write_text(
        "<policy-target-runner><tax-name>CO2</tax-name></policy-target-runner>",
        encoding="utf-8",
    )
    files = tree.find("Files")
    if files is None:
        files = etree.SubElement(tree.getroot(), "Files")
    etree.SubElement(files, "Value", name="policy-target-file").text = str(target)
    tree.write(str(config_path), encoding="UTF-8", xml_declaration=True,
               pretty_print=True)
    preflight.clear_cache()


def test_historical_risk_without_carbon_policy_stays_detail_only(model):
    _install_original(model)
    report = api.api_run_preflight(model)["data"]

    rows = _by_region(report["ccs_storage"])
    assert rows["YN"]["risk"] == "historical_exhaustion"
    assert rows["GZ"]["risk"] == "historical_exhaustion"
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_renewable_and_other_policies_do_not_trigger_the_hint(model):
    _install_original(model)
    renewable = (
        "<scenario><world><region name='SC'>"
        "<renewable-standard name='RPS'>"
        "<constraint year='2025'>0.2</constraint></renewable-standard>"
        "</region></world></scenario>"
    )
    other = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2'><market>SC</market></ghgpolicy>"
        "</region></world></scenario>"
    )
    _install_carbon_policy(model, renewable, name="renewable.xml",
                           component="renewable")
    _install_carbon_policy(model, other, name="other.xml", component="other")

    report = api.api_run_preflight(model)["data"]
    assert _by_region(report["ccs_storage"])["GZ"]["risk"] == "historical_exhaustion"
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_carbon_tax_triggers_the_hint_for_every_historical_region(model):
    _install_original(model)
    tax = (
        "<scenario><world><region name='SC'>"
        "<ghgpolicy name='CO2_tax'>"
        "<fixedTax year='2025'>10</fixedTax></ghgpolicy>"
        "</region></world></scenario>"
    )
    _install_carbon_policy(model, tax, name="tax.xml", component="tax")

    warning = next(
        issue for issue in api.api_run_preflight(model)["data"]["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert "YN=historical_exhaustion" in warning["detail"]
    assert "GZ=historical_exhaustion" in warning["detail"]


def test_large_neutral_custom_component_tail_policy_triggers_over_http(model):
    # Round-one skipped ``filter.xml`` because the component name and size were
    # neutral; a real enabled carbon cap at the tail must still raise the hint.
    _install_original(model)
    xml = (
        "<scenario><world>" + " " * (9 * 1024 * 1024)
        + "<region name='SC'><ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy></region>"
        "</world></scenario>"
    )
    _add_custom(model, xml, "filter.xml", "input")

    report = _http_preflight(model, fast_mode=False)
    warning = next(
        issue for issue in report["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert "YN=historical_exhaustion" in warning["detail"]
    assert "GZ=historical_exhaustion" in warning["detail"]
    assert report["blocking"] is False


def test_large_neutral_component_without_policy_stays_silent_over_http(model):
    # The same neutral shape with no policy entry must stay reliably silent,
    # matching the default test-ssp2 inputs.
    _install_original(model)
    xml = (
        "<scenario><world>" + " " * (9 * 1024 * 1024)
        + "<region name='SC'><resource name='crude oil'/></region>"
        "</world></scenario>"
    )
    _add_custom(model, xml, "filter.xml", "input")

    report = _http_preflight(model, fast_mode=False)
    assert _by_region(report["ccs_storage"])["YN"]["risk"] == "historical_exhaustion"
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_large_mixed_renewable_and_carbon_triggers_over_http(model):
    # A renewable portfolio entry in the same file must not override the real
    # carbon cap, regardless of declaration order.
    _install_original(model)
    renewable = (
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint></policy-portfolio-standard>"
    )
    carbon = (
        "<ghgpolicy name='CO2_SC_CQ'><market>SC</market>"
        "<constraint year='2025'>96.8</constraint></ghgpolicy>"
    )
    for index, body in enumerate((renewable + carbon, carbon + renewable)):
        xml = (
            "<scenario><world>" + " " * (9 * 1024 * 1024)
            + f"<region name='SC'>{body}</region></world></scenario>"
        )
        _add_custom(model, xml, f"filter{index}.xml", "input")
        report = _http_preflight(model, fast_mode=False)
        assert any(
            issue["code"] == "ccs_storage_capacity_risk"
            for issue in report["warnings"]
        )


def test_large_renewable_only_component_stays_silent_over_http(model):
    _install_original(model)
    xml = (
        "<scenario><world>" + " " * (9 * 1024 * 1024)
        + "<region name='SC'><policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint></policy-portfolio-standard>"
        "</region></world></scenario>"
    )
    _add_custom(model, xml, "filter.xml", "input")

    report = _http_preflight(model, fast_mode=False)
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_indeterminate_large_component_keeps_the_hint_over_http(model, monkeypatch):
    # When even the byte screen cannot decide, the warning must be kept rather
    # than silently dropped.
    _install_original(model)
    xml = (
        "<scenario><world>" + " " * (9 * 1024 * 1024) + "</world></scenario>"
    )
    _add_custom(model, xml, "filter.xml", "input")
    monkeypatch.setattr(
        ccs_policy_gate, "_contains_policy_element", lambda _path: None,
    )

    report = _http_preflight(model, fast_mode=False)
    assert any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )
    assert report["blocking"] is False


def test_effective_overlay_governs_gate_not_stale_baseline(model):
    # A baseline cap overridden by a renewable-only overlay must not keep the
    # hint from the stale model-directory copy.
    _install_original(model)
    _install_carbon_policy(model)
    renewable = (
        "<scenario><world><region name='SC'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint></policy-portfolio-standard>"
        "</region></world></scenario>"
    )
    _write_overlay(model, renewable, name="carbon_policy.xml")
    preflight.clear_cache()

    report = _http_preflight(model, fast_mode=False)
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_effective_overlay_can_add_policy_over_neutral_baseline(model):
    # The reverse direction: the overlay's carbon cap is the effective input.
    _install_original(model)
    neutral = (
        "<scenario><world><region name='SC'>"
        "<policy-portfolio-standard name='negative_emiss_budget'>"
        "<constraint year='2025'>-100</constraint></policy-portfolio-standard>"
        "</region></world></scenario>"
    )
    _install_carbon_policy(model, neutral)
    _write_overlay(model, CARBON_CAP_XML, name="carbon_policy.xml")
    preflight.clear_cache()

    report = _http_preflight(model, fast_mode=False)
    assert any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_find_path_triggers_the_hint_and_keeps_other_warnings(model):
    _install_original(model)
    _enable_find_path(model)

    report = api.api_run_preflight(model)["data"]
    codes = [issue["code"] for issue in report["warnings"]]
    assert report["find_path"] is True
    assert "ccs_storage_capacity_risk" in codes
    assert "find_path_full_horizon" in codes


def test_commented_out_policy_does_not_trigger_the_hint(model):
    _install_original(model)
    _write_source(model, CARBON_CAP_XML, name="unused_policy.xml")
    config_path = profiles.profile_dir(model) / "config.xml"
    tree = etree.parse(str(config_path))
    tree.find("ScenarioComponents").append(etree.Comment(
        'Value name="unused">../input/gcamdata/xml/unused_policy.xml</Value'
    ))
    tree.write(str(config_path), encoding="UTF-8", xml_declaration=True,
               pretty_print=True)
    preflight.clear_cache()

    report = api.api_run_preflight(model)["data"]
    assert _by_region(report["ccs_storage"])["YN"]["risk"] == "historical_exhaustion"
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_unreadable_policy_component_keeps_the_hint_without_blocking(model):
    _install_original(model)
    _write_source(
        model,
        "<scenario><world><region name='SC'><ghgpolicy name='CO2'><constraint>",
        name="broken_policy.xml",
    )
    _add_component(model, name="broken_policy.xml", component="broken_policy")
    preflight.clear_cache()

    report = api.api_run_preflight(model)["data"]
    warning = next(
        issue for issue in report["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert "YN=historical_exhaustion" in warning["detail"]
    assert "GZ=historical_exhaustion" in warning["detail"]
    assert report["blocking"] is False


def test_warning_is_identical_for_online_and_final_run_configuration(model):
    _install_original(model)
    _install_carbon_policy(model)
    online = next(
        issue for issue in api.api_run_preflight(model)["data"]["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )

    build = r_build.run_build(model)
    result = gcam_run.run_gcam(model, build=build, dry_run=True,
                               log_fn=lambda _message: None)
    manifest = json.loads(
        (Path(result["run_dir"]) / "manifest.json").read_text(encoding="utf-8")
    )
    final = next(
        issue for issue in manifest["preflight"]["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert final["detail"] == online["detail"]
    assert final["message"] == online["message"]
    assert final["detail"] == "GZ=historical_exhaustion；YN=historical_exhaustion"


def test_ccs_risk_is_one_warning_and_never_blocks(model):
    _install_original(model)
    _install_carbon_policy(model)
    report = api.api_run_preflight(model)["data"]

    assert report["ok"] is True
    assert report["blocking"] is False
    assert report["errors"] == []
    warnings = [
        issue for issue in report["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    ]
    assert len(warnings) == 1
    message = warnings[0]["message"]
    assert "YN" in message and "GZ" in message
    assert "不代表实际逐期封存需求" in message
    assert "不表示永不耗尽" in message


def test_tenfold_yunnan_overlay_removes_yunnan_hint_but_keeps_guizhou(model):
    _install_original(model)
    _install_carbon_policy(model)
    before = _by_region(_ccs(model))
    assert before["YN"]["risk"] == "historical_exhaustion"
    assert before["GZ"]["risk"] == "historical_exhaustion"

    _write_overlay(model, _scenario(
        _region("YN", TENFOLD_YN), _region("GZ", ORIGINAL_GZ),
    ))
    preflight.clear_cache()
    after = _by_region(_ccs(model))

    assert after["YN"]["available"] == 534.4
    assert after["YN"]["reference_available"] == 53.44
    assert after["YN"]["risk"] is None
    assert after["GZ"]["risk"] == "historical_exhaustion"
    warning = next(
        issue for issue in api.api_run_preflight(model)["data"]["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert "GZ=historical_exhaustion" in warning["detail"]
    assert "YN=" not in warning["detail"]


def test_explicit_zero_capacity_is_kept_but_never_enters_warning(model):
    zero = {name: "0" for name in ORIGINAL_YN}
    _write_source(model, _scenario(
        _region("YN", zero), _region("GZ", ORIGINAL_GZ),
    ))
    _add_component(model)
    _install_carbon_policy(model)

    report = api.api_run_preflight(model)["data"]
    row = _by_region(report["ccs_storage"])["YN"]
    assert row["available"] == 0.0
    assert row["reference_available"] == 53.44
    assert row["risk"] == "zero_capacity"
    warning = next(
        issue for issue in report["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert warning["detail"] == "GZ=historical_exhaustion"
    assert "YN=" not in warning["detail"]
    assert "YN" not in warning["message"]


def test_zero_capacity_only_never_warns_even_with_carbon_policy(model):
    zero = {name: "0" for name in ORIGINAL_YN}
    _write_source(model, _scenario(_region("YN", zero)))
    _add_component(model)
    _install_carbon_policy(model)

    report = api.api_run_preflight(model)["data"]
    assert _by_region(report["ccs_storage"])["YN"]["risk"] == "zero_capacity"
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_missing_storage_is_unavailable_with_empty_array(model):
    preflight.clear_cache()
    ccs = _ccs(model)
    assert ccs == {"status": "unavailable", "provinces": []}


def test_unknown_unit_degrades_without_reference_or_risk(model):
    _write_source(model, _scenario(_region("YN", ORIGINAL_YN, unit="MtCO2")))
    _add_component(model)
    preflight.clear_cache()

    ccs = _ccs(model)
    row = _by_region(ccs)["YN"]
    assert ccs["status"] == "partial"
    assert row["available"] == 53.44
    assert row["unit"] == "MtCO2"
    assert row["reference_available"] is None
    assert row["risk"] is None
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in api.api_run_preflight(model)["data"]["warnings"]
    )


def test_missing_available_value_is_unknown_not_zero(model):
    # A grade element without a numeric <available> cannot prove capacity.
    xml = (
        "<scenario><world><region name='YN'>"
        "<resource name='onshore carbon-storage'>"
        "<output-unit>MtC</output-unit><market>YN</market>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available></available></grade>"
        "</subresource></resource></region></world></scenario>"
    )
    _write_source(model, xml)
    _add_component(model)
    preflight.clear_cache()

    ccs = _ccs(model)
    row = _by_region(ccs)["YN"]
    assert ccs["status"] == "partial"
    assert row["available"] is None
    assert row["reference_available"] is None
    assert row["risk"] is None


def test_unreadable_storage_structure_degrades_without_blocking(model):
    _write_source(
        model,
        "<scenario><world><region name='YN'>"
        "<resource name='onshore carbon-storage'><market>YN</market>",
    )
    _add_component(model)
    preflight.clear_cache()

    report = api.api_run_preflight(model)["data"]
    assert report["ccs_storage"] == {"status": "partial", "provinces": []}
    assert report["blocking"] is False
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_shared_and_offshore_resources_are_ignored(model):
    shared = _scenario(
        _region("YN", ORIGINAL_YN, market="China"),
        _region("YN", ORIGINAL_YN, market="China",
                resource="offshore carbon-storage"),
        _region("China", ORIGINAL_YN, market="China"),
    )
    _write_source(model, shared)
    _add_component(model)
    preflight.clear_cache()

    ccs = _ccs(model)
    assert ccs == {"status": "unavailable", "provinces": []}
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in api.api_run_preflight(model)["data"]["warnings"]
    )


def test_duplicate_components_delete_and_override_are_not_double_counted(model):
    _write_source(model, _scenario(
        _region("YN", ORIGINAL_YN), _region("GZ", ORIGINAL_GZ),
    ))
    _write_source(
        model,
        _scenario(_region("YN", {"grade 1": "10.0"})),
        name="override.xml",
    )
    _write_source(
        model,
        _scenario(_region("YN", {}, delete=True)),
        name="delete.xml",
    )
    _add_component(model)
    _add_component(model, name="override.xml", component="storage_override")
    # The same component enabled twice must not double the capacity.
    _add_component(model, name="override.xml", component="storage_override")
    preflight.clear_cache()

    ccs = _ccs(model)
    rows = _by_region(ccs)
    assert ccs["status"] == "available"
    assert rows["YN"]["available"] == 62.98
    assert rows["GZ"]["available"] == 148.64

    _add_component(model, name="delete.xml", component="storage_delete")
    preflight.clear_cache()
    after = _by_region(_ccs(model))
    assert "YN" not in after
    assert after["GZ"]["available"] == 148.64


def test_inventory_cache_reuses_unchanged_file_and_invalidates_on_change(
    model, monkeypatch,
):
    path = _write_source(model, _scenario(_region("YN", ORIGINAL_YN)))
    ccs_storage.clear_cache()
    calls: list[str] = []
    real = ccs_storage._read_inventory

    def counted(target):
        calls.append(str(target))
        return real(target)

    monkeypatch.setattr(ccs_storage, "_read_inventory", counted)

    first = ccs_storage.assess([path])
    assert first["provinces"][0]["available"] == 53.44
    assert len(calls) == 1

    second = ccs_storage.assess([path])
    assert second == first
    assert len(calls) == 1  # path + size + mtime unchanged -> cached

    path.write_text(_scenario(_region("YN", TENFOLD_YN)), encoding="utf-8")
    stamp = time.time_ns() + 10_000_000
    os.utime(path, ns=(stamp, stamp))

    third = ccs_storage.assess([path])
    assert third["provinces"][0]["available"] == 534.4
    assert len(calls) == 2


def test_actual_run_manifest_carries_the_same_ccs_storage(model):
    _install_original(model)
    build = r_build.run_build(model)
    result = gcam_run.run_gcam(model, build=build, dry_run=True,
                              log_fn=lambda _message: None)

    manifest_path = Path(result["run_dir"]) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ccs = manifest["preflight"]["ccs_storage"]
    assert ccs["status"] == "available"
    rows = _by_region(ccs)
    assert rows["YN"]["available"] == 53.44
    assert rows["YN"]["risk"] == "historical_exhaustion"
    assert rows["GZ"]["available"] == 148.64


def _add_custom(model: str, xml: str, name: str, component: str) -> None:
    _write_source(model, xml, name=name)
    _add_component(model, name=name, component=component)
    preflight.clear_cache()


def _yn_overlay(body: str) -> str:
    return (
        "<scenario><world><region name='YN'>"
        f"{body}</region></world></scenario>"
    )


def test_large_late_component_is_found_by_content_not_name_or_size(model):
    _install_original(model)
    _install_carbon_policy(model)
    # Same effective edit as the small overlay, but padded so the file is
    # larger than any size heuristic and its name says nothing about storage.
    padding = " " * (9 * 1024 * 1024)
    _add_custom(
        model,
        "<scenario><world>" + padding
        + _region("YN", {"grade 1": "100"}) + "</world></scenario>",
        name="custom.xml",
        component="storage_custom",
    )

    ccs = _ccs(model)
    rows = _by_region(ccs)
    assert ccs["status"] == "available"
    assert rows["YN"]["available"] == 152.98
    assert rows["YN"]["unit"] == "MtC"
    assert rows["YN"]["source_files"] == ["Cstorage_CHINA.xml", "custom.xml"]
    assert rows["YN"]["reference_available"] == 53.44
    assert rows["YN"]["risk"] is None
    assert rows["GZ"]["available"] == 148.64
    warning = next(
        issue for issue in api.api_run_preflight(model)["data"]["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert "GZ=historical_exhaustion" in warning["detail"]
    assert "YN=" not in warning["detail"]


def test_cost_only_overlay_keeps_previous_capacity_and_risk(model):
    _install_original(model)
    _install_carbon_policy(model)
    body = (
        "<resource name='onshore carbon-storage'>"
        "<output-unit>MtC</output-unit><market>YN</market>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><extractioncost>42</extractioncost></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _yn_overlay(body), "custom.xml", "storage_custom")

    ccs = _ccs(model)
    row = _by_region(ccs)["YN"]
    assert ccs["status"] == "available"
    assert row["available"] == 53.44
    assert row["unit"] == "MtC"
    assert row["reference_available"] == 53.44
    assert row["risk"] == "historical_exhaustion"
    assert row["source_files"] == ["Cstorage_CHINA.xml"]
    warning = next(
        issue for issue in api.api_run_preflight(model)["data"]["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    )
    assert "YN=historical_exhaustion" in warning["detail"]


def test_new_grade_without_available_is_unknown_not_zero(model):
    _install_original(model)
    body = (
        "<resource name='onshore carbon-storage'>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 7'><extractioncost>1</extractioncost></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _yn_overlay(body), "custom.xml", "storage_custom")

    ccs = _ccs(model)
    row = _by_region(ccs)["YN"]
    assert ccs["status"] == "partial"
    assert row["available"] is None
    assert row["reference_available"] is None
    assert row["risk"] is None


def test_explicit_empty_available_overrides_old_value_and_blocks_warning(model):
    _install_original(model)
    _install_carbon_policy(model)
    body = (
        "<resource name='onshore carbon-storage'>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available></available></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _yn_overlay(body), "custom.xml", "storage_custom")

    report = api.api_run_preflight(model)["data"]
    row = _by_region(report["ccs_storage"])["YN"]
    assert report["ccs_storage"]["status"] == "partial"
    assert row["available"] is None
    assert row["reference_available"] is None
    assert row["risk"] is None
    warnings = [
        issue for issue in report["warnings"]
        if issue["code"] == "ccs_storage_capacity_risk"
    ]
    # Guizhou is untouched by this edit and keeps its own evidence; Yunnan
    # must not be reported from the stale 0.46 it used to have.
    assert len(warnings) == 1
    assert "YN=" not in warnings[0]["detail"]
    assert "GZ=historical_exhaustion" in warnings[0]["detail"]


def test_delete_then_recreate_in_one_component_replaces_old_grades(model):
    _install_original(model)
    body = (
        "<resource name='onshore carbon-storage' delete='1'/>"
        "<resource name='onshore carbon-storage'>"
        "<output-unit>MtC</output-unit><market>YN</market>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available>100</available></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _yn_overlay(body), "custom.xml", "storage_custom")

    rows = _by_region(_ccs(model))
    # 152.98 would mean the six deleted grades were re-added from the base.
    assert rows["YN"]["available"] == 100.0
    assert rows["YN"]["reference_available"] == 53.44
    assert rows["YN"]["risk"] is None
    assert rows["GZ"]["available"] == 148.64


def test_region_delete_then_rebuild_in_one_component_replaces_old_grades(model):
    _install_original(model)
    body = (
        "<region name='YN' delete='1'/>"
        + _region("YN", {"grade 1": "100"})
    )
    _add_custom(
        model, "<scenario><world>" + body + "</world></scenario>",
        "custom.xml", "storage_custom",
    )

    rows = _by_region(_ccs(model))
    assert rows["YN"]["available"] == 100.0
    assert rows["YN"]["risk"] is None


def test_bare_region_delete_component_removes_provincial_capacity(model):
    _install_original(model)
    _add_custom(
        model,
        "<scenario><world><region name='YN' delete='1'/></world></scenario>",
        "remove_yn.xml", "storage_remove",
    )

    rows = _by_region(_ccs(model))
    assert "YN" not in rows
    assert rows["GZ"]["available"] == 148.64
    assert rows["GZ"]["risk"] == "historical_exhaustion"


def test_subresource_delete_then_rebuild_does_not_accumulate(model):
    _install_original(model)
    body = (
        "<resource name='onshore carbon-storage'>"
        "<subresource name='onshore carbon-storage' delete='1'/>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available>100</available></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _yn_overlay(body), "custom.xml", "storage_custom")

    assert _by_region(_ccs(model))["YN"]["available"] == 100.0


def test_grade_delete_then_recreate_does_not_double_count(model):
    _install_original(model)
    body = (
        "<resource name='onshore carbon-storage'>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1' delete='1'/>"
        "<grade name='grade 1'><available>10</available></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _yn_overlay(body), "custom.xml", "storage_custom")

    # 53.44 - 0.46 + 10
    assert _by_region(_ccs(model))["YN"]["available"] == 62.98


def test_repeated_component_load_is_idempotent(model):
    _install_original(model)
    body = (
        "<resource name='onshore carbon-storage' delete='1'/>"
        "<resource name='onshore carbon-storage'>"
        "<output-unit>MtC</output-unit><market>YN</market>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available>100</available></grade>"
        "</subresource></resource>"
    )
    _write_source(model, _yn_overlay(body), name="custom.xml")
    _add_component(model, name="custom.xml", component="storage_custom")
    _add_component(model, name="custom.xml", component="storage_custom")
    preflight.clear_cache()

    assert _by_region(_ccs(model))["YN"]["available"] == 100.0


def test_unparseable_candidate_cannot_keep_confirmed_capacity_or_risk(model):
    _install_original(model)
    broken = (
        "<scenario><world><region name='YN'>"
        "<resource name='onshore carbon-storage'><market>YN</market>"
    )
    _add_custom(model, broken, "broken.xml", "storage_broken")

    report = api.api_run_preflight(model)["data"]
    rows = _by_region(report["ccs_storage"])
    assert report["ccs_storage"]["status"] == "partial"
    assert report["blocking"] is False
    for region in ("YN", "GZ"):
        assert rows[region]["available"] is None
        assert rows[region]["reference_available"] is None
        assert rows[region]["risk"] is None
    assert not any(
        issue["code"] == "ccs_storage_capacity_risk"
        for issue in report["warnings"]
    )


def test_missing_unit_is_json_null_not_empty_string(model):
    xml = (
        "<scenario><world><region name='YN'>"
        "<resource name='onshore carbon-storage'><market>YN</market>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available>1</available></grade>"
        "</subresource></resource></region></world></scenario>"
    )
    _write_source(model, xml)
    _add_component(model)
    preflight.clear_cache()

    ccs = _ccs(model)
    row = _by_region(ccs)["YN"]
    assert ccs["status"] == "partial"
    assert row["available"] == 1.0
    assert row["unit"] is None
    assert row["reference_available"] is None
    assert row["risk"] is None



def _http_preflight(model: str, *, fast_mode: bool | None = None) -> dict:
    url = f"/api/profiles/{model}/run-preflight"
    if fast_mode is not None:
        url += f"?fast_mode={'true' if fast_mode else 'false'}"
    with TestClient(main.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1") as client:
        response = client.get(url)
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.parametrize(("encoding", "declaration", "bom"), [
    ("utf-8", "UTF-8", b""),
    ("utf-16-le", "UTF-16", codecs.BOM_UTF16_LE),
    ("utf-16-be", "UTF-16", codecs.BOM_UTF16_BE),
    ("utf-16-le", "UTF-16LE", b""),
    ("utf-16-be", "UTF-16BE", b""),
    ("iso-8859-1", "ISO-8859-1", b""),
])
def test_http_xml_encodings_yield_the_same_capacity(model, encoding, declaration, bom):
    _install_original(model)
    # XML allows whitespace anywhere between the declaration fields.
    header = f"<?xml version='1.0'{' ' * 4096}encoding='{declaration}'?>"
    path = config.PATHS.baseline_xml / "edit.xml"
    path.write_bytes(bom + (header + "<!-- coût -->" + _scenario(
        _region("YN", {"grade 1": "100"}),
    )).encode(encoding))
    _add_component(model, "edit.xml", "edit")

    report = _http_preflight(model)
    ccs = report["ccs_storage"]
    assert ccs["status"] == "available"
    rows = _by_region(ccs)
    assert rows["YN"]["available"] == 152.98
    assert rows["YN"]["reference_available"] == 53.44
    assert rows["YN"]["risk"] is None
    assert rows["GZ"]["risk"] == "historical_exhaustion"
    assert report["blocking"] is False


@pytest.mark.parametrize("resource", ["ons&#104;ore&#32;carbon-storage", "onshore\tcarbon-storage"])
def test_discovery_supports_xml_attribute_normalization(model, resource):
    _install_original(model)
    xml = _scenario(_region("YN", {"grade 1": "1&#48;0"}, resource=resource))
    _add_custom(model, xml, "edit.xml", "edit")
    row = _by_region(_ccs(model))["YN"]
    assert row["available"] == 152.98
    assert row["risk"] is None


def test_unrecognized_encoding_cannot_keep_old_capacity(model):
    _install_original(model)
    xml = "<?xml version='1.0' encoding='B11-UNKNOWN'?><scenario/>"
    _add_custom(model, xml, "unknown.xml", "unknown")
    ccs = _ccs(model)
    assert ccs["status"] == "partial"
    assert all(row["available"] is row["reference_available"] is row["risk"] is None
               for row in ccs["provinces"])


def test_dtd_default_attribute_cannot_hide_a_possible_edit(model):
    _install_original(model)
    xml = (
        "<!-- comment before DTD -->"
        "<!DOCTYPE scenario [<!ATTLIST region delete CDATA '1'>]>"
        "<scenario><world><region name='YN'/></world></scenario>"
    )
    _add_custom(model, xml, "default.xml", "default")
    ccs = _ccs(model)
    assert ccs["status"] == "partial"
    assert _by_region(ccs)["YN"]["risk"] is None


@pytest.mark.parametrize("attribute", ["nocreate", "no-create"])
@pytest.mark.parametrize("parent", ["region", "resource", "subresource"])
def test_existing_no_create_parent_still_allows_new_grade(model, attribute, parent):
    _install_original(model)
    text = _region("YN", {"grade 7": "100"})
    overlay = _scenario(text.replace(f"<{parent} name=", f"<{parent} {attribute}='1' name=", 1))
    _add_custom(model, overlay, "edit.xml", "edit")
    ccs = _http_preflight(model)["ccs_storage"]
    assert ccs["status"] == "available"
    row = _by_region(ccs)["YN"]
    assert row["available"] == 153.44
    assert row["risk"] is None


def test_no_create_with_missing_ancestors_ignores_entire_branch(model):
    _install_original(model)
    missing_resource = _region("HB", {"grade 1": "100"}).replace("<resource ", "<resource nocreate='1' ")
    missing_region = _region("SH", {"grade 1": "100"}).replace("<region ", "<region nocreate='1' ")
    missing_subresource = _yn_overlay(
        "<resource name='onshore carbon-storage'><subresource name='other' nocreate='1'>"
        "<grade name='grade 1'><available>100</available></grade></subresource>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 7' nocreate='1'><available>100</available></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, _scenario(missing_resource, missing_region), "ignored.xml", "ignored")
    _add_custom(model, missing_subresource, "ignored_sub.xml", "ignored_sub")
    ccs = _ccs(model)
    assert ccs["status"] == "available"
    assert set(_by_region(ccs)) == {"YN", "GZ"}
    assert _by_region(ccs)["YN"]["available"] == 53.44


def test_no_create_region_can_exist_in_unrelated_component(model):
    _install_original(model)
    _add_custom(model, _scenario("<region name='HB'/><!-- <region name='SH'/> -->"),
                "provinces.xml", "provinces")
    overlay = _scenario(*(
        _region(region, {"grade 1": "100"}).replace("<region ", "<region nocreate='1' ")
        for region in ("HB", "SH")
    ))
    _add_custom(model, overlay, "edit.xml", "edit")
    ccs = _ccs(model)
    assert ccs["status"] == "available"
    rows = _by_region(ccs)
    assert rows["HB"]["available"] == 100
    assert "SH" not in rows


def test_nested_same_name_elements_have_no_storage_scope(model):
    _install_original(model)
    overlay = _yn_overlay(
        "<region name='YN' delete='1'/>"
        "<technology><resource name='onshore carbon-storage' delete='1'/></technology>"
        "<resource name='onshore carbon-storage'>"
        "<technology><market>SHARED</market><output-unit>MtCO2</output-unit></technology>"
        "<subresource name='onshore carbon-storage'>"
        "<technology><grade name='grade 2' delete='1'/></technology>"
        "<grade name='grade 1'><extractioncost><available>999</available></extractioncost></grade>"
        "</subresource></resource>"
    )
    _add_custom(model, overlay, "nested.xml", "nested")
    assert _by_region(_ccs(model))["YN"] == {
        "region": "YN", "market": "YN", "available": 53.44, "unit": "MtC",
        "source_files": ["Cstorage_CHINA.xml"], "reference_available": 53.44,
        "risk": "historical_exhaustion",
    }


@pytest.mark.parametrize("parent", ["region", "resource", "subresource", "grade"])
def test_deleted_branch_children_cannot_be_applied(model, parent):
    _install_original(model)
    populated = _region("YN", {"grade 1": "100", "grade 7": "1000"})
    if parent == "grade":
        populated = _region("YN", {"grade 1": "100"}).replace(
            "</grade>", _grades({"grade 7": "1000"}) + "</grade>", 1,
        )
    deleted = populated.replace(f"<{parent} name=", f"<{parent} delete='1' name=", 1)
    # A later sibling recreates the target. No child of the deleted branch
    # may survive, including the grade 7 that only appears in that branch.
    replacement = _region("YN", {"grade 1": "100"})
    _add_custom(model, _scenario(deleted, replacement), "edit.xml", "edit")
    assert _by_region(_ccs(model))["YN"]["available"] == (
        152.98 if parent == "grade" else 100.0
    )


def _reject_json_constant(value: str):
    raise AssertionError(f"Unexpected JSON constant {value}")


@pytest.mark.parametrize("bad_grades", [
    {"grade 1": "1e400"},
    {"grade 1": "1e-400"},
    {"grade 1": "1e308", "grade 2": "1e308"},
])
def test_unrepresentable_capacity_is_consistent_in_json_http_and_manifest(model, bad_grades):
    _install_original(model)
    _install_carbon_policy(model)
    path = _write_source(model, _scenario(_region("YN", bad_grades)), "huge.xml")
    _add_component(model, "huge.xml", "huge")
    direct = ccs_storage.assess([config.PATHS.baseline_xml / "Cstorage_CHINA.xml", path])
    assert json.loads(JSONResponse(content=direct).body, parse_constant=_reject_json_constant) == direct
    report = _http_preflight(model)
    assert report["ccs_storage"] == direct
    assert report["blocking"] is False
    assert direct["status"] == "partial"
    rows = _by_region(direct)
    assert rows["YN"]["available"] is rows["YN"]["reference_available"] is rows["YN"]["risk"] is None
    assert rows["GZ"]["available"] == 148.64
    risk = next(issue for issue in report["warnings"] if issue["code"] == "ccs_storage_capacity_risk")
    assert risk["detail"] == "GZ=historical_exhaustion"

    build = r_build.run_build(model)
    run = gcam_run.run_gcam(model, build=build, dry_run=True, log_fn=lambda _message: None)
    manifest = json.loads((Path(run["run_dir"]) / "manifest.json").read_text(encoding="utf-8"),
                          parse_constant=_reject_json_constant)
    assert manifest["preflight"]["ccs_storage"] == direct


def test_positive_decimal_below_float_precision_still_changes_risk(model):
    _install_original(model)
    _add_custom(model, _scenario(_region("YN", {"grade 7": "1e-300"})), "fine.xml", "fine")
    row = _by_region(_ccs(model))["YN"]
    assert row["available"] == row["reference_available"] == 53.44
    assert row["risk"] is None


def test_market_only_text_can_skip_xml_parse_and_use_signature_cache(model, monkeypatch):
    xml = _yn_overlay(
        "<resource name='crude oil'><subresource name='unconventional oil'>"
        "<technology><market-name>onshore carbon-storage</market-name></technology>"
        "</subresource></resource>"
    )
    path = _write_source(model, xml, "market.xml")
    ccs_storage.clear_cache()
    read = ccs_storage._read_inventory
    parsed = []

    def tracked(file):
        parsed.append(file)
        return read(file)

    monkeypatch.setattr(ccs_storage, "_read_inventory", tracked)
    assert ccs_storage.assess([path]) == {"status": "unavailable", "provinces": []}
    assert parsed == []
    path.write_text(_scenario(_region("YN", {"grade 1": "100"})), encoding="utf-8")
    assert _by_region(ccs_storage.assess([path]))["YN"]["available"] == 100
    assert _by_region(ccs_storage.assess([path]))["YN"]["available"] == 100
    assert parsed == [path]


@pytest.mark.parametrize("split", [1, 5, 28])
def test_resource_start_tag_can_straddle_scan_blocks(model, monkeypatch, split):
    _install_original(model)
    block_size = 128
    monkeypatch.setattr(ccs_storage, "_SCAN_BLOCK", block_size)
    prefix = "<scenario><world><region name='YN'>"
    resource = (
        "<resource note='quoted > bracket' name='onshore carbon-storage'>"
        "<subresource name='onshore carbon-storage'>"
        "<grade name='grade 1'><available>100</available></grade>"
        "</subresource></resource>"
    )
    padding = " " * (block_size - len(prefix) - split)
    _add_custom(model, prefix + padding + resource + "</region></world></scenario>",
                "boundary.xml", "boundary")
    assert _by_region(_ccs(model))["YN"]["available"] == 152.98
