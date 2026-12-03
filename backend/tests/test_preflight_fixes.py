"""Structured 'go to fix' targets attached to preflight issues."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml import etree

from backend.tests.test_run_pipeline import model
from backend.app import api, config
from backend.app.services import preflight, profiles, scenario_config

POLICY_TARGET = "<policy-target-runner><tax-name>CO2_LTG</tax-name></policy-target-runner>"


def _client() -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def _get_data(client: TestClient, url: str, **params) -> dict:
    response = client.get(url, params=params or None)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _config_tree(pid: str):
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


def _add_component(tree, name: str, value: str) -> None:
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name=name).text = value


def _enable_find_path(pid: str, *, target_body: str = POLICY_TARGET,
                      target_name: str = "target.xml", target_value: str | None = None,
                      write_target: bool = True, stop_year: str = "2100") -> Path:
    cfg, tree = _config_tree(pid)
    _set_values(tree, "Bools", "find-path", "1")
    _set_values(tree, "Ints", "stop-year", stop_year)
    if target_value is not None or write_target:
        _set_values(
            tree, "Files", "policy-target-file",
            target_value if target_value is not None else f"../input/policy/{target_name}",
        )
    _write(tree, cfg)
    target = config.PATHS.policy_dir / target_name
    if write_target:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(target_body, encoding="utf-8")
    (config.PATHS.baseline_xml / "modeltime.xml").write_text(
        "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>",
        encoding="utf-8",
    )
    return target


def _valid_link(target: str = "CO2_LTG", region: str = "China") -> str:
    return (
        f"<scenario><world><region name='{region}'>"
        f"<linked-ghg-policy name='CO2_LongTerm_Link'>"
        f"<linked-policy>{target}</linked-policy>"
        f"</linked-ghg-policy></region></world></scenario>"
    )


def _prepare_unmatched_parameter(pid: str) -> Path:
    """Add one real policy component and an edit that matches no row."""
    cfg, tree = _config_tree(pid)
    _add_component(tree, "link", "../input/policy/link.xml")
    _write(tree, cfg)
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "link.xml").write_text(_valid_link(), encoding="utf-8")
    edits = profiles.overlay_root(pid) / "parameters.json"
    edits.parent.mkdir(parents=True, exist_ok=True)
    edits.write_text(
        json.dumps({"input/policy/link.xml": {"deadbeef": "CO2_LTG"}}),
        encoding="utf-8",
    )
    return edits


def _point_target(pid: str, model_relative: str, body: str) -> Path:
    """Set find-path target to a model-root-relative file and write its body."""
    cfg, tree = _config_tree(pid)
    _set_values(tree, "Bools", "find-path", "1")
    _set_values(tree, "Ints", "stop-year", "2100")
    _set_values(tree, "Files", "policy-target-file", f"../{model_relative}")
    _write(tree, cfg)
    target = config.PATHS.root / Path(model_relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    (config.PATHS.baseline_xml / "modeltime.xml").write_text(
        "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>",
        encoding="utf-8",
    )
    return target


def _issue(report: dict, code: str) -> dict:
    matches = [issue for issue in report["issues"] if issue["code"] == code]
    assert matches, f"missing issue {code}: {[i['code'] for i in report['issues']]}"
    return matches[0]


def _assert_fix(fix: dict, label: str, view: str, params: dict[str, str]) -> None:
    assert fix["label"] == label
    assert fix["view"] == view
    assert fix["params"] == params


def test_carbon_price_missing_has_primary_market_button_then_find_path(model):
    _enable_find_path(model)
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "carbon_price_missing")
    assert issue["severity"] == "error"
    assert len(issue["fixes"]) == 2
    _assert_fix(issue["fixes"][0], "去连接碳市场", "policy", {"market": "CO2_LTG"})
    _assert_fix(issue["fixes"][1], "关闭目标搜索", "scenario", {"focus": "find-path"})


def test_carbon_price_uncertain_is_a_warning_with_the_same_fix_order(model):
    _enable_find_path(
        model,
        target_body=POLICY_TARGET,
    )
    cfg, tree = _config_tree(model)
    _add_component(
        tree, "custom-link",
        "../input/gcamdata/xml/custom.xml",
    )
    _write(tree, cfg)
    (config.PATHS.baseline_xml / "custom.xml").write_text(
        "<scenario><world><region name='China'><custom-policy>"
        "<linked-market>CO2_LTG</linked-market></custom-policy></region></world></scenario>",
        encoding="utf-8",
    )
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "carbon_price_uncertain")
    assert issue["severity"] == "warning"
    _assert_fix(issue["fixes"][0], "去连接碳市场", "policy", {"market": "CO2_LTG"})
    _assert_fix(issue["fixes"][1], "关闭目标搜索", "scenario", {"focus": "find-path"})


def test_target_file_missing_without_a_target_gives_only_the_scenario_step(model):
    _enable_find_path(model, write_target=False, target_value=None)
    cfg, tree = _config_tree(model)
    file_group = tree.find("Files")
    node = next((n for n in file_group.findall("Value") if n.get("name") == "policy-target-file"), None)
    if node is not None:
        file_group.remove(node)
    _write(tree, cfg)
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "target_file_missing")
    assert issue["fixes"] == [
        {"label": "去选择政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
    ]


def test_target_file_missing_does_not_offer_xml_for_an_absent_file(model):
    _enable_find_path(
        model, target_value="../input/policy/does-not-exist.xml", write_target=False,
    )
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "target_file_missing")
    assert issue["fixes"] == [
        {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
    ]


@pytest.mark.parametrize("code,target_body", [
    ("target_file_invalid", "<policy-target-runner><tax-name>"),
    ("target_root_unexpected", "<not-a-runner><tax-name>CO2_LTG</tax-name></not-a-runner>"),
])
def test_broken_target_file_offers_scenario_then_the_real_xml_source(model, code, target_body):
    _enable_find_path(model, target_body=target_body)
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, code)
    assert issue["fixes"] == [
        {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
        {"label": "去查看 XML 源码", "view": "xml", "params": {"file": "input/policy/target.xml"}},
    ]


def test_input_file_missing_opens_the_config_component_and_its_expected_reference(model):
    cfg, tree = _config_tree(model)
    _add_component(tree, "broken-component", "../input/extra/does-not-exist.xml")
    _write(tree, cfg)
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "input_file_missing")
    assert issue["fixes"] == [
        {
            "label": "去检查配置组件",
            "view": "config",
            "params": {
                "component": "broken-component",
                "file": "../input/extra/does-not-exist.xml",
            },
        },
    ]


@pytest.mark.parametrize("body,code", [
    ("<scenario><broken>", "policy_xml_invalid"),
    ("<not-scenario/>", "policy_root_unexpected"),
])
def test_policy_xml_warnings_offer_xml_then_config(model, body, code):
    cfg, tree = _config_tree(model)
    _add_component(tree, "bad-policy", "../input/policy/bad.xml")
    _write(tree, cfg)
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "bad.xml").write_text(body, encoding="utf-8")
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, code)
    assert issue["fixes"] == [
        {"label": "去查看 XML 源码", "view": "xml", "params": {"file": "input/policy/bad.xml"}},
        {"label": "去检查配置文件与关联", "view": "config", "params": {"file": "../input/policy/bad.xml"}},
    ]


def test_parameter_edit_unmatched_uses_the_real_parameter_source(model):
    cfg, tree = _config_tree(model)
    _add_component(tree, "link", "../input/policy/link.xml")
    _write(tree, cfg)
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "link.xml").write_text(_valid_link(), encoding="utf-8")
    edits = profiles.overlay_root(model) / "parameters.json"
    edits.parent.mkdir(parents=True, exist_ok=True)
    edits.write_text(
        json.dumps({"input/policy/link.xml": {"deadbeef": "CO2_LTG"}}),
        encoding="utf-8",
    )
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "parameter_edit_unmatched")
    assert issue["severity"] == "warning"
    assert issue["fixes"] == [
        {"label": "去修改参数", "view": "parameter", "params": {"source": "input/policy/link.xml"}},
    ]


def test_run_preflight_unmatched_parameter_keeps_the_build_source_object(model):
    """A warning's file name must never replace the report's source object."""
    _prepare_unmatched_parameter(model)
    cfg, tree = _config_tree(model)
    _add_component(tree, "missing", "../input/extra/missing.xml")
    _write(tree, cfg)
    with _client() as client:
        first = _get_data(client, f"/api/profiles/{model}/run-preflight")
        assert first["cached"] is False
        assert isinstance(first["source"], dict)
        assert first["source"]["kind"] == "baseline"
        assert first["source"]["provisional"] is False
        assert first["provisional"] is False
        # Without a pending build the definite error still blocks exactly as
        # before; only the provisional preview relaxes blocking below.
        assert first["errors"]
        assert first["blocking"] is True
        issue = _issue(first, "parameter_edit_unmatched")
        assert issue["fixes"] == [
            {"label": "去修改参数", "view": "parameter", "params": {"source": "input/policy/link.xml"}},
        ]
        assert not any(item["code"] == "source_provisional" for item in first["warnings"])

        # The cached report has to keep the same source object and fix target.
        second = _get_data(client, f"/api/profiles/{model}/run-preflight")
        assert second["cached"] is True
        assert isinstance(second["source"], dict)
        assert second["source"] == first["source"]
        assert _issue(second, "parameter_edit_unmatched")["fixes"] == issue["fixes"]


def test_run_preflight_unmatched_parameter_with_csv_overlay_is_200_and_provisional(model):
    """A CSV overlay makes the preview provisional; it must not turn into a 500."""
    _prepare_unmatched_parameter(model)
    overlay = profiles.overlay_path(model, "data", "pending.csv")
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text("year,value\n2025,1\n", encoding="utf-8")
    cfg, tree = _config_tree(model)
    _add_component(tree, "missing", "../input/extra/missing.xml")
    _write(tree, cfg)

    with _client() as client:
        first = _get_data(client, f"/api/profiles/{model}/run-preflight")
        assert first["cached"] is False
        assert isinstance(first["source"], dict)
        assert first["source"]["kind"] == "baseline"
        assert first["source"]["provisional"] is True
        assert first["source"]["pending_build"] is True
        assert first["provisional"] is True
        # Definite errors stay visible but a provisional preview still does not
        # hard-block a save or a launch preview.
        assert first["errors"]
        assert first["blocking"] is False
        assert _issue(first, "parameter_edit_unmatched")["fixes"] == [
            {"label": "去修改参数", "view": "parameter", "params": {"source": "input/policy/link.xml"}},
        ]
        provisional = _issue(first, "source_provisional")
        assert provisional["message"] == first["source"]["message"]

        second = _get_data(client, f"/api/profiles/{model}/run-preflight")
        assert second["cached"] is True
        assert isinstance(second["source"], dict)
        assert second["source"] == first["source"]
        assert second["provisional"] is True
        assert second["blocking"] is False


def test_run_preflight_unmatched_parameter_with_stale_build_keeps_source(model):
    """Stale-build previews also exercise the provisional source message."""
    _prepare_unmatched_parameter(model)
    cfg, tree = _config_tree(model)
    _add_component(tree, "missing", "../input/extra/missing.xml")
    _write(tree, cfg)
    build_dir = profiles.profile_dir(model) / "builds" / "20260101-000000-stale"
    xml_dir = build_dir / "xml"
    xml_dir.mkdir(parents=True)
    (xml_dir / "sample.xml").write_text("<scenario/>", encoding="utf-8")
    (build_dir / "manifest.json").write_text(json.dumps({
        "build_id": build_dir.name,
        "status": "success",
        "xml_dir": str(xml_dir),
        "input_signature": "outdated-signature",
        "model_root": str(config.PATHS.root),
    }), encoding="utf-8")

    with _client() as client:
        first = _get_data(client, f"/api/profiles/{model}/run-preflight")
        assert isinstance(first["source"], dict)
        assert first["source"]["kind"] == "stale-build"
        assert first["source"]["stale"] is True
        assert first["source"]["provisional"] is True
        assert first["provisional"] is True
        assert first["errors"]
        assert first["blocking"] is False
        assert _issue(first, "parameter_edit_unmatched")["fixes"] == [
            {"label": "去修改参数", "view": "parameter", "params": {"source": "input/policy/link.xml"}},
        ]
        assert _issue(first, "source_provisional")["message"] == first["source"]["message"]

        second = _get_data(client, f"/api/profiles/{model}/run-preflight")
        assert second["cached"] is True
        assert second["source"] == first["source"]
        assert second["blocking"] is False


def test_evaluate_config_file_keeps_run_config_source_for_the_cli_consumer(model):
    """The final generated-config check is also an evaluate_tree consumer."""
    cfg, _tree = _config_tree(model)
    source = {
        "kind": "run-config",
        "build_id": "fixture-build",
        "stale": False,
        "provisional": False,
        "reused_baseline": False,
        "xml_dir": str(config.PATHS.baseline_xml),
        "message": "使用本次真实运行的最终配置检查。",
    }
    report = preflight.evaluate_config_file(
        cfg, source=source,
        extra_warnings=[{"message": "link.xml 有 1 项指定值已找不到对应参数。", "source": "input/policy/link.xml"}],
    )
    assert report["source"] == source
    assert report["provisional"] is False
    issue = _issue(report, "parameter_edit_unmatched")
    assert issue["fixes"] == [
        {"label": "去修改参数", "view": "parameter", "params": {"source": "input/policy/link.xml"}},
    ]


def test_find_path_full_horizon_opens_stop_year(model):
    _enable_find_path(model, stop_year="2050")
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "find_path_full_horizon")
    assert issue["fixes"] == [
        {"label": "去调整停止年", "view": "scenario", "params": {"focus": "stop-year"}},
    ]


def test_provincial_coverage_review_offers_policy_when_a_market_exists(model):
    _enable_find_path(model)
    cfg, tree = _config_tree(model)
    _add_component(tree, "socio", "../input/gcamdata/xml/socioeconomics_CHINA.xml")
    _add_component(tree, "link", "../input/policy/link.xml")
    _write(tree, cfg)
    (config.PATHS.baseline_xml / "socioeconomics_CHINA.xml").write_text(
        "<scenario><world><region name='SC'/><region name='CQ'/></world></scenario>",
        encoding="utf-8",
    )
    (config.PATHS.policy_dir / "link.xml").write_text(_valid_link("SC"), encoding="utf-8")
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "provincial_coverage_review")
    assert issue["fixes"] == [
        {"label": "去检查碳市场覆盖", "view": "policy", "params": {"market": "CO2_LTG"}},
    ]


def test_every_error_and_warning_has_a_fixes_array_and_unknown_codes_are_empty(model):
    _enable_find_path(model)
    cfg, tree = _config_tree(model)
    _add_component(tree, "broken-component", "../input/extra/does-not-exist.xml")
    _add_component(tree, "bad-policy", "../input/policy/bad.xml")
    _write(tree, cfg)
    (config.PATHS.policy_dir / "bad.xml").write_text("<scenario><broken>", encoding="utf-8")
    report = api.api_run_preflight(model)["data"]
    assert report["errors"] and report["warnings"]
    for issue in report["errors"] + report["warnings"]:
        assert isinstance(issue["fixes"], list)
    assert _issue(report, "input_file_missing")["fixes"]
    unknown = scenario_config.preflight_findings({
        "issues": [{
            "severity": "warning",
            "code": "totally_unknown_code",
            "message": "unknown",
            "detail": "",
            "file": "",
        }],
        "policy_consumption": {"status": "not_required"},
    })[0]
    assert unknown.as_dict()["fixes"] == []


def test_model_root_relative_xml_fix_target_is_accepted_by_the_xml_editor(model):
    loaded = api.api_xml_content(model, "xml", "input/gcamdata/xml/sample.xml")["data"]
    assert loaded["text"] == "<scenario/>"
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "fixture.xml").write_text("<scenario/>", encoding="utf-8")
    policy = api.api_xml_content(model, "xml", "input/policy/fixture.xml")["data"]
    assert policy["text"] == "<scenario/>"


def test_xml_editor_keeps_legacy_kind_and_path_compatibility(model):
    assert api.api_xml_content(model, "xml", "sample.xml")["data"]["text"] == "<scenario/>"
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "legacy.xml").write_text("<scenario><policy/></scenario>", encoding="utf-8")
    policy = api.api_xml_content(model, "policy", "legacy.xml")["data"]
    assert policy["text"] == "<scenario><policy/></scenario>"
    config.PATHS.extra_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.extra_dir / "legacy.xml").write_text("<scenario><extra/></scenario>", encoding="utf-8")
    extra = api.api_xml_content(model, "extra", "legacy.xml")["data"]
    assert extra["text"] == "<scenario><extra/></scenario>"


def test_target_under_input_solution_offers_only_the_scenario_action_on_both_routes(model):
    """A configuration target outside the XML editor roots must not offer XML."""
    _point_target(model, "input/solution/pm_target.xml", "<policy-target-runner><tax-name>")
    with _client() as client:
        report = _get_data(client, f"/api/profiles/{model}/run-preflight")
        issue = _issue(report, "target_file_invalid")
        assert issue["fixes"] == [
            {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
        ]
        assert all(fix["view"] != "xml" for fix in issue["fixes"])

        legacy = _get_data(client, f"/api/profiles/{model}/preflight")
        finding = next(item for item in legacy["findings"] if item["code"] == "target_file_invalid")
        assert finding["level"] == "blocker"
        assert finding["fixes"] == [
            {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
        ]

        # The old buggy target really is unreadable through the editor; the
        # point of the fix is that it is no longer advertised as a button.
        blocked = client.get(
            "/api/xml/content",
            params={"profile_id": model, "kind": "xml", "path": "input/solution/pm_target.xml"},
        )
        assert blocked.status_code == 404


@pytest.mark.parametrize("model_relative", [
    "input/policy/target.xml",
    "input/extra/target.xml",
    "input/gcamdata/xml/target.xml",
])
def test_supported_target_xml_fix_round_trips_on_both_preflight_routes(model, model_relative):
    body = "<policy-target-runner><tax-name>"
    _point_target(model, model_relative, body)
    with _client() as client:
        report = _get_data(client, f"/api/profiles/{model}/run-preflight")
        issue = _issue(report, "target_file_invalid")
        assert issue["fixes"] == [
            {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
            {"label": "去查看 XML 源码", "view": "xml", "params": {"file": model_relative}},
        ]
        loaded = _get_data(
            client, "/api/xml/content",
            profile_id=model, kind="xml", path=model_relative,
        )
        assert loaded["text"] == body
        assert loaded["is_overlay"] is False

        legacy = _get_data(client, f"/api/profiles/{model}/preflight")
        finding = next(item for item in legacy["findings"] if item["code"] == "target_file_invalid")
        assert finding["fixes"] == issue["fixes"]
        loaded_again = _get_data(
            client, "/api/xml/content",
            profile_id=model, kind="xml", path=finding["fixes"][1]["params"]["file"],
        )
        assert loaded_again["text"] == body


def test_overlay_only_target_xml_fix_round_trips_and_keeps_blocking(model):
    filename = "pm_overlay_only.xml"
    model_relative = f"input/policy/{filename}"
    baseline = _enable_find_path(
        model, target_name=filename, target_value=f"../{model_relative}", write_target=False,
    )
    overlay = profiles.overlay_path(model, "policy", filename)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    body = "<policy-target-runner><tax-name>"
    overlay.write_text(body, encoding="utf-8")
    assert not baseline.exists()

    with _client() as client:
        url = f"/api/profiles/{model}/run-preflight"
        report = _get_data(client, url)
        assert report["blocking"] is True
        issue = _issue(report, "target_file_invalid")
        assert issue["fixes"] == [
            {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
            {"label": "去查看 XML 源码", "view": "xml", "params": {"file": model_relative}},
        ]
        loaded = _get_data(
            client, "/api/xml/content",
            profile_id=model, kind="xml", path=issue["fixes"][1]["params"]["file"],
        )
        assert loaded["text"] == body
        assert loaded["is_overlay"] is True
        assert Path(loaded["path"]).samefile(overlay)

        cached = _get_data(client, url)
        assert cached["cached"] is True
        assert cached["blocking"] is True
        assert _issue(cached, "target_file_invalid")["fixes"] == issue["fixes"]

        legacy = _get_data(client, f"/api/profiles/{model}/preflight")
        assert any(item["code"] == "target_file_missing" for item in legacy["findings"])

        overlay.unlink()
        missing_report = _get_data(client, url)
        assert missing_report["cached"] is False
        assert missing_report["blocking"] is True
        assert _issue(missing_report, "target_file_missing")["fixes"] == issue["fixes"][:1]
        missing_xml = client.get(
            "/api/xml/content", params={"profile_id": model, "kind": "xml", "path": model_relative},
        )
        assert missing_xml.status_code == 404


@pytest.mark.parametrize("body,code", [
    ("<scenario><overlay>", "policy_xml_invalid"),
    ("<not-scenario/>", "policy_root_unexpected"),
])
def test_overlay_only_policy_component_fix_round_trips(model, body, code):
    filename = "overlay_only_component.xml"
    model_relative = f"input/policy/{filename}"
    config_reference = f"../{model_relative}"
    cfg, tree = _config_tree(model)
    _add_component(tree, "overlay-policy", config_reference)
    _write(tree, cfg)
    overlay = profiles.overlay_path(model, "policy", filename)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(body, encoding="utf-8")
    assert not (config.PATHS.policy_dir / filename).exists()

    with _client() as client:
        url = f"/api/profiles/{model}/run-preflight"
        report = _get_data(client, url)
        assert report["blocking"] is False
        issue = _issue(report, code)
        assert issue["fixes"] == [
            {"label": "去查看 XML 源码", "view": "xml", "params": {"file": model_relative}},
            {"label": "去检查配置文件与关联", "view": "config", "params": {"file": config_reference}},
        ]
        loaded = _get_data(
            client, "/api/xml/content",
            profile_id=model, kind="xml", path=issue["fixes"][0]["params"]["file"],
        )
        assert loaded["text"] == body
        assert loaded["is_overlay"] is True
        assert Path(loaded["path"]).samefile(overlay)

        overlay.unlink()
        missing_report = _get_data(client, url)
        assert missing_report["blocking"] is True
        assert _issue(missing_report, "input_file_missing")["fixes"] == [
            {"label": "去检查配置组件", "view": "config",
             "params": {"component": "overlay-policy", "file": config_reference}},
        ]
        missing_xml = client.get(
            "/api/xml/content", params={"profile_id": model, "kind": "xml", "path": model_relative},
        )
        assert missing_xml.status_code == 404


def test_policy_xml_fix_reads_the_profile_overlay_content(model):
    cfg, tree = _config_tree(model)
    _add_component(tree, "bad-policy", "../input/policy/bad.xml")
    _write(tree, cfg)
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "bad.xml").write_text("<scenario><broken>", encoding="utf-8")
    overlay = profiles.overlay_path(model, "policy", "bad.xml")
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text("<scenario><overlay>", encoding="utf-8")

    with _client() as client:
        report = _get_data(client, f"/api/profiles/{model}/run-preflight")
        issue = _issue(report, "policy_xml_invalid")
        xml_fix = next(fix for fix in issue["fixes"] if fix["view"] == "xml")
        assert xml_fix["params"]["file"] == "input/policy/bad.xml"
        loaded = _get_data(
            client, "/api/xml/content",
            profile_id=model, kind="xml", path=xml_fix["params"]["file"],
        )
        assert loaded["text"] == "<scenario><overlay>"
        assert loaded["is_overlay"] is True


def test_xml_fix_omitted_when_editor_serves_a_different_file(model):
    filename = "same_name.xml"
    model_relative = f"input/policy/{filename}"
    other_id = profiles.create_profile("other")["id"]
    checked = profiles.overlay_path(other_id, "policy", filename)
    checked.parent.mkdir(parents=True, exist_ok=True)
    checked.write_text("<policy-target-runner><tax-name>", encoding="utf-8")
    _enable_find_path(model, target_value=str(checked), write_target=False)
    current_overlay = profiles.overlay_path(model, "policy", filename)
    current_overlay.parent.mkdir(parents=True, exist_ok=True)
    current_overlay.write_text(POLICY_TARGET, encoding="utf-8")

    with _client() as client:
        loaded = _get_data(client, "/api/xml/content", profile_id=model, kind="xml", path=model_relative)
        assert loaded["text"] == POLICY_TARGET
        assert loaded["is_overlay"] is True
        assert Path(loaded["path"]).samefile(current_overlay)

        report = _get_data(client, f"/api/profiles/{model}/run-preflight")
        issue = _issue(report, "target_file_invalid")
        assert Path(issue["file"]).samefile(checked)
        assert issue["fixes"] == [
            {"label": "去检查政策目标文件", "view": "scenario", "params": {"focus": "target-file"}},
        ]

        legacy = _get_data(client, f"/api/profiles/{model}/preflight")
        finding = next(item for item in legacy["findings"] if item["code"] == "target_file_invalid")
        assert finding["fixes"] == issue["fixes"]


def test_config_reference_still_supports_input_solution_while_xml_does_not(model):
    cfg, tree = _config_tree(model)
    _set_values(tree, "Files", "xmlInputFileName", "../input/solution/missing_modeltime.xml")
    _write(tree, cfg)
    report = api.api_run_preflight(model)["data"]
    issue = _issue(report, "input_file_missing")
    assert issue["fixes"] == [
        {
            "label": "去检查配置组件",
            "view": "config",
            "params": {"file": "../input/solution/missing_modeltime.xml"},
        },
    ]


def test_old_preflight_findings_keep_legacy_shape_and_pass_fixes_through(model):
    _enable_find_path(model)
    result = api.api_preflight(model)["data"]
    finding = next(item for item in result["findings"] if item["code"] == "target_price_unused")
    assert finding["level"] == "blocker"
    assert finding["hint"] == "请启用与目标文件配套的区域碳市场组件，或关闭「全球气候目标搜索」。"
    assert finding["components"] == []
    assert finding["fixes"] == [
        {"label": "去连接碳市场", "view": "policy", "params": {"market": "CO2_LTG"}},
        {"label": "关闭目标搜索", "view": "scenario", "params": {"focus": "find-path"}},
    ]
    assert set(finding) == {"level", "code", "message", "hint", "components", "fixes"}


def test_old_preflight_warning_keeps_alias_and_fixes(model):
    cfg, tree = _config_tree(model)
    _add_component(tree, "bad-policy", "../input/policy/bad.xml")
    _write(tree, cfg)
    config.PATHS.policy_dir.mkdir(parents=True, exist_ok=True)
    (config.PATHS.policy_dir / "bad.xml").write_text("<scenario><broken>", encoding="utf-8")
    result = api.api_preflight(model)["data"]
    finding = next(item for item in result["findings"] if item["code"] == "policy_parse")
    assert finding["level"] == "warning"
    assert finding["fixes"] == [
        {"label": "去查看 XML 源码", "view": "xml", "params": {"file": "input/policy/bad.xml"}},
        {"label": "去检查配置文件与关联", "view": "config", "params": {"file": "../input/policy/bad.xml"}},
    ]


def test_old_preflight_exception_branch_still_shape_compatible_with_empty_fixes(model, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("fixture failure")

    monkeypatch.setattr(scenario_config, "preflight", boom)
    result = api.api_preflight(model)["data"]
    assert result["findings"] == [{
        "level": "blocker",
        "code": "missing_input",
        "message": "fixture failure",
        "hint": "",
        "components": [],
        "fixes": [],
    }]
