"""Build the requested AI Leave patch archive from the current workspace."""
from __future__ import annotations

import hashlib
import json
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT / "OFC360_AI_leave_L28_L33_patch"
BASE = "387a880"
FILES = [
    "app/api/v1/ai_hub/leave_assistant.py",
    "app/api/v1/ai_leave.py",
    "app/repositories/ai_leave_repository.py",
    "app/routers/leave_assistant.py",
    "app/schemas/ai_leave.py",
    "app/services/ai_leave_service.py",
    "app/services/leave_assistant_access.py",
    "tests/test_ai_leave_assistant_hardening.py",
]


def sha(data: bytes) -> str:
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True).stdout


def main() -> None:
    manifest = {"source_revision": BASE, "files": []}
    for relative in FILES:
        source = git("show", f"{BASE}:{relative}")
        target = (ROOT / relative).read_bytes()
        destination = PACKAGE / "files" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(target)
        manifest["files"].append({
            "path": relative,
            "source_sha256": sha(source),
            "target_sha256": sha(target),
        })
    (PACKAGE / "PATCH_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (PACKAGE / "AI_LEAVE_L28_L33.patch").write_bytes(
        git("diff", "--no-ext-diff", BASE, "--", *FILES)
    )
    zip_path = ROOT.parent / "OFC360_AI_leave_L28_L33_patch.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(PACKAGE.rglob("*")):
            if item.is_file() and "__pycache__" not in item.parts:
                archive.write(item, item.relative_to(PACKAGE))
    print(zip_path)


if __name__ == "__main__":
    main()
