"""`kit serve`: bind the HTTP surface and serve it until the process is stopped.

This is the image's default command, which is the point of the slice. A `package_type =
"Image"` Lambda behind the Lambda Web Adapter must have an HTTP server to proxy to; the
image's `CMD` was `--version`, so it printed one line and exited, and the function failed
init on every invoke.

Exit codes:

* `0` -- stopped cleanly (SIGINT, or `Ctrl-C` locally).
* `2` -- refused before serving: the port is not a usable number, or the address could not
  be bound.

**Port.** `AWS_LWA_PORT=3000` is what the Lambda stack sets for the adapter, and it sets no
`PORT`; the Dockerfile supplies `PORT=3000` so the server and the adapter agree, and
`EXPOSE` matches. `--port` beats `PORT` beats the default, so a local run can move off 3000
without editing the environment. A refusal names neither the value nor the variable's
contents: the environment is input like any other.

**Everything this command writes to stderr is a JSON line.** Not a style choice: unlike
every other command here, `serve` runs as the deployed container's main process, so its
stderr is the log stream, and a prose line in it is a line nothing downstream can parse.
Lifecycle events go through `lifecycle_line`, requests through `log_line`; neither carries
a refused value, a path or an exception. Whoever is at a terminal has `--help` and the exit
code.
"""

from __future__ import annotations

import argparse
import contextlib
import re
from collections.abc import Mapping
from typing import Final

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "PORT_VARIABLE",
    "PortError",
    "register_serve",
    "resolve_port",
    "run_serve_command",
]

DEFAULT_PORT: Final = 3000
PORT_VARIABLE: Final = "PORT"

# All interfaces, because the whole purpose is to be reached from outside the container: a
# loopback bind answers nothing through the adapter or a published port. The image runs this
# as an unprivileged user (uid 10001) on a port above 1024.
DEFAULT_HOST: Final = "0.0.0.0"  # noqa: S104

MIN_PORT: Final = 1
MAX_PORT: Final = 65535

# ASCII digits only, and at most five of them. `int()` alone is too generous for a value this
# reachable: it accepts `3_000`, `+80` and non-ASCII digits like `\u0663`, each of which would
# bind a port nobody wrote down.
_DIGITS: Final = re.compile(r"\A[0-9]{1,5}\Z")


class PortError(Exception):
    """The requested port is not a number this process can serve on."""


def resolve_port(flag: int | None, environment: Mapping[str, str]) -> int:
    """`--port`, else `PORT`, else `DEFAULT_PORT`. Raises `PortError` on anything unusable."""
    if flag is not None:
        return _checked(flag)
    raw = environment.get(PORT_VARIABLE)
    if raw is None or raw.strip() == "":
        return DEFAULT_PORT
    candidate = raw.strip()
    if _DIGITS.fullmatch(candidate) is None:
        # The value is not carried into the error: `PORT` is attacker-adjacent in a container,
        # and `int()`'s own message would quote back what it was given.
        raise PortError
    return _checked(int(candidate))


def _checked(port: int) -> int:
    if not MIN_PORT <= port <= MAX_PORT:
        raise PortError
    return port


def register_serve(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add `serve` to the CLI's one subparser group."""
    serve = commands.add_parser(
        "serve",
        help="serve the HTTP surface: GET /healthz and GET /api/health",
        description=(
            "Serve the kit's liveness endpoints, GET /healthz and GET /api/health, which "
            "report the same snapshot. This is the container's default command, and the "
            "deploy health gate curls /api/health. No model call, no filesystem read."
        ),
    )
    serve.add_argument(
        "--host", default=DEFAULT_HOST, help=f"address to bind (default: {DEFAULT_HOST})"
    )
    serve.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"port to bind (default: ${PORT_VARIABLE}, else {DEFAULT_PORT})",
    )


def run_serve_command(args: argparse.Namespace, environment: Mapping[str, str]) -> int:
    """Resolve the port, take the health snapshot, then serve until stopped."""
    # Imported here so `kit --version` and every other command keep paying nothing for the
    # server: `tests/test_cli.py` pins that `kit.serve.http` is not loaded by `kit.cli`.
    from kit.serve.health import take_snapshot
    from kit.serve.http import (
        EVENT_BAD_PORT,
        EVENT_BIND_FAILED,
        EVENT_LISTENING,
        build_server,
        lifecycle_line,
        serve_forever,
    )

    try:
        port = resolve_port(args.port, environment)
    except PortError:
        # No prose and no value: this process's stderr is the deployed log stream, and the
        # refused port is the one thing a line about it must not carry. `--help` carries the
        # explanation for whoever is at a terminal.
        lifecycle_line(event=EVENT_BAD_PORT)
        return 2

    snapshot = take_snapshot()
    try:
        server = build_server(args.host, port, snapshot)
    except OSError:
        # The port, not the message: a resolver error can quote the host it was given.
        lifecycle_line(event=EVENT_BIND_FAILED, port=port)
        return 2

    lifecycle_line(event=EVENT_LISTENING, port=port)
    with contextlib.suppress(KeyboardInterrupt):
        serve_forever(server)
    return 0
