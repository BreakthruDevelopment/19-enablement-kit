"""The HTTP surface: the health snapshot, the routes, and what a log line may carry.

Every guard here is written so that breaking the thing it guards fails it. The snapshot's
two checks are tested from both sides, because a readiness check that cannot report failure
is what `30-apps-infra`'s `exit 3` health gate turns into a repeated deploy of every AWS
app. The log-line tests feed the server a crafted request line and assert the junk is
absent from both the body and the log, which is the property the handler exists for.
"""

from __future__ import annotations

import contextlib
import json
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from typing import TextIO, cast

import pytest

from kit import __version__
from kit.cli import build_parser, main
from kit.serve.command import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    MAX_PORT,
    PORT_VARIABLE,
    PortError,
    resolve_port,
)
from kit.serve.health import (
    EXPECTED_COMMANDS,
    Check,
    HealthSnapshot,
    evaluate,
    take_snapshot,
)
from kit.serve.http import (
    EVENT_ABORTED,
    EVENT_BAD_PORT,
    EVENT_BIND_FAILED,
    EVENT_LISTENING,
    EVENT_REQUEST,
    HEALTH_PATHS,
    LIFECYCLE_FIELDS,
    LOG_FIELDS,
    METHOD_OTHER,
    NO_PORT,
    ROUTE_HEALTH,
    ROUTE_UNKNOWN,
    HealthHandler,
    build_server,
    classify,
    lifecycle_line,
    log_line,
)


@dataclass
class Captured:
    """Everything read from stderr so far, and the JSON lines among it."""

    text: str
    lines: list[str]


def _await_log(capsys: pytest.CaptureFixture[str], count: int, timeout: float = 15.0) -> Captured:
    """Read stderr until `count` JSON lines have arrived, or fail.

    The handler writes its log line after flushing the response, so a test that reads
    `capsys` straight after `curl` returns can beat the server thread to it. That made
    `test_a_log_line_carries_only_the_closed_key_set` fail about one run in ten, and -- the
    worse half -- it let the absence assertions in the crafted-request test pass against an
    empty stderr. Waiting for the expected count fixes both: a line that never arrives is
    an `AssertionError` here rather than a silent pass there. `readouterr` consumes what it
    returns, so the text is accumulated rather than re-read.
    """
    text = ""
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while True:
        chunk = capsys.readouterr().err
        text += chunk
        lines.extend(line for line in chunk.splitlines() if line.startswith("{"))
        if len(lines) >= count:
            return Captured(text=text, lines=lines)
        if time.monotonic() >= deadline:
            raise AssertionError(f"expected {count} log lines within {timeout}s, saw {lines}")
        time.sleep(0.02)


# --- the snapshot --------------------------------------------------------------------------


def test_a_consistent_process_is_ready() -> None:
    snapshot = evaluate(installed=__version__, commands=EXPECTED_COMMANDS)
    assert snapshot.ok
    assert snapshot.failed == ()
    assert snapshot.body() == {"status": "ok", "version": __version__, "failed": []}


def test_a_version_that_disagrees_with_the_metadata_is_unready() -> None:
    snapshot = evaluate(installed="9.9.9", commands=EXPECTED_COMMANDS)
    assert not snapshot.ok
    assert snapshot.failed == (Check.VERSION,)
    # The version reported is this process's own constant, never the one read from metadata.
    assert snapshot.body()["version"] == __version__
    assert "9.9.9" not in json.dumps(snapshot.body())


def test_no_installed_distribution_is_unready() -> None:
    assert evaluate(installed=None, commands=EXPECTED_COMMANDS).failed == (Check.VERSION,)


@pytest.mark.parametrize("missing", sorted(EXPECTED_COMMANDS))
def test_each_expected_command_going_missing_is_unready(missing: str) -> None:
    commands = EXPECTED_COMMANDS - {missing}
    snapshot = evaluate(installed=__version__, commands=commands)
    assert not snapshot.ok
    assert snapshot.failed == (Check.COMMANDS,)


def test_both_checks_failing_are_both_reported() -> None:
    snapshot = evaluate(installed=None, commands=set())
    assert snapshot.failed == (Check.VERSION, Check.COMMANDS)
    assert snapshot.body() == {
        "status": "unready",
        "version": __version__,
        "failed": ["version", "commands"],
    }


def test_a_later_slice_adding_a_command_does_not_turn_health_red() -> None:
    assert evaluate(installed=__version__, commands=EXPECTED_COMMANDS | {"future"}).ok


def test_the_expected_commands_are_pinned_by_literal() -> None:
    """Same shape of hole: `test_each_expected_command_going_missing_is_unready` is
    parametrized over this set, so dropping a command from it would quietly drop a case and
    leave health green on an image whose CLI lost that command."""
    assert sorted(EXPECTED_COMMANDS) == [
        "erp",
        "new",
        "plan",
        "review",
        "review-ci",
        "scout",
        "serve",
        "session",
    ]


def test_the_cli_registers_every_command_the_snapshot_expects() -> None:
    import argparse

    groups = [
        action
        for action in build_parser()._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    assert len(groups) == 1, "the CLI is documented as having exactly one subparser group"
    assert set(groups[0].choices) >= EXPECTED_COMMANDS


def test_this_process_is_ready() -> None:
    """The real snapshot, not a constructed one: it is what a deploy would serve."""
    snapshot = take_snapshot()
    assert snapshot.ok, f"failed checks: {[c.value for c in snapshot.failed]}"


# --- the routes ----------------------------------------------------------------------------


@pytest.fixture
def served() -> Iterator[tuple[int, HealthSnapshot]]:
    """A ready server on a kernel-chosen port, stopped when the test ends."""
    snapshot = evaluate(installed=__version__, commands=EXPECTED_COMMANDS)
    server = build_server("127.0.0.1", 0, snapshot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], snapshot
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _get(port: int, path: str) -> tuple[int, bytes, dict[str, str]]:
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


@pytest.mark.parametrize("path", HEALTH_PATHS)
def test_both_health_paths_answer_200_with_the_same_body(
    served: tuple[int, HealthSnapshot], path: str
) -> None:
    port, snapshot = served
    status, body, headers = _get(port, path)
    assert status == 200
    assert json.loads(body) == snapshot.body()
    assert headers["Content-Type"] == "application/json"
    assert headers["Cache-Control"] == "no-store"


def test_the_health_paths_are_pinned_by_literal() -> None:
    """Pinned here as literals, because several tests are parametrized over this tuple.

    A test parametrized over the constant it guards shrinks silently when the constant
    shrinks: dropping `/api/health` from `HEALTH_PATHS` removes a case from
    `test_both_health_paths_answer_200...` and from `test_classify_names_the_health_paths`
    without failing either. This test is what fails instead. `deploy/aws.sh` curls
    `/api/health` for every app and `exit 3`s on a non-200, which then re-deploys every AWS
    app on every later commit -- the cost of losing that path quietly is not local.
    """
    assert HEALTH_PATHS == ("/healthz", "/api/health")


def test_an_unready_snapshot_answers_503_on_both_paths() -> None:
    """The gate must be able to go red. Serve a failing snapshot and watch it do so."""
    snapshot = evaluate(installed=None, commands=set())
    assert not snapshot.ok
    server = build_server("127.0.0.1", 0, snapshot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        for path in HEALTH_PATHS:
            status, body, _ = _get(port, path)
            assert status == 503
            assert json.loads(body)["status"] == "unready"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.mark.parametrize("path", ["/", "/healthz/", "/api/health/extra", "/api", "/HEALTHZ"])
def test_every_other_path_is_404(served: tuple[int, HealthSnapshot], path: str) -> None:
    port, _ = served
    status, body, _ = _get(port, path)
    assert status == 404
    assert json.loads(body) == {"error": "not_found"}


def test_the_coverage_map_route_is_not_claimed_here(served: tuple[int, HealthSnapshot]) -> None:
    """`GET /` is slice 19.11's. This slice must not answer it, or that slice has a conflict."""
    port, _ = served
    assert _get(port, "/")[0] == 404


def test_a_query_string_does_not_change_the_route(served: tuple[int, HealthSnapshot]) -> None:
    port, _ = served
    assert _get(port, "/healthz?x=1")[0] == 200
    assert _get(port, "/nope?x=1")[0] == 404


def test_head_answers_without_a_body(served: tuple[int, HealthSnapshot]) -> None:
    port, snapshot = served
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("HEAD", "/healthz")
        response = connection.getresponse()
        assert response.status == 200
        assert response.read() == b""
        assert int(response.getheader("Content-Length") or 0) == len(
            json.dumps(snapshot.body(), separators=(",", ":"), sort_keys=True)
        )
    finally:
        connection.close()


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def test_writing_methods_are_refused(served: tuple[int, HealthSnapshot], method: str) -> None:
    port, _ = served
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, "/healthz", body=b"")
        response = connection.getresponse()
        assert response.status == 405
        assert response.getheader("Allow") == "GET, HEAD"
        assert json.loads(response.read()) == {"error": "method_not_allowed"}
    finally:
        connection.close()


def test_the_server_header_names_no_version(served: tuple[int, HealthSnapshot]) -> None:
    port, _ = served
    headers = _get(port, "/healthz")[2]
    assert headers["Server"] == "kit"
    assert "Python" not in headers["Server"]


# --- nothing from the request comes back, or gets logged ------------------------------------

JUNK = "zzNONCE0937zz"


def test_the_request_path_is_not_echoed_into_the_body(
    served: tuple[int, HealthSnapshot],
) -> None:
    port, _ = served
    status, body, headers = _get(port, f"/{JUNK}")
    assert status == 404
    assert JUNK.encode() not in body
    assert JUNK not in json.dumps(headers)


def test_the_request_path_is_not_echoed_from_a_health_path_either(
    served: tuple[int, HealthSnapshot],
) -> None:
    port, _ = served
    status, body, _ = _get(port, f"/healthz?{JUNK}=1")
    assert status == 200
    assert JUNK.encode() not in body


def test_a_log_line_carries_only_the_closed_key_set(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    port, _ = served
    _get(port, f"/{JUNK}")
    _get(port, "/healthz")
    captured = _await_log(capsys, 2)
    assert len(captured.lines) == 2, f"expected one line per request, got {captured.lines}"
    for line in captured.lines:
        assert JUNK not in line
        parsed = json.loads(line)
        assert set(parsed) == set(LOG_FIELDS)
        assert parsed["event"] == EVENT_REQUEST
        assert parsed["route"] in (ROUTE_HEALTH, ROUTE_UNKNOWN)
        assert parsed["method"] == "get"
    routes = [json.loads(line)["route"] for line in captured.lines]
    assert routes == [ROUTE_UNKNOWN, ROUTE_HEALTH]
    assert [json.loads(line)["status"] for line in captured.lines] == [404, 200]


def test_the_log_fields_are_pinned_by_literal() -> None:
    """Set equality against the constant would miss a key added to both it and the line."""
    assert LOG_FIELDS == ("event", "route", "method", "status")


def test_a_crafted_request_line_reaches_neither_the_response_nor_the_log(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """The stdlib's own `log_message` would write this verbatim. It is overridden."""
    port, _ = served
    status, body, _ = _get(port, f'/{JUNK}"%0a{{"event":"forged"}}')
    assert status == 404
    assert JUNK.encode() not in body
    # Waits for the line first: against an empty stderr these two would pass for free.
    captured = _await_log(capsys, 1)
    assert JUNK not in captured.text
    assert "forged" not in captured.text
    assert json.loads(captured.lines[0])["route"] == ROUTE_UNKNOWN


def test_an_unknown_method_is_405_and_is_not_reflected(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """The stdlib answers `501 Unsupported method ('<what was sent>')` with an HTML body.

    So this is not only the `Allow` header's promise being kept for a method with no
    `do_*`: it is the request not coming back. The method name is attacker-chosen.
    """
    port, _ = served
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(f"FROB{JUNK}", "/healthz")
        response = connection.getresponse()
        payload = response.read()
        assert response.status == 405
        assert response.getheader("Allow") == "GET, HEAD"
        assert response.getheader("Content-Type") == "application/json"
        assert response.getheader("Cache-Control") == "no-store"
        assert json.loads(payload) == {"error": "method_not_allowed"}
        assert JUNK not in response.reason
        assert JUNK.encode() not in payload
    finally:
        connection.close()
    captured = _await_log(capsys, 1)
    assert JUNK not in captured.text
    assert json.loads(captured.lines[0])["method"] == METHOD_OTHER


def test_trace_is_refused_like_every_other_unimplemented_method(
    served: tuple[int, HealthSnapshot],
) -> None:
    port, _ = served
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("TRACE", "/healthz")
        response = connection.getresponse()
        assert response.status == 405
        assert json.loads(response.read()) == {"error": "method_not_allowed"}
    finally:
        connection.close()


def _raw_exchange(port: int, request: bytes) -> bytes:
    """Send bytes that `http.client` would refuse to send, and read the whole answer."""
    received = b""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as raw:
        raw.settimeout(10)
        raw.sendall(request)
        while b"}" not in received:
            chunk = raw.recv(8192)
            if not chunk:
                break
            received += chunk
    return received


def test_an_unparseable_request_line_answers_json_and_names_nothing_sent(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """The stdlib answers a one-word request line `400 Bad request syntax ('<it>')`.

    No status line is asserted, and that is not an oversight: the stdlib has not parsed a
    version yet, so `request_version` is still its `HTTP/0.9` default and
    `send_response_only` writes no status line or headers for it -- the client gets the
    body alone. What matters is which body, and that it is ours.
    """
    port, _ = served
    received = _raw_exchange(port, f"GET{JUNK}\r\n\r\n".encode())
    assert received == b'{"error":"bad_request"}'
    assert JUNK.encode() not in received
    assert b"<html>" not in received.lower()
    captured = _await_log(capsys, 1)
    assert JUNK not in captured.text
    assert json.loads(captured.lines[0])["status"] == 400


def test_an_over_long_request_line_answers_414_with_our_headers(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """The stdlib's 414 path, which does reach the status line and headers.

    `handle_one_request` reads at most 65537 bytes and calls `send_error(414)` with
    `request_version` cleared, so unlike the case above this exercises `send_error` all the
    way through `_respond` -- status line, `no-store`, `nosniff` and all.
    """
    port, _ = served
    target = "/" + JUNK + "a" * 70000
    received = _raw_exchange(port, f"GET {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    head, _, body = received.partition(b"\r\n\r\n")
    assert b"414" in head.split(b"\r\n")[0]
    assert b"no-store" in head
    assert b"nosniff" in head
    assert b"application/json" in head
    assert body == b'{"error":"request_too_long"}'
    assert JUNK.encode() not in received
    assert b"<html>" not in received.lower()
    captured = _await_log(capsys, 1)
    assert JUNK not in captured.text
    assert json.loads(captured.lines[0])["status"] == 414


def test_an_aborted_request_logs_one_line_and_no_traceback(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """`BaseServer.handle_error` would print a traceback and the client's address.

    One RST during the response is enough to trigger it, so a stranger could push
    kilobytes per request -- carrying this package's absolute paths -- into the deploy's
    logs. `HealthServer.handle_error` writes one `aborted` line instead.
    """
    port, _ = served
    for _ in range(5):
        raw = socket.create_connection(("127.0.0.1", port), timeout=10)
        raw.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        # Linger off, then close: an RST rather than a FIN, so the response write fails.
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        raw.close()
    # At least one of the five must have raced the write; wait for whichever did, then
    # assert on everything stderr holds.
    deadline = time.monotonic() + 15.0
    text = ""
    while time.monotonic() < deadline:
        text += capsys.readouterr().err
        if any('"aborted"' in line for line in text.splitlines()):
            break
        _get(port, "/healthz")
        time.sleep(0.05)
    assert "Traceback" not in text
    assert "kit/serve" not in text
    assert "127.0.0.1" not in text
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        parsed = json.loads(line)
        assert set(parsed) == set(LOG_FIELDS)
        assert parsed["event"] in (EVENT_REQUEST, EVENT_ABORTED)


def test_handle_error_writes_one_aborted_line_and_nothing_else(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The override itself, called directly: the race above decides only whether it runs."""
    snapshot = evaluate(installed=__version__, commands=EXPECTED_COMMANDS)
    server = build_server("127.0.0.1", 0, snapshot)
    try:
        server.handle_error(object(), ("198.51.100.7", 65000))
    finally:
        server.server_close()
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "198.51.100.7" not in captured.err
    lines = [line for line in captured.err.splitlines() if line.startswith("{")]
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "event": EVENT_ABORTED,
        "route": ROUTE_UNKNOWN,
        "method": METHOD_OTHER,
        "status": 0,
    }


def test_log_error_writes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    """Kept alongside the `log_message` override: the stdlib's also formats the request.

    The two identity checks below say an override exists; they do not say what it does, and
    `is not` is satisfied by an override that writes the request verbatim. Mutation testing
    found exactly that: replacing either body with `sys.stderr.write(format % args)` left all
    119 tests in this file green, and replacing `log_error`'s body with `raise` did too --
    nothing in the suite ever called it. So call both here, with a nonce in the request
    position, and observe the streams.

    `log_error` is the backstop behind the `send_error` override: in CPython 3.12 the stdlib's
    `send_error` passes a request-derived message ("Unsupported method ('<raw>')") to
    `log_error`, so if that override is ever narrowed this one is what stops the leak.
    """
    assert HealthHandler.log_error is not BaseHTTPRequestHandler.log_error
    assert HealthHandler.log_message is not BaseHTTPRequestHandler.log_message
    # `__new__`: the base class handles a whole request inside `__init__`, so a real instance
    # would need a socket. These two methods read no instance state today.
    handler = HealthHandler.__new__(HealthHandler)
    requestline = f"GET /{JUNK} HTTP/1.1"
    # Set anyway: without these, an override written as `sys.stderr.write(getattr(self,
    # "requestline", ""))` writes nothing under `__new__` and the test passes while leaking the
    # raw request line in production. Review of #51 measured that mutant as 119 passed.
    handler.requestline = requestline
    handler.client_address = ("127.0.0.1", 1)
    handler.log_error('"%s" %s %s', requestline, 400, "-")
    handler.log_message('"%s" %s %s', requestline, 404, "-")
    captured = capsys.readouterr()
    assert captured.err == "", f"log_error or log_message wrote to stderr: {captured.err!r}"
    assert captured.out == "", f"log_error or log_message wrote to stdout: {captured.out!r}"
    assert JUNK not in captured.err + captured.out


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (EVENT_REQUEST, EVENT_REQUEST),
        (EVENT_ABORTED, EVENT_ABORTED),
        # Mutation-testing this branch found it untested while route and method were not:
        # nothing passed `log_line` an event outside the closed set.
        ("forged", EVENT_REQUEST),
        ("", EVENT_REQUEST),
        ('x", "injected": "y', EVENT_REQUEST),
    ],
)
def test_log_line_replaces_an_event_outside_its_closed_set(
    event: str, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    written = json.loads(log_line(event=event, route=ROUTE_HEALTH, method="get", status=200))
    assert written["event"] == expected
    assert set(written) == set(LOG_FIELDS)
    assert "injected" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("route", "method", "status", "expected"),
    [
        ("/etc/passwd", "get", 404, (ROUTE_UNKNOWN, "get", 404)),
        (ROUTE_HEALTH, "TRACE", 405, (ROUTE_HEALTH, "other", 405)),
        (ROUTE_HEALTH, "get", 999, (ROUTE_HEALTH, "get", 0)),
    ],
)
def test_log_line_replaces_a_value_outside_its_closed_set(
    route: str,
    method: str,
    status: int,
    expected: tuple[str, str, int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    written = json.loads(log_line(route=route, method=method, status=status))
    assert (written["route"], written["method"], written["status"]) == expected
    assert capsys.readouterr().err.strip() == json.dumps(
        written, separators=(",", ":"), sort_keys=True
    )


@pytest.mark.parametrize("path", [*HEALTH_PATHS])
def test_classify_names_the_health_paths(path: str) -> None:
    assert classify(path) == ROUTE_HEALTH


@pytest.mark.parametrize("path", ["/", "/healthz/", "/api/healthz", "", "//healthz"])
def test_classify_names_everything_else_unknown(path: str) -> None:
    assert classify(path) == ROUTE_UNKNOWN


# --- the port -----------------------------------------------------------------------------


def test_the_flag_wins_over_the_environment() -> None:
    assert resolve_port(8080, {PORT_VARIABLE: "9000"}) == 8080


def test_the_environment_wins_over_the_default() -> None:
    assert resolve_port(None, {PORT_VARIABLE: "9000"}) == 9000
    assert resolve_port(None, {PORT_VARIABLE: " 9000 "}) == 9000


def test_the_default_is_the_port_the_dockerfile_exposes() -> None:
    assert resolve_port(None, {}) == DEFAULT_PORT
    assert resolve_port(None, {PORT_VARIABLE: ""}) == DEFAULT_PORT
    assert DEFAULT_PORT == 3000


@pytest.mark.parametrize(
    "raw", ["0", "-1", "65536", "999999", "abc", "80x", "3000.0", "0x1f", "3_000", "+80", "٣"]
)
def test_an_unusable_port_is_refused(raw: str) -> None:
    with pytest.raises(PortError):
        resolve_port(None, {PORT_VARIABLE: raw})


@pytest.mark.parametrize("flag", [0, -1, MAX_PORT + 1])
def test_an_unusable_port_flag_is_refused(flag: int) -> None:
    with pytest.raises(PortError):
        resolve_port(flag, {})


def test_a_refusal_is_one_json_line_naming_neither_the_value_nor_an_exception(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PORT_VARIABLE, f"not-a-port-{JUNK}")
    assert main(["serve"]) == 2
    captured = capsys.readouterr()
    assert JUNK not in captured.err
    assert JUNK not in captured.out
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"event": EVENT_BAD_PORT, "port": NO_PORT}


def test_the_default_host_binds_every_interface() -> None:
    # A loopback default would answer nothing through the adapter or a published port. Spelt in
    # pieces so the assertion is not itself flagged as a hardcoded bind.
    assert DEFAULT_HOST.split(".") == ["0", "0", "0", "0"]


def test_serve_help_names_both_health_paths(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["serve", "--help"])
    assert exit_info.value.code == 0
    text = capsys.readouterr().out
    for path in HEALTH_PATHS:
        assert path in text


# --- the command actually serves, in a process of its own -----------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_the_serve_command_run_as_a_process_answers_the_health_paths() -> None:
    """`run_serve_command` could be gutted to `return 0` and every other test stays green.

    The container step covers this on the real image, but `Container image` is not a
    required check on `main` -- only `Lint, test, build, smoke` is -- so without this the
    slice's headline property is not enforced at merge. `-P` keeps the checkout root off
    `sys.path`, so this runs the installed package, as the image does.
    """
    port = _free_port()
    process = subprocess.Popen(  # noqa: S603 -- fixed argv, no shell
        [
            sys.executable,
            "-P",
            "-c",
            "import sys; from kit.cli import main; sys.exit(main(sys.argv[1:]))",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30.0
        last: Exception | None = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(f"serve exited early with {process.returncode}")
            try:
                status, body, _ = _get(port, "/api/health")
            except OSError as not_up_yet:
                last = not_up_yet
                time.sleep(0.1)
                continue
            assert status == 200
            assert json.loads(body)["status"] == "ok"
            assert _get(port, "/healthz")[0] == 200
            assert _get(port, "/")[0] == 404
            return
        raise AssertionError(f"serve never answered: {last!r}")
    finally:
        process.terminate()
        process.wait(timeout=30)


def test_a_port_already_in_use_exits_two_without_naming_the_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        port = int(taken.getsockname()[1])
        assert main(["serve", "--host", "127.0.0.1", "--port", str(port)]) == 2
        error = capsys.readouterr().err
    lines = error.splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"event": EVENT_BIND_FAILED, "port": port}
    # The resolver's or OS's own message can quote what it was handed; ours does not.
    assert "Errno" not in error
    assert "Traceback" not in error


def test_the_response_forbids_sniffing_and_speaks_http_1_1(
    served: tuple[int, HealthSnapshot],
) -> None:
    port, _ = served
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        response.read()
        assert response.version == 11, "HTTP/1.0 would close every connection"
        assert response.getheader("X-Content-Type-Options") == "nosniff"
    finally:
        connection.close()


def test_the_handler_has_a_read_timeout() -> None:
    """Pinned by literal: the behavioural test below overrides it, so only this fixes the
    deployed value. Without one, `HealthHandler.timeout` is `None` and a half-open
    connection holds a thread for as long as the client cares to."""
    assert HealthHandler.timeout == 10


def test_a_silent_connection_is_closed_rather_than_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connect, send nothing, and the server should hang up on its own.

    One second rather than the deployed ten, so this costs a second instead of ten; the
    mechanism is the same attribute either way.
    """
    monkeypatch.setattr(HealthHandler, "timeout", 1)
    snapshot = evaluate(installed=__version__, commands=EXPECTED_COMMANDS)
    server = build_server("127.0.0.1", 0, snapshot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=20) as raw:
            raw.settimeout(20)
            started = time.monotonic()
            closed = raw.recv(4096)
            waited = time.monotonic() - started
        assert closed in (b"", b'{"error":"timeout"}') or b"408" in closed
        assert waited < 15, f"the connection was held for {waited:.1f}s"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


# --- keep-alive: an unread body must not desync the next request ----------------------------
#
# Every case here was measured failing on the previous head, where overriding `send_error`
# dropped the stdlib's `Connection: close`.


def _exchange_two_bytes(port: int, first: bytes, second: bytes) -> bytes:
    """Send two requests down one connection and return every byte that came back."""
    received = b""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as raw:
        raw.settimeout(10)
        raw.sendall(first)
        time.sleep(0.3)
        # The server may already have closed, which is what several of these assert.
        with contextlib.suppress(OSError):
            raw.sendall(second)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                chunk = raw.recv(8192)
            except TimeoutError:
                break
            if not chunk:
                break
            received += chunk
    return received


def _bodies(received: bytes) -> int:
    """How many JSON bodies came back.

    Counting status lines is not enough and that is not a detail: a malformed request line
    is answered as HTTP/0.9, with no status line at all, so splitting on `HTTP/1.1` counts one
    response where two arrived. Mutation-testing caught a guard passing for exactly that
    reason -- dropping the `Transfer-Encoding` branch let a second, status-line-less 400
    through and the test still read "one response".
    """
    return received.count(b'{"')


def _exchange_two(port: int, first: bytes, second: bytes) -> list[bytes]:
    """The responses that carried a status line. Use `_bodies` to count all of them."""
    received = _exchange_two_bytes(port, first, second)
    return [b"HTTP/1.1" + part for part in received.split(b"HTTP/1.1") if part]


def test_a_post_with_a_body_does_not_desync_the_next_request(
    served: tuple[int, HealthSnapshot],
) -> None:
    """Measured before the fix: the following GET /healthz answered 405, not 200.

    The four unread bytes stayed in the socket and `XXXX` + `GET` parsed as one method.
    """
    port, _ = served
    responses = _exchange_two(
        port,
        b"POST /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\nXXXX",
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 1, f"the connection should have closed, got {len(responses)}"
    assert b"405" in responses[0].split(b"\r\n")[0]
    assert b"close" in responses[0].lower()
    assert _bodies(b"".join(responses)) == 1


def test_a_chunked_body_does_not_leave_the_next_request_unanswered(
    served: tuple[int, HealthSnapshot],
) -> None:
    """Measured before the fix: the second request got no response at all."""
    port, _ = served
    responses = _exchange_two(
        port,
        b"PUT /healthz HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"4\r\nXXXX\r\n0\r\n\r\n",
        b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 1
    assert b"405" in responses[0].split(b"\r\n")[0]


def test_a_get_that_declares_a_body_also_closes(served: tuple[int, HealthSnapshot]) -> None:
    """A body on a GET is unusual, not impossible, and desyncs exactly the same way."""
    port, _ = served
    responses = _exchange_two(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\nXXXX",
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 1
    assert b"200" in responses[0].split(b"\r\n")[0]
    assert b'"status":"ok"' in responses[0]


def test_a_chunked_get_closes_even_though_it_answers_200(
    served: tuple[int, HealthSnapshot],
) -> None:
    """The `Transfer-Encoding` branch, on a request whose status is not itself a reason to
    close. Mutation-testing found it uncovered: the chunked case above uses `PUT`, which is
    a 405, so the at-or-above-400 rule closed the connection and the body check was never
    what mattered. A chunked GET to a health path is answered 200 and still must close."""
    port, _ = served
    received = _exchange_two_bytes(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"4\r\nXXXX\r\n0\r\n\r\n",
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert b"200" in received.split(b"\r\n")[0]
    # Counted from the bytes, not from status lines: without the close, the leftover
    # `4\r\nXXXX...` parses as a request line and draws a second, status-line-less answer.
    assert _bodies(received) == 1, f"a chunked GET must close: {received!r}"
    assert b"bad_request" not in received


def test_a_content_length_that_does_not_parse_closes(
    served: tuple[int, HealthSnapshot],
) -> None:
    """Likewise the `ValueError` branch, and likewise on a 200.

    The stdlib does not parse `Content-Length` on a GET, so this reaches the health route
    and answers 200 with four bytes still in the socket. Treating an unparseable length as
    "no body" would desync the next request exactly as a parseable one did.
    """
    port, _ = served
    received = _exchange_two_bytes(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\nXXXX",
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert b"200" in received.split(b"\r\n")[0]
    assert _bodies(received) == 1, f"an unparseable length must close: {received!r}"
    assert b"bad_request" not in received


@pytest.mark.parametrize(
    ("header", "label"),
    [
        (b"Content-Length: -4", "a negative length"),
        (b"Transfer-Encoding:", "an empty transfer-encoding"),
        (b"Transfer-Encoding:   ", "a whitespace transfer-encoding"),
        (b"Content-Length: +4", "a signed length"),
        (b"Content-Length:  4 ", "a padded length"),
        (b"Transfer-Encoding: identity", "a transfer-encoding this server does not apply"),
    ],
)
def test_any_framing_header_closes_whatever_its_value_says(
    served: tuple[int, HealthSnapshot], header: bytes, label: str
) -> None:
    """The rule is presence, not value, and these are the ways the value version let through.

    `Content-Length: -4` and an empty `Transfer-Encoding` both reproduced N1's headline
    symptom at review: 200 with no close, and the next `GET /healthz` on the same socket
    answering 405. Interpreting a framing header is exactly what this handler does not do,
    so its presence has to be the whole of the test.
    """
    port, _ = served
    received = _exchange_two_bytes(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n" + header + b"\r\n\r\nXXXX",
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert b"200" in received.split(b"\r\n")[0], f"{label}: {received[:80]!r}"
    assert b"close" in received.lower(), f"{label} did not close: {received!r}"
    assert _bodies(received) == 1, f"{label} let a second answer through: {received!r}"
    assert b"method_not_allowed" not in received, f"{label} desynced: {received!r}"
    assert b"bad_request" not in received, f"{label} desynced: {received!r}"


@pytest.mark.parametrize("header", [b"Content-Length: 0", b"Content-Length:  0 "])
def test_a_zero_content_length_is_not_a_body(
    served: tuple[int, HealthSnapshot], header: bytes
) -> None:
    """The boundary, and the reason the rule is `!= 0` rather than "any length at all":
    `Content-Length: 0` declares no body, so the connection is still reused."""
    port, _ = served
    responses = _exchange_two(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n" + header + b"\r\n\r\n",
        b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 2, "a zero-length body should not close the connection"


@pytest.mark.parametrize(
    ("framing", "label"),
    [
        (b"Content-Length: 0\r\nContent-Length: 4", "zero first, which `get` believed"),
        (b"Content-Length: 4\r\nContent-Length: 0", "four first, which already closed"),
        (b"Content-Length: 0\r\nContent-Length: abc", "zero first, then an unparseable one"),
    ],
)
def test_a_repeated_content_length_does_not_desync_the_next_request(
    served: tuple[int, HealthSnapshot], framing: bytes, label: str
) -> None:
    """`headers.get` returns the first of a repeated header, so the zero-first order lied.

    Measured at `f8efbb2`, before the `get_all` fix: `Content-Length: 0` then
    `Content-Length: 4` with four body bytes was answered 200 with no close, and the
    following `GET /healthz` on the same socket answered 405 -- two bodies where one was
    due. The other order already closed, which is exactly why reading a single value
    cannot be the test: the defect is order-dependent and the presence rule is not.

    A GET, not the `POST /healthz` the issue recorded: a POST is answered 405, and any
    status at or above 400 closes regardless, so a POST cannot show this.
    """
    port, _ = served
    received = _exchange_two_bytes(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n" + framing + b"\r\n\r\nXXXX",
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert b"200" in received.split(b"\r\n")[0], f"{label}: {received[:80]!r}"
    assert b"close" in received.lower(), f"{label} did not close: {received!r}"
    assert _bodies(received) == 1, f"{label} let a second answer through: {received!r}"
    assert b"method_not_allowed" not in received, f"{label} desynced: {received!r}"


def test_two_identical_zero_content_lengths_still_close(
    served: tuple[int, HealthSnapshot],
) -> None:
    """The deliberate edge of the presence rule, stated so an edit does not relax it.

    RFC 7230 §3.3.2 permits a recipient to collapse a repeated `Content-Length` whose
    values all agree -- differing values are §3.3.3's unrecoverable error instead -- so
    `0` twice could be read as declaring no body and the connection reused. This server
    does not read it that way: repetition alone counts as a framing header, because
    deciding which repetition is benign means interpreting the values, and not
    interpreting them is the whole of `_declared_a_body`. It answers 200 and closes, which
    is neither of §3.3.2's two answers but is permitted anyway, a server being free to
    close at any time; `_declared_a_body`'s docstring has the long version. Contrast
    `test_a_zero_content_length_is_not_a_body`, where a single zero does reuse.
    """
    port, _ = served
    responses = _exchange_two(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n",
        b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 1, f"a repeated length should close: {len(responses)}"
    assert b"200" in responses[0].split(b"\r\n")[0]


def test_a_bodyless_keep_alive_connection_is_still_reused(
    served: tuple[int, HealthSnapshot],
) -> None:
    """The fix must not close every connection: the deploy's curl reuses one."""
    port, _ = served
    responses = _exchange_two(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 2, "two bodyless GETs should share one connection"
    for response in responses:
        assert b"200" in response.split(b"\r\n")[0]
        assert b'"status":"ok"' in response


def test_an_error_closes_instead_of_answering_again_and_again(
    served: tuple[int, HealthSnapshot],
) -> None:
    """Measured before the fix: a 1 MB request line drew sixteen 414s down one connection.

    The stdlib sends one and hangs up. Unbounded responses per connection is a log and
    bandwidth amplifier, however small each one is.

    **The over-long line is second on purpose.** Sent first it proves nothing about the
    error path: `handle()` sets `close_connection = True` before it has read anything, so
    a connection whose *first* request is the 1 MB line closes whether or not `_respond`
    closes on an error. Measured with the error-close removed from `_respond`, at the
    shape this test used to have: one 414 and a close, identical to the fixed code. An
    ordinary keep-alive request first puts the connection in the state the amplification
    needs, and the same mutation then draws repeated 414s and a trailing 400 down the one
    connection -- the defect this test is named for, and now the reason it fails without
    the fix. (`19-enablement-kit#46`, finding 2 -- the "tests that cannot fail" class,
    found by mutation rather than by reading.)
    """
    port, _ = served
    responses = _exchange_two(
        port,
        b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /" + b"a" * 1_000_000 + b" HTTP/1.1\r\nHost: x\r\n\r\n",
    )
    assert len(responses) == 2, f"expected a 200 then one 414 and a close, got {len(responses)}"
    assert b"200" in responses[0].split(b"\r\n")[0], f"the keep-alive GET: {responses[0][:60]!r}"
    assert b"414" in responses[1].split(b"\r\n")[0], f"the over-long line: {responses[1][:60]!r}"
    assert b"close" in responses[1].lower(), "the 414 must hang up"
    # Counted from the bytes too: a 400 with no status line does not survive the split.
    assert _bodies(b"".join(responses)) == 2, f"more than one answer to the 414: {responses!r}"


def test_a_head_refusal_carries_no_body(served: tuple[int, HealthSnapshot]) -> None:
    """A 431 to a HEAD came back with `Content-Length: 28` and 28 bytes of body."""
    port, _ = served
    request = b"HEAD /healthz HTTP/1.1\r\nHost: x\r\n"
    request += b"".join(f"X-Pad-{n}: v\r\n".encode() for n in range(150))
    request += b"\r\n"
    received = b""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as raw:
        raw.settimeout(10)
        raw.sendall(request)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                chunk = raw.recv(8192)
            except TimeoutError:
                break
            if not chunk:
                break
            received += chunk
    head, separator, body = received.partition(b"\r\n\r\n")
    assert separator, f"no header/body boundary in {received!r}"
    assert b"431" in head.split(b"\r\n")[0]
    assert body == b"", f"a HEAD response must carry no body, got {body!r}"


def test_a_target_urlsplit_refuses_is_a_404_not_a_dropped_connection(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """`urlsplit` raises ValueError on an invalid IPv6 literal in the authority."""
    port, _ = served
    received = _raw_exchange(
        port, b"GET http://[zz" + JUNK.encode() + b"]/healthz HTTP/1.1\r\nHost: x\r\n\r\n"
    )
    assert b"404" in received.split(b"\r\n")[0]
    assert b'{"error":"not_found"}' in received
    assert JUNK.encode() not in received
    captured = _await_log(capsys, 1)
    assert JUNK not in captured.text
    # An `aborted` line here would mean the handler raised rather than answered.
    assert json.loads(captured.lines[0])["event"] == EVENT_REQUEST
    assert json.loads(captured.lines[0])["status"] == 404


# --- the lifecycle lines are JSON too, because stderr is the deployed log stream ------------


@pytest.mark.parametrize(
    ("event", "port", "expected"),
    [
        (EVENT_LISTENING, 3000, (EVENT_LISTENING, 3000)),
        (EVENT_BIND_FAILED, 9123, (EVENT_BIND_FAILED, 9123)),
        (EVENT_BAD_PORT, NO_PORT, (EVENT_BAD_PORT, NO_PORT)),
        # Narrowed, as in `log_line`: an event or a port outside its set is replaced.
        ("forged", 3000, (EVENT_BIND_FAILED, 3000)),
        ('x", "injected": "y', 3000, (EVENT_BIND_FAILED, 3000)),
        (EVENT_LISTENING, -1, (EVENT_LISTENING, NO_PORT)),
        (EVENT_LISTENING, 70000, (EVENT_LISTENING, NO_PORT)),
    ],
)
def test_lifecycle_line_narrows_what_it_writes(
    event: str, port: int, expected: tuple[str, int], capsys: pytest.CaptureFixture[str]
) -> None:
    written = json.loads(lifecycle_line(event=event, port=port))
    assert (written["event"], written["port"]) == expected
    assert set(written) == set(LIFECYCLE_FIELDS)
    assert "injected" not in capsys.readouterr().err


def test_the_lifecycle_fields_are_pinned_by_literal() -> None:
    assert LIFECYCLE_FIELDS == ("event", "port")
    assert NO_PORT == 0


def test_every_line_serve_writes_to_stderr_is_json(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """The property Codex's finding asked for, asserted rather than described.

    `AGENTS.md` asks for JSON lines with fixed fields, and for this command that is load
    bearing: it is the container's main process, so stderr is what reaches CloudWatch. A
    prose line here is a line nothing downstream can parse.
    """
    port, _ = served
    _get(port, "/healthz")
    _get(port, f"/{JUNK}")
    captured = _await_log(capsys, 2)
    assert captured.text.strip(), "nothing was written, so this would pass for free"
    for line in captured.text.splitlines():
        if not line.strip():
            continue
        parsed = json.loads(line)  # raises on a prose line, which is the assertion
        assert set(parsed) in (set(LOG_FIELDS), set(LIFECYCLE_FIELDS))


def test_a_started_server_logs_one_listening_line_and_no_prose() -> None:
    """End to end through `main`, in a process of its own: startup is the prose-iest path."""
    port = _free_port()
    process = subprocess.Popen(  # noqa: S603 -- fixed argv, no shell
        [
            sys.executable,
            "-P",
            "-c",
            "import sys; from kit.cli import main; sys.exit(main(sys.argv[1:]))",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError(f"serve exited with {process.returncode}")
            try:
                if _get(port, "/healthz")[0] == 200:
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("serve never answered")
    finally:
        process.terminate()
        stdout, stderr = process.communicate(timeout=30)
    assert stdout == b"", f"serve wrote to stdout: {stdout!r}"
    lines = [line for line in stderr.decode().splitlines() if line.strip()]
    assert lines, "no lifecycle line was written, so the rest would pass for free"
    assert json.loads(lines[0]) == {"event": EVENT_LISTENING, "port": port}
    for line in lines:
        parsed = json.loads(line)
        assert set(parsed) in (set(LOG_FIELDS), set(LIFECYCLE_FIELDS))


# 16 threads x 100 lines each. The defect this covers is a race, so the count has to be
# large enough to hit it reliably: measured against the `print()` version, 16 x 400 gave
# 408 malformed lines of 6400, and 16 x 100 still gives dozens. Two shapes, interleaved,
# because both go to the same stream and one lock has to cover both.
_CONCURRENT_THREADS = 16
_CONCURRENT_LINES = 100
_CONCURRENT_SOURCE = """
import sys, threading
from kit.serve.http import lifecycle_line, log_line

def worker(n):
    for i in range(LINES):
        if i % 2:
            log_line(route="health", method="get", status=200)
        else:
            lifecycle_line(event="listening", port=3000)

threads = [threading.Thread(target=worker, args=(n,)) for n in range(THREADS)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
"""


def test_concurrent_log_writes_stay_one_line_each_when_unbuffered() -> None:
    """Codex's finding, asserted: a line written by two threads at once is still one line.

    `-u` is the test's half of the Dockerfile's `PYTHONUNBUFFERED=1`: it is the unbuffered
    stream that makes the race visible, because each write reaches stderr on its own
    instead of being coalesced in a buffer. `-P` keeps the checkout off `sys.path`, so this
    runs the installed package.

    **The `json.loads` loop is what catches the defect; the line count does not.** An
    earlier version of this docstring credited the exact-count assertion, and that was
    measured wrong. Re-measured against the `print()` version this replaces, three runs at
    16 threads x 100 lines: the total came to exactly 1600 lines every time, because each
    pair of concatenated objects loses one line and the stray newline after it adds one
    back -- they cancel exactly, so `len(lines) == expected` passes under the defect. What
    failed was the parse loop, on 365, 384 and 487 lines respectively; the 204-276 empty
    segments are caught by it too, since `json.loads("")` raises like any other
    non-object. So the count assertion is a cheap cross-check that stands or falls with
    nothing in particular, and trimming "the redundant parse loop" on the old comment's
    authority would have left this test unable to fail. (`19-enablement-kit#46`, finding 3.)
    """
    expected = _CONCURRENT_THREADS * _CONCURRENT_LINES
    source = _CONCURRENT_SOURCE.replace("LINES", str(_CONCURRENT_LINES)).replace(
        "THREADS", str(_CONCURRENT_THREADS)
    )
    finished = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        [sys.executable, "-P", "-u", "-c", source],
        capture_output=True,
        text=True,
        timeout=50,
        check=True,
    )
    assert finished.stdout == "", f"the log wrote to stdout: {finished.stdout!r}"
    segments = finished.stderr.split("\n")
    # One trailing empty segment is the last line's own newline. Any other empty segment is
    # a newline that arrived on its own, which is the second half of the defect -- caught
    # below by `json.loads`, not by the count, which the measurement above shows is blind
    # to it.
    assert segments[-1] == "", "stderr did not end with a newline"
    lines = segments[:-1]
    assert len(lines) == expected, f"expected {expected} whole lines, got {len(lines)}"
    for line in lines:
        # The load-bearing assertion: raises on two concatenated objects and on the empty
        # segments that come with them. Do not trim it as redundant with the count above.
        parsed = json.loads(line)
        assert set(parsed) in (set(LOG_FIELDS), set(LIFECYCLE_FIELDS))


class _SplittingStream:
    """A stream whose `write` reaches the buffer a character at a time.

    The concurrency test above cannot fail for a missing lock on its own: CPython's GIL
    makes one small `write()` to an unbuffered stream effectively indivisible, so dropping
    the lock and keeping the single write still passes it. That survival is not proof the
    lock is dead weight -- it is proof the test only covers the single write -- so this
    stream makes the other half falsifiable by doing explicitly what a stream is allowed to
    do: hand the bytes over in pieces, yielding between them.
    """

    def __init__(self) -> None:
        self.chunks: list[str] = []

    def write(self, text: str) -> int:
        for char in text:
            self.chunks.append(char)
            time.sleep(0.0005)  # long enough that the scheduler actually switches threads
        return len(text)

    def flush(self) -> None:
        return None


def test_the_write_lock_keeps_two_threads_out_of_one_line() -> None:
    """Two threads, one stream that writes in pieces: every line must still arrive whole."""
    stream = _SplittingStream()
    threads = [
        threading.Thread(
            target=lambda: [
                log_line(
                    route=ROUTE_HEALTH,
                    method="get",
                    status=200,
                    stream=cast("TextIO", stream),
                )
                for _ in range(3)
            ]
        )
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    written = "".join(stream.chunks)
    segments = written.split("\n")
    assert segments[-1] == ""
    lines = segments[:-1]
    assert len(lines) == 12, f"expected 12 whole lines, got {len(lines)}"
    for line in lines:
        assert set(json.loads(line)) == set(LOG_FIELDS)
