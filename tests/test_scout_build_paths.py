"""Build files and the scout's reading of them: Gradle, and paths relative to the naming file.

Both fixtures are built at test time in a temporary tree. Nothing here is committed under
`sample/`, whose generator a test reproduces byte for byte.

Each assertion is written to fail the way the defect fails. The nested-module tests assert the
unrelated root-level directory is *absent* as well as the right one present, because "found fewer
files" and "cited the wrong module" are different defects and only the second misleads a reader.
"""

from __future__ import annotations

from pathlib import Path
from typing import get_args

from scout_support import ENGINEER

from kit.scout import open_sandbox
from kit.scout.explore import Explorer, Kind, kind_of, references
from kit.scout.pipeline import build_unread_reason


def _tree(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, "utf-8")
    return root


def _explore(root: Path) -> Explorer:
    explorer = Explorer(open_sandbox(ENGINEER, root))
    explorer.explore()
    return explorer


NESTED = {
    # No root build file: the only seed is module/build.xml, so anything under the root-level
    # `src/` can be read only if a path was resolved against the wrong directory.
    "src/Wrong.java": "package wrong;\npublic class Wrong {}\n",
    "module/build.xml": '<project><javac srcdir="src"/></project>\n',
    "module/src/Thing.java": "package right;\npublic class Thing {}\n",
}


def test_a_nested_build_file_resolves_its_paths_against_its_own_directory(tmp_path: Path) -> None:
    explorer = _explore(_tree(tmp_path, NESTED))
    # The misattribution first: the unrelated root-level directory must not be read in its place.
    assert "src/Wrong.java" not in explorer.served
    assert "src/Wrong.java" not in explorer.queued
    assert "module/src/Thing.java" in explorer.served


def test_references_prefer_the_naming_files_directory_then_fall_back_to_the_root() -> None:
    files = ["src/Wrong.java", "module/build.xml", "module/src/Thing.java", "lib/a.jar"]
    text = '<javac srcdir="src"/>'
    assert references("module/build.xml", text, files) == ["module/src/Thing.java"]
    # Nothing under module/ matches `lib`, so the root is tried and answers.
    assert references("module/build.xml", "path=lib", files) == ["lib/a.jar"]
    # A root-level build file has an empty base: behaviour is the old one.
    assert references("build.xml", "src", files) == ["src/Wrong.java"]


def test_the_directory_rule_covers_every_path_token_file_not_only_build_names() -> None:
    files = ["src/Wrong.java", "app/conf/app.properties", "app/conf/src/Right.java"]
    assert references("app/conf/app.properties", "dir=src", files) == ["app/conf/src/Right.java"]


def test_a_name_seen_twice_is_queued_once_and_order_is_kept() -> None:
    files = ["module/src/A.java", "module/src/B.java", "lib/x.jar", "module/lib/y.jar"]
    text = "lib\nsrc\nlib\nlib/x.jar\nsrc\n"
    # `lib` resolves to module/lib (its own directory first); `lib/x.jar` is a root-only name.
    assert references("module/build.xml", text, files) == [
        "module/lib/y.jar",
        "module/src/A.java",
        "module/src/B.java",
        "lib/x.jar",
    ]


def test_a_class_is_still_found_by_suffix_from_any_directory() -> None:
    files = ["a/b/src/com/acme/Thing.java"]
    assert references("m/build.xml", "<c>com.acme.Thing</c>", files) == files


def test_a_traversing_or_absolute_looking_path_matches_nothing(tmp_path: Path) -> None:
    files = ["module/build.xml", "module/Thing.java", "module/src/Inner.java"]
    for text in (
        "module/src/../../etc/passwd",
        "src/../../../etc/passwd",
        "/etc/passwd",
        "../../outside.txt",
    ):
        assert references("module/build.xml", f"dir={text}\n", files) == [], text
    # The premise, pinned: a joined path is matched as written and never normalised. Normalising
    # `module/src/../Thing.java` would land on the listed `module/Thing.java`; it must not.
    assert references("module/build.xml", "src/../Thing.java", files) == []
    assert references("module/build.xml", "module/src/../Thing.java", files) == []
    # End to end, through the sandbox: a file outside the root is never read either.
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", "utf-8")
    root = _tree(
        tmp_path / "root",
        {
            "module/build.xml": "dir=../../outside.txt module/../../outside.txt /outside.txt\n",
            "module/src/Thing.java": "class Thing {}\n",
        },
    )
    explorer = _explore(root)
    assert set(explorer.served) == {"module/build.xml"}


GRADLE = {
    "build.gradle": (
        "plugins { id 'java' }\n"
        "sourceSets { main { java { srcDirs = ['src/main/java'] } } }\n"
        "// com.acme.App is the entry point\n"
    ),
    "src/main/java/com/acme/App.java": "package com.acme;\npublic class App {}\n",
    "src/main/java/Util.java": "class Util {}\n",
    "unrelated/Other.java": "class Other {}\n",
}


def test_a_gradle_only_project_yields_references(tmp_path: Path) -> None:
    root = _tree(tmp_path, GRADLE)
    explorer = _explore(root)
    assert "src/main/java/com/acme/App.java" in explorer.served
    assert "src/main/java/Util.java" in explorer.served
    assert "unrelated/Other.java" not in explorer.served


def test_gradle_kotlin_dsl_and_nested_modules_resolve_too(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {
            "src/Wrong.java": "class Wrong {}\n",
            "settings.gradle": "include 'module-a'\n",
            "module-a/build.gradle.kts": 'sourceSets["main"].java.srcDir("src")\n',
            "module-a/src/Right.java": "class Right {}\n",
        },
    )
    explorer = _explore(root)
    assert "module-a/src/Right.java" in explorer.served
    assert "src/Wrong.java" not in explorer.served


def test_gradle_is_a_kind_and_every_kind_is_countable() -> None:
    assert kind_of("build.gradle") == "gradle"
    assert kind_of("app/build.gradle.kts") == "gradle"
    assert kind_of("x.kts") == "other"

    class Stub:
        files = ("a.gradle",)
        served: dict[str, str] = {}  # noqa: RUF012
        stopped_by = None
        withheld = 0
        outside_root = 0

        def unread(self) -> dict[str, dict[str, int]]:
            return {"not_referenced": {kind: 1 for kind in get_args(Kind)}}

        def sandbox_refusals(self) -> tuple[()]:
            return ()

    reason = build_unread_reason(Stub(), dropped=(), not_shown=0)  # type: ignore[arg-type]
    for kind in get_args(Kind):
        assert f"1 {kind}" in reason
