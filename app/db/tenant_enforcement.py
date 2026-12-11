"""Fail-closed tenant checks for ORM reads, bulk writes, inserts and flushes."""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Iterable

from sqlalchemy import inspect
from sqlalchemy.orm import configure_mappers, with_loader_criteria
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.dml import Insert
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, BooleanClauseList, TextClause
from sqlalchemy.sql.selectable import Alias, FromClause

from app.db.base import Base, tenant_id_ctx


def require_company(value, tenant_id):
    if value is None or str(value) != str(tenant_id):
        raise PermissionError("Cross-company database operation denied")


@lru_cache(maxsize=1)
def _company_model() -> type:
    from app.models.company import Company

    return Company


@lru_cache(maxsize=1)
def _tenant_registry_index() -> tuple[
    tuple[type, ...],
    dict[FromClause, tuple[type, ...]],
    dict[type, tuple[type, ...]],
]:
    """Build cached lookup tables for tenant-scoped ORM classes without per-query mapper loops."""
    configure_mappers()
    Company = _company_model()

    all_classes: list[type] = []
    table_to_classes: dict[FromClause, list[type]] = {}
    seen_cls: set[type] = set()

    for mapper in Base.registry.mappers:
        cls = mapper.class_
        is_tenant = cls is Company or hasattr(cls, "company_id")
        if is_tenant and cls not in seen_cls:
            seen_cls.add(cls)
            all_classes.append(cls)
        for selectable in (mapper.local_table, mapper.persist_selectable):
            if selectable is not None and is_tenant:
                table_to_classes.setdefault(selectable, []).append(cls)

    reachable_cache: dict[type, tuple[type, ...]] = {}
    _EAGER_LOADERS = {"joined", "selectin", "subquery", "immediate"}

    for mapper in Base.registry.mappers:
        root_cls = mapper.class_
        visited_mappers = set()
        queue = [mapper]
        collected: list[type] = []
        collected_set: set[type] = set()
        while queue:
            cur = queue.pop(0)
            if cur in visited_mappers:
                continue
            visited_mappers.add(cur)
            cur_cls = cur.class_
            if (cur_cls is Company or hasattr(cur_cls, "company_id")) and cur_cls not in collected_set:
                collected_set.add(cur_cls)
                collected.append(cur_cls)
            # Never fan out through Company/hub reverse relationships (200+ models) unless eager-loaded on root
            if cur is not mapper and cur_cls is Company:
                continue
            for rel in cur.relationships:
                if getattr(rel, "lazy", None) not in _EAGER_LOADERS:
                    continue
                target_mapper = rel.mapper
                if target_mapper not in visited_mappers:
                    queue.append(target_mapper)
        reachable_cache[root_cls] = tuple(collected)

    return (
        tuple(all_classes),
        {tbl: tuple(dict.fromkeys(clss)) for tbl, clss in table_to_classes.items()},
        reachable_cache,
    )


def warm_tenant_enforcement_cache() -> int:
    """Pre-warm ORM mapper and tenant enforcement caches at application startup."""
    all_classes, _, _ = _tenant_registry_index()
    return len(all_classes)


def _extract_target_classes(stmt, table_to_classes: dict[FromClause, tuple[type, ...]], reachable_cache: dict[type, tuple[type, ...]]) -> tuple[type, ...] | None:
    """Resolve tenant-scoped ORM classes referenced by ``stmt`` without compiling SQL."""
    roots: list[type] = []
    seen_roots: set[type] = set()

    def _add_root(cls: type | None) -> None:
        if cls is not None and cls not in seen_roots:
            seen_roots.add(cls)
            roots.append(cls)

    def _add_entity(entity) -> None:
        if entity is None:
            return
        if isinstance(entity, type):
            _add_root(entity)
            return
        parent = getattr(entity, "parent", None)
        if parent is not None and hasattr(parent, "class_"):
            _add_root(parent.class_)
            return
        entity_cls = getattr(entity, "entity", None)
        if isinstance(entity_cls, type):
            _add_root(entity_cls)

    def _add_table(tbl) -> None:
        if isinstance(tbl, FromClause):
            for cls in table_to_classes.get(tbl, ()):
                _add_root(cls)

    for desc in getattr(stmt, "column_descriptions", ()) or ():
        _add_entity(desc.get("entity"))
        expr = desc.get("expr")
        if expr is not None:
            _add_entity(getattr(expr, "class_", None))
            _add_table(getattr(expr, "table", None))

    for from_obj in getattr(stmt, "_from_obj", ()) or ():
        _add_table(from_obj)
        _add_table(getattr(from_obj, "element", None))

    for join_entry in getattr(stmt, "_setup_joins", ()) or ():
        target = join_entry[0] if isinstance(join_entry, (tuple, list)) and join_entry else join_entry
        if target is None:
            continue
        _add_entity(target)
        _add_table(target)
        _add_table(getattr(target, "table", None))
        prop = getattr(target, "property", None)
        if prop is not None and hasattr(prop, "mapper") and hasattr(prop.mapper, "class_"):
            _add_root(prop.mapper.class_)

    for opt in getattr(stmt, "_with_options", ()) or ():
        for path_item in getattr(opt, "path", ()) or ():
            if hasattr(path_item, "class_"):
                _add_root(path_item.class_)
            elif hasattr(path_item, "mapper") and hasattr(path_item.mapper, "class_"):
                _add_root(path_item.mapper.class_)

    # Walk expression AST directly (never calls stmt.get_final_froms() / SQL compile)
    for node in visitors.iterate(stmt):
        _add_table(node)
        _add_table(getattr(node, "table", None))
        _add_table(getattr(node, "element", None))

    if not roots:
        return None

    Company = _company_model()

    resolved: list[type] = []
    seen: set[type] = set()
    for root in roots:
        for candidate in reachable_cache.get(root, (root,) if hasattr(root, "company_id") or root is Company else ()):
            if candidate not in seen:
                seen.add(candidate)
                resolved.append(candidate)
    return tuple(resolved)


def _iter_conjunctive_clauses(clauses):
    """Yield top-level conjunctive WHERE predicates (never descending into OR/NOT)."""
    for clause in clauses or ():
        if isinstance(clause, BooleanClauseList) and clause.operator is operators.and_:
            yield from _iter_conjunctive_clauses(clause.clauses)
        else:
            yield clause


def _is_exact_tenant_eq(clause, col, raw_tenant_id: Any) -> bool:
    """Return True only when ``clause`` is ``col == <literal/bind == raw_tenant_id>``."""
    if not isinstance(clause, BinaryExpression) or clause.operator is not operators.eq:
        return False
    for left, right in ((clause.left, clause.right), (clause.right, clause.left)):
        if left is col or (getattr(left, "table", None) is col.table and getattr(left, "name", None) == col.name):
            if isinstance(right, BindParameter) and not getattr(right, "callable", None):
                val = right.value
                if val is not None and str(val) == str(raw_tenant_id):
                    return True
    return False


def _cls_has_alias_or_loader_target(stmt, cls: type) -> bool:
    """Return True if ``stmt`` aliases ``cls`` or eager-loads relationships targeting ``cls``."""
    tbl = getattr(cls, "__table__", None)
    for opt in getattr(stmt, "_with_options", ()) or ():
        path = getattr(opt, "path", ()) or ()
        for item in path[1:]:
            item_cls = getattr(item, "class_", None)
            if item_cls is None:
                mapper = getattr(item, "mapper", None)
                item_cls = getattr(mapper, "class_", None) if mapper is not None else None
            if item_cls is cls:
                return True
    if tbl is not None:
        for node in visitors.iterate(stmt):
            if isinstance(node, Alias) and getattr(node, "element", None) is tbl:
                return True
    return False


def _has_existing_loader_criteria(stmt, cls: type, col, raw_tenant_id: Any) -> bool:
    """Return True if a matching LoaderCriteriaOption is already attached (e.g. via propagate_to_loaders)."""
    for opt in getattr(stmt, "_with_options", ()) or ():
        if not getattr(opt, "_is_criteria_option", False):
            continue
        ent = getattr(opt, "entity", None)
        ent_cls = ent if isinstance(ent, type) else getattr(ent, "class_", None)
        if ent_cls is cls and _is_exact_tenant_eq(getattr(opt, "where_criteria", None), col, raw_tenant_id):
            return True
    return False


def _filter_redundant_classes(
    stmt, classes: tuple[type, ...], raw_tenant_id: Any, Company: type
) -> tuple[type, ...]:
    """Omit redundant with_loader_criteria when WHERE or propagated criteria already pins exact tenant_id."""
    where_criteria = getattr(stmt, "_where_criteria", ()) or ()
    has_options = bool(getattr(stmt, "_with_options", ()) or ())
    if not where_criteria and not has_options:
        return classes

    clauses = list(_iter_conjunctive_clauses(where_criteria))
    needed: list[type] = []
    for cls in classes:
        if cls is Company or not hasattr(cls, "company_id"):
            needed.append(cls)
            continue
        tbl = getattr(cls, "__table__", None)
        col = tbl.c.get("company_id") if tbl is not None else None
        if col is None:
            needed.append(cls)
            continue
        if _has_existing_loader_criteria(stmt, cls, col, raw_tenant_id):
            continue
        has_exact_where = any(_is_exact_tenant_eq(c, col, raw_tenant_id) for c in clauses)
        if has_exact_where and not _cls_has_alias_or_loader_target(stmt, cls):
            continue
        needed.append(cls)
    return tuple(needed)


def _criteria_for_classes(classes: tuple[type, ...], raw_tenant_id: Any) -> tuple:
    Company = _company_model()

    criteria = []
    for cls in classes:
        if cls is Company:
            criteria.append(with_loader_criteria(Company, Company.id == raw_tenant_id, include_aliases=True))
        elif hasattr(cls, "company_id"):
            criteria.append(
                with_loader_criteria(
                    cls,
                    cls.company_id == raw_tenant_id,
                    include_aliases=True,
                    propagate_to_loaders=True,
                )
            )
    return tuple(criteria)


def enforce_statement(state):
    tenant_id = tenant_id_ctx.get()
    if tenant_id is None:
        return
    stmt = state.statement
    if isinstance(stmt, TextClause):
        # Raw SQL cannot be parsed safely to infer ownership. Only reviewed,
        # explicitly marked infrastructure statements are permitted here.
        if not state.execution_options.get("tenant_safe"):
            raise PermissionError("Tenant requests require scoped ORM SQL")
        return
    table = getattr(stmt, "table", None)
    if isinstance(stmt, Insert) and table is not None and "company_id" in table.c:
        parameters = state.parameters
        rows = parameters if isinstance(parameters, list) else [parameters] if parameters else []
        values = getattr(stmt, "_values", None)
        if values:
            rows.append({getattr(key, "key", key): getattr(value, "value", value) for key, value in values.items()})
        for group in getattr(stmt, "_multi_values", ()):
            rows.extend(group)
        if not rows or getattr(stmt, "select", None) is not None:
            raise PermissionError("Tenant inserts require explicit company values")
        for row in rows:
            require_company(row.get("company_id"), tenant_id)
        conflict = getattr(stmt, "_post_values_clause", None)
        if conflict is not None:
            for key, value in getattr(conflict, "update_values_to_set", []):
                if getattr(key, "key", key) == "company_id":
                    require_company(getattr(value, "value", value), tenant_id)
        return
    if state.is_update or state.is_delete:
        if table is not None and "company_id" in table.c:
            state.statement = stmt.where(table.c.company_id == tenant_id)
            values = getattr(stmt, "_values", None) or {}
            for key, value in values.items():
                if getattr(key, "key", key) == "company_id":
                    require_company(getattr(value, "value", value), tenant_id)
        return
    if state.is_select:
        all_classes, table_to_classes, reachable_cache = _tenant_registry_index()
        Company = _company_model()
        target_classes = _extract_target_classes(stmt, table_to_classes, reachable_cache)
        if target_classes is None:
            target_classes = all_classes
        else:
            target_classes = _filter_redundant_classes(stmt, target_classes, tenant_id, Company)
        criteria = _criteria_for_classes(target_classes, tenant_id)
        if criteria:
            state.statement = stmt.options(*criteria)


def enforce_flush(session, *_):
    tenant_id = tenant_id_ctx.get()
    if tenant_id is None:
        return
    for obj in session.new | session.dirty | session.deleted:
        if not hasattr(obj, "company_id"):
            continue
        if obj in session.new and obj.company_id is None:
            obj.company_id = tenant_id
        require_company(obj.company_id, tenant_id)
        history = inspect(obj).attrs.company_id.history
        for previous in history.deleted:
            require_company(previous, tenant_id)
