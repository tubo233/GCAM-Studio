from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import httpx
from docx import Document
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config
from backend.app.services import agent_reports, chat, profiles


def local_client():
    return TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events = []
    for frame in text.strip().split("\n\n"):
        if not frame.strip():
            continue
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        events.append((fields["event"], json.loads(fields["data"])))
    return events


def test_chat_requires_local_console_and_does_not_disclose_key(monkeypatch):
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "fixture-secret")
    untrusted = TestClient(api.app, base_url="http://untrusted.example", client=("127.0.0.1", 50000))
    assert untrusted.get("/api/chat/status").status_code == 403
    remote = TestClient(api.app, base_url="http://127.0.0.1", client=("203.0.113.10", 50000))
    assert remote.post("/api/chat", json={"question": "test"}).status_code == 403
    response = local_client().get("/api/chat/status")
    assert response.status_code == 200
    assert response.json()["data"]["api_key_configured"] is True
    assert "fixture-secret" not in response.text
    assert local_client().delete("/api/chat/template", headers={"Origin": "https://untrusted.example"}).status_code == 403


def test_docx_template_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(config.PATHS, "data", tmp_path)
    document = Document()
    document.add_paragraph("结论和数据来源")
    file = io.BytesIO()
    document.save(file)
    client = local_client()
    response = client.post("/api/chat/template", files={"file": ("example.docx", file.getvalue())})
    assert response.status_code == 200
    assert client.get("/api/chat/template").json()["data"]["content"] == "结论和数据来源"
    assert client.delete("/api/chat/template").status_code == 200
    assert client.get("/api/chat/template").json()["data"]["exists"] is False


def test_overlay_and_bounded_tools_flow_into_stream(tmp_path, monkeypatch):
    monkeypatch.setattr(config.PATHS, "data", tmp_path)
    monkeypatch.setattr(config.PATHS, "profiles", tmp_path / "profiles")
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://fixture.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "fixture")
    monkeypatch.setattr(chat.SETTINGS, "llm_max_rows", 20)
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "fixture-secret")
    rel = "energy/test.csv"
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [{"path": rel, "file_type": "csv"}]})
    overlay = profiles.overlay_path("fixture", "data", rel)
    overlay.parent.mkdir(parents=True)
    overlay.write_text("year,value\n2025,42\n", encoding="utf-8")
    (profiles.profile_dir("fixture") / "profile.json").write_text("{}", encoding="utf-8")
    captured = []

    def model(request):
        assert str(request.url) == "https://fixture.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer fixture-secret"
        body = json.loads(request.content)
        captured.append(body)
        if len(captured) == 1:
            calls = [{"id": "gc1", "type": "function", "function": {"name": "preview_input_file",
                      "arguments": json.dumps({"path": rel, "limit": 1000, "_profile_id": "wrong"})}}]
            return httpx.Response(200, json={"choices": [{"message": {"content": "tool decision", "tool_calls": calls}}]})
        if body["stream"]:
            frame = json.dumps({"choices": [{"delta": {"content": "2025 年的数据为 42。"}}]})
            return httpx.Response(200, text=f"data: {frame}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "draft"}}]})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(model), **kwargs))
    response = local_client().post("/api/chat", json={"question": "2025 年的数据？", "profile_id": "fixture"})
    assert response.status_code == 200
    assert "event: done" in response.text
    # Preview tools alone do not authorize numeric answers; the unverified draft must not leak.
    assert "2025 年的数据为 42。" not in response.text
    events = _parse_sse(response.text)
    assert events[-1][0] == "done"
    done = events[-1][1]
    assert "没有可用于回答的数值证据" in done["answer"]
    assert done["evidence"] == []
    assert done["report_id"] and agent_reports.load_report(done["report_id"])["report_id"] == done["report_id"]
    assert done["provenance"]["report_id"] == done["report_id"]
    assert "/parameters?tab=csv&file=energy%2Ftest.csv" in response.text
    threaded_messages = captured[-1]["messages"]
    assert [m["role"] for m in threaded_messages] == ["system", "user", "assistant", "tool"]
    evidence = json.loads(threaded_messages[-1]["content"])
    assert evidence["source"] == "overlay" and evidence["profile_id"] == "fixture"
    assert evidence["rows"][0]["value"] == "42"
    assert chat._tool_preview_input_file({"path": str(overlay), "_profile_id": "fixture"}) == {
        "error": "请选择清单中的 CSV 或 CSV.GZ 输入文件。"
    }


def test_nondata_discovery_answers_meaningfully(tmp_path, monkeypatch):
    monkeypatch.setattr(config.PATHS, "data", tmp_path)
    monkeypatch.setattr(config.PATHS, "profiles", tmp_path / "profiles")
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://fixture.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "fixture")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "fixture-secret")
    monkeypatch.setattr(
        chat,
        "_catalog",
        lambda: {
            "files": [
                {
                    "path": "gcam-china/L223.electricity.csv",
                    "name": "L223.electricity.csv",
                    "module": "gcam-china",
                    "module_label": "GCAM-China",
                    "title": "省级发电技术输入",
                    "units": "EJ",
                    "rows": 120,
                    "file_type": "csv",
                }
            ],
            "queries": [],
        },
    )
    step = 0

    def model(request):
        nonlocal step
        body = json.loads(request.content)
        step += 1
        if step == 1:
            calls = [{"id": "d1", "type": "function", "function": {"name": "list_input_files",
                      "arguments": json.dumps({"module": "gcam-china"})}}]
            return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": calls}}]})
        if body["stream"]:
            frame = json.dumps({"choices": [{"delta": {"content": "gcam-china 模块包含输入文件 gcam-china/L223.electricity.csv（省级发电技术输入）。"}}]})
            return httpx.Response(200, text=f"data: {frame}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(model), **kwargs))
    response = local_client().post("/api/chat", json={"question": "gcam-china 模块里有哪些输入数据文件？"})
    assert response.status_code == 200
    events = _parse_sse(response.text)
    assert events[-1][0] == "done"
    done = events[-1][1]
    assert "gcam-china/L223.electricity.csv" in done["answer"]
    assert "没有可用于回答的数值证据" not in done["answer"]
    assert done["report_id"] and agent_reports.load_report(done["report_id"])["report_id"] == done["report_id"]
    assert done["evidence"] == []
    assert done["provenance"]["answer_source"] == "discovery"
