"""Hide invitation secrets from application logs."""
import logging
import re

_LINK = re.compile(r"(/(?:ai-interview/sessions|interviews/join|interview-booking|interview-ws/session)/)(?!%[sr])[^/?\s'\"]+")


def log_path(path: str) -> str:
    path = _LINK.sub(r"\1[redacted]", path)
    path = re.sub(r"(/ai-interview/)[A-Za-z0-9_-]{32,160}(?=[?/#\s'\"]|$)", r"\1[redacted]", path)
    if "/ai-interview/results?" in path:
        path = re.sub(r"([?&]search=)(?!%[sr])[^&\s'\"]+", r"\1[redacted]", path)
    return re.sub(r"([?&]invitation_token=)(?!%[sr])[^&\s'\"]+", r"\1[redacted]", path, flags=re.I)


class InterviewLogFilter(logging.Filter):
    """Keep Uvicorn's positional access log arguments intact for its formatter."""
    def filter(self, record):
        if isinstance(record.msg, str):
            record.msg = log_path(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(log_path(v) if isinstance(v, str) else v for v in record.args)
        if isinstance(getattr(record, "color_message", None), str):
            record.color_message = log_path(record.color_message)
        return True
