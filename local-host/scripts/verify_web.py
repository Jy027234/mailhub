"""Hash the complete prebuilt UI, including paths, for authorized offline releases."""

import hashlib
import re
import stat
import sys
from pathlib import Path


def web_digest(root: Path) -> str:
    digest = hashlib.sha256()
    names = set()
    for entry in [root, *sorted(root.rglob("*"), key=lambda p: p.as_posix())]:
        info = entry.lstat()
        if (
            entry.is_symlink()
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Unexpected link in workspace UI")
        if entry.is_dir():
            continue
        name = entry.relative_to(root).as_posix()
        names.add(name)
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(entry.read_bytes()).digest())
    html = (root / "index.html").read_text(encoding="utf-8")
    assets = re.findall(r"""(?:src|href)=["']/workspace/(assets/[^"']+)["']""", html)
    if not any(name.endswith(".js") for name in assets) or not names.issuperset(assets):
        raise ValueError("Incomplete workspace UI: missing JavaScript entry or assets")
    return digest.hexdigest()


if __name__ == "__main__":
    actual = web_digest(Path(__file__).resolve().parents[1] / "local_host" / "web_dist")
    if len(sys.argv) > 1 and actual != sys.argv[1].lower():
        raise SystemExit("Workspace UI SHA-256 mismatch. Restore the authorized build.")
    print(actual)
