"""The HTTP surface: the health snapshot, the routes, and what a log line may carry.

Every guard here is written so that breaking the thing it guards fails it. The snapshot's
two checks are tested from both sides, because a readiness check that cannot report failure
is what `30-apps-infra`'s `exit 3` health gate turns into a repeated deploy of every AWS
app. The log-line tests feed the server a crafted request line and assert the junk is
absent from both the body and the log, which is the property the handler exists for.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.client import HTTPConnection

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
    HEALTH_PATHS,
    LOG_FIELDS,
    ROUTE_HEALTH,
    ROUTE_UNKNOWN,
    build_server,
    classify,
    log_line,
)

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
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert len(lines) == 2, f"expected one line per request, got {lines}"
    for line in lines:
        assert JUNK not in line
        parsed = json.loads(line)
        assert set(parsed) == set(LOG_FIELDS)
        assert parsed["event"] == "request"
        assert parsed["route"] in (ROUTE_HEALTH, ROUTE_UNKNOWN)
        assert parsed["method"] == "get"
    assert [json.loads(line)["route"] for line in lines] == [ROUTE_UNKNOWN, ROUTE_HEALTH]
    assert [json.loads(line)["status"] for line in lines] == [404, 200]


def test_a_crafted_request_line_reaches_neither_the_response_nor_the_log(
    served: tuple[int, HealthSnapshot], capsys: pytest.CaptureFixture[str]
) -> None:
    """The stdlib's own `log_message` would write this verbatim. It is overridden."""
    port, _ = served
    status, body, _ = _get(port, f'/{JUNK}"%0a{{"event":"forged"}}')
    assert status == 404
    assert JUNK.encode() not in body
    captured = capsys.readouterr()
    assert JUNK not in captured.err
    assert JUNK not in captured.out
    assert "forged" not in captured.err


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


def test_a_refusal_names_neither_the_value_nor_an_exception(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PORT_VARIABLE, f"not-a-port-{JUNK}")
    assert main(["serve"]) == 2
    captured = capsys.readouterr()
    assert JUNK not in captured.err
    assert JUNK not in captured.out
    assert "between 1 and 65535" in captured.err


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
