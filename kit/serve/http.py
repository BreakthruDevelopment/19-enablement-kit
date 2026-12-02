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
   `unknown` before it is ever written. Two further routes to stderr had to be closed, both
   found in review and neither reachable through `log_message`:

   * `socketserver.BaseServer.handle_error` prints a traceback -- with the client's address
     and this package's absolute paths -- when a handler raises, which an aborted request
     does on the body write. `HealthServer` overrides it into one `aborted` log line.
   * `BaseHTTPRequestHandler.send_error` puts the request into both the status line and an
     HTML body (`501 Unsupported method ('FROBNICATE...')`), and the stdlib calls it for an
     unknown method and for an unparseable request line. It is overridden to answer the
     same fixed JSON as every other response.
3. **No privileged work happens.** The spec marks both endpoints public, and they read the
   snapshot and nothing else: no principal, no `assert_can`, no sandbox, no model call, no
   session. There is nothing here for a capability to guard, and inventing one would
   suggest this surface can reach something it cannot.

4. **Every line written is written whole.** This is a threading server, so two handlers
   log at once, and the container runs unbuffered (`PYTHONUNBUFFERED=1` in the
   `Dockerfile`), which means a write reaches the stream immediately rather than waiting
   for a buffer. `print(line)` writes the object and its newline as two separate writes, so
   another thread's object could land between them: measured at 16 threads, 408 of 6400
   lines came out as two concatenated objects, and 540 extra empty lines came with them.
   Since the whole point of the fixed key set is that something downstream can parse these,
   `_emit` writes `line + "\n"` in one call while holding a lock. It is the **lock** that
   carries this; the single write and the flush's placement are defence in depth, and both
   survive being undone -- see `_emit`.

`Server:` is pinned to a fixed token: the stdlib default names the Python version, which is
free reconnaissance and no use to anyone else.
"""

from __future__ import annotations

import json
import sys
import threading
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, TextIO
from urllib.parse import urlsplit

from kit.serve.health import HealthSnapshot

__all__ = [
    "EVENT_ABORTED",
    "EVENT_BAD_PORT",
    "EVENT_BIND_FAILED",
    "EVENT_LISTENING",
    "EVENT_REQUEST",
    "HEALTH_PATHS",
    "LIFECYCLE_FIELDS",
    "LOG_FIELDS",
    "METHOD_OTHER",
    "NO_PORT",
    "ROUTE_HEALTH",
    "ROUTE_UNKNOWN",
    "HealthHandler",
    "HealthServer",
    "build_server",
    "classify",
    "lifecycle_line",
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

# Every key a serve log line may carry, and every value `event` may take. Pinned by
# literal in the tests: a set-equality assertion alone would not notice a key added to both
# the constant and the line.
LOG_FIELDS: Final = ("event", "route", "method", "status")

EVENT_REQUEST: Final = "request"
# A connection that died before its response was written. Carries no address and no
# traceback: that it happened is the whole of what is useful, and the rest is the client's.
EVENT_ABORTED: Final = "aborted"
_EVENTS: Final = frozenset({EVENT_REQUEST, EVENT_ABORTED})

# The server's own lifecycle, which is not a request and does not fit the fields above: a
# port is not a status code and stuffing one into that key would be a lie in the logs. So a
# second fixed-field shape, identified by its own `event`, rather than a widened first one.
# `AGENTS.md` asks for "JSON lines with fixed fields" -- per line, which both shapes are --
# and for `serve` specifically that is not a style preference: this process's stderr IS the
# deployed log stream, so a prose line in it is a line nothing downstream can parse. The
# other commands print prose to stderr because a person is reading it; this one does not.
LIFECYCLE_FIELDS: Final = ("event", "port")

EVENT_LISTENING: Final = "listening"
EVENT_BIND_FAILED: Final = "bind_failed"
EVENT_BAD_PORT: Final = "bad_port"
_LIFECYCLE_EVENTS: Final = frozenset({EVENT_LISTENING, EVENT_BIND_FAILED, EVENT_BAD_PORT})

# `0` means "no port to name", which is what `bad_port` reports: the value that was refused
# is the one thing a line about it must not carry.
NO_PORT: Final = 0

# What `Server:` says. Named for what it is, not `_TOKEN`: the stdlib default names the Python
# version, which is free reconnaissance.
_SERVER_HEADER: Final = "kit"
_NOT_FOUND_BODY: Final = {"error": "not_found"}
_NOT_ALLOWED_BODY: Final = {"error": "method_not_allowed"}

# The only `error` values a response may carry, by status. A status outside this map answers
# `bad_request`: the token comes from the table, never from the status's own phrase, which
# the stdlib builds from the request.
_ERROR_TOKENS: Final = {
    HTTPStatus.BAD_REQUEST: "bad_request",
    HTTPStatus.NOT_FOUND: "not_found",
    HTTPStatus.METHOD_NOT_ALLOWED: "method_not_allowed",
    HTTPStatus.REQUEST_TIMEOUT: "timeout",
    HTTPStatus.REQUEST_URI_TOO_LONG: "request_too_long",
    HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE: "request_too_long",
    HTTPStatus.SERVICE_UNAVAILABLE: "unready",
}

# One lock for both line shapes, because they share one stream. It is the *write* the lock
# has to cover; the flush sits inside it only because that is tidier, and moving it out is a
# mutation that survives -- see `_emit`.
_WRITE_LOCK: Final = threading.Lock()


def _emit(line: str, stream: TextIO | None) -> None:
    """Write one complete line, so a concurrent writer cannot land inside it.

    `print(line, file=..., flush=True)` is three operations -- the object, the newline, the
    flush -- and under `PYTHONUNBUFFERED=1` each reaches the stream on its own. Two handler
    threads logging at once therefore produce `{...}{...}` on one line and an empty line
    after it, which is not a JSON line and not what `AGENTS.md` asks for.

    **One thing carries that: the lock.** It serializes this thread's writes against the
    others', which matters because a stream is free to hand the bytes over in pieces --
    `_SplittingStream` in the tests makes exactly that falsifiable, and removing the lock
    while keeping the single write turns it red.

    The other two are not load-bearing, and saying so is the point of this paragraph:

    * the newline being **part of the string**, so there is one `write` where `print` had
      two, is defence in depth. Measured: with the lock in place, restoring
      `print(line, file=target, flush=True)` -- two writes and a flush, inside the lock --
      passes all 119 tests in `test_serve.py`. It is kept because it does not depend on the
      lock being correct, not because anything today catches its absence;
    * the `flush` sitting inside the lock is tidiness. Moving it out is a surviving
      mutation (measured: the whole serve suite still passes), because the serialized write
      means the buffer only ever holds whole lines.

    Both of those were claimed as load-bearing by earlier comments here -- the flush by the
    one #46 flagged, the single write by the paragraph that replaced it, caught in the
    review of #47. An edit that touches either has not broken anything; an edit that
    touches the lock has. (`19-enablement-kit#46`, finding 3.)
    """
    target = sys.stderr if stream is None else stream
    with _WRITE_LOCK:
        target.write(line + "\n")
        target.flush()


def classify(path: str) -> str:
    """The log token for a request path. Exact matches only; everything else is `unknown`."""
    return ROUTE_HEALTH if path in HEALTH_PATHS else ROUTE_UNKNOWN


def log_line(
    *,
    route: str,
    method: str,
    status: int,
    event: str = EVENT_REQUEST,
    stream: TextIO | None = None,
) -> str:
    """Write one JSON object to stderr over `LOG_FIELDS`, and return what was written.

    The caller has already reduced the route and method to tokens. The belt-and-braces
    check here is that a value which is somehow not one of them is replaced rather than
    written: this is the function that stands between a crafted request line and the logs.
    """
    line = json.dumps(
        {
            "event": event if event in _EVENTS else EVENT_REQUEST,
            "route": route if route in (ROUTE_HEALTH, ROUTE_UNKNOWN) else ROUTE_UNKNOWN,
            "method": method if method in _METHOD_TOKENS else METHOD_OTHER,
            "status": status if 100 <= status <= 599 else 0,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    _emit(line, stream)
    return line


def lifecycle_line(*, event: str, port: int = NO_PORT, stream: TextIO | None = None) -> str:
    """Write one JSON object over `LIFECYCLE_FIELDS`, and return what was written.

    Narrowed the same way as `log_line`: an event outside the closed set, or a port outside
    the range a port can take, is replaced rather than written.
    """
    line = json.dumps(
        {
            "event": event if event in _LIFECYCLE_EVENTS else EVENT_BIND_FAILED,
            "port": port if 0 <= port <= 65535 else NO_PORT,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    _emit(line, stream)
    return line


class HealthHandler(BaseHTTPRequestHandler):
    """Serves the two health paths from a snapshot taken before the server started."""

    protocol_version = "HTTP/1.1"

    # A read timeout, so a half-open connection releases its thread instead of holding one
    # for as long as the client cares to. `handle_one_request` turns the timeout into a
    # closed connection.
    timeout = 10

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
        # `getattr`, because `send_error` runs for a request line that never parsed, and
        # `command` and `path` are unset then.
        command = getattr(self, "command", None)
        token = command.lower() if isinstance(command, str) else METHOD_OTHER
        return token if token in _METHOD_TOKENS else METHOD_OTHER

    def _request_path(self) -> str:
        """The request target's path, or `""` -- which classifies as unknown.

        `urlsplit` raises `ValueError` on a target like `http://[zz]/healthz`: an invalid
        IPv6 literal in the authority. Unhandled, that left the handler raising, so the
        client got a dropped connection instead of a 404 and `handle_error` logged an
        `aborted` line for a request that was merely malformed.
        """
        raw = getattr(self, "path", None)
        if not isinstance(raw, str):
            return ""
        try:
            return urlsplit(raw).path
        except ValueError:
            return ""

    def _route_token(self) -> str:
        return classify(self._request_path())

    def _declared_a_body(self) -> bool:
        """Whether the request said it carried a body, which nothing here ever reads.

        Nothing should: the two routes are GETs. But an unread body stays in the socket and
        the next request on a keep-alive connection starts parsing in the middle of it, so
        `POST /healthz` with four bytes made the *following* `GET /healthz` answer 405, and
        a chunked body made it answer nothing at all. Any declared body therefore closes the
        connection.

        **The question is whether a framing header is present, not what it says.** The first
        version of this asked what the values meant -- a non-empty `Transfer-Encoding`, a
        `Content-Length` above zero -- and review found two ways through it that reproduced
        the symptom above exactly: `Content-Length: -4` (`int("-4") > 0` is False) and a
        `Transfer-Encoding:` with an empty value. Both left bytes in the socket and the
        following `GET /healthz` answered 405. A header that frames a body cannot be
        interpreted here, because interpreting it is precisely what this handler does not do;
        its presence is the whole of what is knowable. So: any `Transfer-Encoding` at all, and
        any `Content-Length` that is not exactly zero -- unparseable included, since those
        most need the connection gone.

        **A repeated `Content-Length` counts as a body on the strength of being repeated.**
        `headers.get` returns only the *first* of a repeated header, so

            GET /healthz HTTP/1.1
            Content-Length: 0
            Content-Length: 4

            XXXX

        read as a declared length of zero: answered 200 with no close, `XXXX` left in the
        socket, and the following `GET /healthz` on that connection answered 405 -- N1's
        symptom exactly, and on `/api/health` what `exit 3`s the deploy. Measured at
        `f8efbb2`: two bodies came back, the second a 405. It is order-dependent, which is
        why reading one value cannot be the test -- `4` then `0` already closed. `get_all` is
        how the presence rule above sees all of them.

        RFC 7230 draws a line this code deliberately does not. §3.3.3 item 4 makes
        *differing* repeated lengths an unrecoverable error, which a server answers 400 and
        closes; §3.3.2 lets a repetition of the *same* value be either rejected as invalid
        or collapsed to one field. Telling the two cases apart means comparing the values,
        and not interpreting them is the whole of this method -- so closing covers both
        without the comparison.

        **What this server actually answers is 200 and a close, in both cases, and that is
        neither of the answers either section names.** It does the close half of §3.3.3's
        requirement and not the 400; it neither rejects nor collapses in §3.3.2's. It is
        conformant by a third route instead: a server may close any connection at any time
        (§6.1, §6.3), and once it does, the framing ambiguity cannot reach a following
        request -- which is the only harm here, since the body bytes are never read or
        interpreted. The 200 is honest on its own terms: the health route's answer does not
        depend on the body, so the status is not in doubt even when the framing is.

        (Two earlier drafts of this paragraph overstated that. The first cited §3.3.3 for
        both cases and called closing "required" throughout; the second fixed the sections
        but still implied this server gives one of the answers they name. Both were caught
        in review of #47 -- the same overclaiming-comment class as finding 3 of this very
        PR, twice, one level down.)

        (`19-enablement-kit#46` recorded this against `POST /healthz`, which does not in
        fact reproduce it: a POST is answered 405, and a status at or above 400 closes the
        connection whatever this method returns. The shape has to be a method the health
        route answers 200, so a GET.)
        """
        headers = getattr(self, "headers", None)
        if headers is None:
            return False
        if headers.get("Transfer-Encoding") is not None:
            return True
        # `get_all`, not `get`: see the repeated-header paragraph above. Returns `None` when
        # the header is absent, so the falsy check covers both that and an empty list.
        lengths = headers.get_all("Content-Length")
        if not lengths:
            return False
        if len(lengths) > 1:
            return True
        try:
            return int(lengths[0].strip()) != 0
        except ValueError:
            return True

    def _respond(self, status: HTTPStatus, body: dict[str, object], *, with_body: bool) -> None:
        payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        # Close on anything that is not a plain success, and on any request that declared a
        # body. The stdlib's `send_error` sent `Connection: close`, and overriding it dropped
        # that header -- which was doing two jobs, because `send_header` turns it into
        # `close_connection = True`. Without it a 1 MB request line drew sixteen 414s down
        # one connection where the stdlib sends one and hangs up.
        close = status >= HTTPStatus.BAD_REQUEST or self._declared_a_body()
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json")
        if status is HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if close:
            self.send_header("Connection", "close")
            # `send_header` already sets this from the value above; stated anyway, so the
            # behaviour does not rest on that side effect going unnoticed by a later edit.
            self.close_connection = True
        self.end_headers()
        # A HEAD response carries headers and no body, whatever the status. The stdlib
        # guards its own error bodies with the same check; `do_HEAD` passes `with_body=False`
        # already, but `send_error` and `_refuse_method` can both run during a HEAD.
        if with_body and getattr(self, "command", None) != "HEAD":
            self.wfile.write(payload)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Answer the stdlib's error paths ourselves, dropping `message` and `explain`.

        The stdlib builds both from the request: the status line becomes
        `501 Unsupported method ('<whatever was sent>')` and the body an HTML page
        repeating it. `%r` and `html.escape` keep that from being an injection, but it is
        still the request coming back, and those responses carry neither `no-store` nor
        `nosniff`. A method we do not implement is answered 405 with `Allow`, which is what
        the header on every other refusal already promises -- the stdlib's own answer is
        501, and the two disagreeing is how `TRACE` ended up outside the contract.
        """
        if code == HTTPStatus.NOT_IMPLEMENTED:
            self._refuse_method()
            return
        try:
            status = HTTPStatus(code)
        except ValueError:
            status = HTTPStatus.BAD_REQUEST
        self._respond(status, {"error": _ERROR_TOKENS.get(status, "bad_request")}, with_body=True)
        log_line(route=self._route_token(), method=self._method_token(), status=status.value)

    def _handle(self, *, with_body: bool) -> None:
        route = classify(self._request_path())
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
            route=self._route_token(),
            method=self._method_token(),
            status=HTTPStatus.METHOD_NOT_ALLOWED.value,
        )

    do_POST = _refuse_method
    do_PUT = _refuse_method
    do_PATCH = _refuse_method
    do_DELETE = _refuse_method
    do_OPTIONS = _refuse_method


class HealthServer(ThreadingHTTPServer):
    """`ThreadingHTTPServer` with its error path closed.

    `BaseServer.handle_error` prints `traceback.print_exc()` plus the client's address to
    stderr. A client that aborts mid-response makes the body write raise, so one RST is
    enough to push a kilobyte of traceback -- carrying this package's absolute paths and
    that address -- into the deploy's logs, per request. One line instead.
    """

    def handle_error(self, request: object, client_address: object) -> None:
        log_line(event=EVENT_ABORTED, route=ROUTE_UNKNOWN, method=METHOD_OTHER, status=0)


def build_server(host: str, port: int, snapshot: HealthSnapshot) -> HealthServer:
    """Bind a server. `port` 0 asks the kernel for a free one, which is what tests use."""
    return HealthServer((host, port), partial(HealthHandler, snapshot=snapshot))


def serve_forever(server: ThreadingHTTPServer) -> None:
    try:
        server.serve_forever()
    finally:
        server.server_close()
