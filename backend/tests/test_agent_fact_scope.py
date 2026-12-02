"""Regression tests for ground-truth fact scope rendering across drafts, API, and exports."""
from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from backend.app import api, config, db
from backend.app.services import agent_metrics, agent_reports, profiles

PROFILE_ID = "fact-scope-profile"
SCENARIO = "SSP3RCP45"
REGION = "四川"
ALT_REGION = "重庆"
SECTION_CO2 = "CO2 emissions by region"
SECTION_CH4 = "CH4 emissions by region"
UNIT_CO2 = "MtC"
UNIT_CH4 = "Tg CH4"
DIAGNOSTIC_RUN = "run-fact-diagnostic"
DIAGNOSTIC_RESULT = "res-fact-diagnostic"
ACHIEVED_RUN = "run-fact-achieved"
ACHIEVED_RESULT = "res-fact-achieved"


def _seed_run(
    data: Path,
    *,
    run_id: str,
    result_id: str,
    status: str,
    statuses: tuple[int, ...],
    co2_values: tuple[float, float],
    ch4_values: tuple[float, float] = (8.0, 10.0),
) -> Path:
    run_dir = data / "profiles" / PROFILE_ID / "runs" / run_id
    csv_path = run_dir / "results" / f"{result_id}.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        header = ["scenario", "region", "Units", "2020", "2025", "2030"]
        writer.writerows([
            [SECTION_CO2],
            header,
            [SCENARIO, REGION, UNIT_CO2, co2_values[0], 33.75, co2_values[1]],
            [SCENARIO, ALT_REGION, UNIT_CO2, 29.5, 31.0, 33.0],
            ["SSP2", REGION, UNIT_CO2, 120.0, 123.0, 125.0],
            [],
            [SECTION_CH4],
            header,
            [SCENARIO, REGION, UNIT_CH4, ch4_values[0], 9.0, ch4_values[1]],
        ])

    database = run_dir / "database_basexdb"
    database.mkdir(parents=True, exist_ok=True)
    (database / "tbl.basex").touch()
    logs = run_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "target_finder_log.txt").write_text(
        "".join(f"Target finding for all years completed with status {code}\n" for code in statuses),
        encoding="utf-8",
    )
    (run_dir / "gcam.log").write_text(
        "Model run beginning.\nPeriod 1: 2020\nAll model periods solved correctly.\n",
        encoding="utf-8",
    )
    manifest = {
        "run_id": run_id,
        "profile_id": PROFILE_ID,
        "scenario_name": SCENARIO,
        "status": status,
        "db": str(database),
        "log": str(run_dir / "gcam.log"),
        "results_available": True,
        "all_periods_solved": True,
        "find_path": True,
        "inputs": {"find_path": True},
        "calculated_through": 2030,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    if statuses and statuses[-1] == 1 and status == "success":
        manifest["target_status"] = "1"
        manifest["target_outcome"] = "achieved"
    elif statuses and statuses[-1] == 0:
        manifest["target_status"] = "0"
        manifest["target_outcome"] = "not_achieved"
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with db.connect() as conn:
        conn.execute(
            "INSERT INTO runs(id, profile_id, status, db_path, created_at, meta) VALUES(?,?,?,?,?,?)",
            (run_id, PROFILE_ID, status, str(database), manifest["created_at"], json.dumps(manifest)),
        )
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows, created_at) VALUES(?,?,?,?,?,?)",
            (result_id, run_id, SECTION_CO2, str(csv_path), 4, manifest["created_at"]),
        )
    return csv_path


@pytest.fixture
def studio(tmp_path, monkeypatch):
    data = tmp_path / "studio-data"
    model_root = tmp_path / "model"
    (model_root / "exe").mkdir(parents=True)
    (model_root / "input" / "gcamdata" / "xml").mkdir(parents=True)
    (model_root / "input" / "gcamdata" / "xml" / "modeltime.xml").write_text("<scenario/>", encoding="utf-8")
    (model_root / "exe" / "configuration_china.xml").write_text(
        "<Configuration><Files><Value name='xmlInputFileName'>../input/gcamdata/xml/modeltime.xml</Value></Files>"
        "<ScenarioComponents/><Strings><Value name='scenarioName'>SSP3RCP45</Value></Strings><Ints/><Bools/></Configuration>",
        encoding="utf-8",
    )

    monkeypatch.setattr(config.PATHS, "data", data)
    monkeypatch.setattr(config.PATHS, "root", model_root)
    for directory in ("profiles", "cache", "logs"):
        monkeypatch.setattr(config.PATHS, directory, data / directory)
    config.PATHS.ensure()
    db.init_db()
    profiles.save_profile({"id": PROFILE_ID, "name": "事实范围测试"})
    _seed_run(
        data,
        run_id=DIAGNOSTIC_RUN,
        result_id=DIAGNOSTIC_RESULT,
        status="failed",
        statuses=(1, 0),
        co2_values=(62.5, 42.5),
    )
    _seed_run(
        data,
        run_id=ACHIEVED_RUN,
        result_id=ACHIEVED_RESULT,
        status="success",
        statuses=(0, 1),
        co2_values=(47.5, 38.0),
    )
    monkeypatch.setattr(config.SETTINGS, "data_dir", str(data))
    monkeypatch.setattr(config.SETTINGS, "gcam_root", str(model_root))
    monkeypatch.setattr(config.SETTINGS, "llm_base_url", "https://fact-scope.invalid/v1")
    monkeypatch.setattr(config.SETTINGS, "llm_model", "fact-scope-model")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "test-secret")

    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        yield client, data


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for frame in text.strip().split("\n\n"):
        if not frame.strip():
            continue
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def _upload_docx_template(client: TestClient, sections: list[str], *, filename: str = "tpl.docx") -> str:
    buf = io.BytesIO()
    doc = Document()
    for idx, title in enumerate(sections):
        doc.add_heading(title, level=1 if idx == 0 else 2)
    doc.add_paragraph("请展示真实筛选条件与年份。")
    doc.save(buf)
    resp = client.post(
        "/api/agent/templates",
        files={"file": (filename, buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


def test_prompt_blocker_wrong_region_synthetic_and_arbitrary_geography(studio):
    _client, _data = studio
    synthetic = {
        "value": -20.0,
        "unit": "%",
        "label": "能源排放",
        "filters": {"region": ["四川"]},
        "operation": "percent_change",
    }

    # Exact blocker from specification + arbitrary ungrounded geographies/metrics/headers
    for bad_draft in (
        "重庆的能源排放变化率为 {{E01.value}}。",
        "California energy emissions changed by {{E01.value}}.",
        "Guangdong 能源排放变化率为 {{E01.value}}。",
        "某未知市的能源排放变化率为 {{E01.value}}。",
        "四川的水电消费变化率为 {{E01.value}}。",
        "四川的二氧化碳排放变化率为 {{E01.value}}。",
        "四川的能源排放为 {{E01.value}}（校正后）。",
        "# 重庆能源排放\n变化率为 {{E01.value}}。",
        "# 目标已达成结果\n变化率为 {{E01.value}}。",
        "重庆排放显著下降。\n\n四川的能源排放变化率为 {{E01.value}}。",
    ):
        assert agent_reports._render_draft(bad_draft, {"E01": synthetic}) is None, bad_draft
        report = agent_reports.create_report(
            question="能源排放变化率？",
            draft=bad_draft,
            evidence=[synthetic],
            basis="raw",
            require_target=False,
        )
        assert report["answer_source"] == "deterministic", bad_draft
        for forbidden in ("重庆", "California", "Guangdong", "某未知市", "水电", "二氧化碳", "目标已达成", "校正后"):
            assert forbidden not in report["answer"], (bad_draft, forbidden)
        assert "四川" in report["answer"]
        assert "能源排放" in report["answer"]
        assert "-20.0 %" in report["answer"]
        assert "[E01]" in report["answer"]

    # Grounded draft & legitimate neutral prose + ordering pass with scoped labels
    ok_report = agent_reports.create_report(
        question="四川能源排放变化率？",
        draft="# 四川结果\n\n以下为核查结果：\n- 四川的能源排放变化率为 {{E01.value}}。\n\n注：详见数据来源与计算明细。",
        evidence=[synthetic],
        basis="raw",
        require_target=False,
    )
    assert ok_report["answer_source"] == "validated_draft"
    assert "地区：四川" in ok_report["answer"]
    assert "能源排放" in ok_report["answer"]
    assert "-20.0 %" in ok_report["answer"]
    assert "[E01]" in ok_report["answer"]


def test_arbitrary_non_chinese_metric_and_geography_boundary(studio):
    _client, _data = studio
    ev = {
        "value": 15.2,
        "unit": "Mt",
        "section": "steel production",
        "filters": {"region": ["Texas"], "scenario": ["PolicyA"]},
        "year": 2035,
        "operation": "value",
    }

    for bad_draft in (
        "California steel production was {{E01.value}}.",
        "Texas coal output was {{E01.value}}.",
        "Texas steel production under Baseline was {{E01.value}}.",
        "Texas steel production percent change was {{E01.value}}.",
    ):
        report = agent_reports.create_report(
            question="Steel production in Texas?",
            draft=bad_draft,
            evidence=[ev],
            basis="raw",
            require_target=False,
        )
        assert report["answer_source"] == "deterministic", bad_draft
        for forbidden in ("California", "coal", "Baseline"):
            assert forbidden not in report["answer"]
        assert "Texas" in report["answer"]
        assert "PolicyA" in report["answer"]
        assert "2035" in report["answer"]

    good = agent_reports.create_report(
        question="Steel production in Texas?",
        draft="Texas steel production under PolicyA was {{E01.value}}.",
        evidence=[ev],
        basis="raw",
        require_target=False,
    )
    assert good["answer_source"] == "validated_draft"
    assert "情景：PolicyA" in good["answer"]
    assert "地区：Texas" in good["answer"]
    assert "2035" in good["answer"]


def test_scope_only_in_operands_and_filters_diagnostic_and_non_co2(studio):
    _client, _data = studio
    operand_scoped = {
        "value": -20.0,
        "unit": "%",
        "label": "CO2 emissions",
        "operation": "percent_change",
        "operands": [
            {
                "role": "base",
                "run_id": DIAGNOSTIC_RUN,
                "region": "四川",
                "scenario": SCENARIO,
                "year": 2020,
                "value": 50.0,
                "scope": "diagnostic",
                "target_status": "not_achieved",
            },
            {
                "role": "comparison",
                "run_id": DIAGNOSTIC_RUN,
                "region": "四川",
                "scenario": SCENARIO,
                "year": 2030,
                "value": 40.0,
                "scope": "diagnostic",
                "target_status": "not_achieved",
            },
        ],
    }

    blocked = agent_reports.create_report(
        question="达标变化率？",
        draft="四川排放下降 {{E01.value}}。",
        evidence=[operand_scoped],
        basis="raw",
        require_target=True,
    )
    assert blocked["answer_source"] == "deterministic"
    assert "没有满足目标约束" in blocked["answer"]

    for misleading in (
        "正式结果：{{E01.value}}。",
        "# 官方核准结果\n变化率为 {{E01.value}}。",
        "重庆的排放变化率为 {{E01.value}}。",
    ):
        diag = agent_reports.create_report(
            question="诊断变化率？",
            draft=misleading,
            evidence=[operand_scoped],
            basis="raw",
            require_target=False,
        )
        assert diag["answer_source"] == "deterministic", misleading
        assert "仅供诊断" in diag["answer"]
        assert "地区：四川" in diag["answer"]
        assert "2020-2030" in diag["answer"]
        for forbidden in ("正式结果", "官方核准", "重庆"):
            assert forbidden not in diag["answer"]

    # Scope/year only inside filters (list values)
    filter_scoped = {
        "value": 42.5,
        "unit": UNIT_CO2,
        "label": "CO2 emissions",
        "operation": "value",
        "filters": {
            "region": ["四川"],
            "year": [2030],
            "scope": ["diagnostic"],
            "target_status": ["not_achieved"],
        },
    }
    assert agent_reports.create_report(
        question="q", draft="变化为 {{E01.value}}。", evidence=[filter_scoped], require_target=True,
    )["artifacts"][0]["title"] == agent_reports.APPENDIX_TITLE
    filter_diag = agent_reports.create_report(
        question="q", draft="正式情景为 {{E01.value}}。", evidence=[filter_scoped], require_target=False,
    )
    assert filter_diag["answer_source"] == "deterministic"
    assert "仅供诊断" in filter_diag["answer"]
    assert "2030" in filter_diag["answer"]

    # Non-CO2 metric cannot be mislabeled as CO2
    non_co2 = {
        "value": 12.0,
        "unit": "MtCO2eq",
        "label": "非二氧化碳排放",
        "filters": {"region": ["四川"]},
        "year": 2030,
        "operation": "value",
    }
    non_co2_bad = agent_reports.create_report(
        question="q",
        draft="四川二氧化碳排放为 {{E01.value}}。",
        evidence=[non_co2],
        require_target=False,
    )
    assert non_co2_bad["answer_source"] == "deterministic"
    assert "二氧化碳排放为" not in non_co2_bad["answer"]
    assert "非二氧化碳排放" in non_co2_bad["answer"]


def test_multi_fact_swaps_region_metric_years_basis_and_placeholders(studio):
    _client, _data = studio
    ev_sc_2020 = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CO2,
        "operation": "sum",
        "year": 2020,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_require_target": True,
    })
    ev_cq_2020 = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CO2,
        "operation": "sum",
        "year": 2020,
        "filters": {"scenario": SCENARIO, "region": ALT_REGION},
        "_require_target": True,
    })
    ev_sc_ch4 = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CH4,
        "operation": "sum",
        "year": 2020,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_require_target": True,
    })
    ev_sc_2030 = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CO2,
        "operation": "sum",
        "year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_require_target": True,
    })
    ev_sc_pct = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CO2,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_require_target": True,
    })

    # 1. Region swaps (comma-separated, conjunction-joined, trailing, and placeholder swaps)
    for bad_region_swap in (
        "重庆为 {{E01.value}}，四川为 {{E02.value}}。",
        "重庆为 {{E01.value}} 而四川为 {{E02.value}}。",
        "{{E01.value}} 与 {{E02.value}} 分别为重庆和四川。",
        "{{E02.region}}的排放为 {{E01.value}}。",
        "# 重庆排放\n四川排放为 {{E01.value}}。",
    ):
        rep = agent_reports.create_report(
            question="两省对比",
            draft=bad_region_swap,
            evidence=[ev_sc_2020, ev_cq_2020],
            require_target=True,
        )
        assert rep["answer_source"] == "deterministic", bad_region_swap

    good_pair = agent_reports.create_report(
        question="两省对比",
        draft="四川为 {{E01.value}}，重庆为 {{E02.value}}。",
        evidence=[ev_sc_2020, ev_cq_2020],
        require_target=True,
    )
    assert good_pair["answer_source"] == "validated_draft"

    # 2. Multi-region sum cannot omit one region when naming regions
    ev_both = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CO2,
        "operation": "sum",
        "year": 2020,
        "filters": {"scenario": SCENARIO, "region": [REGION, ALT_REGION]},
        "_require_target": True,
    })
    partial_region = agent_reports.create_report(
        question="合计？",
        draft="四川排放为 {{E01.value}}。",
        evidence=[ev_both],
        require_target=True,
    )
    assert partial_region["answer_source"] == "deterministic"
    assert "四川、重庆" in partial_region["answer"]

    # 3. Metric swap (CO2 vs CH4)
    metric_swap = agent_reports.create_report(
        question="CO2与CH4",
        draft="甲烷排放为 {{E01.value}}，二氧化碳排放为 {{E02.value}}。",
        evidence=[ev_sc_2020, ev_sc_ch4],
        require_target=True,
    )
    assert metric_swap["answer_source"] == "deterministic"

    # 4. Year-role & year-placeholder swaps
    for bad_year_swap in (
        "对比年 {{E01.value}}，基年 {{E02.value}}，变化率 {{E03.value}}。",
        "{{E02.year}}年为 {{E01.value}}，{{E01.year}}年为 {{E02.value}}。",
        "基年 {{E03.value}}，变化率 {{E01.value}}。",
    ):
        rep = agent_reports.create_report(
            question="年份变化",
            draft=bad_year_swap,
            evidence=[ev_sc_2020, ev_sc_2030, ev_sc_pct],
            require_target=True,
        )
        assert rep["answer_source"] == "deterministic", bad_year_swap

    good_years = agent_reports.create_report(
        question="年份变化",
        draft="基年 {{E01.value}}，对比年 {{E02.value}}，变化率 {{E03.value}}。",
        evidence=[ev_sc_2020, ev_sc_2030, ev_sc_pct],
        require_target=True,
    )
    assert good_years["answer_source"] == "validated_draft"

    # 5. Corrected vs original basis swaps
    corr_ev = {
        **ev_sc_pct,
        "basis": "corrected",
        "value": 20.0,
        "result": 20.0,
        "original_value": -20.0,
        "corrected_value": 20.0,
        "corrections_applied": 1,
    }
    for bad_basis in (
        "原始变化率为 {{E01.value}}，校正后为 {{E01.original_value}}。",
        "校准后变化率为 {{E01.original_value}}。",
        "原始变化率为 {{E01.corrected_value}}。",
        "原始排放上升 {{E01.original_value}}。",
    ):
        rep = agent_reports.create_report(
            question="校准结果",
            draft=bad_basis,
            evidence=[corr_ev],
            basis="corrected",
            require_target=True,
        )
        assert rep["answer_source"] == "deterministic", bad_basis

    good_basis = agent_reports.create_report(
        question="校准结果",
        draft="校准后变化率为 {{E01.value}}，原始变化率为 {{E01.original_value}}，实测校准结果 {{E01.corrected_value}}。",
        evidence=[corr_ev],
        basis="corrected",
        require_target=True,
    )
    assert good_basis["answer_source"] == "validated_draft"


def test_default_and_template_rendering_filters_years_and_no_duplicate_labels(studio):
    client, _data = studio
    ev = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION_CO2,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_require_target": True,
    })
    # Emulate chat._build_evidence_record style label that already embeds section + filter parts
    ev_with_compound_label = {**ev, "label": f"{SECTION_CO2} · {SCENARIO} · {REGION}"}

    default_rep = agent_reports.create_report(
        question="变化率？",
        draft="",
        evidence=[ev_with_compound_label],
        basis="raw",
        require_target=True,
    )
    assert default_rep["answer_source"] == "deterministic"
    bullet_lines = [line for line in default_rep["answer"].splitlines() if line.startswith("- ")]
    assert len(bullet_lines) == 1
    assert bullet_lines[0].count(SECTION_CO2) == 1
    assert bullet_lines[0].count(REGION) == 1
    assert bullet_lines[0].count(SCENARIO) == 1
    assert "2020-2030" in default_rep["answer"]
    assert "情景：SSP3RCP45" in default_rep["answer"]
    assert "地区：四川" in default_rep["answer"]

    # Template with duplicate section labels should not duplicate headings
    dup_tpl_id = _upload_docx_template(client, ["四川情景验收摘要", "四川情景验收摘要", "核对说明"], filename="dup_sec.docx")
    tpl_rep = agent_reports.create_report(
        question="按模版输出",
        draft="",
        evidence=[ev_with_compound_label],
        template_id=dup_tpl_id,
        basis="raw",
        require_target=True,
    )
    assert tpl_rep["answer"].count("四川情景验收摘要") == 1
    assert tpl_rep["answer"].count("核对说明") == 1
    assert "2020-2030" in tpl_rep["answer"]
    assert "地区：四川" in tpl_rep["answer"]

    # Misleading template heading claiming target achieved over diagnostic evidence must not be published as heading
    diag_ev = agent_metrics.calculate_metric({
        "result_id": DIAGNOSTIC_RESULT,
        "section": SECTION_CO2,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_require_target": False,
    })
    misleading_tpl_id = _upload_docx_template(client, ["目标已达成总结", "核对说明"], filename="misleading_tpl.docx")
    diag_tpl_rep = agent_reports.create_report(
        question="诊断结果",
        draft="仅供诊断参考，变化率：{{E01.value}}。",
        evidence=[diag_ev],
        template_id=misleading_tpl_id,
        basis="raw",
        require_target=False,
    )
    assert "目标已达成" not in diag_tpl_rep["answer"]
    assert "仅供诊断" in diag_tpl_rep["answer"]


def test_real_derived_cross_run_api_chat_and_exports_agree_with_visible_body(studio, monkeypatch):
    client, _data = studio
    tpl_id = _upload_docx_template(client, ["四川情景验收摘要", "核对说明"], filename="cross_run.docx")

    # Subtest A: Cross-run difference (diagnostic vs achieved) with misleading model draft
    step_a = 0

    def llm_cross_run(request: httpx.Request) -> httpx.Response:
        nonlocal step_a
        body = json.loads(request.content)
        step_a += 1
        if step_a == 1:
            return httpx.Response(200, json={"choices": [{"message": {
                "content": None,
                "tool_calls": [{
                    "id": "call-cross",
                    "type": "function",
                    "function": {
                        "name": "calculate_metric",
                        "arguments": json.dumps({
                            "result_ids": [DIAGNOSTIC_RESULT, ACHIEVED_RESULT],
                            "section": SECTION_CO2,
                            "operation": "difference",
                            "year": 2030,
                            "filters": {"scenario": SCENARIO, "region": REGION},
                        }),
                    },
                }],
            }}]})
        if body.get("stream"):
            chunk = json.dumps({"choices": [{"delta": {"content": "重庆在 2025 年正式达标，差值为 {{E01.value}}。"}}]})
            return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(llm_cross_run), **kwargs),
    )

    resp_a = client.post("/api/chat", json={
        "question": "对比两个运行在 2030 年四川的 CO2 排放差值",
        "profile_id": PROFILE_ID,
        "basis": "raw",
        "require_target": False,
        "template_id": tpl_id,
    })
    assert resp_a.status_code == 200
    done_a = dict(_parse_sse(resp_a.text))["done"]
    assert done_a["answer_source"] == "deterministic"
    assert done_a["evidence"][0]["value"] == pytest.approx(-4.5)
    for forbidden in ("重庆", "2025", "正式达标", "已达标"):
        assert forbidden not in done_a["answer"]
    for expected in (REGION, SCENARIO, "2030", DIAGNOSTIC_RUN, ACHIEVED_RUN, "仅供诊断", "-4.5 MtC", "[E01]"):
        assert expected in done_a["answer"]

    persisted_a = client.get(f"/api/agent/reports/{done_a['report_id']}").json()["data"]
    assert persisted_a["answer"] == done_a["answer"]
    expected_lines = [line for line in persisted_a["answer"].splitlines() if line.strip()]

    # Verify XLSX, DOCX, and CSV exports all match the saved snapshot's visible body
    xlsx_a = client.post("/api/agent/export", json={"report_id": done_a["report_id"], "format": "xlsx", "template_id": tpl_id})
    assert xlsx_a.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_a.content))
    xlsx_body_lines = [
        "" if row[1] is None else str(row[1])
        for row in wb["报告正文"].iter_rows(values_only=True)
        if row[0] == "正文"
    ]
    assert xlsx_body_lines == persisted_a["answer"].splitlines()

    docx_a = client.post("/api/agent/export", json={"report_id": done_a["report_id"], "format": "docx", "template_id": tpl_id})
    assert docx_a.status_code == 200
    doc = Document(io.BytesIO(docx_a.content))
    doc_text = "\n".join(p.text for p in doc.paragraphs)
    for line in expected_lines:
        clean_line = line.lstrip("#").lstrip("- ").strip()
        assert clean_line in doc_text

    csv_a = client.post("/api/agent/export", json={"report_id": done_a["report_id"], "format": "csv", "template_id": tpl_id})
    assert csv_a.status_code == 200
    with zipfile.ZipFile(io.BytesIO(csv_a.content)) as zf:
        body_csv = list(csv.reader(io.StringIO(zf.read("报告正文.csv").decode("utf-8-sig"))))
        csv_body_lines = [row[1] for row in body_csv if row and row[0] == "正文"]
        expected_csv_lines = [
            "'" + line if line.lstrip().startswith(("=", "+", "-", "@")) else line
            for line in persisted_a["answer"].splitlines()
        ]
        assert csv_body_lines == expected_csv_lines

    # Subtest B: Model selects/orders evidence (E02 before E01) with legitimate template headings & neutral prose
    step_b = 0

    def llm_ordered(request: httpx.Request) -> httpx.Response:
        nonlocal step_b
        body = json.loads(request.content)
        step_b += 1
        if step_b == 1:
            calls = [
                {
                    "id": "call-2020",
                    "type": "function",
                    "function": {
                        "name": "calculate_metric",
                        "arguments": json.dumps({
                            "result_id": ACHIEVED_RESULT,
                            "section": SECTION_CO2,
                            "operation": "sum",
                            "year": 2020,
                            "filters": {"scenario": SCENARIO, "region": REGION},
                        }),
                    },
                },
                {
                    "id": "call-pct",
                    "type": "function",
                    "function": {
                        "name": "calculate_metric",
                        "arguments": json.dumps({
                            "result_id": ACHIEVED_RESULT,
                            "section": SECTION_CO2,
                            "operation": "percent_change",
                            "base_year": 2020,
                            "comparison_year": 2030,
                            "filters": {"scenario": SCENARIO, "region": REGION},
                        }),
                    },
                },
            ]
            return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": calls}}]})
        if body.get("stream"):
            draft = (
                "# 四川情景验收摘要\n\n"
                "以下按结论顺序列出结果：\n"
                "- 整体下降 {{E02.value}}\n"
                "- 基准年为 {{E01.value}}\n\n"
                "## 核对说明\n\n"
                "详见数据来源与计算明细。"
            )
            chunk = json.dumps({"choices": [{"delta": {"content": draft}}]})
            return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(llm_ordered), **kwargs),
    )

    resp_b = client.post("/api/chat", json={
        "question": "请使用达标情景，报告四川 2030 相对 2020 CO2 排放变化率及基准年数值",
        "profile_id": PROFILE_ID,
        "basis": "raw",
        "require_target": True,
        "template_id": tpl_id,
    })
    assert resp_b.status_code == 200
    done_b = dict(_parse_sse(resp_b.text))["done"]
    assert done_b["answer_source"] == "validated_draft"
    assert done_b["answer"].index("[E02]") < done_b["answer"].index("[E01]")
    assert done_b["answer"].count("四川情景验收摘要") == 1
    assert done_b["answer"].count("核对说明") == 1

    xlsx_b = client.post("/api/agent/export", json={"report_id": done_b["report_id"], "format": "xlsx", "template_id": tpl_id})
    wb_b = load_workbook(io.BytesIO(xlsx_b.content))
    assert [
        "" if row[1] is None else str(row[1])
        for row in wb_b["报告正文"].iter_rows(values_only=True)
        if row[0] == "正文"
    ] == done_b["answer"].splitlines()


def test_input_baseline_validation_only_and_raw_corrected_boundaries(studio):
    _client, _data = studio
    input_ev = {
        "value": 42.5,
        "unit": "EJ",
        "path": "energy/sichuan_input.csv",
        "section": "Sichuan Input",
        "filters": {"region": [REGION]},
        "year": 2025,
        "operation": "value",
        "scope": "input",
        "target_status": "not_applicable",
    }
    baseline_ev = {
        "value": 120.0,
        "unit": UNIT_CO2,
        "section": SECTION_CO2,
        "filters": {"scenario": ["Baseline"], "region": [REGION]},
        "year": 2030,
        "operation": "sum",
        "scope": "baseline",
        "target_status": "not_applicable",
        "target_met": False,
    }
    validation_operand_ev = {
        "value": 10.0,
        "unit": UNIT_CO2,
        "section": SECTION_CO2,
        "filters": {"region": [REGION]},
        "year": 2030,
        "operation": "sum",
        "operands": [{"year": 2030, "value": 10.0, "scope": "validation_only"}],
    }
    raw_with_spoofed_corrected_field = {
        "value": -20.0,
        "unit": "%",
        "label": "CO2 emissions",
        "filters": {"region": [REGION]},
        "operation": "percent_change",
        "basis": "raw",
        "corrected_value": 99.9,
    }

    # Swapping input parameter vs scenario difference fails closed
    swap_rep = agent_reports.create_report(
        question="input vs baseline",
        draft="情景差值为 {{E01.value}}，输入参数为 {{E02.value}}。",
        evidence=[input_ev, baseline_ev],
        require_target=False,
    )
    assert swap_rep["answer_source"] == "deterministic"
    assert "输入参数" in swap_rep["answer"]
    assert "基准情景" in swap_rep["answer"]

    # Baseline blocked under require_target=True
    assert agent_reports.create_report(
        question="target?",
        draft="结果为 {{E01.value}}。",
        evidence=[baseline_ev],
        require_target=True,
    )["answer_source"] == "deterministic"

    # Validation-only hidden in operands must never enter eligible or body
    val_rep = agent_reports.create_report(
        question="val?",
        draft="结果为 {{E01.value}}。",
        evidence=[validation_operand_ev],
        require_target=False,
    )
    assert val_rep["answer_source"] == "deterministic"
    assert "没有可用于回答的数值证据" in val_rep["answer"]
    assert all(a["title"] != agent_reports.RESULTS_TITLE for a in val_rep["artifacts"])

    # Raw record cannot render {{E01.corrected_value}}
    raw_spoof = agent_reports.create_report(
        question="raw?",
        draft="校正值为 {{E01.corrected_value}}，结果为 {{E01.value}}。",
        evidence=[raw_with_spoofed_corrected_field],
        basis="raw",
        require_target=False,
    )
    assert raw_spoof["answer_source"] == "deterministic"
    assert "99.9" not in raw_spoof["answer"]
