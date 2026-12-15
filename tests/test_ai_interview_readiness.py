"""Regression tests for the AI interview release blockers. No network or database."""
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import interview_engine as engine
from app.services.ai_interview_service import public_state
from app.services.interview_media import expire_recordings


def provider(**response):
    return NS(chat_full=AsyncMock(return_value=NS(
        content=json.dumps(response), finish_reason="stop"
    )))


QUESTION = NS(question_text="How do you handle errors in a React application?",
              expected_answer="try-catch")
OFF_TOPIC = ("I used semantic buttons and links, focus restoration and arrow keys for the inventory grid. "
             "I tested Tab, Shift Tab and Escape manually, then used NVDA and axe to catch regressions.")
RELEVANT = "I use try-catch for failed requests and React error boundaries for rendering failures."


@pytest.mark.parametrize("rubric", ["[", "[]", "", None, "N/A", "answers may vary", "keywords", "React"])
def test_bad_rubric_does_not_consume_a_question_slot(rubric):
    rows = []
    question = {"text": QUESTION.question_text}
    engine.collect([{**question, "expected_answer": rubric},
                    {**question, "expected_answer": "error boundaries, logging"}], rows, set())
    assert [row["expected_answer"] for row in rows] == ["error boundaries, logging"]


@pytest.mark.asyncio
async def test_unrelated_answer_cannot_get_credit_for_incidental_word():
    llm = provider(score=8, feedback="Handles errors", evidence="catch regressions")
    result = await engine.grade(llm, "Frontend Developer", QUESTION, OFF_TOPIC, True, "en")
    assert result.score is None
    assert not result.follow_up
    llm.chat_full.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("quote,feedback,score", [
    ("React error boundaries", "Handles rendering failures", 8),
    ("React error boundaries", "Unrelated answer", None),
    ("Uses centralized error logging", "Handles rendering failures", None),
    ("", "Handles rendering failures", None),
    ("failed requests", "Handles rendering failures", None),
])
async def test_grade_needs_a_relevant_verbatim_quote(quote, feedback, score):
    llm = provider(score=8, feedback=feedback, evidence=quote, follow_up="")
    result = await engine.grade(llm, "Frontend Developer", QUESTION, RELEVANT, False, "en")
    assert result.score == score


@pytest.mark.asyncio
async def test_invalid_model_output_only_retries_missing_questions():
    first = [{"text": f"How did you test {topic}?", "expected_answer": "unit tests, mocks"}
             for topic in ("payments", "accessibility", "keyboard controls", "validation")]
    last = {"text": "How did you test rendering?", "expected_answer": "performance metrics"}
    llm = NS(chat_full=AsyncMock(side_effect=[
        NS(finish_reason="stop", content=json.dumps({"questions": first + [{**last, "expected_answer": "[]"}]})),
        NS(finish_reason="stop", content=json.dumps({"questions": [last]})),
    ]))
    rows = await engine.generate(llm, "Frontend Developer", "Build a React dashboard",
                                 "Built accessible navigation for a store dashboard.", "en", compact=True)
    assert len(rows) == 5
    assert rows[-1]["expected_answer"] == last["expected_answer"]
    schema = llm.chat_full.await_args.kwargs["json_schema"]
    assert schema["properties"]["questions"]["maxItems"] == 1


def test_no_percentage_for_partially_evaluated_interview():
    rows = [NS(score=score, communication_analysis={"evaluation_status": status})
            for score, status in [(8, "COMPLETED"), (0, "REVIEW_REQUIRED")]]
    assert engine.aggregate(rows)[0] is None


@pytest.mark.parametrize("mode,needs_video", [("TEXT", False), ("VIDEO", True)])
def test_preparation_state(mode, needs_video):
    from datetime import datetime, timezone
    view = public_state(NS(
        run=NS(id=1, status="SCHEDULED", interview_type=mode, current_question_index=0),
        inv=NS(id=2, device_check_completed=False, consent_given=False, expires_at=datetime.now(timezone.utc)),
        questions=[], app=NS(first_name="Test", last_name="Only"),
        job=NS(title="Engineer"), round=NS(round_name="AI"), company=NS(name="Test"),
    ))
    assert view["requires_device_check"] is needs_video
    assert view["requires_consent"] is needs_video
    assert ("Recordings expire" in view["consent_text"]) is needs_video
    assert not view["consent_given"]


@pytest.mark.asyncio
async def test_cleanup_rejects_unexpected_key_without_deleting_files():
    db = NS(scalars=AsyncMock(return_value=Mock(all=Mock(return_value=[
        NS(storage_key="bad/key.webm", status="COMPLETED")
    ]))), commit=AsyncMock())
    with pytest.raises((ValueError, RuntimeError)):
        await expire_recordings(db, apply=True)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeating_question_does_not_earn_credit():
    llm = provider(score=10, evidence="React application", feedback="Great")
    result = await engine.grade(llm, "Developer", QUESTION, QUESTION.question_text, False, "en")
    assert result.score is None
    llm.chat_full.assert_not_awaited()


@pytest.mark.asyncio
async def test_grade_carries_evidence_from_answer_into_review():
    llm = provider(score=8, feedback="Handles errors", evidence=RELEVANT)
    result = await engine.grade(llm, "Developer", QUESTION, RELEVANT, False, "en")
    options = llm.chat_full.await_args.kwargs["json_schema"]["properties"]["evidence"]["enum"]
    assert options == ["", RELEVANT]
    assert result.evidence == RELEVANT


@pytest.mark.parametrize("path,secret", [
    ("/api/v1/ai-interview/sessions/private-link/answer", "private-link"),
    ("/api/v2/interview-ws/session/private-link", "private-link"),
    ("/ai-interview/" + "x"*43, "x"*43),
    ("/api/v1/ai-interview/results?page=1&search=Sensitive%20Name&limit=20", "Sensitive"),
    ("/join?invitation_token=private-link", "private-link"),
])
def test_access_log_redacts_interview_data_and_preserves_uvicorn_args(path, secret):
    import logging
    from app.core.interview_paths import InterviewLogFilter
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 1, '%s - "%s %s HTTP/%s" %d',
                               ("localhost", "GET", path, "1.1", 200), None)
    record.color_message = "WebSocket " + path
    assert InterviewLogFilter().filter(record)
    assert len(record.args) == 5 and record.args[-1] == 200
    assert secret not in record.getMessage() + record.color_message
    assert "[redacted]" in record.getMessage()


@pytest.mark.asyncio
async def test_failed_dev_email_does_not_print_private_link(monkeypatch, capsys):
    from app.services import email_service as mail
    monkeypatch.setattr(mail, "settings", NS(ENVIRONMENT="local", DEBUG=True, is_production=False))
    monkeypatch.setattr(mail, "_send_via_smtp", Mock(side_effect=OSError("test failure")))
    delivered = await mail.send_email("user@example.invalid", "Invitation",
                                      "<p>https://example.invalid/ai-interview/private-token</p>")
    assert not delivered
    assert "private-token" not in capsys.readouterr().out
