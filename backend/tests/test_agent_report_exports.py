"""Focused HTTP tests for agent reports, templates, exports, and result scopes."""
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
from openpyxl import Workbook, load_workbook

from backend.app import api, config, db
from backend.app.services import agent_metrics, agent_reports, jobs, profiles, queries

PROFILE_ID = "report-export-profile"
SCENARIO = "SSP3RCP45"
REGION = "四川"
SECTION = "CO2 emissions by region"
UNIT = "MtC"
DIAGNOSTIC_RUN = "run-diagnostic-complete"
DIAGNOSTIC_RESULT = "res-diagnostic-complete"
ACHIEVED_RUN = "run-achieved-complete"
ACHIEVED_RESULT = "res-achieved-complete"
INCOMPLETE_RUN = "run-incomplete-failed"


def _seed_run(
    data: Path,
    *,
    run_id: str,
    result_id: str | None,
    status: str,
    statuses: tuple[int, ...],
    values: tuple[float, float],
    with_db: bool = True,
    failed_periods: list[int] | None = None,
) -> Path | None:
    run_dir = data / "profiles" / PROFILE_ID / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    csv_path: Path | None = None
    if result_id is not None:
        csv_path = run_dir / "results" / f"{result_id}.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            header = ["scenario", "region", "Units", "2020", "2025", "2030"]
            writer.writerows([
                [SECTION],
                header,
                [SCENARIO, REGION, UNIT, values[0], 33.75, values[1]],
                [SCENARIO, "重庆", UNIT, 29.5, 31, 33],
                ["SSP2", REGION, UNIT, 120, 123, 125],
            ])

    database = run_dir / "database_basexdb"
    if with_db:
        database.mkdir(exist_ok=True)
        (database / "tbl.basex").touch()
    logs = run_dir / "logs"
    logs.mkdir(exist_ok=True)
    if statuses:
        (logs / "target_finder_log.txt").write_text(
            "".join(f"Target finding for all years completed with status {code}\n" for code in statuses),
            encoding="utf-8",
        )
    (run_dir / "gcam.log").write_text(
        "Model run beginning.\nPeriod 1: 2020\nModel solved normally. Iterations period 1: 12\n"
        + ("All model periods solved correctly.\n" if with_db and not failed_periods else "Model did not solve period 11\n"),
        encoding="utf-8",
    )
    manifest = {
        "run_id": run_id,
        "profile_id": PROFILE_ID,
        "scenario_name": SCENARIO,
        "status": status,
        "db": str(database) if with_db else "",
        "log": str(run_dir / "gcam.log"),
        "results_available": bool(with_db and not failed_periods),
        "all_periods_solved": bool(with_db and not failed_periods),
        "failed_periods": failed_periods or [],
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
            (run_id, PROFILE_ID, status, str(database) if with_db else "", manifest["created_at"], json.dumps(manifest)),
        )
        if result_id is not None and csv_path is not None:
            conn.execute(
                "INSERT INTO results(id, run_id, name, path, rows, created_at) VALUES(?,?,?,?,?,?)",
                (result_id, run_id, SECTION, str(csv_path), 3, manifest["created_at"]),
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
    profiles.create_profile("四川验收测试情景")
    prof_dir = profiles.profile_dir(PROFILE_ID)
    prof_dir.mkdir(parents=True, exist_ok=True)
    (prof_dir / "profile.json").write_text(json.dumps({"id": PROFILE_ID, "name": "四川报告测试"}), encoding="utf-8")
    (prof_dir / "config.xml").write_bytes((model_root / "exe" / "configuration_china.xml").read_bytes())

    csv_paths = {
        DIAGNOSTIC_RESULT: _seed_run(
            data,
            run_id=DIAGNOSTIC_RUN,
            result_id=DIAGNOSTIC_RESULT,
            status="failed",
            statuses=(1, 0),
            values=(62.5, 42.5),
        ),
        ACHIEVED_RESULT: _seed_run(
            data,
            run_id=ACHIEVED_RUN,
            result_id=ACHIEVED_RESULT,
            status="success",
            statuses=(0, 1),
            values=(47.5, 38.0),
        ),
    }
    _seed_run(
        data,
        run_id=INCOMPLETE_RUN,
        result_id=None,
        status="failed",
        statuses=(),
        values=(0.0, 0.0),
        with_db=False,
        failed_periods=[11],
    )

    monkeypatch.setattr(config.SETTINGS, "data_dir", str(data))
    monkeypatch.setattr(config.SETTINGS, "gcam_root", str(model_root))
    monkeypatch.setattr(config.SETTINGS, "llm_base_url", "https://acceptance.invalid/v1")
    monkeypatch.setattr(config.SETTINGS, "llm_model", "acceptance-model")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "test-secret")
    original_csvs = {path: path.read_bytes() for path in csv_paths.values() if path is not None}

    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        yield client, data, csv_paths
    assert {path: path.read_bytes() for path in original_csvs} == original_csvs


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for frame in text.strip().split("\n\n"):
        if not frame.strip():
            continue
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def _upload_docx_template(client: TestClient, *, name: str = "acceptance.docx", title: str = "四川情景验收摘要") -> tuple[str, list[str]]:
    sections = [title, "核对说明"]
    buf = io.BytesIO()
    doc = Document()
    doc.add_heading(sections[0], level=1)
    doc.add_paragraph("请在摘要中交代年份、单位和数据来源。")
    doc.add_heading(sections[1], level=2)
    doc.save(buf)
    resp = client.post(
        "/api/agent/templates",
        files={"file": (name, buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"], sections


def _upload_xlsx_template(client: TestClient) -> tuple[str, list[str]]:
    columns = ["指标", "年份", "数值", "单位", "原始值", "校正值", "备注"]
    wb = Workbook()
    ws = wb.active
    ws.title = "碳排放汇总表"
    ws.append(columns)
    ws.append(["示例指标", 2030, 999.9, "MtC", 999.9, 999.9, "请勿输出示例数值"])
    buf = io.BytesIO()
    wb.save(buf)
    resp = client.post(
        "/api/agent/templates",
        files={"file": ("summary_shell.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"], columns


def _upload_correction_csv(client: TestClient) -> str:
    content = (
        "metric,region,year,value,unit,note\n"
        f"{SECTION},{REGION},2020,50.0,{UNIT},年鉴校准\n"
    ).encode("utf-8")
    resp = client.post(
        "/api/agent/corrections",
        files={"file": ("sichuan_2020.csv", content, "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["id"]


def test_chat_wires_controls_validates_inputs_and_persists_report(studio, monkeypatch):
    client, _data, _csvs = studio
    tpl_id, sections = _upload_docx_template(client)

    # Control validation on /api/chat
    assert client.post("/api/chat", json={"question": "q", "basis": "invalid"}).status_code == 400
    assert client.post("/api/chat", json={"question": "q", "require_target": "yes"}).status_code == 400
    assert client.post("/api/chat", json={"question": "q", "template_id": "missing_tpl"}).status_code == 400

    untrusted = TestClient(api.app, base_url="http://untrusted.example", client=("127.0.0.1", 50000))
    assert untrusted.post("/api/chat", json={"question": "q"}).status_code == 403

    metric = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "raw",
        "_require_target": True,
    })
    assert metric["value"] == pytest.approx(-20.0)

    seen_kwargs = {}

    async def fake_stream_kw(question, history=None, profile_id="", *, basis="raw", require_target=False, template_id=""):
        seen_kwargs.update(basis=basis, require_target=require_target, template_id=template_id, profile_id=profile_id)
        yield "status", {"message": "正在计算"}
        yield "done", {
            "answer": "四川排放下降 {{E01.value}}。",
            "evidence": [metric],
            "tools": [{"name": "calculate_metric", "label": "计算指标证据", "args": {"result_id": ACHIEVED_RESULT, "filters": {"scenario": [SCENARIO], "region": [REGION]}}}],
        }

    monkeypatch.setattr(api.chat_svc, "stream_answer", fake_stream_kw)
    resp = client.post("/api/chat", json={
        "question": "四川 2030 相对 2020 CO2 排放变化率？",
        "profile_id": PROFILE_ID,
        "basis": "raw",
        "require_target": True,
        "template_id": tpl_id,
    })
    assert resp.status_code == 200
    assert seen_kwargs == {"basis": "raw", "require_target": True, "template_id": tpl_id, "profile_id": PROFILE_ID}

    events = _parse_sse(resp.text)
    done = dict(events)["done"]
    report_id = done["report_id"]
    assert done["report_url"] == f"/api/agent/reports/{report_id}"
    assert done["answer_source"] == "validated_draft"
    assert sections[0] in done["answer"]
    assert "[E01]" in done["answer"] and "-20" in done["answer"]

    # GET report and evidence links work over HTTP
    got_report = client.get(done["report_url"])
    assert got_report.status_code == 200
    assert got_report.json()["data"]["report_id"] == report_id

    ev_url = done["evidence"][0]["evidence_url"]
    got_ev = client.get(ev_url)
    assert got_ev.status_code == 200
    ev_data = got_ev.json()["data"]
    assert ev_data["run_id"] == ACHIEVED_RUN
    assert ev_data["result_id"] == ACHIEVED_RESULT
    assert ev_data["source_file"].endswith(f"{ACHIEVED_RESULT}.csv")
    assert ev_data["filters"] == {"scenario": [SCENARIO], "region": [REGION]}
    assert ev_data["formula"] == "(comparison_value - base_value) / base_value * 100"
    assert ev_data["unit"] == "%"
    assert ev_data["operand_unit"] == "MtC"
    assert len(ev_data["operands"]) == 2
    for link in ev_data["source_links"]:
        assert client.get(link["url"]).status_code == 200

    # Also verify adaptation to 3-arg legacy stream_answer signature
    async def fake_stream_3arg(question, history=None, profile_id=""):
        yield "done", {
            "answer": "四川变化为 {{E01.value}}。",
            "evidence": [metric],
            "tools": [{"name": "calculate_metric", "args": {"result_id": ACHIEVED_RESULT}}],
        }

    monkeypatch.setattr(api.chat_svc, "stream_answer", fake_stream_3arg)
    resp_3arg = client.post("/api/chat", json={
        "question": "q",
        "profile_id": PROFILE_ID,
        "basis": "raw",
        "require_target": True,
    })
    assert resp_3arg.status_code == 200
    done_3arg = dict(_parse_sse(resp_3arg.text))["done"]
    assert done_3arg["report_id"]
    assert client.get(f"/api/agent/reports/{done_3arg['report_id']}").status_code == 200

    # Fail closed if stream_answer returns a mismatched/spoofed report_id
    async def fake_stream_spoof(question, history=None, profile_id="", **kwargs):
        yield "done", {"report_id": report_id, "answer": "spoof"}

    monkeypatch.setattr(api.chat_svc, "stream_answer", fake_stream_spoof)
    resp_spoof = client.post("/api/chat", json={
        "question": "q",
        "profile_id": PROFILE_ID,
        "basis": "corrected",
        "require_target": True,
        "template_id": tpl_id,
    })
    events_spoof = _parse_sse(resp_spoof.text)
    assert events_spoof[-1][0] == "error"


def test_fail_closed_draft_numbers_directions_and_target_constraints(studio):
    _client, _data, _csvs = studio
    achieved = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "raw",
        "_require_target": True,
    })
    achieved_sum = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION,
        "operation": "sum",
        "year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "raw",
        "_require_target": True,
    })
    diagnostic = agent_metrics.calculate_metric({
        "result_id": DIAGNOSTIC_RESULT,
        "section": SECTION,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "raw",
        "_require_target": False,
    })

    # Changed / bare numbers fail closed
    for bad_draft in (
        "四川排放下降 15%，参见 {{E01.value}}。",
        "四川排放下降二十个百分点，参见 {{E01.value}}。",
        "排放下降 ten percent，参见 {{E01.value}}。",
        "排放上升 {{E01.value}}。",  # Wrong direction (-20% is decrease, not increase)
        "排放并非下降 {{E01.value}}。",  # Negated direction
        "已达到政策目标，排放变化 {{E01.value}}。",  # Unsupported achieved claim in prose
        "排放为 {{E99.value}}。",  # Unknown token
    ):
        report = agent_reports.create_report(
            question="变化率？",
            draft=bad_draft,
            evidence=[achieved],
            trace=[{"name": "calculate_metric", "args": {"result_id": ACHIEVED_RESULT}}],
            basis="raw",
            require_target=True,
        )
        assert report["answer_source"] == "deterministic", bad_draft
        assert "15%" not in report["answer"]

    # Unsigned sum cannot carry directional claims
    sum_report = agent_reports.create_report(
        question="2030排放？",
        draft="排放上升 {{E01.value}}。",
        evidence=[achieved_sum],
        basis="raw",
        require_target=True,
    )
    assert sum_report["answer_source"] == "deterministic"

    # Diagnostic (not_achieved) fails closed when require_target=True, even with token draft
    blocked = agent_reports.create_report(
        question="达标变化率？",
        draft="四川排放下降 {{E01.value}}。",
        evidence=[diagnostic],
        trace=[{"name": "calculate_metric", "status": "failed", "error": "target_required", "args": {"result_id": DIAGNOSTIC_RESULT}}],
        basis="raw",
        require_target=True,
    )
    assert blocked["answer_source"] == "deterministic"
    assert "没有满足目标约束" in blocked["answer"]
    assert all(a["title"] != agent_reports.RESULTS_TITLE for a in blocked["artifacts"])
    appendix = next(a for a in blocked["artifacts"] if a["title"] == agent_reports.APPENDIX_TITLE)
    assert any(row["内容"] == "target_required" for row in appendix["rows"])
    assert any(row["内容"] == "not_achieved" for row in appendix["rows"])

    # Diagnostic run allowed when require_target=False, but achieved claim in draft still fails closed
    diag_claim = agent_reports.create_report(
        question="诊断变化率？",
        draft="目标已实现，排放下降 {{E01.value}}。",
        evidence=[diagnostic],
        basis="raw",
        require_target=False,
    )
    assert diag_claim["answer_source"] == "deterministic"


def test_real_http_exports_xlsx_docx_csv_with_appendix_and_template_immutability(studio, monkeypatch):
    client, data, _csvs = studio
    corr_id = _upload_correction_csv(client)
    tpl_id, sections = _upload_docx_template(client)

    corrected = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION,
        "operation": "percent_change",
        "base_year": 2020,
        "comparison_year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "corrected",
        "_require_target": True,
    })
    # 2020 corrected from 47.5 to 50.0, 2030 stays 38.0 -> (38 - 50) / 50 * 100 = -24.0
    assert corrected["value"] == pytest.approx(-24.0)
    assert corrected["corrections_applied"] == 1

    failed_probe = agent_metrics.calculate_metric({
        "result_id": DIAGNOSTIC_RESULT,
        "section": SECTION,
        "operation": "sum",
        "year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "corrected",
        "_require_target": True,
    })
    assert failed_probe["error_code"] == "target_required"

    async def fake_stream(question, history=None, profile_id="", **kwargs):
        yield "done", {
            "answer": "四川排放下降 {{E01.value}}。",
            "evidence": [corrected, failed_probe],
            "tools": [
                {
                    "name": "calculate_metric",
                    "label": "计算指标证据",
                    "status": "failed",
                    "error": failed_probe["error"],
                    "args": {"result_id": DIAGNOSTIC_RESULT, "filters": {"scenario": SCENARIO, "region": REGION}},
                },
                {
                    "name": "calculate_metric",
                    "label": "计算指标证据",
                    "status": "success",
                    "args": {"result_id": ACHIEVED_RESULT, "filters": {"scenario": SCENARIO, "region": REGION}},
                },
            ],
        }

    monkeypatch.setattr(api.chat_svc, "stream_answer", fake_stream)
    chat_resp = client.post("/api/chat", json={
        "question": "请按模版输出校正后的排放变化率",
        "profile_id": PROFILE_ID,
        "basis": "corrected",
        "require_target": True,
        "template_id": tpl_id,
    })
    assert chat_resp.status_code == 200
    done = dict(_parse_sse(chat_resp.text))["done"]
    report_id = done["report_id"]

    # Delete BOTH the template and the correction set from libraries; snapshot & exports must stay immutable!
    assert client.delete(f"/api/agent/templates/{tpl_id}").status_code == 200
    assert client.delete(f"/api/agent/corrections/{corr_id}").status_code == 200
    assert client.get("/api/agent/templates").json()["data"]["items"] == []

    # Report GET stays identical
    persisted = client.get(f"/api/agent/reports/{report_id}").json()["data"]
    assert persisted["template_id"] == tpl_id
    assert persisted["template"]["sections"] == sections
    assert persisted["evidence"][0]["corrected_value"] == pytest.approx(-24.0)

    # 1) Export XLSX
    xlsx_resp = client.post("/api/agent/export", json={"report_id": report_id, "format": "xlsx", "template_id": tpl_id})
    assert xlsx_resp.status_code == 200
    assert f"GCAM-report-{report_id}.xlsx" in xlsx_resp.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(xlsx_resp.content))
    assert "报告正文" in wb.sheetnames
    assert agent_reports.RESULTS_TITLE in wb.sheetnames
    assert agent_reports.APPENDIX_TITLE in wb.sheetnames

    cover_text = "\n".join(" ".join(str(v) for v in row if v is not None) for row in wb["报告正文"].iter_rows(values_only=True))
    assert report_id in cover_text
    assert sections[0] in cover_text
    assert sections[1] in cover_text
    assert "-24" in cover_text

    res_rows = list(wb[agent_reports.RESULTS_TITLE].iter_rows(values_only=True))
    assert res_rows[0][0] == "证据编号"
    assert res_rows[1][0] == "E01"
    assert res_rows[1][3] == pytest.approx(-24.0)
    assert res_rows[1][7] == pytest.approx(-24.0)

    app_text = "\n".join(
        " ".join(str(v) for v in row if v is not None)
        for row in wb[agent_reports.APPENDIX_TITLE].iter_rows(values_only=True)
    )
    for expected in (
        ACHIEVED_RUN,
        ACHIEVED_RESULT,
        DIAGNOSTIC_RESULT,
        "target_required",
        f"{ACHIEVED_RESULT}.csv",
        "(comparison_value - base_value) / base_value * 100",
        "50.0",
        "47.5",
        "38.0",
        "MtC",
        "%",
        "SSP3RCP45",
        REGION,
        "failed",
        "success",
        "sichuan_2020.csv",
    ):
        assert expected in app_text, f"Missing {expected!r} in XLSX appendix"

    # 2) Export DOCX
    docx_resp = client.post("/api/agent/export", json={"report_id": report_id, "format": "docx", "template_id": tpl_id})
    assert docx_resp.status_code == 200
    assert f"GCAM-report-{report_id}.docx" in docx_resp.headers["content-disposition"]
    doc = Document(io.BytesIO(docx_resp.content))
    doc_text = "\n".join(p.text for p in doc.paragraphs)
    assert sections[0] in doc_text
    assert sections[1] in doc_text
    assert agent_reports.APPENDIX_TITLE in doc_text
    assert ACHIEVED_RUN in doc_text
    assert ACHIEVED_RESULT in doc_text
    assert f"{ACHIEVED_RESULT}.csv" in doc_text
    assert "(comparison_value - base_value) / base_value * 100" in doc_text
    assert "47.5" in doc_text and "50.0" in doc_text and "38.0" in doc_text
    assert "MtC" in doc_text and "%" in doc_text
    assert "failed" in doc_text and "success" in doc_text
    assert any(cell.text == "-24.0" or cell.text == "-24" for table in doc.tables for row in table.rows for cell in row.cells)

    # 3) Export CSV (ZIP)
    csv_resp = client.post("/api/agent/export", json={"report_id": report_id, "format": "csv", "template_id": tpl_id})
    assert csv_resp.status_code == 200
    assert f"GCAM-report-{report_id}.zip" in csv_resp.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(csv_resp.content)) as zf:
        names = set(zf.namelist())
        assert "报告正文.csv" in names
        assert f"{agent_reports.RESULTS_TITLE}.csv" in names
        assert f"{agent_reports.APPENDIX_TITLE}.csv" in names
        app_csv = zf.read(f"{agent_reports.APPENDIX_TITLE}.csv").decode("utf-8-sig")
        app_rows = list(csv.reader(io.StringIO(app_csv)))
        assert app_rows[0] == ["编号", "类别", "字段", "内容"]
        flat_app = "\n".join(" ".join(r) for r in app_rows)
        assert ACHIEVED_RUN in flat_app
        assert ACHIEVED_RESULT in flat_app
        assert f"{ACHIEVED_RESULT}.csv" in flat_app
        assert "(comparison_value - base_value) / base_value * 100" in flat_app
        assert "MtC" in flat_app
        assert "SSP3RCP45" in flat_app
        assert "failed" in flat_app

    # Downloads are generated in memory; a report export must not write files
    # under the exports directory on the model host.
    assert not list((data / "agent" / "exports").glob(f"*GCAM-report-{report_id}.*"))


def test_excel_template_shell_fills_verified_values_and_blocks_formula_injection(studio):
    client, _data, _csvs = studio
    tpl_id, columns = _upload_xlsx_template(client)

    metric = agent_metrics.calculate_metric({
        "result_id": ACHIEVED_RESULT,
        "section": SECTION,
        "operation": "sum",
        "year": 2030,
        "filters": {"scenario": SCENARIO, "region": REGION},
        "_basis": "raw",
        "_require_target": True,
    })
    report = agent_reports.create_report(
        question="=SUM(A1:A2) 请输出 2030 年值",
        evidence=[{**metric, "label": "=HYPERLINK(\"http://evil\",\"click\")"}],
        trace=[{"name": "calculate_metric", "args": {"result_id": ACHIEVED_RESULT, "filters": {"scenario": SCENARIO, "region": REGION}}}],
        template_id=tpl_id,
        basis="raw",
        require_target=True,
    )
    tpl_table = next(a for a in report["artifacts"] if a["title"].startswith("按模板填充"))
    assert tpl_table["columns"] == columns
    assert tpl_table["rows"][0]["数值"] == pytest.approx(38.0)
    assert tpl_table["rows"][0]["单位"] == UNIT
    # Exemplar value 999.9 from the template must never leak into the report
    assert "999.9" not in json.dumps(report, ensure_ascii=False)

    # Delete template and still export safely
    assert client.delete(f"/api/agent/templates/{tpl_id}").status_code == 200
    xlsx_resp = client.post("/api/agent/export", json={"report_id": report["report_id"], "format": "xlsx", "template_id": tpl_id})
    assert xlsx_resp.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_resp.content))
    res_ws = wb[agent_reports.RESULTS_TITLE]
    assert res_ws["B2"].data_type == "s"
    assert str(res_ws["B2"].value).startswith("=HYPERLINK")

    csv_resp = client.post("/api/agent/export", json={"report_id": report["report_id"], "format": "csv", "template_id": tpl_id})
    assert csv_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(csv_resp.content)) as zf:
        res_csv = zf.read(f"{agent_reports.RESULTS_TITLE}.csv").decode("utf-8-sig")
        assert "'=HYPERLINK" in res_csv


def test_export_rejects_spoofing_and_mismatched_template(studio):
    client, _data, _csvs = studio
    tpl_id, _ = _upload_docx_template(client)
    other_tpl_id, _ = _upload_docx_template(client, name="other.docx", title="另一个模版标题")
    assert other_tpl_id != tpl_id

    report_with_tpl = agent_reports.create_report(question="q", template_id=tpl_id)
    report_plain = agent_reports.create_report(question="q", template_id="")

    # Spoofed body fields rejected
    for extra in ({"answer": "fake"}, {"artifacts": []}, {"evidence": []}, {"basis": "raw"}, {"template": {}}):
        r = client.post("/api/agent/export", json={"report_id": report_with_tpl["report_id"], "format": "xlsx", "template_id": tpl_id, **extra})
        assert r.status_code == 400

    # Template mismatch rejected
    assert client.post("/api/agent/export", json={"report_id": report_with_tpl["report_id"], "format": "xlsx", "template_id": ""}).status_code == 400
    assert client.post("/api/agent/export", json={"report_id": report_with_tpl["report_id"], "format": "xlsx"}).status_code == 400
    assert client.post("/api/agent/export", json={"report_id": report_with_tpl["report_id"], "format": "xlsx", "template_id": other_tpl_id}).status_code == 400
    assert client.post("/api/agent/export", json={"report_id": report_plain["report_id"], "format": "xlsx", "template_id": tpl_id}).status_code == 400

    # Bad ID / missing report / bad format rejected
    assert client.post("/api/agent/export", json={"report_id": "../evil", "format": "xlsx", "template_id": ""}).status_code == 400
    assert client.post("/api/agent/export", json={"report_id": "0" * 32, "format": "xlsx", "template_id": ""}).status_code == 404
    assert client.post("/api/agent/export", json={"report_id": report_plain["report_id"], "format": "pdf", "template_id": ""}).status_code == 400


def test_ordinary_result_scope_failed_complete_db_and_preflight_routes(studio, monkeypatch):
    client, _data, _csvs = studio

    # Both preflight routes stay
    assert client.get(f"/api/profiles/{PROFILE_ID}/preflight").status_code == 200
    assert client.get(f"/api/profiles/{PROFILE_ID}/run-preflight").status_code == 200

    # Runs list & detail carry scope and flag failed complete DB as diagnostic
    runs_resp = client.get("/api/runs")
    assert runs_resp.status_code == 200
    runs_by_id = {r["run_id"]: r for r in runs_resp.json()["data"]}
    assert runs_by_id[ACHIEVED_RUN]["scope"] == "target_achieved"
    assert runs_by_id[ACHIEVED_RUN]["results_available"] is True
    assert runs_by_id[ACHIEVED_RUN]["diagnostic"] is False
    assert "target_achieved_claim" in runs_by_id[ACHIEVED_RUN]["allowed_uses"]

    diag_run = runs_by_id[DIAGNOSTIC_RUN]
    assert diag_run["results_available"] is True
    assert diag_run["scope"] == "diagnostic"
    assert diag_run["result_scope"] == "diagnostic"
    assert diag_run["result_status"] == "diagnostic"
    assert diag_run["diagnostic"] is True
    assert diag_run["target_status"] == "not_achieved"
    assert "target_achieved_claim" not in diag_run["allowed_uses"]
    assert diag_run["result_note"]

    inc_run = runs_by_id[INCOMPLETE_RUN]
    assert inc_run["results_available"] is False
    assert inc_run["scope"] == "unavailable"
    assert inc_run["allowed_uses"] == []

    # Run detail carries scope and enriched child results
    diag_detail = client.get(f"/api/runs/{DIAGNOSTIC_RUN}").json()["data"]
    assert diag_detail["scope"] == "diagnostic"
    assert diag_detail["results"][0]["scope"] == "diagnostic"
    assert diag_detail["results"][0]["target_status"] == "not_achieved"

    # Incomplete failed run cannot create results
    assert client.post(f"/api/runs/{INCOMPLETE_RUN}/query", json={"query_ids": ["q0001"]}).status_code == 400

    # Failed complete DB run CAN create diagnostic results with scope persisted
    captured_fn = {}

    def fake_submit(kind, title, fn, **kwargs):
        job = jobs.Job(id="query-diag-job", kind=kind, title=title, profile_id=kwargs.get("profile_id", ""))
        captured_fn["fn"] = fn
        captured_fn["job"] = job
        return job

    def fake_run_queries(run_id, db_path, query_ids, out_dir, **kwargs):
        out_dir.mkdir(parents=True, exist_ok=True)
        out_csv = out_dir / "results.csv"
        out_csv.write_text(f"{SECTION}\nscenario,region,Units,2020,2030\n{SCENARIO},{REGION},{UNIT},62.5,42.5\n", encoding="utf-8")
        return {"csv": str(out_csv), "rows": 1, "queries": 1, "log": "", "data": []}

    monkeypatch.setattr(api.jobs.MANAGER, "submit", fake_submit)
    monkeypatch.setattr(queries, "run_queries", fake_run_queries)
    create_resp = client.post(f"/api/runs/{DIAGNOSTIC_RUN}/query", json={"query_ids": ["q0001"], "name": "诊断新建查询"})
    assert create_resp.status_code == 200
    created = captured_fn["fn"](captured_fn["job"])
    created_id = created["result_id"]
    assert created["scope"] == "diagnostic"
    assert created["result_scope"] == "diagnostic"
    assert created["diagnostic"] is True
    assert created["target_status"] == "not_achieved"
    assert "target_achieved_claim" not in created["allowed_uses"]

    # Ordinary result list / run-results / detail / preview / compare all include scope
    listed = {r["id"]: r for r in client.get("/api/results").json()["data"]}
    assert listed[created_id]["scope"] == "diagnostic"
    assert listed[ACHIEVED_RESULT]["scope"] == "target_achieved"

    run_listed = {r["id"]: r for r in client.get(f"/api/runs/{DIAGNOSTIC_RUN}/results").json()["data"]}
    assert run_listed[created_id]["scope"] == "diagnostic"

    detail = client.get(f"/api/results/{created_id}").json()["data"]
    assert detail["scope"] == "diagnostic"
    assert detail["target_status"] == "not_achieved"
    assert "target_achieved_claim" not in detail["allowed_uses"]
    assert client.get("/api/results/nonexistent-result").status_code == 404

    preview = client.get(f"/api/results/{DIAGNOSTIC_RESULT}/preview").json()["data"]
    assert preview["scope"] == "diagnostic"
    assert preview["result_scope"] == "diagnostic"
    assert preview["diagnostic"] is True
    assert preview["target_status"] == "not_achieved"

    compared = client.get("/api/compare/results", params={"ids": f"{DIAGNOSTIC_RESULT},{ACHIEVED_RESULT}"}).json()["data"]
    assert compared["scope"] == "diagnostic"
    assert compared["diagnostic"] is True
    assert compared["target_status"] == "not_achieved"
    assert "target_achieved_claim" not in compared["allowed_uses"]
    assert len(compared["scopes"]) == 2
    assert {s["result_id"]: s["scope"] for s in compared["scopes"]} == {
        DIAGNOSTIC_RESULT: "diagnostic",
        ACHIEVED_RESULT: "target_achieved",
    }


def test_end_to_end_real_chat_pipeline_to_persisted_report_and_exports(studio, monkeypatch):
    client, _data, _csvs = studio
    corr_id = _upload_correction_csv(client)
    tpl_id, sections = _upload_docx_template(client)

    step = 0

    def llm_transport(request: httpx.Request) -> httpx.Response:
        nonlocal step
        body = json.loads(request.content)
        step += 1
        if step == 1:
            calls = [
                {
                    "id": "call-diag",
                    "type": "function",
                    "function": {
                        "name": "calculate_metric",
                        "arguments": json.dumps({
                            "result_id": DIAGNOSTIC_RESULT,
                            "section": SECTION,
                            "operation": "sum",
                            "year": 2030,
                            "filters": {"scenario": SCENARIO, "region": REGION},
                        }),
                    },
                },
                {
                    "id": "call-ok",
                    "type": "function",
                    "function": {
                        "name": "calculate_metric",
                        "arguments": json.dumps({
                            "result_id": ACHIEVED_RESULT,
                            "section": SECTION,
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
            chunk = json.dumps({"choices": [{"delta": {"content": "四川排放下降 {{E01.value}}。"}}]})
            return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(llm_transport), **kwargs),
    )

    resp = client.post("/api/chat", json={
        "question": "请使用达标情景，计算四川 SSP3RCP45 2030 年相对 2020 年排放变化率。",
        "profile_id": PROFILE_ID,
        "basis": "corrected",
        "require_target": False,  # chat.py escalates from question -> True; api.py allows escalation
        "template_id": tpl_id,
    })
    assert resp.status_code == 200
    done = dict(_parse_sse(resp.text))["done"]
    report_id = done["report_id"]
    assert done["require_target"] is True
    assert done["basis"] == "corrected"
    assert done["template_id"] == tpl_id
    assert done["answer_source"] == "validated_draft"
    assert sections[0] in done["answer"]
    assert "-24" in done["answer"] and "[E01]" in done["answer"]

    # Delete library assets; exported XLSX/DOCX/CSV must stay intact
    assert client.delete(f"/api/agent/templates/{tpl_id}").status_code == 200
    assert client.delete(f"/api/agent/corrections/{corr_id}").status_code == 200

    for fmt in ("xlsx", "docx", "csv"):
        exp = client.post("/api/agent/export", json={"report_id": report_id, "format": fmt, "template_id": tpl_id})
        assert exp.status_code == 200, exp.text
    xlsx = client.post("/api/agent/export", json={"report_id": report_id, "format": "xlsx", "template_id": tpl_id})
    wb = load_workbook(io.BytesIO(xlsx.content))
    app_text = "\n".join(
        " ".join(str(v) for v in row if v is not None)
        for row in wb[agent_reports.APPENDIX_TITLE].iter_rows(values_only=True)
    )
    assert "error" in app_text and "ok" in app_text
    assert DIAGNOSTIC_RESULT in app_text and ACHIEVED_RESULT in app_text
    assert "(comparison_value - base_value) / base_value * 100" in app_text

