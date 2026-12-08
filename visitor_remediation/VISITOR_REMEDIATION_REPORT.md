# Visitor remediation report

Changed `app/api/v1/visitors.py`: actor scope, action permissions, host validation, timezone input validation, cancellation preservation, row locks, bounded search and inclusive date-to filtering. Added focused tests. All are partial until database-backed verification. No unrelated source was changed by this package.
