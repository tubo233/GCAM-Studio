"""Focused tests for agent_assets.run_scope/corrections, queries aggregation/comparison, and agent_metrics."""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest

from backend.app import config, db
from backend.app.services import (
    agent_assets, agent_metrics, agent_reports, chat, profiles, queries,
)


def _init_studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "studio-data"
    model_root = tmp_path / "model"
    (model_root / "input" / "gcamdata" / "inst" / "extdata").mkdir(parents=True)
    monkeypatch.setattr(config.PATHS, "root", model_root)
    monkeypatch.setattr(config.PATHS, "data", data)
    for directory in ("profiles", "cache", "logs"):
        monkeypatch.setattr(config.PATHS, directory, data / directory)
    config.PATHS.ensure()
    db.init_db()
    return data


def _seed_result(
    data: Path,
    *,
    profile_id: str = "prof-1",
    run_id: str = "run-1",
    result_id: str = "res-1",
    scenario_name: str = "SSP3RCP45",
    status: str = "success",
    find_path: bool | None = True,
    target_statuses: tuple[str, ...] = ("1",),
    target_lines: list[str] | None = None,
    gcam_lines: list[str] | None = None,
    config_xml: str | None = None,
    create_db: bool = True,
    extra_manifest: dict | None = None,
    csv_rows: list[list] | None = None,
    csv_text: str | None = None,
) -> tuple[dict, Path]:
    if not (data / "profiles" / profile_id / "profile.json").is_file():
        profiles.save_profile({"id": profile_id, "name": profile_id})
    run_dir = data / "profiles" / profile_id / "runs" / run_id
    csv_path = run_dir / "results" / f"{result_id}.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if csv_text is not None:
        csv_path.write_text(csv_text, encoding="utf-8")
    else:
        rows = csv_rows or [
            ["CO2 emissions by region"],
            ["scenario", "region", "Units", "2020", "2025", "2030"],
            [scenario_name, "四川", "MtC", 50.0, 45.0, 40.0],
            [scenario_name, "重庆", "MtC", 30.0, 32.0, 35.0],
            ["SSP2", "四川", "MtC", 100.0, 110.0, 120.0],
            [],
            ["CO2 prices"],
            ["scenario", "region", "Units", "2020", "2025", "2030"],
            [scenario_name, "Global", "1990$/tC", 10.0, 25.0, 50.0],
        ]
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(rows)

    db_dir = run_dir / "database_basexdb"
    if create_db:
        db_dir.mkdir(parents=True, exist_ok=True)
        (db_dir / "tbl.basex").touch()

    logs_dir = run_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if target_lines is not None:
        (logs_dir / "target_finder_log.txt").write_text("\n".join(target_lines) + "\n", encoding="utf-8")
    elif find_path is True and target_statuses:
        (logs_dir / "target_finder_log.txt").write_text(
            "".join(f"Target finding for all years completed with status {code}.\n" for code in target_statuses),
            encoding="utf-8",
        )

    if gcam_lines is not None:
        (run_dir / "gcam.log").write_text("\n".join(gcam_lines) + "\n", encoding="utf-8")

    if config_xml is not None:
        (run_dir / "configuration.xml").write_text(config_xml, encoding="utf-8")

    manifest: dict = {
        "run_id": run_id,
        "profile_id": profile_id,
        "scenario_name": scenario_name,
        "status": status,
        "run_dir": str(run_dir),
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    if create_db:
        manifest["db"] = str(db_dir)
    if gcam_lines is not None:
        manifest["log"] = str(run_dir / "gcam.log")
    if find_path is not None:
        manifest["find_path"] = find_path
        manifest["inputs"] = {"find_path": find_path}
    if extra_manifest:
        manifest.update(extra_manifest)
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO runs(id, profile_id, status, db_path, created_at, meta) VALUES(?,?,?,?,?,?)",
            (run_id, profile_id, status, str(db_dir) if create_db else "", manifest["created_at"], json.dumps(manifest)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO results(id, run_id, name, path, rows, created_at) VALUES(?,?,?,?,?,?)",
            (result_id, run_id, result_id, str(csv_path), 5, manifest["created_at"]),
        )
    return manifest, csv_path


def _add_csv_correction(name: str, csv_content: str, *, enabled: bool = True) -> dict:
    payload = agent_assets.add_correction(name, f"{name}.csv", csv_content.encode("utf-8"))
    if not enabled:
        agent_assets.toggle_correction(payload["id"], False)
    return payload


# --------------------------------------------------------------------------- run_scope & legacy logs
def test_run_scope_achieved_requires_actual_final_status_1_and_successful_model(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)

    # Real GCAM log line ends with a trailing period: status 0 then status 1.
    run_ok, _ = _seed_result(
        data, run_id="ok-run", result_id="res-ok", status="success", find_path=True,
        target_statuses=("0", "1"),
    )
    scope_ok = agent_assets.run_scope(run_ok)
    assert scope_ok["target_status"] == "achieved"
    assert scope_ok["target_met"] is True
    assert scope_ok["scope"] == "target_achieved"
    assert scope_ok["target_status_source"] == "target_finder_log"
    assert set(scope_ok["allowed_uses"]) == {"scenario_analysis", "scenario_comparison", "target_achieved_claim"}

    # Status 1 followed by status 0 is not_achieved, diagnosis only when DB complete.
    run_fail_0, _ = _seed_result(
        data, run_id="fail-0", result_id="res-f0", status="failed", find_path=True,
        target_statuses=("1", "0"), extra_manifest={"all_periods_solved": True, "results_available": True},
    )
    scope_f0 = agent_assets.run_scope(run_fail_0)
    assert scope_f0["target_status"] == "not_achieved"
    assert scope_f0["target_met"] is False
    assert scope_f0["scope"] == "diagnostic"
    assert scope_f0["allowed_uses"] == ["diagnosis"]

    # Manifest claiming achieved/1 while run failed (even if log has status 1) must NEVER be achieved!
    run_manifest_lie, _ = _seed_result(
        data, run_id="manifest-lie", result_id="res-lie", status="failed", find_path=True,
        target_statuses=("1",),
        extra_manifest={"target_status": "achieved", "all_periods_solved": True, "results_available": True},
    )
    scope_lie = agent_assets.run_scope(run_manifest_lie)
    assert scope_lie["target_status"] != "achieved"
    assert scope_lie["target_met"] is False
    assert scope_lie["allowed_uses"] == ["diagnosis"]

    # Manifest declaring target_status="1" with status="success" but missing target_finder_log cannot be achieved.
    run_missing_log, _ = _seed_result(
        data, run_id="missing-tf", result_id="res-mtf", status="success", find_path=True,
        target_statuses=(), extra_manifest={"target_status": "1"},
    )
    scope_mtf = agent_assets.run_scope(run_missing_log)
    assert scope_mtf["target_status"] == "unconfirmed"
    assert scope_mtf["allowed_uses"] == ["diagnosis"]

    # Truncated final status line clears prior status 1.
    run_trunc, _ = _seed_result(
        data, run_id="trunc-tf", result_id="res-trunc", status="success", find_path=True,
        target_lines=[
            "Target finding for all years completed with status 1.",
            "Policy Target Runner: scenario dispatch #2",
            "Target finding for all years completed with status",
        ],
    )
    scope_trunc = agent_assets.run_scope(run_trunc)
    assert scope_trunc["target_status"] == "unconfirmed"
    assert scope_trunc["allowed_uses"] == ["diagnosis"]


def test_run_scope_legacy_logs_unknown_vs_baseline_and_incomplete_db(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)

    # Legacy failed run without results_available/all_periods_solved flags, complete gcam.log -> diagnosis only.
    legacy_diag, _ = _seed_result(
        data, run_id="legacy-diag", result_id="res-ld", status="failed", find_path=None,
        target_lines=["ERROR:Failed due to invalid trial price generated by solver.", "Target finding for all years completed with status 0."],
        gcam_lines=["Model run beginning.", "Period 1: 2020", "All model periods solved correctly."],
    )
    scope_ld = agent_assets.run_scope(legacy_diag)
    assert scope_ld["target_status"] == "not_achieved"
    assert scope_ld["allowed_uses"] == ["diagnosis"]
    assert scope_ld["complete_db"] is True

    # Legacy failed run where dispatch #1 solved all periods, but dispatch #2 failed period 7 -> unavailable!
    legacy_inc, _ = _seed_result(
        data, run_id="legacy-inc", result_id="res-li", status="failed", find_path=False,
        gcam_lines=[
            "Model run beginning.",
            "All model periods solved correctly.",
            "Model run beginning.",
            "Period 7: 2030",
            "Model did not solve period 7 within set iteration 300",
        ],
    )
    scope_li = agent_assets.run_scope(legacy_inc)
    assert scope_li["complete_db"] is False
    assert scope_li["allowed_uses"] == []
    assert scope_li["scope"] == "unavailable"

    # Legacy success run with target_finder_log status 1. (no find_path in manifest) -> achieved!
    legacy_ach, _ = _seed_result(
        data, run_id="legacy-ach", result_id="res-la", status="success", find_path=None,
        target_lines=["Target finding for all years completed with status 1."],
        gcam_lines=["Model run beginning.", "All model periods solved correctly."],
    )
    scope_la = agent_assets.run_scope(legacy_ach)
    assert scope_la["target_status"] == "achieved"
    assert "target_achieved_claim" in scope_la["allowed_uses"]

    # Baseline (find_path=False) vs Unknown (find_path=None, even if manifest lies target_status="not_applicable")
    baseline, _ = _seed_result(
        data, run_id="baseline-run", result_id="res-base", status="success", find_path=False,
    )
    unknown, _ = _seed_result(
        data, run_id="unknown-run", result_id="res-unk", status="success", find_path=None,
        extra_manifest={"target_status": "not_applicable"},
    )
    s_base = agent_assets.run_scope(baseline)
    s_unk = agent_assets.run_scope(unknown)
    assert s_base["target_status"] == "not_applicable"
    assert s_base["scope"] == "baseline"
    assert s_unk["target_status"] == "unknown"
    assert s_unk["scope"] == "unknown"

    # Legacy configuration.xml explicitly disabling find-path resolves baseline cleanly.
    cfg_base, _ = _seed_result(
        data, run_id="cfg-base", result_id="res-cfgb", status="success", find_path=None,
        config_xml="<Configuration><Bools><Value name='find-path'>0</Value></Bools></Configuration>",
    )
    s_cfg = agent_assets.run_scope(cfg_base)
    assert s_cfg["target_status"] == "not_applicable"
    assert s_cfg["scope"] == "baseline"
    assert s_cfg["target_status_source"] == "configuration"


# --------------------------------------------------------------------------- calculate_metric & describe_metric
def test_calculate_and_describe_value_sum_difference_percent_change_and_selectors(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)
    _seed_result(data, run_id="ach", result_id="res-ach", status="success", find_path=True, target_statuses=("1",))

    # describe_metric without section lists sections on multi-section CSV
    summary = agent_metrics.describe_metric({"result_id": "res-ach"})
    assert summary["ok"] is True
    assert [s["section"] for s in summary["sections"]] == ["CO2 emissions by region", "CO2 prices"]

    # describe_metric for non-additive price supports "value", "difference", "percent_change", NOT "sum"
    price_desc = agent_metrics.describe_metric({
        "result_id": "res-ach", "section": "CO2 prices", "scenario": "SSP3RCP45", "region": "Global",
    })
    assert "value" in price_desc["operations"]
    assert "sum" not in price_desc["operations"]
    assert "difference" in price_desc["operations"]
    assert "percent_change" in price_desc["operations"]

    # Non-additive value calculation succeeds with operation="value"
    price_val = agent_metrics.calculate_metric({
        "result_id": "res-ach", "metric": "CO2 prices", "operation": "value",
        "year": 2030, "region": "Global", "scenario": "SSP3RCP45", "require_target": True,
    })
    assert price_val["ok"] is True
    assert price_val["value"] == 50.0
    assert price_val["unit"] == "1990$/tC"
    assert price_val["target_met"] is True
    assert price_val["source_file"] == "results/res-ach.csv"

    # Additive sum across provinces using filters + top-level scenario selector
    total_2030 = agent_metrics.calculate_metric({
        "result_id": "res-ach", "section": "CO2 emissions by region", "operation": "sum",
        "year": 2030, "filters": {"scenario": "SSP3RCP45", "region": ["四川", "重庆"]},
    })
    assert total_2030["value"] == pytest.approx(75.0)
    assert total_2030["unit"] == "MtC"
    assert total_2030["operands"][0]["aggregation"] == "sum"

    # Percent change via years=[2020, 2030] and dimensions={"region": "四川"}
    pct = agent_metrics.calculate_metric({
        "result_id": "res-ach", "section": "CO2 emissions by region", "operation": "percent_change",
        "years": [2020, 2030], "dimensions": {"scenario": "SSP3RCP45", "region": "四川"},
        "require_target": True,
    })
    assert pct["value"] == pytest.approx(-20.0)
    assert pct["unit"] == "%"
    assert pct["operand_unit"] == "MtC"
    assert pct["original_value"] == pytest.approx(-20.0)
    assert pct["corrected_value"] is None
    assert pct["formula"] == "(comparison_value - base_value) / base_value * 100"

    # Snapshot-safe and compatible with agent_reports.create_report
    report = agent_reports.create_report(
        question="2030 vs 2020 change",
        draft="变化率为 {{E01.value}}。",
        evidence=[pct],
        require_target=True,
    )
    assert report["answer_source"] == "validated_draft"
    assert "E01" in report["answer"]


def test_calculate_metric_multi_result_and_profile_input_filters(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)
    _seed_result(
        data, profile_id="p-base", run_id="r-base", result_id="res-base", scenario_name="Baseline",
        status="success", find_path=False,
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Baseline", "四川", "MtC", 100.0, 120.0],
        ],
    )
    _seed_result(
        data, profile_id="p-pol", run_id="r-pol", result_id="res-pol", scenario_name="Policy",
        status="success", find_path=True, target_statuses=("1",),
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Policy", "四川", "MtC", 100.0, 90.0],
        ],
    )

    diff = agent_metrics.calculate_metric({
        "result_ids": ["res-base", "res-pol"],
        "section": "CO2 emissions by region",
        "operation": "difference",
        "year": 2030,
        "region": "四川",
    })
    assert diff["ok"] is True
    assert diff["value"] == pytest.approx(-30.0)
    assert diff["unit"] == "MtC"
    assert len(diff["operands"]) == 2
    assert diff["operands"][0]["result_id"] == "res-base"
    assert diff["operands"][1]["result_id"] == "res-pol"
    report = agent_reports.create_report(question="两次运行的排放差值？", evidence=[{**diff, "id": "E01"}])
    assert "对比：r-base vs r-pol" in report["answer"]
    record = report["evidence"][0]
    assert record["is_cross_run"] is True
    assert record["cross_run_parts"] == ["r-base", "r-pol"]
    appendix = next(a for a in report["artifacts"] if a["title"] == agent_reports.APPENDIX_TITLE)
    fields = {row["字段"]: row["内容"] for row in appendix["rows"]}
    assert json.loads(fields["cross_run_parts"]) == ["r-base", "r-pol"]

    # require_target=True rejects comparing a baseline run with an achieved run.
    blocked = agent_metrics.calculate_metric({
        "result_ids": ["res-base", "res-pol"],
        "section": "CO2 emissions by region",
        "operation": "percent_change",
        "year": 2030,
        "region": "四川",
        "require_target": True,
    })
    assert blocked["error_code"] == "target_required"

    # Explicit profile_id filter mismatches result's profile
    mismatch = agent_metrics.calculate_metric({
        "result_id": "res-pol",
        "section": "CO2 emissions by region",
        "operation": "value",
        "year": 2030,
        "region": "四川",
        "profile_id": "p-base",
    })
    assert mismatch["error_code"] == "result_unavailable"

    # Input file resolution in selected profile (overlay vs base)
    rel = "energy/pop.csv"
    base_csv = config.PATHS.extdata / rel
    base_csv.parent.mkdir(parents=True, exist_ok=True)
    base_csv.write_text("# Title: Regional Pop\n# Units: million\n# ----------\nregion,2020,2030\n四川,80,82\n", encoding="utf-8")
    ov_csv = profiles.overlay_path("p-pol", "data", rel)
    ov_csv.parent.mkdir(parents=True, exist_ok=True)
    ov_csv.write_text("# Title: Regional Pop\n# Units: million\n# ----------\nregion,2020,2030\n四川,80,90\n", encoding="utf-8")

    in_base = agent_metrics.calculate_metric({
        "path": rel, "_profile_id": "p-base", "operation": "value", "year": 2030, "region": "四川",
    })
    in_pol = agent_metrics.calculate_metric({
        "path": rel, "_profile_id": "p-pol", "operation": "value", "year": 2030, "region": "四川",
    })
    assert in_base["source"] == "base" and in_base["value"] == 82.0
    assert in_pol["source"] == "overlay" and in_pol["value"] == 90.0
    assert agent_metrics.calculate_metric({
        "path": "../escape.csv", "_profile_id": "p-pol", "operation": "value", "year": 2030,
    })["error_code"] == "result_not_found"


# --------------------------------------------------------------------------- guards & failure modes
def test_guards_double_count_non_additive_units_zero_base_and_missing_data(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)
    _seed_result(
        data, run_id="guard-run", result_id="res-guard", status="success", find_path=False,
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Base", "China", "MtC", 500.0, 520.0],
            ["Base", "四川", "MtC", 50.0, 40.0],
            ["Base", "North China Grid", "MtC", 120.0, 125.0],
            ["Base", "Total", "MtC", 670.0, 685.0],
            [],
            ["CO2 prices"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Base", "四川", "1990$/tC", 10.0, 20.0],
            ["Base", "重庆", "1990$/tC", 12.0, 24.0],
            [],
            ["Mixed unit metric"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Base", "四川", "MtC", 10.0, 12.0],
            ["Base", "重庆", "MtCO2", 30.0, 35.0],
            [],
            ["No unit metric"],
            ["scenario", "region", "2020", "2030"],
            ["Base", "四川", 10.0, 12.0],
            [],
            ["Zero base metric"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Base", "四川", "MtC", 0.0, 15.0],
            [],
            ["Incomplete metric"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["Base", "四川", "MtC", 10.0, 12.0],
            ["Base", "重庆", "MtC", 20.0, "NA"],
        ],
    )

    # Double-counting: Total + detail
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "CO2 emissions by region", "operation": "sum",
        "year": 2030, "filters": {"region": ["Total", "四川"]},
    })["error_code"] == "double_counting"

    # Double-counting: China + province
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "CO2 emissions by region", "operation": "sum",
        "year": 2030, "filters": {"region": ["China", "四川"]},
    })["error_code"] == "double_counting"

    # Double-counting: Grid + province
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "CO2 emissions by region", "operation": "sum",
        "year": 2030, "filters": {"region": ["North China Grid", "四川"]},
    })["error_code"] == "double_counting"

    # Non-additive sum rejected
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "CO2 prices", "operation": "sum",
        "year": 2030, "region": "四川",
    })["error_code"] == "non_additive"

    # Incompatible units rejected
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "Mixed unit metric", "operation": "sum", "year": 2030,
    })["error_code"] == "incompatible_units"

    # Strict unit required in calculate_metric
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "No unit metric", "operation": "value", "year": 2030,
    })["error_code"] == "incompatible_units"

    # Zero base rejected
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "Zero base metric", "operation": "percent_change",
        "base_year": 2020, "comparison_year": 2030,
    })["error_code"] == "zero_base"

    # Missing/NA data rejected
    assert agent_metrics.calculate_metric({
        "result_id": "res-guard", "section": "Incomplete metric", "operation": "sum", "year": 2030,
    })["error_code"] == "missing_data"

    # Diagnostic run allowed when require_target=False, rejected when require_target=True; incomplete failed run rejected!
    _seed_result(
        data, run_id="diag-run", result_id="res-diag", status="failed", find_path=True,
        target_statuses=("0",), extra_manifest={"all_periods_solved": True, "results_available": True},
    )
    diag_ok = agent_metrics.calculate_metric({
        "result_id": "res-diag", "section": "CO2 emissions by region", "operation": "value",
        "year": 2030, "scenario": "SSP3RCP45", "region": "四川", "require_target": False,
    })
    assert diag_ok["ok"] is True and diag_ok["scope"] == "diagnostic"
    assert agent_metrics.calculate_metric({
        "result_id": "res-diag", "section": "CO2 emissions by region", "operation": "value",
        "year": 2030, "scenario": "SSP3RCP45", "region": "四川", "require_target": True,
    })["error_code"] == "target_required"

    _seed_result(
        data, run_id="broken-run", result_id="res-broken", status="failed", find_path=False,
        extra_manifest={"failed_periods": [7], "results_available": False},
    )
    assert agent_metrics.calculate_metric({
        "result_id": "res-broken", "section": "CO2 emissions by region", "operation": "value",
        "year": 2030, "scenario": "SSP3RCP45", "region": "四川",
    })["error_code"] == "result_unavailable"


# --------------------------------------------------------------------------- raw vs corrected & provenance
def _seed_archive_pair(
    data: Path,
    *,
    run_id: str,
    old_csv: str,
    new_csv: str,
    profile_id: str = "prof-1",
) -> None:
    """Two archives of the same query; the newer one must be authoritative."""
    _seed_result(
        data, profile_id=profile_id, run_id=run_id, result_id="res-old",
        status="success", find_path=False, csv_text=old_csv,
        extra_manifest={"created_at": "2026-01-01T00:00:00+00:00"},
    )
    _seed_result(
        data, profile_id=profile_id, run_id=run_id, result_id="res-new",
        status="success", find_path=False, csv_text=new_csv,
        extra_manifest={"created_at": "2026-02-01T00:00:00+00:00"},
    )
    (
        data / "profiles" / profile_id / "runs" / run_id / "results" / "selected_queries.xml"
    ).write_text(
        "<queries><aQuery><query title='same query'/></aQuery></queries>",
        encoding="utf-8",
    )


@pytest.mark.parametrize(("axis", "other_level", "member"), [
    ("region", "province", "四川"),
    ("sector", "subsector", "Power"),
])
def test_corrected_metric_does_not_substitute_an_archive_at_another_level(
    tmp_path, monkeypatch, axis, other_level, member,
):
    data = _init_studio(tmp_path, monkeypatch)
    _seed_archive_pair(
        data, run_id="grain-run",
        old_csv=f"CO2 emissions\nscenario,{axis},Units,2030\nSSP3,{member},MtC,60\n",
        new_csv=f"CO2 emissions\nscenario,{other_level},Units,2030\nSSP3,{member},MtC,55\n",
    )

    def calculate(result_id, level):
        return agent_metrics.calculate_metric({
            "result_id": result_id, "section": "CO2 emissions", "operation": "value",
            "year": 2030, "filters": {level: member}, "basis": "corrected",
        })

    uncorrected = calculate("res-old", axis)
    assert uncorrected["ok"] is True, uncorrected
    assert uncorrected["value"] == uncorrected["original_value"] == 60
    assert uncorrected["result_id"] == "res-old"
    assert uncorrected["source_file"] == "results/res-old.csv"
    assert uncorrected["correction_hits"] == []

    unpinned = agent_assets.add_correction(
        "历史数据", "historical.csv",
        f"metric,{axis},year,value,unit\nCO2 emissions,{member},2030,70,MtC\n".encode(),
    )
    for result_id, level in [("res-old", axis), ("res-new", other_level)]:
        ambiguous = calculate(result_id, level)
        assert ambiguous["ok"] is False
        assert ambiguous["error_code"] == f"{axis}_level_ambiguous"
    agent_assets.toggle_correction(unpinned["id"], False)

    agent_assets.add_correction(
        "指定层级", "explicit.csv",
        f"metric,{axis},{axis}_level,year,value,unit\nCO2 emissions,{member},{axis},2030,70,MtC\n".encode(),
    )
    corrected = calculate("res-old", axis)
    assert corrected["ok"] is True, corrected
    assert corrected["value"] == 70
    assert corrected["original_value"] == 60
    hit, = corrected["correction_hits"]
    assert hit[f"{axis}_level"] == axis
    assert hit["archive_result_id"] == "res-old"
    other = calculate("res-new", other_level)
    assert other["ok"] is True, other
    assert other["value"] == other["original_value"] == 55
    assert other["correction_hits"] == []


@pytest.mark.parametrize(("scenario", "unit"), [("SSP2", "MtC"), ("SSP3", "MtCO2")])
def test_archive_resolution_preserves_scenario_and_unit(tmp_path, monkeypatch, scenario, unit):
    data = _init_studio(tmp_path, monkeypatch)
    _seed_archive_pair(
        data, run_id="grain-run",
        old_csv="CO2 emissions\nscenario,region,Units,2030\nSSP3,四川,MtC,60\n",
        new_csv=f"CO2 emissions\nscenario,region,Units,2030\n{scenario},四川,{unit},55\n",
    )
    result = agent_metrics.calculate_metric({
        "result_id": "res-old", "section": "CO2 emissions", "operation": "value",
        "year": 2030, "filters": {"region": "四川", "scenario": "SSP3", "unit": "MtC"},
        "basis": "corrected",
    })
    assert result["ok"] is True, result
    assert result["value"] == 60
    assert result["result_id"] == "res-old"


def test_calculate_reports_the_selected_archive_as_its_real_source(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)
    old_csv = (
        "CO2 emissions by region\n"
        "scenario,region,Units,2020,2030\n"
        "SSP3RCP45,四川,MtC,50,60\n"
        "\n"
        "CO2 prices\n"
        "scenario,region,Units,2030\n"
        "SSP3RCP45,四川,1990$/tC,10\n"
    )
    new_csv = (
        "CO2 emissions by region\n"
        "scenario,region,Units,2020,2030\n"
        "SSP3RCP45,四川,MtC,40,55\n"
        "\n"
        "CO2 prices\n"
        "scenario,region,Units,2030\n"
        "SSP3RCP45,四川,1990$/tC,20\n"
    )
    _seed_archive_pair(data, run_id="archive-run", old_csv=old_csv, new_csv=new_csv)
    _add_csv_correction(
        "archive-correction",
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions by region,四川,,2030,45,MtC\n",
    )

    corrected = agent_metrics.calculate_metric({
        "result_id": "res-old", "section": "CO2 emissions by region",
        "operation": "value", "year": 2030, "region": "四川", "basis": "corrected",
    })
    assert corrected["ok"] is True
    assert corrected["value"] == pytest.approx(45.0)
    assert corrected["original_value"] == pytest.approx(55.0)
    assert corrected["result_id"] == "res-new"
    assert corrected["source_file"] == "results/res-new.csv"
    assert corrected["result_file"] == "results/res-new.csv"
    assert corrected["source_result_ids"] == ["res-new"]
    assert corrected["source_files"] == ["results/res-new.csv"]
    assert corrected["requested_result_id"] == "res-old"
    assert corrected["requested_source_file"] == "results/res-old.csv"
    operand = corrected["operands"][0]
    assert operand["result_id"] == "res-new"
    assert operand["source_file"] == "results/res-new.csv"
    assert operand["source_result_ids"] == ["res-new"]
    assert operand["source_files"] == ["results/res-new.csv"]
    assert operand["requested_result_id"] == "res-old"
    assert operand["requested_source_file"] == "results/res-old.csv"
    hit = corrected["correction_hits"][0]
    assert hit["result_id"] == "res-old"
    assert hit["archive_result_id"] == "res-new"
    assert hit["archive_file"] == "results/res-new.csv"
    assert hit["original_value"] == pytest.approx(55.0)

    # The newest original also wins when no correction row matches at all.
    unresolved = agent_metrics.calculate_metric({
        "result_id": "res-old", "section": "CO2 prices", "operation": "value",
        "year": 2030, "region": "四川", "basis": "corrected",
    })
    assert unresolved["value"] == pytest.approx(20.0)
    assert unresolved["correction_hits"] == []
    assert unresolved["result_id"] == "res-new"
    assert unresolved["source_file"] == "results/res-new.csv"
    assert unresolved["requested_result_id"] == "res-old"
    assert unresolved["operands"][0]["result_id"] == "res-new"
    assert unresolved["operands"][0]["source_file"] == "results/res-new.csv"

    # Explicit raw keeps the requested archive as the source.
    raw = agent_metrics.calculate_metric({
        "result_id": "res-old", "section": "CO2 emissions by region",
        "operation": "value", "year": 2030, "region": "四川", "basis": "raw",
    })
    assert raw["value"] == pytest.approx(60.0)
    assert raw["result_id"] == "res-old"
    assert raw["source_file"] == "results/res-old.csv"
    assert raw["requested_result_id"] == "res-old"
    assert raw["requested_source_file"] == "results/res-old.csv"

    # Evidence and the report appendix freeze the same actual source.
    report = agent_reports.create_report(
        question="2030 年四川排放？",
        draft="排放为 {{E01.value}}。",
        evidence=[{**corrected, "id": "E01", "label": "四川排放"}],
        basis="corrected",
    )
    record = report["evidence"][0]
    assert record["result_id"] == "res-new"
    assert record["source_file"] == "results/res-new.csv"
    assert record["requested_result_id"] == "res-old"
    assert record["requested_source_file"] == "results/res-old.csv"
    assert "result_ids" not in record
    assert record["operands"][0]["result_id"] == "res-new"
    assert record["operands"][0]["source_file"] == "results/res-new.csv"
    assert record["source_files"] == ["results/res-new.csv"]
    links = {link["id"]: link for link in record["source_links"]}
    assert links["res-new"]["role"] == "actual_source"
    assert links["res-new"]["url"] == "/api/results/res-new/preview"
    assert links["res-old"]["role"] == "requested_result"
    assert links["res-old"]["url"] == "/api/results/res-old/preview"
    assert "请求档" in links["res-old"]["label"]
    assert record["is_cross_run"] is False
    appendix = next(
        artifact for artifact in report["artifacts"]
        if artifact["title"] == agent_reports.APPENDIX_TITLE
    )
    operand_rows = [
        row["内容"] for row in appendix["rows"]
        if row["字段"].startswith("operand_")
    ]
    assert any('"result_id": "res-new"' in text for text in operand_rows)
    assert any('"source_file": "results/res-new.csv"' in text for text in operand_rows)


def test_multi_source_aggregation_lists_each_actual_archive(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)
    old_csv = (
        "CO2 emissions by region\n"
        "scenario,region,Units,2030\n"
        "SSP3RCP45,四川,MtC,50\n"
        "SSP3RCP45,重庆,MtC,30\n"
    )
    new_csv = (
        "CO2 emissions by region\n"
        "scenario,region,Units,2030\n"
        "SSP3RCP45,四川,MtC,40\n"
    )
    _seed_archive_pair(data, run_id="one-run", old_csv=old_csv, new_csv=new_csv)

    summed = agent_metrics.calculate_metric({
        "result_id": "res-old", "section": "CO2 emissions by region",
        "operation": "sum", "year": 2030,
        "filters": {"region": ["四川", "重庆"]},
        "basis": "corrected",
    })
    assert summed["ok"] is True, summed
    assert summed["value"] == pytest.approx(70.0)
    assert summed["result_id"] is None
    assert summed["source_file"] is None
    assert summed["result_file"] is None
    assert summed["source_result_ids"] == ["res-new", "res-old"]
    assert summed["source_files"] == ["results/res-new.csv", "results/res-old.csv"]
    assert summed["requested_result_id"] == "res-old"
    operand = summed["operands"][0]
    assert operand["result_id"] is None
    assert operand["source_file"] is None
    assert operand["source_result_ids"] == ["res-new", "res-old"]
    assert operand["source_files"] == ["results/res-new.csv", "results/res-old.csv"]
    assert operand["requested_result_id"] == "res-old"

    report = agent_reports.create_report(
        question="2030 年四川与重庆排放合计？",
        draft="跨运行对比结果为 {{E01.value}}。",
        evidence=[{**summed, "id": "E01", "label": "四川与重庆排放合计"}],
        basis="corrected",
    )
    record = report["evidence"][0]
    assert record["result_id"] is None
    assert record["result_ids"] == ["res-new", "res-old"]
    assert record["source_file"] is None
    assert record["source_files"] == ["results/res-new.csv", "results/res-old.csv"]
    assert record["requested_source_file"] == "results/res-old.csv"
    assert record["is_cross_run"] is False
    assert record["cross_run_parts"] == []
    details = agent_reports._record_scope_details(record)
    assert details["run_ids"] == ["one-run"]
    assert report["answer_source"] == "deterministic"
    assert "合计" in report["answer"] and "运行：one-run" in report["answer"]
    assert "70.0 MtC [E01]" in report["answer"]
    assert "跨运行" not in report["answer"] and "对比：" not in report["answer"]
    links = {link["id"]: link for link in record["source_links"]}
    assert links["res-new"]["role"] == links["res-old"]["role"] == "actual_source"
    assert links["res-old"]["also_requested"] is True
    assert "亦为请求档" in links["res-old"]["label"]
    appendix = next(a for a in report["artifacts"] if a["title"] == agent_reports.APPENDIX_TITLE)
    fields = {row["字段"]: row["内容"] for row in appendix["rows"]}
    assert fields["run_id"] == "one-run"
    assert fields["operation"] == "sum"
    assert json.loads(fields["source_files"]) == ["results/res-new.csv", "results/res-old.csv"]
    assert fields["requested_source_file"] == "results/res-old.csv"
    assert json.loads(fields["cross_run_parts"]) == []
    assert agent_reports.load_evidence(report["report_id"], "E01") == record

    provenance = chat._build_provenance(
        report=report,
        answer_source="deterministic",
        explicit_require_target=False,
        artifacts=[],
        tool_trace=[],
        correction_hits=[],
    )
    provenance_results = {item["result_id"]: item for item in provenance["results"]}
    assert set(provenance_results) == {"res-new", "res-old"}
    assert provenance_results["res-new"]["result_file"] == "results/res-new.csv"
    assert provenance_results["res-old"]["result_file"] == "results/res-old.csv"


def test_saved_legacy_report_evidence_is_read_unchanged(tmp_path, monkeypatch):
    _init_studio(tmp_path, monkeypatch)
    report_id = "1" * 32
    evidence = {
        "id": "E01", "result_id": "res-1",
        "source_links": [{"id": "res-1", "label": "res-1", "url": "/api/results/res-1/preview"}],
    }
    legacy = {"version": 1, "report_id": report_id, "answer": "原报告", "evidence": [evidence]}
    path = agent_reports._directory() / f"{report_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = json.dumps(legacy, ensure_ascii=False).encode()
    path.write_bytes(saved)
    assert agent_reports.load_report(report_id) == legacy
    assert agent_reports.load_evidence(report_id, "E01") == evidence
    assert path.read_bytes() == saved


def test_raw_vs_corrected_strict_unit_region_level_sector_and_provenance(tmp_path, monkeypatch):
    data = _init_studio(tmp_path, monkeypatch)
    _, csv_path = _seed_result(
        data, run_id="corr-run", result_id="res-corr", status="success", find_path=True, target_statuses=("1",),
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "Units", "2020", "2030"],
            ["SSP3RCP45", "四川", "MtC", 40.0, 50.0],
            [],
            ["Sectoral emissions"],
            ["scenario", "region", "sector", "Units", "2020", "2030"],
            ["SSP3RCP45", "四川", "Industry", "MtC", 20.0, 25.0],
            ["SSP3RCP45", "四川", "Total", "MtC", 40.0, 50.0],
            [],
            ["Multi level region"],
            ["scenario", "region", "province", "Units", "2020", "2030"],
            ["SSP3RCP45", "China", "四川", "MtC", 40.0, 50.0],
        ],
    )
    digest_before = hashlib.sha256(csv_path.read_bytes()).hexdigest()

    # Upload corrections: matching MtC for 2020/2030, plus wrong unit MtCO2, blank sector (must not hit Industry/Total),
    # and China coarse correction (must not hit region=China, province=四川).
    _add_csv_correction("measured", "\n".join([
        "metric,region,sector,year,value,unit,note",
        "CO2 emissions by region,四川,,2020,50,MtC,年鉴实绩",
        "CO2 emissions by region,四川,,2030,75,MtC,校核目标",
        "CO2 emissions by region,四川,,2030,999,MtCO2,wrong unit must not match",
        "Sectoral emissions,四川,,2030,888,MtC,blank sector must not match Industry or Total",
        "Multi level region,China,,2030,777,MtC,must not broadcast across China+province",
    ]))

    # Raw explicitly preserves raw values and 0 hits
    raw_res = agent_metrics.calculate_metric({
        "result_id": "res-corr", "section": "CO2 emissions by region", "operation": "percent_change",
        "years": [2020, 2030], "region": "四川", "basis": "raw",
    })
    assert raw_res["basis"] == "raw"
    assert raw_res["value"] == pytest.approx(25.0)
    assert raw_res["original_value"] == pytest.approx(25.0)
    assert raw_res["corrected_value"] is None
    assert raw_res["corrections_applied"] == 0
    assert raw_res["correction_hits"] == []

    # Corrected explicitly computes both original and corrected derived metrics + full hit provenance
    corr_res = agent_metrics.calculate_metric({
        "result_id": "res-corr", "section": "CO2 emissions by region", "operation": "percent_change",
        "years": [2020, 2030], "region": "四川", "basis": "corrected",
    })
    assert corr_res["basis"] == "corrected"
    assert corr_res["value"] == pytest.approx(50.0)
    assert corr_res["corrected_value"] == pytest.approx(50.0)
    assert corr_res["original_value"] == pytest.approx(25.0)
    assert corr_res["corrections_applied"] == 2
    assert len(corr_res["correction_hits"]) == 2
    hit0 = corr_res["correction_hits"][0]
    assert hit0["unit"] == "MtC"
    assert hit0["region"] == "四川" and hit0["region_level"] == "region"
    assert hit0["scenario"] == "SSP3RCP45"
    assert hit0["original_value"] == 40.0 and hit0["corrected_value"] == 50.0
    assert hit0["result_id"] == "res-corr" and hit0["run_id"] == "corr-run"
    assert hit0["source_file"] == "measured.csv"

    # Strict sector: blank correction must not match Industry or Total
    sec_res = agent_metrics.calculate_metric({
        "result_id": "res-corr", "section": "Sectoral emissions", "operation": "value",
        "year": 2030, "region": "四川", "sector": "Industry", "basis": "corrected",
    })
    assert sec_res["value"] == 25.0 and sec_res["corrections_applied"] == 0

    # Strict multi-level region: China coarse correction must not match region=China, province=四川
    multi_res = agent_metrics.calculate_metric({
        "result_id": "res-corr", "section": "Multi level region", "operation": "value",
        "year": 2030, "dimensions": {"region": "China", "province": "四川"}, "basis": "corrected",
    })
    assert multi_res["value"] == 50.0 and multi_res["corrections_applied"] == 0

    # Duplicate conflicting enabled corrections fail explicitly with ambiguous_correction
    _add_csv_correction("duplicate", "metric,region,sector,year,value,unit\nCO2 emissions by region,四川,,2030,76,MtC\n")
    conflict = agent_metrics.calculate_metric({
        "result_id": "res-corr", "section": "CO2 emissions by region", "operation": "value",
        "year": 2030, "region": "四川", "basis": "corrected",
    })
    assert conflict["error_code"] == "ambiguous_correction"

    # Original CSV on disk untouched
    assert hashlib.sha256(csv_path.read_bytes()).hexdigest() == digest_before


def test_compare_result_files_issues_units_and_per_call_hits(tmp_path, monkeypatch):
    _init_studio(tmp_path, monkeypatch)
    r1 = tmp_path / "r1.csv"
    r1.write_text("\n".join([
        "CO2 emissions by region",
        "scenario,region,Units,2020,2030",
        "Base,四川,MtC,40,50",
        "Base,重庆,MtC,20,NA",
    ]), encoding="utf-8")

    _add_csv_correction("comp_corr", "\n".join([
        "metric,region,sector,year,value,unit",
        "CO2 emissions by region,四川,,2020,45,MtC",
        "CO2 emissions by region,四川,,2030,55,MtC",
    ]))

    # In 2030, 重庆 is NA -> 2030 fails into issues, so 2030's correction hit MUST NOT leak into correction_hits!
    comp = queries.compare_result_files(
        [{"id": "r1", "run_id": "run1", "name": "R1", "path": str(r1)}],
        section="CO2 emissions by region",
        group_by="total",
        basis="corrected",
    )
    assert comp["basis"] == "corrected"
    assert len(comp["rows"]) == 1 and comp["rows"][0]["year"] == 2020
    assert comp["rows"][0]["value"] == pytest.approx(65.0)
    assert comp["rows"][0]["original_value"] == pytest.approx(60.0)
    assert comp["rows"][0]["corrected_value"] == pytest.approx(65.0)
    assert len(comp["issues"]) == 1 and comp["issues"][0]["error_code"] == "missing_data"
    assert comp["corrections_applied"] == 1
    assert [h["year"] for h in comp["correction_hits"]] == [2020]
    assert json.dumps(agent_reports._json_value(comp), allow_nan=False)



def test_run_scope_empty_target_log_and_main_log_edge_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = _init_studio(tmp_path, monkeypatch)

    # 1. Unknown configuration with a 0-byte target_finder_log.txt stays "unknown"
    unk_run, unk_csv = _seed_result(
        data,
        run_id="run-unk-empty-tf",
        result_id="res-unk-empty-tf",
        status="success",
        find_path=None,
        config_xml=None,
        target_statuses=(),
        create_db=True,
    )
    unk_dir = unk_csv.parent.parent
    tf_log = unk_dir / "logs" / "target_finder_log.txt"
    tf_log.parent.mkdir(parents=True, exist_ok=True)
    tf_log.write_text("", encoding="utf-8")
    unk_scope = agent_assets.run_scope(unk_run)
    assert unk_scope["target_status"] == "unknown"
    assert unk_scope["scope"] == "unknown"
    assert unk_scope["result_scope"] == "unknown"
    assert unk_scope["target_met"] is False
    assert unk_scope["allowed_uses"] == ["scenario_analysis", "scenario_comparison"]
    assert "target_conclusion" not in unk_scope["allowed_usages"]

    # 2. Baseline (find_path=False) stays separated from unknown
    base_run, _ = _seed_result(
        data,
        run_id="run-base-sep",
        result_id="res-base-sep",
        status="success",
        find_path=False,
        target_statuses=(),
        create_db=True,
        extra_manifest={"target_status": "not_applicable"},
    )
    base_scope = agent_assets.run_scope(base_run)
    assert base_scope["target_status"] == "not_applicable"
    assert base_scope["scope"] == "baseline"
    assert base_scope["result_scope"] == "baseline"
    assert base_scope["target_met"] is False
    assert base_scope["allowed_uses"] == ["scenario_analysis", "scenario_comparison"]

    # 3. Successful achieved run without gcam.log when logs/main_log.txt has error text
    #    (must not treat logs/main_log.txt as gcam.log)
    ach_run, ach_csv = _seed_result(
        data,
        run_id="run-ach-mainlog",
        result_id="res-ach-mainlog",
        status="success",
        find_path=True,
        target_statuses=("1",),
        gcam_lines=None,
        create_db=True,
    )
    ach_dir = ach_csv.parent.parent
    assert not (ach_dir / "gcam.log").exists()
    main_log = ach_dir / "logs" / "main_log.txt"
    main_log.parent.mkdir(parents=True, exist_ok=True)
    main_log.write_text("FATAL calibration error\n", encoding="utf-8")
    ach_scope = agent_assets.run_scope(ach_run)
    assert ach_scope["target_status"] == "achieved"
    assert ach_scope["scope"] == "target_achieved"
    assert ach_scope["target_met"] is True
    assert "target_achieved_claim" in ach_scope["allowed_uses"]
    assert "target_conclusion" in ach_scope["allowed_usages"]

    # 4. Failed run with complete DB and spoofed manifest target_status="achieved" -> diagnostic only
    diag_run, _ = _seed_result(
        data,
        run_id="run-fail-db",
        result_id="res-fail-db",
        status="failed",
        find_path=True,
        target_statuses=("1",),
        gcam_lines=["All model periods solved correctly."],
        create_db=True,
        extra_manifest={"target_status": "achieved"},
    )
    diag_scope = agent_assets.run_scope(diag_run)
    assert diag_scope["scope"] == "diagnostic"
    assert diag_scope["result_scope"] == "diagnostic"
    assert diag_scope["target_status"] != "achieved"
    assert diag_scope["target_met"] is False
    assert diag_scope["allowed_uses"] == ["diagnosis"]

    # 5. Failed run without complete DB -> unavailable
    unavail_run, _ = _seed_result(
        data,
        run_id="run-fail-nodb",
        result_id="res-fail-nodb",
        status="failed",
        find_path=True,
        target_statuses=(),
        create_db=False,
    )
    unavail_scope = agent_assets.run_scope(unavail_run)
    assert unavail_scope["scope"] == "unavailable"
    assert unavail_scope["allowed_uses"] == []


def test_calculate_and_describe_basis_filters_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = _init_studio(tmp_path, monkeypatch)

    _seed_result(
        data,
        profile_id="prof-1",
        run_id="run-base",
        result_id="res-base",
        scenario_name="Base",
        status="success",
        find_path=False,
        create_db=True,
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "sector", "Units", "2020", "2030", "2050"],
            ["Base", "四川", "power", "MtCO2", 0.0, 50.0, 40.0],
            ["Base", "重庆", "power", "MtCO2", 30.0, 20.0, "NA"],
            ["Base", "四川", "industry", "MtCO2", 15.0, 25.0, 10.0],
            [],
            ["CO2 emissions by sector"],
            ["scenario", "region", "sector", "Units", "2020", "2030"],
            ["Base", "四川", "power", "MtCO2", 12.0, 14.0],
        ],
    )
    _seed_result(
        data,
        profile_id="prof-1",
        run_id="run-dup",
        result_id="res-dup",
        scenario_name="Base",
        status="success",
        find_path=False,
        create_db=True,
        csv_rows=[
            ["Dup section"],
            ["scenario", "region", "Units", "2020"],
            ["Base", "四川", "MtCO2", 10.0],
            [],
            ["Dup section"],
            ["scenario", "region", "Units", "2020"],
            ["Base", "四川", "MtCO2", 20.0],
        ],
    )

    # Correction sets 2020 value for (四川, power) from raw 0 -> 20
    _add_csv_correction(
        "zero-base-fix",
        "metric,region,sector,year,value,unit,note\n"
        "CO2 emissions by region,四川,power,2020,20,MtCO2,fix zero\n",
    )

    # _basis overrides conflicting client basis
    res_override = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "value",
            "year": 2020,
            "region": "四川",
            "sector": "power",
            "basis": "raw",
            "_basis": "corrected",
        }
    )
    assert res_override["ok"] is True
    assert res_override["basis"] == "corrected"
    assert res_override["original_value"] == pytest.approx(0.0)
    assert res_override["corrected_value"] == pytest.approx(20.0)
    assert res_override["value"] == pytest.approx(20.0)

    # Invalid basis yields invalid_arguments
    bad_basis = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "value",
            "year": 2020,
            "region": "四川",
            "sector": "power",
            "basis": "invalid-mode",
        }
    )
    assert bad_basis["ok"] is False
    assert bad_basis["error_code"] == "invalid_arguments"

    # Multi-value explicit filter missing one member in requested year -> missing_data
    missing_member = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "sum",
            "year": 2050,
            "filters": {"region": ["四川", "重庆"]},
            "sector": "power",
        }
    )
    assert missing_member["ok"] is False
    assert missing_member["error_code"] == "missing_data"

    # Corrected percent_change when raw base == 0 succeeds, reporting original_error_code="zero_base"
    pct_raw_zero = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "percent_change",
            "base_year": 2020,
            "comparison_year": 2030,
            "region": "四川",
            "sector": "power",
            "basis": "corrected",
        }
    )
    assert pct_raw_zero["ok"] is True
    assert pct_raw_zero["corrected_value"] == pytest.approx(150.0)
    assert pct_raw_zero["original_value"] is None
    assert pct_raw_zero["original_error_code"] == "zero_base"

    # Corrected percent_change fails with zero_base when corrected base becomes 0
    _add_csv_correction(
        "zero-2020-cq",
        "metric,region,sector,year,value,unit,note\n"
        "CO2 emissions by region,重庆,power,2020,0,MtCO2,zero out\n",
    )
    pct_corr_zero = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "percent_change",
            "base_year": 2020,
            "comparison_year": 2030,
            "region": "重庆",
            "sector": "power",
            "basis": "corrected",
        }
    )
    assert pct_corr_zero["ok"] is False
    assert pct_corr_zero["error_code"] == "zero_base"

    # describe_metric with 1-item result_ids delegates properly
    desc_one = agent_metrics.describe_metric(
        {"result_ids": ["res-base"], "section": "CO2 emissions by region"}
    )
    assert desc_one["ok"] is True
    assert desc_one["section"] == "CO2 emissions by region"

    # describe_metric omitting section lists available sections
    desc_list = agent_metrics.describe_metric({"result_id": "res-base"})
    assert desc_list["ok"] is True
    assert [s["section"] for s in desc_list["sections"]] == [
        "CO2 emissions by region",
        "CO2 emissions by sector",
    ]

    # Bool year rejected
    bool_year = agent_metrics.calculate_metric(
        {"result_id": "res-base", "section": "CO2 emissions by region", "operation": "sum", "year": True}
    )
    assert bool_year["ok"] is False
    assert bool_year["error_code"] == "invalid_arguments"

    # require_target rejected on baseline run
    req_tgt = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "sum",
            "year": 2020,
            "region": "四川",
            "require_target": True,
        }
    )
    assert req_tgt["ok"] is False
    assert req_tgt["error_code"] == "target_required"

    # ambiguous_grain on value when multiple sectors match
    amb_grain = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "value",
            "year": 2020,
            "region": "四川",
        }
    )
    assert amb_grain["ok"] is False
    assert amb_grain["error_code"] == "ambiguous_grain"

    # Missing section rejected on calculate_metric (invalid_arguments);
    # duplicated section title raises ambiguous_section.
    amb_sec_omit = agent_metrics.calculate_metric(
        {"result_id": "res-base", "operation": "sum", "year": 2020, "region": "四川", "sector": "power"}
    )
    assert amb_sec_omit["ok"] is False
    assert amb_sec_omit["error_code"] == "invalid_arguments"

    amb_sec_dup = agent_metrics.calculate_metric(
        {"result_id": "res-dup", "section": "Dup section", "operation": "sum", "year": 2020, "region": "四川"}
    )
    assert amb_sec_dup["ok"] is False
    assert amb_sec_dup["error_code"] == "ambiguous_section"

    # metric_not_found
    not_found = agent_metrics.calculate_metric(
        {"result_id": "res-base", "section": "nonexistent section", "operation": "sum", "year": 2020}
    )
    assert not_found["ok"] is False
    assert not_found["error_code"] == "metric_not_found"

    # invalid_filter (unknown filter dimension) and invalid_arguments (non-dict filters)
    unknown_dim_filter = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "sum",
            "year": 2020,
            "filters": {"nonexistent_dim": ["x"]},
        }
    )
    assert unknown_dim_filter["ok"] is False
    assert unknown_dim_filter["error_code"] == "invalid_filter"

    bad_filter = agent_metrics.calculate_metric(
        {
            "result_id": "res-base",
            "section": "CO2 emissions by region",
            "operation": "sum",
            "year": 2020,
            "filters": ["bad"],
        }
    )
    assert bad_filter["ok"] is False
    assert bad_filter["error_code"] == "invalid_arguments"


def test_input_long_csv_without_value_column_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = _init_studio(tmp_path, monkeypatch)
    profiles.save_profile({"id": "prof-1", "name": "prof-1"})
    profile_dir = data / "profiles" / "prof-1"
    profile_dir.mkdir(parents=True, exist_ok=True)
    input_csv = profile_dir / "socioeconomics_pop.csv"
    input_csv.write_text(
        "region,year,unit,population\n"
        "四川,2020,thousand persons,83000\n"
        "重庆,2020,thousand persons,32000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        profiles,
        "resolve_file",
        lambda profile_id, kind, rel: (input_csv, True),
    )

    calc = agent_metrics.calculate_metric(
        {
            "path": "socioeconomics_pop.csv",
            "_profile_id": "prof-1",
            "operation": "sum",
            "year": 2020,
            "filters": {"region": ["四川", "重庆"]},
        }
    )
    assert calc["ok"] is True
    assert calc["value"] == pytest.approx(115000.0)
    assert calc["unit"] == "thousand persons"


def test_compare_apply_corrections_and_parse_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = _init_studio(tmp_path, monkeypatch)
    _, r1 = _seed_result(
        data,
        run_id="run-c1",
        result_id="res-c1",
        scenario_name="C1",
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "sector", "Units", "2020", "2030"],
            ["C1", "四川", "power", "MtCO2", 10.0, 20.0],
            ["C1", "四川", "industry", "MtCO2", 5.0, "NA"],
        ],
    )
    _, r2 = _seed_result(
        data,
        run_id="run-c2",
        result_id="res-c2",
        scenario_name="C2",
        csv_rows=[
            ["CO2 emissions by region"],
            ["scenario", "region", "sector", "Units", "2020", "2030"],
            ["C2", "四川", "power", "MtCO2", 12.0, 18.0],
            ["C2", "重庆", "power", "MtC", 7.0, 9.0],
        ],
    )
    _add_csv_correction(
        "cmp-fix",
        "metric,region,sector,year,value,unit,note\n"
        "CO2 emissions by region,四川,power,2020,13,MtCO2,cmp offset\n",
    )

    # group_by="region" with basis="corrected" on r1
    comp_reg = queries.compare_result_files(
        [{"id": "res-c1", "run_id": "run-c1", "name": "C1", "path": str(r1)}],
        section="CO2 emissions by region",
        group_by="region",
        basis="corrected",
    )
    assert comp_reg["basis"] == "corrected"
    by_sector_2020 = {row["dimensions"]["sector"]: row for row in comp_reg["rows"] if row["year"] == 2020}
    assert by_sector_2020["power"]["group"] == "四川"
    assert by_sector_2020["power"]["original_value"] == pytest.approx(10.0)
    assert by_sector_2020["power"]["corrected_value"] == pytest.approx(13.0)
    assert by_sector_2020["power"]["value"] == pytest.approx(13.0)
    assert by_sector_2020["industry"]["value"] == pytest.approx(5.0)
    assert "original_value" not in by_sector_2020["industry"]
    assert comp_reg["corrections_applied"] == 1
    assert [h["year"] for h in comp_reg["correction_hits"]] == [2020]
    assert any(iss["error_code"] == "missing_data" and iss["year"] == 2030 for iss in comp_reg["issues"])
    assert json.dumps(agent_reports._json_value(comp_reg), allow_nan=False)

    # group_by="sector" surfaces both missing_data (r1 industry in 2030 is NA)
    # and incompatible_units (r2 power mixes MtCO2 and MtC)
    comp_sec = queries.compare_result_files(
        [
            {"id": "res-c1", "run_id": "run-c1", "name": "C1", "path": str(r1)},
            {"id": "res-c2", "run_id": "run-c2", "name": "C2", "path": str(r2)},
        ],
        section="CO2 emissions by region",
        group_by="sector",
        basis="raw",
    )
    issue_codes = {iss["error_code"] for iss in comp_sec["issues"]}
    assert "missing_data" in issue_codes
    assert "incompatible_units" in issue_codes

    # Invalid group_by and basis raise ValueError
    with pytest.raises(ValueError):
        queries.compare_result_files(
            [{"id": "res-c1", "run_id": "run-c1", "name": "C1", "path": str(r1)}],
            section="CO2 emissions by region",
            group_by="bad_group",
        )
    with pytest.raises(ValueError):
        queries.compare_result_files(
            [{"id": "res-c1", "run_id": "run-c1", "name": "C1", "path": str(r1)}],
            section="CO2 emissions by region",
            group_by="total",
            basis="bad_basis",
        )

    # group_by="total": single row without Units succeeds (allow_unknown_single=True),
    # whereas multiple rows without Units are rejected as incompatible_units.
    single_nounit = tmp_path / "single_nounit.csv"
    single_nounit.write_text("X\nscenario,region,2100\nS1,四川,42\n", encoding="utf-8")
    multi_nounit = tmp_path / "multi_nounit.csv"
    multi_nounit.write_text("X\nscenario,region,2100\nM1,四川,42\nM1,重庆,18\n", encoding="utf-8")
    comp_single = queries.compare_result_files(
        [{"id": "s1", "run_id": "r1", "name": "S1", "path": str(single_nounit)}],
        section="X",
        group_by="total",
    )
    assert len(comp_single["rows"]) == 1 and comp_single["rows"][0]["value"] == pytest.approx(42.0)
    comp_multi = queries.compare_result_files(
        [{"id": "m1", "run_id": "r1", "name": "M1", "path": str(multi_nounit)}],
        section="X",
        group_by="total",
    )
    assert any(iss["error_code"] == "incompatible_units" for iss in comp_multi["issues"])

    # Single-row conflicting unit vs Units column surfaces incompatible_units even with group_by="region".
    unit_conflict_csv = tmp_path / "unit_conflict.csv"
    unit_conflict_csv.write_text("X\nscenario,region,unit,Units,2020\nU1,四川,MtC,MtCO2,42\n", encoding="utf-8")
    comp_conflict = queries.compare_result_files(
        [{"id": "u1", "run_id": "r1", "name": "U1", "path": str(unit_conflict_csv)}],
        section="X",
        group_by="region",
    )
    assert comp_conflict["rows"] == []
    assert any(iss["error_code"] == "incompatible_units" for iss in comp_conflict["issues"])

    # apply_corrections wide preview dict rows: non-mutating and skips rows with extra detailed dimensions
    preview_rows = [
        {"__section": "CO2 emissions by region", "region": "四川", "sector": "power", "Units": "MtCO2", "2020": 10.0},
        {"__section": "CO2 emissions by region", "region": "四川", "sector": "power", "technology": "coal", "Units": "MtCO2", "2020": 10.0},
    ]
    preview_snapshot = [dict(r) for r in preview_rows]
    corrected_preview, preview_hits = agent_assets.apply_corrections(preview_rows)
    assert preview_rows == preview_snapshot
    assert len(preview_hits) == 1
    assert corrected_preview[0]["2020"] == pytest.approx(13.0)
    assert corrected_preview[1]["2020"] == pytest.approx(10.0)

    # parse_correction_file rejects all-conflict CSV and skips conflicting region+province rows in mixed CSV
    with pytest.raises(ValueError):
        agent_assets.parse_correction_file(
            "conflict.csv",
            b"metric,region,province,sector,year,value,unit\n"
            b"CO2 emissions by region,China,\xe5\x9b\x9b\xe5\xb7\x9d,power,2020,10,MtCO2\n",
        )
    mixed_rows, mixed_meta = agent_assets.parse_correction_file(
        "mixed.csv",
        b"metric,region,province,sector,year,value,unit\n"
        b"CO2 emissions by region,China,\xe5\x9b\x9b\xe5\xb7\x9d,power,2020,10,MtCO2\n"
        b"CO2 emissions by region,,\xe9\x87\x8d\xe5\xba\x86,power,2020,12,MtCO2\n",
    )
    assert len(mixed_rows) == 1
    assert mixed_rows[0]["region"] == "重庆"
    assert mixed_meta["notes"]
