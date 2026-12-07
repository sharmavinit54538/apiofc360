"""Apply the OFC360 AI Leave patch without overwriting divergent local files."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def canonical(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def digest(data: bytes) -> str:
    return hashlib.sha256(canonical(data)).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check every file without writing")
    args = parser.parse_args()
    root = Path.cwd().resolve()
    package = Path(__file__).resolve().parent
    if not (root / "app" / "main.py").is_file() or not (root / "alembic.ini").is_file():
        print("ERROR: Run from the apiofc360 repository root.", file=sys.stderr)
        return 2
    manifest = json.loads((package / "PATCH_MANIFEST.json").read_text(encoding="utf-8"))
    replacements: list[tuple[Path, bytes, bytes | None]] = []
    conflicts: list[str] = []
    for entry in manifest["files"]:
        relative = Path(entry["path"])
        if relative.is_absolute() or ".." in relative.parts:
            conflicts.append(f"Unsafe path: {relative}")
            continue
        target = (root / relative).resolve()
        if not target.is_relative_to(root):
            conflicts.append(f"Path escapes repository: {relative}")
            continue
        bundled = (package / "files" / relative).resolve()
        if not bundled.is_relative_to((package / "files").resolve()) or not bundled.is_file():
            conflicts.append(f"Missing package file: {relative}")
            continue
        desired = bundled.read_bytes()
        if digest(desired) != entry["target_sha256"]:
            conflicts.append(f"Package checksum mismatch: {relative}")
            continue
        original = target.read_bytes() if target.is_file() else None
        current = digest(original) if original is not None else None
        if current == entry["target_sha256"]:
            continue
        if current != entry["source_sha256"]:
            conflicts.append(f"Local file differs from expected source: {relative}")
            continue
        if original is not None and b"\r\n" in original:
            desired = canonical(desired).replace(b"\n", b"\r\n")
        replacements.append((target, desired, original))
    if conflicts:
        for item in conflicts:
            print("CONFLICT:", item, file=sys.stderr)
        print("No files were changed.", file=sys.stderr)
        return 1
    if args.check:
        print(f"Compatible: {len(replacements)} file(s) would change; {len(manifest['files']) - len(replacements)} already applied.")
        return 0
    if not replacements:
        print("Patch already applied; no files changed.")
        return 0
    backup_root = root / ".ai_leave_patch_backups" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    staged: list[tuple[Path, Path, bytes | None]] = []
    changed: list[tuple[Path, bytes | None]] = []
    try:
        for target, desired, original in replacements:
            relative = target.relative_to(root)
            if original is not None:
                backup = backup_root / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                backup.write_bytes(original)
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(target.name + ".ai_leave_patch_tmp")
            if temp.exists():
                raise RuntimeError(f"Temporary patch file already exists: {relative}")
            temp.write_bytes(desired)
            staged.append((target, temp, original))
        for target, temp, original in staged:
            os.replace(temp, target)
            changed.append((target, original))
    except Exception as exc:
        for target, original in reversed(changed):
            if original is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(original)
        print(f"ERROR: Patch failed and changed files were restored: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    finally:
        for _, temp, _ in staged:
            temp.unlink(missing_ok=True)
    print(f"Applied {len(changed)} file(s). Backups: {backup_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
