"""Focused merge integration tests for preflight, target status, diagnostic access, and historical runs."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from lxml import etree

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.tests.test_preflight import _config_tree, _setup_find_path, _valid_link, _write, _write_build
from backend.tests.test_run_pipeline import model  # noqa: F401
from backend.app import api, config
from backend.app.services import agent_assets, gcam_run, jobs, preflight, profiles, r_build, scenario_config


def _make_basex(run_dir: Path) -> Path:
    db_dir = run_dir / "database_basexdb"
    db_dir.mkdir(parents=True, exist_ok=True)
    (db_dir / "tbl.basex").touch()
    return db_dir


def _seed_historical_run(
    pid: str,
    run_id: str,
    manifest: dict,
    *,
    config_xml: str | None = None,
    target_log: str | None = None,
    gcam_log: str | None = None,
    with_db: bool = True,
) -> Path:
    run_dir = profiles.profile_dir(pid) / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    data = {"run_id": run_id, "profile_id": pid, "created_at": "2026-01-01T00:00:00+00:00", **manifest}
    if with_db:
        data.setdefault("db", str(_make_basex(run_dir)))
    if config_xml is not None:
        cfg_path = run_dir / "configuration.xml"
        cfg_path.write_text(config_xml, encoding="utf-8")
        data.setdefault("config", str(cfg_path))
    if target_log is not None:
        log_file = run_dir / "logs" / "target_finder_log.txt"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(target_log, encoding="utf-8")
    if gcam_log is not None:
        gcam_file = run_dir / "gcam.log"
        gcam_file.write_text(gcam_log, encoding="utf-8")
        data.setdefault("log", str(gcam_file))
    (run_dir / "manifest.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return run_dir


def test_both_preflights_preserved_and_block_deterministically_before_r_and_gcam(model, monkeypatch):
    _setup_find_path(model, component_xml="<scenario><!-- <linked-policy>CO2_LTG</linked-policy> --></scenario>")

    legacy_findings = api.api_preflight(model)["data"]["findings"]
    assert any(item["level"] == scenario_config.BLOCKER and item["code"] == "target_price_unused"
               for item in legacy_findings)
    unified = api.api_run_inputs(model)["data"]["preflight"]
    assert unified["blocking"] is True
    assert any(item["code"] == "carbon_price_missing" for item in unified["errors"])

    monkeypatch.setattr(api.jobs.MANAGER, "submit", lambda *a, **k: pytest.fail("must not enqueue"))
    monkeypatch.setattr(r_build, "run_build", lambda *a, **k: pytest.fail("must not start R"))
    monkeypatch.setattr(gcam_run, "run_streaming", lambda *a, **k: pytest.fail("must not start GCAM"))
    with pytest.raises(api.HTTPException) as exc:
        api.api_start_run(model, {})
    assert exc.value.status_code == 400
    assert "CO2_LTG" in str(exc.value.detail)
    with pytest.raises(RuntimeError, match="CO2_LTG"):
        gcam_run.run_gcam(model)

    # With an outdated valid build and rebuild=True, pre-submit allows queueing for R rebuild,
    # then final_preflight catches the missing consumer on the rebuilt XML before GCAM starts.
    _write_build(model, _valid_link(), build_id="old-valid", signature="outdated")
    captured = {}
    job = jobs.Job(id="final-preflight-job", kind="run", title="fixture", profile_id=model)
    monkeypatch.setattr(api.jobs.MANAGER, "submit", lambda kind, title, fn, **kwargs: captured.setdefault("fn", fn) and job)
    monkeypatch.setattr(r_build, "run_build", lambda pid, **kwargs: _write_build(pid, "<scenario/>", build_id="new-broken"))

    resp = api.api_start_run(model, {"rebuild": True})
    assert resp["preflight"]["provisional"] is True
    assert resp["preflight"]["blocking"] is False
    with pytest.raises(RuntimeError, match="CO2_LTG"):
        captured["fn"](job)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["build_id"] == "new-broken"
    assert any(b["code"] == "target_price_unused" for b in saved["preflight_blockers"])


def test_strict_target_status_1_vs_diagnostic_access_after_failed_target(model, monkeypatch):
    _setup_find_path(model, component_xml=_valid_link())

    def success_process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        log_file = run_dir / "logs" / "target_finder_log.txt"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            "Policy Target Runner: scenario dispatch #0\n"
            "Target finding for all years completed with status 0.\n"
            "Policy Target Runner: scenario dispatch #1\n"
            "Target finding for all years completed with status 1.\n",
            encoding="utf-8",
        )
        for line in ("Model run beginning.", "Period 21: 2100", "Model solved normally. Iterations period 21: 42",
                     "All model periods solved correctly."):
            kwargs["log_fn"](line)
        return 0

    monkeypatch.setattr(gcam_run, "run_streaming", success_process)
    ok_run = gcam_run.run_gcam(model)
    assert ok_run["status"] == "success"
    assert ok_run["target_status"] == "1"
    assert ok_run["target_outcome"] == "achieved"
    assert ok_run["results_available"] is True
    scope = agent_assets.run_scope(gcam_run.find_run(ok_run["run_id"]))
    assert scope["target_status"] == "achieved"
    assert "target_achieved_claim" in scope["allowed_uses"]

    def diagnostic_process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        log_file = run_dir / "logs" / "target_finder_log.txt"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            "Policy Target Runner: scenario dispatch #0\n"
            "Target finding for all years completed with status 1.\n"
            "Policy Target Runner: scenario dispatch #1\n"
            "Target finding for all years completed with status 0.\n",
            encoding="utf-8",
        )
        for line in ("Model run beginning.", "Period 21: 2100", "Model solved normally. Iterations period 21: 88",
                     "All model periods solved correctly.", "Starting output to XML Database."):
            kwargs["log_fn"](line)
        return 1

    monkeypatch.setattr(gcam_run, "run_streaming", diagnostic_process)
    with pytest.raises(RuntimeError, match="仅供诊断用途"):
        gcam_run.run_gcam(model)

    diag = gcam_run.list_runs(model)[0]
    assert diag["status"] == "failed"
    assert diag["target_status"] == "0"
    assert diag["target_outcome"] == "not_achieved"
    assert diag["results_available"] is True
    assert diag["result_note"]

    api_runs = api.api_runs(model)["data"]
    api_diag = next(item for item in api_runs if item["run_id"] == diag["run_id"])
    assert api_diag["results_available"] is True
    assert api_diag["result_note"]

    submitted = []
    monkeypatch.setattr(api.jobs.MANAGER, "submit", lambda kind, title, fn, **kwargs: submitted.append(kind) or jobs.Job(id="q1", kind=kind, title=title))
    q_resp = api.api_run_query(diag["run_id"], {"query_ids": ["q0001"], "name": "diagnostic"})
    assert q_resp["ok"] is True
    assert submitted == ["query"]

    diag_scope = agent_assets.run_scope(diag)
    assert diag_scope["target_status"] == "not_achieved"
    assert diag_scope["scope"] == "diagnostic"
    assert "diagnosis" in diag_scope["allowed_uses"]
    assert "target_achieved_claim" not in diag_scope["allowed_uses"]
    with pytest.raises(ValueError, match="Target achievement is required"):
        agent_assets._require_target({"require_target": True}, diag)


@pytest.mark.parametrize("case", ["missing_log", "truncated_after_dispatch", "failed_period", "calibration_warn", "missing_db", "nonzero_with_status_1"])
def test_incomplete_or_unconfirmed_target_failure_does_not_grant_diagnostic_access(model, monkeypatch, case):
    _setup_find_path(model, component_xml=_valid_link())

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        if case != "missing_db":
            _make_basex(run_dir)
        log_file = run_dir / "logs" / "target_finder_log.txt"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if case == "truncated_after_dispatch":
            log_file.write_text(
                "Target finding for all years completed with status 1.\n"
                "Policy Target Runner: scenario dispatch #2\n",
                encoding="utf-8",
            )
        elif case == "nonzero_with_status_1":
            log_file.write_text("Target finding for all years completed with status 1.\n", encoding="utf-8")
        elif case != "missing_log":
            log_file.write_text("Target finding for all years completed with status 0.\n", encoding="utf-8")

        lines = ["Model run beginning.", "Period 6: 2025", "Model solved normally. Iterations period 6: 12"]
        if case == "failed_period":
            lines.append("Model did not solve period 7 within set iteration 100")
        else:
            if case == "calibration_warn":
                lines.append("Model did not calibrate successfully in period 5")
            lines.append("All model periods solved correctly.")
        for line in lines:
            kwargs["log_fn"](line)
        return 1 if case == "nonzero_with_status_1" else 0

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    with pytest.raises(RuntimeError):
        gcam_run.run_gcam(model)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["results_available"] is False
    assert "result_note" not in saved
    if case != "missing_db":
        with pytest.raises(api.HTTPException) as exc:
            api.api_run_query(saved["run_id"], {"query_ids": ["q0001"]})
        assert exc.value.status_code == 400


def test_legacy_and_historical_runs_distinguish_unknown_disabled_confirmed_and_failed(model):
    # 1. Pure historical unknown: old manifest without find_path, inputs, configuration.xml, or target_finder_log.txt
    _seed_historical_run(model, "hist-unknown", {"status": "success"})
    # 2. Disabled via configuration.xml (find-path = 0)
    _seed_historical_run(
        model, "hist-disabled", {"status": "success"},
        config_xml="<Configuration><Bools><Value name='find-path'>0</Value></Bools></Configuration>",
    )
    # 3. Confirmed via configuration.xml (find-path = 1) + target_finder_log status 1
    _seed_historical_run(
        model, "hist-confirmed", {"status": "success"},
        config_xml="<Configuration><Bools><Value name='find-path'>1</Value></Bools></Configuration>",
        target_log="Target finding for all years completed with status 1.\n",
    )
    # 4. Old false-success with find_path=True & status 0 + solved gcam.log -> downgraded to failed diagnostic
    _seed_historical_run(
        model, "hist-false-success-0", {"status": "success", "find_path": True},
        target_log="Target finding for all years completed with status 0.\n",
        gcam_log="Model run beginning.\nPeriod 21: 2100\nModel solved normally. Iterations period 21: 10\nAll model periods solved correctly.\n",
    )
    # 5. Old false-success with find_path=True & missing target_finder_log.txt -> downgraded to failed, unusable
    _seed_historical_run(
        model, "hist-false-success-missing", {"status": "success", "find_path": True},
        gcam_log="Model run beginning.\nAll model periods solved correctly.\n",
    )
    # 6. Seeded diagnostic failed run without gcam.log
    _seed_historical_run(
        model, "hist-seeded-diag",
        {"status": "failed", "find_path": True, "results_available": True, "all_periods_solved": True},
        target_log="Target finding for all years completed with status 0.\n",
    )

    by_id = {item["run_id"]: item for item in gcam_run.list_runs(model)}

    unknown = by_id["hist-unknown"]
    assert unknown["status"] == "success"
    assert unknown.get("find_path") is None
    assert unknown["target_status"] == "unknown"
    assert unknown["target_outcome"] == "unknown"
    assert unknown["results_available"] is True
    unknown_scope = agent_assets.run_scope(unknown)
    assert unknown_scope["target_status"] == "unknown"
    assert unknown_scope["scope"] == "unknown"
    assert "target_achieved_claim" not in unknown_scope["allowed_uses"]

    disabled = by_id["hist-disabled"]
    assert disabled["status"] == "success"
    assert disabled["find_path"] is False
    assert disabled["target_status"] == "not_applicable"
    assert disabled["target_outcome"] == "not_applicable"
    assert disabled["results_available"] is True
    assert agent_assets.run_scope(disabled)["target_status"] == "not_applicable"

    confirmed = by_id["hist-confirmed"]
    assert confirmed["status"] == "success"
    assert confirmed["find_path"] is True
    assert confirmed["target_status"] == "1"
    assert confirmed["target_outcome"] == "achieved"
    assert confirmed["results_available"] is True
    assert agent_assets.run_scope(confirmed)["target_status"] == "achieved"

    downgraded_diag = by_id["hist-false-success-0"]
    assert downgraded_diag["status"] == "failed"
    assert downgraded_diag["target_status"] == "0"
    assert downgraded_diag["target_outcome"] == "not_achieved"
    assert downgraded_diag["results_available"] is True
    assert downgraded_diag["result_note"]

    downgraded_unconfirmed = by_id["hist-false-success-missing"]
    assert downgraded_unconfirmed["status"] == "failed"
    assert downgraded_unconfirmed["target_outcome"] == "unconfirmed"
    assert downgraded_unconfirmed["results_available"] is False
    assert "result_note" not in downgraded_unconfirmed

    seeded_diag = by_id["hist-seeded-diag"]
    assert seeded_diag["status"] == "failed"
    assert seeded_diag["results_available"] is True
    assert seeded_diag["target_outcome"] == "not_achieved"
    assert seeded_diag["result_note"]


@pytest.mark.parametrize("solver_line,expected_snippet", [
    ("ERROR:Failed due to invalid trial price generated by solver.", "无效的试算价格"),
    ("ERROR:Exiting target finding search as the iterations limit was reached.", "迭代上限"),
])
def test_solver_target_errors_surface_with_diagnostic_access_when_find_path_enabled(
    model, monkeypatch, solver_line, expected_snippet
):
    _setup_find_path(model, component_xml=_valid_link())

    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        _make_basex(run_dir)
        report = run_dir / "logs" / "target_finder_log.txt"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.touch()
        for line in ("Model run beginning.", "Period 21: 2100", "Model solved normally. Iterations period 21: 99",
                     "All model periods solved correctly.", solver_line, "Starting output to XML Database."):
            kwargs["log_fn"](line)
        return 1

    monkeypatch.setattr(gcam_run, "run_streaming", process)
    with pytest.raises(RuntimeError, match=expected_snippet):
        gcam_run.run_gcam(model)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert saved["calculated_through"] == 2100
    assert saved["failed_periods"] == []
    assert saved["target_outcome"] == "not_achieved"
    assert saved["results_available"] is True
    assert saved["result_note"]
