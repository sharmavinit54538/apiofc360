# OFC360 AI Leave Assistant patch (L28–L33)

Run from the `apiofc360` repository root:

```powershell
python "<extracted-folder>\apply_ai_leave_L28_L33.py" --check
python "<extracted-folder>\apply_ai_leave_L28_L33.py"
python -m pytest tests/test_ai_leave_assistant_hardening.py -q
```

The installer requires exact source hashes from repository revision `387a880` for changed AI Leave files, or recognizes files that already match the packaged target hashes. It refuses divergent files and never runs database migrations. It writes backups under `.ai_leave_patch_backups` before replacing any file. The ZIP contains only AI Leave files, a manifest, a Git patch, reports, and the installer. The reference archive `apiofc360-main(4).zip` was not present; compatibility was checked against a clean Git archive of the declared source revision.

The current workspace has later changes from other work. Do not use `Expand-Archive -Force` into a previously modified extraction folder without checking its contents; use a fresh extraction folder. `--check` is safe and reports compatibility before any write.
