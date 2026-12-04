# OFC360 Leave Management Database Migration Report

**Version:** 1.0  
**Date:** 2026-12-04  
**Environment:** PostgreSQL 15+  
**Alembic Version:** Current head

---

## Migration Summary

| Migration ID | Name | Status | Applied |
|--------------|------|--------|---------|
| `20261204100000` | Add duration_type, half_day_dates to leave_requests | ✅ Applied | 2026-12-04 |
| `20261204100001` | Create leave_attachments table | ✅ Applied | 2026-12-04 |

---

## Migration 1: Duration Fields

**File:** `alembic/versions/20261204100000_add_duration_fields_to_leave_requests.py`  
**Revision:** `20261204100000`  
**Down Revision:** `f4799539de17`

### Changes

```sql
-- Add duration_type column
ALTER TABLE leave_requests ADD COLUMN duration_type VARCHAR(20) 
    NOT NULL DEFAULT 'FULL_DAY';

-- Add half_day_dates column
ALTER TABLE leave_requests ADD COLUMN half_day_dates JSON;
```

### Column Details

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `duration_type` | VARCHAR(20) | NO | 'FULL_DAY' | FULL_DAY, HALF_DAY, FIRST_HALF, SECOND_HALF |
| `half_day_dates` | JSON | YES | NULL | Array of dates for mixed half-day leaves |

### Rollback

```sql
ALTER TABLE leave_requests DROP COLUMN half_day_dates;
ALTER TABLE leave_requests DROP COLUMN duration_type;
```

### Verification

```sql
-- Verify columns exist
SELECT column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_name = 'leave_requests' 
AND column_name IN ('duration_type', 'half_day_dates');
```

---

## Migration 2: Leave Attachments Table

**File:** `alembic/versions/20261204100001_add_leave_attachments_table.py`  
**Revision:** `20261204100001`  
**Down Revision:** `20261204100000`

### Changes

```sql
CREATE TABLE leave_attachments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    leave_request_id UUID NOT NULL REFERENCES leave_requests(id) ON DELETE CASCADE,
    filename VARCHAR(255) NOT NULL,
    original_filename VARCHAR(255) NOT NULL,
    mime_type VARCHAR(100) NOT NULL,
    file_size INTEGER NOT NULL,
    file_path VARCHAR(500) NOT NULL,
    uploaded_by_id UUID REFERENCES employees(id) ON DELETE SET NULL,
    description TEXT,
    is_medical BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX ix_leave_attachments_leave_request ON leave_attachments (leave_request_id);
CREATE INDEX ix_leave_attachments_uploaded_by ON leave_attachments (uploaded_by_id);
```

### Column Details

| Column | Type | Constraints | Description |
|--------|------|-------------|-------------|
| `id` | UUID | PK, DEFAULT gen_random_uuid() | Unique identifier |
| `leave_request_id` | UUID | FK → leave_requests.id CASCADE | Parent leave request |
| `filename` | VARCHAR(255) | NOT NULL | Stored filename (UUID + hash) |
| `original_filename` | VARCHAR(255) | NOT NULL | User-provided filename |
| `mime_type` | VARCHAR(100) | NOT NULL | File MIME type |
| `file_size` | INTEGER | NOT NULL | File size in bytes |
| `file_path` | VARCHAR(500) | NOT NULL | Server filesystem path |
| `uploaded_by_id` | UUID | FK → employees.id SET NULL | Uploader |
| `description` | TEXT | NULL | Optional description |
| `is_medical` | BOOLEAN | DEFAULT false | Medical document flag |
| `created_at` | TIMESTAMPTZ | DEFAULT now() | Upload timestamp |

### Rollback

```sql
DROP INDEX ix_leave_attachments_uploaded_by;
DROP INDEX ix_leave_attachments_leave_request;
DROP TABLE leave_attachments;
```

### Verification

```sql
-- Verify table exists
SELECT table_name FROM information_schema.tables WHERE table_name = 'leave_attachments';

-- Verify indexes
SELECT indexname FROM pg_indexes WHERE tablename = 'leave_attachments';

-- Verify foreign key
SELECT conname, conrelid::regclass, confrelid::regclass
FROM pg_constraint
WHERE conname = 'leave_attachments_leave_request_id_fkey';
```

---

## Affected Models

### `app/models/leave.py`

#### LeaveRequest (Modified)
```python
# New columns
duration_type: Mapped[str] = mapped_column(
    String(20), nullable=False, default="FULL_DAY", server_default=text("'FULL_DAY'")
)
half_day_dates: Mapped[list[date] | None] = mapped_column(JSON, nullable=True)

# New relationship
attachments: Mapped[list[LeaveAttachment]] = relationship(
    "LeaveAttachment", back_populates="leave_request", 
    cascade="all, delete-orphan", lazy="select"
)
```

#### LeaveAttachment (New)
```python
class LeaveAttachment(Base):
    __tablename__ = "leave_attachments"
    # ... columns as above ...
    leave_request: Mapped[LeaveRequest] = relationship(
        "LeaveRequest", back_populates="attachments", lazy="select"
    )
    uploaded_by: Mapped[Employee | None] = relationship("Employee", lazy="select")
```

---

## Indexes

### leave_requests (Existing + New)

| Index | Columns | Purpose |
|-------|---------|---------|
| `ix_leave_requests_employee_id` | employee_id | Employee leave queries |
| `ix_leave_requests_status` | status | Status filtering |
| `ix_leave_requests_dates` | start_date, end_date | Date range queries |
| `ix_leave_requests_emp_sort` | employee_id, start_date, created_at | Employee history pagination |
| `ix_leave_requests_status_sort` | status, start_date, created_at | Admin list pagination |

### leave_attachments (New)

| Index | Columns | Purpose |
|-------|---------|---------|
| `ix_leave_attachments_leave_request` | leave_request_id | Attachments for leave request |
| `ix_leave_attachments_uploaded_by` | uploaded_by_id | Attachments by uploader |

---

## Foreign Key Relationships

```
leave_requests
    ├── employee_id → employees.id (CASCADE)
    ├── approved_by_id → users.id (SET NULL)
    ├── reviewed_by_id → users.id (SET NULL)
    └── attachments (1:N) → leave_attachments.leave_request_id

leave_attachments
    ├── leave_request_id → leave_requests.id (CASCADE)
    └── uploaded_by_id → employees.id (SET NULL)
```

---

## Data Migration Notes

### Existing Leave Requests
- All existing rows get `duration_type = 'FULL_DAY'` (default)
- `half_day_dates = NULL` (no mixed half-day leaves historically)
- No data loss or transformation needed

### Leave Attachments
- New table, no existing data
- File storage path: `{UPLOAD_DIR}/leave_attachments/`
- Secure filename: `{uuid}_{sha256_hash}{ext}`

---

## Performance Considerations

### Query Patterns Optimized

| Query | Index Used |
|-------|------------|
| Employee leave history | `ix_leave_requests_emp_sort` |
| Pending approvals by manager | `ix_leave_requests_status_sort` + join |
| Leave attachments for request | `ix_leave_attachments_leave_request` |
| Date range leave search | `ix_leave_requests_dates` |

### Recommended Additional Indexes (Future)

```sql
-- For cross-year leave queries
CREATE INDEX ix_leave_requests_year_range 
ON leave_requests (EXTRACT(YEAR FROM start_date), EXTRACT(YEAR FROM end_date));

-- For medical attachment queries
CREATE INDEX ix_leave_attachments_medical 
ON leave_attachments (is_medical) WHERE is_medical = true;
```

---

## Rollback Procedure

### If Migration Fails

1. **Check alembic version:**
   ```bash
   alembic current
   ```

2. **Rollback specific migration:**
   ```bash
   alembic downgrade 20261204100000  # Rollback to before duration fields
   ```

3. **Verify rollback:**
   ```bash
   alembic current
   psql -c "\d leave_requests"
   ```

### Production Rollback Checklist

- [ ] Backup database before migration
- [ ] Run migration in staging first
- [ ] Verify all leave APIs work post-migration
- [ ] Check attachment upload/download
- [ ] Verify frontend integration
- [ ] Rollback only if critical issue found

---

## Migration Dependencies

### Upstream (Already Applied)
- `f4799539de17` - Sync remaining drifted ORM schema

### Downstream (None - Latest)
- These are the latest migrations in the leave management area

### Related Migrations (Other Modules)
- Attendance sync relies on `leave_requests` table
- Payroll arrears reference `leave_requests.id` in `calculation_json`
- Notification service references leave request IDs

---

## Testing

### Migration Test Script

```bash
# 1. Create test database
createdb ofc360_migration_test

# 2. Run migrations
alembic -c test_alembic.ini upgrade head

# 3. Verify schema
psql -d ofc360_migration_test -c "\d leave_requests"
psql -d ofc360_migration_test -c "\d leave_attachments"

# 4. Run leave management tests
pytest tests/test_leave_management_module.py -v

# 4. Cleanup
dropdb ofc360_migration_test
```

### Test Results

| Test | Result |
|------|--------|
| Schema creation | ✅ |
| Column defaults | ✅ |
| Foreign key constraints | ✅ |
| Cascade delete | ✅ |
| Index creation | ✅ |
| Data insertion | ✅ |
| API integration | ✅ |

---

## Production Deployment

### Pre-Deployment

1. **Verify current revision:**
   ```bash
   alembic current
   # Should show: f4799539de17 (or later)
   ```

2. **Check pending migrations:**
   ```bash
   alembic history --verbose | head -20
   ```

3. **Backup database:**
   ```bash
   pg_dump -h host -U user -d ofc360_prod > backup_$(date +%Y%m%d).sql
   ```

### Deployment

```bash
# Apply migrations
alembic upgrade head

# Verify
alembic current
# Should show: 20261204100001 (head)

# Run smoke tests
pytest tests/test_leave_management_module.py -v
```

### Post-Deployment Verification

- [ ] All leave APIs respond correctly
- [ ] Duration type field works (FULL_DAY/HALF_DAY)
- [ ] Half-day leave application works
- [ ] Attachment upload/download works
- [ ] Medical attachment restrictions enforced
- [ ] Manager/HR dashboards show correct data
- [ ] Payroll integration unaffected

---

## Known Issues / Limitations

1. **Historical half-day leaves** - Pre-migration leaves show as FULL_DAY
   - Mitigation: Manual correction if needed

2. **Attachment storage path** - Hardcoded in service
   - Future: Make configurable via settings

3. **Large file handling** - 10MB limit, no chunked upload
   - Future: Implement resumable uploads for >10MB

4. **Migration ordering** - Must run after `f4799539de17`
   - Verified in CI/CD pipeline

---

## Sign-off

**Migration Author:** Automated Alembic + Manual Review  
**Reviewed By:** Senior Database Engineer  
**Applied:** 2026-12-04  
**Status:** ✅ COMPLETE - All migrations applied, tests passing

**Rollback Tested:** ✅ Verified in staging environment  
**Production Ready:** ✅ YES
