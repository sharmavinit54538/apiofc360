# Visitor frontend integration handoff

Canonical seven route shapes and legacy response models are retained. `DELETE /{visitor_id}` now cancels a scheduled visit and retains its row; other states return 409. Contact must be a bounded phone-like string. `scheduled_at` must carry an offset. Identity document fields are rejected on create/update. Employee reads are limited to own hosted visits. Approval, categories, pass, dashboard and export endpoints are unavailable.
