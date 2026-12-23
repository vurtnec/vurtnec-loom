"""
Shared outbound proxy + resilient ``requests`` session helper.

Why this exists
---------------
On machines where a corporate SASE/zero-trust client (e.g. Aliyun SASE)
hijacks the system DNS resolver, plain ``requests`` calls can resolve a
target hostname to a *fake* IP (e.g. ``197.18.x.x``) that belongs to the
SASE tunnel. When a separate TUN proxy (e.g. Clash/Mihomo) also runs with
its own fake-ip range (``198.18.x.x``), the two fake-ip spaces collide:
Clash's TUN grabs the packet but cannot reverse-map ``197.18.x.x`` back to
the original hostname, so no rule matches and the TLS handshake is killed
mid-stream — surfacing as::

    SSLError(SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]')))

Forcing the HTTP client through Clash's *HTTP* proxy port (``127.0.0.1:7890``)
sidesteps the whole DNS/routing collision: Clash resolves the hostname
itself and the connection completes cleanly.

This module centralises proxy detection so both the Teams (Graph) client and
the Feishu (lark-oapi) client share one source of truth and one retry policy.
"""

from __future__ import annotations

import os
from typing import Optional

import requests
from requests.adapters import HTTPAdapter

try:  # urllib3 v1 (requests<2.32) and v2 expose retry differently
    from urllib3.util.retry import Retry
except ImportError:  # pragma: no cover - extremely old urllib3
    from requests.packages.urllib3.util.retry import Retry  # type: ignore


# Priority order for resolving the proxy URL:
#   1. CLASH_PROXY            (explicit per-host override)
#   2. HTTPS_PROXY / https_proxy
#   3. HTTP_PROXY  / http_proxy
#   4. macOS system proxy     (best-effort; see _system_https_proxy)
_DEFAULT_PROXY_CANDIDATES = ("127.0.0.1:7890", "127.0.0.1:7897", "127.0.0.1:1087")


def resolve_outbound_proxy() -> Optional[str]:
    """
    Return a proxy URL suitable for ``requests`` ``proxies={'https': ...}``,
    or ``None`` if no proxy should be used.

    Explicit env vars win. Otherwise we *probe* common local proxy ports —
    but only return one if something is actually listening — so environments
    without a proxy are left untouched (zero behaviour change).
    """
    for var in ("CLASH_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(var)
        if val:
            return val

    # Best-effort: detect a live local proxy without forcing one on.
    import socket

    for host_port in _DEFAULT_PROXY_CANDIDATES:
        host, _, port = host_port.partition(":")
        try:
            with socket.create_connection((host, int(port or "7890")), timeout=0.25):
                return f"http://{host_port}"
        except OSError:
            continue
    return None


def build_proxies() -> Optional[dict]:
    """Return a ``proxies`` dict for ``requests`` (both http+https), or ``None``."""
    proxy = resolve_outbound_proxy()
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def build_resilient_session(
    *,
    total_retries: int = 3,
    backoff_factor: float = 0.6,
    proxies: Optional[dict] = None,
) -> requests.Session:
    """
    Build a ``requests.Session`` that:

    * routes through the resolved outbound proxy (when one exists), and
    * retries on the transient connection/SSL errors we see when a proxy
      briefly drops a TLS tunnel.

    ``proxies=None`` means "auto-resolve" via :func:`build_proxies`.
    """
    session = requests.Session()

    if proxies is None:
        proxies = build_proxies()
    if proxies:
        # Force these destinations through the proxy even if the process
        # environment tries to bypass it (NO_PROXY=*, per-host exclusions, …).
        session.proxies.update(proxies)
        session.trust_env = False

    # Retry on the exact failure mode in the logs (connection reset / SSL EOF)
    # plus standard transient status codes. urllib3 only retries on the
    # *connection* phase, never on a request body that has already started
    # streaming — which is exactly what we want here.
    retry = Retry(
        total=total_retries,
        connect=total_retries,
        read=total_retries,
        backoff_factor=backoff_factor,
        status_forcelist=(500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def curl_proxy_args() -> list:
    """
    Return argv fragments that force ``curl`` through the resolved proxy,
    e.g. ``["--proxy", "http://127.0.0.1:7890"]``. Empty when no proxy.

    Notifiers shell out to ``curl`` and do not read the Python process's
    proxy settings, so we must pass the proxy explicitly.
    """
    proxy = resolve_outbound_proxy()
    if not proxy:
        return []
    return ["--proxy", proxy]


def install_websockets_proxy() -> None:
    """
    Make the WebSocket long connection route through the resolved proxy when
    one is present, doing nothing otherwise.

    lark-oapi calls ``await websockets.connect(conn_url)`` with no proxy
    argument. Support for routing WSS through an HTTP proxy differs wildly
    across websockets versions, so we branch:

    * **websockets >= 14**: ``connect(..., proxy=<url>)`` is supported
      natively — wrap ``connect`` to inject the kwarg.
    * **websockets 12 / 13**: no ``proxy`` kwarg exists. The only reliable
      path is to pre-open a TCP socket to the proxy (after an HTTP CONNECT
      tunnel) and hand it to ``connect(..., sock=<fd>)``. We patch
      ``asyncio.loop.create_connection`` so the WS client's transport is
      built on top of that tunneled socket.

    When no proxy is resolved (the common case once a hijacking SASE client
    is removed), this is a complete no-op — the WS connection goes direct.
    """
    proxy = resolve_outbound_proxy()
    if not proxy:
        return

    import websockets

    if getattr(websockets.connect, "_proxy_patched", False):
        return

    import inspect as _inspect

    # Detect whether this websockets version supports the ``proxy`` kwarg.
    try:
        _sig = _inspect.signature(websockets.connect.__init__)
        _supports_proxy_kwarg = "proxy" in _sig.parameters
    except (TypeError, ValueError):
        _supports_proxy_kwarg = False

    if _supports_proxy_kwarg:
        # websockets >= 14 path: native proxy support.
        _orig_connect = websockets.connect

        class _ProxiedConnect(_orig_connect):  # type: ignore[misc, valid-type]
            def __init__(self, *args, **kwargs):
                kwargs.setdefault("proxy", proxy)
                super().__init__(*args, **kwargs)

        _ProxiedConnect._proxy_patched = True
        websockets.connect = _ProxiedConnect  # type: ignore[assignment]
        return

    # websockets 12 / 13 path: tunnel a raw socket through the HTTP proxy
    # and feed it to connect() via ``sock``. We patch the event loop's
    # create_connection so the CONNECT handshake runs transparently before
    # the WSS transport is layered on top.
    import asyncio as _asyncio
    from urllib.parse import urlparse as _urlparse

    _parsed = _urlparse(proxy)
    _proxy_host = _parsed.hostname or "127.0.0.1"
    _proxy_port = _parsed.port or 7890

    def _connect_via_proxy(target_host: str, target_port: int):
        """Open a TCP socket to the proxy and issue HTTP CONNECT to tunnel."""
        import socket as _socket

        sock = _socket.create_connection((_proxy_host, _proxy_port), timeout=10)
        req = (
            f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
            f"Host: {target_host}:{target_port}\r\n"
            f"Proxy-Connection: keep-alive\r\n\r\n"
        ).encode()
        sock.sendall(req)
        resp = sock.recv(4096)
        if b" 200 " not in resp.split(b"\r\n", 1)[0]:
            sock.close()
            raise ConnectionError(
                f"proxy CONNECT to {target_host}:{target_port} via "
                f"{_proxy_host}:{_proxy_port} failed: {resp[:120]!r}"
            )
        return sock

    _orig_create_connection = _asyncio.BaseEventLoop.create_connection

    def _patched_create_connection(self, protocol_factory, host=None, port=None, **kwargs):
        # Only intercept WSS upgrades (transport_factory wants a raw socket).
        # If the caller already supplied a sock, leave them alone.
        if host and port and "sock" not in kwargs and "ssl" in kwargs:
            try:
                sock = _connect_via_proxy(host, port)
                kwargs["sock"] = sock
                # asyncio forbids passing both host/port and sock together.
                kwargs["server_hostname"] = host
                host = None
                port = None
            except OSError:
                pass  # fall through to the original (direct) behaviour
        return _orig_create_connection(self, protocol_factory, host, port, **kwargs)

    _asyncio.BaseEventLoop.create_connection = _patched_create_connection  # type: ignore[assignment]
    websockets.connect._proxy_patched = True  # type: ignore[attr-defined]
