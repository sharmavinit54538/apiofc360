"""Hide invitation secrets from application logs."""
import re

_LINK = re.compile(r"(/(?:ai-interview/sessions|interviews/join|interview-booking|interview-ws/session)/)[^/?]+")


def log_path(path: str) -> str:
    return _LINK.sub(r"\1[redacted]", path)
