#!/bin/sh
set -eu
[ "$(git rev-parse HEAD)" = '86eadde763f26ef9bd6fa53997e4f41ec8c435c7' ]
git apply --check "$(dirname "$0")/visitor_phase2_remediation.patch"
if [ "${1:-}" = '--apply' ]; then git apply "$(dirname "$0")/visitor_phase2_remediation.patch"; fi
