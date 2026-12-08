param([switch]$Apply)
if ((git rev-parse HEAD).Trim() -ne '86eadde763f26ef9bd6fa53997e4f41ec8c435c7') { throw 'Baseline mismatch' }
git apply --check (Join-Path $PSScriptRoot 'visitor_phase2_remediation.patch')
if ($LASTEXITCODE -ne 0) { throw 'Patch incompatible' }
if ($Apply) { git apply (Join-Path $PSScriptRoot 'visitor_phase2_remediation.patch') }
