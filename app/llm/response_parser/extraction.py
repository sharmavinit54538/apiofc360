"""JSON extraction from raw LLM responses."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# Regex patterns for extracting JSON from LLM output
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_JSON_BLOCK_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```",
    re.DOTALL | re.IGNORECASE,
)


class JSONExtractionMixin:
    """Methods for extracting JSON blocks and arrays from LLM response text."""

    @staticmethod
    def _strip_reasoning_and_fences(text: str) -> str:
        """Remove reasoning tags and outer markdown code fences safely."""
        cleaned = _THINK_BLOCK_RE.sub("", text).strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines and lines[0].strip().startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()
        return cleaned

    @staticmethod
    def _iter_balanced_candidates(text: str) -> list[str]:
        """Find balanced {...} or [...] JSON candidates, respecting string literals."""
        candidates: list[str] = []
        n = len(text)
        idx = 0
        while idx < n:
            ch = text[idx]
            if ch not in "{[":
                idx += 1
                continue
            stack = [ch]
            in_str = False
            escaped = False
            pos = idx + 1
            while pos < n and stack:
                c = text[pos]
                if in_str:
                    if escaped:
                        escaped = False
                    elif c == "\\":
                        escaped = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c in "{[":
                        stack.append(c)
                    elif c == "}" and stack[-1] == "{":
                        stack.pop()
                    elif c == "]" and stack[-1] == "[":
                        stack.pop()
                pos += 1
            if not stack:
                candidates.append(text[idx:pos])
                idx = pos
            else:
                idx += 1
        return candidates

    @staticmethod
    def extract_json(text: str) -> dict[str, Any] | list[Any] | None:
        """Extract the first valid JSON object or array from LLM output."""
        if not text or not text.strip():
            return None

        cleaned = JSONExtractionMixin._strip_reasoning_and_fences(text)

        # 1. Try fenced markdown blocks in original text
        for match in _JSON_BLOCK_RE.finditer(text):
            candidate = match.group(1).strip()
            parsed = JSONExtractionMixin._try_parse(candidate)
            if parsed is not None:
                return parsed

        # 2. Try direct parse of cleaned text
        parsed = JSONExtractionMixin._try_parse(cleaned)
        if parsed is not None:
            return parsed

        # 3. Try balanced JSON object/array candidates (handles prose before/after JSON)
        for candidate in JSONExtractionMixin._iter_balanced_candidates(cleaned):
            parsed = JSONExtractionMixin._try_parse(candidate)
            if parsed is not None:
                return parsed

        logger.warning("ResponseParser: no valid JSON found in LLM output (len=%d)", len(text))
        return None

    @staticmethod
    def extract_json_object(text: str) -> dict[str, Any]:
        """Extract JSON object, returning empty dict on failure."""
        result = JSONExtractionMixin.extract_json(text)
        if isinstance(result, dict):
            return result
        return {}

    @staticmethod
    def extract_json_array(text: str) -> list[Any]:
        """Extract JSON array, returning empty list on failure."""
        result = JSONExtractionMixin.extract_json(text)
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            # Try to find an array value inside the dict
            for val in result.values():
                if isinstance(val, list):
                    return val
        return []

    @staticmethod
    def _try_parse(text: str) -> dict[str, Any] | list[Any] | None:
        """Attempt to parse text as JSON, returning None on failure."""
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            fixed = JSONExtractionMixin._fix_common_json_errors(text)
            try:
                return json.loads(fixed)
            except json.JSONDecodeError:
                return None

    @staticmethod
    def _strip_comments_outside_strings(text: str) -> str:
        """Strip JS-style // comments only outside JSON string literals (preserves URLs)."""
        out: list[str] = []
        in_str = False
        escaped = False
        i = 0
        n = len(text)
        while i < n:
            c = text[i]
            if in_str:
                out.append(c)
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_str = False
                i += 1
            else:
                if c == '"':
                    in_str = True
                    out.append(c)
                    i += 1
                elif c == "/" and i + 1 < n and text[i + 1] == "/":
                    while i < n and text[i] != "\n":
                        i += 1
                else:
                    out.append(c)
                    i += 1
        return "".join(out)

    @staticmethod
    def _fix_common_json_errors(text: str) -> str:
        """Attempt to fix common LLM JSON formatting errors safely."""
        text = JSONExtractionMixin._strip_comments_outside_strings(text)
        text = re.sub(r",\s*([}\]])", r"\1", text)
        text = re.sub(r"\bNone\b", "null", text)
        text = re.sub(r"\bTrue\b", "true", text)
        text = re.sub(r"\bFalse\b", "false", text)
        return text
