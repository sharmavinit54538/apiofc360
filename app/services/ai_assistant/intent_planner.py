"""Bilingual (English/Hindi/Hinglish) intent planner, relative date resolver, and follow-up context manager."""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.config import settings
from app.services.ai_assistant.circuit_breaker import ProviderCircuitBreaker, get_provider_circuit_breaker
from app.services.ai_assistant.context import AISecurityContext
from app.services.ai_assistant.tool_registry import AIToolRegistry, get_ai_tool_registry

logger = logging.getLogger(__name__)

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_EMP_CODE_RE = re.compile(r"\b([A-Z]{2,6}-?\d{2,6})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")

_HINGLISH_MARKERS = frozenset(
    {
        "kya",
        "kaun",
        "kitne",
        "kitni",
        "kiski",
        "kisko",
        "kiska",
        "mera",
        "meri",
        "mere",
        "apna",
        "apni",
        "aaj",
        "kal",
        "parso",
        "chutti",
        "chuttiyan",
        "dikhao",
        "batao",
        "hain",
        "hai",
        "mein",
        "par",
        "ruki",
        "pichle",
        "agle",
        "mahine",
        "hafte",
        "saal",
        "din",
        "sabhi",
        "unmein",
        "inmein",
        "unke",
        "unki",
        "sirf",
        "keval",
        "khojo",
        "dhundho",
        "istifa",
        "gair",
        "hazir",
        "kaam",
        "mil",
        "gayi",
        "hua",
        "hue",
        "wale",
        "wali",
        "kaunse",
        "wapas",
    }
)

_NUMBER_WORDS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "fourteen": 14,
    "fifteen": 15,
    "twenty": 20,
    "thirty": 30,
    "sixty": 60,
    "ninety": 90,
    "ek": 1,
    "do": 2,
    "teen": 3,
    "chaar": 4,
    "paanch": 5,
    "saat": 7,
    "das": 10,
    "pandrah": 15,
    "tees": 30,
}

_MONTH_MAP: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_KNOWN_DEPARTMENTS: tuple[str, ...] = (
    "Human Resources",
    "Customer Success",
    "Engineering",
    "Marketing",
    "Operations",
    "Finance",
    "Sales",
    "Product",
    "Design",
    "Support",
    "Legal",
    "Admin",
    "Administration",
    "Accounts",
    "Recruitment",
    "DevOps",
    "Security",
    "Analytics",
    "Quality Assurance",
    "Testing",
    "IT",
    "HR",
    "QA",
)

_DEPARTMENT_STOPWORDS = frozenset(
    {
        "all",
        "any",
        "company",
        "organization",
        "org",
        "progress",
        "notice",
        "office",
        "general",
        "this",
        "that",
        "last",
        "next",
        "current",
        "today",
        "yesterday",
        "tomorrow",
        "month",
        "year",
        "week",
        "days",
        "pending",
        "active",
        "inactive",
        "my",
        "our",
        "your",
        "their",
        "them",
        "those",
        "these",
        "india",
        "total",
        "summary",
        "status",
    }
)

_FOLLOWUP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:of|among|from)\s+them\b", re.IGNORECASE),
    re.compile(r"\b(?:those|these)\s+(?:employees?|people|staff|folks|records?)\b", re.IGNORECASE),
    re.compile(r"\b(?:show|list|filter)\s+only\b", re.IGNORECASE),
    re.compile(r"\bonly\s+(?:those|them|employees?\s+who)\b", re.IGNORECASE),
    re.compile(r"\b(?:unmein\s+se|inmein\s+se|unke|unki|unka|usi\s+department|isi\s+department)\b", re.IGNORECASE),
    re.compile(r"\b(?:same\s+department|that\s+department|that\s+team|their\s+(?:attendance|leaves?|salary))\b", re.IGNORECASE),
    re.compile(r"^(?:what|how)\s+about\b", re.IGNORECASE),
    re.compile(r"^(?:and|aur|only|sirf|keval)\b", re.IGNORECASE),
)

_GLOBAL_RESET_RE = re.compile(
    r"\b(?:all\s+departments?|across\s+(?:all\s+)?departments?|company[\s_-]?wide|entire\s+company|"
    r"whole\s+company|all\s+employees|sabhi\s+(?:departments?|employees)|poori\s+company)\b",
    re.IGNORECASE,
)

_SELF_PATTERNS = re.compile(
    r"\b(?:my\s+|mine\b|mera\s+|meri\s+|mere\s+|apna\s+|apni\s+|who\s+am\s+i)\b",
    re.IGNORECASE,
)


@dataclass
class PlannedToolCall:
    """Single planned read-only HR tool invocation."""

    tool_name: str
    args: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    confidence: float = 0.9


@dataclass
class ToolPlan:
    """Planner output containing tool calls, resolved context, and metadata."""

    tool_calls: list[PlannedToolCall] = field(default_factory=list)
    confidence: float = 0.0
    language_hint: str = "en"
    tool_context: dict[str, Any] = field(default_factory=dict)
    follow_up_applied: bool = False
    clarification_prompt: Optional[str] = None
    clarification_options: list[dict[str, Any]] = field(default_factory=list)
    used_llm_planner: bool = False


def resolve_zoneinfo(tz_name: Optional[str]) -> ZoneInfo:
    """Resolve company ZoneInfo safely, defaulting to Asia/Kolkata then UTC."""
    candidate = str(tz_name or "Asia/Kolkata").strip()
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, Exception):
        try:
            return ZoneInfo("Asia/Kolkata")
        except Exception:
            return ZoneInfo("UTC")


def get_company_today(tz_name: Optional[str]) -> date:
    """Return today's date in company timezone."""
    tz = resolve_zoneinfo(tz_name)
    return datetime.now(timezone.utc).astimezone(tz).date()


def detect_language_hint(text: str) -> str:
    """Detect user query language: 'hi' (Devanagari), 'hinglish', or 'en'."""
    if not text:
        return "en"
    if _DEVANAGARI_RE.search(text):
        return "hi"
    tokens = set(re.findall(r"[a-zA-Z]+", text.lower()))
    if len(tokens & _HINGLISH_MARKERS) >= 1 and any(
        w in tokens
        for w in {
            "kya",
            "kaun",
            "kitne",
            "kitni",
            "kiski",
            "kisko",
            "kiska",
            "mera",
            "meri",
            "mere",
            "aaj",
            "chutti",
            "chuttiyan",
            "dikhao",
            "batao",
            "hain",
            "pichle",
            "agle",
            "unmein",
            "inmein",
            "khojo",
            "dhundho",
            "istifa",
            "gair",
            "hazir",
            "ruki",
        }
    ):
        return "hinglish"
    return "en"


def _last_day_of_month(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


_DEVANAGARI_TERMS: tuple[tuple[str, str], ...] = (
    ("नोटिस पीरियड", " notice period "),
    ("सैलरी स्लिप", " payslip "),
    ("गैर हाजिर", " absent "),
    ("बची हुई", " remaining "),
    ("पिछले सप्ताह", " last week "),
    ("अगले सप्ताह", " next week "),
    ("इस सप्ताह", " this week "),
    ("पिछले महीने", " last month "),
    ("अगले महीने", " next month "),
    ("इस महीने", " this month "),
    ("पिछले साल", " last year "),
    ("इस साल", " this year "),
    ("छुट्टियाँ", " holidays "),
    ("छुट्टियां", " holidays "),
    ("छुट्टियों", " holidays "),
    ("कर्मचारियों", " employees "),
    ("कर्मचारी", " employee "),
    ("एम्प्लॉई", " employee "),
    ("अनुपस्थित", " absent "),
    ("गैरहाजिर", " absent "),
    ("अटेंडेंस", " attendance "),
    ("उपस्थित", " attendance "),
    ("हाजिरी", " attendance "),
    ("छुट्टी", " leave "),
    ("अवकाश", " leave "),
    ("बैलेंस", " balance "),
    ("सैलरी", " salary "),
    ("वेतन", " salary "),
    ("तनख्वाह", " salary "),
    ("पेस्लिप", " payslip "),
    ("पेरोल", " payroll "),
    ("पेंडिंग", " pending "),
    ("लंबित", " pending "),
    ("बकाया", " pending "),
    ("रुकी", " pending "),
    ("इस्तीफा", " resignation "),
    ("ऑफबोर्डिंग", " offboarding "),
    ("ऑनबोर्डिंग", " onboarding "),
    ("दस्तावेज़", " documents "),
    ("दस्तावेज", " documents "),
    ("डॉक्यूमेंट", " documents "),
    ("संपत्ति", " assets "),
    ("लैपटॉप", " laptop "),
    ("विभाग", " department "),
    ("टिकट", " tickets "),
    ("दिखाओ", " show "),
    ("दिखाइए", " show "),
    ("बताओ", " show "),
    ("बताइए", " show "),
    ("कितने", " how many "),
    ("कितनी", " how many "),
    ("कौन", " who "),
    ("किस", " which "),
    ("मेरा", " my "),
    ("मेरी", " my "),
    ("मेरे", " my "),
    ("अपना", " my "),
    ("अपनी", " my "),
    ("आज", " today "),
    ("कल", " kal "),
    ("परसों", " parso "),
    ("पिछले", " last "),
    ("अगले", " next "),
    ("सप्ताह", " week "),
    ("हफ्ते", " week "),
    ("महीने", " month "),
    ("महीना", " month "),
    ("साल", " year "),
    ("दिनों", " days "),
    ("दिन", " days "),
    ("मिली", " received "),
    ("मिले", " received "),
    ("शेष", " remaining "),
)


def _normalize_devanagari_text(text: str) -> str:
    """Normalize common Devanagari HR/date terms into ASCII tokens while keeping word boundaries."""
    if not text or not _DEVANAGARI_RE.search(text):
        return text or ""
    normalized = text
    for src, dst in _DEVANAGARI_TERMS:
        if src in normalized:
            normalized = normalized.replace(src, dst)
    return " ".join(normalized.split())


def resolve_date_context(text: str, tz_name: Optional[str]) -> dict[str, Any]:
    """Extract relative or explicit dates, ranges, and payroll month/year in company timezone."""
    today = get_company_today(tz_name)
    low = _normalize_devanagari_text(text).lower()
    out: dict[str, Any] = {
        "today": today,
        "target_date": None,
        "start_date": None,
        "end_date": None,
        "period_month": None,
        "period_year": None,
        "within_days": None,
    }

    # Explicit ISO dates
    iso_matches = _ISO_DATE_RE.findall(text or "")
    if iso_matches:
        parsed_dates: list[date] = []
        for s in iso_matches[:2]:
            try:
                parsed_dates.append(date.fromisoformat(s))
            except ValueError:
                pass
        if len(parsed_dates) == 1:
            out["target_date"] = parsed_dates[0]
            out["start_date"] = parsed_dates[0]
            out["end_date"] = parsed_dates[0]
            out["period_month"] = parsed_dates[0].month
            out["period_year"] = parsed_dates[0].year
            return out
        if len(parsed_dates) >= 2:
            d1, d2 = min(parsed_dates[0], parsed_dates[1]), max(parsed_dates[0], parsed_dates[1])
            out["start_date"] = d1
            out["end_date"] = d2
            out["target_date"] = d1
            return out

    # Relative day expressions
    if re.search(r"\b(?:day\s+before\s+yesterday|parso)\b", low):
        d = today - timedelta(days=2)
        out["target_date"] = d
        out["start_date"] = d
        out["end_date"] = d
    elif re.search(r"\b(?:yesterday|beeta\s+kal)\b", low):
        d = today - timedelta(days=1)
        out["target_date"] = d
        out["start_date"] = d
        out["end_date"] = d
    elif re.search(r"\b(?:tomorrow|aane\s+wala\s+kal)\b", low):
        d = today + timedelta(days=1)
        out["target_date"] = d
        out["start_date"] = d
        out["end_date"] = d
    elif re.search(r"\bkal\b", low):
        # Disambiguate Hindi 'kal': leave/upcoming -> tomorrow, attendance/absent/late -> yesterday
        if any(kw in low for kw in ("leave", "chutti", "holiday", "upcoming", "aayega", "jaayega")):
            d = today + timedelta(days=1)
        else:
            d = today - timedelta(days=1)
        out["target_date"] = d
        out["start_date"] = d
        out["end_date"] = d
    elif re.search(r"\b(?:today|aaj|abhi)\b", low):
        out["target_date"] = today
        out["start_date"] = today
        out["end_date"] = today

    # Last N days / past N days / pichle N din
    last_days_match = re.search(
        r"\b(?:last|past|pichle|pichhle)\s+(\d+|[a-z]+)\s+(?:days?|din)\b",
        low,
    )
    if last_days_match:
        raw_n = last_days_match.group(1)
        n_days = int(raw_n) if raw_n.isdigit() else _NUMBER_WORDS.get(raw_n, 7)
        n_days = max(1, min(n_days, 365))
        out["start_date"] = today - timedelta(days=n_days - 1)
        out["end_date"] = today
        out["within_days"] = n_days

    # Within N days / next N days
    within_days_match = re.search(
        r"\b(?:within|in\s+the\s+next|next|agle)\s+(\d+|[a-z]+)\s+(?:days?|din)\b",
        low,
    )
    if within_days_match:
        raw_n = within_days_match.group(1)
        n_days = int(raw_n) if raw_n.isdigit() else _NUMBER_WORDS.get(raw_n, 30)
        n_days = max(1, min(n_days, 365))
        out["start_date"] = today
        out["end_date"] = today + timedelta(days=n_days)
        out["within_days"] = n_days

    # Weeks
    monday_this_week = today - timedelta(days=today.weekday())
    if re.search(r"\b(?:next\s+week|agle\s+hafte)\b", low):
        s = monday_this_week + timedelta(days=7)
        out["start_date"] = s
        out["end_date"] = s + timedelta(days=6)
    elif re.search(r"\b(?:last\s+week|past\s+week|pichle\s+hafte)\b", low):
        s = monday_this_week - timedelta(days=7)
        out["start_date"] = s
        out["end_date"] = s + timedelta(days=6)
    elif re.search(r"\b(?:this\s+week|is\s+hafte|iss\s+hafte)\b", low):
        out["start_date"] = monday_this_week
        out["end_date"] = monday_this_week + timedelta(days=6)

    # Months
    if re.search(r"\b(?:this\s+month|current\s+month|is\s+month|is\s+mahine|iss\s+mahine)\b", low):
        out["start_date"] = today.replace(day=1)
        out["end_date"] = _last_day_of_month(today.year, today.month)
        out["period_month"] = today.month
        out["period_year"] = today.year
    elif re.search(r"\b(?:last\s+month|previous\s+month|pichle\s+mahine|pichhle\s+mahine)\b", low):
        prev_end = today.replace(day=1) - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
        out["start_date"] = prev_start
        out["end_date"] = prev_end
        out["period_month"] = prev_end.month
        out["period_year"] = prev_end.year
    elif re.search(r"\b(?:next\s+month|agle\s+mahine)\b", low):
        nm_start = (_last_day_of_month(today.year, today.month) + timedelta(days=1))
        nm_end = _last_day_of_month(nm_start.year, nm_start.month)
        out["start_date"] = nm_start
        out["end_date"] = nm_end
        out["period_month"] = nm_start.month
        out["period_year"] = nm_start.year

    # Years
    if re.search(r"\b(?:this\s+year|current\s+year|is\s+saal|iss\s+saal|ytd)\b", low):
        out["start_date"] = date(today.year, 1, 1)
        out["end_date"] = today
        out["period_year"] = today.year
    elif re.search(r"\b(?:last\s+year|previous\s+year|pichle\s+saal)\b", low):
        y = today.year - 1
        out["start_date"] = date(y, 1, 1)
        out["end_date"] = date(y, 12, 31)
        out["period_year"] = y

    # Specific month names (e.g. "November 2026", "for March", "in Jan")
    if out["period_month"] is None:
        for m_name, m_num in _MONTH_MAP.items():
            if m_name == "may":
                pattern = (
                    r"(?:\b(?:in|for|of|month|during|since|from)\s+may\b|"
                    r"\bmay\s+(?:20\d{2}|payroll|salary|salaries|payslip|leave|attendance|joining)\b)"
                )
            else:
                pattern = rf"\b{m_name}\b(?:\s+(20\d{{2}}))?"
            match = re.search(pattern, low)
            if match:
                yr = today.year
                yr_match = re.search(rf"\b{m_name}\s+(20\d{{2}})\b", low) or re.search(r"\b(20\d{2})\b", low)
                if yr_match:
                    yr = int(yr_match.group(1))
                out["period_month"] = m_num
                out["period_year"] = yr
                out["start_date"] = date(yr, m_num, 1)
                out["end_date"] = _last_day_of_month(yr, m_num)
                break

    return out


def _extract_department(text: str) -> Optional[str]:
    """Extract department name cleanly while avoiding false positives on common English/Hindi words."""
    if not text:
        return None
    low = text.lower()
    if _GLOBAL_RESET_RE.search(low):
        return None

    # 1. Explicit known department names
    for dept in _KNOWN_DEPARTMENTS:
        if re.search(rf"\b{re.escape(dept.lower())}\b", low):
            return dept

    # 2. "<Dept> department" / "in <Dept> department" / "<Dept> team"
    patterns = (
        re.compile(r"\b(?:in|from|for|of)\s+(?:the\s+)?([A-Za-z][A-Za-z&/\- ]{1,30}?)\s+(?:department|dept)\b", re.IGNORECASE),
        re.compile(r"\b([A-Za-z][A-Za-z&/\-]{1,25})\s+(?:department|dept)\b", re.IGNORECASE),
        re.compile(r"\b(?:department|dept)\s+(?:named|called|is|=|:)?\s*([A-Za-z][A-Za-z&/\-]{1,25})\b", re.IGNORECASE),
        re.compile(r"\b([A-Za-z][A-Za-z&/\-]{1,25})\s+mein\b", re.IGNORECASE),
    )
    for pat in patterns:
        m = pat.search(text)
        if m:
            candidate = " ".join(m.group(1).strip().split())
            words = [w.lower() for w in candidate.split()]
            if words and not any(w in _DEPARTMENT_STOPWORDS for w in words):
                return candidate.title() if len(candidate) > 2 else candidate.upper()
    return None


def _extract_employee_code(text: str) -> Optional[str]:
    m = _UUID_RE.search(text or "")
    if m:
        return m.group(0)
    m = _EMP_CODE_RE.search((text or "").upper())
    if m:
        return m.group(1)
    return None


def _extract_manager_name(text: str) -> Optional[str]:
    patterns = (
        re.compile(r"(?:reports?\s+to|reporting\s+to|under\s+manager|direct\s+reports?\s+(?:of|for|to))\s+([A-Za-z][A-Za-z .'-]{1,50})", re.IGNORECASE),
        re.compile(r"([A-Za-z][A-Za-z .'-]{1,40})\s+ko\s+kaun\s+report", re.IGNORECASE),
    )
    for pat in patterns:
        m = pat.search(text or "")
        if m:
            raw = re.sub(r"[?!.,]+$", "", m.group(1)).strip()
            raw = re.sub(r"\b(?:please|today|right\s+now|in\s+the\s+company)\b.*$", "", raw, flags=re.IGNORECASE).strip()
            if raw and raw.lower() not in {"whom", "who", "manager", "someone", "anyone"}:
                return raw
    return None


def _extract_person_name_query(text: str) -> Optional[str]:
    patterns = (
        re.compile(
            r"(?:find|search|lookup|look\s+up|profile\s+of|details\s+of|attendance\s+of|leave\s+balance\s+(?:of|for))\s+"
            r"(?:an?\s+)?(?:employee\s+)?(?:named\s+|called\s+)?([A-Za-z][A-Za-z .'-]{1,60})",
            re.IGNORECASE,
        ),
        re.compile(r"([A-Za-z][A-Za-z .'-]{1,50}?)\s+(?:ka|ki|ke)\s+(?:profile|details|attendance|leave\s+balance)", re.IGNORECASE),
    )
    generic_phrases = {
        "name",
        "by name",
        "employee",
        "employees",
        "an employee",
        "someone",
        "staff",
        "me",
        "my",
        "mine",
        "department",
        "today",
    }
    for pat in patterns:
        m = pat.search(text or "")
        if m:
            candidate = re.sub(r"[?!.,]+$", "", m.group(1)).strip()
            candidate = re.sub(r"^(?:an?|the)\s+", "", candidate, flags=re.IGNORECASE).strip()
            candidate = re.sub(r"\b(?:by\s+name|in\s+.*|for\s+.*)$", "", candidate, flags=re.IGNORECASE).strip()
            if candidate and candidate.lower() not in generic_phrases:
                return candidate
    return None


def extract_prior_tool_context(
    history_messages: list[Any] | None,
    company_id: Any,
) -> dict[str, Any]:
    """Extract latest verified tool_context from conversation history with strict tenant isolation."""
    if not history_messages:
        return {}

    expected_cid = str(company_id) if company_id is not None else ""
    for msg in reversed(history_messages):
        meta = None
        if isinstance(msg, dict):
            meta = msg.get("metadata") or msg.get("message_metadata")
        else:
            meta = getattr(msg, "message_metadata", None) or getattr(msg, "metadata", None)

        if isinstance(meta, dict):
            tc = meta.get("tool_context")
            if isinstance(tc, dict):
                tc_cid = str(tc.get("company_id") or "")
                if expected_cid and tc_cid and tc_cid != expected_cid:
                    return {}
                return dict(tc)

    # Fallback: inspect last user turn for a department if no tool_context was stored
    for msg in reversed(history_messages):
        role = msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", None)
        content = (msg.get("content") or msg.get("message")) if isinstance(msg, dict) else getattr(msg, "message", None)
        if role == "user" and isinstance(content, str) and content.strip():
            dept = _extract_department(content)
            if dept:
                return {"department": dept, "company_id": expected_cid}
            break
    return {}


def is_follow_up_query(text: str) -> bool:
    """Return True when query refers back to prior conversation entity/filters."""
    if not text:
        return False
    stripped = text.strip()
    if any(pat.search(stripped) for pat in _FOLLOWUP_PATTERNS):
        return True
    return False


class BilingualIntentPlanner:
    """Deterministic bilingual HR intent planner with optional Ollama tool-calling refiner."""

    def __init__(
        self,
        *,
        registry: Optional[AIToolRegistry] = None,
        circuit_breaker: Optional[ProviderCircuitBreaker] = None,
    ) -> None:
        self.registry = registry or get_ai_tool_registry()
        self.circuit_breaker = circuit_breaker or get_provider_circuit_breaker("ollama")

    def plan_deterministic(
        self,
        query: str,
        ctx: AISecurityContext,
        *,
        history_messages: list[Any] | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> ToolPlan:
        """Deterministically route English/Hindi/Hinglish queries and resolve follow-up context."""
        cleaned_raw = " ".join((query or "").split())
        lang = detect_language_hint(cleaned_raw)
        cleaned = _normalize_devanagari_text(cleaned_raw)
        low = cleaned.lower()
        date_ctx = resolve_date_context(cleaned, ctx.company_timezone)
        today: date = date_ctx["today"]

        prior_ctx = extract_prior_tool_context(history_messages, ctx.company_id)
        explicit_dept = _extract_department(cleaned)
        emp_code = _extract_employee_code(cleaned)
        is_self = bool(_SELF_PATTERNS.search(cleaned))
        follow_up = is_follow_up_query(cleaned)

        if _GLOBAL_RESET_RE.search(low) or is_self:
            active_dept = None
            follow_up_dept_used = False
        elif explicit_dept:
            active_dept = explicit_dept
            follow_up_dept_used = False
        elif follow_up and prior_ctx.get("department"):
            active_dept = str(prior_ctx["department"])
            follow_up_dept_used = True
        else:
            active_dept = None
            follow_up_dept_used = False

        # Pagination carry-over on "next page" / "page N"
        page_match = re.search(r"\bpage\s+(\d+)\b", low)
        if page_match:
            page = max(1, min(100, int(page_match.group(1))))

        def _make_plan(
            tool_name: str,
            args: dict[str, Any],
            *,
            confidence: float = 0.92,
            reason: str = "",
            save_dept: Optional[str] = active_dept,
            clarification_prompt: Optional[str] = None,
        ) -> ToolPlan:
            tool_context: dict[str, Any] = {
                "last_tool": tool_name,
                "company_id": str(ctx.company_id) if ctx.company_id else "",
                "language_hint": lang,
            }
            if save_dept:
                tool_context["department"] = save_dept
            for k in ("target_date", "start_date", "end_date", "joined_from", "joined_to", "period_month", "period_year"):
                if args.get(k) is not None:
                    val = args[k]
                    tool_context[k] = val.isoformat() if hasattr(val, "isoformat") else val
            return ToolPlan(
                tool_calls=[PlannedToolCall(tool_name=tool_name, args=args, reason=reason, confidence=confidence)]
                if not clarification_prompt
                else [],
                confidence=confidence,
                language_hint=lang,
                tool_context=tool_context,
                follow_up_applied=follow_up_dept_used,
                clarification_prompt=clarification_prompt,
            )

        # 1. Super Admin / Platform summary
        if re.search(
            r"\b(?:platform\s+summary|saas\s+summary|total\s+companies|all\s+companies|"
            r"how\s+many\s+companies|kitni\s+companies|subscription\s+plans?|platform\s+users?|tenants?)\b",
            low,
        ) or (ctx.is_super_admin and re.search(r"\b(?:hr\s+summary|overview|summary)\b", low)):
            return _make_plan("platform.get_summary", {"include_plan_breakdown": True}, reason="Platform SaaS summary", save_dept=None)

        # 2. Notice period (strictly distinct from resignation/termination/offboarding)
        if re.search(r"\b(?:notice\s+period|serving\s+notice|notice\s+par|notice\s+mein)\b", low):
            args: dict[str, Any] = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if date_ctx["within_days"] is not None:
                args["ending_within_days"] = date_ctx["within_days"]
            return _make_plan("notice_period.list_active", args, reason="Active notice period lookup")

        # 3. Terminations / Layoffs (strictly gated)
        if re.search(
            r"\b(?:terminat(?:ion|ions|ed|e)|layoffs?|laid\s+off|involuntary\s+exits?|"
            r"probation\s+failure|berkhast|nikala)\b",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if "completed" in low:
                args["status"] = "completed"
            elif "all" in low:
                args["status"] = "all"
            else:
                args["status"] = "in_progress"
            if "layoff" in low or "laid off" in low:
                args["exit_type"] = "layoff"
            return _make_plan("termination.list_in_progress", args, reason="Involuntary terminations lookup")

        # 4. Offboarding (distinct from notice period / resignation)
        if re.search(
            r"\b(?:offboarding|incomplete\s+offboarding|exit\s+clearance|no\s+dues|noc|"
            r"knowledge\s+transfer|fnf|full\s+and\s+final|exit\s+interview)\b",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("offboarding.list_pending", args, reason="Pending offboarding workflows")

        # 5. Resignations
        if re.search(r"\b(?:resign(?:ation|ations|ed|ing)?|istifa|istife)\b", low):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if "withdrawn" in low or "cancelled" in low or "all" in low:
                args["include_withdrawn"] = True
            if "pending hr" in low:
                args["status"] = "PENDING_HR_APPROVAL"
            elif "pending manager" in low:
                args["status"] = "PENDING_MANAGER_APPROVAL"
            return _make_plan("resignation.list_active", args, reason="Active resignations lookup")

        # 6. Payroll: Own payslip vs Pending salaries vs Payroll run status
        if re.search(r"\b(?:payslips?|salary\s+slips?|pay\s+slips?)\b", low) or (
            is_self and re.search(r"\b(?:salary|salaries|pay|ctc|compensation)\b", low)
        ):
            args = {"page": page, "limit": min(limit, 12)}
            if date_ctx["period_month"] is not None:
                args["period_month"] = date_ctx["period_month"]
            if date_ctx["period_year"] is not None:
                args["period_year"] = date_ctx["period_year"]
            return _make_plan("payroll.get_own_payslips", args, reason="Caller own payslips", save_dept=None)

        if re.search(
            r"(?:pending\s+salar|unpaid\s+salar|held\s+salar|failed\s+salar|salary\s+pending|"
            r"salaries\s+pending|salary\s+on\s+hold|salary\s+ruki|ki\s+salary\s+pending|"
            r"unpaid\s+employees?|who\s+hasn.?t\s+been\s+paid|kis\s+employee\s+ki\s+salary)",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if date_ctx["period_month"] is not None:
                args["period_month"] = date_ctx["period_month"]
            if date_ctx["period_year"] is not None:
                args["period_year"] = date_ctx["period_year"]
            if "hold" in low or "held" in low:
                args["payment_status"] = "HELD"
            elif "failed" in low:
                args["payment_status"] = "FAILED"
            return _make_plan("payroll.list_pending_payments", args, reason="Pending/unpaid salary payments")

        if re.search(
            r"\b(?:payroll\s+status|pay\s+cycle|payroll\s+run|received\s+(?:their\s+)?salar(?:y|ies)|"
            r"salar(?:y|ies)\s+received|salary\s+disbursed|salary\s+mil\s+gayi|payroll\s+summary|"
            r"payroll\s+processed|salary\s+release|kitne\s+employees\s+ko\s+salar(?:y|ies)?)\b",
            low,
        ):
            args = {}
            if date_ctx["period_month"] is not None:
                args["period_month"] = date_ctx["period_month"]
            if date_ctx["period_year"] is not None:
                args["period_year"] = date_ctx["period_year"]
            return _make_plan("payroll.get_run_status", args, reason="Organization payroll run status")

        # 7. Assets: pending returns vs assigned inventory
        if re.search(
            r"(?:pending\s+asset\s+return|asset\s+returns?|assets?\s+to\s+be\s+returned|"
            r"unreturned\s+asset|asset\s+wapas|assets?\s+wapas|laptop\s+return)",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("assets.list_pending_returns", args, reason="Pending exit asset returns")

        if re.search(r"\b(?:assets?|laptops?|hardware|devices?|inventory)\b", low):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if is_self:
                args["mine"] = True
            if emp_code:
                args["employee_id"] = emp_code
            if "available" in low or "unassigned" in low:
                args["status"] = "AVAILABLE"
            return _make_plan("assets.list_assigned", args, reason="Company assets lookup")

        # 8. Documents: expiring vs pending verification
        if re.search(
            r"(?:expir(?:ing|ed)\s+doc|documents?\s+expir|expire\s+hone\s+wale|khatam\s+hone\s+wale\s+doc)",
            low,
        ):
            args = {
                "page": page,
                "limit": limit,
                "within_days": date_ctx["within_days"] if date_ctx["within_days"] is not None else 30,
            }
            if active_dept:
                args["department"] = active_dept
            return _make_plan("documents.list_expiring", args, reason="Expiring documents lookup")

        if re.search(
            r"\b(?:documents?|document\s+verification|kyc|unverified\s+doc|missing\s+doc|doc\s+verify)\b",
            low,
        ):
            args = {"page": page, "limit": limit, "status": "PENDING"}
            if active_dept:
                args["department"] = active_dept
            if is_self:
                args["mine"] = True
            if emp_code:
                args["employee_id"] = emp_code
            if "verified" in low and "unverified" not in low and "pending" not in low:
                args["status"] = "APPROVED"
            elif "all" in low:
                args["status"] = "ALL"
            return _make_plan("documents.list_pending", args, reason="Document verification metadata lookup")

        # 9. Support / Helpdesk tickets
        if re.search(r"\b(?:support\s+tickets?|helpdesk|tickets?|sla\s+breach|open\s+issues?)\b", low):
            args = {"page": page, "limit": limit}
            if "open" in low:
                args["status"] = "open"
            elif "closed" in low or "resolved" in low:
                args["status"] = "resolved"
            if "assigned to me" in low or "mere tickets" in low:
                args["assigned_to_me"] = True
            if "sla" in low and "breach" in low:
                args["sla_breached"] = True
            if "high" in low or "urgent" in low or "critical" in low:
                args["priority"] = "high" if "high" in low else ("urgent" if "urgent" in low else "critical")
            return _make_plan("support.list_tickets", args, reason="Helpdesk tickets lookup")

        # 10. Performance reviews
        if re.search(
            r"\b(?:performance\s+reviews?|pending\s+reviews?|appraisals?|360\s+reviews?|"
            r"training\s+assignments?|mandatory\s+training|lms\s+enrollments?)\b",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if "completed" in low:
                args["status"] = "COMPLETED"
            elif "all" in low:
                args["status"] = "ALL"
            else:
                args["status"] = "PENDING"
            return _make_plan("performance.list_pending_reviews", args, reason="Performance reviews & training lookup")

        # 11. Attendance (compare departments, absent, late/missing checkout, history, daily summary)
        if re.search(
            r"(?:compare\s+attendance|attendance\s+across\s+departments?|department[\s_-]*wise\s+attendance|"
            r"attendance\s+by\s+department|attendance\s+comparison)",
            low,
        ):
            end_d = date_ctx["end_date"] or today
            start_d = date_ctx["start_date"] or (end_d - timedelta(days=6))
            args = {
                "group_by": "department",
                "start_date": start_d,
                "end_date": end_d,
                "page": page,
                "limit": limit,
            }
            if active_dept:
                args["department"] = active_dept
            return _make_plan("attendance.employee_history", args, reason="Department attendance comparison")

        if re.search(r"\b(?:not\s+checked\s+out|haven.?t\s+checked\s+out|missing\s+check[\s_-]?out|checkout\s+nahi)\b", low):
            args = {
                "target_date": date_ctx["target_date"] or today,
                "mode": "missing_checkout",
                "page": page,
                "limit": limit,
            }
            if active_dept:
                args["department"] = active_dept
            return _make_plan("attendance.list_late", args, reason="Missing check-outs lookup")

        if re.search(r"\b(?:came\s+late|late\s+today|late\s+arrivals?|late\s+kaun|der\s+se|late\s+employees?)\b", low):
            args = {
                "target_date": date_ctx["target_date"] or today,
                "mode": "late",
                "page": page,
                "limit": limit,
            }
            if active_dept:
                args["department"] = active_dept
            return _make_plan("attendance.list_late", args, reason="Late arrivals lookup")

        if re.search(r"\b(?:absent|gair\s+hazir|absentee)\b", low):
            target_d = date_ctx["target_date"] or today
            # "How many of them are absent today?" -> daily_summary returns ok with exact absent count;
            # "Who is absent today?" / "Aaj kaun absent hai?" -> list_absent returns employee table.
            if re.search(r"\b(?:how\s+many|kitne|count|summary)\b", low) and not re.search(r"\b(?:who|kaun|list|which)\b", low):
                args = {"target_date": target_d}
                if active_dept:
                    args["department"] = active_dept
                return _make_plan("attendance.daily_summary", args, reason="Absent count via daily attendance summary")
            args = {"target_date": target_d, "page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("attendance.list_absent", args, reason="Absent employees list")

        if re.search(r"\battendance\b", low) and (
            is_self
            or date_ctx["within_days"] is not None
            or (date_ctx["start_date"] and date_ctx["end_date"] and date_ctx["start_date"] != date_ctx["end_date"])
            or "history" in low
            or "last" in low
            or "pichle" in low
            or emp_code is not None
        ):
            end_d = date_ctx["end_date"] or today
            start_d = date_ctx["start_date"] or (end_d - timedelta(days=6))
            args = {
                "start_date": start_d,
                "end_date": end_d,
                "group_by": "day",
                "page": page,
                "limit": limit,
            }
            if is_self:
                args["mine"] = True
            elif emp_code:
                args["employee_id"] = emp_code
            else:
                target_name = _extract_person_name_query(cleaned)
                if target_name:
                    args["employee_name"] = target_name
            if active_dept and not is_self:
                args["department"] = active_dept
            return _make_plan("attendance.employee_history", args, reason="Attendance history lookup")

        if re.search(r"\b(?:attendance|checked\s+in|present\s+today|wfh\s+today|haziri)\b", low):
            args = {"target_date": date_ctx["target_date"] or today}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("attendance.daily_summary", args, reason="Daily attendance summary")

        # 12. Leave (balance vs pending requests vs who is on leave vs leave policy)
        if re.search(r"\b(?:leave\s+policy|chutti\s+policy|leave\s+rules?|holiday\s+policy)\b", low):
            return _make_plan(
                "organization.get_settings",
                {"topic": "leave", "policy_query": cleaned},
                reason="Leave policy & settings lookup",
                save_dept=None,
            )

        if re.search(
            r"\b(?:leave\s+balance|remaining\s+leave|comp[\s_-]?off|chutti\s+balance|"
            r"kitni\s+chutti\s+bachi|kitne\s+leave\s+bache)\b",
            low,
        ):
            args = {}
            if is_self or not _extract_person_name_query(cleaned):
                args["mine"] = True
            if emp_code:
                args.pop("mine", None)
                args["employee_id"] = emp_code
            else:
                person = _extract_person_name_query(cleaned)
                if person and not is_self:
                    args.pop("mine", None)
                    args["employee_name"] = person
            if date_ctx["period_year"] is not None:
                args["year"] = date_ctx["period_year"]
            return _make_plan("leave.get_balance", args, reason="Leave balance lookup", save_dept=None)

        if re.search(
            r"\b(?:pending\s+leave|leave\s+requests?|leave\s+approvals?|pending\s+chutti|"
            r"chutti\s+ki\s+application|approve\s+.*leave)\b",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if emp_code:
                args["employee_id"] = emp_code
            return _make_plan("leave.list_pending", args, reason="Pending leave requests")

        if re.search(r"\b(?:on\s+leave|chutti\s+par|leave\s+(?:today|tomorrow|this|next|last))\b", low):
            start_d = date_ctx["start_date"] or today
            end_d = date_ctx["end_date"] or start_d
            args = {
                "status": "APPROVED",
                "start_date": start_d,
                "end_date": end_d,
                "page": page,
                "limit": limit,
            }
            if active_dept:
                args["department"] = active_dept
            return _make_plan("leave.list_current", args, reason="Employees on leave in range")

        # 13. Recruitment (jobs vs pipeline/interviews/candidates)
        if re.search(
            r"\b(?:interviews?|interview\s+schedules?|candidates?|recruitment\s+pipeline|"
            r"hiring\s+pipeline|pipeline|applicants?|job\s+requisitions?|requisitions?|offers?)\b",
            low,
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("recruitment.pipeline_summary", args, reason="Recruitment pipeline & interviews")

        if re.search(
            r"\b(?:open\s+jobs?|open\s+positions?|job\s+openings?|vacancies|active\s+jobs?|"
            r"published\s+jobs?|hiring\s+positions?|khali\s+posts?)\b",
            low,
        ):
            args = {"status": "OPEN", "page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("recruitment.list_jobs", args, reason="Open job positions")

        # 14. Organization settings / Holidays / Policies / Working days / Shifts
        if re.search(
            r"\b(?:organization\s+settings?|company\s+settings?|working\s+days?|office\s+timings?|"
            r"shift\s+timings?|holidays?|holiday\s+list|company\s+policy|hr\s+polic(?:y|ies)|"
            r"wfh\s+policy|remote\s+work\s+policy|attendance\s+policy|payroll\s+settings?|"
            r"security\s+policy|aane\s+wali\s+chuttiyan)\b",
            low,
        ):
            topic = "general"
            if "holiday" in low or "chuttiyan" in low:
                topic = "holidays"
            elif "payroll" in low:
                topic = "payroll"
            elif "security" in low:
                topic = "security"
            elif "working day" in low or "shift" in low or "timing" in low:
                topic = "shifts"
            elif "leave" in low:
                topic = "leave"
            args = {"topic": topic}
            if "policy" in low or "policies" in low or "rules" in low:
                args["policy_query"] = cleaned
            return _make_plan("organization.get_settings", args, reason="Organization settings & policies", save_dept=None)

        # 15. Onboarding (pending tasks vs joining summary vs follow-up joined filter)
        if re.search(r"\b(?:pending\s+onboarding|onboarding\s+tasks?|incomplete\s+onboarding|onboarding\s+status|upcoming\s+joiners?)\b", low):
            args = {"page": page, "limit": limit}
            if emp_code:
                args["employee_id"] = emp_code
            return _make_plan("onboarding.list_pending", args, reason="Pending onboarding tasks & upcoming joiners")

        # Follow-up "Show only employees who joined this month" -> employees.list when refining an employee list or explicit list cue
        if re.search(r"\b(?:joined|hired|new\s+joiners?|new\s+hires?|join\s+hue)\b", low):
            j_from = date_ctx["start_date"] or today.replace(day=1)
            j_to = min(date_ctx["end_date"] or today, today)
            if (follow_up or prior_ctx.get("last_tool") == "employees.list" or re.search(r"\b(?:show\s+only|list\s+employees)\b", low)) and not re.search(
                r"\b(?:how\s+many|kitne|count|summary)\b", low
            ):
                args = {
                    "joined_from": j_from,
                    "joined_to": j_to,
                    "page": page,
                    "limit": limit,
                }
                if active_dept:
                    args["department"] = active_dept
                return _make_plan("employees.list", args, reason="Filtered employees by joining date")
            args = {
                "joined_from": j_from,
                "joined_to": j_to,
                "page": page,
                "limit": limit,
            }
            if active_dept:
                args["department"] = active_dept
            return _make_plan("onboarding.joining_summary", args, reason="New joiners summary")

        # 16. Reporting hierarchy ("Who reports to <manager>?") & Departments / Designations
        if re.search(r"\b(?:reports?\s+to|reporting\s+to|direct\s+reports?|kiske\s+under|ko\s+kaun\s+report)\b", low):
            mgr_name = _extract_manager_name(cleaned)
            args = {"include_reporting_tree": True}
            if mgr_name:
                args["manager_name"] = mgr_name
            elif emp_code:
                args["manager_id"] = emp_code
            else:
                return _make_plan(
                    "departments.distribution",
                    {},
                    confidence=0.6,
                    clarification_prompt="Please specify the manager's name or employee ID to view their direct reports.",
                )
            return _make_plan("departments.distribution", args, reason="Manager reporting hierarchy")

        if re.search(
            r"\b(?:department[\s_-]*wise.*distribution|department\s+distribution|department\s+breakdown|"
            r"employees?\s+per\s+department|headcount\s+by\s+department|distribution\s+across\s+departments?)\b",
            low,
        ):
            args = {}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("departments.distribution", args, reason="Department headcount distribution")

        if re.search(r"\b(?:mere|my|hamare)\s+department\s+mein\s+kitne\b", low) or (
            re.search(r"\b(?:my|mere|hamare)\s+department\b", low) and re.search(r"\b(?:how\s+many|kitne|count|employees?)\b", low)
        ):
            dept_target = active_dept or ctx.department_name
            args = {}
            if dept_target:
                args["department"] = dept_target
            return _make_plan("employees.count", args, reason="Department headcount for caller's department", save_dept=dept_target)

        if re.search(r"\b(?:list|show|what|all|kaunse)\s+departments?\b", low) or low in {"departments", "department list"}:
            return _make_plan("departments.list", {"page": page, "limit": limit}, reason="List company departments")

        if re.search(r"\b(?:designations?|job\s+titles?)\b", low):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("designations.list", args, reason="List company designations")

        # 17. Organizational HR summary / Pending HR tasks
        if re.search(
            r"\b(?:organizational\s+hr\s+summary|hr\s+summary|workforce\s+summary|workforce\s+overview|"
            r"pending\s+hr\s+tasks?|hr\s+dashboard|company\s+overview|organization\s+overview)\b",
            low,
        ):
            if ctx.is_super_admin:
                return _make_plan("platform.get_summary", {"include_plan_breakdown": True}, reason="Super Admin platform summary", save_dept=None)
            args = {"target_date": date_ctx["target_date"] or today}
            if active_dept:
                args["department"] = active_dept
            return _make_plan("analytics.workforce_summary", args, reason="Organizational HR summary")

        # 18. Employees: profile, search, count, list
        if re.search(
            r"\b(?:my\s+employee\s+information|my\s+profile|my\s+details|my\s+info|"
            r"mera\s+profile|meri\s+details|apni\s+details|who\s+am\s+i)\b",
            low,
        ):
            return _make_plan("employees.get_profile", {"mine": True}, reason="Caller's own employee profile", save_dept=None)

        if emp_code and re.search(r"\b(?:profile|details|info|about|who\s+is)\b", low):
            return _make_plan("employees.get_profile", {"employee_id": emp_code}, reason="Employee profile by ID")

        if re.search(r"\b(?:find|search|lookup|look\s+up|khojo|dhundho)\b.*\b(?:employee|staff|person|member|by\s+name)\b", low) or re.search(
            r"\b(?:find|search)\s+[A-Z][a-z]+", cleaned
        ):
            q_person = emp_code or _extract_person_name_query(cleaned)
            if not q_person:
                return _make_plan(
                    "employees.search",
                    {},
                    confidence=0.85,
                    clarification_prompt="Please provide the employee's name, employee ID (e.g. EMP-001), or email to search.",
                )
            return _make_plan(
                "employees.search",
                {"query": q_person, "disambiguate": True, "page": page, "limit": limit},
                reason="Employee search",
            )

        if re.search(
            r"\b(?:how\s+many\s+(?:active\s+)?employees?|total\s+(?:active\s+)?employees?|"
            r"headcount|kitne\s+employees?|total\s+staff|employee\s+count)\b",
            low,
        ) or (active_dept and re.search(r"\b(?:how\s+many|kitne|count)\b", low)):
            args = {}
            if active_dept:
                args["department"] = active_dept
            if "intern" in low:
                args["employment_type"] = "INTERN"
            elif "contract" in low:
                args["employment_type"] = "CONTRACT"
            elif "inactive" in low:
                args["status"] = "INACTIVE"
            return _make_plan("employees.count", args, reason="Employee headcount")

        if re.search(r"\b(?:employees?|staff|directory|interns?|contract\s+employees?)\b", low) or (
            active_dept and re.search(r"\b(?:show|list|get|who\s+are)\b", low)
        ):
            args = {"page": page, "limit": limit}
            if active_dept:
                args["department"] = active_dept
            if "intern" in low:
                args["employment_type"] = "INTERN"
            elif "contract" in low:
                args["employment_type"] = "CONTRACT"
            elif "inactive" in low:
                args["status"] = "INACTIVE"
            elif "active" in low:
                args["status"] = "ACTIVE"
            if emp_code:
                args["search"] = emp_code
            return _make_plan("employees.list", args, reason="Employees directory listing")

        # Low-confidence fallback (allows optional Ollama tool-calling refiner)
        return ToolPlan(
            tool_calls=[],
            confidence=0.2,
            language_hint=lang,
            tool_context={"company_id": str(ctx.company_id) if ctx.company_id else "", "language_hint": lang},
            follow_up_applied=follow_up,
        )

    async def plan(
        self,
        query: str,
        ctx: AISecurityContext,
        *,
        history_messages: list[Any] | None = None,
        page: int = 1,
        limit: int = 20,
        allow_llm_refiner: bool = True,
    ) -> ToolPlan:
        """Plan tool call(s) deterministically, falling back to Ollama tool-calling refiner when needed."""
        det_plan = self.plan_deterministic(
            query,
            ctx,
            history_messages=history_messages,
            page=page,
            limit=limit,
        )
        if det_plan.clarification_prompt or det_plan.confidence >= 0.75:
            return det_plan

        if (
            not allow_llm_refiner
            or not getattr(settings, "OLLAMA_ENABLED", True)
            or not self.circuit_breaker.allow_request()
        ):
            return det_plan

        ollama_tools = self.registry.get_ollama_tools_schema(ctx)
        if not ollama_tools:
            return det_plan

        today = get_company_today(ctx.company_timezone)
        prior_ctx = extract_prior_tool_context(history_messages, ctx.company_id)
        system_msg = (
            "You are the OFC360 HR tool router. Select ONLY from the provided read-only tools "
            "to answer the user's HR question. Never invent parameters like company_id, tenant_id, or role. "
            f"Today's date in company timezone ({ctx.company_timezone}) is {today.isoformat()}. "
            f"Prior conversation context: {json.dumps(prior_ctx, default=str)}."
        )
        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": query[:1500]},
        ]

        try:
            from app.llm.client import get_llm_client

            llm = get_llm_client()
            timeout_sec = min(15.0, float(getattr(settings, "AI_CHAT_TIMEOUT_SECONDS", 30) or 30))
            response = await asyncio.wait_for(
                llm.chat_full(
                    messages,
                    temperature=0.1,
                    max_tokens=512,
                    tools=ollama_tools,
                ),
                timeout=timeout_sec,
            )
            if getattr(response, "finish_reason", "") == "error_fallback":
                self.circuit_breaker.record_failure(response.content)
                return det_plan

            self.circuit_breaker.record_success()
            raw_calls = getattr(response, "tool_calls", None) or []
            if not raw_calls:
                return det_plan

            max_calls = max(1, int(getattr(settings, "AI_MAX_TOOL_CALLS_PER_TURN", 4) or 4))
            planned_calls: list[PlannedToolCall] = []
            for call in raw_calls[:max_calls]:
                if not isinstance(call, dict):
                    continue
                fn_block = call.get("function") if isinstance(call.get("function"), dict) else call
                raw_name = fn_block.get("name")
                raw_args = fn_block.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except json.JSONDecodeError:
                        raw_args = {}
                if not isinstance(raw_args, dict):
                    raw_args = {}
                defn = self.registry.resolve_tool(str(raw_name or ""))
                if defn is None or not defn.access_check(ctx):
                    continue
                planned_calls.append(
                    PlannedToolCall(
                        tool_name=defn.name,
                        args=raw_args,
                        reason="LLM tool-calling refiner",
                        confidence=0.8,
                    )
                )

            if planned_calls:
                first_args = planned_calls[0].args
                tc = {
                    "last_tool": planned_calls[0].tool_name,
                    "company_id": str(ctx.company_id) if ctx.company_id else "",
                    "language_hint": det_plan.language_hint,
                }
                if first_args.get("department"):
                    tc["department"] = first_args["department"]
                return ToolPlan(
                    tool_calls=planned_calls,
                    confidence=0.8,
                    language_hint=det_plan.language_hint,
                    tool_context=tc,
                    follow_up_applied=det_plan.follow_up_applied,
                    used_llm_planner=True,
                )
        except Exception as exc:
            self.circuit_breaker.record_failure(exc)
            logger.debug("LLM tool-calling refiner skipped/failed: %s", exc)

        return det_plan
