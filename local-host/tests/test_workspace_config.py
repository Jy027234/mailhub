"""Guard the Windows workspace and the direct host entrypoint against public secrets."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from local_host.config import HostSettings

_ROOT = Path(__file__).resolve().parents[1]
_TOKEN = "MAILHUB_HOST_SERVICE_TOKEN"
_SECRET = "HOST_ENCRYPTION_SECRET"
_EXAMPLES = dict(
    line.split("=", 1)
    for line in (_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    if line.startswith((_TOKEN + "=", _SECRET + "="))
)


@pytest.mark.parametrize("name", [_TOKEN, _SECRET])
def test_host_rejects_public_secret(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_TOKEN, "t" * 40)
    monkeypatch.setenv(_SECRET, "s" * 40)
    monkeypatch.setenv(name, _EXAMPLES[name])
    with pytest.raises(ValueError, match=name) as error:
        HostSettings.from_env()
    assert _EXAMPLES[name] not in str(error.value)


@pytest.mark.skipif(os.name != "nt", reason="Windows workspace scripts")
@pytest.mark.parametrize("script", ["install_workspace.ps1", "start_product.ps1"])
@pytest.mark.parametrize("name", [_TOKEN, _SECRET])
def test_workspace_rejects_public_secret(
    tmp_path: Path, name: str, script: str
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for filename in (script, "load_env.ps1"):
        shutil.copy(_ROOT / "scripts" / filename, scripts)
    config = tmp_path / ".env"
    original = "".join(f"{key}={value}\n" for key, value in _EXAMPLES.items())
    config.write_text(original, encoding="ascii")
    db = tmp_path / "data" / "local_host.db"
    db.parent.mkdir()
    db.write_bytes(b"existing")
    env = dict(os.environ)
    env.pop(name, None)
    env[_SECRET if name == _TOKEN else _TOKEN] = "private" * 6
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-File", str(scripts / script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert name.encode() in result.stderr and b"public example" in result.stderr
    assert _EXAMPLES[name].encode() not in result.stderr
    assert b"private" * 6 not in result.stderr
    assert config.read_text(encoding="ascii") == original
    assert db.read_bytes() == b"existing"
    assert not (db.parent / "runtime" / "workspace" / "ready").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows workspace scripts")
def test_loader_preserves_process_overrides(tmp_path: Path) -> None:
    shutil.copy(_ROOT / "scripts" / "load_env.ps1", tmp_path)
    (tmp_path / ".env").write_text(
        f"{_TOKEN}={_EXAMPLES[_TOKEN]}\n{_SECRET}={'s' * 40}\n", encoding="ascii"
    )
    env = dict(os.environ)
    env.pop(_SECRET, None)
    env[_TOKEN] = "t" * 40
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-Command",
            """
            $ErrorActionPreference = 'Stop'
            & ./load_env.ps1 -EnvFile ./.env -ValidateHostSecrets -CheckOnly
            if ($env:HOST_ENCRYPTION_SECRET) { exit 1 }
            & ./load_env.ps1 -EnvFile ./.env -ValidateHostSecrets
            if ($env:MAILHUB_HOST_SERVICE_TOKEN -ne ('t' * 40)) { exit 2 }
            if ($env:HOST_ENCRYPTION_SECRET -ne ('s' * 40)) { exit 3 }
            """,
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=15,
    )
