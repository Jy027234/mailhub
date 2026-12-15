"""Synthetic authorized web release. No access to an installed workspace."""

import shutil
import subprocess
import sys
from pathlib import Path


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
