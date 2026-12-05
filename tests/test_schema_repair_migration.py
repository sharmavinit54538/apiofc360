"""Safety gates for the forward-only missing-table repair revision."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import app.models  # noqa: F401
from app.db.base import Base


_PATH = Path(__file__).resolve().parents[1] / "alembic/versions/20261205140000_repair_missing_registered_tables.py"
_SPEC = spec_from_file_location("schema_repair_migration", _PATH)
migration = module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)


class _Bind:
    dialect = SimpleNamespace(name="postgresql")

    def exec_driver_sql(self, _statement):
        return SimpleNamespace(scalar_one=lambda: "public")


def test_repair_creates_only_absent_tables():
    missing = sorted(Base.metadata.tables)[:2]
    present = set(Base.metadata.tables) - set(missing)
    before = SimpleNamespace(get_table_names=lambda schema: list(present))
    after = SimpleNamespace(get_table_names=lambda schema: list(present | set(missing)))
    with patch.object(migration.op, "get_bind", return_value=_Bind()), \
         patch.object(migration.sa, "inspect", side_effect=[before, after]), \
         patch.object(Base.metadata, "create_all") as create_all:
        migration.upgrade()
    assert create_all.call_count == 1
    assert [table.name for table in create_all.call_args.kwargs["tables"]] == missing
    assert create_all.call_args.kwargs["checkfirst"] is True


def test_repair_refuses_broad_drift():
    missing = set(sorted(Base.metadata.tables)[:3])
    before = SimpleNamespace(get_table_names=lambda schema: list(set(Base.metadata.tables) - missing))
    with patch.object(migration.op, "get_bind", return_value=_Bind()), \
         patch.object(migration.sa, "inspect", return_value=before), \
         patch.object(Base.metadata, "create_all") as create_all:
        with pytest.raises(RuntimeError, match="refusing broad repair"):
            migration.upgrade()
    create_all.assert_not_called()
