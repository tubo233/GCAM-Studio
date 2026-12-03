"""Dedicated T12a tests for A3 network binding/health and chat model discovery."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import run_server
from backend.app import api, hostnet
from backend.app.services import chat


def _package_version() -> str:
    """版本号以仓库根目录 package.json 为准。"""
    root = Path(__file__).resolve().parents[2]
    return json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]


def test_fallback_version_matches_package_json():
    """打包 exe 时用的固定版本号必须与 package.json 一致。"""
    assert api.FALLBACK_VERSION == _package_version()



class _FakeSock:
    def __init__(self, family: int, addr: tuple, v6only: bool = True) -> None:
        self.family = family
        self._addr = addr
        self._v6only = v6only

    def getsockname(self):
        return self._addr

    def getsockopt(self, level: int, optname: int) -> int:
        if level == socket.IPPROTO_IPV6 and optname == socket.IPV6_V6ONLY:
            return 1 if self._v6only else 0
        raise OSError("unsupported")


def _adapter(
    *,
    name: str = "以太网",
    desc: str = "Realtek PCIe GbE Family Controller",
    if_type: int = 6,
    oper_up: bool = True,
    has_mac: bool = True,
    v4: tuple[str, ...] = (),
    v6: tuple[str, ...] = (),
    gw4: tuple[str, ...] = (),
    gw6: tuple[str, ...] = (),
    dns: tuple[str, ...] = (),
    metric: int = 25,
) -> hostnet._AdapterInfo:
    return hostnet._AdapterInfo(
        name=name,
        description=desc,
        if_type=if_type,
        oper_up=oper_up,
        has_mac=has_mac,
        ipv4_unicast=v4,
        ipv6_unicast=v6,
        ipv4_gateways=gw4,
        ipv6_gateways=gw6,
        dns_servers=dns,
        ipv4_metric=metric,
    )


@pytest.fixture(autouse=True)
def _clean_runtime_bind():
    hostnet.clear_runtime_bind()
    yield
    hostnet.clear_runtime_bind()


def _local_client(base_url: str = "http://127.0.0.1:8765", peer: str = "127.0.0.1") -> TestClient:
    return TestClient(api.app, base_url=base_url, client=(peer, 51234))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_get_json(url: str) -> tuple[int, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=3) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


# --------------------------------------------------------------------------- A3: hostnet / launcher / health
def test_embedded_health_keeps_existing_fields_version_and_reports_unknown_network(monkeypatch):
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: [
        _adapter(v4=("192.168.1.20",), gw4=("192.168.1.1",), dns=("192.168.1.1",)),
    ])
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "192.168.1.20")

    client = _local_client()
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()["data"]

    assert data["app"] == "GCAM-China Studio"
    assert data["version"] == _package_version()
    for key in (
        "java_ok", "rscript_ok", "java_message", "rscript_message",
        "home", "gcam_root", "gcam_root_exists", "gcam_exe", "gcam_exe_exists",
        "java", "java_exists", "rscript", "rscript_exists",
        "model_interface", "model_interface_exists", "profiles", "can_edit_settings",
    ):
        assert key in data
    assert data["can_edit_settings"] is True
    assert data["network"] == {
        "bind_host": None,
        "bind_port": None,
        "lan_urls": [],
        "local_ipv4": ["192.168.1.20"],
        "lan_enabled": False,
    }


def test_real_studio_server_actual_bind_and_shutdown_cycle(monkeypatch):
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: [
        _adapter(v4=("192.168.1.20",), gw4=("192.168.1.1",), dns=("8.8.8.8",)),
    ])
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "192.168.1.20")

    server = run_server.build_server(host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        bound_port = server.servers[0].sockets[0].getsockname()[1]
        assert bound_port > 0

        status, body = _http_get_json(f"http://127.0.0.1:{bound_port}/api/health")
        assert status == 200
        assert body["data"]["network"] == {
            "bind_host": "127.0.0.1",
            "bind_port": bound_port,
            "lan_urls": [],
            "local_ipv4": ["192.168.1.20"],
            "lan_enabled": False,
        }
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)

    assert hostnet.network_status()["bind_host"] is None
    assert hostnet.network_status()["bind_port"] is None


def test_run_server_cli_subprocess_reports_confirmed_bind():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", str(ROOT / "backend" / "run_server.py"), "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 15.0
        payload = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                status, body = _http_get_json(f"http://127.0.0.1:{port}/api/health")
                if status == 200:
                    payload = body["data"]
                    break
            except (OSError, urllib.error.URLError):
                time.sleep(0.15)
        assert payload is not None, f"run_server did not become ready (rc={proc.poll()})"
        assert payload["version"] == _package_version()
        assert payload["network"]["bind_host"] == "127.0.0.1"
        assert payload["network"]["bind_port"] == port
        assert payload["network"]["lan_urls"] == []
        assert payload["network"]["lan_enabled"] is False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_wildcard_bind_filters_virtual_vpn_apipa_gateway_dns_and_prioritizes_default_physical(monkeypatch):
    adapters = [
        _adapter(name="xray_tun", desc="Wintun Tunnel", if_type=53, has_mac=False, v4=("172.18.0.2",), gw4=("172.18.0.1",), dns=("172.18.0.1",), metric=0),
        _adapter(name="Tailscale", desc="Tailscale Tunnel", if_type=53, has_mac=False, v4=("100.64.0.5",), metric=5),
        _adapter(name="vEthernet (WSL)", desc="Hyper-V Virtual Ethernet Adapter", if_type=6, has_mac=True, v4=("172.25.80.1",), metric=15),
        _adapter(name="Loopback Pseudo-Interface 1", desc="Software Loopback Interface 1", if_type=24, has_mac=False, v4=("127.0.0.1",), metric=75),
        _adapter(name="蓝牙网络连接", desc="Bluetooth Device (Personal Area Network)", if_type=6, oper_up=True, has_mac=True, v4=("169.254.10.2",), metric=65),
        _adapter(name="以太网 2", desc="Intel(R) Ethernet Controller (Disconnected)", if_type=6, oper_up=False, has_mac=True, v4=("192.168.99.50",), metric=10),
        _adapter(name="WLAN", desc="Intel(R) Wi-Fi 6 AX201", if_type=71, oper_up=True, has_mac=True, v4=("192.168.2.40",), gw4=("192.168.2.1",), dns=("8.8.8.8",), metric=35),
        _adapter(name="以太网", desc="Realtek PCIe GbE Family Controller", if_type=6, oper_up=True, has_mac=True, v4=("192.168.1.20", "169.254.4.4", "192.168.1.1"), gw4=("192.168.1.1",), dns=("192.168.1.53",), metric=25),
    ]
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: adapters)
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "172.18.0.2")

    hostnet.record_runtime_bind(
        requested_host="0.0.0.0",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("0.0.0.0", 8765))],
    )
    net = _local_client().get("/api/health").json()["data"]["network"]
    assert net == {
        "bind_host": "0.0.0.0",
        "bind_port": 8765,
        "lan_urls": ["http://192.168.1.20:8765", "http://192.168.2.40:8765"],
        "local_ipv4": ["192.168.1.20", "192.168.2.40"],
        "lan_enabled": True,
    }
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "192.168.2.40")
    net2 = hostnet.network_status()
    assert net2["local_ipv4"] == ["192.168.2.40", "192.168.1.20"]
    assert net2["lan_urls"] == ["http://192.168.2.40:8765", "http://192.168.1.20:8765"]

    for non_local in ("192.168.1.1", "192.168.1.53", "8.8.8.8", "172.18.0.2", "100.64.0.5", "172.25.80.1", "192.168.99.50", "169.254.10.2"):
        assert not hostnet.is_local_client(non_local)
    assert hostnet.is_local_client("192.168.1.20")
    assert hostnet.is_local_client("192.168.2.40")


def test_wildcard_bind_with_unidentifiable_physical_nics_recommends_no_urls(monkeypatch):
    adapters = [
        _adapter(name="vEthernet (WSL)", desc="Hyper-V Virtual Ethernet Adapter", if_type=6, v4=("172.25.80.1",)),
        _adapter(name="WLAN", desc="Intel(R) Wi-Fi 6", if_type=71, v4=("169.254.12.34",)),
    ]
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: adapters)
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "")

    hostnet.record_runtime_bind(
        requested_host="0.0.0.0",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("0.0.0.0", 8765))],
    )
    assert hostnet.network_status() == {
        "bind_host": "0.0.0.0",
        "bind_port": 8765,
        "lan_urls": [],
        "local_ipv4": [],
        "lan_enabled": True,
    }


def test_specified_nic_publishes_only_matching_ipv4_and_handles_explicit_or_bad_addrs(monkeypatch):
    adapters = [
        _adapter(name="以太网", v4=("192.168.1.20",), gw4=("192.168.1.1",), dns=("8.8.8.8",), metric=25),
        _adapter(name="WLAN", desc="Intel Wi-Fi", if_type=71, v4=("10.0.0.5",), gw4=("10.0.0.1",), metric=30),
    ]
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: adapters)
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "192.168.1.20")

    hostnet.record_runtime_bind(
        requested_host="10.0.0.5",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("10.0.0.5", 8765))],
    )
    net = hostnet.network_status()
    assert net["bind_host"] == "10.0.0.5"
    assert net["bind_port"] == 8765
    assert net["lan_enabled"] is True
    assert net["lan_urls"] == ["http://10.0.0.5:8765"]
    assert net["local_ipv4"] == ["192.168.1.20", "10.0.0.5"]

    hostnet.record_runtime_bind(
        requested_host="198.51.100.42",
        requested_port=9000,
        sockets=[_FakeSock(socket.AF_INET, ("198.51.100.42", 9000))],
    )
    assert hostnet.network_status()["lan_urls"] == ["http://198.51.100.42:9000"]

    hostnet.record_runtime_bind(
        requested_host="192.168.1.1",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("192.168.1.1", 8765))],
    )
    assert hostnet.network_status()["lan_urls"] == []
    hostnet.record_runtime_bind(
        requested_host="169.254.9.9",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("169.254.9.9", 8765))],
    )
    assert hostnet.network_status()["lan_urls"] == []


def test_ipv6_single_stack_does_not_infer_ipv4_and_handles_loopback_vs_dualstack(monkeypatch, capsys):
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: [
        _adapter(v4=("192.168.1.20",), v6=("fe80::10", "fd00::20"), gw4=("192.168.1.1",), gw6=("fe80::1",)),
    ])
    monkeypatch.setattr(hostnet, "_probe_route_ipv4", lambda: "192.168.1.20")

    net = hostnet.record_runtime_bind(
        requested_host="::",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET6, ("::", 8765, 0, 0), v6only=True)],
    )
    assert net == {
        "bind_host": "::",
        "bind_port": 8765,
        "lan_urls": [],
        "local_ipv4": ["192.168.1.20"],
        "lan_enabled": True,
    }
    run_server.print_startup("::", 8765, network=net)
    printed = capsys.readouterr().out
    assert "http://127.0.0.1:8765" not in printed
    assert "192.168.1.20" not in printed
    assert "http://[::1]:8765" in printed

    dual = hostnet.record_runtime_bind(
        requested_host="::",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET6, ("::", 8765, 0, 0), v6only=False)],
    )
    assert dual["lan_enabled"] is True
    assert dual["lan_urls"] == ["http://192.168.1.20:8765"]

    v6_loop = hostnet.record_runtime_bind(
        requested_host="::1",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET6, ("::1", 8765, 0, 0), v6only=True)],
    )
    assert v6_loop["bind_host"] == "::1"
    assert v6_loop["lan_enabled"] is False
    assert v6_loop["lan_urls"] == []

    v6_ula = hostnet.record_runtime_bind(
        requested_host="fd00::20",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET6, ("fd00::20", 8765, 0, 0), v6only=True)],
    )
    assert v6_ula["lan_urls"] == ["http://[fd00::20]:8765"]
    v6_ll = hostnet.record_runtime_bind(
        requested_host="fe80::10",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET6, ("fe80::10", 8765, 0, 12), v6only=True)],
    )
    assert v6_ll["lan_urls"] == []
    assert not hostnet.is_local_client("fe80::1%12")
    assert hostnet.is_local_client("fd00::20")


def test_ipconfig_parser_handles_zh_en_gateways_dns_virtual_and_disconnected():
    sample = """
Windows IP Configuration

以太网适配器 以太网:

   连接特定的 DNS 后缀 . . . . . . . : lan
   描述. . . . . . . . . . . . . . . : Realtek PCIe GbE Family Controller
   物理地址. . . . . . . . . . . . . : AA-BB-CC-DD-EE-01
   本地链接 IPv6 地址. . . . . . . . : fe80::1234%12(首选)
   IPv4 地址 . . . . . . . . . . . . : 192.168.10.25(首选)
   子网掩码  . . . . . . . . . . . . : 255.255.255.0
   默认网关. . . . . . . . . . . . . : fe80::1%12
                                       192.168.10.1
   DNS 服务器  . . . . . . . . . . . : 192.168.10.1
                                       114.114.114.114

Ethernet adapter vEthernet (WSL):

   Description . . . . . . . . . . . : Hyper-V Virtual Ethernet Adapter
   Physical Address. . . . . . . . . : 00-15-5D-00-00-01
   IPv4 Address. . . . . . . . . . . : 172.25.0.1(Preferred)
   Subnet Mask . . . . . . . . . . . : 255.255.240.0

Wireless LAN adapter Wi-Fi:

   Media State . . . . . . . . . . . : Media disconnected
   Description . . . . . . . . . . . : Intel(R) Wi-Fi 6
   Physical Address. . . . . . . . . : AA-BB-CC-DD-EE-02
   Autoconfiguration IPv4 Address. . : 169.254.1.2(Tentative)
"""
    adapters = hostnet._parse_ipconfig(sample)
    assert len(adapters) == 3
    ranked = hostnet._ranked_physical_ipv4s(adapters)
    assert ranked == ["192.168.10.25"]
    excluded = hostnet._excluded_peer_ips(adapters)
    assert {"192.168.10.1", "114.114.114.114", "fe80::1"}.issubset(excluded)


@pytest.mark.parametrize("discovery", ["adapter", "ipconfig", "fallback"])
def test_owned_ipv4_link_local_host_enables_agent_without_configuration(monkeypatch, discovery):
    from backend.app import main

    owned = "169.254.8.20"
    other = "169.254.8.21"
    ordinary = "192.168.1.20"
    route_owned = "169.254.9.20"
    route_sources = (ordinary, route_owned) if discovery == "fallback" else (ordinary,)
    monkeypatch.setattr(hostnet, "_route_ipv4_candidates", lambda: iter(route_sources))
    monkeypatch.setattr(api, "tool_checks", lambda: {})
    if discovery == "adapter":
        monkeypatch.setattr(hostnet, "_discover_adapters", lambda: [
            _adapter(v4=(ordinary, owned), gw4=(other,)),
        ])
    elif discovery == "ipconfig":
        sample = """Ethernet adapter Ethernet:
   Description . . . . . . . . . . . : Realtek PCIe GbE Family Controller
   Physical Address. . . . . . . . . : AA-BB-CC-DD-EE-01
   IPv4 Address. . . . . . . . . . . : 192.168.1.20(Preferred)
   Autoconfiguration IPv4 Address. . : 169.254.8.20(Preferred)
   Default Gateway . . . . . . . . . : 169.254.8.21
"""
        monkeypatch.setattr(hostnet, "_discover_adapters", lambda: hostnet._parse_ipconfig(sample))
    else:
        monkeypatch.setattr(hostnet, "_discover_adapters", lambda: None)
        monkeypatch.setattr(hostnet.socket, "gethostname", lambda: "studio-fixture")
        monkeypatch.setattr(hostnet.socket, "getaddrinfo", lambda host, port: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", (owned, 0)),
        ])
    hostnet.clear_network_cache()
    hostnet.record_runtime_bind(
        requested_host="0.0.0.0",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("0.0.0.0", 8765))],
    )

    def check_host(host, peer, allowed, **overrides):
        base = f"http://{host}:8765"
        client = TestClient(main.app, base_url=base, client=(peer, 51234))
        headers = {"Origin": base, "Sec-Fetch-Site": "same-origin", **overrides}
        health = client.get("/api/health", headers=headers)
        assert health.status_code == 200
        data = health.json()["data"]
        assert data["can_use_agent"] is allowed
        assert data["can_configure_agent"] is False
        assert data["can_edit_settings"] is False
        assert data["network"]["local_ipv4"] == [ordinary]
        assert data["network"]["lan_urls"] == [f"http://{ordinary}:8765"]
        assert client.get("/api/agent/sessions", headers=headers).status_code == (200 if allowed else 403)
        return client, headers

    check_host(owned, "10.20.30.40", True)
    client, headers = check_host(owned, owned, True)
    assert client.put("/api/settings", headers=headers, json={}).status_code == 403
    assert client.put("/api/chat/key", headers=headers, json={}).status_code == 403
    assert client.get("/api/diagnostics/export", headers=headers).status_code == 403
    check_host(other, owned, False)
    check_host(owned, other, False, Origin=f"http://{other}:8765")
    check_host(owned, other, False, **{"Sec-Fetch-Site": "cross-site"})
    if discovery == "fallback":
        check_host(route_owned, other, True)


def test_forwarded_headers_and_nic_display_do_not_bypass_local_or_chat_permissions(monkeypatch):
    monkeypatch.setattr(hostnet, "_discover_adapters", lambda: [
        _adapter(v4=("192.168.1.20",), gw4=("192.168.1.1",), dns=("8.8.8.8",)),
    ])
    hostnet.record_runtime_bind(
        requested_host="0.0.0.0",
        requested_port=8765,
        sockets=[_FakeSock(socket.AF_INET, ("0.0.0.0", 8765))],
    )

    spoof_headers = {
        "Host": "127.0.0.1:8765",
        "Origin": "http://localhost:5173",
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
        "Forwarded": "for=127.0.0.1;host=localhost",
    }
    remote = _local_client(base_url="http://127.0.0.1:8765", peer="192.168.1.88")
    health = remote.get("/api/health", headers=spoof_headers)
    assert health.status_code == 200
    assert health.json()["data"]["can_edit_settings"] is False
    assert health.json()["data"]["network"]["lan_enabled"] is True

    assert remote.post("/api/chat/models", json={}, headers=spoof_headers).status_code == 403
    assert remote.post("/api/chat/test", json={}, headers=spoof_headers).status_code == 403
    assert remote.get("/api/chat/status", headers=spoof_headers).status_code == 403

    host_via_lan = _local_client(base_url="http://192.168.1.20:8765", peer="192.168.1.20")
    # A local user opening the Studio through one of this host's LAN addresses
    # keeps the local configuration permission.
    models_via_lan = host_via_lan.post("/api/chat/models", json={})
    assert models_via_lan.status_code == 400
    assert models_via_lan.json()["code"] == "llm_config"
    assert host_via_lan.post("/api/chat/test", json={}).status_code == 200

    local_bad_origin = _local_client(base_url="http://localhost:8765", peer="127.0.0.1")
    for bad_headers in (
        {"Origin": "https://evil.example"},
        {"Origin": "http://192.168.1.20:5173"},
        {"Origin": "null"},
        {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "cross-site"},
    ):
        assert local_bad_origin.post("/api/chat/models", json={}, headers=bad_headers).status_code == 403
        assert local_bad_origin.post("/api/chat/test", json={}, headers=bad_headers).status_code == 403


# --------------------------------------------------------------------------- A3: /api/chat/models & test_connection
def test_chat_models_works_without_selected_model_and_normalizes_trailing_slash(monkeypatch):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1///")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-test-secret-9999")
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(f"{request.method} {request.url}")
        assert request.headers["Authorization"] == "Bearer sk-test-secret-9999"
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "demo-chat", "object": "model"},
                    {"id": "demo-chat", "object": "model"},
                    {"id": "second-model", "object": "model"},
                ],
            },
        )

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw))

    for base_url, origin in (
        ("http://127.0.0.1:8765", "http://127.0.0.1:8765"),
        ("http://localhost:8765", "http://localhost:8765"),
        ("http://[::1]:8765", "http://[::1]:8765"),
    ):
        resp = _local_client(base_url=base_url).post("/api/chat/models", json={}, headers={"Origin": origin})
        assert resp.status_code == 200
        assert resp.json() == {
            "ok": True,
            "data": {
                "models": [{"id": "demo-chat"}, {"id": "second-model"}],
                "count": 2,
            },
        }
        assert "sk-test-secret-9999" not in resp.text

    resp_empty = _local_client().post("/api/chat/models")
    assert resp_empty.status_code == 200
    assert seen_urls == ["GET https://provider.invalid/v1/models"] * 4


def test_chat_models_empty_array_is_valid_empty_result(monkeypatch):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-empty-test")
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []})), **kw),
    )

    resp = _local_client().post("/api/chat/models", json={})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "data": {"models": [], "count": 0}}


def test_chat_models_config_validation_and_rejects_alternate_user_url(monkeypatch):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://saved.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-do-not-leak")

    called = []
    orig_client = httpx.AsyncClient

    def handler(req: httpx.Request):
        called.append(str(req.url))
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(handler), **kw))

    client = _local_client()
    for bad_body in (
        {"base_url": "https://attacker.invalid/v1"},
        {"llm_base_url": "https://attacker.invalid/v1"},
        {"url": "https://attacker.invalid/v1"},
        {"api_key": "override"},
        {"unknown": 1},
    ):
        r = client.post("/api/chat/models", json=bad_body)
        assert r.status_code == 400
        assert r.json() == {"detail": "请求参数无效，请检查后重试。", "code": "invalid_input"}

    r_list = client.post("/api/chat/models", json=["not-object"])
    assert r_list.status_code == 400
    assert r_list.json()["code"] == "invalid_input"

    r_raw = client.post("/api/chat/models", content=b"{bad-json", headers={"Content-Type": "application/json"})
    assert r_raw.status_code == 400
    assert r_raw.json()["code"] == "invalid_input"
    assert called == []

    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "")
    r_no_url = client.post("/api/chat/models", json={})
    assert r_no_url.status_code == 400
    assert r_no_url.json() == {"detail": "请先保存有效的接口地址和 Key。", "code": "llm_config"}

    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://saved.invalid/v1?secret=1")
    r_bad_url = client.post("/api/chat/models", json={})
    assert r_bad_url.status_code == 400
    assert r_bad_url.json()["code"] == "llm_config"

    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://saved.invalid/v1")
    monkeypatch.delenv("GCAM_STUDIO_LLM_API_KEY", raising=False)
    r_no_key = client.post("/api/chat/models", json={})
    assert r_no_key.status_code == 400
    assert r_no_key.json()["code"] == "llm_config"
    assert called == []


@pytest.mark.parametrize(
    "status_code,body,expected_code,expected_detail",
    [
        (401, {"error": {"message": "RAW_SECRET_BAD_KEY sk-secret"}}, "provider_auth", "模型服务拒绝凭据，请检查 Key。"),
        (403, {"error": {"message": "RAW_FORBIDDEN_TENANT"}}, "provider_auth", "模型服务拒绝凭据，请检查 Key。"),
        (429, {"error": {"message": "RAW_RATE_LIMIT_BODY"}}, "provider_error", "模型服务请求失败。"),
        (500, {"error": {"message": "RAW_STACK_TRACE"}}, "provider_error", "模型服务请求失败。"),
        (302, {"error": "redirect"}, "provider_error", "模型服务请求失败。"),
    ],
)
def test_chat_models_upstream_status_errors_do_not_disclose_raw_body_or_secrets(
    monkeypatch, caplog, status_code, body, expected_code, expected_detail
):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-secret-key-xyz")
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: orig_client(
            transport=httpx.MockTransport(lambda req: httpx.Response(status_code, json=body)),
            **kw,
        ),
    )

    with caplog.at_level(logging.DEBUG):
        resp = _local_client().post("/api/chat/models", json={})
    assert resp.status_code == 502
    assert resp.json() == {"detail": expected_detail, "code": expected_code}
    assert "RAW_" not in resp.text
    assert "sk-secret-key-xyz" not in resp.text
    assert "sk-secret-key-xyz" not in caplog.text


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: httpx.Response(200, text="<html>Not JSON</html>"),
        lambda: httpx.Response(200, json=["demo-chat"]),
        lambda: httpx.Response(200, json={"models": [{"id": "demo-chat"}]}),
        lambda: httpx.Response(200, json={"data": "not-a-list"}),
        lambda: httpx.Response(200, json={"data": ["demo-chat"]}),
        lambda: httpx.Response(200, json={"data": [{"id": 123}]}),
        lambda: httpx.Response(200, json={"data": [{"id": True}]}),
        lambda: httpx.Response(200, json={"data": [{}]}),
        lambda: httpx.Response(200, json={"data": [{"id": "   "}]}),
        lambda: httpx.Response(200, json={"error": {"message": "RAW_INLINE_ERROR"}}),
    ],
)
def test_chat_models_rejects_non_json_and_wrong_openai_types(monkeypatch, response_factory):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-format-test")
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=httpx.MockTransport(lambda req: response_factory()), **kw),
    )

    resp = _local_client().post("/api/chat/models", json={})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "模型列表格式不符合 OpenAI 兼容协议。", "code": "provider_format"}
    assert "RAW_INLINE_ERROR" not in resp.text


def test_chat_models_enforces_response_size_limit(monkeypatch):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-size-test")
    monkeypatch.setattr(chat, "_MAX_MODELS_RESPONSE_BYTES", 64)
    orig_client = httpx.AsyncClient
    big_json = json.dumps({"data": [{"id": "model-" + ("x" * 200)}]}).encode("utf-8")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: orig_client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=big_json)),
            **kw,
        ),
    )

    resp = _local_client().post("/api/chat/models", json={})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "模型列表格式不符合 OpenAI 兼容协议。", "code": "provider_format"}


def test_chat_models_timeout_and_transport_exceptions_hide_credentials(monkeypatch, caplog):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-ultra-secret-token")
    orig_client = httpx.AsyncClient

    def timeout_handler(req: httpx.Request):
        raise httpx.ReadTimeout("timed out with http://proxyuser:proxypass@127.0.0.1:8080?token=abc", request=req)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(timeout_handler), **kw))
    with caplog.at_level(logging.DEBUG):
        resp_to = _local_client().post("/api/chat/models", json={})
    assert resp_to.status_code == 504
    assert resp_to.json() == {"detail": "获取模型列表超时。", "code": "provider_timeout"}
    assert "proxypass" not in resp_to.text and "sk-ultra-secret-token" not in resp_to.text
    assert "proxypass" not in caplog.text and "sk-ultra-secret-token" not in caplog.text

    def conn_handler(req: httpx.Request):
        raise httpx.ConnectError("connect failed http://proxyuser:proxypass@127.0.0.1:8080", request=req)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(conn_handler), **kw))
    with pytest.raises(chat.ModelListError) as exc_info:
        asyncio.run(chat.list_models())
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert "proxypass" not in str(exc_info.value)
    assert "sk-ultra-secret-token" not in str(exc_info.value)

    resp_err = _local_client().post("/api/chat/models", json={})
    assert resp_err.status_code == 502
    assert resp_err.json() == {"detail": "模型服务请求失败。", "code": "provider_error"}
    assert "proxypass" not in resp_err.text


def test_chat_models_enforces_total_deadline_on_slow_stream(monkeypatch):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-slow-test")
    monkeypatch.setattr(chat, "_MODELS_TOTAL_TIMEOUT", 0.05)

    class _SlowResp:
        status_code = 200
        headers = {}

        async def aiter_bytes(self):
            yield b'{"data":'
            await asyncio.sleep(0.5)
            yield b'[]}'

    class _SlowStreamCtx:
        async def __aenter__(self):
            return _SlowResp()

        async def __aexit__(self, *args):
            return False

    class _SlowClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None):
            return _SlowStreamCtx()

    monkeypatch.setattr(httpx, "AsyncClient", _SlowClient)
    resp = _local_client().post("/api/chat/models", json={})
    assert resp.status_code == 504
    assert resp.json() == {"detail": "获取模型列表超时。", "code": "provider_timeout"}


def test_chat_test_preserves_existing_semantics_shape_and_minimal_completion(monkeypatch):
    monkeypatch.setattr(chat.SETTINGS, "llm_base_url", "https://provider.invalid/v1/")
    monkeypatch.setattr(chat.SETTINGS, "llm_model", "")
    monkeypatch.setenv("GCAM_STUDIO_LLM_API_KEY", "sk-conn-test")

    r_missing_model = _local_client().post("/api/chat/test", json={})
    assert r_missing_model.status_code == 200
    assert r_missing_model.json() == {
        "ok": True,
        "data": {"ok": False, "stage": "config", "message": "请填写模型名。"},
    }

    monkeypatch.setattr(chat.SETTINGS, "llm_model", "demo-chat")
    seen: list[tuple[str, str, dict | None]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, str(request.url), body))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "demo-chat"}, {"id": "other"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(ok_handler), **kw))

    r_ok = _local_client().post("/api/chat/test", json={})
    assert r_ok.status_code == 200
    assert r_ok.json() == {
        "ok": True,
        "data": {
            "ok": True,
            "stage": "done",
            "message": "连接正常，模型可用。",
            "model": "demo-chat",
            "available_models": ["demo-chat", "other"],
        },
    }
    assert seen[0] == ("GET", "https://provider.invalid/v1/models", None)
    assert seen[1][0] == "POST"
    assert seen[1][1] == "https://provider.invalid/v1/chat/completions"
    assert seen[1][2]["model"] == "demo-chat"
    assert seen[1][2]["messages"] == [{"role": "user", "content": "ping"}]
    assert seen[1][2]["stream"] is False

    def model_fail_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(404, json={"error": "not implemented"})
        return httpx.Response(400, json={"error": {"message": "unknown model"}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(model_fail_handler), **kw))
    r_model_fail = _local_client().post("/api/chat/test", json={})
    assert r_model_fail.status_code == 200
    fail_data = r_model_fail.json()["data"]
    assert fail_data["ok"] is False
    assert fail_data["stage"] == "model"
    assert fail_data["available_models"] == []
    assert "unknown model" in fail_data["message"]
