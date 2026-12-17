"""Synthetic offline releases. No access to an installed workspace."""

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def test_prebuilt_ui_detects_missing_and_changed_assets(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    verifier = scripts / "verify_web.py"
    shutil.copy(
        Path(__file__).resolve().parents[1] / "scripts" / verifier.name, verifier
    )
    root = tmp_path / "local_host" / "web_dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(
        '<script src="/workspace/assets/app.js"></script>', encoding="ascii"
    )
    command = [sys.executable, "-I", "-B", str(verifier)]
    assert subprocess.run(command, capture_output=True).returncode != 0
    asset = root / "assets" / "app.js"
    asset.write_text("original", encoding="ascii")
    digest = subprocess.check_output(command, text=True).strip()
    assert len(digest) == 64
    subprocess.run([*command, digest], check=True)
    asset.write_text("changed", encoding="ascii")
    assert subprocess.run([*command, digest], capture_output=True).returncode != 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop installer")
def test_private_agentctl_cache_is_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Let Windows PowerShell load its own modules when pytest runs under pwsh.
    monkeypatch.delenv("PSModulePath", raising=False)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    installer = scripts / "install_frontdesk.ps1"
    shutil.copy(
        Path(__file__).resolve().parents[1] / "scripts" / installer.name, installer
    )
    source = tmp_path / "source"
    source.mkdir()
    version = "1.2.3+private.4"
    wheel = source / f"agentctl_core-{version}-py3-none-any.whl"
    wheel.write_bytes(b"synthetic")
    lock = tmp_path / "agentctl.lock.json"
    pin = dict(
        version=version,
        wheel=wheel.name,
        sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
    )
    lock.write_text(json.dumps(pin), encoding="ascii")
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(installer),
        "-VerifyOnly",
        "-OfflineOnly",
    ]
    seed = [*command, "-ReleaseDirectory", str(source)]
    assert subprocess.run(command, capture_output=True).returncode != 0
    subprocess.run(seed, check=True)
    cached = tmp_path / "data" / "runtime" / f"release-{version}" / wheel.name
    assert cached.read_bytes() == wheel.read_bytes()
    assert (
        subprocess.run(
            [*command, "-ReleaseDirectory", str(scripts)], capture_output=True
        ).returncode
        != 0
    )
    wheel.write_bytes(b"modified")
    assert subprocess.run(seed, capture_output=True).returncode != 0
    subprocess.run(command, check=True)
    wheel.write_bytes(b"synthetic")
    cached.write_bytes(b"conflict")
    assert subprocess.run(seed, capture_output=True).returncode != 0
    assert cached.read_bytes() == b"conflict"
    assert subprocess.run(command, capture_output=True).returncode != 0
    cached.write_bytes(b"synthetic")
    lock.write_text(json.dumps({**pin, "wheel": "../other.whl"}), encoding="ascii")
    assert subprocess.run(command, capture_output=True).returncode != 0
