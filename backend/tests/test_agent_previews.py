"""Focused tests for the read-only correction-vs-archived-run preview (B7)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config, db
from backend.app.services import agent_assets, agent_metrics, agent_previews, chat, gcam_run, queries

SERVER_LAN = "192.168.1.20"
LOCAL_IPS = {"127.0.0.1", "::1", SERVER_LAN}


@pytest.fixture(autouse=True)
def _lan_host(monkeypatch):
    monkeypatch.setattr("backend.app.hostnet.local_ip_addresses", lambda: set(LOCAL_IPS))
    yield


@pytest.fixture
def studio():
    db.init_db()
    agent_previews.clear_parse_cache()
    yield config.PATHS.data
    agent_previews.clear_parse_cache()


@pytest.fixture
def local(studio):
    with TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        yield client


@pytest.fixture
def lan(studio):
    with TestClient(api.app, base_url=f"http://{SERVER_LAN}:8765", client=("10.20.30.40", 50000)) as client:
        yield client


def _seed_run(
    data: Path,
    *,
    run_id: str = "run-1",
    status: str = "success",
    find_path: bool = False,
    create_db: bool = True,
    results: list[tuple[str, str]] | None = None,
) -> dict:
    profile_id = "prof-1"
    run_dir = data / "profiles" / profile_id / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    result_rows = results if results is not None else [
        ("res-1", "CO2 emissions\nscenario,region,Units,2020,2030\nSSP3,四川,MtC,50,0\n"),
    ]
    created = "2026-01-01T00:00:00+00:00"
    with db.connect() as conn:
        for result_id, csv_text in result_rows:
            path = run_dir / "results" / f"{result_id}.csv"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(csv_text, encoding="utf-8")
            conn.execute(
                "INSERT OR REPLACE INTO results(id, run_id, name, path, rows, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (result_id, run_id, result_id, str(path), 1, created),
            )

    db_dir = run_dir / "database_basexdb"
    if create_db:
        db_dir.mkdir(parents=True, exist_ok=True)
        (db_dir / "tbl.basex").touch()
    manifest: dict = {
        "run_id": run_id,
        "profile_id": profile_id,
        "scenario_name": "SSP3",
        "status": status,
        "run_dir": str(run_dir),
        "created_at": created,
    }
    if create_db:
        manifest["db"] = str(db_dir)
    manifest["find_path"] = find_path
    manifest["inputs"] = {"find_path": find_path}
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def _add_correction(csv_text: str, *, name: str = "corr") -> dict:
    return agent_assets.add_correction(name, f"{name}.csv", csv_text.encode("utf-8"))


def _query_xml(title: str = "CO2 emissions", region: str = "AH") -> str:
    return (
        '<?xml version="1.0"?><queries><aQuery>'
        f'<region name="{region}"/><query title="{title}"/>'
        "</aQuery></queries>"
    )


def _archive_csv(
    *,
    metric: str = "CO2 emissions",
    region: str = "AH",
    sector: str | None = None,
    unit: str = "MtC",
    year: int = 2021,
    value: float = 10.0,
    scenario: str = "SSP3",
) -> str:
    header = ["scenario", "region"] + (["sector"] if sector is not None else []) + ["Units", str(year)]
    row = [scenario, region] + ([sector] if sector is not None else []) + [unit, value]
    return f"{metric}\n{','.join(header)}\n{','.join(str(item) for item in row)}\n"


def _seed_archive_run(data: Path, archives: list[dict], *, run_id: str = "run-arch") -> dict:
    """Seed one run whose result CSVs live in per-query folders like real archives."""
    profile_id = "prof-1"
    run_dir = data / "profiles" / profile_id / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    db_dir = run_dir / "database_basexdb"
    db_dir.mkdir(parents=True, exist_ok=True)
    (db_dir / "tbl.basex").touch()
    manifest = {
        "run_id": run_id,
        "profile_id": profile_id,
        "scenario_name": "SSP3",
        "status": "success",
        "run_dir": str(run_dir),
        "db": str(db_dir),
        "find_path": False,
        "inputs": {"find_path": False},
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with db.connect() as conn:
        for entry in archives:
            result_id = entry["result_id"]
            folder = run_dir / "results" / entry.get("folder", result_id)
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "results.csv"
            path.write_text(entry.get("csv") or _archive_csv(), encoding="utf-8")
            if entry.get("query_xml") is not None:
                (folder / "selected_queries.xml").write_text(
                    entry["query_xml"], encoding="utf-8",
                )
            conn.execute(
                "INSERT OR REPLACE INTO results"
                "(id, run_id, query_set_id, name, path, rows, created_at, meta) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    result_id, run_id, entry.get("query_set_id", ""),
                    entry.get("name") or result_id, str(path), 1,
                    entry.get("created_at", "2026-01-01T00:00:00+00:00"),
                    "{}",
                ),
            )
    return manifest


def _apply_archived_result(result_id: str):
    row = db.get_row("SELECT * FROM results WHERE id = ?", (result_id,))
    assert row is not None
    cells = queries.result_cells(queries.parse_result_csv(Path(row["path"])))
    cells = [{**cell, "result_id": result_id, "run_id": row["run_id"]} for cell in cells]
    return agent_assets.apply_corrections_long(cells)


def _preview(client: TestClient, correction_id: str, run_id: str):
    return client.get(
        f"/api/agent/corrections/{correction_id}/preview",
        params={"run_id": run_id},
    )


# --------------------------------------------------------------------------- matching
def test_preview_matches_rows_and_handles_zero_base(studio, local):
    _seed_run(studio)
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        "CO2 emissions,四川,2020,60,MtC\n"
        "CO2 emissions,四川,2030,5,MtC\n"
    )

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 2
    assert data["matched"] == 2
    assert data["unmatched"] == 0
    assert data["truncated"] is False
    assert data["claim_allowed"] is False
    assert data["result_scope"] == "diagnostic"
    assert data["diagnostic"] is True
    assert data["target_status"] == "not_applicable"
    assert data["issues"] == []

    first, second = data["rows"]
    assert first["metric"] == "CO2 emissions"
    assert first["region"] == "四川"
    assert first["year"] == 2020
    assert first["unit"] == "MtC"
    assert first["actual"] == 60.0
    assert first["model"] == 50.0
    assert first["diff_pct"] == pytest.approx(20.0)
    assert first["matched"] is True
    assert first["reason"] is None

    assert second["model"] == 0.0
    assert second["matched"] is True
    assert second["diff_pct"] is None


def test_preview_requires_the_exact_sector_grain_used_by_apply(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\n"
        "scenario,region,sector,Units,2020\n"
        "SSP3,四川,Power,MtC,10\n"
        "SSP3,四川,Industry,MtC,20\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,四川,,2020,15,MtC\n"
        "CO2 emissions,四川,Power,2020,15,MtC\n"
    )

    data = _preview(local, correction["id"], "run-1").json()["data"]
    assert data["total"] == 2
    assert data["matched"] == 1
    assert data["unmatched"] == 1

    unspecified, matched = data["rows"]
    # A correction without a sector targets only an unsectored source cell;
    # one remaining sector candidate does not make the grains equal.
    assert unspecified["matched"] is False
    assert unspecified["model"] is None
    assert unspecified["diff_pct"] is None
    assert unspecified["reason"] == "sector_mismatch"
    assert matched["matched"] is True
    assert matched["model"] == 10.0
    assert matched["diff_pct"] == pytest.approx(50.0)


def test_preview_rejects_extra_technology_dimension_like_apply(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\n"
        "scenario,region,sector,technology,Units,2020\n"
        "SSP3,SC,Power,coal,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,SC,Power,2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["model"] is None
    assert row["diff_pct"] is None
    assert row["reason"] == "unsupported_dimension"

    result_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-1.csv"
    cells = queries.result_cells(queries.parse_result_csv(result_path))
    _, hits = agent_assets.apply_corrections_long(cells)
    assert hits == []


def test_preview_rejects_conflicting_sector_hierarchy_like_apply(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\n"
        "scenario,region,sector,subsector,Units,2020\n"
        "SSP3,SC,Power,Industry,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,SC,Power,2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["model"] is None
    assert row["diff_pct"] is None
    assert row["reason"] == "sector_level_mismatch"

    result_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-1.csv"
    cells = queries.result_cells(queries.parse_result_csv(result_path))
    _, hits = agent_assets.apply_corrections_long(cells)
    assert hits == []


def test_preview_matches_explicit_aggregate_and_its_detail(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\n"
        "scenario,region,sector,subsector,Units,2020\n"
        "SSP3,SC,Total,Power,MtC,10\n"
        "SSP3,SC,Total,,MtC,7\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,SC,Power,2020,15,MtC\n"
        "CO2 emissions,SC,Total,2020,9,MtC\n"
    )

    data = _preview(local, correction["id"], "run-1").json()["data"]
    assert data["matched"] == 2
    assert data["unmatched"] == 0
    assert [row["model"] for row in data["rows"]] == [10.0, 7.0]

    result_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-1.csv"
    cells = queries.result_cells(queries.parse_result_csv(result_path))
    _, hits = agent_assets.apply_corrections_long(cells)
    assert len(hits) == 2
    assert {(hit.sector, hit.original, hit.corrected_value) for hit in hits} == {
        ("Power", 10.0, 15.0),
        ("Total", 7.0, 9.0),
    }


def test_preview_avoids_cross_unit_ambiguity(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\n"
        "scenario,region,Units,2020\n"
        "SSP3,四川,MtC,10\n"
        "SSP3,四川,MtCO2,20\n",
    )])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,15,MtC\n")

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is True
    assert row["model"] == 10.0
    assert row["diff_pct"] == pytest.approx(50.0)


def test_preview_reports_missing_units(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,,10\n",
    )])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,15,MtC\n")

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["model"] is None
    assert row["reason"] == "missing_unit"


def test_preview_rejects_same_name_region_hierarchy_conflicts(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\n"
        "scenario,region,province,Units,2020\n"
        "SSP3,中国,四川,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        "CO2 emissions,四川,2020,15,MtC\n"
        "CO2 emissions,中国,2020,15,MtC\n"
    )

    data = _preview(local, correction["id"], "run-1").json()["data"]
    assert data["matched"] == 0
    assert [row["reason"] for row in data["rows"]] == [
        "region_level_mismatch",
        "region_level_mismatch",
    ]
    assert all(row["model"] is None and row["diff_pct"] is None for row in data["rows"])


def test_preview_reports_multiple_results_and_missing_values(studio, local):
    _seed_run(studio, results=[
        ("res-1", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,10\n"),
        ("res-2", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,11\n"),
    ])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,15,MtC\n")
    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == "multiple_results"

    second = _seed_run(
        studio,
        run_id="run-2",
        results=[("res-3", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,\n")],
    )
    assert second["run_id"] == "run-2"
    row = _preview(local, correction["id"], "run-2").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == "missing_data"


def test_preview_counts_all_rows_before_truncating_output(studio, local):
    count = 2005
    result_lines = ["CO2 emissions", "scenario,region,Units,2030"]
    result_lines.extend(
        f"SSP3,R{index:04d},MtC,{100 + index}" for index in range(count)
    )
    _seed_run(studio, results=[("res-1", "\n".join(result_lines) + "\n")])

    lines = ["metric,region,year,value,unit"]
    lines.extend(
        f"CO2 emissions,R{index:04d},2030,{100 + index},MtC" for index in range(count)
    )
    # Five genuinely unmatched keys sit beyond the display cap; statistics
    # must still count them.
    lines.extend(f"CO2 emissions,X{index:04d},2030,1,MtC" for index in range(5))
    correction = _add_correction("\n".join(lines) + "\n")

    data = _preview(local, correction["id"], "run-1").json()["data"]
    assert data["total"] == 2010
    assert data["matched"] == 2005
    assert data["unmatched"] == 5
    assert data["truncated"] is True
    assert len(data["rows"]) == 2000
    assert data["rows"][0]["actual"] == 100.0
    assert data["rows"][-1]["actual"] == 2099.0


# --------------------------------------------------------------------------- apply correspondence
def _apply_first_cell(studio: Path, run_id: str = "run-1"):
    path = studio / "profiles" / "prof-1" / "runs" / run_id / "results" / "res-1.csv"
    cells = queries.result_cells(queries.parse_result_csv(path))
    return agent_assets.apply_corrections_long(cells)


@pytest.mark.parametrize("correction_unit", ["MtC", "MtCO2"])
def test_unit_conflict_stays_unmatched_in_http_and_corrected_tool(studio, local, correction_unit):
    _seed_run(studio, results=[(
        "res-1", "M\nscenario,region,unit,units,2050\nSSP3,SC,MtCO2,MtC,10\n",
    )])
    correction = _add_correction(f"metric,region,year,value,unit\nM,SC,2050,15,{correction_unit}\n")

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["matched"] == 0 and data["unmatched"] == 1
    row, = data["rows"]
    assert row["matched"] is False
    assert row["reason"] == "ambiguous_unit"
    assert row["model"] is None and row["diff_pct"] is None

    tool = chat._tool_preview_result({"result_id": "res-1", "_basis": "corrected"})
    assert tool["basis"] == "corrected"
    assert tool["rows"][0]["2050"] == "10"
    assert tool["corrections_applied"] == 0
    assert tool["corrections"] == tool["_correction_hits"] == []
    assert not chat._correction_log_path().exists()


@pytest.mark.parametrize(("unit_columns", "unit_values"), [
    pytest.param("unit,units", "MtC,MtC", id="agreeing-columns"),
    pytest.param("unit", "MtC", id="only-unit-column"),
    pytest.param("units", "MtC", id="only-units-column"),
    pytest.param("unit,units", ",MtC", id="empty-unit"),
    pytest.param("unit,units", "MtC,", id="empty-units"),
])
def test_unambiguous_unit_matches_in_http_and_corrected_tool(studio, local, unit_columns, unit_values):
    _seed_run(studio, results=[(
        "res-1", f"M\nscenario,region,{unit_columns},2050\nSSP3,SC,{unit_values},10\n",
    )])
    correction = _add_correction("metric,region,year,value,unit\nM,SC,2050,15,MtC\n")

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["matched"] == 1 and data["unmatched"] == 0
    row, = data["rows"]
    assert row["matched"] is True and row["reason"] is None
    assert row["model"] == 10.0 and row["actual"] == 15.0
    assert row["diff_pct"] == pytest.approx(50.0)

    tool = chat._tool_preview_result({"result_id": "res-1", "_basis": "corrected"})
    assert tool["basis"] == "corrected"
    assert tool["rows"][0]["2050"] == 15.0
    assert tool["corrections_applied"] == 1
    hit, = tool["_correction_hits"]
    assert hit.correction_id == correction["id"]
    assert hit.original == row["model"] and hit.corrected_value == row["actual"]


@pytest.mark.parametrize("conflict_region", ["BJ", "SC"], ids=["other-region", "same-key"])
def test_unit_conflict_does_not_hide_a_valid_source_cell(studio, local, conflict_region):
    _seed_run(studio, results=[(
        "res-1", "M\nscenario,region,unit,units,2050\n"
        f"SSP3,{conflict_region},MtCO2,MtC,12\nSSP3,SC,MtC,MtC,10\n",
    )])
    correction = _add_correction("metric,region,year,value,unit\nM,SC,2050,15,MtC\n")

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["matched"] == 1 and data["unmatched"] == 0
    row, = data["rows"]
    assert row["matched"] is True and row["reason"] is None
    assert row["model"] == 10.0 and row["actual"] == 15.0
    assert row["diff_pct"] == pytest.approx(50.0)

    tool = chat._tool_preview_result({"result_id": "res-1", "_basis": "corrected"})
    assert tool["basis"] == "corrected"
    assert [row["2050"] for row in tool["rows"]] == ["12", 15.0]
    assert tool["corrections_applied"] == 1
    assert len(tool["corrections"]) == 1
    hit, = tool["_correction_hits"]
    assert hit.region == "SC" and hit.original == 10.0 and hit.corrected_value == 15.0


def test_preview_and_apply_agree_on_an_exact_source_cell(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,sector,Units,2020\nSSP3,SC,Power,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,SC,Power,2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is True
    assert row["model"] == 10.0
    assert row["diff_pct"] == pytest.approx(50.0)

    patched, hits = _apply_first_cell(studio)
    assert len(hits) == 1
    hit = hits[0]
    assert hit.correction_id == correction["id"]
    assert hit.original == row["model"]
    assert hit.corrected_value == row["actual"] == 15.0
    assert patched[0]["value"] == 15.0
    assert patched[0]["original_value"] == 10.0


def test_preview_and_apply_both_reject_an_unspecified_sector_alone(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,sector,Units,2020\nSSP3,SC,Power,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,SC,,2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == "sector_mismatch"
    assert row["model"] is None and row["diff_pct"] is None

    patched, hits = _apply_first_cell(studio)
    assert hits == []
    assert patched[0]["value"] == 10.0


def test_preview_treats_duplicate_real_keys_in_one_set_as_ambiguous(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\nSSP3,SC,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        "CO2 emissions,SC,2020,15,MtC\n"
        "CO2 emissions,SC,2020,20,MtC\n"
    )

    data = _preview(local, correction["id"], "run-1").json()["data"]
    assert data["total"] == 2
    assert data["matched"] == 0
    assert data["unmatched"] == 2
    for row in data["rows"]:
        assert row["matched"] is False
        assert row["reason"] == "ambiguous_correction"
        assert row["model"] is None
        assert row["diff_pct"] is None

    with pytest.raises(agent_assets.MetricAggregationError) as excinfo:
        _apply_first_cell(studio)
    assert excinfo.value.code == "ambiguous_correction"


def test_preview_allows_a_disabled_set_without_changing_its_state(studio, local):
    _seed_run(studio)
    correction = _add_correction(
        "metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n"
    )
    toggled = local.post(
        f"/api/agent/corrections/{correction['id']}/toggle",
        json={"enabled": False},
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json()["data"]["enabled"] is False

    data = _preview(local, correction["id"], "run-1").json()["data"]
    assert data["matched"] == 1
    assert agent_assets.list_corrections()[0]["enabled"] is False


# --------------------------------------------------------------------------- read-only & cache
def test_preview_is_strictly_read_only(studio, local, monkeypatch):
    _seed_run(studio)
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")
    result_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-1.csv"
    parsed_path = agent_assets.corrections_dir() / "parsed" / f"{correction['id']}.json"
    manifest_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "manifest.json"

    before = {}
    for path in (result_path, parsed_path, manifest_path):
        stat = path.stat()
        before[path] = (path.read_bytes(), stat.st_mtime_ns, stat.st_size)
    before_files = sorted(
        str(path.relative_to(studio)) for path in studio.rglob("*") if path.is_file()
    )
    with db.connect() as conn:
        rows_before = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]

    def forbidden(*args, **kwargs):
        raise AssertionError("preview must not start a model/query")

    monkeypatch.setattr(queries, "run_queries", forbidden)
    monkeypatch.setattr(queries, "get_db_regions", forbidden)
    monkeypatch.setattr(gcam_run, "run_gcam", forbidden)

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200, response.text

    for path, (content, mtime_ns, size) in before.items():
        stat = path.stat()
        assert path.read_bytes() == content
        assert stat.st_mtime_ns == mtime_ns
        assert stat.st_size == size
    after_files = sorted(
        str(path.relative_to(studio)) for path in studio.rglob("*") if path.is_file()
    )
    assert after_files == before_files
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM results").fetchone()[0] == rows_before
    assert not (agent_assets.agent_root() / "logs" / "corrections.log").exists()
    exports = agent_assets.exports_dir()
    assert not exports.exists() or not any(exports.iterdir())


def test_preview_cache_invalidates_on_mtime_and_size(studio, local):
    _seed_run(studio)
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")
    result_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-1.csv"
    template = "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,{value}\n"

    assert _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]["model"] == 50.0

    stat = result_path.stat()
    result_path.write_text(template.format(value=70), encoding="utf-8")
    os.utime(result_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000))
    assert _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]["model"] == 70.0

    stat = result_path.stat()
    result_path.write_text(template.format(value=500), encoding="utf-8")
    os.utime(result_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]["model"] == 500.0


def test_preview_parse_cache_is_bounded(studio, local, monkeypatch):
    monkeypatch.setattr(agent_previews, "_CACHE_LIMIT", 2)
    _seed_run(studio, results=[
        ("res-1", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,1\n"),
        ("res-2", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,2\n"),
        ("res-3", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,3\n"),
    ])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,1,MtC\n")
    assert _preview(local, correction["id"], "run-1").status_code == 200
    assert len(agent_previews._PARSE_CACHE) == 2


# --------------------------------------------------------------------------- archived query dedupe
def test_same_query_archives_fold_to_the_newest_in_preview_and_agent(studio, local):
    xml = _query_xml()
    _seed_archive_run(studio, [
        {
            "result_id": "res-old", "name": "同查询旧档", "folder": "query-old",
            "created_at": "2026-01-01T00:00:00+00:00", "query_xml": xml,
            "csv": _archive_csv(sector="Power", value=10.0),
        },
        {
            "result_id": "res-new", "name": "同查询新档", "folder": "query-new",
            "created_at": "2026-02-01T00:00:00+00:00", "query_xml": xml,
            "csv": _archive_csv(sector="Power", value=20.0),
        },
    ])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,AH,Power,2021,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    assert row["matched"] is True
    assert row["model"] == 20.0
    assert row["actual"] == 15.0
    assert row["source_result_id"] == "res-new"
    assert row["source_file"] == "results/query-new/results.csv"
    assert row["source_query_id"].startswith("query:")

    # The live agent calculation uses the same authoritative archive value.
    calc = agent_metrics.calculate_metric({
        "result_id": "res-old",
        "section": "CO2 emissions",
        "operation": "value",
        "year": 2021,
        "filters": {"region": "AH", "sector": "Power", "scenario": "SSP3"},
        "_basis": "corrected",
        "basis": "corrected",
    })
    assert calc["ok"] is True, calc
    assert calc["original_value"] == 20.0
    assert calc["corrected_value"] == 15.0
    hit, = calc["correction_hits"]
    assert hit["original_value"] == 20.0
    assert hit["corrected_value"] == 15.0
    assert hit["archive_result_id"] == "res-new"
    assert hit["archive_file"] == "results/query-new/results.csv"

    patched, hits = _apply_archived_result("res-old")
    assert patched[0]["value"] == 15.0
    assert patched[0]["original_value"] == 20.0
    assert hits[0].archive_result_id == "res-new"


@pytest.mark.parametrize(("axis", "other_level", "member"), [
    ("region", "province", "四川"),
    ("sector", "subsector", "Power"),
])
@pytest.mark.parametrize("same_query", [True, False])
def test_preview_distinguishes_levels_even_at_equal_values(studio, local, axis, other_level, member, same_query):
    _seed_archive_run(studio, [
        {
            "result_id": rid, "folder": rid, "created_at": created,
            "query_xml": _query_xml(title="same query" if same_query else rid),
            "csv": f"CO2 emissions\nscenario,{level},Units,2021\nSSP3,{member},MtC,10\n",
        }
        for rid, level, created in [
            ("res-old", axis, "2026-01-01T00:00:00+00:00"),
            ("res-new", other_level, "2026-02-01T00:00:00+00:00"),
        ]
    ])
    correction = _add_correction(
        f"metric,{axis},{axis}_level,year,value,unit\n"
        f"CO2 emissions,{member},,2021,15,MtC\n"
        f"CO2 emissions,{member},{axis},2021,15,MtC\n"
        f"CO2 emissions,{member},{other_level},2021,16,MtC\n"
    )
    ambiguous, old, new = _preview(local, correction["id"], "run-arch").json()["data"]["rows"]
    assert ambiguous["matched"] is False
    assert ambiguous["reason"] == f"{axis}_level_ambiguous"
    assert ambiguous["model"] is None and ambiguous["source_result_id"] is None
    assert old["matched"] is True and old["model"] == 10
    assert new["matched"] is True and new["model"] == 10
    assert (old[f"{axis}_level"], old["source_result_id"]) == (axis, "res-old")
    assert (new[f"{axis}_level"], new["source_result_id"]) == (other_level, "res-new")


@pytest.mark.parametrize(("axis", "other_level", "member"), [
    ("region", "province", "四川"),
    ("sector", "subsector", "Power"),
])
@pytest.mark.parametrize(("wanted_cell", "reason"), [
    (None, "level_mismatch"),
    ("MtC,", "missing_data"),
    ("MWh,12", "unit_mismatch"),
])
def test_preview_reports_why_same_name_has_no_match(studio, local, axis, other_level, member, wanted_cell, reason):
    results = [("res-other-level", f"CO2 emissions\nscenario,{other_level},Units,2020\nSSP3,{member},MtC,10\n")]
    if wanted_cell is not None:
        results.append(("res-wanted-level", f"CO2 emissions\nscenario,{axis},Units,2020\nSSP3,{member},{wanted_cell}\n"))
    _seed_run(studio, results=results)
    correction = _add_correction(
        f"metric,{axis},{axis}_level,year,value,unit\n"
        f"CO2 emissions,{member},{axis},2020,15,MtC\n"
        f"CO2 emissions,{member},,2020,16,MtC\n"
    )
    explicit, generic = _preview(local, correction["id"], "run-1").json()["data"]["rows"]
    assert explicit["matched"] is False
    assert explicit["reason"] == (f"{axis}_{reason}" if reason == "level_mismatch" else reason)
    assert explicit["model"] is None and explicit["source_result_id"] is None
    assert generic["matched"] is True and generic["model"] == 10
    assert generic[f"{axis}_level"] == other_level


def test_distinct_queries_with_equal_values_count_as_one_place(studio, local):
    _seed_archive_run(studio, [
        {
            "result_id": "res-a", "name": "档案甲", "folder": "query-a",
            "created_at": "2026-01-01T00:00:00+00:00",
            "query_xml": _query_xml(title="query-a", region="AH"),
            "csv": _archive_csv(region="AH", value=10.0),
        },
        {
            "result_id": "res-b", "name": "档案乙", "folder": "query-b",
            "created_at": "2026-02-01T00:00:00+00:00",
            "query_xml": _query_xml(title="query-b", region="AH"),
            "csv": _archive_csv(region="AH", value=10.0),
        },
    ])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,AH,2021,15,MtC\n")

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    assert row["matched"] is True
    assert row["model"] == 10.0
    assert row["source_result_id"] == "res-b"

    patched, hits = _apply_archived_result("res-a")
    assert len(hits) == 1
    assert hits[0].original == 10.0 and hits[0].corrected_value == 15.0
    assert hits[0].archive_result_id == "res-b"


def test_distinct_queries_with_different_values_are_multiple_results(studio, local):
    _seed_archive_run(studio, [
        {
            "result_id": "res-a", "folder": "query-a",
            "created_at": "2026-01-01T00:00:00+00:00",
            "query_xml": _query_xml(title="query-a"),
            "csv": _archive_csv(value=10.0),
        },
        {
            "result_id": "res-b", "folder": "query-b",
            "created_at": "2026-02-01T00:00:00+00:00",
            "query_xml": _query_xml(title="query-b"),
            "csv": _archive_csv(value=11.0),
        },
    ])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,AH,2021,15,MtC\n")

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == "multiple_results"
    assert row["model"] is None and row["diff_pct"] is None

    patched, hits = _apply_archived_result("res-a")
    assert hits == []
    assert patched[0]["value"] == 10.0


def test_archive_names_do_not_decide_query_identity(studio, local):
    xml = _query_xml()
    _seed_archive_run(studio, [
        {
            "result_id": "res-old", "name": "名字看起来更新", "folder": "query-old",
            "created_at": "2026-01-01T00:00:00+00:00", "query_xml": xml,
            "csv": _archive_csv(value=10.0),
        },
        {
            "result_id": "res-new", "name": "名字看起来更旧", "folder": "query-new",
            "created_at": "2026-03-01T00:00:00+00:00", "query_xml": xml,
            "csv": _archive_csv(value=20.0),
        },
    ])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,AH,2021,15,MtC\n")

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    assert row["matched"] is True
    assert row["model"] == 20.0
    assert row["source_result_id"] == "res-new"


def test_query_set_id_is_a_stable_identity_even_without_query_file(studio, local):
    _seed_archive_run(studio, [
        {
            "result_id": "res-old", "folder": "query-old", "query_set_id": "qs-1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "csv": _archive_csv(value=10.0),
        },
        {
            "result_id": "res-new", "folder": "query-new", "query_set_id": "qs-1",
            "created_at": "2026-02-01T00:00:00+00:00",
            "csv": _archive_csv(value=20.0),
        },
    ])
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,AH,2021,15,MtC\n")

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    assert row["matched"] is True
    assert row["model"] == 20.0
    assert row["source_result_id"] == "res-new"
    assert row["source_query_id"] == "query_set:qs-1"


def test_multi_section_query_keeps_explicit_sections_separate(studio, local):
    csv_text = (
        "CO2 emissions\n"
        "scenario,region,sector,Units,2021\n"
        "SSP3,AH,Power,MtC,10\n"
        "PM2.5\n"
        "scenario,region,sector,Units,2021\n"
        "SSP3,AH,Power,MtC,20\n"
    )
    _seed_archive_run(studio, [{
        "result_id": "res-multi", "folder": "query-multi",
        "query_xml": _query_xml(), "csv": csv_text,
    }])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,AH,Power,2021,15,MtC\n"
        "PM2.5,AH,Power,2021,25,MtC\n"
    )

    data = _preview(local, correction["id"], "run-arch").json()["data"]
    assert data["matched"] == 2
    assert [(row["metric"], row["model"]) for row in data["rows"]] == [
        ("CO2 emissions", 10.0),
        ("PM2.5", 20.0),
    ]


@pytest.mark.parametrize(("correction_region", "correction_sector", "correction_unit", "expected"), [
    pytest.param("AH", "Power", "MtC", None, id="positive"),
    pytest.param("AH", "Power", "EJ", "unit_mismatch", id="same-region-wrong-unit"),
    pytest.param("AH", "Industry", "MtC", "sector_mismatch", id="sector-error"),
    pytest.param("SC", "Power", "MtC", "region_mismatch", id="region-error"),
])
def test_region_and_sector_are_settled_before_unit(
    studio, local, correction_region, correction_sector, correction_unit, expected,
):
    # BJ has the correction's unit and year but is an interfering region.
    _seed_archive_run(studio, [
        {
            "result_id": "res-ah", "folder": "query-ah",
            "query_xml": _query_xml(region="AH"),
            "csv": _archive_csv(region="AH", sector="Power", unit="MtC", value=10.0),
        },
        {
            "result_id": "res-bj", "folder": "query-bj",
            "query_xml": _query_xml(region="BJ"),
            "csv": _archive_csv(region="BJ", sector="Power", unit="EJ", value=5.0),
        },
    ])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        f"CO2 emissions,{correction_region},{correction_sector},2021,15,{correction_unit}\n"
    )

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    if expected is None:
        assert row["matched"] is True
        assert row["model"] == 10.0
        assert row["reason"] is None
    else:
        assert row["matched"] is False
        assert row["model"] is None
        assert row["reason"] == expected


# --------------------------------------------------------------------------- B7-polish province names
@pytest.mark.parametrize(("source_region", "correction_region"), [
    ("SC", "四川"),
    ("SC", "四川省"),
    ("四川", "SC"),
    ("四川省", "SC"),
    ("SC", "SC"),
])
def test_preview_and_agent_apply_share_exact_province_name_matching(
    studio, local, source_region, correction_region,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\n"
        f"SSP3,{source_region},MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        f"CO2 emissions,{correction_region},2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is True and row["reason"] is None
    assert row["region"] == correction_region
    assert row["model"] == 10.0 and row["actual"] == 15.0

    tool = chat._tool_preview_result({"result_id": "res-1", "_basis": "corrected"})
    assert tool["rows"][0]["2020"] == 15.0
    assert tool["corrections_applied"] == 1
    hit, = tool["_correction_hits"]
    assert hit.region == source_region
    assert hit.region_level == "region"
    assert hit.original == 10.0 and hit.corrected_value == 15.0


@pytest.mark.parametrize(("name", "code"), [
    ("北京", "BJ"),
    ("北京市", "BJ"),
    ("重庆", "CQ"),
    ("重庆市", "CQ"),
    ("山西省", "SX"),
    ("陕西省", "SN"),
    ("内蒙古自治区", "NM"),
    ("广西壮族自治区", "GX"),
    ("西藏自治区", "XZ"),
    ("宁夏回族自治区", "NX"),
    ("新疆维吾尔自治区", "XJ"),
])
def test_supported_province_short_and_full_names_match_authoritative_codes(
    studio, local, name, code,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\n"
        f"SSP3,{code},MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        f"CO2 emissions,{name},2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is True and row["model"] == 10.0
    assert row["region"] == name

    patched, hits = _apply_first_cell(studio)
    assert len(hits) == 1
    assert hits[0].region == code
    assert patched[0]["value"] == 15.0


@pytest.mark.parametrize("name", ["四川市", "川", "蜀", "某未知省", "四川 省"])
def test_unknown_or_approximate_chinese_province_names_are_region_mismatch(
    studio, local, name,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\nSSP3,SC,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        f"CO2 emissions,{name},2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == "region_mismatch"
    assert row["model"] is None and row["diff_pct"] is None

    patched, hits = _apply_first_cell(studio)
    assert hits == []
    assert patched[0]["value"] == 10.0


def test_similar_province_names_use_their_own_codes_not_guesses(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\n"
        "SSP3,SX,MtC,10\n"
        "SSP3,SN,MtC,20\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        "CO2 emissions,山西,2020,15,MtC\n"
        "CO2 emissions,陕西,2020,25,MtC\n"
    )

    rows = _preview(local, correction["id"], "run-1").json()["data"]["rows"]
    assert [row["matched"] for row in rows] == [True, True]
    assert [row["model"] for row in rows] == [10.0, 20.0]

    patched, hits = _apply_first_cell(studio)
    assert {hit.region for hit in hits} == {"SX", "SN"}
    assert sorted(cell["value"] for cell in patched) == [15.0, 25.0]


def test_country_aggregate_and_international_names_stay_out_of_province_mapping(
    studio, local,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\n"
        "SSP3,中国,MtC,100\n"
        "SSP3,SC,MtC,10\n"
        "SSP3,California,MtC,7\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\n"
        "CO2 emissions,中国,2020,101,MtC\n"
        "CO2 emissions,四川省,2020,11,MtC\n"
        "CO2 emissions,California,2020,8,MtC\n"
        "CO2 emissions,全国,2020,102,MtC\n"
    )

    rows = _preview(local, correction["id"], "run-1").json()["data"]["rows"]
    assert [row["matched"] for row in rows] == [True, True, True, False]
    assert [row["model"] for row in rows[:3]] == [100.0, 10.0, 7.0]
    assert rows[3]["reason"] == "region_mismatch"

    patched, hits = _apply_first_cell(studio)
    assert {hit.region for hit in hits} == {"中国", "SC", "California"}
    assert len(hits) == 3


def test_same_province_in_region_and_province_columns_is_one_source(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,province,Units,2020\n"
        "SSP3,SC,四川省,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\nCO2 emissions,四川省,2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is True and row["model"] == 10.0
    assert row["region_level"] == "region"

    patched, hits = _apply_first_cell(studio)
    assert len(hits) == 1
    assert hits[0].region == "SC" and hits[0].region_level == "region"
    assert patched[0]["value"] == 15.0


def test_country_and_province_levels_remain_isolated_with_chinese_names(studio, local):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,province,Units,2020\n"
        "SSP3,中国,四川省,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,year,value,unit\nCO2 emissions,四川省,2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == "region_level_mismatch"

    patched, hits = _apply_first_cell(studio)
    assert hits == []
    assert patched[0]["value"] == 10.0


@pytest.mark.parametrize(("requested_level", "expected"), [
    ("province", None),
    ("region", "region_level_mismatch"),
])
def test_explicit_level_with_chinese_name_matches_only_the_same_level(
    studio, local, requested_level, expected,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,province,Units,2020\nSSP3,SC,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,region_level,year,value,unit\n"
        f"CO2 emissions,四川省,{requested_level},2020,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    patched, hits = _apply_first_cell(studio)
    if expected is None:
        assert row["matched"] is True and row["model"] == 10.0
        assert row["region_level"] == "province"
        assert len(hits) == 1 and hits[0].region_level == "province"
        assert patched[0]["value"] == 15.0
    else:
        assert row["matched"] is False and row["reason"] == expected
        assert hits == []
        assert patched[0]["value"] == 10.0


@pytest.mark.parametrize(("correction_sector", "correction_unit", "expected"), [
    ("Power", "EJ", "unit_mismatch"),
    ("Industry", "MtC", "sector_mismatch"),
])
def test_chinese_province_name_keeps_unit_and_sector_reasons(
    studio, local, correction_sector, correction_unit, expected,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,sector,Units,2020\n"
        "SSP3,AH,Power,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        f"CO2 emissions,安徽省,{correction_sector},2020,15,{correction_unit}\n"
    )

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is False
    assert row["reason"] == expected
    assert row["model"] is None

    patched, hits = _apply_first_cell(studio)
    assert hits == []
    assert patched[0]["value"] == 10.0


def test_correction_upload_accepts_same_province_in_region_and_province_columns(
    studio, local,
):
    _seed_run(studio, results=[(
        "res-1",
        "CO2 emissions\nscenario,region,Units,2020\nSSP3,SC,MtC,10\n",
    )])
    correction = _add_correction(
        "metric,region,province,year,value,unit\n"
        "CO2 emissions,SC,四川省,2020,15,MtC\n"
    )
    assert correction["rows"]

    row = _preview(local, correction["id"], "run-1").json()["data"]["rows"][0]
    assert row["matched"] is True and row["model"] == 10.0
    assert row["region"] == "SC"


def test_chinese_name_uses_same_archive_source_in_preview_and_calculation(studio, local):
    _seed_archive_run(studio, [{
        "result_id": "res-arch",
        "folder": "query-sc",
        "query_xml": _query_xml(region="SC"),
        "csv": _archive_csv(region="SC", sector="Power", unit="MtC", value=10.0),
        "created_at": "2026-01-01T00:00:00+00:00",
    }])
    correction = _add_correction(
        "metric,region,sector,year,value,unit\n"
        "CO2 emissions,四川省,Power,2021,15,MtC\n"
    )

    row = _preview(local, correction["id"], "run-arch").json()["data"]["rows"][0]
    assert row["matched"] is True and row["model"] == 10.0
    assert row["source_result_id"] == "res-arch"
    assert row["source_file"] == "results/query-sc/results.csv"
    assert row["source_query_id"].startswith("query:")

    calc = agent_metrics.calculate_metric({
        "result_id": "res-arch",
        "section": "CO2 emissions",
        "operation": "value",
        "year": 2021,
        "filters": {"scenario": "SSP3", "sector": "Power"},
        "_basis": "corrected",
    })
    assert calc["value"] == 15.0
    assert calc["original_value"] == 10.0
    assert calc["corrections_applied"] == 1
    hit, = calc["correction_hits"]
    assert hit["region"] == "SC"
    assert hit["archive_result_id"] == "res-arch"


def test_preview_with_chinese_full_name_is_read_only(studio, local):
    _seed_run(studio)
    correction = _add_correction(
        "metric,region,year,value,unit\nCO2 emissions,四川省,2020,60,MtC\n"
    )
    result_path = studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-1.csv"
    parsed_path = agent_assets.corrections_dir() / "parsed" / f"{correction['id']}.json"
    before = {
        path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_size)
        for path in (result_path, parsed_path)
    }

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["matched"] == 1

    for path, (content, mtime_ns, size) in before.items():
        stat = path.stat()
        assert path.read_bytes() == content
        assert stat.st_mtime_ns == mtime_ns
        assert stat.st_size == size
    assert not (agent_assets.agent_root() / "logs" / "corrections.log").exists()


def test_province_table_covers_31_supported_units():
    from backend.app.services import region_names

    assert len(region_names.PROVINCE_CODES) == 31
    assert region_names.province_code("四川省") == "sc"
    assert region_names.province_code("重庆市") == "cq"
    assert region_names.province_code("山西") == "sx"
    assert region_names.province_code("陕西") == "sn"
    assert region_names.province_code("新疆维吾尔自治区") == "xj"
    assert region_names.province_code("香港") is None
    assert region_names.province_code("四川市") is None


# --------------------------------------------------------------------------- errors
def test_preview_errors_are_explicit(studio, local):
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")

    missing = _preview(local, correction["id"], "missing-run")
    assert missing.status_code == 404
    assert missing.json()["code"] == "run_not_found"
    assert missing.json()["detail"] == "运行记录不存在。"

    unknown_asset = _preview(local, "missing-correction", "run-1")
    assert unknown_asset.status_code == 404
    assert unknown_asset.json()["code"] == "correction_not_found"

    no_query = local.get(f"/api/agent/corrections/{correction['id']}/preview")
    assert no_query.status_code == 422

    blank = _preview(local, correction["id"], "   ")
    assert blank.status_code == 400
    assert blank.json()["code"] == "invalid_input"

    _seed_run(studio, run_id="run-empty", results=[])
    empty = _preview(local, correction["id"], "run-empty")
    assert empty.status_code == 400
    assert empty.json()["code"] == "no_archived_results"

    _seed_run(studio, run_id="run-running", status="running")
    running = _preview(local, correction["id"], "run-running")
    assert running.status_code == 400
    assert running.json()["code"] == "results_unavailable"

    _seed_run(studio, run_id="run-missing-file")
    (studio / "profiles" / "prof-1" / "runs" / "run-missing-file" / "results" / "res-1.csv").unlink()
    missing_file = _preview(local, correction["id"], "run-missing-file")
    assert missing_file.status_code == 400
    assert missing_file.json()["code"] == "results_unavailable"


def test_preview_reports_partial_result_issues_without_hiding_matches(studio, local):
    _seed_run(studio, results=[
        ("res-1", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,50\n"),
        ("res-2", "CO2 emissions\nscenario,region,Units,2020\nSSP3,重庆,MtC,30\n"),
    ])
    (studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-2.csv").unlink()
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["matched"] == 1
    assert data["issues"] == [{
        "result_id": "res-2",
        "code": "result_unavailable",
        "detail": "结果文件缺失或无法解析。",
    }]


def test_preview_wrong_method_is_405(studio, local):
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")
    response = local.post(
        f"/api/agent/corrections/{correction['id']}/preview",
        params={"run_id": "run-1"},
    )
    assert response.status_code == 405


def test_preview_uses_the_runs_own_basex_not_the_shared_archive_index(studio, local):
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")

    # Externally stopped run: an empty BaseX directory, no *.basex files, and
    # no archived query rows.
    _seed_run(studio, run_id="run-no-basex", status="cancelled", create_db=False, results=[])
    (studio / "profiles" / "prof-1" / "runs" / "run-no-basex" / "database_basexdb").mkdir(
        parents=True, exist_ok=True,
    )

    # A run that really produced BaseX, but never archived a query.
    _seed_run(studio, run_id="run-basex-empty", results=[])

    # Stale archive registrations whose BaseX database has vanished.
    _seed_run(studio, run_id="run-stale-archive", results=[
        ("res-stale", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,50\n"),
    ])
    stale_db = studio / "profiles" / "prof-1" / "runs" / "run-stale-archive" / "database_basexdb"
    for basex_file in stale_db.glob("*.basex"):
        basex_file.unlink()

    no_basex = _preview(local, correction["id"], "run-no-basex")
    assert no_basex.status_code == 400
    assert no_basex.json()["code"] == "run_results_missing"
    assert no_basex.json()["detail"] == "结果库不存在。"

    no_query = _preview(local, correction["id"], "run-basex-empty")
    assert no_query.status_code == 400
    assert no_query.json()["code"] == "no_archived_results"

    stale = _preview(local, correction["id"], "run-stale-archive")
    assert stale.status_code == 400
    assert stale.json()["code"] == "run_results_missing"

    # The shared SQLite archive index is not evidence about this run's BaseX.
    db.db_path().unlink()
    missing_index = _preview(local, correction["id"], "run-basex-empty")
    assert missing_index.status_code == 400
    assert missing_index.json()["code"] == "no_archived_results"


def test_unreadable_archive_is_not_reported_as_never_queried(studio, local):
    _seed_run(studio, results=[
        ("res-1", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,50\n"),
        ("res-2", "CO2 emissions\nscenario,region,Units,2020\nSSP3,四川,MtC,60\n"),
    ])
    (studio / "profiles" / "prof-1" / "runs" / "run-1" / "results" / "res-2.csv").unlink()
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,55,MtC\n")

    response = _preview(local, correction["id"], "run-1")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["matched"] == 1
    assert any(issue["code"] == "result_unavailable" for issue in data["issues"])


# --------------------------------------------------------------------------- B8 guard
def test_preview_follows_the_b8_guard(studio, lan):
    _seed_run(studio)
    correction = _add_correction("metric,region,year,value,unit\nCO2 emissions,四川,2020,60,MtC\n")
    assert _preview(lan, correction["id"], "run-1").status_code == 200

    public = TestClient(api.app, base_url=f"http://{SERVER_LAN}:8765", client=("203.0.113.10", 50000))
    assert public.get(
        f"/api/agent/corrections/{correction['id']}/preview", params={"run_id": "run-1"}
    ).status_code == 403

    local = TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    assert local.get(
        f"/api/agent/corrections/{correction['id']}/preview",
        params={"run_id": "run-1"},
        headers={"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"},
    ).status_code == 403
