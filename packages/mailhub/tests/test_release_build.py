"""Release bundles must contain every file named by their npm entry points."""

import json
from pathlib import Path

from pytest import MonkeyPatch

from scripts import build_release


def _node_source(path: Path, *, include_style: bool = True) -> None:
    (path / "dist").mkdir(parents=True)
    (path / "node_modules").mkdir()
    (path / "dist" / "obsolete.js").write_text("stale\n", encoding="utf-8")
    if include_style:
        (path / "src").mkdir()
        (path / "src" / "styles.css").write_text("body {}\n", encoding="utf-8")
    (path / "package.json").write_text(
        json.dumps(
            {
                "name": "@example/mailhub-ui",
                "main": "./dist/index.js",
                "exports": {
                    ".": {"types": "./dist/index.d.ts", "import": "./dist/index.js"},
                    "./styles.css": "./src/styles.css",
                },
            }
        ),
        encoding="utf-8",
    )


def _fake_npm(command: list[str], *, cwd: Path) -> tuple[int, str]:
    if "build" in command:
        (cwd / "dist").mkdir()
        (cwd / "dist" / "index.js").write_text("export {};\n", encoding="utf-8")
        (cwd / "dist" / "index.d.ts").write_text("export {};\n", encoding="utf-8")
    return 0, ""


def test_node_release_preserves_declared_entry_paths(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    source, target = tmp_path / "source", tmp_path / "release"
    _node_source(source)
    monkeypatch.setattr(build_release, "_tool", lambda _name: "npm")
    monkeypatch.setattr(build_release, "_run", _fake_npm)
    report = build_release.ReleaseReport()

    build_release.build_node_package(report, "ui", source, target)

    assert report.failed == []
    assert ("ui-tests", "skipped") in [(step.name, step.status) for step in report.steps]
    assert (target / "dist" / "index.js").is_file()
    assert (target / "dist" / "index.d.ts").is_file()
    assert not (target / "dist" / "obsolete.js").exists()
    assert (target / "src" / "styles.css").is_file()
    assert (target / "package.json").is_file()


def test_node_release_fails_when_an_export_is_missing(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    source, target = tmp_path / "source", tmp_path / "release"
    _node_source(source, include_style=False)
    monkeypatch.setattr(build_release, "_tool", lambda _name: "npm")
    monkeypatch.setattr(build_release, "_run", _fake_npm)
    report = build_release.ReleaseReport()

    build_release.build_node_package(report, "ui", source, target)

    assert [(step.name, step.status) for step in report.failed] == [("ui", "failed")]
    assert "./src/styles.css" in report.failed[0].detail


def test_missing_node_artifact_blocks_publish_even_after_full_gates() -> None:
    report = build_release.ReleaseReport()
    report.record("typescript-sdk", "skipped", "npm unavailable")

    assert "build step skipped: typescript-sdk" in build_release.publish_blockers(report, "full")


def test_dirty_or_unverified_git_state_blocks_publishing() -> None:
    assert build_release.provenance_blockers("a" * 40, False) == []
    assert "Git worktree is dirty" in build_release.provenance_blockers("a" * 40, True)
    assert "Git worktree status could not be verified" in build_release.provenance_blockers(
        "a" * 40, None
    )
    assert "Git commit is missing or invalid" in build_release.provenance_blockers(None, False)


def test_manifest_version_must_match_python_and_npm_packages(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
    npm = tmp_path / "package.json"
    npm.write_text(json.dumps({"version": "0.1.0"}), encoding="utf-8")

    assert build_release.version_blockers("0.1.0", pyproject, [npm]) == []
    assert "manifest version differs from Python package version" in build_release.version_blockers(
        "0.2.0", pyproject, [npm]
    )
    npm.write_text(json.dumps({"version": "0.2.0"}), encoding="utf-8")
    assert any(
        "manifest version differs from npm package" in blocker
        for blocker in build_release.version_blockers("0.1.0", pyproject, [npm])
    )
