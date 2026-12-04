"""Local-address checks, host NIC discovery, and one-level directory listings."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import string
import subprocess
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6 = re.compile(r"[0-9a-fA-F:]+:[0-9a-fA-F:]*")
_CACHE_SECONDS = 30.0
_cached_ips: tuple[tuple[int, ...], float, _LocalAddresses] | None = None
_MAX_ENTRIES = 4000

# Explicit ranges that may use the shared agent interface. Deliberately not
# ``is_private``: Python also classifies documentation, benchmarking, CGNAT and
# other reserved blocks as private, and those must stay outside this boundary.
_AGENT_IPV4_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
)
_AGENT_IPV6_NETWORKS = (
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
)

AGENT_CLIENT_LOCAL = "local"
AGENT_CLIENT_LAN = "lan"
AGENT_CLIENT_DENIED = "denied"

_VIRTUAL_NAME_RE = re.compile(
    r"(?:virtual|vethernet|hyper-v|vmware|virtualbox|vbox|qemu|parallels|"
    r"wsl|docker|podman|container|loopback|npcap|winpcap|km-test|"
    r"wintun|tap-win|wireguard|tailscale|zerotier|openvpn|anyconnect|"
    r"fortinet|fortissl|pulse\s+secure|sangfor|easyconnect|clash|mihomo|"
    r"sing-box|xray|v2ray|shadowsocks|nekoray|hamachi|radmin|nordlynx|"
    r"mullvad|teredo|isatap|6to4|ip-https|wan\s+miniport|wi-fi\s+direct|"
    r"bluetooth|蓝牙|vpn|tunnel)",
    re.I,
)
_VIRTUAL_TOKEN_RE = re.compile(r"(?:^|[^a-z0-9])(?:tun|tap|utun)\d*(?:$|[^a-z0-9])", re.I)

_IF_TYPE_ETHERNET = 6
_IF_TYPE_IEEE80211 = 71
_PHYSICAL_IF_TYPES = frozenset({_IF_TYPE_ETHERNET, _IF_TYPE_IEEE80211})


class HostPathError(ValueError):
    """The host file browser was given a path it should not open."""


@dataclass(frozen=True)
class _AdapterInfo:
    name: str
    description: str
    if_type: int
    oper_up: bool
    has_mac: bool
    ipv4_unicast: tuple[str, ...]
    ipv6_unicast: tuple[str, ...]
    ipv4_gateways: tuple[str, ...]
    ipv6_gateways: tuple[str, ...]
    dns_servers: tuple[str, ...]
    ipv4_metric: int = 9999


@dataclass(frozen=True)
class _LocalAddresses:
    for_local_permissions: set[str]
    link_local_ipv4: set[str]


@dataclass(frozen=True)
class _BoundSocket:
    family: int
    host: str
    port: int
    v6only: bool


@dataclass(frozen=True)
class _RuntimeBind:
    requested_host: str
    requested_port: int | None
    sockets: tuple[_BoundSocket, ...]


_bind_lock = threading.Lock()
_runtime_bind: _RuntimeBind | None = None


def normalize_client_host(host: str | None) -> str:
    text = (host or "").strip().lower()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if text.startswith("::ffff:"):
        text = text[7:]
    if "%" in text:
        text = text.split("%", 1)[0]
    return text


def _parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    text = normalize_client_host(raw)
    if not text:
        return None
    try:
        obj = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(obj, ipaddress.IPv6Address) and obj.ipv4_mapped is not None:
        return obj.ipv4_mapped
    return obj


def _usable_lan_ipv4(ip: str) -> bool:
    obj = _parse_ip(ip)
    if not isinstance(obj, ipaddress.IPv4Address):
        return False
    if obj.is_loopback or obj.is_unspecified or obj.is_link_local or obj.is_multicast or obj.is_reserved:
        return False
    first = obj.packed[0]
    return first not in (0, 127, 255)


def _is_link_local_ipv4(ip: str) -> bool:
    obj = _parse_ip(ip)
    return isinstance(obj, ipaddress.IPv4Address) and obj.is_link_local


def _usable_local_ipv6(ip: str) -> bool:
    obj = _parse_ip(ip)
    if not isinstance(obj, ipaddress.IPv6Address):
        return False
    return not (obj.is_unspecified or obj.is_multicast)


def _is_virtual_adapter(adapter: _AdapterInfo) -> bool:
    if adapter.if_type not in _PHYSICAL_IF_TYPES:
        return True
    if not adapter.has_mac:
        return True
    label = f"{adapter.name} {adapter.description}".strip()
    if not label:
        return False
    return bool(_VIRTUAL_NAME_RE.search(label) or _VIRTUAL_TOKEN_RE.search(label))


def _windows_adapters_win32() -> list[_AdapterInfo] | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        import ctypes.wintypes as w

        iphlpapi = ctypes.WinDLL("iphlpapi")
    except OSError:
        return None

    class SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", w.INT)]

    class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", w.ULONG),
        ("Flags", w.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", SOCKET_ADDRESS),
        ("PrefixOrigin", ctypes.c_int),
        ("SuffixOrigin", ctypes.c_int),
        ("DadState", ctypes.c_int),
        ("ValidLifetime", w.ULONG),
        ("PreferredLifetime", w.ULONG),
        ("LeaseLifetime", w.ULONG),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class IP_ADAPTER_ADDRESS_NODE(ctypes.Structure):
        pass

    IP_ADAPTER_ADDRESS_NODE._fields_ = [
        ("Length", w.ULONG),
        ("Flags", w.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESS_NODE)),
        ("Address", SOCKET_ADDRESS),
    ]

    class IP_ADAPTER_ADDRESSES_LH(ctypes.Structure):
        pass

    IP_ADAPTER_ADDRESSES_LH._fields_ = [
        ("Length", w.ULONG),
        ("IfIndex", w.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES_LH)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.POINTER(IP_ADAPTER_ADDRESS_NODE)),
        ("FirstMulticastAddress", ctypes.POINTER(IP_ADAPTER_ADDRESS_NODE)),
        ("FirstDnsServerAddress", ctypes.POINTER(IP_ADAPTER_ADDRESS_NODE)),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", w.DWORD),
        ("Flags", w.DWORD),
        ("Mtu", w.DWORD),
        ("IfType", w.DWORD),
        ("OperStatus", ctypes.c_int),
        ("Ipv6IfIndex", w.DWORD),
        ("ZoneIndices", w.DWORD * 16),
        ("FirstPrefix", ctypes.c_void_p),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("FirstWinsServerAddress", ctypes.c_void_p),
        ("FirstGatewayAddress", ctypes.POINTER(IP_ADAPTER_ADDRESS_NODE)),
        ("Ipv4Metric", w.ULONG),
        ("Ipv6Metric", w.ULONG),
    ]

    def decode_addr(sa_ptr: int | None) -> tuple[int, str] | None:
        if not sa_ptr:
            return None
        family = ctypes.c_ushort.from_address(sa_ptr).value
        if family == socket.AF_INET:
            raw = (ctypes.c_ubyte * 8).from_address(sa_ptr)
            return socket.AF_INET, socket.inet_ntop(socket.AF_INET, bytes(raw[4:8]))
        if family == socket.AF_INET6:
            raw = (ctypes.c_ubyte * 28).from_address(sa_ptr)
            return socket.AF_INET6, socket.inet_ntop(socket.AF_INET6, bytes(raw[8:24]))
        return None

    iphlpapi.GetAdaptersAddresses.argtypes = [
        w.ULONG,
        w.ULONG,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(w.ULONG),
    ]
    iphlpapi.GetAdaptersAddresses.restype = w.ULONG

    size = w.ULONG(16384)
    buf = ctypes.create_string_buffer(size.value)
    for _ in range(4):
        ret = iphlpapi.GetAdaptersAddresses(0, 0x0080, None, buf, ctypes.byref(size))
        if ret == 0:
            break
        if ret == 111:  # ERROR_BUFFER_OVERFLOW
            buf = ctypes.create_string_buffer(size.value)
            continue
        return None
    else:
        return None

    adapters: list[_AdapterInfo] = []
    ptr = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES_LH))
    while ptr:
        item = ptr.contents
        v4_uni: list[str] = []
        v6_uni: list[str] = []
        u_ptr = item.FirstUnicastAddress
        while u_ptr:
            u = u_ptr.contents
            # Skip invalid(0) or duplicate(2) DAD entries.
            if u.DadState not in (0, 2):
                decoded = decode_addr(u.Address.lpSockaddr)
                if decoded:
                    fam, addr = decoded
                    norm = normalize_client_host(addr)
                    if fam == socket.AF_INET and norm:
                        v4_uni.append(norm)
                    elif fam == socket.AF_INET6 and norm:
                        v6_uni.append(norm)
            u_ptr = u.Next

        v4_gw: list[str] = []
        v6_gw: list[str] = []
        g_ptr = item.FirstGatewayAddress
        while g_ptr:
            decoded = decode_addr(g_ptr.contents.Address.lpSockaddr)
            if decoded:
                fam, addr = decoded
                norm = normalize_client_host(addr)
                if fam == socket.AF_INET and norm:
                    v4_gw.append(norm)
                elif fam == socket.AF_INET6 and norm:
                    v6_gw.append(norm)
            g_ptr = g_ptr.contents.Next

        dns_list: list[str] = []
        d_ptr = item.FirstDnsServerAddress
        while d_ptr:
            decoded = decode_addr(d_ptr.contents.Address.lpSockaddr)
            if decoded:
                _, addr = decoded
                norm = normalize_client_host(addr)
                if norm:
                    dns_list.append(norm)
            d_ptr = d_ptr.contents.Next

        adapters.append(
            _AdapterInfo(
                name=str(item.FriendlyName or ""),
                description=str(item.Description or ""),
                if_type=int(item.IfType),
                oper_up=(int(item.OperStatus) == 1),
                has_mac=(int(item.PhysicalAddressLength) > 0),
                ipv4_unicast=tuple(dict.fromkeys(v4_uni)),
                ipv6_unicast=tuple(dict.fromkeys(v6_uni)),
                ipv4_gateways=tuple(dict.fromkeys(v4_gw)),
                ipv6_gateways=tuple(dict.fromkeys(v6_gw)),
                dns_servers=tuple(dict.fromkeys(dns_list)),
                ipv4_metric=int(item.Ipv4Metric),
            )
        )
        ptr = item.Next
    return adapters


def _parse_ipconfig(text: str) -> list[_AdapterInfo]:
    if not text or not text.strip():
        return []
    has_mac_field = bool(re.search(r"Physical Address|物理地址", text, re.I))
    sections: list[tuple[str, list[str]]] = []
    cur_header: str | None = None
    cur_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if not line[0].isspace() and line.endswith(":"):
            if cur_header is not None:
                sections.append((cur_header, cur_lines))
            cur_header = line[:-1].strip()
            cur_lines = []
        elif cur_header is not None:
            cur_lines.append(line)
    if cur_header is not None:
        sections.append((cur_header, cur_lines))

    adapters: list[_AdapterInfo] = []
    for header, lines in sections:
        lower_header = header.lower()
        if "tunnel" in lower_header or "隧道" in header:
            if_type = 131
        elif "loopback" in lower_header or "环回" in header:
            if_type = 24
        elif "ppp" in lower_header:
            if_type = 23
        elif any(tok in lower_header for tok in ("wireless", "wi-fi", "wlan", "无线")):
            if_type = _IF_TYPE_IEEE80211
        elif any(tok in lower_header for tok in ("ethernet", "以太网")):
            if_type = _IF_TYPE_ETHERNET
        else:
            if_type = _IF_TYPE_ETHERNET

        oper_up = True
        has_mac = not has_mac_field
        desc = ""
        v4_uni: list[str] = []
        v6_uni: list[str] = []
        v4_gw: list[str] = []
        v6_gw: list[str] = []
        dns_list: list[str] = []
        last_field = ""

        def record_ips(field: str, value: str) -> None:
            clean = re.sub(r"\((?:Preferred|首选|Tentative|暂定|Deprecated|已弃用)\)", "", value, flags=re.I).strip()
            v4_hits = _IPV4.findall(clean)
            v6_hits = [m for m in _IPV6.findall(clean) if ":" in m]
            if field in ("ipv4_uni", "ipv4_link_local"):
                for ip in v4_hits:
                    norm = normalize_client_host(ip)
                    if norm and (field == "ipv4_uni" or _is_link_local_ipv4(norm)):
                        v4_uni.append(norm)
            elif field == "ipv6_uni":
                for ip in v6_hits:
                    norm = normalize_client_host(ip)
                    if norm and _parse_ip(norm) is not None:
                        v6_uni.append(norm)
            elif field == "gw":
                for ip in v4_hits:
                    norm = normalize_client_host(ip)
                    if norm:
                        v4_gw.append(norm)
                for ip in v6_hits:
                    norm = normalize_client_host(ip)
                    if norm and _parse_ip(norm) is not None:
                        v6_gw.append(norm)
            elif field == "dns":
                for ip in (*v4_hits, *v6_hits):
                    norm = normalize_client_host(ip)
                    if norm and _parse_ip(norm) is not None:
                        dns_list.append(norm)

        for line in lines:
            match = re.match(r"^\s+([^:]+?)\s*:\s*(.*)$", line)
            if match:
                key = re.sub(r"[\s.]+$", "", match.group(1)).lower()
                val = match.group(2).strip()
                if any(k in key for k in ("media state", "媒体状态")):
                    last_field = ""
                    if any(k in val.lower() for k in ("disconnected", "已断开")):
                        oper_up = False
                elif any(k in key for k in ("description", "描述")):
                    last_field = ""
                    desc = val
                elif any(k in key for k in ("physical address", "物理地址")):
                    last_field = ""
                    has_mac = bool(val)
                elif any(k in key for k in ("autoconfiguration ipv4", "自动配置 ipv4")):
                    last_field = ""
                    if not re.search(r"\((?:Tentative|Duplicate|暂定|重复)\)", val, flags=re.I):
                        record_ips("ipv4_link_local", val)
                elif "ipv4" in key:
                    last_field = "ipv4_uni"
                    record_ips(last_field, val)
                elif "ipv6" in key:
                    last_field = "ipv6_uni"
                    record_ips(last_field, val)
                elif any(k in key for k in ("default gateway", "默认网关")):
                    last_field = "gw"
                    record_ips(last_field, val)
                elif "dns" in key and any(k in key for k in ("server", "服务器")):
                    last_field = "dns"
                    record_ips(last_field, val)
                else:
                    last_field = ""
            elif last_field in ("gw", "dns"):
                record_ips(last_field, line.strip())

        adapters.append(
            _AdapterInfo(
                name=header,
                description=desc,
                if_type=if_type,
                oper_up=oper_up,
                has_mac=has_mac,
                ipv4_unicast=tuple(dict.fromkeys(v4_uni)),
                ipv6_unicast=tuple(dict.fromkeys(v6_uni)),
                ipv4_gateways=tuple(dict.fromkeys(v4_gw)),
                ipv6_gateways=tuple(dict.fromkeys(v6_gw)),
                dns_servers=tuple(dict.fromkeys(dns_list)),
            )
        )
    return adapters


def _discover_adapters() -> list[_AdapterInfo] | None:
    if os.name == "nt":
        adapters = _windows_adapters_win32()
        if adapters is not None:
            return adapters
        try:
            proc = subprocess.run(
                ["ipconfig", "/all"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            parsed = _parse_ipconfig(proc.stdout or "")
            if parsed:
                return parsed
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def _excluded_peer_ips(adapters: Sequence[_AdapterInfo] | None) -> set[str]:
    if not adapters:
        return set()
    excluded: set[str] = set()
    for adapter in adapters:
        for raw in (*adapter.ipv4_gateways, *adapter.ipv6_gateways, *adapter.dns_servers):
            norm = normalize_client_host(raw)
            if norm and norm not in {"127.0.0.1", "::1"}:
                excluded.add(norm)
    return excluded


def _route_ipv4_candidates() -> Iterator[str]:
    for target in (("8.8.8.8", 80), ("192.168.255.255", 9)):
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.connect(target)
                ip = normalize_client_host(probe.getsockname()[0])
            finally:
                probe.close()
        except OSError:
            continue
        if ip:
            yield ip


def _probe_route_ipv4() -> str:
    return next((ip for ip in _route_ipv4_candidates() if _usable_lan_ipv4(ip)), "")


def _ranked_physical_ipv4s(adapters: Sequence[_AdapterInfo] | None) -> list[str]:
    route_src = _probe_route_ipv4()
    if adapters is not None:
        excluded = _excluded_peer_ips(adapters)
        candidates: list[tuple[tuple[int, int, int, int, str], str]] = []
        for adapter in adapters:
            if not adapter.oper_up or _is_virtual_adapter(adapter):
                continue
            has_gw = any(_usable_lan_ipv4(g) for g in adapter.ipv4_gateways)
            for raw_ip in adapter.ipv4_unicast:
                ip = normalize_client_host(raw_ip)
                if not _usable_lan_ipv4(ip) or ip in excluded:
                    continue
                key = (
                    0 if ip == route_src else 1,
                    0 if has_gw else 1,
                    adapter.ipv4_metric,
                    0 if adapter.if_type == _IF_TYPE_ETHERNET else 1,
                    ip,
                )
                candidates.append((key, ip))
        candidates.sort(key=lambda item: item[0])
        return list(dict.fromkeys(ip for _, ip in candidates))

    found: list[str] = []
    if route_src:
        found.append(route_src)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = normalize_client_host(info[4][0])
            if _usable_lan_ipv4(ip) and ip not in found:
                found.append(ip)
    except OSError:
        pass
    if route_src:
        rest = sorted(ip for ip in found if ip != route_src)
        return [route_src, *rest]
    return sorted(found)


def _collect_local_ips() -> _LocalAddresses:
    found: set[str] = {"127.0.0.1", "::1"}
    link_local: set[str] = set()

    def record_ipv4(ip: str) -> None:
        if _usable_lan_ipv4(ip):
            found.add(ip)
        elif _is_link_local_ipv4(ip):
            link_local.add(ip)

    adapters = _discover_adapters()
    if adapters is not None:
        excluded = _excluded_peer_ips(adapters)
        for adapter in adapters:
            if not adapter.oper_up or _is_virtual_adapter(adapter):
                continue
            for raw_ip in adapter.ipv4_unicast:
                ip = normalize_client_host(raw_ip)
                if ip not in excluded:
                    record_ipv4(ip)
            for raw_ip in adapter.ipv6_unicast:
                ip = normalize_client_host(raw_ip)
                if _usable_local_ipv6(ip) and ip not in excluded:
                    found.add(ip)
        return _LocalAddresses(found, link_local)

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = normalize_client_host(info[4][0])
            parsed = _parse_ip(ip)
            if isinstance(parsed, ipaddress.IPv4Address):
                record_ipv4(ip)
            elif _usable_local_ipv6(ip):
                found.add(ip)
    except OSError:
        pass
    # Preserve the normal route source preference while recording link-local
    # sources separately, even when another route has an ordinary IPv4 source.
    route_src_found = False
    for ip in _route_ipv4_candidates():
        if _is_link_local_ipv4(ip):
            link_local.add(ip)
        elif not route_src_found and _usable_lan_ipv4(ip):
            found.add(ip)
            route_src_found = True
    return _LocalAddresses(found, link_local)


def clear_network_cache() -> None:
    global _cached_ips
    _cached_ips = None


def _local_addresses() -> _LocalAddresses:
    global _cached_ips
    cache_key = (
        id(_collect_local_ips),
        id(_discover_adapters),
        id(_windows_adapters_win32),
        id(subprocess.run),
        id(socket.getaddrinfo),
        id(_route_ipv4_candidates),
        id(socket.socket),
    )
    now = time.monotonic()
    if _cached_ips and _cached_ips[0] == cache_key and now - _cached_ips[1] < _CACHE_SECONDS:
        return _cached_ips[2]
    found = _collect_local_ips()
    _cached_ips = (cache_key, now, found)
    return found


def local_ip_addresses() -> set[str]:
    return set(_local_addresses().for_local_permissions)


def is_local_client(host: str | None, local_ips: set[str] | None = None) -> bool:
    """True when the TCP peer is this computer (loopback or one of its NICs)."""
    text = normalize_client_host(host)
    if not text:
        return False
    if text == "localhost" or text == "::1" or text.startswith("127."):
        return True
    parsed = _parse_ip(text)
    if parsed is not None:
        if parsed.is_loopback:
            return True
        text = str(parsed)
    ips = local_ips if local_ips is not None else local_ip_addresses()
    normalized_ips: set[str] = set()
    for ip in ips:
        norm = normalize_client_host(ip)
        if norm:
            normalized_ips.add(norm)
    return text in normalized_ips


def _normalized_local_ips(local_ips: set[str] | None) -> set[str]:
    ips = local_ips if local_ips is not None else local_ip_addresses()
    normalized: set[str] = set()
    for raw in ips:
        parsed = _parse_ip(raw)
        if parsed is not None:
            normalized.add(str(parsed))
    return normalized


def is_trusted_server_host(host: str | None, local_ips: set[str] | None = None) -> bool:
    """True only for ``localhost``, loopback literals, or a real local NIC IP.

    This is deliberately narrower than :func:`is_local_client`: arbitrary
    private/link-local literals are valid client peers but are not trusted
    Host values unless the machine actually owns them. DNS names other than
    the exact name ``localhost`` are always rejected.
    """
    text = normalize_client_host(host).rstrip(".")
    if not text:
        return False
    if text == "localhost":
        return True
    parsed = _parse_ip(text)
    if parsed is None:
        return False
    if parsed.is_loopback:
        return True
    if local_ips is None and isinstance(parsed, ipaddress.IPv4Address) and parsed.is_link_local:
        # A link-local Host may serve shared agent requests. Keep the TCP peer
        # classification on the existing list used for local-only permissions.
        return str(parsed) in _local_addresses().link_local_ipv4
    return str(parsed) in _normalized_local_ips(local_ips)


def classify_agent_client(host: str | None, local_ips: set[str] | None = None) -> str:
    """Classify the real TCP peer for agent access.

    Returns ``local`` for this computer, ``lan`` for the explicitly allowed
    private/link-local ranges, and ``denied`` for everything else. Hostnames,
    invalid values, unspecified addresses and multicast are denied: the
    caller must pass the TCP peer address, never a forwarded header.
    """
    parsed = _parse_ip(host)
    if parsed is None:
        name = normalize_client_host(host).rstrip(".")
        return AGENT_CLIENT_LOCAL if name == "localhost" else AGENT_CLIENT_DENIED
    normalized = str(parsed)
    if parsed.is_loopback:
        return AGENT_CLIENT_LOCAL
    if normalized in _normalized_local_ips(local_ips):
        return AGENT_CLIENT_LOCAL
    if isinstance(parsed, ipaddress.IPv4Address):
        if any(parsed in network for network in _AGENT_IPV4_NETWORKS):
            return AGENT_CLIENT_LAN
    elif isinstance(parsed, ipaddress.IPv6Address):
        if any(parsed in network for network in _AGENT_IPV6_NETWORKS):
            return AGENT_CLIENT_LAN
    return AGENT_CLIENT_DENIED


def is_agent_client_allowed(host: str | None, local_ips: set[str] | None = None) -> bool:
    """True when the peer may use the shared agent read/chat interface."""
    return classify_agent_client(host, local_ips) in (AGENT_CLIENT_LOCAL, AGENT_CLIENT_LAN)


def lan_ipv4_addresses() -> list[str]:
    """Usable physical IPv4 addresses on this computer, default-route NIC first."""
    return _ranked_physical_ipv4s(_discover_adapters())


def primary_lan_ipv4() -> str:
    """Primary physical IPv4 address for the default route or highest-priority NIC."""
    addresses = lan_ipv4_addresses()
    return addresses[0] if addresses else ""


def _snapshot_socket(sock: Any) -> _BoundSocket | None:
    try:
        sockname = sock.getsockname()
    except OSError:
        return None
    if not isinstance(sockname, tuple) or len(sockname) < 2:
        return None
    raw_addr, raw_port = sockname[0], sockname[1]
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        return None
    if port <= 0:
        return None

    parsed = _parse_ip(str(raw_addr))
    if parsed is None:
        return None
    if isinstance(parsed, ipaddress.IPv4Address):
        return _BoundSocket(family=socket.AF_INET, host=str(parsed), port=port, v6only=False)

    v6only = True
    getsockopt = getattr(sock, "getsockopt", None)
    if callable(getsockopt):
        try:
            v6only = bool(getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY))
        except OSError:
            v6only = True
    return _BoundSocket(family=socket.AF_INET6, host=str(parsed), port=port, v6only=v6only)


def record_runtime_bind(
    *,
    requested_host: str | None,
    requested_port: int | None,
    sockets: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Record actual bound server sockets from the launcher for /api/health."""
    global _runtime_bind
    snapshots: list[_BoundSocket] = []
    for sock in sockets or ():
        snap = _snapshot_socket(sock)
        if snap is not None:
            snapshots.append(snap)
    with _bind_lock:
        if snapshots:
            _runtime_bind = _RuntimeBind(
                requested_host=normalize_client_host(requested_host),
                requested_port=int(requested_port) if requested_port is not None else None,
                sockets=tuple(snapshots),
            )
        else:
            _runtime_bind = None
    clear_network_cache()
    return network_status()


def clear_runtime_bind() -> None:
    """Reset launcher bind state (used on server shutdown and in test cleanup)."""
    global _runtime_bind
    with _bind_lock:
        _runtime_bind = None
    clear_network_cache()


def _select_bind_host(requested_host: str, sockets: Sequence[_BoundSocket], prefer_non_loopback: bool) -> str:
    req_ip = _parse_ip(requested_host)
    if req_ip is not None:
        req_str = str(req_ip)
        for sock in sockets:
            if sock.host == req_str:
                return req_str
    candidates = list(sockets)
    if prefer_non_loopback:
        non_loopback = [
            s for s in candidates if (p := _parse_ip(s.host)) is not None and not p.is_loopback
        ]
        if non_loopback:
            candidates = non_loopback
    for sock in candidates:
        if sock.family == socket.AF_INET:
            return sock.host
    return candidates[0].host


def network_status() -> dict[str, Any]:
    """Return confirmed bind host/port and reachable LAN IPv4 addresses/URLs."""
    with _bind_lock:
        bind_state = _runtime_bind

    try:
        adapters = _discover_adapters()
        local_ipv4 = _ranked_physical_ipv4s(adapters)
        excluded = _excluded_peer_ips(adapters)
    except Exception:
        local_ipv4 = []
        excluded = set()

    if bind_state is None or not bind_state.sockets:
        return {
            "bind_host": None,
            "bind_port": None,
            "lan_urls": [],
            "local_ipv4": local_ipv4,
            "lan_enabled": False,
        }

    sockets = bind_state.sockets
    v4_ports = [s.port for s in sockets if s.family == socket.AF_INET and s.port > 0]
    all_ports = [s.port for s in sockets if s.port > 0]
    bind_port = v4_ports[0] if v4_ports else (all_ports[0] if all_ports else None)

    parsed_sockets: list[tuple[_BoundSocket, ipaddress.IPv4Address | ipaddress.IPv6Address]] = []
    for s in sockets:
        parsed = _parse_ip(s.host)
        if parsed is not None:
            parsed_sockets.append((s, parsed))

    if not parsed_sockets or bind_port is None:
        return {
            "bind_host": None,
            "bind_port": None,
            "lan_urls": [],
            "local_ipv4": local_ipv4,
            "lan_enabled": False,
        }

    all_loopback = all(ip_obj.is_loopback for _, ip_obj in parsed_sockets)
    bind_host = _select_bind_host(bind_state.requested_host, sockets, prefer_non_loopback=not all_loopback)
    if all_loopback:
        return {
            "bind_host": bind_host,
            "bind_port": bind_port,
            "lan_urls": [],
            "local_ipv4": local_ipv4,
            "lan_enabled": False,
        }

    ipv4_wildcard = any(
        (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj.is_unspecified)
        or (isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.is_unspecified and not s.v6only)
        for s, ip_obj in parsed_sockets
    )

    urls: list[str] = []
    if ipv4_wildcard:
        for ip in local_ipv4:
            urls.append(f"http://{ip}:{bind_port}")
    else:
        for s, ip_obj in parsed_sockets:
            if isinstance(ip_obj, ipaddress.IPv4Address) and not ip_obj.is_loopback and not ip_obj.is_unspecified:
                if _usable_lan_ipv4(s.host) and s.host not in excluded:
                    urls.append(f"http://{s.host}:{bind_port}")
            elif isinstance(ip_obj, ipaddress.IPv6Address) and not ip_obj.is_loopback and not ip_obj.is_unspecified:
                if not (ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved) and s.host not in excluded:
                    urls.append(f"http://[{s.host}]:{bind_port}")
        urls = list(dict.fromkeys(urls))

    return {
        "bind_host": bind_host,
        "bind_port": bind_port,
        "lan_urls": urls,
        "local_ipv4": local_ipv4,
        "lan_enabled": True,
    }


def list_drives() -> list[dict[str, str]]:
    if os.name != "nt":
        return [{"name": "/", "path": "/"}]
    drives: list[dict[str, str]] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        if root.exists():
            drives.append({"name": f"{letter}:", "path": str(root)})
    return drives


def list_directory(path: str) -> dict[str, object]:
    """List one directory level. Does not recurse."""
    raw = (path or "").strip()
    if not raw or "\x00" in raw:
        raise HostPathError("请选择一个绝对路径。")
    folder = Path(raw)
    if not folder.is_absolute():
        raise HostPathError("请使用绝对路径。")
    try:
        folder = folder.resolve()
    except OSError as exc:
        raise HostPathError(f"无法打开目录：{exc}") from exc
    if not folder.is_dir():
        raise HostPathError("该路径不是文件夹。")
    try:
        entries = list(folder.iterdir())
    except OSError as exc:
        raise HostPathError(f"无法读取目录：{exc}") from exc
    dirs: list[dict[str, str]] = []
    files: list[dict[str, str]] = []
    for entry in entries:
        try:
            item = {"name": entry.name, "path": str(entry)}
            if entry.is_dir():
                dirs.append(item)
            elif entry.is_file():
                files.append(item)
        except OSError:
            continue
    dirs.sort(key=lambda item: item["name"].lower())
    files.sort(key=lambda item: item["name"].lower())
    truncated = False
    if len(dirs) > _MAX_ENTRIES:
        dirs = dirs[:_MAX_ENTRIES]
        files = []
        truncated = True
    elif len(dirs) + len(files) > _MAX_ENTRIES:
        files = files[: _MAX_ENTRIES - len(dirs)]
        truncated = True
    parent = None if folder.parent == folder else str(folder.parent)
    return {
        "path": str(folder),
        "parent": parent,
        "dirs": dirs,
        "files": files,
        "truncated": truncated,
    }
