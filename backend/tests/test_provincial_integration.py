"""End-to-end integration tests for the provincial CO2 coverage workflow."""
from __future__ import annotations

from pathlib import Path

import pytest
from lxml import etree

from backend.app import api, config
from backend.app.services import gcam_run, preflight, profiles, provincial_carbon, provincial_integration, scenario_config
from backend.tests.test_run_pipeline import model  # noqa: F401  (pytest fixture)


PROVINCES = [
    "AH", "BJ", "CQ", "FJ", "GS", "GD", "GX", "GZ", "HI", "HE", "HL", "HA",
    "HB", "HN", "NM", "JS", "JX", "JL", "LN", "NX", "QH", "SN", "SD", "SH",
    "SX", "SC", "TJ", "XZ", "XJ", "YN", "ZJ",
]


def _tree(pid: str):
    cfg = profiles.profile_dir(pid) / "config.xml"
    return cfg, etree.parse(str(cfg))


def _write(tree, path: Path) -> None:
    tree.write(str(path), encoding="UTF-8", xml_declaration=True, pretty_print=True)


def _set_values(tree, group: str, name: str, value: str) -> None:
    parent = tree.find(group)
    if parent is None:
        parent = etree.SubElement(tree.getroot(), group)
    node = next((n for n in parent.findall("Value") if n.get("name") == name), None)
    if node is None:
        node = etree.SubElement(parent, "Value", name=name)
    node.text = value


def _socio_xml(provinces: list[str] | None = None) -> str:
    regions = provinces if provinces is not None else PROVINCES
    body = "".join(
        f"<region name='{code}'><demographics><populationMiniCAM year='2025'>"
        f"<totalPop>1</totalPop></populationMiniCAM></demographics></region>"
        for code in regions
    )
    return f"<scenario><world>{body}</world></scenario>"


def _setup(pid: str, *, first_tax_year: str | None = "2025", provinces: list[str] | None = None,
           tax_name: str = "CO2_LTG", find_path: bool = True) -> dict[str, Path]:
    cfg, tree = _tree(pid)
    socio_dir = config.PATHS.baseline_xml
    socio_dir.mkdir(parents=True, exist_ok=True)
    socio = socio_dir / "socioeconomics_CHINA_SSP3.xml"
    socio.write_text(_socio_xml(provinces), encoding="utf-8")
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name="socio_china").text = (
        "../input/gcamdata/xml/socioeconomics_CHINA_SSP3.xml"
    )

    policy_dir = config.PATHS.policy_dir
    policy_dir.mkdir(parents=True, exist_ok=True)
    target = policy_dir / "target.xml"
    first = f"<first-tax-year>{first_tax_year}</first-tax-year>" if first_tax_year else ""
    target.write_text(
        f"<policy-target-runner><tax-name>{tax_name}</tax-name>{first}</policy-target-runner>",
        encoding="utf-8",
    )
    _set_values(tree, "Files", "policy-target-file", str(target))
    _set_values(tree, "Bools", "find-path", "1" if find_path else "0")
    _set_values(tree, "Ints", "stop-year", "2100")

    # A real China-level link keeps the generic find-path consumption check
    # satisfied; the provincial gap is then the only remaining issue.
    link = policy_dir / "china_link.xml"
    link.write_text(
        "<scenario><world><region name='China'>"
        "<ghgpolicy name='CO2_LTG'><market>global</market></ghgpolicy>"
        "<linked-ghg-policy name='CO2_LongTerm_Link'>"
        "<policy-name>CO2</policy-name><market>China</market>"
        "<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>"
        "</linked-ghg-policy></region></world></scenario>",
        encoding="utf-8",
    )
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name="china_link").text = str(link)
    _write(tree, cfg)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text(
        "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>", encoding="utf-8"
    )
    provincial_carbon.clear_cache()
    preflight.clear_cache()
    return {"socio": socio, "target": target, "link": link}


def _config(pid: str) -> dict:
    return api.api_get_config(pid)["data"]


def test_validation_accepts_verified_structure_without_third_co2_declaration():
    xml = provincial_carbon.generate_link_xml(["AH"], target_year=2025)
    validation = provincial_integration.validate_generated(
        xml, {"target_year": 2025, "policy_state": {}},
    )
    assert validation["regions"] == 1
    assert validation["fresh_links"] == 2

    root = etree.fromstring(xml)
    region = root.find("./world/region[@name='AH']")
    third = etree.SubElement(region, "ghgpolicy", name="CO2")
    etree.SubElement(third, "market").text = "AH"
    with pytest.raises(ValueError, match="ghgpolicy CO2"):
        provincial_integration.validate_generated(
            etree.tostring(root), {"target_year": 2025, "policy_state": {}},
        )

    root = etree.fromstring(xml)
    region = root.find("./world/region[@name='AH']")
    fixed = etree.SubElement(region.find("ghgpolicy[@name='CO2_LTG']"), "fixedTax")
    fixed.set("year", "2025")
    fixed.text = "100"
    with pytest.raises(ValueError, match="fixedTax"):
        provincial_integration.validate_generated(
            etree.tostring(root), {"target_year": 2025, "policy_state": {}},
        )


def test_coverage_only_applies_to_china_provincial_co2_ltg_find_path(model):
    _setup(model)
    report = preflight.check_profile(model)
    coverage = report["provincial_coverage"]
    assert coverage["applicable"] is True
    assert coverage["assessed"] is False
    assert any(issue["code"] == "provincial_coverage_review" for issue in report["warnings"])
    assert report["blocking"] is False

    # A CO2 target is not the provincial CO2_LTG workflow.
    cfg, tree = _tree(model)
    target = config.PATHS.policy_dir / "target.xml"
    target.write_text("<policy-target-runner><tax-name>CO2</tax-name></policy-target-runner>", encoding="utf-8")
    _write(tree, cfg)
    preflight.clear_cache()
    report = preflight.check_profile(model)
    assert report["provincial_coverage"]["applicable"] is False
    assert report["provincial_coverage"]["reason"] == "not_a_co2_ltg_find_path"


def test_china_socio_without_provinces_is_not_shown(model):
    _setup(model, provinces=[])
    report = preflight.check_profile(model)
    assert report["provincial_coverage"]["applicable"] is False
    assert report["provincial_coverage"]["reason"] == "no_china_province_scope"


def test_custom_mode_warns_but_strict_mode_blocks_preview_save_and_run(model, monkeypatch):
    _setup(model)
    draft = _config(model)
    advice = api.api_input_advice(model, draft)["data"]
    assert advice["preflight"]["provincial_coverage"]["applicable"] is True
    assert advice["preflight"]["blocking"] is False
    fetched = api.api_get_provincial_coverage(model)["data"]
    assert fetched["intent"]["mode"] == "custom"
    assert fetched["coverage"]["applicable"] is True
    assert fetched["coverage"]["counts"]["missing"] == 31

    intent = api.api_put_provincial_coverage(
        model, {"mode": "national_uniform", "start_year": 2025},
    )["data"]["intent"]
    assert intent["mode"] == "national_uniform"
    preflight.clear_cache()

    report = preflight.check_profile(model)
    coverage = report["provincial_coverage"]
    assert coverage["assessed"] is True
    assert coverage["strict"] is True
    assert coverage["blocking"] is True
    assert coverage["counts"]["missing"] == 31
    assert any(issue["code"] == "provincial_coverage_missing" for issue in report["errors"])

    draft_advice = api.api_input_advice(model, draft)["data"]
    assert draft_advice["preflight"]["provincial_coverage"]["blocking"] is True
    assert any(issue["code"] == "provincial_coverage_missing" for issue in draft_advice["preflight"]["errors"])

    monkeypatch.setattr(api.jobs.MANAGER, "submit", lambda *a, **k: pytest.fail("must not enqueue"))
    with pytest.raises(api.HTTPException) as exc:
        api.api_start_run(model, {})
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "provincial_coverage_missing"
    assert exc.value.detail["provincial_coverage"]["counts"]["missing"] == 31

    with pytest.raises(api.HTTPException) as save_exc:
        api.api_put_config(model, draft)
    assert save_exc.value.status_code == 409
    assert save_exc.value.detail["code"] == "provincial_coverage_missing"

    # Switching back to custom/pilot keeps a reminder but never blocks.
    api.api_put_provincial_coverage(model, {"mode": "custom"})
    preflight.clear_cache()
    custom = preflight.check_profile(model)
    assert custom["blocking"] is False
    assert any(issue["code"] == "provincial_coverage_review" for issue in custom["warnings"])

    preview = api.api_preview_provincial_coverage(
        model, {"config": draft, "mode": "custom", "start_year": 2025},
    )["data"]
    assert preview["counts"]["missing"] == 31
    assert preview["strict"] is False
    assert preview["blocking"] is False


def test_preview_and_apply_add_two_parent_policy_idempotently_and_preserve_order(model):
    _setup(model)
    before = _config(model)
    before_order = [item["value"] for item in before["components"]]
    model_policy_files = set(config.PATHS.policy_dir.iterdir())

    preview = api.api_preview_provincial_coverage(
        model, {"config": before, "mode": "custom", "start_year": 2025},
    )["data"]
    assert preview["applicable"] is True
    assert preview["counts"]["missing"] == 31
    assert preview["experimental"] is True
    assert preview["economic_validation"] is False
    assert preview["start_year_options"] == [2025]
    assert preview["start_year_locked"] is True
    xml = preview["preview_xml"]
    assert "<ghgpolicy name=\"CO2\">" not in xml
    assert "<ghgpolicy name=\"CO2_NearTerm\">" in xml
    assert "<ghgpolicy name=\"CO2_LTG\">" in xml
    assert "<market>China</market>" in xml
    assert "<market>global</market>" in xml
    assert "<linked-policy>CO2_LTG</linked-policy>" in xml
    assert "<start-year>2025</start-year>" in xml
    assert "<fixedTax" not in xml
    assert preview["generation_validation"]["regions"] == 31
    assert preview["generation_validation"]["fresh_links"] == 62

    applied = api.api_apply_provincial_coverage(
        model,
        {"config": before, "revision": before["revision"], "mode": "custom", "start_year": 2025},
    )["data"]
    assert applied["applied"] is True
    assert applied["experimental"] is True
    assert applied["component"]["value"].startswith("../input/policy/provincial_co2_links_2025")

    after = _config(model)
    assert after["components"][: len(before["components"])] == [
        {"name": item["name"], "value": item["value"]} for item in before["components"]
    ]
    assert len(after["components"]) == len(before["components"]) + 1
    assert after["components"][-1]["value"] == applied["component"]["value"]

    generated = profiles.overlay_path(model, "policy", Path(applied["component"]["value"]).name)
    assert generated.is_file()
    assert generated.parent == profiles.overlay_root(model) / "policy"
    assert generated.read_text(encoding="utf-8") == preview["preview_xml"]
    assert set(config.PATHS.policy_dir.iterdir()) == model_policy_files  # install dir untouched

    preview_after = api.api_preview_provincial_coverage(
        model, {"config": after, "mode": "custom", "start_year": 2025},
    )["data"]
    assert preview_after["counts"]["missing"] == 0
    assert preview_after["counts"]["direct"] == 31

    # Once the generated component is present, the strict-mode save guard and
    # preflight agree that the coverage requirement is satisfied.
    api.api_put_provincial_coverage(model, {"mode": "national_uniform"})
    preflight.clear_cache()
    strict_after = preflight.check_profile(model)
    assert strict_after["provincial_coverage"]["blocking"] is False
    saved = api.api_put_config(model, after)
    assert saved["data"]["revision"] == after["revision"]

    # Repeating the same application must not append another component.
    again = api.api_apply_provincial_coverage(
        model,
        {"config": before, "revision": before["revision"], "mode": "custom", "start_year": 2025},
    )["data"]
    assert again["applied"] is False
    assert again["reason"] == "already_present"
    assert len(_config(model)["components"]) == len(after["components"])


def test_apply_never_overwrites_same_name_user_file(model):
    _setup(model)
    before = _config(model)
    user_file = profiles.overlay_path(model, "policy", "provincial_co2_links_2025.xml")
    user_file.parent.mkdir(parents=True, exist_ok=True)
    user_file.write_text("<scenario><world><!-- user file --></world></scenario>", encoding="utf-8")

    preview = api.api_preview_provincial_coverage(
        model, {"config": before, "mode": "custom", "start_year": 2025},
    )["data"]
    assert preview["counts"]["missing"] == 31
    applied = api.api_apply_provincial_coverage(
        model,
        {"config": before, "revision": before["revision"], "mode": "custom", "start_year": 2025},
    )["data"]
    assert applied["applied"] is True
    assert applied["filename"] == "provincial_co2_links_2025_2.xml"
    assert user_file.read_text(encoding="utf-8") == "<scenario><world><!-- user file --></world></scenario>"
    assert profiles.overlay_path(model, "policy", "provincial_co2_links_2025_2.xml").is_file()


def test_2025_only_disables_other_start_year_generation(model):
    _setup(model, first_tax_year="2025")
    cfg = _config(model)
    preview = api.api_preview_provincial_coverage(
        model, {"config": cfg, "mode": "custom", "start_year": 2030},
    )["data"]
    assert preview["start_year_options"] == [2025]
    assert preview["start_year_locked"] is True
    assert preview["target_year"] == 2025
    assert "<start-year>2030</start-year>" not in preview["preview_xml"]
    assert "<start-year>2025</start-year>" in preview["preview_xml"]


def test_first_tax_year_drives_generated_start_year(model):
    _setup(model, first_tax_year="2030")
    cfg = _config(model)
    preview = api.api_preview_provincial_coverage(
        model, {"config": cfg, "mode": "custom", "start_year": 2025},
    )["data"]
    assert preview["start_year_options"] == [2030]
    assert preview["target_year"] == 2030
    assert "<start-year>2030</start-year>" in preview["preview_xml"]
    near_term_links = [
        node for node in etree.fromstring(preview["preview_xml"].encode()).findall(".//linked-ghg-policy")
        if (node.findtext("linked-policy") or "").strip() == "CO2_LTG"
    ]
    assert near_term_links
    assert all((node.findtext("start-year") or "").strip() == "2030" for node in near_term_links)


def test_existing_custom_policy_is_reused_without_overwrite(model):
    _setup(model)
    custom = profiles.overlay_path(model, "policy", "custom_ah.xml")
    custom.parent.mkdir(parents=True, exist_ok=True)
    custom_text = (
        "<scenario><world><region name='AH'>"
        "<ghgpolicy name='CO2'><market>AH_CUSTOM</market></ghgpolicy>"
        "<linked-ghg-policy name='CO2_LongTerm_Link'>"
        "<policy-name>CO2</policy-name><market>AH_CUSTOM</market>"
        "<linked-policy>CO2_LTG</linked-policy><start-year>2025</start-year>"
        "</linked-ghg-policy></region></world></scenario>"
    )
    custom.write_text(custom_text, encoding="utf-8")
    cfg, tree = _tree(model)
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name="custom_ah").text = str(custom)
    _write(tree, cfg)
    provincial_carbon.clear_cache()
    preflight.clear_cache()

    before = _config(model)
    preview = api.api_preview_provincial_coverage(
        model, {"config": before, "mode": "custom", "start_year": 2025},
    )["data"]
    assert "AH" in preview["confirmed"]
    assert "AH" not in preview["missing"]
    assert custom.read_text(encoding="utf-8") == custom_text

    applied = api.api_apply_provincial_coverage(
        model,
        {"config": before, "revision": before["revision"], "mode": "custom", "start_year": 2025},
    )["data"]
    assert applied["applied"] is True
    assert custom.read_text(encoding="utf-8") == custom_text
    generated = profiles.overlay_path(model, "policy", applied["filename"]).read_text(encoding="utf-8")
    assert "<region name=\"AH\">" not in generated
    assert "AH_CUSTOM" not in generated


def test_preview_skips_user_local_co2_declaration_and_explains(model):
    _setup(model)
    custom = profiles.overlay_path(model, "policy", "custom_ah_decl.xml")
    custom.parent.mkdir(parents=True, exist_ok=True)
    custom_text = (
        "<scenario><world><region name='AH'>"
        "<ghgpolicy name='CO2'><market>AH_CUSTOM</market></ghgpolicy>"
        "</region></world></scenario>"
    )
    custom.write_text(custom_text, encoding="utf-8")
    cfg, tree = _tree(model)
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name="custom_ah_decl").text = str(custom)
    _write(tree, cfg)
    provincial_carbon.clear_cache()
    preflight.clear_cache()

    before = _config(model)
    preview = api.api_preview_provincial_coverage(
        model, {"config": before, "mode": "custom", "start_year": 2025},
    )["data"]
    assert "AH" in preview["missing"]
    assert '<region name="AH">' not in preview["preview_xml"]
    assert preview["generation_validation"]["regions"] == 30
    assert any("AH" in note and "跳过" in note for note in preview["generation_notes"])
    assert custom.read_text(encoding="utf-8") == custom_text

    applied = api.api_apply_provincial_coverage(
        model,
        {"config": before, "revision": before["revision"], "mode": "custom", "start_year": 2025},
    )["data"]
    assert applied["applied"] is True
    assert applied["skipped"] == ["AH"]
    assert "跳过" in applied["message"]
    generated = profiles.overlay_path(model, "policy", applied["filename"]).read_text(encoding="utf-8")
    assert '<region name="AH">' not in generated
    assert custom.read_text(encoding="utf-8") == custom_text


def test_final_run_config_check_uses_strict_profile_intent(model):
    _setup(model)
    # Build a final config tree that still has no provincial links.
    cfg, tree = _tree(model)
    build_dir = profiles.profile_dir(model) / "builds" / "final"
    build_dir.mkdir(parents=True)
    xml_dir = build_dir / "xml"
    xml_dir.mkdir()
    (xml_dir / "sample.xml").write_text("<scenario/>", encoding="utf-8")
    api.api_put_provincial_coverage(model, {"mode": "national_uniform"})
    preflight.clear_cache()
    resolved, _source, _warnings = preflight.resolve_active_tree(model)
    report = preflight.evaluate_tree(
        resolved, scenario_config.summary(resolved), source={
            "kind": "run-config", "provisional": False, "message": "final",
        }, profile_id=model, include_provincial=True,
    )
    assert report["provincial_coverage"]["blocking"] is True
    assert report["blocking"] is True
    assert any(issue["code"] == "provincial_coverage_missing" for issue in report["errors"])

    # The normal launch path re-checks and blocks before R/GCAM starts.
    with pytest.raises(RuntimeError, match="省级地区"):
        gcam_run.run_gcam(model)
