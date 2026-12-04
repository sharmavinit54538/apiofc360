"""Catch migration helper argument errors before a deployment reaches Alembic."""

import ast
import importlib.util
import inspect
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("alembic_migration_helpers", ROOT / "alembic" / "helpers.py")
assert SPEC and SPEC.loader
helpers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helpers)


def test_migration_helper_calls_match_signatures():
    signatures = {
        name: inspect.signature(getattr(helpers, name))
        for name in dir(helpers)
        if name.startswith("safe_") and callable(getattr(helpers, name))
    }
    errors = []
    for path in (ROOT / "alembic" / "versions").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                continue
            name = call.func.id
            if name not in signatures:
                continue
            try:
                signatures[name].bind(
                    *([None] * len(call.args)),
                    **{keyword.arg: None for keyword in call.keywords if keyword.arg},
                )
            except TypeError as exc:
                errors.append(f"{path.name}:{call.lineno} {name}: {exc}")
            if name == "safe_create_table" and (
                len(call.args) < 2 or not isinstance(call.args[1], (ast.List, ast.Tuple))
            ):
                errors.append(f"{path.name}:{call.lineno} safe_create_table needs a collection")
    assert not errors, "\n".join(errors)
