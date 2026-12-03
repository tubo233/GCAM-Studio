"""Dedicated T12b B2 tests: DPAPI secrets, chat key management, redaction, open-logs, and diagnostics export."""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config, db, hostnet
from backend.app.services import agent_assets, agent_reports, chat, diagnostic_export, diagnostics, local_secrets, profiles


def _local_client(base_url: str = "http://127.0.0.1:8765", peer: str = "127.0.0.1") -> TestClient:
    return TestClient(api.app, base_url=base_url, client=(peer, 51234))


def _install_fake_dpapi(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, bytes]] | None = None) -> None:
    """Replace Win32 DPAPI & ACL calls with deterministic offline fakes for unit/API tests."""
    prefix = b"FAKE-DPAPI-V1:"

    def fake_protect(plaintext: bytes, entropy: bytes) -> bytes:
        if calls is not None:
            calls.append(("protect", entropy))
        return prefix + entropy + b":" + plaintext[::-1]

    def fake_unprotect(ciphertext: bytes, entropy: bytes) -> bytes:
        if calls is not None:
            calls.append(("unprotect", entropy))
        expected = prefix + entropy + b":"
        if not ciphertext.startswith(expected):
            raise local_secrets.SecretUnreadableError("已保存的 Key 无法读取，请重新填写")
        return ciphertext[len(expected):][::-1]

    monkeypatch.setattr(local_secrets, "_dpapi_protect", fake_protect)
    monkeypatch.setattr(local_secrets, "_dpapi_unprotect", fake_unprotect)
    monkeypatch.setattr(local_secrets, "_restrict_path_permissions", lambda path, *, is_dir: None)


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for frame in text.strip().split("\n\n"):
        if not frame.strip():
            continue
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        if "event" in fields and "data" in fields:
            events.append((fields["event"], json.loads(fields["data"])))
    return events


# --------------------------------------------------------------------------- 1. DPAPI ctypes & slot isolation
def test_ctypes_dpapi_uses_current_user_ui_forbidden_data_blob_and_local_free(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []
    freed_ptrs: list[int] = []
    allocated_buffers: list[ctypes.Array] = []

    class FakeCrypt32:
        class CryptProtectData:
            argtypes: list = []
            restype = None

            def __new__(cls, p_in, desc, p_ent, reserved, prompt, flags, p_out):
                in_blob = ctypes.cast(p_in, ctypes.POINTER(local_secrets.DATA_BLOB)).contents
                ent_blob = ctypes.cast(p_ent, ctypes.POINTER(local_secrets.DATA_BLOB)).contents
                plain = ctypes.string_at(in_blob.pbData, in_blob.cbData)
                entropy = ctypes.string_at(ent_blob.pbData, ent_blob.cbData)
                calls.append({
                    "op": "protect",
                    "desc": desc,
                    "reserved": reserved,
                    "prompt": prompt,
                    "flags": flags,
                    "entropy": entropy,
                })
                out_bytes = b"CIPH:" + entropy + b":" + plain
                buf = (ctypes.c_ubyte * len(out_bytes)).from_buffer_copy(out_bytes)
                allocated_buffers.append(buf)
                out_blob = ctypes.cast(p_out, ctypes.POINTER(local_secrets.DATA_BLOB)).contents
                out_blob.cbData = len(out_bytes)
                out_blob.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
                return 1

        class CryptUnprotectData:
            argtypes: list = []
            restype = None

            def __new__(cls, p_in, p_desc, p_ent, reserved, prompt, flags, p_out):
                in_blob = ctypes.cast(p_in, ctypes.POINTER(local_secrets.DATA_BLOB)).contents
                ent_blob = ctypes.cast(p_ent, ctypes.POINTER(local_secrets.DATA_BLOB)).contents
                cipher = ctypes.string_at(in_blob.pbData, in_blob.cbData)
                entropy = ctypes.string_at(ent_blob.pbData, ent_blob.cbData)
                calls.append({
                    "op": "unprotect",
                    "p_desc": p_desc,
                    "reserved": reserved,
                    "prompt": prompt,
                    "flags": flags,
                    "entropy": entropy,
                })
                prefix = b"CIPH:" + entropy + b":"
                if not cipher.startswith(prefix):
                    return 0
                plain = cipher[len(prefix):]
                buf = (ctypes.c_ubyte * len(plain)).from_buffer_copy(plain)
                allocated_buffers.append(buf)
                out_blob = ctypes.cast(p_out, ctypes.POINTER(local_secrets.DATA_BLOB)).contents
                out_blob.cbData = len(plain)
                out_blob.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
                return 1

    class FakeKernel32:
        class LocalFree:
            argtypes: list = []
            restype = None

            def __new__(cls, ptr):
                if ptr:
                    freed_ptrs.append(int(ctypes.cast(ptr, ctypes.c_void_p).value or 0))
                return 0

    monkeypatch.setattr(local_secrets, "_win32_crypto_libs", lambda: (FakeCrypt32, FakeKernel32))
    monkeypatch.setattr(local_secrets, "_restrict_path_permissions", lambda path, *, is_dir: None)

    secret = "sk-fake-ctypes-roundtrip-9876"
    status = local_secrets.set_llm_key(secret)
    assert status == {"source": "saved", "state": "set", "last4": "9876", "message": "已设置 · 9876"}
    assert local_secrets.get_llm_key() == secret

    assert len(calls) == 2
    assert calls[0]["op"] == "protect"
    assert calls[0]["flags"] == 0x1  # CRYPTPROTECT_UI_FORBIDDEN (no CRYPTPROTECT_LOCAL_MACHINE)
    assert calls[0]["prompt"] is None
    assert calls[1]["op"] == "unprotect"
    assert calls[1]["flags"] == 0x1
    assert len(freed_ptrs) == 2


@pytest.mark.skipif(os.name != "nt", reason="Real Windows DPAPI and NTFS DACL test")
def test_real_windows_dpapi_and_per_user_acl_on_fabricated_secret(tmp_path: Path) -> None:
    # conftest already points GCAM_STUDIO_DATA_DIR to a pytest-owned temp directory
    fabricated = "sk-fabricated-temp-dpapi-54321"
    proxy_cred = "proxyuser:fabricated-temp-pass"

    st = local_secrets.set_llm_key(fabricated)
    assert st == {"source": "saved", "state": "set", "last4": "4321", "message": "已设置 · 4321"}
    local_secrets.set_proxy_secret(proxy_cred)

    llm_file = local_secrets._slot_path("llm_api_key")
    proxy_file = local_secrets._slot_path("proxy_secret")
    assert llm_file.is_file() and proxy_file.is_file()
    raw_llm = llm_file.read_text(encoding="utf-8")
    raw_proxy = proxy_file.read_text(encoding="utf-8")
    assert fabricated not in raw_llm and "4321" not in raw_llm
    assert proxy_cred not in raw_proxy

    assert local_secrets.get_llm_key() == fabricated
    assert local_secrets.get_proxy_secret() == proxy_cred

    # Verify restricted NTFS DACL (only current user SID has access; inheritance removed)
    icacls = subprocess.run(["icacls", str(llm_file)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert icacls.returncode == 0
    ace_lines = [line for line in icacls.stdout.splitlines() if "(F)" in line or "(R)" in line or "(M)" in line]
    assert len(ace_lines) == 1
    assert "(I)" not in icacls.stdout  # inheritance disabled

    # Swapping slot ciphertext between slots must fail due to slot validation and DPAPI entropy separation
    swapped = json.loads(raw_proxy)
    swapped["slot"] = "llm_api_key"
    llm_file.write_text(json.dumps(swapped), encoding="utf-8")
    assert local_secrets.get_llm_key() == ""
    assert local_secrets.llm_key_status()["state"] == "unreadable"
    assert local_secrets.get_proxy_secret() == proxy_cred


def test_slots_are_isolated_atomic_and_reject_plaintext_and_corruption(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-env-fallback-0001")

    # 1. Plaintext in settings.json is never used
    settings_file = config.settings_path()
    settings_data = json.loads(settings_file.read_text(encoding="utf-8"))
    settings_data["llm_api_key"] = "sk-plaintext-settings-evil"
    settings_data["proxy_secret"] = "plain-proxy-pass"
    settings_file.write_text(json.dumps(settings_data), encoding="utf-8")
    assert local_secrets.get_llm_key() == "sk-env-fallback-0001"
    assert local_secrets.get_proxy_secret() is None

    # 2. Save both slots independently
    local_secrets.set_llm_key("sk-saved-llm-abcd")
    local_secrets.set_proxy_secret("u1:p1-secret")
    assert local_secrets.get_llm_key() == "sk-saved-llm-abcd"
    assert local_secrets.get_proxy_secret() == "u1:p1-secret"
    assert list(local_secrets._secrets_dir().glob("*.tmp")) == []

    # 3. Clearing LLM slot leaves proxy slot intact, and falls back to env
    cleared = local_secrets.clear_llm_key()
    assert cleared == {"source": "environment", "state": "set", "last4": None, "message": "使用环境变量"}
    assert local_secrets.get_llm_key() == "sk-env-fallback-0001"
    assert local_secrets.get_proxy_secret() == "u1:p1-secret"

    # 4. Plaintext secret in slot file is rejected as unreadable and never downgrades to env
    llm_path = local_secrets._slot_path("llm_api_key")
    llm_path.parent.mkdir(parents=True, exist_ok=True)
    for bad_payload in (
        '{"api_key":"sk-plaintext-slot"}',
        '{"format":"plaintext","slot":"llm_api_key","value":"sk-plaintext-slot"}',
        '{"format":"gcam-studio-dpapi-v1","slot":"llm_api_key","ciphertext_b64":"not-base64!","api_key":"leak"}',
        "sk-raw-text-not-json",
    ):
        llm_path.write_text(bad_payload, encoding="utf-8")
        assert local_secrets.get_llm_key() == ""
        st = local_secrets.llm_key_status()
        assert st == {
            "source": "saved",
            "state": "unreadable",
            "last4": None,
            "message": "已保存的 Key 无法读取，请重新填写",
        }

    # 5. Corrupt proxy slot returns None without leaking plaintext
    proxy_path = local_secrets._slot_path("proxy_secret")
    proxy_path.write_text('{"value":"plain-proxy-leak"}', encoding="utf-8")
    assert local_secrets.get_proxy_secret() is None
    assert local_secrets.proxy_secret_status() == {"state": "unreadable"}
    local_secrets.clear_proxy_secret()
    assert local_secrets.proxy_secret_status() == {"state": "unset"}


def test_atomic_save_failure_preserves_existing_secret_without_plaintext_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    local_secrets.set_llm_key("sk-original-1234")
    llm_path = local_secrets._slot_path("llm_api_key")
    before_bytes = llm_path.read_bytes()

    monkeypatch.setattr(
        local_secrets,
        "_dpapi_protect",
        lambda raw, ent: (_ for _ in ()).throw(local_secrets.SecretStoreUnavailableError("无法使用本机密钥保护服务。")),
    )
    with pytest.raises(local_secrets.SecretStoreUnavailableError):
        local_secrets.set_llm_key("sk-new-attempt-9999")

    assert llm_path.read_bytes() == before_bytes
    assert local_secrets.get_llm_key() == "sk-original-1234"
    assert list(local_secrets._secrets_dir().glob("*.tmp")) == []


# --------------------------------------------------------------------------- 2. Chat Key API, immediate effect, migration, unreadable
def test_chat_key_api_lifecycle_last4_immediate_effect_and_delete_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "demo-chat")

    seen_auth: list[str] = []
    orig_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["Authorization"])
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "demo-chat"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw))
    client = _local_client()

    # Initially unset
    s0 = client.get("/api/chat/status")
    assert s0.status_code == 200
    assert s0.json()["data"] == {
        "configured": False,
        "model": "demo-chat",
        "api_key_configured": False,
        "key": {"source": "none", "state": "unset", "last4": None, "message": "未设置"},
    }

    # Empty / invalid requests rejected
    for empty_body in ({}, {"api_key": ""}, {"api_key": "   "}):
        r = client.put("/api/chat/key", json=empty_body)
        assert r.status_code == 400 and r.json()["code"] == "empty_key"
    for bad_body in ({"api_key": 123}, {"api_key": None}, {"api_key": "ok", "extra": 1}, ["x"]):
        r = client.put("/api/chat/key", json=bad_body)
        assert r.status_code == 400 and r.json()["code"] == "invalid_input"
    r_ctrl = client.put("/api/chat/key", json={"api_key": "sk-bad\r\nheader"})
    assert r_ctrl.status_code == 400 and r_ctrl.json()["code"] == "invalid_input"

    # Short key (len <= 4): last4 must be null
    r_short = client.put("/api/chat/key", json={"api_key": "abcd"})
    assert r_short.status_code == 200
    assert r_short.json()["data"] == {"source": "saved", "state": "set", "last4": None, "message": "已设置"}

    # Full key (len > 4) with whitespace trimmed, immediately effective across models & test
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-env-backup-0000")
    r_put = client.put("/api/chat/key", json={"api_key": "  sk-live-alpha-wxyz  "})
    assert r_put.status_code == 200
    assert r_put.json()["data"] == {"source": "saved", "state": "set", "last4": "wxyz", "message": "已设置 · wxyz"}
    assert "sk-live-alpha-wxyz" not in r_put.text

    # settings.json must NOT contain the saved key
    assert "sk-live-alpha-wxyz" not in config.settings_path().read_text(encoding="utf-8")

    s1 = client.get("/api/chat/status")
    assert s1.status_code == 200
    assert s1.json()["data"]["configured"] is True
    assert s1.json()["data"]["api_key_configured"] is True
    assert s1.json()["data"]["key"] == {"source": "saved", "state": "set", "last4": "wxyz", "message": "已设置 · wxyz"}
    assert "sk-live-alpha-wxyz" not in s1.text

    assert client.post("/api/chat/models", json={}).status_code == 200
    assert client.post("/api/chat/test", json={}).json()["data"]["ok"] is True
    assert seen_auth == ["Bearer sk-live-alpha-wxyz"] * 3

    # Delete falls back immediately to environment variable
    r_del = client.delete("/api/chat/key")
    assert r_del.status_code == 200
    assert r_del.json()["data"] == {"source": "environment", "state": "set", "last4": None, "message": "使用环境变量"}
    assert client.post("/api/chat/models", json={}).status_code == 200
    assert seen_auth[-1] == "Bearer sk-env-backup-0000"

    # Idempotent delete without env unset
    monkeypatch.delenv("GCAM_STUDIO_LLM_API_KEY")
    r_del2 = client.delete("/api/chat/key")
    assert r_del2.status_code == 200
    assert r_del2.json()["data"] == {"source": "none", "state": "unset", "last4": None, "message": "未设置"}
    assert client.get("/api/chat/status").json()["data"]["api_key_configured"] is False


def test_chat_key_unreadable_status_blocks_downgrade_and_store_unavailable_503(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "demo-chat")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-env-should-not-be-used")

    client = _local_client()
    assert client.put("/api/chat/key", json={"api_key": "sk-good-1234"}).status_code == 200

    # Corrupt saved ciphertext
    llm_file = local_secrets._slot_path("llm_api_key")
    llm_file.write_text('{"format":"gcam-studio-dpapi-v1","slot":"llm_api_key","ciphertext_b64":"AAAA"}', encoding="utf-8")

    # GET /api/chat/status still returns 200 with unreadable state and no env downgrade
    status_resp = client.get("/api/chat/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["data"] == {
        "configured": False,
        "model": "demo-chat",
        "api_key_configured": False,
        "key": {
            "source": "saved",
            "state": "unreadable",
            "last4": None,
            "message": "已保存的 Key 无法读取，请重新填写",
        },
    }

    # Upstream must not be called with env fallback while saved key is unreadable
    called: list[str] = []
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=httpx.MockTransport(lambda req: called.append(str(req.url)) or httpx.Response(200)), **kw),
    )
    models_resp = client.post("/api/chat/models", json={})
    assert models_resp.status_code == 400
    assert models_resp.json()["code"] == "llm_config"
    assert "无法读取" in models_resp.json()["detail"]

    test_resp = client.post("/api/chat/test", json={})
    assert test_resp.status_code == 200
    assert test_resp.json()["data"] == {
        "ok": False,
        "stage": "config",
        "message": "已保存的 Key 无法读取，请重新填写。",
    }
    assert client.post("/api/chat", json={"question": "hello"}).status_code == 400
    assert called == []

    # DPAPI write failure -> 503 secret_store_unavailable
    monkeypatch.setattr(
        local_secrets,
        "_dpapi_protect",
        lambda raw, ent: (_ for _ in ()).throw(local_secrets.SecretStoreUnavailableError("无法使用本机密钥保护服务。")),
    )
    r_503 = client.put("/api/chat/key", json={"api_key": "sk-new-secret-value"})
    assert r_503.status_code == 503
    assert r_503.json()["code"] == "secret_store_unavailable"
    assert "sk-new-secret-value" not in r_503.text

    # Delete recovers from unreadable state and falls back to env
    r_del = client.delete("/api/chat/key")
    assert r_del.status_code == 200
    assert r_del.json()["data"]["source"] == "environment"
    assert local_secrets.get_llm_key() == "sk-env-should-not-be-used"

    # Delete failure -> 503 secret_store_unavailable
    monkeypatch.setattr(
        local_secrets,
        "_clear_slot",
        lambda slot: (_ for _ in ()).throw(local_secrets.SecretStoreUnavailableError("无法更新本机密钥存储。")),
    )
    r_del_503 = client.delete("/api/chat/key")
    assert r_del_503.status_code == 503
    assert r_del_503.json()["code"] == "secret_store_unavailable"


def test_secrets_survive_data_dir_migration_and_stay_in_bootstrap_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    client = _local_client()

    bootstrap_dir = config.settings_path().parent
    old_data = config.PATHS.data
    assert old_data.resolve() == bootstrap_dir.resolve()

    # Seed real Studio data payload + model dir so PUT /api/settings runs real migrate_data_dir
    model_dir = tmp_path / "gcam-model"
    (model_dir / "exe").mkdir(parents=True, exist_ok=True)
    # Synthetic PE32+ header for the real x64 component check. Never executed.
    header = bytearray(0x178)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 0x80)
    header[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<HHIIIHH", header, 0x84, 0x8664, 1, 0, 0, 0, 0xF0, 0x0022)
    struct.pack_into("<H", header, 0x98, 0x020B)
    (model_dir / "exe" / "gcam.exe").write_bytes(header)
    baseline = model_dir / "input" / "gcamdata" / "xml"
    baseline.mkdir(parents=True)
    (baseline / "modeltime.xml").write_text(
        "<scenario><modeltime><start-year>1975</start-year><end-year>2100</end-year></modeltime></scenario>",
        encoding="utf-8",
    )
    (model_dir / "output" / "modelinterface").mkdir(parents=True, exist_ok=True)
    (model_dir / "output" / "modelinterface" / "ModelInterface.jar").write_bytes(b"jar")
    model_validity = config.validate_gcam_root(model_dir)
    assert model_validity["usable"], model_validity["checks"]
    select_model = client.put("/api/settings", json={"gcam_root": str(model_dir)})
    assert select_model.status_code == 200, select_model.json()

    (old_data / "profiles" / "p1").mkdir(parents=True, exist_ok=True)
    (old_data / "profiles" / "p1" / "profile.json").write_text('{"id":"p1","name":"P1"}', encoding="utf-8")
    (old_data / "logs").mkdir(parents=True, exist_ok=True)
    (old_data / "logs" / "studio.log").write_text("boot", encoding="utf-8")

    # Save both LLM key and B1 proxy secret
    assert client.put("/api/chat/key", json={"api_key": "sk-migrate-keep-7788"}).status_code == 200
    local_secrets.set_proxy_secret("proxyuser:migratedpass")
    secret_files = [bootstrap_dir / "secrets" / name for name in ("llm_api_key.json", "proxy_secret.json")]
    encrypted_before = {path: path.read_bytes() for path in secret_files}
    migration_payload = {
        rel: (old_data / rel).read_bytes() for rel in ("profiles/p1/profile.json", "logs/studio.log")
    }

    new_data = tmp_path / "migrated-studio-data"
    mig_resp = client.put("/api/settings", json={"data_dir": str(new_data)})
    assert mig_resp.status_code == 200
    assert mig_resp.json()["data"]["migration"] == {"from": str(old_data), "to": str(new_data)}

    # Secrets must stay in bootstrap_dir and NOT be moved into new_data
    assert (bootstrap_dir / "secrets" / "llm_api_key.json").is_file()
    assert (bootstrap_dir / "secrets" / "proxy_secret.json").is_file()
    assert not (new_data / "secrets").exists()
    assert config.PATHS.data == new_data
    assert (new_data / "profiles" / "p1" / "profile.json").is_file()
    assert {rel: (new_data / rel).read_bytes() for rel in migration_payload} == migration_payload
    assert {path: path.read_bytes() for path in encrypted_before} == encrypted_before
    persisted_settings = config.settings_path().read_text(encoding="utf-8")
    assert "sk-migrate-keep-7788" not in persisted_settings
    assert "proxyuser:migratedpass" not in persisted_settings

    # Immediately readable after migration
    assert local_secrets.get_llm_key() == "sk-migrate-keep-7788"
    assert local_secrets.get_proxy_secret() == "proxyuser:migratedpass"
    st = client.get("/api/chat/status")
    assert st.status_code == 200
    assert st.json()["data"]["key"]["last4"] == "7788"


# --------------------------------------------------------------------------- 3. Auth, LAN & cross-origin enforcement
def test_lan_spoof_and_cross_origin_rejected_across_b2_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: [
        hostnet._AdapterInfo(
            name="以太网",
            description="Realtek PCIe GbE",
            if_type=6,
            oper_up=True,
            has_mac=True,
            ipv4_unicast=("192.168.1.20",),
            ipv6_unicast=(),
            ipv4_gateways=("192.168.1.1",),
            ipv6_gateways=(),
            dns_servers=("8.8.8.8",),
            ipv4_metric=25,
        )
    ])
    hostnet.clear_network_cache()
    monkeypatch.setattr(diagnostic_export.subprocess, "Popen", lambda *a, **kw: pytest.fail("Explorer must not launch"))

    spoof_headers = {
        "Host": "127.0.0.1:8765",
        "Origin": "http://localhost:5173",
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "Forwarded": "for=127.0.0.1;host=localhost",
    }
    remote = _local_client(base_url="http://127.0.0.1:8765", peer="192.168.1.99")

    assert remote.get("/api/chat/status", headers=spoof_headers).status_code == 403
    assert remote.put("/api/chat/key", json={"api_key": "sk-evil"}, headers=spoof_headers).status_code == 403
    assert remote.delete("/api/chat/key", headers=spoof_headers).status_code == 403

    r_logs_remote = remote.post("/api/maintenance/open-logs", json={}, headers=spoof_headers)
    assert r_logs_remote.status_code == 403 and r_logs_remote.json()["code"] == "local_only"
    r_diag_remote = remote.get("/api/diagnostics/export", headers=spoof_headers)
    assert r_diag_remote.status_code == 403 and r_diag_remote.json()["code"] == "local_only"

    # Host via LAN NIC URL is still the local computer, so it keeps the local
    # configuration permission.
    lan_host_client = _local_client(base_url="http://192.168.1.20:8765", peer="192.168.1.20")
    assert lan_host_client.get("/api/chat/status").status_code == 200
    assert lan_host_client.put("/api/chat/key", json={"api_key": "sk-local-nic"}).status_code == 200
    assert lan_host_client.delete("/api/chat/key").status_code == 200

    # Untrusted Host header blocked on maintenance/diagnostics too
    untrusted_host = _local_client(base_url="http://evil.example:8765", peer="127.0.0.1")
    assert untrusted_host.post("/api/maintenance/open-logs", json={}).status_code == 403
    assert untrusted_host.get("/api/diagnostics/export").status_code == 403

    # Cross-origin / cross-site headers rejected even from 127.0.0.1
    local = _local_client()
    for bad_headers in (
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://192.168.1.20:5173"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "cross-site"},
        {"Referer": "https://evil.example/attack.html"},
    ):
        assert local.put("/api/chat/key", json={"api_key": "sk-evil"}, headers=bad_headers).status_code == 403
        assert local.delete("/api/chat/key", headers=bad_headers).status_code == 403
        if bad_headers != {"Origin": "http://192.168.1.20:5173"}:
            assert local.post("/api/maintenance/open-logs", json={}, headers=bad_headers).status_code == 403
            assert local.get("/api/diagnostics/export", headers=bad_headers).status_code == 403


# --------------------------------------------------------------------------- 4. Fixed Studio logs opener
def test_open_logs_opens_only_fixed_directory_with_mocked_explorer(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name != "nt":
        pytest.skip("Explorer launch is Windows-only")

    launched: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kwargs):
        launched.append((list(cmd), dict(kwargs)))
        return SimpleNamespace(pid=1234)

    monkeypatch.setattr(diagnostic_export.subprocess, "Popen", fake_popen)
    client = _local_client()

    # Rejects client-supplied paths or unexpected parameters
    r_bad = client.post("/api/maintenance/open-logs", json={"path": r"C:\Windows\System32"})
    assert r_bad.status_code == 400 and r_bad.json()["code"] == "invalid_input"
    assert launched == []

    # Opens fixed PATHS.logs without shell=True
    r_ok = client.post("/api/maintenance/open-logs", json={}, headers={"Origin": "http://127.0.0.1:5173", "Sec-Fetch-Site": "same-site"})
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ok": True, "data": {"opened": True}}
    assert len(launched) == 1
    cmd, kwargs = launched[0]
    assert Path(cmd[0]).name.lower() == "explorer.exe"
    assert Path(cmd[1]).resolve() == config.PATHS.logs.resolve()
    assert not kwargs.get("shell", False)

    # Refuses symlink/reparse point logs directory
    monkeypatch.setattr(diagnostic_export, "_is_link_or_reparse", lambda p: p == config.PATHS.logs)
    r_reparse = client.post("/api/maintenance/open-logs", json={})
    assert r_reparse.status_code == 500 and r_reparse.json() == {"detail": "无法打开本机日志目录。", "code": "open_failed"}

    # Popen error -> 500 open_failed without leaking path/exception
    monkeypatch.setattr(diagnostic_export, "_is_link_or_reparse", lambda p: False)
    monkeypatch.setattr(
        diagnostic_export.subprocess,
        "Popen",
        lambda *a, **kw: (_ for _ in ()).throw(OSError(r"C:\SecretUser\explorer failed")),
    )
    r_err = client.post("/api/maintenance/open-logs", json={})
    assert r_err.status_code == 500 and r_err.json() == {"detail": "无法打开本机日志目录。", "code": "open_failed"}
    assert "SecretUser" not in r_err.text


# --------------------------------------------------------------------------- 5. Allowlist Diagnostic Export
def test_diagnostics_export_strict_allowlist_excludes_all_personal_and_secret_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fake_dpapi(monkeypatch)
    canary_user = "CanaryWinUser_991"
    canary_host = "CANARY-HOST-778"
    canary_profile_id = "canary-profile-id-442"
    canary_profile_name = "机密情景-CanaryScenario"
    canary_run_id = "canary-run-id-883"
    canary_report_id = "rep-canary-554"
    canary_key = "sk-canary-secret-key-tail99"
    canary_key_tail = "il99"
    canary_proxy_cred = "canaryproxyuser:canaryproxypass"
    canary_proxy_host = "proxy.canary-internal.invalid"
    canary_llm_host = "llm.canary-internal.invalid"
    canary_log_line = "CANARY_RAW_LOG_ENTRY_SECRET"
    canary_chat_line = "CANARY_CHAT_QUESTION_DATA"

    monkeypatch.setattr(platform, "node", lambda: canary_host)
    monkeypatch.setenv("USERNAME", canary_user)

    fake_home = tmp_path / canary_user
    fake_model = fake_home / "SecretModelDir"
    fake_data = fake_home / "SecretDataDir"
    fake_java = fake_home / "jdk-21" / "bin" / "java.exe"
    fake_r = fake_home / "R-4.4.0" / "bin" / "Rscript.exe"
    fake_java.parent.mkdir(parents=True, exist_ok=True)
    fake_r.parent.mkdir(parents=True, exist_ok=True)
    fake_java.write_bytes(b"java")
    fake_r.write_bytes(b"rscript")
    (fake_model / "exe").mkdir(parents=True, exist_ok=True)
    (fake_model / "exe" / "gcam.exe").write_bytes(b"gcam")
    (fake_model / "input" / "gcamdata" / "xml").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config.SETTINGS, "gcam_root", str(fake_model))
    monkeypatch.setattr(config.SETTINGS, "data_dir", str(fake_data))
    monkeypatch.setattr(config.SETTINGS, "java", str(fake_java))
    monkeypatch.setattr(config.SETTINGS, "rscript", str(fake_r))
    monkeypatch.setattr(config.SETTINGS, "llm_base_url", f"https://{canary_llm_host}/v1")
    monkeypatch.setattr(config.SETTINGS, "llm_model", "canary-private-model")

    monkeypatch.setattr(config.SETTINGS, "download_proxy", f"http://{canary_proxy_host}:8080")
    monkeypatch.setattr(config.SETTINGS, "download_cache_dir", str(fake_home / "Cache"))
    monkeypatch.setattr(config.SETTINGS, "download_strategy", "auto")

    config.PATHS.__init__(config.SETTINGS)
    config.PATHS.ensure()
    db.init_db()

    # Seed profile, run, report, logs, chat template
    (config.PATHS.profiles / canary_profile_id / "runs" / canary_run_id).mkdir(parents=True, exist_ok=True)
    (config.PATHS.profiles / canary_profile_id / "profile.json").write_text(
        json.dumps({"id": canary_profile_id, "name": canary_profile_name}), encoding="utf-8"
    )
    (config.PATHS.profiles / canary_profile_id / "runs" / canary_run_id / "manifest.json").write_text(
        json.dumps({"run_id": canary_run_id, "profile_id": canary_profile_id, "status": "success"}),
        encoding="utf-8",
    )
    (config.PATHS.logs / "studio.log").write_text(canary_log_line, encoding="utf-8")
    (agent_assets.agent_root() / "reports").mkdir(parents=True, exist_ok=True)
    (agent_assets.agent_root() / "reports" / f"{canary_report_id}.json").write_text(
        json.dumps({"report_id": canary_report_id, "question": canary_chat_line}), encoding="utf-8"
    )

    local_secrets.set_llm_key(canary_key)
    local_secrets.set_proxy_secret(canary_proxy_cred)

    # Plant path-bearing raw messages inside tool_checks() to verify they are NOT copied
    monkeypatch.setattr(
        diagnostics,
        "tool_checks",
        lambda force=False: {
            "java_ok": True,
            "rscript_ok": False,
            "java_message": f"Java OK at {fake_java}",
            "rscript_message": f"找不到 Rscript：{fake_r}",
            "r_version": None,
            "r_recommended": "4.4.0",
            "r_version_status": "unknown",
        },
    )

    class _FakeBindSock:
        def getsockname(self):
            return ("0.0.0.0", 8765)

    hostnet.record_runtime_bind(
        requested_host="0.0.0.0",
        requested_port=8765,
        sockets=[_FakeBindSock()],
    )
    try:
        resp = _local_client().get(
            "/api/diagnostics/export",
            headers={"Origin": "http://127.0.0.1:5173", "Sec-Fetch-Site": "same-site"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/json")
        assert resp.headers["content-disposition"] == 'attachment; filename="gcam-studio-diagnostics.json"'

        raw = resp.text
        for forbidden in (
            canary_user,
            canary_host,
            canary_profile_id,
            canary_profile_name,
            canary_run_id,
            canary_report_id,
            canary_key,
            canary_key_tail,
            canary_proxy_cred,
            canary_proxy_host,
            canary_llm_host,
            canary_log_line,
            canary_chat_line,
            "canary-private-model",
            "SecretModelDir",
            "SecretDataDir",
            str(fake_home),
        ):
            assert forbidden not in raw, f"Forbidden canary leaked in diagnostic export: {forbidden}"

        body = resp.json()
        assert body["schema_version"] == 1
        assert body["tools"]["java_ok"] is True
        assert body["tools"]["rscript_ok"] is False
        assert body["tools"]["r_recommended"] == "4.4.0"
        assert body["paths"] == {
            "model": "<MODEL>",
            "data": "<DATA>",
            "logs": "<DATA>/logs",
            "java": "<JAVA>/bin/java.exe",
            "rscript": "<R>/bin/Rscript.exe",
            "download_cache": "<DOWNLOAD_CACHE>",
        }
        assert body["chat"]["key_source"] == "saved"
        assert body["chat"]["key_state"] == "set"
        assert "last4" not in body["chat"]
        assert body["settings"]["download_strategy"] == "auto"
        assert body["settings"]["download_proxy_configured"] is True
        assert body["settings"]["download_proxy_has_credentials"] is True
        assert body["network"] == {"lan_enabled": True, "bind_mode": "lan"}
        assert body["counts"]["profiles"] == 1
        assert body["counts"]["runs"] == 1
        assert "R 未就绪" in body["warnings"]
        assert "缺少 ModelInterface.jar" in body["warnings"]

        # Unreadable key surfaces safe static warning in diagnostics
        local_secrets._slot_path("llm_api_key").write_text("corrupt", encoding="utf-8")
        resp_unreadable = _local_client().get("/api/diagnostics/export")
        assert resp_unreadable.status_code == 200
        u_body = resp_unreadable.json()
        assert u_body["chat"]["key_state"] == "unreadable"
        assert "已保存的 AI Key 无法读取" in u_body["warnings"]

        # Internal failure returns 500 diagnostics_error without leaking raw error
        monkeypatch.setattr(
            diagnostics,
            "tool_checks",
            lambda force=False: (_ for _ in ()).throw(RuntimeError(f"leaked path {fake_home}")),
        )
        err_resp = _local_client().get("/api/diagnostics/export")
        assert err_resp.status_code == 500
        assert err_resp.json() == {"detail": "生成诊断文件失败。", "code": "diagnostics_error"}
        assert canary_user not in err_resp.text
    finally:
        hostnet.clear_runtime_bind()


# --------------------------------------------------------------------------- 6. /api/chat/test & streaming redaction
@pytest.mark.parametrize(
    "status_code,body",
    [
        (401, {"error": {"message": "Invalid API key Bearer sk-secret-key-9999"}}),
        (403, {"error": {"message": "Forbidden for key sk-secret-key-9999"}}),
        (429, {"error": {"message": "Rate limit hit sk-secret-key-9999"}}),
        (500, {"error": {"message": "Backend trace http://proxyu:proxyp@proxy.internal:8080?token=rawtok"}}),
        (400, {"error": {"message": "Rejected Bearer sk-secret-key-9999 raw_provider_secret_xyz"}}),
    ],
)
def test_chat_test_and_streaming_errors_never_leak_bearer_or_provider_body_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status_code: int, body: dict
) -> None:
    _install_fake_dpapi(monkeypatch)
    secret_key = "sk-secret-key-9999"
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "demo-chat")
    local_secrets.set_llm_key(secret_key)
    local_secrets.set_proxy_secret("proxyu:proxyp")

    orig_client = httpx.AsyncClient

    # 1. /api/chat/test upstream error
    def test_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "demo-chat"}]})
        return httpx.Response(status_code, json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(test_handler), **kw))
    with caplog.at_level(logging.DEBUG):
        r_test = _local_client().post("/api/chat/test", json={})
    assert r_test.status_code == 200
    assert r_test.json()["data"]["ok"] is False
    for forbidden in (secret_key, "Bearer ", "proxyp", "rawtok", "raw_provider_secret_xyz", "Backend trace", "Invalid API key"):
        assert forbidden not in r_test.text
        assert forbidden not in caplog.text

    # 2. /api/chat phase-1 error
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=httpx.MockTransport(lambda req: httpx.Response(status_code, json=body)), **kw),
    )
    with caplog.at_level(logging.DEBUG):
        r_stream1 = _local_client().post("/api/chat", json={"question": "列出运行"})
    assert r_stream1.status_code == 200
    events1 = _parse_sse(r_stream1.text)
    assert events1[-1][0] == "error"
    for forbidden in (secret_key, "Bearer ", "proxyp", "rawtok", "raw_provider_secret_xyz"):
        assert forbidden not in r_stream1.text
        assert forbidden not in caplog.text

    # 3. /api/chat phase-2 streaming error
    step = 0

    def stream_phase2_fail(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        req_body = json.loads(request.content)
        if not req_body.get("stream"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {"name": "list_runs", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(status_code, json=body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(stream_phase2_fail), **kw))
    r_stream2 = _local_client().post("/api/chat", json={"question": "有哪些模型运行？"})
    assert r_stream2.status_code == 200
    events2 = _parse_sse(r_stream2.text)
    assert events2[-1][0] == "error"
    for forbidden in (secret_key, "Bearer ", "proxyp", "rawtok", "raw_provider_secret_xyz"):
        assert forbidden not in r_stream2.text


def test_chat_test_and_stream_transport_exceptions_never_leak_proxy_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_dpapi(monkeypatch)
    secret_key = "sk-transport-secret-5555"
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "demo-chat")
    local_secrets.set_llm_key(secret_key)

    orig_client = httpx.AsyncClient

    def boom_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed via http://puser:ppass@proxy.local:8080 bearer={secret_key}", request=request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(boom_handler), **kw))
    r_test = _local_client().post("/api/chat/test", json={})
    assert r_test.status_code == 200
    assert r_test.json()["data"]["ok"] is False and r_test.json()["data"]["stage"] == "connect"
    assert "ppass" not in r_test.text and secret_key not in r_test.text

    r_chat = _local_client().post("/api/chat", json={"question": "hello"})
    assert r_chat.status_code == 200
    events = _parse_sse(r_chat.text)
    assert events[-1][0] == "error"
    assert "ppass" not in r_chat.text and secret_key not in r_chat.text
