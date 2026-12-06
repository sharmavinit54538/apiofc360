"""Bound PostgreSQL membership query parameters without changing transaction scope."""
from sqlalchemy import any_, bindparam
from sqlalchemy.dialects.postgresql import ARRAY

ARRAY_THRESHOLD = 1000


def bulk_membership(session, column, values):
    """Preserve IN semantics; use one typed array bind for large PostgreSQL sets.

    Keep small queries and isolated non-PostgreSQL tests on the existing path.
    No SQL string interpolation, intermediate commits or tenant-filter changes.
    """
    items = list(values)
    if len(items) < ARRAY_THRESHOLD or session.get_bind().dialect.name != "postgresql":
        return column.in_(items)
    return column == any_(bindparam(None, items, type_=ARRAY(column.type)))
