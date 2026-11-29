"""Every `#L` line anchor in README.md must land on the symbol it names.

The anchors are line numbers into files other slices keep editing. PR #34 moved nine of
them and nothing failed, because no test read them. This test parses the anchors out of
README.md itself, so a new one is covered automatically, works out what each should
point at, and fails naming the anchor and the line it landed on.

Expected symbol, in order:
  1. link text that is a backticked identifier (`run_review`, `SessionStore.fork`,
     `_REMAP`): the final dotted part, which must be defined (def, async def, class, or
     a module-level assignment) on the anchored line;
  2. otherwise the entry in ``PROSE_ANCHORS``, keyed by (file, link text), holding a
     regex for the line.
An anchor with neither fails rather than being skipped: a new anchor needs an expectation.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
_TPL = "kit/scaffold/templates/java-legacy-companion"

# [text](path#L12) or [text](path#L12-L20); the link target has no spaces or parentheses.
ANCHOR = re.compile(
    r"\[(?P<text>[^\]]+)\]\((?P<path>[^)#\s]+)#L(?P<start>\d+)(?:-L(?P<end>\d+))?\)"
)
IDENT = re.compile(r"^`([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)`$")

# Link text that is not a symbol name: file names, prose, headings. Value: the line's regex.
PROSE_ANCHORS: dict[tuple[str, str], str] = {
    ("kit/review/passes.py", "fenced with a per-run nonce"): r"^def fence\(",
    ("kit/review/pipeline.py", "verdict"): r"^\s+def verdict\(",
    ("kit/scout/explore.py", "rolling summary"): r"^\s+def summary\(",
    ("kit/scout/pipeline.py", "`unread_reason`"): r"^def build_unread_reason\(",
    ("kit/erp/client.py", "`kit/erp/client.py`"): r"^def call_read\(",
    ("kit/erp/contract_check.py", "`contract_check.py`"): r"^def match_tool_list\(",
    ("kit/core/principals.py", "`principals.py`"): r"^_GRANTS\b",
    ("kit/core/principals.py", "capabilities that are never granted"): r"^NEVER_GRANTED\b",
    ("criteria/security.md", "`SEC-1`"): r"^## SEC-1\b",
    (f"{_TPL}/CLAUDE.md", "`CLAUDE.md`"): r"^# Java EE companion",
    (f"{_TPL}/sql/CLAUDE.md", "`sql/CLAUDE.md`"): r"^# SQL",
    # Not `^---$`: both files carry `---` at line 1 and again at the frontmatter's
    # close, so that pattern passes on a drift from one to the other. The anchors name
    # the field instead, which appears once.
    (f"{_TPL}/commands/review.md", "`commands/review.md`"): r"^description: Review a diff\b",
    (f"{_TPL}/skills/review-dao/SKILL.md", "`skills/review-dao/SKILL.md`"): r"^name: review-dao$",
    (f"{_TPL}/rules/sql.md", "`rules/sql.md`"): r"^paths:",
}


def _anchors() -> list[tuple[int, str, str, int]]:
    """(README line, link text, path, anchored line) for every `#L` link in README.md."""
    found = []
    for lineno, line in enumerate(README.read_text(encoding="utf-8").splitlines(), start=1):
        for m in ANCHOR.finditer(line):
            found.append((lineno, m["text"], m["path"], int(m["start"])))
    return found


def _expected(path: str, text: str) -> str | None:
    if (path, text) in PROSE_ANCHORS:
        return PROSE_ANCHORS[(path, text)]
    ident = IDENT.match(text)
    if ident:
        name = re.escape(ident.group(1).split(".")[-1])
        return rf"^\s*(?:(?:async\s+)?def|class)\s+{name}\b|^{name}\s*[:=]"
    return None


def check_anchor(root: Path, path: str, text: str, start: int) -> str | None:
    """Return a problem description, or None when the anchor lands on its symbol."""
    label = f"{path}#L{start} ({text})"
    target = root / path
    if not target.is_file():
        return f"{label}: file does not exist"
    lines = target.read_text(encoding="utf-8").splitlines()
    if start < 1 or start > len(lines):
        return f"{label}: past the end of the file ({len(lines)} lines)"
    landed = lines[start - 1]
    if not landed.strip():
        return f"{label}: lands on a blank line"
    pattern = _expected(path, text)
    if pattern is None:
        return f"{label}: no expected symbol; use a backticked identifier or add to PROSE_ANCHORS"
    if not re.search(pattern, landed):
        return f"{label}: lands on {landed.strip()!r}, expected /{pattern}/"
    return None


def test_the_parse_accounts_for_every_line_anchor() -> None:
    r"""Every `#L` in README.md is parsed, so no anchor is guarded by nothing.

    The equality is the control, not the lower bound. `ANCHOR`'s link-text class is
    `[^\]]+`, so an anchor whose text contains a `]` does not match -- and a dropped
    anchor is a stale reference nothing checks, which is the defect this file exists to
    catch, one level up. A lower bound cannot see that: dropping every `kit/plan/`
    anchor still leaves 33, and those four are exactly the ones #36 missed.

    Counting `#L` is the independent measure: a range anchor (`#L12-L20`) spells it
    once, since the `-L20` carries no `#`. If a later README mentions `#L` in prose
    this fails, which is the safe direction -- add it to the count deliberately rather
    than widening the test.
    """
    anchors = len(_anchors())
    assert anchors > 0, "no anchors parsed: every other test in this file would pass"
    assert anchors == README.read_text(encoding="utf-8").count("#L"), (
        f"parsed {anchors} anchors but README.md holds "
        f"{README.read_text(encoding='utf-8').count('#L')} `#L` occurrences: "
        "one is spelled in a way ANCHOR does not match, so nothing checks it"
    )


def test_every_readme_line_anchor_lands_on_its_symbol() -> None:
    problems = []
    for lineno, text, path, start in _anchors():
        problem = check_anchor(ROOT, path, text, start)
        if problem:
            problems.append(f"README.md:{lineno}: {problem}")
    assert not problems, "stale README anchors:\n" + "\n".join(problems)


def test_prose_table_has_no_dead_entries() -> None:
    used = {(path, text) for _line, text, path, _start in _anchors()}
    dead = sorted(set(PROSE_ANCHORS) - used)
    assert not dead, f"PROSE_ANCHORS entries with no README anchor: {dead}"


_SAMPLE = "x = 1\n\nclass Thing:\n    pass\n"


@pytest.mark.parametrize(
    ("path", "text", "start", "fragment"),
    [
        ("m.py", "`Thing`", 1, "expected"),  # a different symbol
        ("m.py", "`Thing`", 2, "blank line"),
        ("m.py", "`Thing`", 99, "past the end"),
        ("gone.py", "`Thing`", 1, "does not exist"),
        ("m.py", "some prose", 3, "no expected symbol"),
    ],
)
def test_checker_reports_bad_anchors(
    tmp_path: Path, path: str, text: str, start: int, fragment: str
) -> None:
    (tmp_path / "m.py").write_text(_SAMPLE, encoding="utf-8")
    problem = check_anchor(tmp_path, path, text, start)
    assert problem is not None and fragment in problem and f"{path}#L{start}" in problem


def test_checker_accepts_a_correct_anchor(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(_SAMPLE, encoding="utf-8")
    assert check_anchor(tmp_path, "m.py", "`Thing`", 3) is None
