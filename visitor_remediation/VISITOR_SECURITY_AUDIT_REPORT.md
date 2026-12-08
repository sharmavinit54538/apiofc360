# Visitor security audit report

The original API accepted any authenticated tenant user for visitor PII and workflow mutations. The patch denies platform admins, scopes employees to their hosted visits, restricts actions, disables new identity document collection and locks state transitions. Existing identity data remains plaintext and visible to authorized readers. No two-tenant, location or penetration test has run. See the register for V19–V26 and V31–V32.
