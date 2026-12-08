param([switch]$Apply)
$ErrorActionPreference = 'Stop'
if ((git rev-parse HEAD).Trim() -ne '86eadde763f26ef9bd6fa53997e4f41ec8c435c7') { throw 'Audited Git baseline mismatch' }
git apply --check (Join-Path $PSScriptRoot 'visitor_remediation.patch')
if ($LASTEXITCODE -ne 0) { throw 'Patch incompatible' }
if ($Apply) { git apply (Join-Path $PSScriptRoot 'visitor_remediation.patch'); if ($LASTEXITCODE -ne 0) { throw 'Patch apply failed' } }
