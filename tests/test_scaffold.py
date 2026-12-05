"""The scaffold factory: golden files, and the write rules around `kit new`.

The committed templates are the golden bytes. `EXPECTED` is the golden manifest: each
output path, in order, and nothing else. The factory must reproduce those bytes under
the target root. A change to a template shows up in review; a factory that drops,
moves or alters a byte fails here.
"""

from __future__ import annotations

import difflib
import errno
import json
import os
import stat
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from kit.core.config import SandboxLimits
from kit.core.errors import ErrorCode, KitError
from kit.core.principals import Capability, Principal, assert_can
from kit.scaffold.errors import ScaffoldCode, ScaffoldError
from kit.scaffold.factory import Manifest, _within, write_scaffold
from kit.scaffold.templates import Kind, LoadedTemplate, load_kind

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "kit" / "scaffold" / "templates"

# Output paths the factory must write, sorted. The source file for a `.claude/...`
# path is the same path with that prefix removed (`rules/`, `commands/`, `skills/`).
EXPECTED: dict[Kind, tuple[str, ...]] = {
    Kind.PYTHON_SERVICE: (
        ".claude/commands/explain.md",
        ".claude/commands/plan.md",
        ".claude/commands/review.md",
        ".claude/rules/python-sources.md",
        ".claude/rules/python-tests.md",
        ".claude/skills/add-endpoint/SKILL.md",
        ".claude/skills/write-test/SKILL.md",
        "CLAUDE.md",
        "src/CLAUDE.md",
        "tests/CLAUDE.md",
    ),
    Kind.JAVA_LEGACY_COMPANION: (
        ".claude/commands/cite.md",
        ".claude/commands/plan.md",
        ".claude/commands/review.md",
        ".claude/rules/descriptors.md",
        ".claude/rules/java-sources.md",
        ".claude/rules/jsp.md",
        ".claude/rules/sql.md",
        ".claude/skills/review-dao/SKILL.md",
        ".claude/skills/trace-call/SKILL.md",
        "CLAUDE.md",
        "dd/CLAUDE.md",
        "sql/CLAUDE.md",
        "src/CLAUDE.md",
        "web/CLAUDE.md",
    ),
    Kind.DOCS_ONLY: (
        ".claude/commands/draft.md",
        ".claude/commands/plan.md",
        ".claude/commands/review.md",
        ".claude/rules/adr.md",
        ".claude/rules/prose.md",
        ".claude/skills/cite-source/SKILL.md",
        ".claude/skills/write-adr/SKILL.md",
        "CLAUDE.md",
        "docs/CLAUDE.md",
        "docs/adr/CLAUDE.md",
    ),
}

_DENY = {".git", ".env*", "*.pem", "id_*", "secrets"}


def _source_for(output: str) -> str:
    prefix = ".claude/"
    if output.startswith(prefix):
        return output[len(prefix) :]
    return output


def _tree_bytes(root: Path) -> dict[str, bytes]:
    found: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise AssertionError(f"symlink in the tree: {path.name}")
        if path.is_file():
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


def _frontmatter(text: str) -> str:
    assert text.startswith("---\n")
    end = text.find("\n---\n", 3)
    assert end > 0
    return text[4:end]


def _lead() -> Principal:
    return Principal.lead("lead")


def _build(code: ScaffoldCode) -> ScaffoldError:
    if code is ScaffoldCode.DENIED_NAME:
        return ScaffoldError(code, pattern=".env*")
    return ScaffoldError(code)


def _patch_loader(monkeypatch: pytest.MonkeyPatch, loaded: Sequence[LoadedTemplate]) -> None:
    def fake(_kind: Kind) -> tuple[LoadedTemplate, ...]:
        return tuple(loaded)

    monkeypatch.setattr("kit.scaffold.factory.load_kind", fake)


def test_there_are_three_scaffold_kinds() -> None:
    assert [kind.value for kind in Kind] == [
        "python-service",
        "java-legacy-companion",
        "docs-only",
    ]


def test_the_golden_manifests_are_sorted_and_distinct() -> None:
    sets = [set(EXPECTED[kind]) for kind in Kind]
    assert len({frozenset(item) for item in sets}) == 3
    for kind in Kind:
        assert EXPECTED[kind] == tuple(sorted(EXPECTED[kind]))
        assert "CLAUDE.md" in EXPECTED[kind]


@pytest.mark.parametrize("kind", list(Kind))
def test_scaffold_matches_the_golden_files(tmp_path: Path, kind: Kind) -> None:
    target = tmp_path / "repo"
    manifest = write_scaffold(target, kind, _lead())
    expected = EXPECTED[kind]
    written = _tree_bytes(target)
    golden_root = TEMPLATES / kind.value
    on_disk = _tree_bytes(golden_root)
    assert set(on_disk) == {_source_for(output) for output in expected}
    assert tuple(sorted(written)) == expected
    assert manifest.files == expected
    assert manifest.scaffold is kind
    mismatches = [
        output
        for output in expected
        if written[output] != (golden_root / _source_for(output)).read_bytes()
    ]
    if mismatches:
        chunks: list[str] = []
        for output in mismatches[:3]:
            left = (
                (golden_root / _source_for(output))
                .read_text(encoding="utf-8")
                .splitlines(keepends=True)
            )
            right = written[output].decode("utf-8").splitlines(keepends=True)
            chunks.extend(
                difflib.unified_diff(left, right, fromfile=f"golden/{output}", tofile=output)
            )
        pytest.fail("".join(chunks))
    blob = b"\n".join(written.values())
    assert str(target).encode() not in blob
    assert b"$ARGUMENTS" in blob
    assert list(target.rglob(".kit-*")) == []


@pytest.mark.parametrize("kind", list(Kind))
def test_each_kind_has_a_hierarchy_rules_commands_and_skills(kind: Kind) -> None:
    # Statements 3.1, 3.2 and 3.3: the hierarchy, the commands and skills, the rules.
    files = EXPECTED[kind]
    claude = [path for path in files if path == "CLAUDE.md" or path.endswith("/CLAUDE.md")]
    rules = [path for path in files if path.startswith(".claude/rules/") and path.endswith(".md")]
    commands = [path for path in files if "/commands/" in path and path.endswith(".md")]
    skills = [path for path in files if path.endswith("/SKILL.md")]
    assert len(claude) >= 2
    assert len(rules) >= 2
    assert len(commands) >= 2
    assert len(skills) >= 2
    root = (TEMPLATES / kind.value / "CLAUDE.md").read_text(encoding="utf-8")
    assert "root of the CLAUDE.md hierarchy" in root
    assert ".claude/rules/" in root
    assert ".claude/commands/" in root
    assert ".claude/skills/" in root
    assert "@" not in root
    for path in claude:
        text = (TEMPLATES / kind.value / _source_for(path)).read_text(encoding="utf-8")
        assert "@" not in text
        if path == "CLAUDE.md":
            continue
        assert "layer of the CLAUDE.md hierarchy" in text
        assert not text.startswith("---")
    for path in rules:
        text = (TEMPLATES / kind.value / _source_for(path)).read_text(encoding="utf-8")
        front = _frontmatter(text)
        # Every rule is conditional on a path, and each glob must be a glob -- not one glob with
        # two patterns run together, which is the shape a rule file can acquire by accident and
        # which would match nothing. `_paths_globs` reads either YAML spelling, because the
        # loader accepts either; what is pinned is the globs, not how they are written.
        globs = _paths_globs(front)
        assert globs, path
        for glob in globs:
            assert glob == glob.strip() and glob
            assert "*" in glob
            assert glob.count("**") <= 1
    for path in commands:
        text = (TEMPLATES / kind.value / _source_for(path)).read_text(encoding="utf-8")
        front = _frontmatter(text)
        assert "description:" in front
        stem = Path(path).stem
        assert f"/{stem}" in text
        assert "$ARGUMENTS" in text
    for path in skills:
        text = (TEMPLATES / kind.value / _source_for(path)).read_text(encoding="utf-8")
        front = _frontmatter(text)
        assert f"name: {Path(path).parent.name}" in front
        assert "description:" in front


def test_the_manifest_is_relative_paths_only(tmp_path: Path) -> None:
    target = tmp_path / "my repo"
    manifest = write_scaffold(target, Kind.DOCS_ONLY, _lead())
    rendered = manifest.render()
    assert str(target) not in rendered
    assert "my repo" not in rendered
    payload = json.loads(rendered)
    assert list(payload) == ["scaffold", "files"]
    assert payload == {"scaffold": "docs-only", "files": list(EXPECTED[Kind.DOCS_ONLY])}
    assert rendered.endswith("\n")


def test_assert_can_runs_with_the_acting_principal_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo"
    seen: list[tuple[Principal, Capability]] = []

    def spy(principal: Principal, capability: Capability, *, owner: str | None = None) -> None:
        assert not target.exists()
        seen.append((principal, capability))
        assert_can(principal, capability, owner=owner)

    # Patch the name the factory calls. `assert_can` is not part of its public export.
    monkeypatch.setattr("kit.scaffold.factory.assert_can", spy)
    lead = Principal.lead("rollout")
    write_scaffold(target, Kind.DOCS_ONLY, lead)
    assert seen == [(lead, Capability.WRITE_TARGET)]
    assert (target / "CLAUDE.md").is_file()


def test_a_principal_other_than_lead_is_refused_before_the_target_is_touched(
    tmp_path: Path,
) -> None:
    # Non-empty, and no --force. Emptiness would also refuse, with a different code.
    # Forbidden means the principal was checked first.
    target = tmp_path / "repo"
    target.mkdir()
    (target / "keep.txt").write_text("stay\n")
    for principal in (Principal.engineer("dev"), Principal.ci()):
        with pytest.raises(KitError) as caught:
            write_scaffold(target, Kind.PYTHON_SERVICE, principal, force=True)
        assert caught.value.code is ErrorCode.FORBIDDEN
        assert caught.value.category.value == "permission"
        assert str(target) not in str(caught.value)
    assert [path.name for path in target.iterdir()] == ["keep.txt"]
    assert (target / "keep.txt").read_text(encoding="utf-8") == "stay\n"


def test_a_refused_principal_does_not_create_a_missing_target(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    with pytest.raises(KitError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, Principal.engineer("dev"))
    assert caught.value.code is ErrorCode.FORBIDDEN
    assert not target.exists()


def test_an_unknown_kind_is_refused_after_the_principal_check(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, cast(Kind, "bundle"), _lead())
    assert caught.value.code is ScaffoldCode.UNKNOWN_KIND
    assert not target.exists()
    with pytest.raises(KitError) as forbidden:
        write_scaffold(target, cast(Kind, "bundle"), Principal.engineer("dev"))
    assert forbidden.value.code is ErrorCode.FORBIDDEN
    assert not target.exists()


def test_force_must_be_a_bool(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead(), force=cast(bool, "yes"))
    assert caught.value.code is ScaffoldCode.BAD_INVOCATION
    assert not target.exists()


def test_a_non_empty_target_is_refused_without_force(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    (target / "README.md").write_text("keep\n")
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.TARGET_NOT_EMPTY
    assert caught.value.category.value == "validation"
    assert str(target) not in str(caught.value)
    assert (target / "README.md").read_text(encoding="utf-8") == "keep\n"
    assert not (target / "CLAUDE.md").exists()


def test_an_empty_directory_does_not_need_force(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    manifest = write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert isinstance(manifest, Manifest)
    assert (target / "CLAUDE.md").is_file()


def test_a_missing_directory_is_created(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert target.is_dir()
    assert (target / "docs" / "adr" / "CLAUDE.md").is_file()


def test_a_missing_parent_is_not_created(tmp_path: Path) -> None:
    target = tmp_path / "missing" / "repo"
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.TARGET_UNUSABLE
    assert not (tmp_path / "missing").exists()


def test_a_file_target_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "notes.md"
    target.write_text("keep\n")
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.TARGET_UNUSABLE
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_a_symlink_target_is_not_followed(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep.txt").write_text("stay\n")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(link, Kind.DOCS_ONLY, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.THROUGH_LINK
    assert (real / "keep.txt").read_text(encoding="utf-8") == "stay\n"
    assert not (real / "CLAUDE.md").exists()


def test_a_linked_directory_on_a_scaffold_path_refuses_the_whole_write(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker").write_text("stay\n")
    (target / "src").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.PYTHON_SERVICE, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.THROUGH_LINK
    assert (outside / "marker").read_text(encoding="utf-8") == "stay\n"
    assert not (outside / "CLAUDE.md").exists()
    assert [path.name for path in target.iterdir()] == ["src"]


def test_a_linked_file_on_a_scaffold_path_is_not_replaced(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("stay\n")
    (target / "CLAUDE.md").symlink_to(outside)
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.THROUGH_LINK
    assert outside.read_text(encoding="utf-8") == "stay\n"
    assert not (target / "docs").exists()


def test_a_sibling_symlink_is_left_alone(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker").write_text("stay\n")
    (target / "unrelated").symlink_to(outside, target_is_directory=True)
    write_scaffold(target, Kind.DOCS_ONLY, _lead(), force=True)
    assert (outside / "marker").read_text(encoding="utf-8") == "stay\n"
    assert not (outside / "CLAUDE.md").exists()
    assert (target / "CLAUDE.md").is_file()
    assert (target / "unrelated").is_symlink()


def test_a_directory_where_a_file_belongs_refuses_the_whole_write(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    (target / "CLAUDE.md").mkdir()
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.PATH_OCCUPIED
    assert (target / "CLAUDE.md").is_dir()
    assert not (target / ".claude").exists()


def test_a_file_where_a_directory_belongs_refuses_the_whole_write(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    (target / "src").write_text("not a directory\n")
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.PYTHON_SERVICE, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.PATH_OCCUPIED
    assert (target / "src").read_text(encoding="utf-8") == "not a directory\n"
    assert not (target / "CLAUDE.md").exists()


def test_force_overwrites_scaffold_files_and_keeps_the_rest(tmp_path: Path) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    (target / "README.md").write_text("keep\n")
    (target / "notes").mkdir()
    (target / "CLAUDE.md").write_text("old\n")
    write_scaffold(target, Kind.DOCS_ONLY, _lead(), force=True)
    assert (target / "README.md").read_text(encoding="utf-8") == "keep\n"
    assert (target / "notes").is_dir()
    golden = (TEMPLATES / "docs-only" / "CLAUDE.md").read_bytes()
    assert (target / "CLAUDE.md").read_bytes() == golden


def test_a_second_run_without_force_refuses_and_a_third_with_force_matches(
    tmp_path: Path,
) -> None:
    target = tmp_path / "repo"
    first = write_scaffold(target, Kind.DOCS_ONLY, _lead())
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.TARGET_NOT_EMPTY
    second = write_scaffold(target, Kind.DOCS_ONLY, _lead(), force=True)
    assert first.files == second.files
    assert _tree_bytes(target) == {
        output: (TEMPLATES / "docs-only" / _source_for(output)).read_bytes()
        for output in EXPECTED[Kind.DOCS_ONLY]
    }


def test_a_relative_target_stays_in_the_named_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    before = Path.cwd()
    write_scaffold(Path("../repo"), Kind.DOCS_ONLY, _lead())
    assert Path.cwd() == before
    assert (repo / "CLAUDE.md").is_file()
    assert not (work / "CLAUDE.md").exists()
    assert not (tmp_path / "CLAUDE.md").exists()


def test_dot_scaffolds_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    monkeypatch.chdir(target)
    write_scaffold(Path("."), Kind.DOCS_ONLY, _lead())
    assert (target / "CLAUDE.md").is_file()
    assert not (tmp_path / "CLAUDE.md").exists()


def test_a_nul_in_the_target_is_refused_without_quoting_it(tmp_path: Path) -> None:
    raw = str(tmp_path / "repo") + "/has\0nul"
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(raw, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.UNREADABLE
    assert "nul" not in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_a_resolved_directory_outside_the_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    real_realpath = os.path.realpath

    def flipped(path: str | Path) -> str:
        text = os.fspath(path)
        if text.endswith(f"{os.sep}docs") or f"{os.sep}docs{os.sep}" in text:
            return str(outside)
        return real_realpath(path)

    monkeypatch.setattr(os.path, "realpath", flipped)
    try:
        with pytest.raises(ScaffoldError) as caught:
            write_scaffold(target, Kind.DOCS_ONLY, _lead())
    finally:
        monkeypatch.undo()
    assert caught.value.code is ScaffoldCode.OUTSIDE_TARGET
    assert list(outside.iterdir()) == []
    assert not (target / "CLAUDE.md").exists()


def test_a_failed_write_leaves_no_scaffold_file_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo"
    target.mkdir()

    def no_space(_fd: int, _data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "write", no_space)
    try:
        with pytest.raises(ScaffoldError) as caught:
            write_scaffold(target, Kind.DOCS_ONLY, _lead())
    finally:
        monkeypatch.undo()
    assert caught.value.code is ScaffoldCode.WRITE_FAILED
    assert caught.value.category.value == "internal"
    for relative in EXPECTED[Kind.DOCS_ONLY]:
        assert not (target / relative).exists()
    assert list(target.rglob(".kit-*")) == []


def _paths_globs(front: str) -> list[str]:
    """The globs a rule's `paths:` frontmatter names, in either YAML spelling.

    A quoted scalar is split on commas, as the loader splits it; a block list is read as the
    list it is. The two are equivalent to the loader -- its glob normaliser handles an array
    before it splits a string -- so a test that insisted on one spelling would be forbidding a
    conventional file for no reason. What matters is that each glob arrives whole.
    """
    lines = front.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("paths:"):
            continue
        inline = line[len("paths:") :].strip()
        if inline:
            return [part.strip() for part in inline.strip('"').split(",") if part.strip()]
        out = []
        for item in lines[index + 1 :]:
            if not item.startswith("  - "):
                break
            out.append(item[len("  - ") :].strip().strip('"'))
        return out
    return []


def test_the_descriptors_rule_names_both_of_its_globs() -> None:
    # This rule is the only one with two globs, so it is the only one where a spelling mistake
    # could run them together into a pattern that matches nothing. (An earlier review believed a
    # YAML block list did exactly that. Read against the installed Claude Code, it does not: the
    # frontmatter is parsed as YAML and the normaliser handles an array before it splits a string
    # on commas. The committed scalar is simply the spelling that is unambiguous either way.)
    descriptors = (
        TEMPLATES / Kind.JAVA_LEGACY_COMPANION.value / "rules" / "descriptors.md"
    ).read_text(encoding="utf-8")
    globs = _paths_globs(_frontmatter(descriptors))
    assert globs == ["dd/**/*.xml", "web/**/*.xml"]


def test_an_empty_target_is_refused_and_is_not_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `Path("")` is relative, so an empty target would resolve to the working directory and
    # scaffold whatever the caller is standing in -- with `force`, over the top of it. The CLI
    # refuses it, but `write_scaffold` is exported and later slices call it directly.
    monkeypatch.chdir(tmp_path)
    keep = tmp_path / "CLAUDE.md"
    keep.write_text("mine\n", encoding="utf-8")
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold("", Kind.DOCS_ONLY, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.TARGET_UNUSABLE
    # The same refusal, and the same reasoning, as `kit.core.sandbox._as_root`: `realpath("")` is
    # the working directory, and that is not a reasonable reading of an empty string. (`Path("")`
    # is already `Path(".")` by the time it arrives, so an explicit `.` still means here.)
    assert keep.read_text(encoding="utf-8") == "mine\n"
    assert sorted(item.name for item in tmp_path.iterdir()) == ["CLAUDE.md"]


@pytest.mark.parametrize(
    "output",
    [
        "a" * 129,
        "/".join(["d"] * 17),
        "dir\\file.md",
        "dir//file.md",
        "../escape.md",
        "./here.md",
    ],
)
def test_template_output_paths_outside_the_shape_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    # The segment length and the depth rule had no test of their own. (The backslash rule at
    # `templates.py` is *not* separated by these cases: the per-segment character class refuses a
    # backslash first, so deleting the explicit check leaves the suite green. It is redundant
    # defence, not an unpinned control.)
    target = tmp_path / "repo"
    _patch_loader(monkeypatch, (LoadedTemplate(output, b"body\n"),))
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.BAD_TEMPLATE
    assert not target.exists()


def test_a_failure_on_a_later_item_leaves_no_staged_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `_discard` was unexercised: the existing write-failure tests fail on the *first* item, so
    # only `_cleanup_stage` ran. Fail on a later one and every earlier temporary must go too.
    target = tmp_path / "repo"
    target.mkdir()
    real_write = os.write
    seen: list[int] = []

    def failing(fd: int, data: bytes) -> int:
        # Count calls, not distinct descriptors: each staged file is opened, written and closed,
        # so the kernel hands the same number straight back and a set of fds stays tiny.
        seen.append(fd)
        if len(seen) > 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", failing)
    try:
        with pytest.raises(ScaffoldError) as caught:
            write_scaffold(target, Kind.DOCS_ONLY, _lead())
    finally:
        monkeypatch.undo()
    assert caught.value.code is ScaffoldCode.WRITE_FAILED
    assert len(seen) > 3  # it really did get past the first few files
    assert list(target.rglob(".kit-*")) == []
    for relative in EXPECTED[Kind.DOCS_ONLY]:
        assert not (target / relative).exists()


def test_a_failed_close_is_a_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "repo"
    target.mkdir()
    real_close = os.close

    def failing(fd: int) -> None:
        real_close(fd)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "close", failing)
    try:
        with pytest.raises(ScaffoldError) as caught:
            write_scaffold(target, Kind.DOCS_ONLY, _lead())
    finally:
        monkeypatch.undo()
    assert caught.value.code is ScaffoldCode.WRITE_FAILED
    assert not (target / "CLAUDE.md").exists()
    assert list(target.rglob(".kit-*")) == []


def test_a_short_write_is_finished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "repo"
    real_write = os.write
    calls: list[int] = []

    payloads: list[bytes] = []

    def grudging(fd: int, data: bytes) -> int:
        taken = real_write(fd, data[:1])
        calls.append(taken)
        payloads.append(data[:taken])
        return taken

    monkeypatch.setattr(os, "write", grudging)
    try:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    finally:
        monkeypatch.undo()
    written = _tree_bytes(target)
    assert set(written) == set(EXPECTED[Kind.DOCS_ONLY])
    # Compare what landed with a tree written by an unhobbled `os.write`, not two counts that
    # shrink together: a `sum(len(...)) == len(calls)` assertion holds for any truncating writer,
    # including one that writes a single byte per file and stops.
    control = tmp_path / "control"
    write_scaffold(control, Kind.DOCS_ONLY, _lead())
    assert written == _tree_bytes(control)
    assert all(len(payload) == 1 for payload in payloads)  # the stub really was grudging
    assert len(calls) == sum(len(payload) for payload in written.values())


@pytest.mark.parametrize(
    "content",
    [b"", b"no-newline", b"cr\r\n", b"\xff\n", b"nul\x00\n"],
)
def test_unusable_template_bytes_are_refused_before_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    target = tmp_path / "repo"
    _patch_loader(monkeypatch, (LoadedTemplate("CLAUDE.md", content),))
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.BAD_TEMPLATE
    assert not target.exists()


def test_a_template_over_the_sandbox_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo"
    # The literal, not `SandboxLimits().max_file_bytes`: re-deriving the expectation from the
    # very constant under test moves the bound with the constant, so the test cannot fail when
    # the cap changes. `tests/test_config.py` pins that the default still *is* this number.
    cap = 512 * 1024
    assert cap == SandboxLimits().max_file_bytes
    # One byte over the cap and otherwise *valid*: UTF-8, no NUL, no CR, and it ends with a
    # newline. `b"x" * (cap + 1)` has no trailing newline, so `_check_content`'s newline rule
    # refuses it too and the test passed with the cap deleted.
    over = b"x" * cap + b"\n"
    assert len(over) == cap + 1 and over.endswith(b"\n")
    _patch_loader(monkeypatch, (LoadedTemplate("CLAUDE.md", over),))
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.BAD_TEMPLATE
    assert not target.exists()


def test_an_empty_template_set_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "repo"
    _patch_loader(monkeypatch, ())
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.BAD_TEMPLATE
    assert not target.exists()


def test_a_duplicate_output_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "repo"
    _patch_loader(
        monkeypatch,
        (
            LoadedTemplate("CLAUDE.md", b"one\n"),
            LoadedTemplate("CLAUDE.md", b"two\n"),
        ),
    )
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.BAD_TEMPLATE
    assert not target.exists()


@pytest.mark.parametrize(
    "relative",
    ["../escape.md", "/opt/escape.md", "a//b.md", "foo/../../etc/passwd", "bad name.md"],
)
def test_a_template_path_that_can_leave_the_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    target = tmp_path / "repo"
    _patch_loader(monkeypatch, (LoadedTemplate(relative, b"x\n"),))
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.BAD_TEMPLATE
    assert "escape" not in str(caught.value)
    assert "passwd" not in str(caught.value)
    assert not target.exists()


@pytest.mark.parametrize(
    "relative",
    [".env", ".ENV", "secrets/a.md", "id_rsa", "keys/server.pem", ".git/config", ".claude/.env"],
)
def test_a_secret_shaped_template_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    target = tmp_path / "repo"
    _patch_loader(monkeypatch, (LoadedTemplate(relative, b"TOKEN=no\n"),))
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert caught.value.code is ScaffoldCode.DENIED_NAME
    assert caught.value.category.value == "permission"
    assert caught.value.detail["pattern"] in _DENY
    assert "TOKEN" not in str(caught.value)
    assert "a.md" not in str(caught.value)
    assert not target.exists()


def test_every_scaffold_code_renders_without_a_path() -> None:
    for code in ScaffoldCode:
        err = _build(code)
        assert err.message.startswith(f"{code.value}: ")
        assert "{" not in err.message
        assert "\n" not in err.message
        assert "/" not in err.message
        assert err.is_retryable is False
        assert err.message == str(err)


def test_permission_validation_and_internal_stay_distinct() -> None:
    assert _build(ScaffoldCode.THROUGH_LINK).category.value == "permission"
    assert _build(ScaffoldCode.OUTSIDE_TARGET).category.value == "permission"
    assert _build(ScaffoldCode.DENIED_NAME).category.value == "permission"
    assert _build(ScaffoldCode.TARGET_NOT_EMPTY).category.value == "validation"
    assert _build(ScaffoldCode.UNKNOWN_KIND).category.value == "validation"
    assert _build(ScaffoldCode.BAD_TEMPLATE).category.value == "internal"
    assert _build(ScaffoldCode.WRITE_FAILED).category.value == "internal"
    assert _build(ScaffoldCode.UNREADABLE).category.value == "internal"


def test_a_detail_cannot_carry_a_path() -> None:
    with pytest.raises(ValueError, match="safe token"):
        ScaffoldError(ScaffoldCode.DENIED_NAME, pattern="../secret")
    with pytest.raises(ValueError, match="exactly the fields"):
        ScaffoldError(ScaffoldCode.THROUGH_LINK, pattern=".env*")
    err = _build(ScaffoldCode.DENIED_NAME)
    with pytest.raises(TypeError):
        cast(dict[str, str], err.detail)["pattern"] = "no"


def test_a_link_then_dotdot_resolves_where_posix_says_not_where_the_text_says(
    tmp_path: Path,
) -> None:
    # `os.path.normpath` collapses `base/link/../target` to `base/target` as text, before any
    # link is read. With `link -> outside/deep`, POSIX resolution -- and the caller -- mean
    # `outside/target`. Every later check was correct but measured against the wrong root, so a
    # correct scaffold landed in a directory nobody named, over the top of another repo.
    (tmp_path / "base").mkdir()
    (tmp_path / "outside" / "deep").mkdir(parents=True)
    (tmp_path / "outside" / "target").mkdir()
    (tmp_path / "base" / "target").mkdir()
    bystander = tmp_path / "base" / "target" / "CLAUDE.md"
    bystander.write_text("a different repo\n", encoding="utf-8")
    (tmp_path / "base" / "link").symlink_to(tmp_path / "outside" / "deep")

    asked = tmp_path / "base" / "link" / ".." / "target"
    assert os.path.realpath(asked) == str(tmp_path / "outside" / "target")
    write_scaffold(asked, Kind.DOCS_ONLY, _lead(), force=True)

    assert (tmp_path / "outside" / "target" / "CLAUDE.md").exists()
    assert (tmp_path / "outside" / "target" / ".claude").is_dir()
    # The lexical sibling is untouched.
    assert bystander.read_text(encoding="utf-8") == "a different repo\n"
    assert not (tmp_path / "base" / "target" / ".claude").exists()


def test_a_target_whose_last_component_is_dotdot_is_refused(tmp_path: Path) -> None:
    # Resolving the parent from the path as written means a trailing `..` would ask `realpath`
    # for a directory and then treat `..` as a name to create inside it.
    (tmp_path / "repo").mkdir()
    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(tmp_path / "repo" / "..", Kind.DOCS_ONLY, _lead(), force=True)
    assert caught.value.code is ScaffoldCode.TARGET_UNUSABLE
    assert not (tmp_path / "CLAUDE.md").exists()


def test_within_is_not_a_string_prefix() -> None:
    # `_within`'s docstring says "not a string prefix: `/repo` is not `/repo-other`", and until
    # this test nothing checked it. Replacing the body with
    # `str(candidate).startswith(str(root))` -- the exact mistake the docstring warns about --
    # left the suite byte-identical at 976 passed while making a sibling-directory write
    # reachable (`#58`, B1). A unit test is the cheap half of closing that: the window the
    # prefix form opens is exercised end-to-end by the TOCTOU test below.
    root = Path("/a/repo")
    assert _within(root, root) is True
    assert _within(Path("/a/repo/sub/CLAUDE.md"), root) is True
    # The sibling whose name merely starts with the root's.
    assert _within(Path("/a/repo-other"), root) is False
    assert _within(Path("/a/repo-other/CLAUDE.md"), root) is False
    assert _within(Path("/a/repository/x"), root) is False
    # And the ordinary outsiders.
    assert _within(Path("/a"), root) is False
    assert _within(Path("/b/repo/x"), root) is False


def test_a_directory_swapped_for_a_link_mid_write_refuses_and_writes_nothing_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolve-then-write window: a component checked before `mkstemp` and swapped after.

    `_preflight` is the only layer in this window with a test of its own, and it runs only when
    the target root already exists, so the fresh-directory path reaches `_stage` and `_commit`
    with nothing pinning either. `#58` (B2) measured it: deleting `_stage`'s
    `_real_inside(root, Path(temporary))` *and* `_commit`'s destination guards left the suite at
    exactly 976 passed and put `SKILL.md` under a directory outside the target root.

    The layers are deliberately redundant, so no single-line deletion can be made to fail here
    -- that is what redundancy means, and this test does not pretend otherwise. What it pins is
    the window itself: after this, the guards cannot *all* be removed while CI stays green, and
    the escape the issue demonstrated has a failing test.

    The swap is done inside `mkstemp` on the last item's directory, so no later item re-checks
    that component -- the hardest shape, and the one the issue exploited.
    """
    target = tmp_path / "repo"
    outside = tmp_path / "outside"
    outside.mkdir()
    # The scenario needs a directory that nothing staged *after* it will re-check, so the
    # swap is never re-verified. `docs/adr` is one: it holds a single output, and every item
    # the factory writes after that one lives under `.claude/`.
    #
    # This asserts the write order from `load_kind`, which is what the factory follows -- not
    # `EXPECTED`, which is the *sorted* manifest. The two differ: `docs/adr/CLAUDE.md` sorts
    # last but is written 6th of 10, so `EXPECTED[...][-1] == "docs/adr/CLAUDE.md"` is true
    # for the wrong reason and would stay true if a later template broke the premise.
    written_order = [item.output for item in load_kind(Kind.DOCS_ONLY)]
    swap_point = written_order.index("docs/adr/CLAUDE.md")
    assert not [
        output for output in written_order[swap_point + 1 :] if output.startswith("docs/adr/")
    ], "a later item would re-check the swapped directory; pick another swap point"

    real_mkstemp = tempfile.mkstemp
    swapped = False

    def swapping_mkstemp(
        suffix: str | None = None,
        prefix: str | None = None,
        # `dir` shadows no builtin here and matches `tempfile.mkstemp`'s own parameter name,
        # which the factory passes by keyword.
        dir: Path | str | None = None,
        text: bool = False,
    ) -> tuple[int, str]:
        nonlocal swapped
        if not swapped and isinstance(dir, Path) and dir.name == "adr":
            # Checked a moment ago as a real directory inside the root; now a link out of it.
            dir.rmdir()
            dir.symlink_to(outside)
            swapped = True
        return real_mkstemp(suffix=suffix, prefix=prefix, dir=dir, text=text)

    monkeypatch.setattr(tempfile, "mkstemp", swapping_mkstemp)

    with pytest.raises(ScaffoldError) as caught:
        write_scaffold(target, Kind.DOCS_ONLY, _lead())

    # The hook has to have fired, or this test proves nothing: a silent no-op is exactly the
    # defect class `#58` is about.
    assert swapped is True
    assert caught.value.code is ScaffoldCode.OUTSIDE_TARGET
    # Nothing reached the directory the link pointed at, and no staged copy was left behind.
    assert sorted(path.name for path in outside.iterdir()) == []


def test_scaffold_files_and_directories_get_the_modes_the_client_expects(
    tmp_path: Path,
) -> None:
    # `#58` (B4): `0o644` -> `0o666` and `mkdir(mode=0o755)` -> `0o777` both left the suite at
    # 976 passed, so `kit new` could start emitting world-writable files and directories into a
    # client's repository with green CI. The session store pins its own `0o600` already; this is
    # the same assertion on the other write path. The octal literals are spelled out here on
    # purpose: a test that reuses `FILE_MODE`/`DIR_MODE` moves with them and pins nothing.
    target = tmp_path / "repo"
    # umask 0, not the ambient value, and that is the whole reason this test can fail.
    # `mkdir`'s mode argument is masked; `fchmod`'s is not. Under the usual umask of 022,
    # `mkdir(mode=0o755)` and `mkdir(mode=0o777)` both land on 0o755, so an assertion taken
    # under the ambient mask cannot tell the two apart -- measured: with umask 022 the
    # `DIR_MODE -> 0o777` mutation left this file green at 72 passed. Clearing the mask makes
    # the requested mode the observed mode, which is the constant under test.
    previous = os.umask(0o000)
    try:
        manifest = write_scaffold(target, Kind.DOCS_ONLY, _lead())
    finally:
        os.umask(previous)

    assert manifest.files
    for relative in manifest.files:
        mode = stat.S_IMODE((target / relative).stat().st_mode)
        assert mode == 0o644, f"{relative} is {oct(mode)}"
    # Derived from the manifest, not hardcoded, so a new template's directory is covered
    # without anyone remembering to add it. The target root is included: `_mkdir` creates it
    # with the same constant.
    directories = {Path(relative).parent for relative in manifest.files} - {Path(".")}
    nested = {parent for relative in directories for parent in relative.parents} - {Path(".")}
    assert directories, "no directories to check -- the manifest is flat?"
    for directory in sorted(directories | nested):
        mode = stat.S_IMODE((target / directory).stat().st_mode)
        assert mode == 0o755, f"{directory} is {oct(mode)}"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755, "the target root itself"


def test_a_staged_file_is_chmodded_through_its_descriptor_not_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `_stage` used to write, close, then `os.chmod` the temporary's *name*. The name sits in a
    # directory the client can write, so a racing local process could swap it between the close
    # and the `chmod` and have its own file set to 0644. `os.fchmod` on the descriptor cannot be
    # redirected. Nothing caught the difference, so: refuse `os.chmod` outright and require the
    # write to succeed anyway.
    def no_chmod_by_name(*args: object, **kwargs: object) -> None:
        raise AssertionError("os.chmod by name: use os.fchmod on the descriptor")

    monkeypatch.setattr(os, "chmod", no_chmod_by_name)
    target = tmp_path / "repo"
    manifest = write_scaffold(target, Kind.DOCS_ONLY, _lead())
    assert manifest.files
    assert stat.S_IMODE((target / "CLAUDE.md").stat().st_mode) == 0o644
