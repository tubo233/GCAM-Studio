"""B8 acceptance tests: shared LAN agent access, local-only configuration, usage logs."""
from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import api, config
from backend.app.hostnet import (
    AGENT_CLIENT_DENIED,
    AGENT_CLIENT_LAN,
    AGENT_CLIENT_LOCAL,
    classify_agent_client,
    is_trusted_server_host,
)
from backend.app.services import agent_assets, agent_reports, chat

SERVER_LAN = "192.168.1.20"
SERVER_LAN_V6 = "fd00::20"
LOCAL_IPS = {"127.0.0.1", "::1", SERVER_LAN, SERVER_LAN_V6}


@pytest.fixture(autouse=True)
def _lan_host(monkeypatch):
    """Give the process a deterministic NIC set for every B8 test."""
    monkeypatch.setattr("backend.app.hostnet.local_ip_addresses", lambda: set(LOCAL_IPS))
    yield


def local_client() -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def lan_client(peer: str = "10.20.30.40", *, host: str = SERVER_LAN, port: int = 8765) -> TestClient:
    url_host = f"[{host}]" if ":" in host else host
    return TestClient(api.app, base_url=f"http://{url_host}:{port}", client=(peer, 50000))


def public_client() -> TestClient:
    return TestClient(api.app, base_url=f"http://{SERVER_LAN}:8765", client=("203.0.113.10", 50000))


# --------------------------------------------------------------------------- address classification
@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", AGENT_CLIENT_LOCAL),
        ("127.255.255.255", AGENT_CLIENT_LOCAL),
        ("::1", AGENT_CLIENT_LOCAL),
        ("localhost", AGENT_CLIENT_LOCAL),
        ("::ffff:127.0.0.1", AGENT_CLIENT_LOCAL),
        ("10.0.0.0", AGENT_CLIENT_LAN),
        ("10.255.255.255", AGENT_CLIENT_LAN),
        ("9.255.255.255", AGENT_CLIENT_DENIED),
        ("11.0.0.0", AGENT_CLIENT_DENIED),
        ("172.16.0.0", AGENT_CLIENT_LAN),
        ("172.31.255.255", AGENT_CLIENT_LAN),
        ("172.15.255.255", AGENT_CLIENT_DENIED),
        ("172.32.0.0", AGENT_CLIENT_DENIED),
        ("192.168.0.0", AGENT_CLIENT_LAN),
        ("192.168.255.255", AGENT_CLIENT_LAN),
        ("192.167.255.255", AGENT_CLIENT_DENIED),
        ("192.169.0.0", AGENT_CLIENT_DENIED),
        ("169.254.0.0", AGENT_CLIENT_LAN),
        ("169.254.255.255", AGENT_CLIENT_LAN),
        ("169.253.255.255", AGENT_CLIENT_DENIED),
        ("169.255.0.0", AGENT_CLIENT_DENIED),
        ("fc00::", AGENT_CLIENT_LAN),
        ("fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", AGENT_CLIENT_LAN),
        ("fbff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", AGENT_CLIENT_DENIED),
        ("fe80::", AGENT_CLIENT_LAN),
        ("febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff", AGENT_CLIENT_LAN),
        ("fe7f:ffff:ffff:ffff:ffff:ffff:ffff:ffff", AGENT_CLIENT_DENIED),
        ("fec0::1", AGENT_CLIENT_DENIED),
        ("::ffff:10.1.2.3", AGENT_CLIENT_LAN),
        ("::ffff:192.168.1.5", AGENT_CLIENT_LAN),
        ("::ffff:203.0.113.5", AGENT_CLIENT_DENIED),
        ("8.8.8.8", AGENT_CLIENT_DENIED),
        ("203.0.113.10", AGENT_CLIENT_DENIED),
        ("100.64.0.1", AGENT_CLIENT_DENIED),
        ("0.0.0.0", AGENT_CLIENT_DENIED),
        ("::", AGENT_CLIENT_DENIED),
        ("224.0.0.1", AGENT_CLIENT_DENIED),
        ("ff02::1", AGENT_CLIENT_DENIED),
        ("255.255.255.255", AGENT_CLIENT_DENIED),
        ("not-an-ip", AGENT_CLIENT_DENIED),
        ("", AGENT_CLIENT_DENIED),
        (None, AGENT_CLIENT_DENIED),
    ],
)
def test_agent_client_classification_boundaries(host, expected):
    assert classify_agent_client(host, {"198.51.100.9"}) == expected


def test_agent_client_own_nic_and_mapped_local_address_are_local():
    assert classify_agent_client("10.9.8.7", {"::ffff:10.9.8.7"}) == AGENT_CLIENT_LOCAL
    assert classify_agent_client("fe80::1%12", {"fe80::1"}) == AGENT_CLIENT_LOCAL
    assert classify_agent_client("192.168.1.20", {SERVER_LAN}) == AGENT_CLIENT_LOCAL


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("LOCALHOST.", True),
        ("127.0.0.1", True),
        ("127.255.255.255", True),
        ("::1", True),
        ("0:0:0:0:0:0:0:1", True),
        ("::ffff:127.0.0.1", True),
        (SERVER_LAN, True),
        (SERVER_LAN_V6, True),
        ("::ffff:192.168.1.20", True),
        ("127.0.0.999", False),
        ("127.0.0.1.example.com", False),
        ("127.0.0.1.nip.io", False),
        ("localhost.example.com", False),
        ("192.168.1.21", False),
        ("10.20.30.40", False),
        ("169.254.7.8", False),
        ("0.0.0.0", False),
        ("unknown.example", False),
        ("not-an-ip", False),
        ("", False),
        (None, False),
    ],
)
def test_trusted_server_host_is_strict(host, expected):
    assert is_trusted_server_host(host, LOCAL_IPS) is expected


# --------------------------------------------------------------------------- health capabilities
def test_health_agent_capabilities_by_peer():
    local = local_client().get("/api/health").json()["data"]
    assert local["can_edit_settings"] is True
    assert local["can_use_agent"] is True
    assert local["can_configure_agent"] is True

    local_nic = lan_client(SERVER_LAN).get("/api/health").json()["data"]
    assert local_nic["can_edit_settings"] is True
    assert local_nic["can_use_agent"] is True
    assert local_nic["can_configure_agent"] is True

    campus = lan_client("10.20.30.40").get("/api/health").json()["data"]
    assert campus["can_edit_settings"] is False
    assert campus["can_use_agent"] is True
    assert campus["can_configure_agent"] is False

    link_local = lan_client("169.254.7.8").get("/api/health").json()["data"]
    assert link_local["can_use_agent"] is True
    assert link_local["can_configure_agent"] is False

    v6_lan = lan_client("fd12:3456::8", host=SERVER_LAN_V6).get("/api/health").json()["data"]
    assert v6_lan["can_use_agent"] is True
    assert v6_lan["can_configure_agent"] is False

    public = public_client().get("/api/health").json()["data"]
    assert public["can_edit_settings"] is False
    assert public["can_use_agent"] is False
    assert public["can_configure_agent"] is False


def test_health_host_must_be_trusted_even_for_local_peer():
    for base_url in ("http://untrusted.example:8765", "http://10.99.99.99:8765"):
        untrusted = TestClient(api.app, base_url=base_url, client=("127.0.0.1", 50000))
        data = untrusted.get("/api/health").json()["data"]
        assert data["can_use_agent"] is False, base_url
        assert data["can_configure_agent"] is False, base_url


def test_health_rejects_prefix_similar_dns_but_accepts_owned_ipv6_forms():
    for host in ("127.0.0.1.example", "localhost.example", "127.0.0.1.nip.io"):
        client = TestClient(api.app, base_url=f"http://{host}:8765", client=("127.0.0.1", 50000))
        data = client.get("/api/health").json()["data"]
        assert data["can_use_agent"] is False, host
        assert data["can_configure_agent"] is False, host

    mapped = TestClient(
        api.app,
        base_url="http://[::ffff:192.168.1.20]:8765",
        client=("192.168.1.20", 50000),
    )
    mapped_data = mapped.get("/api/health").json()["data"]
    assert mapped_data["can_use_agent"] is True
    assert mapped_data["can_configure_agent"] is True

    equivalent_v6 = TestClient(
        api.app,
        base_url="http://[0:0:0:0:0:0:0:1]:8765",
        client=("::1", 50000),
    )
    assert equivalent_v6.get("/api/health").json()["data"]["can_configure_agent"] is True
    assert equivalent_v6.get(
        "/api/agent/sessions", headers={"Origin": "http://[::1]:8765"}
    ).status_code == 200


# --------------------------------------------------------------------------- browser constraints
def test_agent_origin_scheme_host_and_port_must_match_request_host():
    client = local_client()
    assert client.get("/api/agent/sessions").status_code == 200
    for headers in (
        {"Origin": "http://127.0.0.1:8765"},
        {"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "same-origin"},
    ):
        assert client.get("/api/agent/sessions", headers=headers).status_code == 200
    for headers in (
        {"Origin": "https://127.0.0.1:8765"},
        {"Origin": "http://127.0.0.1:5173"},
        {"Origin": "http://localhost:8765"},
        {"Origin": "http://[::1]:8765"},
        {"Origin": "null"},
        {"Origin": "not a url"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "http://127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"},
    ):
        assert client.get("/api/agent/sessions", headers=headers).status_code == 403, headers


def test_agent_origin_ipv6_and_default_port_are_normalized():
    v6 = TestClient(api.app, base_url="http://[::1]:8765", client=("::1", 50000))
    assert v6.get("/api/agent/sessions", headers={"Origin": "http://[::1]:8765"}).status_code == 200
    assert v6.get("/api/agent/sessions", headers={"Origin": "http://[::1]:5173"}).status_code == 403

    default_port = TestClient(api.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    assert default_port.get("/api/agent/sessions", headers={"Origin": "http://127.0.0.1"}).status_code == 200
    assert default_port.get("/api/agent/sessions", headers={"Origin": "http://127.0.0.1:80"}).status_code == 200
    assert default_port.get("/api/agent/sessions", headers={"Origin": "https://127.0.0.1"}).status_code == 403


def test_lan_colleague_origin_must_match_the_server_lan_origin():
    client = lan_client()
    assert client.get("/api/agent/sessions", headers={"Origin": f"http://{SERVER_LAN}:8765"}).status_code == 200
    assert client.get("/api/agent/sessions", headers={"Origin": "http://10.20.30.40:8765"}).status_code == 403
    assert client.get("/api/agent/sessions", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


# --------------------------------------------------------------------------- LAN chat + usage
def _configure_chat(monkeypatch) -> None:
    monkeypatch.setattr(config.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(config.SETTINGS, "llm_model", "fixture-model")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-lan-fixture-secret")


def _mock_chat_provider(monkeypatch, handler) -> None:
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(handler), **kwargs),
    )


def _usage_entries() -> list[dict]:
    path = chat.usage_log_path()
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_usage_tracker_uses_final_snapshot_per_call_and_keeps_gaps():
    tracker = chat.UsageTracker()
    tracker.mark_call()
    assert tracker.add({"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12})
    assert tracker.add({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})
    first = tracker.snapshot()
    assert first["prompt_tokens"] == 10
    assert first["completion_tokens"] == 5
    assert first["total_tokens"] == 15  # not 12 + 15
    assert first["source"] == "upstream"
    assert first["complete"] is True
    assert first["calls"] == 1
    assert first["reported_calls"] == 1

    # A later cumulative frame that omits total_tokens must not inherit the
    # earlier total or claim completeness.
    tracker.mark_call()
    tracker.add({"prompt_tokens": 12, "completion_tokens": 3})
    partial = tracker.snapshot()
    assert partial["prompt_tokens"] == 22
    assert partial["completion_tokens"] == 8
    assert partial["total_tokens"] == 15
    assert partial["complete"] is False
    assert partial["calls"] == 2
    assert partial["reported_calls"] == 2

    # A round without any usage stays visible as a missing reported call.
    tracker.mark_call()
    missing = tracker.snapshot()
    assert missing["total_tokens"] == 15
    assert missing["complete"] is False
    assert missing["calls"] == 3
    assert missing["reported_calls"] == 2


def test_usage_tracker_instances_do_not_share_state_between_requests():
    first = chat.UsageTracker()
    second = chat.UsageTracker()
    first.mark_call()
    second.mark_call()
    first.add({"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})
    second.add({"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30})
    first.add({"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4})
    assert first.snapshot()["total_tokens"] == 4
    assert second.snapshot()["total_tokens"] == 30


def test_concurrent_chat_requests_keep_usage_isolated(monkeypatch):
    _configure_chat(monkeypatch)
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [], "queries": []})
    phase1_counts: dict[str, int] = {}
    lock = threading.Lock()

    def usage_for(question: str, phase: str) -> dict[str, int]:
        base = 2 if question == "并发甲" else 20
        if phase == "tool":
            return {"prompt_tokens": base, "completion_tokens": 1, "total_tokens": base + 1}
        if phase == "final":
            return {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        return {"prompt_tokens": base * 2, "completion_tokens": base, "total_tokens": base * 3}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        question = next(
            (str(item.get("content") or "") for item in body.get("messages", []) if item.get("role") == "user"),
            "",
        )
        if not body.get("stream"):
            with lock:
                phase1_counts[question] = phase1_counts.get(question, 0) + 1
                count = phase1_counts[question]
            if count > 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [{"message": {"content": ""}}],
                        "usage": usage_for(question, "final"),
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{
                        "message": {
                            "content": None,
                            "tool_calls": [{
                                "id": f"call-{question}",
                                "type": "function",
                                "function": {"name": "list_input_files", "arguments": "{}"},
                            }],
                        }
                    }],
                    "usage": usage_for(question, "tool"),
                },
            )
        frames = [
            {"choices": [{"delta": {"content": "没有找到符合条件的模型输入数据文件。"}}]},
            {"choices": [], "usage": usage_for(question, "stream")},
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames) + "data: [DONE]\n\n",
        )

    _mock_chat_provider(monkeypatch, handler)
    barrier = threading.Barrier(2)

    def run(client: TestClient, question: str):
        barrier.wait(timeout=10)
        return client.post("/api/chat", json={"question": question})

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        responses = [
            future.result(timeout=20)
            for future in (
                pool.submit(run, lan_client("10.20.30.40"), "并发甲"),
                pool.submit(run, lan_client("10.20.30.41"), "并发乙"),
            )
        ]
    assert [response.status_code for response in responses] == [200, 200]

    entries = {entry["ip"]: entry["usage"] for entry in _usage_entries()}
    assert entries["10.20.30.40"]["total_tokens"] == 11
    assert entries["10.20.30.40"]["complete"] is True
    assert entries["10.20.30.41"]["total_tokens"] == 83
    assert entries["10.20.30.41"]["complete"] is True


def test_lan_client_can_stream_chat_and_usage_log_contains_ip_and_upstream_totals(monkeypatch):
    _configure_chat(monkeypatch)
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [], "queries": []})
    calls = {"phase1": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("stream"):
            calls["phase1"] += 1
            if calls["phase1"] > 1:
                return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
            return httpx.Response(
                200,
                json={
                    "choices": [{
                        "message": {
                            "content": None,
                            "tool_calls": [{
                                "id": "call-list",
                                "type": "function",
                                "function": {"name": "list_input_files", "arguments": "{}"},
                            }],
                        }
                    }],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
                },
            )
        frames = [
            {"choices": [{"delta": {"content": "没有找到符合条件的模型输入数据文件。"}}]},
            {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}},
            {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}},
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames) + "data: [DONE]\n\n",
        )

    _mock_chat_provider(monkeypatch, handler)
    question = "请列出输入文件，不要写入日志。"
    response = lan_client().post("/api/chat", json={"question": question})
    assert response.status_code == 200, response.text
    events = [
        dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        for frame in response.text.strip().split("\n\n")
        if frame.strip()
    ]
    assert any(event.get("event") == "done" for event in events)
    assert calls["phase1"] == 2

    entries = _usage_entries()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["ip"] == "10.20.30.40"
    assert entry["usage"]["prompt_tokens"] == 18
    assert entry["usage"]["completion_tokens"] == 5
    assert entry["usage"]["total_tokens"] == 23
    assert entry["usage"]["source"] == "upstream"
    assert entry["usage"]["complete"] is False
    assert entry["usage"]["calls"] == 3
    assert entry["usage"]["reported_calls"] == 2
    raw_log = chat.usage_log_path().read_text(encoding="utf-8")
    assert question not in raw_log
    assert "sk-lan-fixture-secret" not in raw_log
    assert "没有找到符合条件的模型输入数据文件" not in raw_log


def test_missing_stream_usage_is_logged_as_unknown_not_zero(monkeypatch):
    _configure_chat(monkeypatch)
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [], "queries": []})
    calls = {"phase1": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("stream"):
            calls["phase1"] += 1
            if calls["phase1"] > 1:
                return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
            return httpx.Response(
                200,
                json={
                    "choices": [{
                        "message": {
                            "content": None,
                            "tool_calls": [{
                                "id": "call-list",
                                "type": "function",
                                "function": {"name": "list_input_files", "arguments": "{}"},
                            }],
                        }
                    }]
                },
            )
        frame = json.dumps({"choices": [{"delta": {"content": "未找到输入文件。"}}]}, ensure_ascii=False)
        return httpx.Response(200, text=f"data: {frame}\n\ndata: [DONE]\n\n")

    _mock_chat_provider(monkeypatch, handler)
    response = lan_client("192.168.9.9").post("/api/chat", json={"question": "只列文件"})
    assert response.status_code == 200
    entry = _usage_entries()[-1]
    assert entry["ip"] == "192.168.9.9"
    assert entry["usage"]["prompt_tokens"] is None
    assert entry["usage"]["completion_tokens"] is None
    assert entry["usage"]["total_tokens"] is None
    assert entry["usage"]["source"] == "unknown"
    assert entry["usage"]["complete"] is False
    assert entry["usage"]["calls"] == 3
    assert entry["usage"]["reported_calls"] == 0


def test_stream_partial_usage_keeps_missing_total_and_incomplete(monkeypatch):
    _configure_chat(monkeypatch)
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [], "queries": []})
    calls = {"phase1": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("stream"):
            calls["phase1"] += 1
            if calls["phase1"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [{
                            "message": {
                                "content": None,
                                "tool_calls": [{
                                    "id": "call-list",
                                    "type": "function",
                                    "function": {"name": "list_input_files", "arguments": "{}"},
                                }],
                            }
                        }],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "继续整理"}}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                },
            )
        frames = [
            {"choices": [{"delta": {"content": "没有找到符合条件的模型输入数据文件。"}}]},
            {"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames) + "data: [DONE]\n\n",
        )

    _mock_chat_provider(monkeypatch, handler)
    assert lan_client().post("/api/chat", json={"question": "部分用量"}).status_code == 200
    entry = _usage_entries()[-1]
    assert entry["usage"]["prompt_tokens"] == 15
    assert entry["usage"]["completion_tokens"] == 7
    assert entry["usage"]["total_tokens"] == 7
    assert entry["usage"]["complete"] is False
    assert entry["usage"]["calls"] == 3
    assert entry["usage"]["reported_calls"] == 3


def test_provider_without_stream_options_still_streams(monkeypatch):
    _configure_chat(monkeypatch)
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [], "queries": []})
    calls = {"phase1": 0, "stream": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("stream"):
            calls["phase1"] += 1
            if calls["phase1"] > 1:
                return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
            return httpx.Response(
                200,
                json={
                    "choices": [{
                        "message": {
                            "content": None,
                            "tool_calls": [{
                                "id": "call-list",
                                "type": "function",
                                "function": {"name": "list_input_files", "arguments": "{}"},
                            }],
                        }
                    }]
                },
            )
        calls["stream"] += 1
        if body.get("stream_options") is not None:
            return httpx.Response(400, json={"error": {"message": "unsupported field"}})
        frame = json.dumps({"choices": [{"delta": {"content": "未找到输入文件。"}}]}, ensure_ascii=False)
        return httpx.Response(200, text=f"data: {frame}\n\ndata: [DONE]\n\n")

    _mock_chat_provider(monkeypatch, handler)
    response = lan_client().post("/api/chat", json={"question": "兼容流式 usage"})
    assert response.status_code == 200
    assert "event: done" in response.text
    assert calls["stream"] == 2


def test_stream_failure_logs_usage_without_question_or_provider_body(monkeypatch):
    _configure_chat(monkeypatch)
    question = "失败路径也不要把问题写进日志"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="provider-secret-body /api/chat")

    _mock_chat_provider(monkeypatch, handler)
    response = lan_client().post("/api/chat", json={"question": question})
    assert response.status_code == 200
    assert "event: error" in response.text
    assert "provider-secret-body" not in response.text
    entry = _usage_entries()[-1]
    assert entry["ip"] == "10.20.30.40"
    assert entry["usage"]["source"] == "unknown"
    raw_log = chat.usage_log_path().read_text(encoding="utf-8")
    assert question not in raw_log
    assert "provider-secret-body" not in raw_log
    assert "sk-lan-fixture-secret" not in raw_log


def test_internal_multi_turn_usage_is_summed(monkeypatch):
    _configure_chat(monkeypatch)
    monkeypatch.setattr(chat, "_catalog", lambda: {"files": [], "queries": []})
    calls = {"phase1": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not body.get("stream"):
            calls["phase1"] += 1
            if calls["phase1"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "choices": [{
                            "message": {
                                "content": None,
                                "tool_calls": [{
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "list_input_files", "arguments": "{}"},
                                }],
                            }
                        }],
                        "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "继续整理"}}],
                    "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8},
                },
            )
        frames = [
            {"choices": [{"delta": {"content": "没有找到符合条件的模型输入数据文件。"}}]},
            {"choices": [], "usage": {"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9}},
            {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}},
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames) + "data: [DONE]\n\n",
        )

    _mock_chat_provider(monkeypatch, handler)
    assert lan_client().post("/api/chat", json={"question": "多轮"}).status_code == 200
    entry = _usage_entries()[-1]
    assert entry["usage"]["prompt_tokens"] == 19
    assert entry["usage"]["completion_tokens"] == 7
    assert entry["usage"]["total_tokens"] == 26
    assert entry["usage"]["complete"] is True
    assert entry["usage"]["calls"] == 3
    assert entry["usage"]["reported_calls"] == 3


# --------------------------------------------------------------------------- shared sessions
def test_shared_sessions_concurrent_conflict_across_lan_clients():
    first = lan_client("10.20.30.40")
    second = lan_client("10.20.30.41")
    created = first.put(
        "/api/agent/sessions/shared-lan-session",
        json={"title": "共享对话", "messages": [{"role": "user", "content": "初始"}]},
    )
    assert created.status_code == 200
    base = created.json()["data"]["updated_at"]
    assert second.get("/api/agent/sessions/shared-lan-session").json()["data"]["title"] == "共享对话"

    barrier = threading.Barrier(2)

    def attempt(client: TestClient, title: str):
        barrier.wait(timeout=10)
        return client.put(
            "/api/agent/sessions/shared-lan-session",
            json={"title": title, "messages": [{"role": "user", "content": title}], "base_updated_at": base},
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        responses = [future.result(timeout=20) for future in (
            pool.submit(attempt, first, "同事甲"),
            pool.submit(attempt, second, "同事乙"),
        )]
    assert sorted(response.status_code for response in responses) == [200, 409]
    loser = next(response for response in responses if response.status_code == 409)
    assert loser.json()["code"] == "session_conflict"
    final = first.get("/api/agent/sessions/shared-lan-session").json()["data"]
    assert final["title"] in {"同事甲", "同事乙"}
    assert [item["id"] for item in second.get("/api/agent/sessions").json()["data"]["items"]] == ["shared-lan-session"]


# --------------------------------------------------------------------------- reports
def _seed_report(title: str, value: float) -> dict:
    evidence = [{
        "id": "E01",
        "label": "测试排放",
        "section": "CO2 emissions",
        "value": value,
        "unit": "MtC",
        "year": 2030,
        "basis": "raw",
        "scope": "scenario_analysis",
        "allowed_uses": ["scenario_analysis"],
        "run_status": "success",
    }]
    report = agent_reports.create_report(
        question="列表测试问题不应出现在摘要接口",
        draft="",
        evidence=evidence,
        trace=[{"name": "calculate_metric", "args": {"section": "CO2 emissions"}}],
        basis="raw",
    )
    # Give the fixture a stable display title without depending on draft prose validation.
    report["answer"] = f"# {title}\n\n{title}摘要。"
    report_path = agent_reports._directory() / f"{report['report_id']}.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return report


def test_lan_report_list_detail_evidence_and_export_do_not_write_files(monkeypatch):
    first = _seed_report("第一份报告", 12.5)
    time.sleep(0.01)
    second = _seed_report("第二份报告", 13.5)
    monkeypatch.setattr(agent_assets, "exports_dir", lambda: (_ for _ in ()).throw(AssertionError("must not create exports")))
    client = lan_client()

    listing = client.get("/api/agent/reports")
    assert listing.status_code == 200, listing.text
    items = listing.json()["data"]["items"]
    assert [item["report_id"] for item in items[:2]] == [second["report_id"], first["report_id"]]
    assert set(items[0]) >= {
        "report_id", "created_at", "title", "summary", "template_id", "template_name",
        "basis", "require_target", "answer_source", "evidence_count", "artifact_count", "report_url",
    }
    assert items[0]["title"] == "第二份报告"
    assert items[0]["summary"]
    for item in items:
        assert not ({"answer", "evidence", "tools", "question", "path"} & set(item))
    assert str(config.PATHS.data) not in json.dumps(items, ensure_ascii=False)

    detail = client.get(f"/api/agent/reports/{first['report_id']}")
    assert detail.status_code == 200
    assert detail.json()["data"]["answer"]
    evidence = client.get(f"/api/agent/reports/{first['report_id']}/evidence/E01")
    assert evidence.status_code == 200
    assert evidence.json()["data"]["id"] == "E01"

    exported = client.post("/api/agent/export", json={"report_id": first["report_id"], "format": "xlsx", "template_id": ""})
    assert exported.status_code == 200
    assert exported.content.startswith(b"PK")
    assert exported.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    disposition = exported.headers["content-disposition"]
    assert f'filename="GCAM-report-{first["report_id"]}.xlsx"' in disposition
    assert "filename*=UTF-8''" in disposition
    assert unquote(disposition.split("filename*=UTF-8''", 1)[1]) == f"GCAM-智能体报告-{first['report_id']}.xlsx"
    assert not (config.PATHS.data / "agent" / "exports").exists()


def test_report_summary_cache_invalidates_on_mtime_size_and_data_dir_switch(tmp_path, monkeypatch):
    first_data = tmp_path / "data-a"
    second_data = tmp_path / "data-b"
    first_data.mkdir()
    second_data.mkdir()
    monkeypatch.setattr(config.PATHS, "data", first_data)
    report = _seed_report("缓存报告", 1.5)
    agent_reports.clear_report_summary_cache()

    first = agent_reports.list_reports()
    assert first[0]["title"] == "缓存报告"
    info = agent_reports._summary_from_stat.cache_info()
    second = agent_reports.list_reports()
    assert second[0]["title"] == "缓存报告"
    assert agent_reports._summary_from_stat.cache_info().hits > info.hits

    report_path = first_data / "agent" / "reports" / f"{report['report_id']}.json"
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    payload["answer"] = "# 更新后的标题\n\n新的摘要。"
    report_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    updated = agent_reports.list_reports()
    assert updated[0]["title"] == "更新后的标题"

    monkeypatch.setattr(config.PATHS, "data", second_data)
    assert agent_reports.list_reports() == []
    monkeypatch.setattr(config.PATHS, "data", first_data)
    assert agent_reports.list_reports()[0]["title"] == "更新后的标题"


# --------------------------------------------------------------------------- local-only writes
def test_lan_clients_cannot_reach_configuration_and_maintenance_endpoints(monkeypatch):
    _configure_chat(monkeypatch)
    client = lan_client()

    for path in (
        "/api/agent/corrections",
        "/api/agent/templates",
        "/api/chat/template",
    ):
        assert client.get(path).status_code == 200, path
    assert client.get("/api/chat/status").status_code == 200
    assert "key" not in client.get("/api/chat/status").json()["data"]

    assert client.post("/api/chat/test", json={}).status_code == 403
    assert client.put("/api/chat/key", json={"api_key": "sk-should-not-land"}).status_code == 403
    assert client.delete("/api/chat/key").status_code == 403
    assert client.put("/api/settings", json={"llm_model": "other"}).status_code == 403
    assert client.post(
        "/api/chat/template",
        files={"file": ("example.txt", b"content", "text/plain")},
    ).status_code == 403
    assert client.delete("/api/chat/template").status_code == 403
    assert client.post(
        "/api/agent/templates",
        files={"file": ("example.txt", b"content", "text/plain")},
    ).status_code == 403
    assert client.delete("/api/agent/templates/missing").status_code == 403
    assert client.post(
        "/api/agent/corrections",
        files={"file": ("example.csv", b"metric,region,year,value\n", "text/csv")},
    ).status_code == 403
    assert client.post("/api/agent/corrections/missing/toggle", json={"enabled": False}).status_code == 403
    assert client.delete("/api/agent/corrections/missing").status_code == 403
    assert client.get("/api/agent/corrections/log").status_code == 403
    assert client.get("/api/diagnostics/export").status_code == 403
    assert client.post("/api/maintenance/open-logs", json={}).status_code == 403


def test_lan_model_list_uses_configured_endpoint_and_never_returns_key(monkeypatch):
    _configure_chat(monkeypatch)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer sk-lan-fixture-secret"
        return httpx.Response(200, json={"data": [{"id": "only-model"}]})

    _mock_chat_provider(monkeypatch, handler)
    client = lan_client()
    response = client.post("/api/chat/models", json={})
    assert response.status_code == 200
    assert response.json()["data"] == {"models": [{"id": "only-model"}], "count": 1}
    assert "sk-lan-fixture-secret" not in response.text
    assert seen == ["https://provider.invalid/v1/models"]

    for bad in (
        {"base_url": "https://attacker.invalid/v1"},
        {"api_key": "override"},
        {"llm_base_url": "https://attacker.invalid/v1"},
    ):
        assert client.post("/api/chat/models", json=bad).status_code == 400
    assert seen == ["https://provider.invalid/v1/models"]
