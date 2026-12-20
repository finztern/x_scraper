"""nodes.txt (vless / hysteria2) -> sing-box config with one local socks5 inbound per node.

Port assignment is persisted in NODE_PORTS_FILE ({node_tag: port}) so that a node keeps its port even if the
subscription is re-ordered; this is what keeps account -> node binding sticky. Ports of nodes that disappeared
from the subscription stay reserved (an account bound to them fails instead of silently moving to another node).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .utils import sha1_hex

log = logging.getLogger(__name__)

SOCKS_HOST = "127.0.0.1"


class NodeParseError(ValueError):
    pass


@dataclass
class Node:
    tag: str
    scheme: str  # "vless" | "hysteria2"
    outbound: dict = field(repr=False)


# ------------------------------------------------------------------ parsing


def _split_hostport(netloc: str) -> tuple[str, int | None, list[str]]:
    """host, first port, extra port ranges ("443,20000-30000" style used by hysteria2 port hopping)."""
    hostport = netloc.rpartition("@")[2]
    if hostport.startswith("["):
        host, _, rest = hostport[1:].partition("]")
        portspec = rest[1:] if rest.startswith(":") else ""
    else:
        host, _, portspec = hostport.rpartition(":") if ":" in hostport else (hostport, "", "")
    if not host:
        raise NodeParseError("missing host")
    port: int | None = None
    extra: list[str] = []
    for i, item in enumerate(p for p in portspec.split(",") if p):
        if i == 0 and item.isdigit():
            port = int(item)
        elif re.fullmatch(r"\d+(-\d+)?", item):
            extra.append(item.replace("-", ":"))
        else:
            raise NodeParseError(f"bad port spec {item!r}")
    return host, port, extra


def _truthy(value: str | None) -> bool:
    return (value or "").lower() in ("1", "true", "yes")


def _query(parts) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}


def _parse_vless(link: str, tag: str) -> dict:
    parts = urlsplit(link)
    qs = _query(parts)
    host, port, _ = _split_hostport(parts.netloc)
    uuid = unquote(parts.netloc.rpartition("@")[0])
    if not uuid or port is None:
        raise NodeParseError("vless: uuid/port missing")
    out: dict = {"type": "vless", "tag": tag, "server": host, "server_port": port, "uuid": uuid}
    if qs.get("flow"):
        out["flow"] = qs["flow"]
    packet_encoding = qs.get("packetEncoding") or qs.get("packet_encoding")
    if packet_encoding in ("xudp", "packetaddr"):
        out["packet_encoding"] = packet_encoding

    security = qs.get("security", "none") or "none"
    if security in ("tls", "reality"):
        tls: dict = {"enabled": True}
        sni = qs.get("sni") or qs.get("peer") or qs.get("host")
        if sni:
            tls["server_name"] = sni
        if _truthy(qs.get("allowInsecure")) or _truthy(qs.get("insecure")):
            tls["insecure"] = True
        if qs.get("alpn"):
            tls["alpn"] = [a for a in unquote(qs["alpn"]).split(",") if a]
        if qs.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": qs["fp"]}
        if security == "reality":
            if not qs.get("pbk"):
                raise NodeParseError("vless reality: pbk missing")
            tls["reality"] = {"enabled": True, "public_key": qs["pbk"], "short_id": qs.get("sid", "")}
            tls.setdefault("utls", {"enabled": True, "fingerprint": "chrome"})
        out["tls"] = tls
    elif security != "none":
        raise NodeParseError(f"vless: unsupported security {security!r}")

    net = qs.get("type", "tcp") or "tcp"
    path = unquote(qs.get("path", "") or "/")
    host_header = unquote(qs.get("host", "")) or None
    if net == "tcp":
        if qs.get("headerType", "none") not in ("none", ""):
            raise NodeParseError("vless: tcp header obfuscation is not supported")
    elif net == "ws":
        transport: dict = {"type": "ws", "path": path}
        if host_header:
            transport["headers"] = {"Host": host_header}
        out["transport"] = transport
    elif net == "grpc":
        out["transport"] = {"type": "grpc", "service_name": unquote(qs.get("serviceName", ""))}
    elif net == "httpupgrade":
        transport = {"type": "httpupgrade", "path": path}
        if host_header:
            transport["host"] = host_header
        out["transport"] = transport
    elif net in ("h2", "http"):
        transport = {"type": "http", "path": path}
        if host_header:
            transport["host"] = [h for h in host_header.split(",") if h]
        out["transport"] = transport
    else:
        raise NodeParseError(f"vless: unsupported transport {net!r}")
    return out


def _parse_hysteria2(link: str, tag: str) -> dict:
    parts = urlsplit(link)
    qs = _query(parts)
    host, port, extra_ports = _split_hostport(parts.netloc)
    password = unquote(parts.netloc.rpartition("@")[0])
    if not password:
        raise NodeParseError("hysteria2: password missing")
    out: dict = {"type": "hysteria2", "tag": tag, "server": host, "password": password}
    if port is not None:
        out["server_port"] = port
    mport = qs.get("mport")
    ranges = extra_ports + ([p.replace("-", ":") for p in mport.split(",") if p] if mport else [])
    if ranges:
        out["server_ports"] = ranges
    if port is None and not ranges:
        raise NodeParseError("hysteria2: port missing")
    if qs.get("obfs"):
        out["obfs"] = {"type": qs["obfs"], "password": qs.get("obfs-password", "")}
    tls: dict = {"enabled": True}
    sni = qs.get("sni") or qs.get("peer")
    if sni:
        tls["server_name"] = sni
    if _truthy(qs.get("insecure")):
        tls["insecure"] = True
    if qs.get("alpn"):
        tls["alpn"] = [a for a in unquote(qs["alpn"]).split(",") if a]
    out["tls"] = tls
    return out


def parse_node_link(link: str, fallback_tag: str | None = None) -> Node:
    link = link.strip()
    parts = urlsplit(link)
    scheme = parts.scheme.lower()
    if scheme == "hy2":
        scheme = "hysteria2"
    if scheme not in ("vless", "hysteria2"):
        raise NodeParseError(f"unsupported scheme {parts.scheme!r}")
    tag = unquote(parts.fragment).strip()
    if not tag:
        # stable fallback derived from the endpoint, not from the line position
        tag = fallback_tag or f"{scheme}-{sha1_hex(parts.netloc)[:8]}"
    outbound = _parse_vless(link, tag) if scheme == "vless" else _parse_hysteria2(link, tag)
    return Node(tag=tag, scheme=scheme, outbound=outbound)


def read_node_links(path: str) -> list[str]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"nodes file not found: {path}")
    return [
        ln.strip()
        for ln in p.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]


def parse_nodes(links: list[str]) -> list[Node]:
    """Parse all links; broken lines are skipped with a warning (no secrets in the message). Tags are made unique."""
    nodes: list[Node] = []
    used: set[str] = set()
    for lineno, link in enumerate(links, start=1):
        try:
            node = parse_node_link(link)
        except (NodeParseError, ValueError) as exc:
            log.warning("nodes line %d skipped: %s", lineno, exc)
            continue
        if node.tag in used:
            n = 2
            while f"{node.tag}-{n}" in used:
                n += 1
            node.tag = f"{node.tag}-{n}"
            node.outbound["tag"] = node.tag
        used.add(node.tag)
        nodes.append(node)
    return nodes


# ------------------------------------------------------------ ports / config


def _atomic_write_text(path: str, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent or "."), prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_port_map(path: str) -> dict[str, int]:
    p = Path(path)
    if not p.exists():
        return {}
    return {str(k): int(v) for k, v in json.loads(p.read_text(encoding="utf-8")).items()}


def assign_ports(tags: list[str], port_map: dict[str, int], base_port: int) -> dict[str, int]:
    """Keep existing tag->port pairs, give new tags the lowest free port >= base_port. Mutates and returns port_map."""
    used = set(port_map.values())
    candidate = base_port
    for tag in tags:
        if tag in port_map:
            continue
        while candidate in used:
            candidate += 1
        port_map[tag] = candidate
        used.add(candidate)
    return port_map


def build_singbox_config(nodes: list[Node], ports: dict[str, int], log_level: str = "warn") -> dict:
    inbounds, rules, outbounds = [], [], []
    for node in nodes:
        in_tag = f"in-{node.tag}"
        inbounds.append({"type": "socks", "tag": in_tag, "listen": SOCKS_HOST, "listen_port": ports[node.tag]})
        outbounds.append(node.outbound)
        rules.append({"inbound": [in_tag], "outbound": node.tag})
    outbounds.append({"type": "direct", "tag": "direct"})
    return {
        "log": {"level": log_level, "timestamp": True},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules, "final": "direct"},
    }


@dataclass
class SandboxState:
    nodes: list[Node]
    ports: dict[str, int]  # tag -> port (includes reserved ports of removed nodes)
    config_changed: bool

    def proxy_url(self, tag: str) -> str:
        return f"socks5://{SOCKS_HOST}:{self.ports[tag]}"

    def active_tags(self) -> list[str]:
        return [n.tag for n in self.nodes]


def prepare_sandbox(nodes_file: str, config_path: str, ports_file: str, base_port: int) -> SandboxState:
    links = read_node_links(nodes_file)
    nodes = parse_nodes(links)
    if not nodes:
        raise RuntimeError(f"no usable vless/hysteria2 nodes in {nodes_file}")
    ports = assign_ports([n.tag for n in nodes], load_port_map(ports_file), base_port)
    _atomic_write_text(ports_file, json.dumps(ports, indent=2, sort_keys=True) + "\n")
    config_text = json.dumps(build_singbox_config(nodes, ports), indent=2, ensure_ascii=False) + "\n"
    cfg = Path(config_path)
    changed = not cfg.exists() or cfg.read_text(encoding="utf-8") != config_text
    if changed:
        _atomic_write_text(config_path, config_text)
    log.info("sing-box config %s: %d nodes (%s)", config_path, len(nodes), "changed" if changed else "unchanged")
    return SandboxState(nodes=nodes, ports=ports, config_changed=changed)


# ----------------------------------------------------------------- liveness


async def probe_ports(ports: list[int], timeout: float = 0.5, concurrency: int = 200) -> set[int]:
    """Ports with a listening local socks inbound (TCP connect). Says nothing about the remote node's health."""
    sem = asyncio.Semaphore(concurrency)
    alive: set[int] = set()

    async def one(port: int) -> None:
        async with sem:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(SOCKS_HOST, port), timeout)
            except (OSError, asyncio.TimeoutError):
                return
            alive.add(port)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    await asyncio.gather(*(one(p) for p in ports))
    return alive
