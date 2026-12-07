# Rollback

The installer stores exact pre-application bytes under `.ai_leave_patch_backups/<UTC timestamp>/` in the repository. Restore each backed-up file to its matching repository-relative path after stopping the API workers. Files absent before installation should be removed only if the manifest marks their source hash as null. Run the AI Leave tests again after rollback. No migration or data change is part of this package.

The Git patch uses `387a880` as its source revision. A repository based on that revision can also reverse the applied patch with `git apply -R` after checking for subsequent changes. Never reverse over newer edits without inspecting them.
