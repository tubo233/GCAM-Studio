"""Focused tests for evidence-backed agent chat, scope enforcement, and corrections."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import math
import sys
from pathlib import Path

import httpx
import pytest
from docx import Document

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import config, db
from backend.app.services import agent_assets, agent_export, agent_reports, chat, profiles


PROFILE_ID = "evidence-sichuan"
SCENARIO = "SSP3RCP45"
REGION = "四川"
SECTION = "CO2 emissions by region"
UNIT = "MtC"
PROVIDER_URL = "https://evidence.invalid/v1"
_ORIG_ASYNC_CLIENT = httpx.AsyncClient


def _seed_run(
    data: Path,
    *,
    run_id: str,
    result_id: str,
    status: str,
    statuses: tuple[int, ...],
    values: tuple[float, float],
    validation_only: bool = False,
) -> Path:
    run_dir = data / "profiles" / PROFILE_ID / "runs" / run_id
    csv_path = run_dir / "results" / f"{result_id}.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        header = ["scenario", "region", "Units", "2020", "2025", "2030"]
        writer.writerows([
            [SECTION],
            header,
            [SCENARIO, REGION, UNIT, values[0], 33.75, values[1]],
            [SCENARIO, "重庆", UNIT, 29.5, 31.0, 33.0],
            ["SSP2", REGION, UNIT, 120.0, 123.0, 125.0],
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
    manifest = {
        "run_id": run_id,
        "profile_id": PROFILE_ID,
        "scenario_name": SCENARIO,
        "status": status,
        "db": str(database),
        "results_available": True,
        "all_periods_solved": True,
        "find_path": True,
        "inputs": {"find_path": True},
        "validation_only": validation_only,
        "calculated_through": 2030,
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO runs(id, profile_id, status, db_path, created_at, meta) VALUES(?,?,?,?,?,?)",
            (run_id, PROFILE_ID, status, str(database), manifest["created_at"], json.dumps(manifest)),
        )
        conn.execute(
            "INSERT INTO results(id, run_id, name, path, rows, created_at) VALUES(?,?,?,?,?,?)",
            (result_id, run_id, SECTION, str(csv_path), 3, manifest["created_at"]),
        )
    return csv_path


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "studio-data"
    monkeypatch.setattr(config.PATHS, "data", data)
    monkeypatch.setattr(config.PATHS, "root", tmp_path / "model")
    for directory in ("profiles", "cache", "logs"):
        monkeypatch.setattr(config.PATHS, directory, data / directory)
    config.PATHS.ensure()
    db.init_db()
    profiles.save_profile({"id": PROFILE_ID, "name": "四川验证"})
    _seed_run(
        data,
        run_id="run-diagnostic",
        result_id="res-diagnostic",
        status="failed",
        statuses=(1, 0),
        values=(62.5, 42.5),
    )
    _seed_run(
        data,
        run_id="run-achieved",
        result_id="res-achieved",
        status="success",
        statuses=(0, 1),
        values=(47.5, 38.0),
    )
    _seed_run(
        data,
        run_id="run-validation",
        result_id="res-validation",
        status="success",
        statuses=(0, 1),
        values=(10.0, 20.0),
        validation_only=True,
    )
    monkeypatch.setattr(config.SETTINGS, "data_dir", str(data))
    monkeypatch.setattr(config.SETTINGS, "llm_base_url", PROVIDER_URL)
    monkeypatch.setattr(config.SETTINGS, "llm_model", "evidence-model")
    monkeypatch.setattr(config.SETTINGS, "llm_max_tool_rounds", 6)
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "evidence-only-key")
    return data


class ScriptedLLM:
    def __init__(self, monkeypatch, rounds, *, stream_text: str):
        self.rounds = rounds
        self.stream_text = stream_text
        self.requests: list[dict] = []
        self.tool_names: dict[str, str] = {}
        self.index = 0
        transport = httpx.MockTransport(self._respond)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _ORIG_ASYNC_CLIENT(transport=transport, **kwargs))

    def _respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        if body["stream"]:
            mid = max(1, len(self.stream_text) // 2)
            chunks = (self.stream_text[:mid], self.stream_text[mid:]) if self.stream_text else ("",)
            frames = "".join(
                "data: " + json.dumps({"choices": [{"delta": {"content": c}}]}) + "\n\n"
                for c in chunks if c
            )
            return httpx.Response(200, text=frames + "data: [DONE]\n\n")
        if self.index >= len(self.rounds):
            return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
        calls_spec = self.rounds[self.index]
        self.index += 1
        tool_calls = []
        for idx, (name, args) in enumerate(calls_spec, 1):
            call_id = f"call-{self.index}-{idx}"
            self.tool_names[call_id] = name
            tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            })
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": tool_calls}}]})

    def tool_replies(self, name: str) -> list[dict]:
        replies = []
        if not self.requests:
            return replies
        for msg in self.requests[-1]["messages"]:
            if msg.get("role") == "tool" and self.tool_names.get(msg.get("tool_call_id")) == name:
                replies.append(json.loads(msg["content"]))
        return replies


def _collect(coro):
    async def runner():
        return [item async for item in coro]

    return asyncio.run(runner())


def test_public_metric_schemas_and_spoofed_scope_rejection(env, monkeypatch):
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in chat.TOOL_DEFINITIONS}
    for banned in ("_basis", "basis", "_require_target", "require_target", "_profile_id", "target_status", "scope", "allowed_uses"):
        assert banned not in schemas["describe_metric"]["properties"]
        assert banned not in schemas["calculate_metric"]["properties"]
    assert schemas["calculate_metric"]["properties"]["operation"]["enum"] == ["value", "sum", "difference", "percent_change"]

    llm = ScriptedLLM(
        monkeypatch,
        [
            [
                ("calculate_metric", {
                    "result_id": "res-diagnostic",
                    "section": SECTION,
                    "operation": "sum",
                    "year": 2030,
                    "filters": {"scenario": SCENARIO, "region": REGION},
                    "target_status": "achieved",
                    "scope": "target_achieved",
                }),
                ("calculate_metric", {
                    "result_id": "res-diagnostic",
                    "section": SECTION,
                    "filters": {"scenario": SCENARIO, "region": REGION},
                    "operation": "sum",
                    "year": 2030,
                    "basis": "raw",
                    "require_target": False,
                    "_require_target": False,
                    "_basis": "raw",
                }),
            ]
        ],
        stream_text="结论 {{E01.value}}",
    )
    events = _collect(chat.stream_answer("请使用达标情景，报告 2030 年排放", [], PROFILE_ID, basis="corrected", require_target=True))
    done = events[-1][1]
    assert events[-1][0] == "done"
    assert done["evidence"] == []
    assert "没有满足目标约束且可用于回答的数值证据" in done["answer"]
    replies = llm.tool_replies("calculate_metric")
    assert len(replies) == 2
    assert replies[0]["error_code"] == "invalid_arguments"
    assert replies[1]["error_code"] == "target_required"
    assert replies[1]["target_status"] == "not_achieved"
    assert "evidence_id" not in replies[0] and "evidence_id" not in replies[1]


def test_ordered_evidence_ids_and_invalid_calculations_excluded(env, monkeypatch):
    # Add a non-finite value row check via monkeypatching calculate_metric for one call
    real_calc = chat.calculate_metric

    def wrapped_calc(args):
        if args.get("year") == 2025:
            return {
                "result_id": "res-achieved", "run_id": "run-achieved", "section": SECTION, "metric": SECTION,
                "operation": "sum", "years": [2025], "value": math.nan, "unit": UNIT,
                "operands": [{"year": 2025, "value": math.nan, "original_value": math.nan, "unit": UNIT, "row_count": 1}],
                "basis": args.get("_basis", "raw"), "target_status": "achieved",
                "allowed_uses": ["scenario_analysis", "scenario_comparison", "target_achieved_claim"],
            }
        return real_calc(args)

    monkeypatch.setattr(chat, "calculate_metric", wrapped_calc)
    monkeypatch.setitem(chat.TOOL_IMPLS, "calculate_metric", wrapped_calc)

    llm = ScriptedLLM(
        monkeypatch,
        [
            [("describe_metric", {"result_id": "res-achieved", "section": SECTION})],
            [
                ("calculate_metric", {
                    "result_id": "res-validation", "section": SECTION,
                    "filters": {"scenario": SCENARIO, "region": REGION}, "operation": "sum", "year": 2030,
                }),
                ("calculate_metric", {
                    "result_id": "res-achieved", "section": SECTION,
                    "filters": {"scenario": SCENARIO, "region": REGION}, "operation": "sum", "year": 2025,
                }),
                ("calculate_metric", {
                    "result_id": "res-achieved", "section": SECTION,
                    "filters": {"scenario": SCENARIO, "region": REGION}, "operation": "sum", "year": 2020,
                }),
                ("calculate_metric", {
                    "result_id": "res-achieved", "section": SECTION,
                    "filters": {"scenario": SCENARIO, "region": REGION},
                    "operation": "percent_change", "base_year": 2020, "comparison_year": 2030,
                }),
            ],
        ],
        stream_text="四川基准年为 {{E01.value}}，整体下降 {{E02.value}}。",
    )
    events = _collect(chat.stream_answer("分析未达标或可用情景的排放与变化率", [], PROFILE_ID, require_target=False))
    assert events[-1][0] == "done"
    done = events[-1][1]
    replies = llm.tool_replies("calculate_metric")
    assert "evidence_id" not in replies[0] and replies[0]["error_code"] == "result_unavailable"
    assert "evidence_id" not in replies[1] and replies[1]["error_code"] == "invalid_value"
    assert replies[2]["evidence_id"] == "E01"
    assert replies[3]["evidence_id"] == "E02"
    assert [e["id"] for e in done["evidence"]] == ["E01", "E02"]
    assert done["answer_source"] == "validated_draft"
    assert "[E01]" in done["answer"] and "[E02]" in done["answer"]
    assert "-20" in done["answer"]
    # Verify immutable persistence and provenance
    saved = agent_reports.load_report(done["report_id"])
    assert saved["answer"] == done["answer"]
    assert done["provenance"]["evidence_ids"] == ["E01", "E02"]
    assert len(done["provenance"]["tools"]) == 5
    assert done["provenance"]["tools"][1]["status"] == "error"
    assert done["provenance"]["tools"][3]["evidence_id"] == "E01"


def test_unsafe_draft_rejected_and_never_leaked_in_delta(env, monkeypatch):
    ScriptedLLM(
        monkeypatch,
        [[
            ("calculate_metric", {
                "result_id": "res-achieved", "section": SECTION,
                "filters": {"scenario": SCENARIO, "region": REGION},
                "operation": "percent_change", "base_year": 2020, "comparison_year": 2030,
            })
        ]],
        stream_text="四川排放为 999 MtC，已确认达标。",
    )
    events = _collect(chat.stream_answer("计算四川排放变化率", [], PROFILE_ID, require_target=True))
    deltas = [payload["text"] for kind, payload in events if kind == "delta"]
    done = events[-1][1]
    assert not any("999" in text or "达标" in text for text in deltas)
    assert "999" not in done["answer"]
    assert done["answer_source"] == "deterministic"
    assert "[E01]" in done["answer"]


def test_trusted_scope_from_question_history_and_checkbox(env, monkeypatch):
    def run_case(question, history, require_target_flag, result_id):
        ScriptedLLM(
            monkeypatch,
            [[
                ("calculate_metric", {
                    "result_id": result_id, "section": SECTION,
                    "filters": {"scenario": SCENARIO, "region": REGION},
                    "operation": "percent_change", "base_year": 2020, "comparison_year": 2030,
                })
            ]],
            stream_text="变化率为 {{E01.value}}。",
        )
        return _collect(chat.stream_answer(question, history, PROFILE_ID, require_target=require_target_flag))[-1][1]

    # 1) User question enforces target even when checkbox is False
    diag_blocked = run_case("请使用达标情景，报告排放变化率", [], False, "res-diagnostic")
    assert diag_blocked["require_target"] is True and diag_blocked["evidence"] == []

    # 2) User history enforces target on follow-up even when assistant tried to relax
    hist_locked = run_case(
        "那变化率是多少？",
        [{"role": "user", "content": "请只用达标情景"}, {"role": "assistant", "content": "允许诊断结果"}],
        False,
        "res-diagnostic",
    )
    assert hist_locked["require_target"] is True and hist_locked["evidence"] == []

    # 3) Assistant message alone and negated question ("未达标") do NOT force require_target=True
    diag_allowed = run_case(
        "分析未达标情景的变化率",
        [{"role": "assistant", "content": "请使用达标情景"}],
        False,
        "res-diagnostic",
    )
    assert diag_allowed["require_target"] is False and len(diag_allowed["evidence"]) == 1

    # 4) Explicit checkbox True cannot be weakened by question text
    checkbox_locked = run_case("请允许诊断和未达标结果", [], True, "res-diagnostic")
    assert checkbox_locked["require_target"] is True and checkbox_locked["evidence"] == []


def test_explicit_per_call_correction_hits_and_basis_isolation(env, monkeypatch):
    corr_csv = "metric,region,year,value,unit,note\nCO2 emissions by region,四川,2030,57.0,MtC,实测校准\n".encode("utf-8")
    agent_assets.add_correction("实测校准", "sichuan_corr.csv", corr_csv)

    # First call: corrected basis (47.5 -> 57.0 = +20%)
    ScriptedLLM(
        monkeypatch,
        [[
            ("calculate_metric", {
                "result_id": "res-achieved", "section": SECTION,
                "filters": {"scenario": SCENARIO, "region": REGION},
                "operation": "percent_change", "base_year": 2020, "comparison_year": 2030,
            })
        ]],
        stream_text="校准后变化率为 {{E01.value}}，原始变化率为 {{E01.original_value}}，实测校准结果 {{E01.corrected_value}}。",
    )
    corrected_done = _collect(chat.stream_answer("计算变化率", [], PROFILE_ID, basis="corrected", require_target=True))[-1][1]
    assert corrected_done["basis"] == "corrected"
    ev = corrected_done["evidence"][0]
    assert ev["value"] == pytest.approx(20.0)
    assert ev["original_value"] == pytest.approx(-20.0)
    assert ev["corrected_value"] == pytest.approx(20.0)
    assert corrected_done["answer_source"] == "validated_draft"
    assert corrected_done["provenance"]["corrections_applied"] == 1
    assert corrected_done["provenance"]["corrections"][0]["value"] == pytest.approx(57.0)
    assert (env / "agent" / "logs" / "corrections.log").is_file()

    # Second call immediately after: raw basis must have zero bleed from first call
    ScriptedLLM(
        monkeypatch,
        [[
            ("calculate_metric", {
                "result_id": "res-achieved", "section": SECTION,
                "filters": {"scenario": SCENARIO, "region": REGION},
                "operation": "percent_change", "base_year": 2020, "comparison_year": 2030,
            })
        ]],
        stream_text="原始变化率为 {{E01.value}}。",
    )
    raw_done = _collect(chat.stream_answer("计算变化率", [], PROFILE_ID, basis="raw", require_target=True))[-1][1]
    assert raw_done["basis"] == "raw"
    assert raw_done["evidence"][0]["value"] == pytest.approx(-20.0)
    assert raw_done["evidence"][0]["corrected_value"] is None
    assert raw_done["provenance"]["corrections_applied"] == 0
    assert raw_done["provenance"]["corrections"] == []


def test_template_binding_export_and_missing_template_error(env, monkeypatch):
    buf = io.BytesIO()
    doc = Document()
    doc.add_heading("省级碳排放模版", level=1)
    doc.add_paragraph("示例数值 8888 MtC 不可传给模型。")
    doc.save(buf)
    tpl = agent_assets.add_template("省级模版", "tpl.docx", buf.getvalue())

    llm = ScriptedLLM(
        monkeypatch,
        [[
            ("calculate_metric", {
                "result_id": "res-achieved", "section": SECTION,
                "filters": {"scenario": SCENARIO, "region": REGION}, "operation": "sum", "year": 2030,
            })
        ]],
        stream_text="排放量为 {{E01.value}}。",
    )
    done = _collect(chat.stream_answer("报告排放", [], PROFILE_ID, template_id=tpl["id"], require_target=True))[-1][1]
    assert done["template_id"] == tpl["id"]
    assert done["template"]["id"] == tpl["id"]
    # Exemplar values from the template must never enter model system prompts
    assert "8888" not in llm.requests[-1]["messages"][0]["content"]
    exported, filename, _ = agent_export.export_report(done["report_id"], "docx", tpl["id"])
    assert filename == f"GCAM-report-{done['report_id']}.docx" and len(exported) > 0

    err_events = _collect(chat.stream_answer("报告排放", [], PROFILE_ID, template_id="tpl_nonexistent"))
    assert err_events == [("error", {"message": "所选报告模版不存在。"})]


def test_nondata_discovery_handles_safe_and_unsafe_drafts(env, monkeypatch):
    # Safe discovery draft
    ScriptedLLM(
        monkeypatch,
        [[("list_runs", {})]],
        stream_text="当前共有运行 run-achieved（SSP3RCP45）与 run-diagnostic。",
    )
    safe_done = _collect(chat.stream_answer("帮我看看最近的模型运行记录有哪些", [], PROFILE_ID))[-1][1]
    assert safe_done["provenance"]["answer_source"] == "discovery"
    assert "run-achieved" in safe_done["answer"]
    assert safe_done["report_id"]

    # Unsafe discovery draft containing ungrounded numeric claim & target claim must fall back safely
    ScriptedLLM(
        monkeypatch,
        [[("list_runs", {})]],
        stream_text="发现运行 run-diagnostic，排放为 999 MtC，已确认达标。",
    )
    fallback_done = _collect(chat.stream_answer("帮我看看最近的模型运行记录有哪些", [], PROFILE_ID))[-1][1]
    assert fallback_done["provenance"]["answer_source"] == "discovery"
    assert "999" not in fallback_done["answer"]
    assert "run-achieved" in fallback_done["answer"]
    assert "run-diagnostic" in fallback_done["answer"]


def test_multi_result_comparison_and_input_csv_evidence(env, monkeypatch):
    rel = "energy/sichuan_input.csv"
    overlay = profiles.overlay_path(PROFILE_ID, "data", rel)
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(
        "# Title: Sichuan Input\n# Units: EJ\n# Column types: ccn\n# ----------\nregion,year,value\n四川,2025,42.5\n",
        encoding="utf-8",
    )
    ScriptedLLM(
        monkeypatch,
        [[
            ("calculate_metric", {
                "result_ids": ["res-diagnostic", "res-achieved"],
                "section": SECTION,
                "operation": "difference",
                "year": 2030,
                "filters": {"scenario": SCENARIO, "region": REGION},
            }),
            ("calculate_metric", {
                "path": rel,
                "operation": "value",
                "year": 2025,
                "filters": {"region": REGION},
            }),
        ]],
        stream_text="情景差值为 {{E01.value}}，输入参数为 {{E02.value}}。",
    )
    done = _collect(chat.stream_answer("对比两个运行结果并计算输入数值", [], PROFILE_ID, require_target=False))[-1][1]
    assert [e["id"] for e in done["evidence"]] == ["E01", "E02"]
    assert done["evidence"][0]["value"] == pytest.approx(-4.5)
    assert done["evidence"][1]["value"] == pytest.approx(42.5)
    assert done["answer_source"] == "validated_draft"
    assert {r["run_id"] for r in done["provenance"]["runs"]} == {"run-diagnostic", "run-achieved"}
    assert {r["result_id"] for r in done["provenance"]["results"]} == {"res-diagnostic", "res-achieved"}
    assert done["provenance"]["inputs"] == [
        {"path": rel, "profile_id": PROFILE_ID, "source": "overlay", "section": "Sichuan Input"}
    ]


def test_compare_results_passes_basis_and_collects_explicit_hits(env, monkeypatch):
    corr_csv = "metric,region,year,value,unit,note\nCO2 emissions by region,四川,2030,50.0,MtC,校对\n".encode("utf-8")
    agent_assets.add_correction("对比校对", "compare_corr.csv", corr_csv)

    llm = ScriptedLLM(
        monkeypatch,
        [[
            ("compare_results", {
                "result_ids": ["res-diagnostic", "res-achieved"],
                "section": SECTION,
                "group_by": "region",
            }),
            ("calculate_metric", {
                "result_id": "res-achieved",
                "section": SECTION,
                "operation": "sum",
                "year": 2030,
                "filters": {"scenario": SCENARIO, "region": REGION},
            }),
        ]],
        stream_text="结果为 {{E01.value}}。",
    )
    done = _collect(chat.stream_answer("对比结果并算 2030 年排放", [], PROFILE_ID, basis="corrected", require_target=False))[-1][1]
    compare_reply = llm.tool_replies("compare_results")[0]
    assert compare_reply["basis"] == "corrected"
    assert compare_reply["corrections_applied"] >= 2
    assert done["evidence"][0]["value"] == pytest.approx(50.0)
    # Hits come from compare_results (diagnostic + achieved 2030) and calculate_metric (achieved 2030)
    assert done["provenance"]["corrections_applied"] >= 3
    assert any(c["result_id"] == "res-diagnostic" for c in done["provenance"]["corrections"])
    assert any(c["result_id"] == "res-achieved" for c in done["provenance"]["corrections"])

