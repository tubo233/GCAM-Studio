from __future__ import annotations

import argparse
import os
import socket
import sys
from typing import Any

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

if __package__ == "backend":
    from .app.hostnet import (
        clear_runtime_bind,
        lan_ipv4_addresses,
        primary_lan_ipv4,
        record_runtime_bind,
    )
    from .app.main import app
else:
    # PyInstaller / direct script entry point: make the backend package importable as `app`.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from app.hostnet import (  # noqa: E402
        clear_runtime_bind,
        lan_ipv4_addresses,
        primary_lan_ipv4,
        record_runtime_bind,
    )
    from app.main import app  # noqa: E402

import uvicorn  # noqa: E402


def _format_url(host: str, port: int) -> str:
    shown = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{shown}:{port}"


def _fallback_startup_network(host: str, port: int) -> dict[str, Any]:
    clean = (host or "").strip()
    if clean in {"127.0.0.1", "localhost", "::1"}:
        return {
            "bind_host": "::1" if clean == "::1" else "127.0.0.1",
            "bind_port": port,
            "lan_urls": [],
            "local_ipv4": lan_ipv4_addresses(),
            "lan_enabled": False,
        }
    if clean == "0.0.0.0":
        primary = primary_lan_ipv4()
        addresses = lan_ipv4_addresses()
        ordered = ([primary] if primary else []) + [ip for ip in addresses if ip != primary]
        return {
            "bind_host": "0.0.0.0",
            "bind_port": port,
            "lan_urls": [f"http://{ip}:{port}" for ip in ordered],
            "local_ipv4": ordered,
            "lan_enabled": True,
        }
    if clean == "::":
        return {
            "bind_host": "::",
            "bind_port": port,
            "lan_urls": [],
            "local_ipv4": lan_ipv4_addresses(),
            "lan_enabled": True,
        }
    return {
        "bind_host": clean,
        "bind_port": port,
        "lan_urls": [_format_url(clean, port)] if clean else [],
        "local_ipv4": lan_ipv4_addresses(),
        "lan_enabled": bool(clean),
    }


def print_startup(host: str, port: int, network: dict[str, Any] | None = None) -> None:
    info = network if network is not None else _fallback_startup_network(host, port)
    bind_host = str(info.get("bind_host") or host)
    bind_port = int(info["bind_port"]) if info.get("bind_port") is not None else port
    lan_enabled = bool(info.get("lan_enabled"))
    lan_urls = list(info.get("lan_urls") or [])

    print("GCAM-China Studio 已启动", flush=True)
    if not lan_enabled:
        shown = "127.0.0.1" if bind_host in {"127.0.0.1", "localhost"} else bind_host
        print(f"  仅本机    {_format_url(shown, bind_port)}", flush=True)
    elif bind_host == "0.0.0.0" or (bind_host == "::" and lan_urls):
        print(f"  本机访问  http://127.0.0.1:{bind_port}", flush=True)
        if lan_urls:
            print(f"  同事访问  {lan_urls[0]}", flush=True)
            for url in lan_urls[1:]:
                print(f"  其他网卡  {url}", flush=True)
        else:
            print("  局域网    没有发现可用的 IPv4 地址", flush=True)
        print(f"若 Windows 弹出防火墙提示，请允许专用网络访问端口 {bind_port}。", flush=True)
    elif bind_host == "::":
        print(f"  本机访问  http://[::1]:{bind_port}", flush=True)
        print("  局域网    仅监听 IPv6（不能据此推断 IPv4 可达）", flush=True)
    else:
        if lan_urls:
            for idx, url in enumerate(lan_urls):
                label = "同事访问" if idx == 0 else "其他网卡"
                print(f"  {label}  {url}", flush=True)
        else:
            print(f"  监听地址  {_format_url(bind_host, bind_port)}", flush=True)
        print(f"若 Windows 弹出防火墙提示，请允许专用网络访问端口 {bind_port}。", flush=True)
    print("按 Ctrl+C 停止。", flush=True)


class StudioServer(uvicorn.Server):
    """Uvicorn server that records confirmed bound sockets for /api/health."""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        bound_sockets = [
            sock
            for srv in getattr(self, "servers", []) or []
            for sock in (getattr(srv, "sockets", None) or [])
        ]
        info = record_runtime_bind(
            requested_host=self.config.host,
            requested_port=self.config.port,
            sockets=bound_sockets,
        )
        print_startup(
            info["bind_host"] or self.config.host,
            info["bind_port"] if info["bind_port"] is not None else self.config.port,
            network=info,
        )

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        try:
            await super().shutdown(sockets=sockets)
        finally:
            clear_runtime_bind()


def build_server(host: str = "127.0.0.1", port: int = 8765) -> StudioServer:
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        access_log=False,
        proxy_headers=False,
    )
    config.load_app()
    return StudioServer(config=config)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)
    server = build_server(host=args.host, port=args.port)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        clear_runtime_bind()
    if not server.started:
        sys.exit(3)


if __name__ == "__main__":
    main()
