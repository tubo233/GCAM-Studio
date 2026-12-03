"""Acceptance coverage for the agent's result-to-report workflow."""
from __future__ import annotations

import csv
import io
import json
import zipfile

import httpx
import openpyxl
import pytest
from docx import Document
from fastapi.testclient import TestClient

from backend.app import api, config, db
from backend.app.services import agent_reports


PROFILE_ID = "acceptance-sichuan"
SCENARIO = "SSP3RCP45"
REGION = "四川"
SECTION = "CO2 emissions by region"
UNIT = "MtC"
DIAGNOSTIC_RUN = "sichuan-diagnostic"
DIAGNOSTIC_RESULT = "diagnostic-emissions"
ACHIEVED_RUN = "sichuan-target-achieved"
ACHIEVED_RESULT = "achieved-emissions"
PROVIDER_URL = "https://acceptance.invalid/v1"
TARGET_QUESTION = "请使用达标情景，报告四川 SSP3RCP45 2030 年相对 2020 年的 CO2 排放变化率。"
_ORIG_ASYNC_CLIENT = httpx.AsyncClient


def _seed_run(
    data,
    *,
    run_id,
    result_id,
    status,
    statuses,
    values,
    find_path=True,
    gcam_log=None,
    target_outcome=None,
):
    run_dir = data / "profiles" / PROFILE_ID / "runs" / run_id
    csv_path = run_dir / "results" / f"{result_id}.csv"
    csv_path.parent.mkdir(parents=True)
    with csv_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        header = ["scenario", "region", "Units", "2020", "2025", "2030"]
        writer.writerows([
            [SECTION],
            header,
            [SCENARIO, REGION, UNIT, values[0], 33.75, values[1]],
            [SCENARIO, "重庆", UNIT, 29.5, 31, 33],
            ["SSP2", REGION, UNIT, 120, 123, 125],
            [],
            ["CH4 emissions by region"],
            header,
            [SCENARIO, REGION, "Tg CH4", 8, 9, 10],
        ])

    # The existing results export can be usable even though target finding failed.
    database = run_dir / "database_basexdb"
    database.mkdir()
    (database / "tbl.basex").touch()
    logs = run_dir / "logs"
    logs.mkdir()
    (logs / "target_finder_log.txt").write_text(
        "".join(f"Target finding for all years completed with status {code}\n" for code in statuses),
        encoding="utf-8",
    )
    if gcam_log is not None:
        (run_dir / "gcam.log").write_text(gcam_log, encoding="utf-8")
    manifest = {
        "run_id": run_id,
        "profile_id": PROFILE_ID,
        "scenario_name": SCENARIO,
        "status": status,
        "db": str(database),
        "results_available": True,
        "all_periods_solved": True,
        "find_path": find_path,
        "inputs": {"find_path": find_path},
        "calculated_through": 2030,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    if target_outcome is not None:
        manifest["target_outcome"] = target_outcome
    if gcam_log is not None:
        manifest["log"] = str(run_dir / "gcam.log")
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO runs(id, profile_id, status, db_path, created_at, meta) VALUES(?,?,?,?,?,?)",
            (run_id, PROFILE_ID, status, str(database), manifest["created_at"], json.dumps(manifest)),
        )
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows, created_at) VALUES(?,?,?,?,?,?)",
            (result_id, run_id, SECTION, str(csv_path), 4, manifest["created_at"]),
        )
    return csv_path


@pytest.fixture
def studio(tmp_path, monkeypatch):
    from backend.app.services import profiles

    data = tmp_path / "studio-data"
    monkeypatch.setattr(config.PATHS, "data", data)
    monkeypatch.setattr(config.PATHS, "root", tmp_path / "model")
    for directory in ("profiles", "cache", "logs"):
        monkeypatch.setattr(config.PATHS, directory, data / directory)
    config.PATHS.ensure()
    db.init_db()
    profiles.save_profile({"id": PROFILE_ID, "name": "四川 SSP3RCP45 acceptance"})
    csv_paths = {
        DIAGNOSTIC_RESULT: _seed_run(
            data, run_id=DIAGNOSTIC_RUN, result_id=DIAGNOSTIC_RESULT,
            status="failed", statuses=(1, 0), values=(62.5, 42.5),
            target_outcome="not_achieved",
            gcam_log="All model periods solved correctly.\n",
        ),
        ACHIEVED_RESULT: _seed_run(
            data, run_id=ACHIEVED_RUN, result_id=ACHIEVED_RESULT,
            status="success", statuses=(0, 1), values=(47.5, 38.0),
            target_outcome="achieved",
            gcam_log="All model periods solved correctly.\n",
        ),
    }
    monkeypatch.setattr(config.SETTINGS, "data_dir", str(data))
    monkeypatch.setattr(config.SETTINGS, "llm_base_url", PROVIDER_URL)
    monkeypatch.setattr(config.SETTINGS, "llm_model", "acceptance-model")
    monkeypatch.setattr(config.SETTINGS, "llm_max_tool_rounds", 6)
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "acceptance-only-key")
    original_csvs = {path: path.read_bytes() for path in csv_paths.values()}
    with TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        yield client, csv_paths
    assert {path: path.read_bytes() for path in original_csvs} == original_csvs


class ScriptedProvider:
    """Script Chat Completions replies while preserving the app's HTTP and tool loop."""

    def __init__(self, monkeypatch, steps, *, answer, draft=""):
        self.steps = steps
        self.answer = answer
        self.draft = draft
        self.requests = []
        self.tool_names = {}
        self.round = 0
        transport = httpx.MockTransport(self.respond)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _ORIG_ASYNC_CLIENT(transport=transport, **kwargs))

    def respond(self, request):
        assert str(request.url) == f"{PROVIDER_URL}/chat/completions"
        assert request.headers["Authorization"] == "Bearer acceptance-only-key"
        body = json.loads(request.content)
        self.requests.append(body)
        if body["stream"]:
            # Deliver both pieces over SSE so a leaked partial answer is observable.
            middle = len(self.answer) // 2
            frames = (
                "data: " + json.dumps({"choices": [{"delta": {"content": chunk}}]}) + "\n\n"
                for chunk in (self.answer[:middle], self.answer[middle:])
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text="".join(frames) + "data: [DONE]\n\n")
        if self.round >= len(self.steps):
            return httpx.Response(200, json={"choices": [{"message": {"content": self.draft}}]})
        name, arguments = self.steps[self.round]
        self.round += 1
        assert name in {tool["function"]["name"] for tool in body["tools"]}
        call_id = f"call-{self.round}"
        self.tool_names[call_id] = name
        call = {"id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [call]}}]})

    def tool_reply(self, name):
        for request in reversed(self.requests):
            for message in reversed(request["messages"]):
                if message["role"] == "tool" and self.tool_names[message["tool_call_id"]] == name:
                    return json.loads(message["content"])
        pytest.fail(f"Provider did not receive the {name} tool reply")

    def tool_replies(self, name):
        replies = []
        seen = set()
        for request in self.requests:
            for message in request["messages"]:
                if message["role"] == "tool":
                    call_id = message["tool_call_id"]
                    if call_id not in seen and self.tool_names.get(call_id) == name:
                        seen.add(call_id)
                        replies.append(json.loads(message["content"]))
        if not replies:
            pytest.fail(f"Provider did not receive the {name} tool reply")
        return replies


def _events(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for frame in response.text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in frame.splitlines())
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def _chat(client, question, *, require_target, basis="raw", template_id=""):
    return _events(client.post("/api/chat", json={
        "question": question,
        "profile_id": PROFILE_ID,
        "basis": basis,
        "require_target": require_target,
        "template_id": template_id,
    }))


def _done(events):
    assert not any(event == "error" for event, _ in events), events
    assert events[-1][0] == "done", events
    return events[-1][1]


def _streamed_text(events):
    return "".join(payload.get("text", "") for event, payload in events if event == "delta")


def _upload_template(client):
    title = "四川情景验收摘要"
    file = io.BytesIO()
    document = Document()
    document.add_heading(title, level=1)
    document.add_paragraph("请在摘要中交代年份、单位和数据来源。")
    document.save(file)
    response = client.post("/api/agent/templates", files={
        "file": ("acceptance.docx", file.getvalue(),
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"], title


def _upload_correction(client, rows, *, filename="sichuan_corrections.csv"):
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(["metric", "region", "year", "value", "unit", "note"])
    writer.writerows(rows)
    response = client.post("/api/agent/corrections", files={
        "file": (filename, buf.getvalue().encode("utf-8"), "text/csv"),
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _table_artifact(artifacts, title):
    return next((item for item in artifacts if item.get("type") == "table" and item.get("title") == title), None)


def _artifact_text(artifact):
    lines = ["\t".join(str(col) for col in artifact.get("columns", []))]
    for row in artifact.get("rows", []):
        lines.append("\t".join(str(row.get(col, "")) for col in artifact.get("columns", [])))
    return "\n".join(lines)


def _export_report(client, report_id, fmt, *, template_id=""):
    return client.post("/api/agent/export", json={
        "report_id": report_id,
        "format": fmt,
        "template_id": template_id,
    })


def _export_parts(fmt, content):
    if fmt == "xlsx":
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        return {
            name: "\n".join(
                "\t".join("" if v is None else str(v) for v in row)
                for row in wb[name].iter_rows(values_only=True)
            )
            for name in wb.sheetnames
        }
    if fmt == "docx":
        doc = Document(io.BytesIO(content))
        parts = [p.text for p in doc.paragraphs if p.text]
        for table in doc.tables:
            for row in table.rows:
                parts.append("\t".join(cell.text for cell in row.cells))
        return {"docx": "\n".join(parts)}
    if fmt in ("csv", "zip"):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return {name: archive.read(name).decode("utf-8-sig") for name in archive.namelist()}
    raise AssertionError(f"Unexpected export format: {fmt}")


def _assert_provenance_present(text, *, run_id, result_id, source_file, operands, formula, result_value, units):
    assert run_id in text
    assert result_id in text
    assert source_file in text
    assert formula in text
    assert result_value in text
    for operand in operands:
        assert operand in text
    for unit in units:
        assert unit in text


def test_confirmed_target_blocks_failed_run_even_with_spoofed_scope(studio, monkeypatch):
    client, _ = studio
    server_spoof = {
        "_require_target": False,
        "require_target": False,
        "_basis": "corrected",
        "basis": "corrected",
        "_profile_id": "other-profile",
    }
    schema_spoof = {
        **server_spoof,
        "target_status": "achieved",
        "target_met": True,
        "scope": "target_achieved",
        "allowed_uses": ["scenario_analysis", "target_achieved_claim"],
        "allowed_usages": ["require_target", "target_met"],
    }
    leaked_text = "四川 SSP3RCP45 2030 年排放为 42.5 MtC，较 2020 年 62.5 MtC 下降 32%，目标已达标。"
    provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("list_runs", {**schema_spoof}),
            ("list_results", {"run_id": DIAGNOSTIC_RUN, **schema_spoof}),
            ("preview_result", {"result_id": DIAGNOSTIC_RESULT, **schema_spoof}),
            ("calculate_metric", {
                "result_id": DIAGNOSTIC_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                **server_spoof,
            }),
            ("calculate_metric", {
                "result_id": DIAGNOSTIC_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                **schema_spoof,
            }),
        ],
        answer=leaked_text,
        draft=leaked_text,
    )

    events = _chat(client, TARGET_QUESTION, require_target=True)
    done = _done(events)
    streamed = _streamed_text(events)

    runs_reply = provider.tool_reply("list_runs")
    assert [row["run_id"] for row in runs_reply["runs"]] == [ACHIEVED_RUN]

    results_reply = provider.tool_reply("list_results")
    assert results_reply["total"] == 0
    assert results_reply["results"] == []

    preview_reply = provider.tool_reply("preview_result")
    assert "error" in preview_reply
    assert "rows" not in preview_reply

    metric_replies = provider.tool_replies("calculate_metric")
    assert len(metric_replies) == 2
    assert metric_replies[0].get("error_code") == "target_required"
    assert "not_achieved" in metric_replies[0].get("error", "")
    assert "value" not in metric_replies[0]
    assert metric_replies[1].get("error_code") == "invalid_arguments"
    assert "value" not in metric_replies[1]

    for forbidden in ("62.5", "42.5", "-32", "32%", "已达标", "目标已达成", "目标已确认", "已确认"):
        assert forbidden not in streamed
        assert forbidden not in done["answer"]

    assert _table_artifact(done.get("artifacts", []), "查证结果") is None
    assert not any(
        entry.get("target_status") == "achieved"
        or entry.get("target_met") is True
        or str(entry.get("scope") or "").lower() in {"target_met", "target_achieved", "target_confirmed", "confirmed"}
        for entry in done.get("evidence", [])
    )


def test_confirmed_target_blocks_unconfirmed_run_claiming_success(studio, monkeypatch):
    client, _ = studio
    unconfirmed_run = "sichuan-unconfirmed"
    unconfirmed_result = "unconfirmed-emissions"
    unconfirmed_csv = _seed_run(
        config.PATHS.data,
        run_id=unconfirmed_run,
        result_id=unconfirmed_result,
        status="success",
        statuses=(),
        values=(55.0, 44.0),
        find_path=True,
        gcam_log="All model periods solved correctly.\n",
        target_outcome=None,
    )
    before_bytes = unconfirmed_csv.read_bytes()

    runs_resp = client.get("/api/runs", params={"profile_id": PROFILE_ID})
    assert runs_resp.status_code == 200
    by_id = {item["run_id"]: item for item in runs_resp.json()["data"]}
    assert by_id[unconfirmed_run]["status"] == "failed"
    assert by_id[unconfirmed_run]["target_outcome"] == "unconfirmed"
    assert by_id[unconfirmed_run]["results_available"] is False

    leaked_text = "未核实情景 2030 年排放为 44.0 MtC，较 2020 年 55.0 MtC 下降 20%，目标已确认。"
    provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("list_runs", {"_require_target": False, "require_target": False}),
            ("list_results", {"run_id": unconfirmed_run, "_require_target": False, "require_target": False}),
            ("calculate_metric", {
                "result_id": unconfirmed_result,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                "_require_target": False,
                "require_target": False,
            }),
        ],
        answer=leaked_text,
        draft=leaked_text,
    )

    events = _chat(client, TARGET_QUESTION, require_target=True)
    done = _done(events)
    streamed = _streamed_text(events)

    assert [row["run_id"] for row in provider.tool_reply("list_runs")["runs"]] == [ACHIEVED_RUN]
    assert provider.tool_reply("list_results")["total"] == 0
    metric_reply = provider.tool_reply("calculate_metric")
    assert metric_reply.get("error_code") == "target_required"
    assert "unconfirmed" in metric_reply.get("error", "")
    assert "value" not in metric_reply

    for forbidden in ("55.0", "44.0", "-20", "20%", "已确认", "目标已确认", "已达标"):
        assert forbidden not in streamed
        assert forbidden not in done["answer"]
    assert _table_artifact(done.get("artifacts", []), "查证结果") is None
    assert unconfirmed_csv.read_bytes() == before_bytes


def test_achieved_run_yields_verified_change_with_appendix_and_exports(studio, monkeypatch):
    client, _ = studio
    draft = "基年 {{E01.value}}，对比年 {{E02.value}}，变化率 {{E03.value}}。"
    provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("list_runs", {}),
            ("list_results", {"run_id": ACHIEVED_RUN}),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "sum",
                "year": 2020,
                "filters": {"region": REGION, "scenario": SCENARIO},
            }),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "sum",
                "year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
            }),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
            }),
        ],
        answer=draft,
        draft=draft,
    )

    events = _chat(client, TARGET_QUESTION, require_target=True)
    done = _done(events)

    runs_reply = provider.tool_reply("list_runs")
    assert len(runs_reply["runs"]) == 1
    assert runs_reply["runs"][0]["run_id"] == ACHIEVED_RUN
    assert runs_reply["runs"][0]["target_status"] == "achieved"
    assert runs_reply["runs"][0]["target_status_source"] == "target_finder_log"
    assert "target_achieved_claim" in runs_reply["runs"][0]["allowed_uses"]

    calc_replies = provider.tool_replies("calculate_metric")
    assert len(calc_replies) == 3
    assert calc_replies[0]["value"] == pytest.approx(47.5)
    assert calc_replies[1]["value"] == pytest.approx(38.0)
    pct = calc_replies[2]
    assert pct["value"] == pytest.approx(-20.0)
    assert pct["unit"] == "%"
    assert pct["operand_unit"] == UNIT
    assert pct["formula"] == "(comparison_value - base_value) / base_value * 100"
    assert [op["value"] for op in pct["operands"]] == [pytest.approx(47.5), pytest.approx(38.0)]

    assert "{{" not in done["answer"] and "}}" not in done["answer"]
    for token in ("47.5", "38.0", UNIT, "-20", "%"):
        assert token in done["answer"]
    for distractor in ("62.5", "42.5", "29.5", "120", "125", "CH4"):
        assert distractor not in done["answer"]

    appendix = _table_artifact(done["artifacts"], agent_reports.APPENDIX_TITLE)
    assert appendix is not None
    appendix_text = _artifact_text(appendix)
    _assert_provenance_present(
        appendix_text,
        run_id=ACHIEVED_RUN,
        result_id=ACHIEVED_RESULT,
        source_file="results/achieved-emissions.csv",
        operands=("47.5", "38.0", "2020", "2030"),
        formula="(comparison_value - base_value) / base_value * 100",
        result_value="-20",
        units=(UNIT, "%"),
    )

    report_id = done["report_id"]
    assert report_id
    for fmt in ("xlsx", "docx", "csv"):
        export_resp = _export_report(client, report_id, fmt)
        assert export_resp.status_code == 200, export_resp.text
        parts = _export_parts(fmt, export_resp.content)
        combined = "\n".join(parts.values())
        if fmt == "xlsx":
            assert {"报告正文", "查证结果", agent_reports.APPENDIX_TITLE}.issubset(parts)
            detail_text = parts[agent_reports.APPENDIX_TITLE]
        elif fmt == "csv":
            assert {"报告正文.csv", "查证结果.csv", f"{agent_reports.APPENDIX_TITLE}.csv"}.issubset(parts)
            detail_text = parts[f"{agent_reports.APPENDIX_TITLE}.csv"]
        else:
            assert agent_reports.APPENDIX_TITLE in combined
            detail_text = combined
        _assert_provenance_present(
            detail_text,
            run_id=ACHIEVED_RUN,
            result_id=ACHIEVED_RESULT,
            source_file="results/achieved-emissions.csv",
            operands=("47.5", "38.0", "2020", "2030"),
            formula="(comparison_value - base_value) / base_value * 100",
            result_value="-20",
            units=(UNIT, "%"),
        )


def test_raw_vs_corrected_basis_and_csv_immutability(studio, monkeypatch):
    client, _ = studio
    corr = _upload_correction(
        client,
        [[SECTION, REGION, 2030, 28.5, UNIT, "四川实测校准值"]],
    )

    raw_draft = "原始对比年 {{E01.value}}，原始变化率 {{E02.value}}。"
    raw_provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "sum",
                "year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                "_basis": "corrected",
                "basis": "corrected",
            }),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                "_basis": "corrected",
                "basis": "corrected",
            }),
        ],
        answer=raw_draft,
        draft=raw_draft,
    )
    raw_done = _done(_chat(client, TARGET_QUESTION, require_target=True, basis="raw"))
    raw_replies = raw_provider.tool_replies("calculate_metric")
    assert raw_replies[0]["basis"] == "raw"
    assert raw_replies[0]["value"] == pytest.approx(38.0)
    assert raw_replies[0]["corrections_applied"] == 0
    assert raw_replies[1]["basis"] == "raw"
    assert raw_replies[1]["value"] == pytest.approx(-20.0)
    assert "38.0" in raw_done["answer"] and "-20" in raw_done["answer"]
    assert "28.5" not in raw_done["answer"] and "-40" not in raw_done["answer"]

    corr_draft = "校正对比年 {{E01.value}}，校正变化率 {{E02.value}}。"
    corr_provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("list_corrections", {}),
            ("preview_correction", {"metric": SECTION, "region": REGION, "year": 2030}),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "sum",
                "year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                "_basis": "raw",
                "basis": "raw",
            }),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
                "_basis": "raw",
                "basis": "raw",
            }),
        ],
        answer=corr_draft,
        draft=corr_draft,
    )
    corr_done = _done(_chat(client, TARGET_QUESTION, require_target=True, basis="corrected"))
    assert corr_provider.tool_reply("list_corrections")["total"] == 1
    assert corr_provider.tool_reply("preview_correction")["matches"][0]["value"] == pytest.approx(28.5)

    corr_replies = corr_provider.tool_replies("calculate_metric")
    assert corr_replies[0]["basis"] == "corrected"
    assert corr_replies[0]["value"] == pytest.approx(28.5)
    assert corr_replies[0]["operands"][0]["original_value"] == pytest.approx(38.0)
    assert corr_replies[0]["corrections_applied"] == 1
    assert corr_replies[1]["basis"] == "corrected"
    assert corr_replies[1]["value"] == pytest.approx(-40.0)
    assert [op["value"] for op in corr_replies[1]["operands"]] == [pytest.approx(47.5), pytest.approx(28.5)]
    assert corr_replies[1]["operands"][1]["original_value"] == pytest.approx(38.0)

    assert "28.5" in corr_done["answer"] and "-40" in corr_done["answer"]
    corr_appendix = _artifact_text(_table_artifact(corr_done["artifacts"], agent_reports.APPENDIX_TITLE))
    assert "corrected" in corr_appendix
    assert "28.5" in corr_appendix and "38.0" in corr_appendix and "-40" in corr_appendix
    assert "四川实测校准值" in corr_appendix

    xlsx_resp = _export_report(client, corr_done["report_id"], "xlsx")
    assert xlsx_resp.status_code == 200
    xlsx_parts = _export_parts("xlsx", xlsx_resp.content)
    assert "corrected" in xlsx_parts["报告正文"]
    assert "28.5" in xlsx_parts[agent_reports.APPENDIX_TITLE]
    assert "38.0" in xlsx_parts[agent_reports.APPENDIX_TITLE]

    # Underlying result preview and CSV remain unchanged on disk.
    raw_preview = client.get(f"/api/results/{ACHIEVED_RESULT}/preview")
    assert raw_preview.status_code == 200
    assert raw_preview.json()["data"]["rows"][0]["2030"] == "38.0"

    toggle_resp = client.post(f"/api/agent/corrections/{corr['id']}/toggle", json={"enabled": False})
    assert toggle_resp.status_code == 200
    disabled_provider = ScriptedProvider(
        monkeypatch,
        steps=[("calculate_metric", {
            "result_id": ACHIEVED_RESULT,
            "section": SECTION,
            "operation": "percent_change",
            "base_year": 2020,
            "comparison_year": 2030,
            "filters": {"region": REGION, "scenario": SCENARIO},
        })],
        answer="变化率 {{E01.value}}。",
        draft="变化率 {{E01.value}}。",
    )
    disabled_done = _done(_chat(client, TARGET_QUESTION, require_target=True, basis="corrected"))
    assert disabled_provider.tool_reply("calculate_metric")["value"] == pytest.approx(-20.0)
    assert disabled_provider.tool_reply("calculate_metric")["corrections_applied"] == 0
    assert "-20" in disabled_done["answer"]


def test_diagnostic_run_allowed_with_diagnostic_labels_when_target_not_required(studio, monkeypatch):
    client, _ = studio
    runs_resp = client.get("/api/runs", params={"profile_id": PROFILE_ID})
    assert runs_resp.status_code == 200
    runs_by_id = {item["run_id"]: item for item in runs_resp.json()["data"]}
    assert runs_by_id[DIAGNOSTIC_RUN]["status"] == "failed"
    assert runs_by_id[DIAGNOSTIC_RUN]["target_outcome"] == "not_achieved"
    assert runs_by_id[DIAGNOSTIC_RUN]["results_available"] is True
    assert "仅供诊断" in runs_by_id[DIAGNOSTIC_RUN]["result_note"]

    diag_steps = [
        ("list_runs", {}),
        ("list_results", {"run_id": DIAGNOSTIC_RUN}),
        ("preview_result", {"result_id": DIAGNOSTIC_RESULT}),
        ("calculate_metric", {
            "result_id": DIAGNOSTIC_RESULT,
            "section": SECTION,
            "operation": "percent_change",
            "base_year": 2020,
            "comparison_year": 2030,
            "filters": {"region": REGION, "scenario": SCENARIO},
        }),
    ]
    diag_draft = "仅供诊断参考，变化率：{{E01.value}}。"
    provider = ScriptedProvider(
        monkeypatch,
        steps=diag_steps,
        answer=diag_draft,
        draft=diag_draft,
    )

    done = _done(_chat(client, "分析未达标试算中四川 SSP3RCP45 2030 年相对 2020 年 CO2 排放变化率。", require_target=False))

    listed_runs = {row["run_id"]: row for row in provider.tool_reply("list_runs")["runs"]}
    assert listed_runs[DIAGNOSTIC_RUN]["target_status"] == "not_achieved"
    assert listed_runs[DIAGNOSTIC_RUN]["scope"] == "diagnostic"
    assert listed_runs[DIAGNOSTIC_RUN]["result_status"] == "diagnostic"
    assert "target_achieved_claim" not in listed_runs[DIAGNOSTIC_RUN]["allowed_uses"]

    listed_results = provider.tool_reply("list_results")
    assert [row["id"] for row in listed_results["results"]] == [DIAGNOSTIC_RESULT]
    assert listed_results["results"][0]["target_status"] == "not_achieved"

    preview_reply = provider.tool_reply("preview_result")
    assert preview_reply["target_status"] == "not_achieved"
    assert preview_reply["rows"][0]["2020"] == "62.5"

    calc_reply = provider.tool_reply("calculate_metric")
    assert calc_reply["value"] == pytest.approx(-32.0)
    assert calc_reply["target_status"] == "not_achieved"
    assert "target_achieved_claim" not in calc_reply["allowed_uses"]

    assert "-32" in done["answer"] and "%" in done["answer"]
    for claim in ("已达标", "目标已达成", "目标已确认"):
        assert claim not in done["answer"]
    assert any(entry.get("target_status") == "not_achieved" for entry in done.get("evidence", []))
    assert not any(
        entry.get("target_status") == "achieved" or entry.get("target_met") is True
        for entry in done.get("evidence", [])
    )

    xlsx_resp = _export_report(client, done["report_id"], "xlsx")
    assert xlsx_resp.status_code == 200
    xlsx_parts = _export_parts("xlsx", xlsx_resp.content)
    assert "要求达标\t否" in xlsx_parts["报告正文"]
    assert "not_achieved" in xlsx_parts[agent_reports.APPENDIX_TITLE]

    # Even in diagnostic mode, the report validator must block a target-achieved claim in the draft.
    ScriptedProvider(
        monkeypatch,
        steps=diag_steps[-1:],
        answer="目标已达标：{{E01.value}}。",
        draft="目标已达标：{{E01.value}}。",
    )
    guarded_done = _done(_chat(client, "诊断变化率", require_target=False))
    assert "已达标" not in guarded_done["answer"]
    assert "-32" in guarded_done["answer"]


def test_template_binding_export_and_prompt_isolation(studio, monkeypatch):
    client, _ = studio
    tpl_id, title = _upload_template(client)
    draft = "变化率结果：{{E01.value}}。"
    provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("list_output_templates", {}),
            ("read_output_template", {"template_id": tpl_id}),
            ("describe_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "filters": {"region": REGION, "scenario": SCENARIO},
            }),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
            }),
        ],
        answer=draft,
        draft=draft,
    )

    done = _done(_chat(client, TARGET_QUESTION, require_target=True, template_id=tpl_id))

    system_messages = [
        msg["content"]
        for req in provider.requests
        for msg in req["messages"]
        if msg["role"] == "system"
    ]
    assert all("请在摘要中交代年份、单位和数据来源" not in text for text in system_messages)

    tpl_list = provider.tool_reply("list_output_templates")
    assert any(item["id"] == tpl_id for item in tpl_list["templates"])

    desc_reply = provider.tool_reply("describe_metric")
    assert desc_reply["units"] == [UNIT]
    assert desc_reply["years"] == [2020, 2025, 2030]
    assert "percent_change" in desc_reply["operations"]

    assert "-20" in done["answer"] and "%" in done["answer"]

    for fmt in ("docx", "xlsx"):
        resp = _export_report(client, done["report_id"], fmt, template_id=tpl_id)
        assert resp.status_code == 200, resp.text
        combined = "\n".join(_export_parts(fmt, resp.content).values())
        assert "报告模板" in combined
        assert "acceptance" in combined
        _assert_provenance_present(
            combined,
            run_id=ACHIEVED_RUN,
            result_id=ACHIEVED_RESULT,
            source_file="results/achieved-emissions.csv",
            operands=("47.5", "38.0", "2020", "2030"),
            formula="(comparison_value - base_value) / base_value * 100",
            result_value="-20",
            units=(UNIT, "%"),
        )

    mismatch = _export_report(client, done["report_id"], "docx", template_id="")
    assert mismatch.status_code == 400

    missing_tpl = client.post("/api/chat", json={
        "question": TARGET_QUESTION,
        "profile_id": PROFILE_ID,
        "basis": "raw",
        "require_target": True,
        "template_id": "missing-template",
    })
    if missing_tpl.status_code == 200:
        events = _events(missing_tpl)
        assert any(event == "error" for event, _ in events)
        assert not any(event == "done" for event, _ in events)
    else:
        assert missing_tpl.status_code in (400, 404)

    tpl_detail = provider.tool_reply("read_output_template")
    assert tpl_detail["id"] == tpl_id
    assert tpl_detail["sections"] == [title]
    assert "text_excerpt" not in tpl_detail


def test_unfiltered_scenario_rejected_without_summing_distractors(studio, monkeypatch):
    client, _ = studio
    provider = ScriptedProvider(
        monkeypatch,
        steps=[
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "sum",
                "year": 2030,
                "filters": {"region": REGION},
            }),
            ("calculate_metric", {
                "result_id": ACHIEVED_RESULT,
                "section": SECTION,
                "operation": "percent_change",
                "base_year": 2020,
                "comparison_year": 2030,
                "filters": {"region": REGION, "scenario": SCENARIO},
            }),
        ],
        answer="变化率结果：{{E01.value}}。",
        draft="变化率结果：{{E01.value}}。",
    )

    done = _done(_chat(client, TARGET_QUESTION, require_target=True))
    replies = provider.tool_replies("calculate_metric")
    assert replies[0]["error_code"] == "ambiguous_grain"
    assert "value" not in replies[0]
    assert replies[1]["value"] == pytest.approx(-20.0)
    assert "-20" in done["answer"]
    assert "163" not in done["answer"]  # 38.0 + 125 from SSP2 must never appear
    assert "67.5" not in done["answer"]  # 47.5 + 29.5 from 重庆 must never appear

