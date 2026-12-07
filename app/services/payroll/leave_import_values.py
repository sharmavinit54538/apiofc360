"""Compare persisted leave snapshots without rounding or trusting missing fields."""
from decimal import Decimal, InvalidOperation

_NUMERIC = {"allocated_days", "used_days", "carried_forward_days", "encashed_days", "balance_days", "encashable_days"}

def snapshots_match(current, recorded):
    if not isinstance(current, dict) or not isinstance(recorded, dict):
        return False
    recorded = dict(recorded)
    # Pre-encashment migration snapshots did not include this field. Only a
    # currently zero encashed balance can match that historical format.
    if "encashed_days" not in recorded and "encashed_days" in current:
        recorded["encashed_days"] = "0"
    if set(current) != set(recorded):
        return False
    try:
        for key, value in current.items():
            other = recorded[key]
            if key in _NUMERIC and value is not None and other is not None:
                if isinstance(value, bool) or isinstance(other, bool):
                    return False
                a,b = Decimal(str(value)),Decimal(str(other))
                if not a.is_finite() or not b.is_finite() or a != b:
                    return False
            elif type(value) is not type(other) or value != other:
                return False
        return True
    except (InvalidOperation, TypeError, ValueError):
        return False
