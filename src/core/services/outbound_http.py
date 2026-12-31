"""Endpoint policy and DNS-pinned HTTP for the model, OCR and probe adapters."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import socket
import ssl
import stat
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urljoin
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Literal

import certifi
import h11
import httpx2 as httpx  # The native client and transport types used by OpenAI 3.58.
import idna

from core.storage.settings import SettingsError


PROBE_LIMIT = 2 * 1024**2
OCR_LIMIT = 4 * 1024**2
MODEL_LIMIT = 16 * 1024**2
_CONNECT_SECONDS = 3.0
_DNS_SECONDS = 3.0
_PROBE_SECONDS = 10.0
_DNS_SLOTS = threading.BoundedSemaphore(4)
_MAX_DNS_RECORDS = 64
_MAX_RULE_BYTES = 64 * 1024
_READ_SIZE = 16 * 1024
_MAX_HEADER_BYTES = 64 * 1024
_DEFAULT_PORTS = {"http": 80, "https": 443}
_LOCAL_PORTS = {"model": {3425, 11434, 8000}, "docling": {5001}}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_LOOPBACK_IPS = {IPv4Address("127.0.0.1"), IPv6Address("::1")}
_METADATA_HOSTS = frozenset({
    "metadata", "metadata.google.internal", "metadata.google", "metadata.goog", "metadata.azure.internal",
    "metadata.aws.internal", "metadata.oraclecloud.com", "metadata.packet.net",
    "metadata.platformequinix.com", "instance-data", "instance-data.ec2.internal",
})
_METADATA_IPS = frozenset(map(ip_address, (
    "100.100.100.200", "168.63.129.16", "fd00:ec2::253", "fd00:ec2::254",
)))
_PRIVATE_V4 = tuple(map(ip_network, ("10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16")))
_PRIVATE_V6 = ip_network("fc00::/7")
_PUBLIC_V6 = ip_network("2000::/3")
_SPECIAL_V4 = tuple(map(ip_network, (
    "0.0.0.0/8", "192.0.0.0/24", "192.0.2.0/24",
    "192.31.196.0/24", "192.52.193.0/24", "192.88.99.0/24", "192.175.48.0/24",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
)))
_SPECIAL_V6 = tuple(map(ip_network, ("2001::/23", "2001:db8::/32", "2002::/16", "2620:4f:8000::/48", "3fff::/20")))
_MAPPED_NETWORK = ip_network("::ffff:0:0/96")
_FAKE_IP = ip_network("198.18.0.0/15")
_BASE_URL = re.compile(r"(https?)://([^/]+)(/.*)?", re.ASCII | re.IGNORECASE)
_AUTHORITY = re.compile(r"(\[[^\[\]]+\]|[^:\[\]]+)(?::([0-9]{1,5}))?")
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")
_NUMERIC_HOST = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)(?:\.(?:[0-9]+|0x[0-9a-f]+))*")
_MODEL_ROUTES = frozenset({("GET", "/models"), ("POST", "/chat/completions")})
_TRANSPORT_HEADERS = frozenset({
    b"host", b"accept-encoding", b"connection", b"proxy-connection", b"proxy-authorization",
    b"upgrade", b"keep-alive", b"te", b"trailer", b"transfer-encoding", b"content-length",
    b"expect", b"cookie", b"forwarded",
})
_SDK_HEADERS = ("authorization", "x-api-key", "api-key", "openai-organization", "openai-project")
_JSON_TYPES = frozenset({b"application/json", b"text/event-stream"})
_RETRIABLE_STATUSES = frozenset({408, 409, 429})

_Address = IPv4Address | IPv6Address
_Network = IPv4Network | IPv6Network
_AddressClass = Literal["loopback", "private", "public", "blocked"]
_Origin = tuple[str, str, int]


@dataclass(frozen=True, slots=True)
class EngineConstraint:
    """Immutable execution engine carried in context (and TW_ENGINE for child threads/processes)."""

    engine: Literal["agent", "api"]
    action: str = "cli"

    @property
    def allows_remote_inference(self) -> bool:
        return self.engine == "api"


_ENGINE_CTX: ContextVar[EngineConstraint | None] = ContextVar("tw_engine_constraint", default=None)


def active_engine() -> str:
    ctx = _ENGINE_CTX.get()
    if ctx is not None:
        return ctx.engine
    env = os.environ.get("TW_ENGINE", "").strip().lower()
    return env if env in {"agent", "api"} else "api"


@contextmanager
def engine_context(constraint: EngineConstraint | None) -> Iterator[None]:
    prev_env = os.environ.get("TW_ENGINE")
    token = _ENGINE_CTX.set(constraint)
    if constraint is None:
        os.environ.pop("TW_ENGINE", None)
    else:
        os.environ["TW_ENGINE"] = constraint.engine
    try:
        yield
    finally:
        _ENGINE_CTX.reset(token)
        if prev_env is None:
            os.environ.pop("TW_ENGINE", None)
        else:
            os.environ["TW_ENGINE"] = prev_env


def enforce_engine_egress(kind: str, *, action: str = "outbound") -> None:
    """Fail closed before DNS/TLS/HTTP when running under the zero-API agent engine."""
    if active_engine() != "agent":
        return
    ctx = _ENGINE_CTX.get()
    label = f"{ctx.action}:{action}" if ctx else action
    raise SettingsError(
        "ENGINE_AGENT_EGRESS_BLOCKED", 422,
        {"reason": "agent_zero_egress", "kind": kind, "engine": "agent", "action": label,
         "message_zh": (
             "当前为零 API（--engine agent）模式，已硬阻断模型/视觉/嵌入/重排/远程解析出站请求"
             f"（类型 {kind}，动作 {label}）；绝不因环境变量或设置库存在模型地址而偷跑，"
             "如确需调用模型服务请显式传 --engine api。"
         )},
    )


def _invalid() -> SettingsError:
    return SettingsError("SETTINGS_INVALID_INPUT", 422, {"reason": "endpoint_syntax"})


def _blocked() -> SettingsError:
    return SettingsError("SETTINGS_ENDPOINT_BLOCKED", 422, {"reason": "address_policy"})


def _timeout() -> SettingsError:
    return SettingsError("SETTINGS_PROBE_TIMEOUT", 504)


def _unreachable() -> SettingsError:
    return SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502)


def _bad_response() -> SettingsError:
    return SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502)


def _over_limit() -> SettingsError:
    return SettingsError("SETTINGS_UPSTREAM_LIMIT", 502)


@dataclass(frozen=True, slots=True)
class _Endpoint:
    scheme: str
    host: str
    port: int
    path: str

    @property
    def origin(self) -> _Origin:
        return self.scheme, self.host, self.port

    @property
    def authority(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == _DEFAULT_PORTS[self.scheme] else f"{host}:{self.port}"

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.authority}{self.path}"


def _safe_path(path: str) -> bool:
    return not path or (path.startswith("/") and all(
        segment not in {".", ".."} and _PATH_SEGMENT.fullmatch(segment)
        for segment in path[1:].split("/")
    ))


def _parse_endpoint(raw: str) -> _Endpoint:
    if not isinstance(raw, str) or not raw or len(raw) > 2048:
        raise _invalid()
    if any(ch in "\\%@?#" or ch.isspace() or unicodedata.category(ch).startswith("C") for ch in raw):
        raise _invalid()
    url = _BASE_URL.fullmatch(raw)
    if url is None:
        raise _invalid()
    scheme, authority, path = url.groups()
    scheme = scheme.lower()
    host_port = _AUTHORITY.fullmatch(authority)
    if host_port is None:
        raise _invalid()
    host, port_text = host_port.groups()
    port = int(port_text) if port_text is not None else _DEFAULT_PORTS[scheme]
    if not 1 <= port <= 65535:
        raise _invalid()
    try:
        if host.startswith("["):
            host = IPv6Address(host[1:-1]).compressed
        else:
            host = idna.encode(host, uts46=True, std3_rules=True).decode("ascii").removesuffix(".")
            if _NUMERIC_HOST.fullmatch(host):
                host = str(IPv4Address(host))
    except (UnicodeError, ValueError):
        raise _invalid() from None
    if any(host == name or host.endswith(f".{name}") for name in _METADATA_HOSTS):
        raise _blocked()
    path = (path or "").removesuffix("/")
    if not _safe_path(path):
        raise _invalid()
    return _Endpoint(scheme, host, port, path)


def normalize_endpoint(raw: str) -> str:
    """Canonicalize an HTTP base URL without resolving DNS or opening a socket."""
    return _parse_endpoint(raw).url


def _mapped(address: _Address) -> _Address:
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _address_class(address: _Address) -> _AddressClass:
    if address in _METADATA_IPS or address.is_link_local or address.is_multicast or address.is_unspecified:
        return "blocked"
    # OpenClash/TUN Fake-IP DNS results are accepted only for model HTTPS
    # domains; literal Fake-IP addresses remain blocked in _precheck.
    if address in _FAKE_IP:
        return "public"
    if address.is_loopback:
        return "loopback"
    if isinstance(address, IPv4Address):
        if any(address in network for network in _PRIVATE_V4):
            return "private"
        special = _SPECIAL_V4
    else:
        if address in _PRIVATE_V6:
            return "private"
        if address not in _PUBLIC_V6:
            return "blocked"
        special = _SPECIAL_V6
    if address.is_global and not address.is_reserved and not any(address in network for network in special):
        return "public"
    return "blocked"


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise _timeout()
    return seconds


def _deadline(deadline: float | None, ceiling: float) -> float:
    cutoff = time.monotonic() + ceiling
    if deadline is not None:
        if not math.isfinite(deadline):
            raise _timeout()
        cutoff = min(cutoff, deadline)
    _remaining(cutoff)
    return cutoff


def _literal(host: str) -> _Address | None:
    try:
        return _mapped(ip_address(host))
    except ValueError:
        return None


def _lookup(endpoint: _Endpoint) -> tuple[_Address, ...]:
    # Query both families without AI_ADDRCONFIG, even on a host with no IPv6 route.
    records = socket.getaddrinfo(endpoint.host, endpoint.port, socket.AF_UNSPEC,
                                 socket.SOCK_STREAM, socket.IPPROTO_TCP)
    if len(records) > _MAX_DNS_RECORDS:
        raise _blocked()
    addresses = []
    for family, _, _, _, sockaddr in records:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise _blocked()
        address = ip_address(sockaddr[0])
        if (family == socket.AF_INET) != isinstance(address, IPv4Address):
            raise _blocked()
        if isinstance(address, IPv6Address) and (address.scope_id is not None or sockaddr[3]):
            raise _blocked()
        addresses.append(_mapped(address))
    return tuple(dict.fromkeys(addresses))


def _start_lookup(endpoint: _Endpoint) -> Future[tuple[_Address, ...]]:
    # libc resolution cannot be interrupted. An abandoned query keeps its slot
    # until libc returns, bounding both running work and the shutdown impact.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise _timeout()
    future: Future[tuple[_Address, ...]] = Future()
    future.set_running_or_notify_cancel()

    def resolve() -> None:
        try:
            result = _lookup(endpoint)
        except SettingsError as exc:
            future.set_exception(exc)
        except Exception:
            future.set_exception(_unreachable())
        else:
            future.set_result(result)
        finally:
            _DNS_SLOTS.release()

    try:
        threading.Thread(target=resolve, name="gaw-egress-dns", daemon=True).start()
    except (OSError, RuntimeError):
        _DNS_SLOTS.release()
        raise _unreachable() from None
    return future


@dataclass(frozen=True, slots=True)
class ApprovedEndpoint:
    """An accepted base and the complete set of accepted addresses for this lookup."""

    endpoint: _Endpoint
    addresses: tuple[_Address, ...]

    @property
    def base_url(self) -> str:
        return self.endpoint.url


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON member")
    return result


def _parse_network(value: str) -> _Network:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F:.]+(?:/[0-9]{1,3})?", value):
        raise ValueError("allowlist network")
    network = ip_network(value, strict=True)
    if isinstance(network, IPv6Network) and network.subnet_of(_MAPPED_NETWORK):
        return IPv4Network((network.network_address.ipv4_mapped, network.prefixlen - 96))
    return network


def _read_rules(filename: str) -> tuple[dict[_Origin, tuple[_Network, ...]], bool]:
    # Trusted deployment configuration. Refuse mutable shared files, symlinks
    # where the platform supplies O_NOFOLLOW, special files, and oversized input.
    descriptor = os.open(filename, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(descriptor, "rb") as rule_file:
        attrs = os.fstat(rule_file.fileno())
        if not stat.S_ISREG(attrs.st_mode) or attrs.st_size > _MAX_RULE_BYTES:
            raise ValueError("allowlist file type or size")
        if os.name == "posix" and (attrs.st_uid not in {0, os.geteuid()} or attrs.st_mode & 0o022):
            raise ValueError("allowlist file owner or mode")
        raw = rule_file.read(_MAX_RULE_BYTES + 1)
    if len(raw) > _MAX_RULE_BYTES:
        raise ValueError("allowlist file size")
    config = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object)
    if not isinstance(config, dict) or config.keys() - {"rules", "allow_public"}:
        raise ValueError("allowlist configuration")
    rules, allow_public = config.get("rules"), config.get("allow_public", True)
    if not isinstance(rules, list) or type(allow_public) is not bool:
        raise ValueError("allowlist configuration")
    compiled = {}
    for rule in rules:
        if not isinstance(rule, dict) or rule.keys() != {"origin", "networks"}:
            raise ValueError("allowlist rule")
        endpoint = _parse_endpoint(rule["origin"])
        networks = rule["networks"]
        if endpoint.path or endpoint.origin in compiled or not isinstance(networks, list) or not networks:
            raise ValueError("allowlist rule origin or networks")
        compiled[endpoint.origin] = tuple(_parse_network(value) for value in networks)
    return compiled, allow_public


class OutboundPolicy:
    """Trust roots from server settings plus address policy for each request kind."""

    def __init__(self, *, rules: dict[_Origin, tuple[_Network, ...]] | None = None,
                 model_origins: frozenset[_Origin] = frozenset(),
                 docling_origins: frozenset[_Origin] = frozenset(),
                 allow_public: bool = True, allow_private: bool = False,
                 trusted_cidrs: tuple[_Network, ...] = (),
                 proxy_url: str | None = None, no_proxy: str = "") -> None:
        self._rules = dict(rules or {})
        self._trusted = {"model": model_origins, "docling": docling_origins}
        self._allow_public = allow_public
        self._allow_private = allow_private
        self._trusted_cidrs = trusted_cidrs
        self._proxy_url = proxy_url
        self._no_proxy = no_proxy

    @property
    def rule_count(self) -> int:
        return len(self._rules)

    @classmethod
    def from_env(cls) -> OutboundPolicy:
        filename = os.environ.get("GAW_SETTINGS_EGRESS_ALLOWLIST_FILE")
        rules, allow_public = {}, True
        if filename:
            try:
                rules, allow_public = _read_rules(filename)
            except (OSError, ValueError, RecursionError, SettingsError):
                raise SettingsError("SETTINGS_STORE_UNAVAILABLE", 503,
                                    {"reason": "egress_allowlist_invalid"}) from None

        def origins(*names: str) -> frozenset[_Origin]:
            result = set()
            for name in names:
                value = os.environ.get(name)
                if value:
                    try:
                        result.add(_parse_endpoint(value).origin)
                    except SettingsError:
                        # The corresponding route will fail validation if selected.
                        continue
            return frozenset(result)

        def cidrs() -> tuple[_Network, ...]:
            result = []
            for value in (os.environ.get("GAW_SETTINGS_TRUSTED_CIDRS") or "").split(","):
                value = value.strip()
                if not value:
                    continue
                try:
                    result.append(ip_network(value, strict=False))
                except ValueError:
                    continue
            return tuple(result)

        return cls(rules=rules, allow_public=allow_public,
                   allow_private=(os.environ.get("GAW_SETTINGS_ALLOW_PRIVATE_GATEWAYS", "").lower()
                                  in {"1", "true", "yes"}),
                   trusted_cidrs=cidrs(),
                   proxy_url=os.environ.get("GAW_MODEL_HTTP_PROXY") or None,
                   no_proxy=os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "",
                   model_origins=origins("GAW_MODEL_BASE_URL", "GAW_OCR_VISION_URL"),
                   docling_origins=origins("GAW_OCR_DOCLING_URL"))

    def proxy_for(self, endpoint: _Endpoint) -> _Endpoint | None:
        if self._no_proxy_match(endpoint):
            return None
        raw = self._proxy_url
        if raw is None:
            if endpoint.scheme == "https":
                raw = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            raw = raw or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
            raw = raw or os.environ.get("ALL_PROXY")
        if not raw:
            return None
        try:
            proxy = _parse_endpoint(raw)
        except SettingsError:
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_mode_unsupported"}) from None
        if proxy.scheme != "http":
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_mode_unsupported"})
        return proxy

    def _no_proxy_match(self, endpoint: _Endpoint) -> bool:
        values = [item.strip() for item in self._no_proxy.split(",") if item.strip()]
        if "*" in values:
            return True
        host = endpoint.host.rstrip(".").lower()
        for item in values:
            item = item.lower()
            if item.startswith("."):
                if host.endswith(item):
                    return True
                continue
            if "/" in item:
                try:
                    if endpoint.host and ip_address(endpoint.host) in ip_network(item, strict=False):
                        return True
                except ValueError:
                    pass
                continue
            name, sep, port = item.partition(":")
            if sep and port and port.isdigit() and int(port) != endpoint.port:
                continue
            if host == name or host.endswith("." + name):
                return True
        return False

    def _precheck(self, endpoint: _Endpoint, kind: str) -> None:
        if kind not in _LOCAL_PORTS:
            raise _invalid()
        literal = _literal(endpoint.host)
        if kind == "model" and endpoint.scheme == "https" and literal is not None and literal in _FAKE_IP:
            # Fake-IP is a DNS proxy sentinel, never a user-supplied literal.
            raise _blocked()
        trusted = endpoint.origin in self._rules or endpoint.origin in self._trusted[kind]
        if endpoint.host in _LOOPBACK_HOSTS:
            if trusted or endpoint.port in _LOCAL_PORTS[kind]:
                return
        elif (trusted or (kind == "model" and self._allow_public and endpoint.scheme == "https")
              or self._allow_private or self._trusted_cidrs):
            return
        raise _blocked()

    def _approve(self, endpoint: _Endpoint, kind: str, addresses: tuple[_Address, ...]) -> ApprovedEndpoint:
        if not addresses:
            raise _unreachable()
        classes = {_address_class(address) for address in addresses}
        if "blocked" in classes or ("public" in classes and (kind == "docling" or endpoint.scheme == "http")):
            raise _blocked()
        if endpoint.host in _LOOPBACK_HOSTS and not _LOOPBACK_IPS.issuperset(addresses):
            raise _blocked()
        networks = self._rules.get(endpoint.origin)
        if networks is not None:
            permitted = all(any(address in network for network in networks) for address in addresses)
        elif classes == {"public"}:
            permitted = self._allow_public
        elif endpoint.host in _LOOPBACK_HOSTS:
            permitted = (endpoint.port in _LOCAL_PORTS[kind] or endpoint.origin in self._trusted[kind]
                         or self._allow_private)
        else:
            private_ok = classes in ({"private"}, {"loopback"})
            permitted = private_ok and (
                endpoint.origin in self._trusted[kind] or self._allow_private
                or bool(self._trusted_cidrs and all(
                    any(address in network for network in self._trusted_cidrs) for address in addresses
                ))
            )
        if not permitted:
            raise _blocked()
        return ApprovedEndpoint(endpoint, addresses)

    def check_static(self, base_url: str, *, kind: str = "model") -> None:
        enforce_engine_egress(kind, action="policy.check_static")
        """Reject known policy violations without DNS or an upstream connection."""
        endpoint = _parse_endpoint(base_url)
        self._precheck(endpoint, kind)
        if (address := _literal(endpoint.host)) is not None:
            self._approve(endpoint, kind, (address,))

    def validate(self, base_url: str, *, kind: str = "model",
                 deadline: float | None = None) -> ApprovedEndpoint:
        enforce_engine_egress(kind, action="policy.validate")
        """Check syntax and the full DNS answer without performing HTTP or TLS."""
        deadline = _deadline(deadline, _DNS_SECONDS)
        endpoint = _parse_endpoint(base_url)
        self._precheck(endpoint, kind)
        address = _literal(endpoint.host)
        if address is not None:
            addresses = (address,)
        else:
            try:
                addresses = _start_lookup(endpoint).result(timeout=_remaining(deadline))
            except TimeoutError:
                raise _timeout() from None
        _remaining(deadline)
        return self._approve(endpoint, kind, addresses)

    async def _validate(self, endpoint: _Endpoint, kind: str, deadline: float) -> ApprovedEndpoint:
        enforce_engine_egress(kind, action="policy._validate")
        self._precheck(endpoint, kind)
        address = _literal(endpoint.host)
        if address is not None:
            addresses = (address,)
        else:
            dns_deadline = _deadline(deadline, _DNS_SECONDS)
            async with asyncio.timeout(_remaining(dns_deadline)):
                addresses = await asyncio.wrap_future(_start_lookup(endpoint))
        _remaining(deadline)
        return self._approve(endpoint, kind, addresses)


def _tls_context() -> ssl.SSLContext:
    # Use the bundled CA roots and leave ambient TLS key logging disabled.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context


async def _connect(policy: OutboundPolicy, approved: ApprovedEndpoint,
                   deadline: float) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bool]:
    endpoint = approved.endpoint
    connect_deadline = _deadline(deadline, _CONNECT_SECONDS)
    proxy = policy.proxy_for(endpoint)
    if proxy is not None:
        if proxy.scheme != "http":
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_mode_unsupported"})
        try:
            async with asyncio.timeout(_remaining(connect_deadline)):
                reader, writer = await asyncio.open_connection(proxy.host, proxy.port)
        except (OSError, TimeoutError):
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_unreachable"}) from None
        if endpoint.scheme == "http":
            return reader, writer, True
        authority = endpoint.authority
        try:
            writer.write((f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
                          "Proxy-Connection: keep-alive\r\n\r\n").encode("ascii"))
            await writer.drain()
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _remaining(connect_deadline))
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            writer.transport.abort()
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_unreachable"}) from None
        if not header.startswith(b"HTTP/1.") or b" 200 " not in header.split(b"\r\n", 1)[0]:
            writer.transport.abort()
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_unreachable"})
        try:
            await writer.start_tls(_tls_context(), server_hostname=endpoint.host)
        except (OSError, TimeoutError):
            writer.transport.abort()
            raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502,
                                {"reason": "proxy_unreachable"}) from None
        return reader, writer, False
    ssl_context = _tls_context() if endpoint.scheme == "https" else None
    loop = asyncio.get_running_loop()
    for address in approved.addresses:
        family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        sockaddr = (str(address), endpoint.port, 0, 0) if address.version == 6 else (str(address), endpoint.port)
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue
        try:
            sock.setblocking(False)
            async with asyncio.timeout(_remaining(connect_deadline)):
                await loop.sock_connect(sock, sockaddr)
                reader, writer = await asyncio.open_connection(
                    sock=sock, ssl=ssl_context,
                    server_hostname=endpoint.host if ssl_context is not None else None,
                )
                return reader, writer, False
        except OSError:
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise _unreachable()


def _wire_request(connection: h11.Connection, endpoint: _Endpoint, method: str, target: str,
                  headers: httpx.Headers, body: bytes, model_key: str | None,
                  *, absolute_target: bool = False) -> tuple[bytes, bytes]:
    wire_headers = [(key, value) for key, value in headers.raw
                    if key.lower() not in _TRANSPORT_HEADERS and not key.lower().startswith(b"x-forwarded-")]
    wire_headers.extend([(b"Host", endpoint.authority.encode("ascii")),
                         (b"Accept-Encoding", b"identity"), (b"Connection", b"close")])
    if body or method == "POST":
        wire_headers.append((b"Content-Length", str(len(body)).encode("ascii")))
    if model_key:
        wire_headers.append((b"Authorization", b"Bearer " + model_key.encode("ascii")))
    wire_target = (
        f"{endpoint.scheme}://{endpoint.authority}" + (target if target.startswith("/") else "/" + target)
        if absolute_target else target
    )
    request = h11.Request(method=method, target=wire_target, headers=wire_headers)
    head = connection.send(request) or b""
    chunks = connection.send(h11.Data(data=body)) + connection.send(h11.EndOfMessage())
    return head, chunks


def _decode_body(body: bytes, encoding: str, limit: int) -> bytes:
    if encoding in {"", "identity"}:
        return body
    try:
        if encoding in {"gzip", "deflate"}:
            import zlib
            wbits = 31 if encoding == "gzip" else 15
            try:
                decoder = zlib.decompressobj(wbits)
                out = decoder.decompress(body, limit + 1)
            except zlib.error:
                if encoding != "deflate":
                    raise
                decoder = zlib.decompressobj(-15)
                out = decoder.decompress(body, limit + 1)
            if len(out) > limit or decoder.unconsumed_tail:
                raise _over_limit()
            tail = decoder.flush(limit + 1 - len(out))
            if len(out) + len(tail) > limit:
                raise _over_limit()
            return out + tail
        if encoding == "br":
            import ctypes
            lib = ctypes.CDLL("libbrotlidec.so.1")
            output = ctypes.create_string_buffer(limit + 1)
            output_size = ctypes.c_size_t(limit + 1)
            decode = lib.BrotliDecoderDecompress
            decode.argtypes = [ctypes.c_size_t, ctypes.c_char_p,
                               ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p]
            decode.restype = ctypes.c_int
            result = decode(len(body), body, ctypes.byref(output_size), output)
            if result == 3 or (result == 0 and output_size.value >= limit + 1):
                raise _over_limit()
            if result != 1:
                raise _bad_response()
            decoded = output.raw[:output_size.value]
            if len(decoded) > limit:
                raise _over_limit()
            return decoded
        raise _bad_response()
    except SettingsError:
        raise
    except (OSError, AttributeError) as exc:
        raise _bad_response() from exc
    except Exception as exc:
        raise _bad_response() from exc


async def _read_response(reader: asyncio.StreamReader, connection: h11.Connection,
                         *, deadline: float, limit: int) -> tuple[int, dict[str, str], bytes]:
    body = bytearray()
    content_type = {}
    content_encoding = "identity"
    status = 0
    wire_bytes = 0
    while True:
        _remaining(deadline)
        event = connection.next_event()
        if event is h11.NEED_DATA:
            chunk = await reader.read(_READ_SIZE)
            wire_bytes += len(chunk)
            if wire_bytes > limit + _MAX_HEADER_BYTES:
                raise _over_limit()
            connection.receive_data(chunk)
        elif isinstance(event, h11.InformationalResponse):
            if event.status_code == 101:
                raise _bad_response()
        elif isinstance(event, h11.Response):
            status = event.status_code
            if not 200 <= status < 300:
                # Error responses are bodyless; redirects preserve Location for
                # the bounded revalidation loop in ``_exchange``.
                if 300 <= status < 400:
                    for name, value in event.headers:
                        if name == b"location":
                            return status, {"Location": value.decode("ascii", "ignore")}, b""
                return status, {}, b""
            for name, value in event.headers:
                if name == b"content-encoding":
                    content_encoding = value.strip().lower().decode("ascii", "ignore")
                if name == b"content-length" and int(value) > limit:
                    raise _over_limit()
                if name == b"content-type":
                    media_type = value.split(b";", 1)[0].strip().lower()
                    if media_type in _JSON_TYPES:
                        content_type["Content-Type"] = media_type.decode("ascii")
        elif isinstance(event, h11.Data):
            if len(body) + len(event.data) > limit:
                raise _over_limit()
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage) and status:
            return status, content_type, _decode_body(bytes(body), content_encoding, limit)
        else:
            raise _bad_response()


async def _exchange(policy: OutboundPolicy, endpoint: _Endpoint, *, kind: str, target: str,
                    method: str, headers: httpx.Headers, body: bytes, deadline: float,
                    limit: int, model_key: str | None = None,
                    before_send: Callable[[], None] | None = None) -> tuple[int, dict[str, str], bytes]:
    enforce_engine_egress(kind, action="exchange")
    """Follow at most three same-origin redirects with per-hop validation."""
    current = endpoint
    current_target = target
    current_method = method
    current_body = body
    for redirects in range(4):
        status, response_headers, content = await _exchange_once(
            policy, current, kind=kind, target=current_target, method=current_method,
            headers=headers, body=current_body, deadline=deadline, limit=limit,
            model_key=model_key, before_send=before_send,
        )
        if not 300 <= status < 400:
            return status, response_headers, content
        if redirects >= 3:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        location = response_headers.get("Location")
        if not isinstance(location, str) or not location:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        try:
            next_endpoint = _parse_endpoint(urljoin(current.url, location))
        except SettingsError:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"}) from None
        if current.scheme == "https" and next_endpoint.scheme != "https":
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        if next_endpoint.origin != current.origin:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        if current_method == "POST" and status not in {307, 308}:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        current = next_endpoint
        current_target = next_endpoint.path
    raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})


async def _exchange_once(policy: OutboundPolicy, endpoint: _Endpoint, *, kind: str, target: str,
                    method: str, headers: httpx.Headers, body: bytes, deadline: float,
                    limit: int, model_key: str | None = None,
                    before_send: Callable[[], None] | None = None) -> tuple[int, dict[str, str], bytes]:
    connection = h11.Connection(h11.CLIENT, max_incomplete_event_size=_MAX_HEADER_BYTES)
    try:
        async with asyncio.timeout(_remaining(deadline)):
            approved = await policy._validate(endpoint, kind, deadline)
            reader = None
            writer = None
            try:
                reader, writer, absolute_target = await _connect(policy, approved, deadline)
                head, data = _wire_request(connection, endpoint, method, target, headers, body, model_key,
                                           absolute_target=absolute_target)
            except (h11.LocalProtocolError, UnicodeError, ValueError):
                if writer is not None:
                    writer.transport.abort()
                raise _invalid() from None
            try:
                _remaining(deadline)
                if before_send is not None:
                    before_send()
                _remaining(deadline)
                writer.writelines((head, data))
                await writer.drain()
                return await _read_response(reader, connection, deadline=deadline, limit=limit)
            finally:
                # A connection belongs to one approved origin/IP and one request.
                writer.transport.abort()
    except TimeoutError:
        raise _timeout() from None
    except (h11.ProtocolError, ValueError):
        raise _bad_response() from None
    except OSError:
        raise _unreachable() from None


class GuardedTransport(httpx.AsyncBaseTransport):
    """SDK adapter bound to one canonical model base and cumulative deadline."""

    def __init__(self, policy: OutboundPolicy, base_url: str, *, timeout: float,
                 deadline: float | None = None, api_key: str = "",
                 before_send: Callable[[], None] | None = None) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise _timeout()
        self._policy = policy
        self._endpoint = _parse_endpoint(base_url)
        self._deadline = _deadline(deadline, timeout)
        self._api_key = api_key
        self._before_send = before_send

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        enforce_engine_egress("model", action="transport.handle_async_request")
        if self._before_send is not None:
            self._before_send()
        endpoint = self._endpoint
        for name in _SDK_HEADERS:
            if name in request.headers:
                del request.headers[name]
        url = request.url
        origin = url.scheme, url.raw_host.decode("ascii"), url.port or _DEFAULT_PORTS.get(url.scheme)
        if origin != endpoint.origin or url.username or url.password or url.fragment:
            raise _blocked()
        path = url.raw_path.decode("ascii")
        route = path.removeprefix(endpoint.path)
        if (request.method, route) not in _MODEL_ROUTES or path != endpoint.path + route:
            raise _blocked()
        try:
            body = request.content
        except httpx.RequestNotRead:
            raise _invalid() from None
        if route == "/chat/completions" and b'"stream":true' in body.replace(b" ", b""):
            status, headers, stream = await _exchange_stream(
                self._policy, endpoint, kind="model", target=endpoint.path + route,
                method=request.method, headers=request.headers, body=body,
                deadline=self._deadline, limit=MODEL_LIMIT, model_key=self._api_key,
                before_send=self._before_send,
            )
            headers.setdefault("Content-Type", "text/event-stream")
            return httpx.Response(status, headers=headers, stream=stream, request=request)
        status, headers, content = await _exchange(
            self._policy, endpoint, kind="model", target=endpoint.path + route,
            method=request.method, headers=request.headers, body=body,
            deadline=self._deadline, limit=MODEL_LIMIT, model_key=self._api_key,
            before_send=self._before_send,
        )
        if 200 <= status < 300 and headers.get("Content-Type") != "text/event-stream":
            _json_dict(content, self._deadline)
            headers["Content-Type"] = "application/json"
        elif status >= 500 or status in _RETRIABLE_STATUSES:
            # OpenAI 3.58 schedules backoff outside the transport. Refuse that
            # retry when its maximum jitter bound would cross this deadline.
            retry_count = request.headers.get("X-Stainless-Retry-Count", "0")
            attempt = int(retry_count) if retry_count in {"0", "1", "2", "3"} else 4
            if self._deadline - time.monotonic() <= 0.5 * 2**attempt:
                headers["x-should-retry"] = "false"
        return httpx.Response(status, headers=headers, content=content)


def async_model_client(policy: OutboundPolicy, base_url: str, *, timeout: float,
                       deadline: float | None = None, api_key: str = "",
                       before_send: Callable[[], None] | None = None) -> httpx.AsyncClient:
    enforce_engine_egress("model", action="async_model_client")
    """Build the native OpenAI HTTP client. An empty selected key removes wire auth."""
    base_url = normalize_endpoint(base_url)
    return httpx.AsyncClient(
        base_url=base_url, timeout=timeout, trust_env=False, proxy=None, follow_redirects=False,
        headers={"Accept-Encoding": "identity"},
        transport=GuardedTransport(policy, base_url, timeout=timeout, deadline=deadline,
                                   api_key=api_key, before_send=before_send),
    )


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-JSON constant")


def _json_dict(content: bytes, deadline: float) -> dict:
    try:
        result = json.loads(content, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise _bad_response() from None
    if not isinstance(result, dict):
        raise _bad_response()
    _remaining(deadline)
    return result


def request_json(policy: OutboundPolicy, base_url: str, path: str, *, kind: str = "model",
                 method: str = "GET", payload: dict | None = None, headers: dict | None = None,
                 deadline: float | None = None, limit: int = PROBE_LIMIT,
                 before_send: Callable[[], None] | None = None) -> tuple[int, dict]:
    enforce_engine_egress(kind, action="request_json")
    """Perform a synchronous, single-attempt request on a server-selected path.

    The optional consent read runs after successful TCP/TLS and immediately
    before the first HTTP write. The caller supplies its own task deadline.
    """
    deadline = _deadline(deadline, _PROBE_SECONDS if deadline is None else math.inf)
    from core.security.outbound_privacy import enforce_outbound_http_privacy

    enforce_outbound_http_privacy(kind=kind, base_url=base_url, path=path, payload=payload)
    endpoint = _parse_endpoint(base_url)
    if not isinstance(path, str) or not _safe_path(path):
        raise _invalid()
    if method not in {"GET", "POST"} or (payload is not None and method != "POST"):
        raise _invalid()
    if type(limit) is not int or not 0 < limit <= MODEL_LIMIT:
        raise _invalid()
    try:
        request_headers = httpx.Headers(headers)
        body = b""
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise _invalid() from None
    status, _, content = asyncio.run(_exchange(
        policy, endpoint, kind=kind, target=endpoint.path + path or "/", method=method,
        headers=request_headers, body=body, deadline=deadline, limit=limit, before_send=before_send,
    ))
    if not 200 <= status < 300:
        return status, {}
    return status, _json_dict(content, deadline)


class _GuardedResponseStream(httpx.AsyncByteStream):
    """Incremental response body owned by one validated origin/IP.

    The class never opens a new connection.  It enforces the cumulative wire
    and decoded byte budgets, the absolute deadline, and incremental
    gzip/deflate decoding.  Brotli is decoded in bounded chunks at EOF because
    the linked one-shot decoder is the only dependency available in the
    zero-SDK deployment; that fallback still cannot exceed the byte budget.
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 connection: h11.Connection, *, deadline: float, limit: int,
                 encoding: str, content_length: int | None) -> None:
        self._reader = reader
        self._writer = writer
        self._connection = connection
        self._deadline = deadline
        self._limit = limit
        self._encoding = encoding
        self._content_length = content_length
        self._wire = 0
        self._decoded = 0
        self._closed = False
        self._body = bytearray()
        self._gzip = None
        if encoding in {"gzip", "deflate"}:
            import zlib
            try:
                self._gzip = zlib.decompressobj(31 if encoding == "gzip" else 15)
            except zlib.error:
                self._gzip = zlib.decompressobj(-15)

    async def __aiter__(self):
        try:
            while True:
                _remaining(self._deadline)
                event = self._connection.next_event()
                if event is h11.NEED_DATA:
                    chunk = await self._reader.read(_READ_SIZE)
                    self._wire += len(chunk)
                    if self._wire > self._limit + _MAX_HEADER_BYTES:
                        raise _over_limit()
                    if self._content_length is not None and self._wire > self._content_length:
                        raise _bad_response()
                    self._connection.receive_data(chunk)
                    continue
                if isinstance(event, h11.Data):
                    payload = self._decode_incremental(event.data)
                    if payload:
                        yield payload
                    continue
                if isinstance(event, h11.EndOfMessage):
                    payload = self._flush_incremental()
                    if payload:
                        yield payload
                    return
                if isinstance(event, h11.InformationalResponse):
                    continue
                raise _bad_response()
        finally:
            self.close()

    def _decode_incremental(self, data: bytes) -> bytes:
        if self._encoding in {"", "identity"}:
            out = data
        elif self._encoding == "br":
            self._body.extend(data)
            return b""
        elif self._gzip is not None:
            try:
                out = self._gzip.decompress(data, self._limit + 1 - self._decoded)
            except Exception:
                raise _bad_response() from None
            if self._gzip.unconsumed_tail:
                raise _over_limit()
        else:
            raise _bad_response()
        self._decoded += len(out)
        if self._decoded > self._limit:
            raise _over_limit()
        return out

    def _flush_incremental(self) -> bytes:
        if self._encoding == "br":
            out = _decode_body(bytes(self._body), "br", self._limit - self._decoded)
        elif self._gzip is not None:
            try:
                out = self._gzip.flush(self._limit + 1 - self._decoded)
            except Exception:
                raise _bad_response() from None
        else:
            out = b""
        self._decoded += len(out)
        if self._decoded > self._limit:
            raise _over_limit()
        return out

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._writer.transport.abort()
        except Exception:
            pass


async def _read_response_head(reader: asyncio.StreamReader, connection: h11.Connection,
                              *, deadline: float, limit: int) -> tuple[int, dict[str, str], str, int | None]:
    while True:
        _remaining(deadline)
        event = connection.next_event()
        if event is h11.NEED_DATA:
            chunk = await reader.read(_READ_SIZE)
            if len(chunk) > limit + _MAX_HEADER_BYTES:
                raise _over_limit()
            connection.receive_data(chunk)
            continue
        if isinstance(event, h11.InformationalResponse):
            if event.status_code == 101:
                raise _bad_response()
            continue
        if not isinstance(event, h11.Response):
            raise _bad_response()
        status = event.status_code
        headers: dict[str, str] = {}
        encoding = "identity"
        content_length = None
        for name, value in event.headers:
            if name == b"content-encoding":
                encoding = value.strip().lower().decode("ascii", "ignore")
            if name == b"content-length":
                try:
                    content_length = int(value)
                except ValueError:
                    raise _bad_response() from None
                if content_length > limit:
                    raise _over_limit()
            if name == b"location":
                headers["Location"] = value.decode("ascii", "ignore")
            elif name == b"content-type":
                headers["Content-Type"] = value.decode("ascii", "ignore")
        return status, headers, encoding, content_length


async def _exchange_stream_once(policy: OutboundPolicy, endpoint: _Endpoint, *, kind: str, target: str,
                                method: str, headers: httpx.Headers, body: bytes, deadline: float,
                                limit: int, model_key: str | None = None,
                                before_send: Callable[[], None] | None = None) -> tuple[int, dict[str, str], _GuardedResponseStream]:
    connection = h11.Connection(h11.CLIENT, max_incomplete_event_size=_MAX_HEADER_BYTES)
    try:
        async with asyncio.timeout(_remaining(deadline)):
            approved = await policy._validate(endpoint, kind, deadline)
            reader, writer, absolute_target = await _connect(policy, approved, deadline)
            try:
                head, data = _wire_request(connection, endpoint, method, target, headers, body, model_key,
                                           absolute_target=absolute_target)
            except (h11.LocalProtocolError, UnicodeError, ValueError):
                writer.transport.abort()
                raise _invalid() from None
            try:
                _remaining(deadline)
                if before_send is not None:
                    before_send()
                _remaining(deadline)
                writer.writelines((head, data))
                await writer.drain()
                status, response_headers, encoding, content_length = await _read_response_head(
                    reader, connection, deadline=deadline, limit=limit)
                return status, response_headers, _GuardedResponseStream(
                    reader, writer, connection, deadline=deadline, limit=limit,
                    encoding=encoding, content_length=content_length)
            except BaseException:
                writer.transport.abort()
                raise
    except TimeoutError:
        raise _timeout() from None
    except (h11.ProtocolError, ValueError):
        raise _bad_response() from None
    except OSError:
        raise _unreachable() from None


async def _exchange_stream(policy: OutboundPolicy, endpoint: _Endpoint, *, kind: str, target: str,
                           method: str, headers: httpx.Headers, body: bytes, deadline: float,
                           limit: int, model_key: str | None = None,
                           before_send: Callable[[], None] | None = None) -> tuple[int, dict[str, str], _GuardedResponseStream]:
    current = endpoint
    current_target = target
    current_method = method
    current_body = body
    for redirects in range(4):
        status, response_headers, stream = await _exchange_stream_once(
            policy, current, kind=kind, target=current_target, method=current_method,
            headers=headers, body=current_body, deadline=deadline, limit=limit, model_key=model_key,
            before_send=before_send,
        )
        if not 300 <= status < 400:
            return status, response_headers, stream
        # Drain the redirect body before following it; never yield it to the
        # caller or reuse the connection.
        async for _chunk in stream:
            pass
        if redirects >= 3:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        location = response_headers.get("Location")
        if not location:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        try:
            next_endpoint = _parse_endpoint(urljoin(current.url, location))
        except SettingsError:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"}) from None
        if current.scheme == "https" and next_endpoint.scheme != "https":
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        if next_endpoint.origin != current.origin:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        if current_method == "POST" and status not in {307, 308}:
            raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})
        current = next_endpoint
        current_target = next_endpoint.path
    raise SettingsError("SETTINGS_UPSTREAM_REDIRECT", 502, {"reason": "redirect"})


async def request_stream(policy: OutboundPolicy, base_url: str, path: str, *, kind: str = "model",
                         method: str = "POST", payload: dict | None = None, headers: dict | None = None,
                         deadline: float | None = None, limit: int = MODEL_LIMIT) -> tuple[int, dict[str, str], _GuardedResponseStream]:
    enforce_engine_egress(kind, action="request_stream")
    """Incremental counterpart to request_json for SSE/chat-completions."""
    deadline = _deadline(deadline, _PROBE_SECONDS if deadline is None else math.inf)
    from core.security.outbound_privacy import enforce_outbound_http_privacy

    enforce_outbound_http_privacy(kind=kind, base_url=base_url, path=path, payload=payload)
    endpoint = _parse_endpoint(base_url)
    if not isinstance(path, str) or not _safe_path(path):
        raise _invalid()
    if method not in {"GET", "POST"}:
        raise _invalid()
    try:
        request_headers = httpx.Headers(headers)
        body = b""
        if payload is not None:
            request_headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise _invalid() from None
    return await _exchange_stream(
        policy, endpoint, kind=kind, target=endpoint.path + path or "/", method=method,
        headers=request_headers, body=body, deadline=deadline, limit=limit,
    )
