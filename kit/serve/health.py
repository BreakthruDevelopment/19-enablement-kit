"""The readiness snapshot behind `GET /healthz` and `GET /api/health`.

The spec calls `/healthz` "liveness; no model call, no filesystem read". Both hold **per
request**, which is the only reading under which the second clause can be true of a check
that means anything: the snapshot is taken once, while `kit serve` is starting, and every
request afterwards reports that one cached result. Import machinery is the only thing that
touches a filesystem here, and it has already run by then. Nothing in this module reaches
the sandbox, a session, the sample codebase or the criteria.

**Not a stub that always returns 200.** `30-apps-infra`'s `deploy/aws.sh` curls
`/api/health` and `exit 3`s on a non-200 under `DEPLOY_STRICT_HEALTH=1`, and a gate wired to
a path that cannot report failure is worse than no gate. So the snapshot checks two
in-process invariants that a real change can break, and reports 503 when one does:

* `version` -- `kit.__version__` and the version recorded in the installed distribution's
  metadata agree. The failure mode is ordinary: a release bumps one and not the other, and
  the image then serves a build that misreports what it is. This also catches a runner
  stage that shipped no installed distribution at all.
* `commands` -- the CLI still exposes every command in `EXPECTED_COMMANDS`. The failure
  mode is a slice's `register_*` raising at parser-build time, or a command renamed or
  dropped; either leaves an image that starts, serves, and cannot do the thing it is for.

`evaluate` is pure and takes both observations as arguments, so a test can state either
outcome without reaching for the environment, and `take_snapshot` -- which observes this
process -- is the only part that cannot be chosen. That split is deliberate: the tests for
the failing branches have to be able to fail.

A failure is reported as a `Check` token and nothing else. No exception text, no path and
no version string from outside this process reaches a response body or a log line.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from typing import Final

from kit import __version__

__all__ = [
    "EXPECTED_COMMANDS",
    "Check",
    "HealthSnapshot",
    "evaluate",
    "take_snapshot",
]

# The distribution name in `pyproject.toml`. The metadata lookup is by this name, not by the
# import name, and they only happen to match.
DISTRIBUTION: Final = "kit"


class Check(StrEnum):
    """One readiness check. The value is the only thing a body or a log line carries."""

    VERSION = "version"
    COMMANDS = "commands"


# Every command the CLI must expose for this image to be worth serving. A subset check, not
# equality: a later slice adding a command must not turn health red.
EXPECTED_COMMANDS: Final = frozenset(
    {"new", "erp", "scout", "plan", "review", "review-ci", "session", "serve"}
)


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    """What the health routes report. Taken once per process, never per request."""

    ok: bool
    version: str
    failed: tuple[Check, ...]

    def body(self) -> dict[str, object]:
        """The JSON body, over a closed key set and closed values."""
        return {
            "status": "ok" if self.ok else "unready",
            "version": self.version,
            "failed": [check.value for check in self.failed],
        }


def evaluate(*, installed: str | None, commands: Collection[str]) -> HealthSnapshot:
    """The snapshot implied by two observations. Pure: no environment, no I/O.

    `installed` is the version in the distribution metadata, or `None` when there is no
    installed distribution to read it from.
    """
    failed: list[Check] = []
    if installed is None or installed != __version__:
        failed.append(Check.VERSION)
    if not EXPECTED_COMMANDS.issubset(commands):
        failed.append(Check.COMMANDS)
    return HealthSnapshot(ok=not failed, version=__version__, failed=tuple(failed))


def _installed_version() -> str | None:
    try:
        return installed_version(DISTRIBUTION)
    except PackageNotFoundError:
        return None


def _registered_commands() -> frozenset[str]:
    """The commands the CLI actually registers, read from a freshly built parser.

    Imported here rather than at module scope: `kit.cli` imports `register_serve` from this
    package, so a module-scope import of it would be a cycle. A `register_*` that raises is
    a failed check, not a crashed server -- which is the whole point of the check.
    """
    import argparse

    try:
        from kit.cli import build_parser

        parser = build_parser()
        groups = [
            action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
        ]
    except Exception:  # any failure to build the parser is a failed check, not a crash
        return frozenset()
    if len(groups) != 1:
        return frozenset()
    return frozenset(groups[0].choices)


def take_snapshot() -> HealthSnapshot:
    """Observe this process. Called once, by `kit serve`, before the first request."""
    return evaluate(installed=_installed_version(), commands=_registered_commands())
