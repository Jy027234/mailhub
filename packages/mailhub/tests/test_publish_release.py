"""The publisher must validate an approved bundle before any network command."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from pytest import CaptureFixture, MonkeyPatch, fixture

from scripts import publish_release


@fixture(autouse=True)
def approved_targets(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv(
        "MAILHUB_PUBLISH_PYTHON_REPOSITORY_URL", "https://packages.internal.example/python/"
    )
    monkeypatch.setenv("MAILHUB_PUBLISH_NPM_REGISTRY_URL", "https://packages.internal.example/npm/")


def _bundle(root: Path) -> Path:
    files = {
        "python/mailhub-0.1.0-py3-none-any.whl": b"wheel",
        "python/mailhub-0.1.0.tar.gz": b"sdist",
        "ui/package.json": json.dumps(
            {
                "name": "@fyjtech/mailhub-ui",
                "version": "0.1.0",
                "main": "./dist/index.js",
                "private": False,
            }
        ).encode(),
        "ui/dist/index.js": b"ui",
        "typescript-sdk/package.json": json.dumps(
            {
                "name": "@fyjtech/mailhub-client",
                "version": "0.1.0",
                "main": "./dist/index.js",
                "private": False,
            }
        ).encode(),
        "typescript-sdk/dist/index.js": b"sdk",
        "sbom.cdx.json": b"{}",
    }
    artifacts = []
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        artifacts.append({"path": name, "size": len(data), "sha256": publish_release._sha256(path)})
    manifest = {
        "schema": publish_release.MANIFEST_SCHEMA,
        "package": "mailhub",
        "version": "0.1.0",
        "publishable": True,
        "publish_blockers": [],
        "gates": "full",
        "git_commit": "a" * 40,
        "git_dirty": False,
        "steps": [{"name": name, "status": "ok"} for name in publish_release.REQUIRED_STEPS],
        "artifacts": artifacts,
        "sbom": {
            "path": "sbom.cdx.json",
            "sha256": publish_release._sha256(root / "sbom.cdx.json"),
        },
    }
    path = root / "release-manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _args(manifest: Path, *extra: str) -> list[str]:
    return [
        "--manifest",
        str(manifest),
        "--approved-by",
        "release-owner",
        "--approval-manifest-sha256",
        publish_release._sha256(manifest),
        "--python-repository-url",
        "https://packages.internal.example/python/",
        "--npm-registry-url",
        "https://packages.internal.example/npm/",
        *extra,
    ]


def test_dry_run_previews_argv_without_upload(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    manifest = _bundle(tmp_path)
    monkeypatch.setattr(
        "scripts.publish_release.subprocess.run",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("upload")),
    )

    assert publish_release.main(_args(manifest)) == 0
    output = capsys.readouterr().out
    assert "dry run; no upload attempted" in output
    assert "--repository-url" in output
    assert "--ignore-scripts" in output


def test_rejects_tampering_public_registry_and_failed_gate(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    manifest = _bundle(tmp_path)
    monkeypatch.setattr(
        "scripts.publish_release.subprocess.run",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("upload")),
    )
    assert publish_release.main(_args(manifest)[:-1] + ["https://registry.npmjs.org/"]) == 2
    assert publish_release.main(_args(manifest)[:-1] + ["https://other.example/npm/"]) == 2
    monkeypatch.delenv("MAILHUB_PUBLISH_NPM_REGISTRY_URL")
    assert publish_release.main(_args(manifest)) == 2
    monkeypatch.setenv("MAILHUB_PUBLISH_NPM_REGISTRY_URL", "https://packages.internal.example/npm/")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["steps"][0]["status"] = "skipped"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert publish_release.main(_args(manifest)) == 2
    data["steps"][0]["status"] = "ok"
    data["artifacts"][0]["path"] = "../outside.whl"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert publish_release.main(_args(manifest)) == 2
    data["artifacts"][0]["path"] = "python/mailhub-0.1.0-py3-none-any.whl"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "ui" / "dist" / "index.js").write_text("tampered", encoding="utf-8")
    assert publish_release.main(_args(manifest)) == 2


def test_rejects_missing_or_dirty_git_provenance(tmp_path: Path) -> None:
    manifest = _bundle(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["git_dirty"] = True
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert publish_release.main(_args(manifest)) == 2
    data["git_dirty"] = False
    data["git_commit"] = None
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert publish_release.main(_args(manifest)) == 2


def test_execute_reports_partial_success_and_stops(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    manifest = _bundle(tmp_path)
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(returncode=0 if len(commands) == 1 else 7)

    monkeypatch.setattr("scripts.publish_release.importlib.util.find_spec", lambda _name: object())
    monkeypatch.setattr("scripts.publish_release.shutil.which", lambda _name: "npm")
    monkeypatch.setattr("scripts.publish_release.subprocess.run", fake_run)

    assert publish_release.main(_args(manifest, "--execute")) == 3
    assert len(commands) == 2
    assert commands[0][1:4] == ["-m", "twine", "upload"]
    assert commands[1][1] == "publish"
    assert "earlier successful uploads may require manual reconciliation" in capsys.readouterr().out


def test_execute_reports_success_only_after_all_commands(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    manifest = _bundle(tmp_path)
    calls = []
    monkeypatch.setattr("scripts.publish_release.importlib.util.find_spec", lambda _name: object())
    monkeypatch.setattr("scripts.publish_release.shutil.which", lambda _name: "npm")

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("scripts.publish_release.subprocess.run", fake_run)

    assert publish_release.main(_args(manifest, "--execute")) == 0
    assert len(calls) == 3
