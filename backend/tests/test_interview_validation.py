"""Request-validation tests for the interview schemas (Phase 2 hardening).

Schema-level tests exercise the Pydantic constraints directly; a couple of endpoint-level tests
confirm the API returns 422 (and never reaches the OpenAI call) on a malformed payload.
"""

import pytest
from pydantic import ValidationError

from app.api.v1 import interviews as interviews_api
from app.schemas.interview import (
    EvaluateLiveAnswerRequest,
    RateQuestionAnswerRequest,
    SignalEventIn,
)
from tests.conftest import make_interview_session

RATE = "/api/v1/interviews/{sid}/rate-question-answer"
EVALUATE = "/api/v1/interviews/{sid}/evaluate-live-answer"


# ---- SignalEventIn --------------------------------------------------------------------------
def test_signal_rejects_negative_offset():
    with pytest.raises(ValidationError):
        SignalEventIn(signal_type="tab_switch", session_offset_ms=-1)


def test_signal_rejects_out_of_range_weight():
    with pytest.raises(ValidationError):
        SignalEventIn(signal_type="tab_switch", session_offset_ms=0, weight=999)


def test_signal_rejects_oversized_meta():
    with pytest.raises(ValidationError):
        SignalEventIn(signal_type="tab_switch", session_offset_ms=0,
                      meta={str(i): "x" for i in range(100)})


def test_signal_accepts_valid():
    ev = SignalEventIn(signal_type="tab_switch", session_offset_ms=1500, weight=3.0, meta={"k": "v"})
    assert ev.weight == 3.0 and ev.session_offset_ms == 1500


# ---- RateQuestionAnswerRequest --------------------------------------------------------------
def test_rate_rejects_unknown_rating():
    with pytest.raises(ValidationError):
        RateQuestionAnswerRequest(question_id="q1", question_text="Q", rating="made_up_value")


@pytest.mark.parametrize("score", [-5, 150, 100.5])
def test_rate_rejects_out_of_range_accuracy(score):
    with pytest.raises(ValidationError):
        RateQuestionAnswerRequest(question_id="q1", question_text="Q", rating="strong_pass", accuracy_score=score)


def test_rate_rejects_empty_question_id():
    with pytest.raises(ValidationError):
        RateQuestionAnswerRequest(question_id="", question_text="Q", rating="strong_pass")


def test_rate_rejects_overlong_concept():
    with pytest.raises(ValidationError):
        RateQuestionAnswerRequest(question_id="q1", question_text="Q", rating="strong_pass",
                                  concepts_covered=["x" * 300])


def test_rate_accepts_valid():
    req = RateQuestionAnswerRequest(question_id="q1", question_text="Explain indexing",
                                    rating="needs_followup", accuracy_score=55)
    assert req.rating == "needs_followup" and req.accuracy_score == 55
    assert req.concepts_covered == [] and req.concepts_missing == []  # default_factory, not shared


# ---- EvaluateLiveAnswerRequest --------------------------------------------------------------
def test_evaluate_caps_transcript_length():
    with pytest.raises(ValidationError):
        EvaluateLiveAnswerRequest(candidate_transcript="x" * 20001)


def test_evaluate_freeform_mode_still_valid():
    # No question_text → free-form mode; this MUST remain valid.
    req = EvaluateLiveAnswerRequest(candidate_transcript="just talking, no specific question")
    assert req.question_text is None and req.expected_concepts == []


# ---- endpoint-level: a malformed payload is rejected before any OpenAI call ------------------
def test_rate_endpoint_rejects_bad_rating(client, db_session):
    s = make_interview_session(db_session)
    res = client.post(
        RATE.format(sid=s.id),
        json={"question_id": "q1", "question_text": "Q", "rating": "made_up_value"},
        headers={"X-Interviewer-Token": s.interviewer_join_token},
    )
    assert res.status_code == 422


def test_evaluate_endpoint_rejects_huge_transcript(client, db_session, monkeypatch):
    s = make_interview_session(db_session)
    monkeypatch.setattr(
        interviews_api, "evaluate_live_answer",
        lambda **k: pytest.fail("evaluate_live_answer must not be called on a rejected payload"),
    )
    res = client.post(
        EVALUATE.format(sid=s.id),
        json={"candidate_transcript": "x" * 20001},
        headers={"X-Interviewer-Token": s.interviewer_join_token},
    )
    assert res.status_code == 422
