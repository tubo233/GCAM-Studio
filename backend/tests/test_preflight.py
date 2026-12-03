"""Targeted regressions for the unified input preflight and find-path evidence."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from lxml import etree

from backend.tests.test_run_pipeline import model
from backend.app import api, config
from backend.app.services import gcam_run, jobs, parameter_editor, preflight, profiles, r_build, scenario_config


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


def _setup_find_path(pid: str, *, target_text: str | None = None,
                     component_xml: str | None = None, stop_year: str = "2100") -> tuple[Path, Path]:
    cfg, tree = _config_tree(pid)
    policy = config.PATHS.policy_dir
    policy.mkdir(parents=True, exist_ok=True)
    target = policy / "target.xml"
    target.write_text(target_text or "<policy-target-runner><tax-name>CO2_LTG</tax-name></policy-target-runner>")
    _set_values(tree, "Bools", "find-path", "1")
    _set_values(tree, "Ints", "stop-year", stop_year)
    _set_values(tree, "Files", "policy-target-file", str(target))
    link = policy / "link.xml"
    if component_xml is not None:
        link.write_text(component_xml)
        etree.SubElement(tree.find("ScenarioComponents"), "Value", name="carbon-link").text = str(link)
    _write(tree, cfg)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text(
        "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>"
    )
    return target, link


def _valid_link(region: str = "China", target: str = "CO2_LTG") -> str:
    return (
        f"<scenario><world><region name='{region}'>"
        f"<linked-ghg-policy name='CO2_LongTerm_Link'>"
        f"<linked-policy>{target}</linked-policy>"
        f"</linked-ghg-policy></region></world></scenario>"
    )


def _write_build(pid: str, xml_body: str, *, build_id: str = "actual-new",
                 signature: str | None = None, status: str = "success") -> dict:
    build_dir = profiles.profile_dir(pid) / "builds" / build_id
    xml_dir = build_dir / "xml"
    xml_dir.mkdir(parents=True, exist_ok=True)
    (xml_dir / "sample.xml").write_text(xml_body, encoding="utf-8")
    modeltime = config.PATHS.baseline_xml / "modeltime.xml"
    if modeltime.is_file():
        (xml_dir / "modeltime.xml").write_text(modeltime.read_text(encoding="utf-8"), encoding="utf-8")
    manifest = {
        "build_id": build_id,
        "profile_id": pid,
        "status": status,
        "xml_dir": str(xml_dir),
        "input_signature": r_build.input_signature(pid) if signature is None else signature,
        "model_root": str(config.PATHS.root),
    }
    (build_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def _process_with_target_status(status: str | None, *, repeated: bool = False):
    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        db_dir = run_dir / "database_basexdb"
        db_dir.mkdir()
        (db_dir / "tbl.basex").touch()
        report = run_dir / "logs/target_finder_log.txt"
        if status is not None:
            lines = []
            if repeated:
                lines.extend([
                    "Current: 6.60813 Target: 4.5 In year: 2100",
                    "Current: 6.60813 Target: 4.5 In year: 2100",
                ])
            lines.append(f"Target finding for all years completed with status {status}.")
            report.write_text("\n".join(lines), encoding="utf-8")
        elif repeated:
            report.write_text("Current: 6.60813 Target: 4.5 In year: 2100", encoding="utf-8")
        kwargs["log_fn"]("All model periods solved correctly.")
        return 0

    return process


def test_run_endpoint_blocks_before_enqueue_and_before_r(model, monkeypatch):
    _setup_find_path(model, component_xml="<scenario><!-- <linked-policy>CO2_LTG</linked-policy> --></scenario>")
    submitted = []
    monkeypatch.setattr(api.jobs.MANAGER, "submit", lambda *a, **k: submitted.append(a) or pytest.fail("must not enqueue"))
    monkeypatch.setattr(r_build, "run_build", lambda *a, **k: pytest.fail("must not start R"))
    monkeypatch.setattr(gcam_run, "run_streaming", lambda *a, **k: pytest.fail("must not start GCAM"))

    with pytest.raises(api.HTTPException) as exc:
        api.api_start_run(model, {})
    assert exc.value.status_code == 400
    assert "CO2_LTG" in str(exc.value.detail)
    assert "R/GCAM" in str(exc.value.detail)
    assert submitted == []

    inputs = api.api_run_inputs(model)["data"]
    assert inputs["preflight"]["blocking"] is True
    assert inputs["errors"] and "CO2_LTG" in inputs["errors"][0]


def test_dry_run_returns_complete_errors_without_starting_gcam(model, monkeypatch):
    _setup_find_path(model, component_xml="<scenario><!-- <linked-policy>CO2_LTG</linked-policy> --></scenario>")
    cfg, tree = _config_tree(model)
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name="missing").text = str(
        config.PATHS.policy_dir / "does-not-exist.xml"
    )
    _write(tree, cfg)
    monkeypatch.setattr(gcam_run, "run_streaming", lambda *a, **k: pytest.fail("dry-run must not start GCAM"))

    result = gcam_run.run_gcam(model, dry_run=True)
    assert result["status"] == "dry-run"
    codes = {issue["code"] for issue in result["preflight"]["errors"]}
    assert {"input_file_missing", "carbon_price_missing"} <= codes
    assert len(result["input_errors"]) >= 2
    assert any("does-not-exist.xml" in message for message in result["input_errors"])
    assert any("CO2_LTG" in message for message in result["input_errors"])
    assert not list(Path(result["run_dir"]).glob("database_basexdb"))


@pytest.mark.parametrize("component_xml,consumed,status", [
    (_valid_link(), True, "consumed"),
    ("<scenario><world><region name='China'><ctax-input name='CO2_LTG'/></region></world></scenario>", True, "consumed"),
    ("<scenario><world><global-technology-database><location-info><technology><period>"
     "<ctax-input name='CO2_LTG'/></period></technology></location-info></global-technology-database>"
     "</world></scenario>", True, "consumed"),
    ("<scenario><linked-ghg-policy name='link'><linked-policy>CO2_LTG</linked-policy></linked-ghg-policy></scenario>", False, "missing"),
    ("<scenario><world><region name='China'><ghgpolicy name='CO2_LTG'><market>global</market></ghgpolicy></region></world></scenario>", False, "missing"),
    ("<scenario name='CO2_LTG'><world><region name='China'><ghgpolicy name='CO2_LTG'/></region></world></scenario>", False, "missing"),
    ("<scenario><!-- <linked-policy>CO2_LTG</linked-policy> --></scenario>", False, "missing"),
])
def test_real_links_count_but_declarations_comments_and_regionless_links_do_not(
    model, component_xml, consumed, status
):
    _setup_find_path(model, component_xml=component_xml)
    report = preflight.check_profile(model)
    assert report["policy_consumption"]["status"] == status
    if consumed:
        assert not report["errors"]
        assert report["blocking"] is False
    else:
        assert any(issue["code"] == "carbon_price_missing" for issue in report["errors"])
        assert report["blocking"] is True


def test_unknown_custom_semantics_is_uncertain_not_a_false_block(model):
    _setup_find_path(
        model,
        component_xml=(
            "<scenario><world><region name='China'><custom-policy>"
            "<linked-market>CO2_LTG</linked-market></custom-policy></region></world></scenario>"
        ),
    )
    report = preflight.check_profile(model)
    assert report["policy_consumption"]["status"] == "uncertain"
    assert not report["errors"]
    assert report["blocking"] is False
    assert any(issue["code"] == "carbon_price_uncertain" for issue in report["warnings"])


def test_find_path_off_does_not_require_carbon_link(model):
    _setup_find_path(model, component_xml="<scenario/>")
    cfg, tree = _config_tree(model)
    _set_values(tree, "Bools", "find-path", "0")
    _write(tree, cfg)
    report = preflight.check_profile(model)
    assert report["policy_consumption"]["status"] == "not_required"
    assert not report["errors"]


def test_legal_overlay_and_parameter_edit_are_used_by_preflight(model):
    _setup_find_path(
        model,
        component_xml=(
            "<scenario><world><region name='China'><linked-ghg-policy name='link'>"
            "<linked-policy>CO2</linked-policy></linked-ghg-policy></region></world></scenario>"
        ),
    )
    before = preflight.check_profile(model)
    assert any(issue["code"] == "carbon_price_missing" for issue in before["errors"])

    source_key = "input/policy/link.xml"
    rows = parameter_editor.search_rows(model, source_key, "CO2", "linked-policy")["rows"]
    assert rows
    parameter_editor.save_rows(
        model, source_key,
        [{"id": rows[0]["id"], "before": "CO2", "value": "CO2_LTG"}],
    )
    edited = preflight.check_profile(model)
    assert edited["policy_consumption"]["status"] == "consumed"
    assert not edited["errors"]

    # The parameter edit changes only the target value bytes in the effective
    # file; the retained source file stays byte-for-byte intact.
    source_path = config.PATHS.policy_dir / "link.xml"
    original_bytes = source_path.read_bytes()
    edited_file = parameter_editor.effective_file(
        model, source_key, source_path, parameter_editor.edits(model)
    )
    expected_bytes = original_bytes.replace(b">CO2<", b">CO2_LTG<", 1)
    assert edited_file.read_bytes() == expected_bytes
    assert source_path.read_bytes() == original_bytes

    # The overlay (not the original model file) must win in the actual run config.
    overlay = profiles.overlay_path(model, "policy", "link.xml")
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(_valid_link("SC"))
    dry = gcam_run.run_gcam(model, dry_run=True)
    assert not dry["input_errors"]
    config_tree = etree.parse(dry["config"])
    effective = Path(config_tree.findall("ScenarioComponents/Value")[-1].text)
    assert effective.is_file()
    payload = effective.read_bytes()
    assert payload == _valid_link("SC").encode("utf-8")
    parsed = etree.fromstring(payload)
    assert parsed.xpath("string(//region/@name)") == "SC"
    assert parsed.xpath("string(//linked-policy)") == "CO2_LTG"


def test_rebuild_request_marks_preview_as_not_final_evidence(model):
    _setup_find_path(model, component_xml="<scenario/>")
    report = preflight.check_profile(model, rebuild=True)
    assert report["source"]["kind"] == "rebuild-preview"
    assert report["source"]["provisional"] is True
    assert report["blocking"] is False
    assert any(issue["code"] == "carbon_price_missing" for issue in report["errors"])


def test_stale_build_is_provisional_not_final_evidence(model):
    _setup_find_path(model, component_xml="<scenario/>")
    build_dir = profiles.profile_dir(model) / "builds" / "20260101-000000-stale"
    xml_dir = build_dir / "xml"
    xml_dir.mkdir(parents=True)
    (xml_dir / "sample.xml").write_text("<scenario/>")
    (build_dir / "manifest.json").write_text(json.dumps({
        "build_id": build_dir.name,
        "status": "success",
        "xml_dir": str(xml_dir),
        "input_signature": "outdated-signature",
        "model_root": str(config.PATHS.root),
    }), encoding="utf-8")

    report = preflight.check_profile(model)
    assert report["source"]["kind"] == "stale-build"
    assert report["source"]["stale"] is True
    assert report["provisional"] is True
    assert report["blocking"] is False
    assert any(issue["code"] == "carbon_price_missing" for issue in report["errors"])
    assert any(issue["code"] == "source_provisional" for issue in report["warnings"])


def test_config_revision_change_blocks_formal_run_but_not_dry_check(model, monkeypatch):
    old_revision = api.api_run_inputs(model)["data"]["revision"]
    cfg, tree = _config_tree(model)
    _set_values(tree, "Strings", "scenarioName", "changed after preview")
    _write(tree, cfg)
    monkeypatch.setattr(api.jobs.MANAGER, "submit", lambda *a, **k: pytest.fail("must not enqueue"))

    with pytest.raises(api.HTTPException) as exc:
        api.api_start_run(model, {"config_revision": old_revision})
    assert exc.value.status_code == 409
    assert "重新检查" in str(exc.value.detail)


def test_input_advice_returns_structured_errors_and_legacy_lists(model):
    _setup_find_path(model, component_xml="<scenario/>")
    draft = api.api_get_config(model)["data"]
    result = api.api_input_advice(model, draft)["data"]
    assert result["preflight"]["blocking"] is True
    assert any(issue["code"] == "carbon_price_missing" for issue in result["preflight"]["errors"])
    assert result["errors"] and isinstance(result["warnings"], list)
    assert all(isinstance(item, str) for item in result["errors"])


def test_preflight_report_is_cached(model):
    _setup_find_path(model, component_xml=_valid_link())
    first = preflight.check_profile(model)
    second = preflight.check_profile(model)
    assert first["cached"] is False
    assert second["cached"] is True
    assert second["policy_consumption"]["status"] == "consumed"


@pytest.mark.parametrize("status,expected_error,expected_status", [
    ("1", None, "success"),
    ("0", "未达标", "failed"),
    (None, "日志缺失", "failed"),
    ("", "缺少最终状态", "failed"),
])
def test_find_path_requires_final_positive_status(model, monkeypatch, status, expected_error, expected_status):
    _setup_find_path(model, component_xml=_valid_link())
    if status == "":
        def process(cmd, **kwargs):
            run_dir = kwargs["log_path"].parent
            db_dir = run_dir / "database_basexdb"
            db_dir.mkdir()
            (db_dir / "tbl.basex").touch()
            (run_dir / "logs/target_finder_log.txt").write_text(
                "Target finding for all years completed with status", encoding="utf-8"
            )
            kwargs["log_fn"]("All model periods solved correctly.")
            return 0
    else:
        process = _process_with_target_status(status)
    monkeypatch.setattr(gcam_run, "run_streaming", process)

    if expected_error:
        with pytest.raises(RuntimeError, match=expected_error):
            gcam_run.run_gcam(model)
        saved = gcam_run.list_runs(model)[0]
        assert saved["status"] == expected_status
    else:
        result = gcam_run.run_gcam(model)
        assert result["status"] == expected_status
        assert result["target_status"] == "1"
        assert gcam_run.list_runs(model)[0]["target_status"] == "1"


def test_repeated_displayed_values_do_not_cause_a_false_failure(model, monkeypatch):
    _setup_find_path(model, component_xml=_valid_link())
    monkeypatch.setattr(gcam_run, "run_streaming", _process_with_target_status("1", repeated=True))
    result = gcam_run.run_gcam(model)
    assert result["status"] == "success"
    assert result["target_status"] == "1"


# ---------------------------------------------------------------------------
# Real GCAM v8.2 direct-consumer semantics
#
# The shipped exe/gcam.exe string table contains the XML input names "CO2",
# "Non-CO2" and "ctax-input".  It does not contain "ghg-input" or
# "policy-input", so those aliases must stay uncertain rather than become
# false proof of a carbon-market connection.
# ---------------------------------------------------------------------------

def test_real_gcam_builtin_co2_tag_is_a_direct_consumer_not_an_uncertain_flood(model):
    body = (
        "<scenario><world><region name='China'><supplysector name='s'>"
        + "<CO2 name='CO2'/>" * 20000
        + "</supplysector></region></world></scenario>"
    )
    _setup_find_path(
        model,
        target_text="<policy-target-runner><target-value>4.5</target-value></policy-target-runner>",
        component_xml=body,
    )
    report = preflight.check_profile(model)
    consumption = report["policy_consumption"]
    assert consumption["target"] == "CO2"
    assert consumption["target_kind"] == "builtin-co2"
    assert consumption["status"] == "consumed"
    assert 0 < len(consumption["evidence"]) <= preflight.MAX_SCAN_SAMPLES
    assert consumption["uncertain"] == []
    assert consumption["uncertain_count"] == 0
    assert not report["errors"]
    assert report["blocking"] is False
    # The diagnostic sample stays small even though the component is large.
    assert len(json.dumps(report["policy_consumption"])) < 20000


def test_standard_ssp3_co2_inputs_do_not_confirm_an_isolated_co2_ltg_tax(model):
    component = (
        "<scenario><world><region name='China'>"
        "<supplysector name='electricity'><subsector name='coal'><technology name='old'>"
        "<period year='2025'><CO2 name='CO2'/></period>"
        "</technology></subsector></supplysector>"
        "<ghgpolicy name='CO2_LTG'><market>global</market>"
        "<fixedTax year='2020' fillout='1'>0</fixedTax></ghgpolicy>"
        "</region></world></scenario>"
    )
    _setup_find_path(model, component_xml=component)
    report = preflight.check_profile(model)
    consumption = report["policy_consumption"]
    assert consumption["target"] == "CO2_LTG"
    assert consumption["target_kind"] == "custom"
    assert consumption["status"] == "missing"
    assert consumption["evidence"] == []
    assert consumption["declarations_count"] > 0
    assert any(issue["code"] == "carbon_price_missing" for issue in report["errors"])
    assert report["blocking"] is True


@pytest.mark.parametrize("component_xml", [
    "<scenario><world><region name='China'><Non-CO2 name='CO2_LTG'/></region></world></scenario>",
    "<scenario><world><region name='China'><ctax-input name='CO2_LTG'/></region></world></scenario>",
])
def test_gcam_supported_direct_named_consumers_count_for_custom_market(model, component_xml):
    _setup_find_path(model, component_xml=component_xml)
    report = preflight.check_profile(model)
    assert report["policy_consumption"]["status"] == "consumed"
    assert report["policy_consumption"]["evidence"][0]["tag"] in {"Non-CO2", "ctax-input"}
    assert not report["errors"]
    assert report["blocking"] is False


def test_unsupported_ghg_input_alias_is_uncertain_not_evidence(model):
    _setup_find_path(
        model,
        component_xml="<scenario><world><region name='China'><ghg-input name='CO2_LTG'/></region></world></scenario>",
    )
    report = preflight.check_profile(model)
    assert report["policy_consumption"]["status"] == "uncertain"
    assert report["policy_consumption"]["evidence"] == []
    assert any(issue["code"] == "carbon_price_uncertain" for issue in report["warnings"])
    assert report["blocking"] is False


def test_co2_tag_with_custom_name_is_not_a_custom_market_consumer(model):
    _setup_find_path(
        model,
        component_xml="<scenario><world><region name='China'><CO2 name='CO2_LTG'/></region></world></scenario>",
    )
    report = preflight.check_profile(model)
    assert report["policy_consumption"]["status"] == "uncertain"
    assert report["policy_consumption"]["evidence"] == []
    assert report["blocking"] is False


def test_target_runner_file_contents_are_not_connection_evidence(model):
    target_text = (
        "<policy-target-runner><tax-name>CO2_LTG</tax-name>"
        "<region name='China'><linked-ghg-policy name='fake'>"
        "<linked-policy>CO2_LTG</linked-policy>"
        "</linked-ghg-policy></region></policy-target-runner>"
    )
    _setup_find_path(model, target_text=target_text, component_xml="<scenario/>")
    report = preflight.check_profile(model)
    consumption = report["policy_consumption"]
    assert consumption["status"] == "missing"
    assert consumption["evidence"] == []
    assert consumption["searched_files"] == consumption["scanned_files"]
    assert any(issue["code"] == "carbon_price_missing" for issue in report["errors"])
    assert report["blocking"] is True


def test_stale_build_preview_uses_baseline_not_the_stale_generated_xml(model):
    _setup_find_path(model, component_xml="<scenario/>")
    old_xml_dir = profiles.profile_dir(model) / "builds" / "20260101-000000-stale" / "xml"
    old_xml_dir.mkdir(parents=True)
    (old_xml_dir / "sample.xml").write_text(_valid_link(), encoding="utf-8")
    (old_xml_dir.parent / "manifest.json").write_text(json.dumps({
        "build_id": old_xml_dir.parent.name,
        "status": "success",
        "xml_dir": str(old_xml_dir),
        "input_signature": "outdated-signature",
        "model_root": str(config.PATHS.root),
    }), encoding="utf-8")

    report = preflight.check_profile(model)
    source = report["source"]
    assert source["kind"] == "stale-build"
    assert source["xml_dir"] == str(config.PATHS.baseline_xml)
    assert source["preview_source"] == "baseline"
    assert source["pending_build"] is True
    assert source["prior_xml_dir"] == str(old_xml_dir)
    # The old generated XML has a valid link, but the real pending build
    # starts from the baseline/overlay inputs, which do not.
    assert report["policy_consumption"]["status"] == "missing"
    assert any(issue["code"] == "carbon_price_missing" for issue in report["errors"])
    assert report["blocking"] is False


def test_forced_rebuild_preview_ignores_even_a_current_valid_build_xml(model):
    _setup_find_path(model, component_xml="<scenario/>")
    _write_build(model, _valid_link(), build_id="current-valid")

    normal = preflight.check_profile(model)
    assert normal["source"]["kind"] == "build"
    assert normal["policy_consumption"]["status"] == "consumed"

    rebuilt = preflight.check_profile(model, rebuild=True)
    assert rebuilt["source"]["kind"] == "rebuild-preview"
    assert rebuilt["source"]["xml_dir"] == str(config.PATHS.baseline_xml)
    assert rebuilt["source"]["preview_source"] == "baseline"
    assert rebuilt["source"]["pending_build"] is True
    assert rebuilt["source"]["actual_build"] == "from-data"
    assert rebuilt["policy_consumption"]["status"] == "missing"
    assert rebuilt["blocking"] is False


def test_run_endpoint_rebuild_previews_baseline_then_checks_the_real_build(model, monkeypatch):
    _setup_find_path(model, component_xml="<scenario/>")
    _write_build(model, _valid_link(), build_id="old-link", signature="outdated-signature")

    captured = {}
    job = jobs.Job(id="preflight-real-build", kind="run", title="fixture", profile_id=model)

    def submit(kind, title, fn, **kwargs):
        captured["fn"] = fn
        return job

    def fake_build(pid, **kwargs):
        return _write_build(pid, _valid_link(), build_id="actual-new")

    monkeypatch.setattr(api.jobs.MANAGER, "submit", submit)
    monkeypatch.setattr(r_build, "run_build", fake_build)
    monkeypatch.setattr(gcam_run, "run_streaming", _process_with_target_status("1"))

    response = api.api_start_run(model, {"rebuild": True})
    preview = response["preflight"]
    assert preview["source"]["kind"] == "rebuild-preview"
    assert preview["source"]["xml_dir"] == str(config.PATHS.baseline_xml)
    assert preview["blocking"] is False

    result = captured["fn"](job)
    assert result["status"] == "success"
    saved = gcam_run.list_runs(model)[0]
    assert saved["build_id"] == "actual-new"
    assert saved["preflight"]["source"]["kind"] == "run-config"
    assert saved["preflight"]["policy_consumption"]["status"] == "consumed"


def test_final_run_check_blocks_when_the_real_build_has_no_link(model, monkeypatch):
    _setup_find_path(model, component_xml="<scenario/>")
    _write_build(model, _valid_link(), build_id="old-link", signature="outdated-signature")

    def fake_build(pid, **kwargs):
        return _write_build(pid, "<scenario/>", build_id="actual-empty")

    monkeypatch.setattr(r_build, "run_build", fake_build)
    monkeypatch.setattr(gcam_run, "run_streaming", lambda *a, **k: pytest.fail("must not start GCAM"))

    with pytest.raises(RuntimeError, match="CO2_LTG"):
        gcam_run.run_gcam(model)
    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["build_id"] == "actual-empty"
    assert any(
        issue["code"] == "carbon_price_missing"
        for issue in saved["preflight"]["errors"]
    )
