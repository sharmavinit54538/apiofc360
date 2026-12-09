# Visitor Data Privacy Report

- `id_proof_type` and `id_proof_number` have been removed from `VisitorResponse` (VIS-02).
- `create_visitor` and `update_visitor` reject new `id_proof_type` / `id_proof_number` collection with HTTP 422.
- `AuditLog` entries (`VISITOR_REGISTERED`, `VISITOR_UPDATED`, `VISITOR_CANCELLED`, `VISITOR_CHECKED_IN`, `VISITOR_CHECKED_OUT`) do not log `id_proof_number` or `contact` values.
