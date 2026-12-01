"""The server: two health paths, a 404 for everything else, and a log line that cannot
carry the request.

Three properties are worth more here than features, because this is the one surface in the
repo that unauthenticated strangers reach:

1. **Nothing from the request reaches a response body.** The bodies are built from the
   startup snapshot and fixed strings; no path, header or query is echoed. An error message
   assembled from parsed input is this project's second-most-repeated defect.
2. **Nothing from the request reaches a log line.** `BaseHTTPRequestHandler.log_message`
   writes `self.requestline` -- the raw bytes a stranger sent -- to stderr, so it is
   overridden rather than left alone. What is logged instead is a fixed key set whose
   values are a closed set of tokens and a status code. The path is reduced to `health` or
   `unknown` before it is ever written.
3. **No privileged work happens.** The spec marks both endpoints public, and they read the
   snapshot and nothing else: no principal, no `assert_can`, no sandbox, no model call, no
   session. There is nothing here for a capability to guard, and inventing one would
   suggest this surface can reach something it cannot.

`Server:` is pinned to a fixed token: the stdlib default names the Python version, which is
free reconnaissance and no use to anyone else.
"""

from __future__ import annotations

import json
import sys
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, TextIO
from urllib.parse import urlsplit

from kit.serve.health import HealthSnapshot

__all__ = [
    "HEALTH_PATHS",
    "LOG_FIELDS",
    "METHOD_OTHER",
    "ROUTE_HEALTH",
    "ROUTE_UNKNOWN",
    "HealthHandler",
    "build_server",
    "classify",
    "log_line",
    "serve_forever",
]

# `/healthz` is the spec's. `/api/health` is the path `30-apps-infra`'s AWS deploy gate
# curls for every app, hardcoded at `deploy/aws.sh:336`; `30-apps-infra#101` would make it
# configurable, and until that lands this alias is what keeps the gate from `exit 3`-ing.
# One body function behind both, so they cannot drift into disagreeing about health.
HEALTH_PATHS: Final = ("/healthz", "/api/health")

# Routes, as log tokens. The request path is mapped into this closed set and discarded.
ROUTE_HEALTH: Final = "health"
ROUTE_UNKNOWN: Final = "unknown"

# Methods, as log tokens. Anything else is `other`: a method name is request-controlled.
_METHOD_TOKENS: Final = frozenset({"get", "head"})
METHOD_OTHER: Final = "other"

# Every key a serve log line may carry.
LOG_FIELDS: Final = ("event", "route", "method", "status")

# What `Server:` says. Named for what it is, not `_TOKEN`: the stdlib default names the Python
# version, which is free reconnaissance.
_SERVER_HEADER: Final = "kit"
_NOT_FOUND_BODY: Final = {"error": "not_found"}
_NOT_ALLOWED_BODY: Final = {"error": "method_not_allowed"}


def classify(path: str) -> str:
    """The log token for a request path. Exact matches only; everything else is `unknown`."""
    return ROUTE_HEALTH if path in HEALTH_PATHS else ROUTE_UNKNOWN


def log_line(*, route: str, method: str, status: int, stream: TextIO | None = None) -> str:
    """Write one JSON object to stderr over `LOG_FIELDS`, and return what was written.

    The caller has already reduced the route and method to tokens. The belt-and-braces
    check here is that a value which is somehow not one of them is replaced rather than
    written: this is the function that stands between a crafted request line and the logs.
    """
    line = json.dumps(
        {
            "event": "request",
            "route": route if route in (ROUTE_HEALTH, ROUTE_UNKNOWN) else ROUTE_UNKNOWN,
            "method": method if method in _METHOD_TOKENS else METHOD_OTHER,
            "status": status if 100 <= status <= 599 else 0,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    print(line, file=stream if stream is not None else sys.stderr, flush=True)
    return line


class HealthHandler(BaseHTTPRequestHandler):
    """Serves the two health paths from a snapshot taken before the server started."""

    protocol_version = "HTTP/1.1"

    def __init__(self, *args: Any, snapshot: HealthSnapshot, **kwargs: Any) -> None:
        # Before `super().__init__`: the base class handles the whole request inside its
        # own constructor, so an attribute set afterwards would not exist during it.
        self.snapshot = snapshot
        super().__init__(*args, **kwargs)

    # -- what gets written out --------------------------------------------------------

    def version_string(self) -> str:
        return _SERVER_HEADER

    def log_message(self, format: str, *args: Any) -> None:
        """Drop the stdlib's line. It carries `self.requestline` verbatim."""

    def log_error(self, format: str, *args: Any) -> None:
        """Same: the base class's error path also formats the raw request line."""

    # -- routing ----------------------------------------------------------------------

    def _method_token(self) -> str:
        token = self.command.lower()
        return token if token in _METHOD_TOKENS else METHOD_OTHER

    def _respond(self, status: HTTPStatus, body: dict[str, object], *, with_body: bool) -> None:
        payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json")
        if status is HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if with_body:
            self.wfile.write(payload)

    def _handle(self, *, with_body: bool) -> None:
        path = urlsplit(self.path).path
        route = classify(path)
        if route == ROUTE_HEALTH:
            status = HTTPStatus.OK if self.snapshot.ok else HTTPStatus.SERVICE_UNAVAILABLE
            body: dict[str, object] = self.snapshot.body()
        else:
            status = HTTPStatus.NOT_FOUND
            body = dict(_NOT_FOUND_BODY)
        self._respond(status, body, with_body=with_body)
        log_line(route=route, method=self._method_token(), status=status.value)

    # The stdlib dispatches on these exact names, hence the casing.
    def do_GET(self) -> None:
        self._handle(with_body=True)

    def do_HEAD(self) -> None:
        self._handle(with_body=False)

    def _refuse_method(self) -> None:
        self._respond(HTTPStatus.METHOD_NOT_ALLOWED, dict(_NOT_ALLOWED_BODY), with_body=True)
        log_line(
            route=classify(urlsplit(self.path).path),
            method=self._method_token(),
            status=HTTPStatus.METHOD_NOT_ALLOWED.value,
        )

    do_POST = _refuse_method
    do_PUT = _refuse_method
    do_PATCH = _refuse_method
    do_DELETE = _refuse_method
    do_OPTIONS = _refuse_method


def build_server(host: str, port: int, snapshot: HealthSnapshot) -> ThreadingHTTPServer:
    """Bind a server. `port` 0 asks the kernel for a free one, which is what tests use."""
    return ThreadingHTTPServer((host, port), partial(HealthHandler, snapshot=snapshot))


def serve_forever(server: ThreadingHTTPServer) -> None:
    try:
        server.serve_forever()
    finally:
        server.server_close()
