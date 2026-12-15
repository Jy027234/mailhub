"""Verify and publish an approved MailHub bundle to explicit internal registries."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

MANIFEST_SCHEMA = "mailhub.release_manifest.v1"
PUBLIC_HOSTS = {"pypi.org", "test.pypi.org", "upload.pypi.org", "npmjs.com", "npmjs.org"}
PACKAGE_NAMES = {"ui": "@fyjtech/mailhub-ui", "typescript-sdk": "@fyjtech/mailhub-client"}
REQUIRED_STEPS = {
    "pytest",
    "ruff-format",
    "ruff-check",
    "mypy",
    "import-boundaries",
    "secret-scan",
    "openapi-export",
    "migration-contracts",
    "provenance",
    "license-gate",
    "helm-chart",
    "ui-browser-a11y",
    "external-review-pack",
    "python-dist",
    "typescript-sdk",
    "ui",
    "ui-tests",
    "sbom",
}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _refuse(reasons: list[str]) -> int:
    print("publish refused:")
    for reason in reasons:
        print("  - " + reason)
    return 2


def _internal_url(value: str, label: str, reasons: list[str]) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        parsed = urlsplit("")
        host, port = None, None
    if (
        parsed.scheme != "https"
        or not host
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(char.isspace() for char in value)
    ):
        reasons.append(label + " must be an HTTPS URL without credentials, query or fragment")
    elif host.lower().rstrip(".") in PUBLIC_HOSTS or any(
        host.lower().rstrip(".").endswith("." + public) for public in PUBLIC_HOSTS
    ):
        reasons.append(
            label + " points to a public registry; only internal registries are approved"
        )
    return value


def _collect_entries(value: object, declared: set[str]) -> None:
    if isinstance(value, str) and value.startswith("./"):
        declared.add(value[2:])
    elif isinstance(value, dict):
        for nested in value.values():
            _collect_entries(nested, declared)


def _validate_manifest(manifest: object, release_dir: Path, reasons: list[str]) -> list[Path]:
    if not isinstance(manifest, dict):
        reasons.append("manifest must be a JSON object")
        return []
    if manifest.get("schema") != MANIFEST_SCHEMA:
        reasons.append("unexpected manifest schema")
    if manifest.get("package") != "mailhub":
        reasons.append("unexpected package name")
    version = manifest.get("version")
    if (
        not isinstance(version, str)
        or re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]*", version) is None
    ):
        reasons.append("invalid release version")
    if manifest.get("publishable") is not True:
        reasons.extend(
            str(item) for item in manifest.get("publish_blockers") or ["publishable=false"]
        )
    if manifest.get("publish_blockers") != []:
        reasons.append("publish blockers are present or missing")
    if manifest.get("gates") != "full":
        reasons.append("release gates were not run in full")
    commit = manifest.get("git_commit")
    if (
        not isinstance(commit, str)
        or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) is None
    ):
        reasons.append("Git commit is missing or invalid")
    if manifest.get("git_dirty") is not False:
        reasons.append("Git worktree was dirty or its status was not verified")
    steps = manifest.get("steps")
    if not isinstance(steps, list) or any(
        not isinstance(step, dict) or step.get("status") == "failed" for step in steps
    ):
        reasons.append("build steps are missing or failed")
    else:
        passed = {step.get("name") for step in steps if step.get("status") == "ok"}
        if not REQUIRED_STEPS.issubset(passed):
            reasons.append("required release gates/build steps did not pass")

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        reasons.append("artifact list is missing or empty")
        return []
    seen: set[str] = set()
    python_files: list[Path] = []
    release_root = release_dir.resolve()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            reasons.append("invalid artifact record")
            continue
        name = artifact.get("path")
        if not isinstance(name, str) or not name or "\\" in name:
            reasons.append("invalid artifact path")
            continue
        relative = Path(name)
        if relative.is_absolute() or any(part in {".", "..", ""} for part in name.split("/")):
            reasons.append("unsafe artifact path: " + name)
            continue
        if name in seen:
            reasons.append("duplicate artifact path: " + name)
            continue
        seen.add(name)
        item = release_dir / relative
        if (
            item.is_symlink()
            or not item.is_file()
            or not item.resolve().is_relative_to(release_root)
        ):
            reasons.append("artifact missing or unsafe: " + name)
            continue
        size = artifact.get("size")
        digest = artifact.get("sha256")
        if type(size) is not int or size < 0 or item.stat().st_size != size:
            reasons.append("artifact size mismatch: " + name)
        if (
            not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or _sha256(item) != digest
        ):
            reasons.append("artifact digest mismatch: " + name)
        if name.startswith("python/") and relative.parent == Path("python"):
            python_files.append(item)
        elif not (
            name.startswith("ui/") or name.startswith("typescript-sdk/") or name == "sbom.cdx.json"
        ):
            reasons.append("unexpected artifact location: " + name)

    actual = {
        item.relative_to(release_dir).as_posix()
        for item in release_dir.rglob("*")
        if item.is_file() and item != release_dir / "release-manifest.json"
    }
    if actual != seen:
        reasons.append("artifact inventory differs from bundle files")
    if (
        len(python_files) != 2
        or sum(path.name.endswith(".whl") for path in python_files) != 1
        or sum(path.name.endswith(".tar.gz") for path in python_files) != 1
    ):
        reasons.append("expected one Python wheel and one sdist")
    if isinstance(version, str):
        for path in python_files:
            if not path.name.startswith("mailhub-" + version):
                reasons.append("Python artifact version mismatch: " + path.name)
    for folder, expected_name in PACKAGE_NAMES.items():
        package_path = release_dir / folder / "package.json"
        if (
            not package_path.is_file()
            or package_path.relative_to(release_dir).as_posix() not in seen
        ):
            reasons.append(folder + " package.json missing from inventory")
            continue
        try:
            package = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            reasons.append(folder + " package.json is invalid")
            continue
        if (
            package.get("name") != expected_name
            or package.get("version") != version
            or package.get("private") is not False
        ):
            reasons.append(folder + " package identity/version is invalid")
        if not any(name.startswith(folder + "/dist/") for name in seen):
            reasons.append(folder + " compiled dist is missing")

        declared: set[str] = set()
        for field in ("main", "module", "types", "exports"):
            _collect_entries(package.get(field), declared)
        if not declared:
            reasons.append(folder + " package entry points are missing")
        for entry in declared:
            if "\\" in entry or any(part in {"", ".", ".."} for part in entry.split("/")):
                reasons.append(folder + " package entry point is unsafe: " + entry)
            elif folder + "/" + entry not in seen:
                reasons.append(folder + " package entry point is missing: " + entry)
    sbom = manifest.get("sbom")
    sbom_digest = next(
        (
            a.get("sha256")
            for a in artifacts
            if isinstance(a, dict) and a.get("path") == "sbom.cdx.json"
        ),
        None,
    )
    if (
        not isinstance(sbom, dict)
        or sbom.get("path") != "sbom.cdx.json"
        or sbom.get("sha256") != sbom_digest
        or sbom_digest is None
    ):
        reasons.append("SBOM reference is missing or inconsistent")
    return sorted(python_files)


def _commands(
    release_dir: Path, python_files: list[Path], python_url: str, npm_url: str, npm: str
) -> list[tuple[str, list[str]]]:
    return [
        (
            "python",
            [
                sys.executable,
                "-m",
                "twine",
                "upload",
                "--non-interactive",
                "--repository-url",
                python_url,
                *(str(path) for path in python_files),
            ],
        ),
        (
            "ui",
            [npm, "publish", str(release_dir / "ui"), "--registry", npm_url, "--ignore-scripts"],
        ),
        (
            "typescript-sdk",
            [
                npm,
                "publish",
                str(release_dir / "typescript-sdk"),
                "--registry",
                npm_url,
                "--ignore-scripts",
            ],
        ),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish a MailHub release bundle to internal registries."
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--approved-by", required=True)
    parser.add_argument("--approval-manifest-sha256", required=True)
    parser.add_argument("--python-repository-url", required=True)
    parser.add_argument("--npm-registry-url", required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)

    manifest_path = args.manifest.resolve()
    if not manifest_path.is_file():
        return _refuse(["manifest not found: " + str(manifest_path)])
    reasons: list[str] = []
    manifest_digest = _sha256(manifest_path)
    if (
        not re.fullmatch(r"[0-9a-f]{64}", args.approval_manifest_sha256)
        or manifest_digest != args.approval_manifest_sha256
    ):
        reasons.append("approved manifest SHA-256 does not match")
    if not args.approved_by.strip():
        reasons.append("--approved-by must name the release approver")
    python_url = _internal_url(args.python_repository_url, "Python repository", reasons)
    npm_url = _internal_url(args.npm_registry_url, "npm registry", reasons)
    for label, actual, variable in (
        ("Python repository", python_url, "MAILHUB_PUBLISH_PYTHON_REPOSITORY_URL"),
        ("npm registry", npm_url, "MAILHUB_PUBLISH_NPM_REGISTRY_URL"),
    ):
        allowed = os.environ.get(variable)
        if not allowed or actual != allowed:
            reasons.append(label + " is not the exact deployment-approved URL (" + variable + ")")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _refuse(reasons + ["manifest is not valid JSON"])
    release_dir = manifest_path.parent
    python_files = _validate_manifest(manifest, release_dir, reasons)
    if reasons:
        return _refuse(reasons)
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if args.execute and (importlib.util.find_spec("twine") is None or npm is None):
        return _refuse(["Twine and npm must both be installed before publishing"])
    npm = npm or "npm"
    commands = _commands(release_dir, python_files, python_url, npm_url, npm)
    print("release     : " + str(manifest["version"]))
    print("manifest sha: " + manifest_digest)
    print("approved by : " + args.approved_by.strip())
    print("python repo : " + python_url)
    print("npm registry: " + npm_url)
    for name, command in commands:
        print(name + " argv: " + json.dumps(command))
    if not args.execute:
        print("dry run; no upload attempted")
        return 0
    published: list[str] = []
    for name, command in commands:
        try:
            result = subprocess.run(
                command, cwd=release_dir, check=False, capture_output=True, text=True
            )
        except OSError as error:
            print("publish failed at " + name + ": " + type(error).__name__)
            if published:
                print("already published: " + ", ".join(published))
                print("reconcile registry state before retrying")
            return 3
        if result.returncode != 0:
            print("publish failed at " + name + "; exit code " + str(result.returncode))
            if published:
                print("already published: " + ", ".join(published))
            print(
                "earlier successful uploads may require manual reconciliation; do not blindly retry"
            )
            return 3
        published.append(name)
        print("published: " + name)
    print("publish completed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
