"""Authorization + response-schema tests for the interview endpoints (Phase 1 hardening).

Covers the four endpoints the spec names (suggested-questions, evaluate-live-answer,
rate-question-answer, qa-evaluations) plus the schema narrowing on the token-authed mutating
endpoints. Every OpenAI path is monkeypatched — no test makes a real API call.
"""

import pytest

from app.api.v1 import interviews as interviews_api
from app.models.interview import InterviewSession
from tests.conftest import make_interview_session

SUGGESTED = "/api/v1/interviews/{sid}/suggested-questions"
EVALUATE = "/api/v1/interviews/{sid}/evaluate-live-answer"
RATE = "/api/v1/interviews/{sid}/rate-question-answer"
QA = "/api/v1/interviews/{sid}/qa-evaluations"
DECISION = "/api/v1/interviews/{sid}/interviewer-decision"

# Fields that must NEVER appear in a candidate/interviewer-facing response body.
SECRET_KEYS = {
    "join_token", "interviewer_join_token", "video_room_token",
    "transcript", "interviewer_transcript", "merged_transcript",
    "candidate_ip", "recording_file_path", "interviewer_recording_file_path",
}


@pytest.fixture()
def spy_ai(monkeypatch):
    """Replace the two interviewer AI functions with recording fakes. The counters let a test
    assert the model was NEVER reached on an unauthorized call (authorization must run first)."""
    called = {"questions": 0, "evaluate": 0}

    def fake_questions(**kwargs):
        called["questions"] += 1
        return [{
            "id": "q1", "category": "Technical Core", "question": "Explain database indexing",
            "context_reason": "core skill", "expected_concepts": ["b-tree"], "difficulty": "intermediate",
        }]

    def fake_evaluate(**kwargs):
        called["evaluate"] += 1
        return {
            "mode": "question", "accuracy_score": 70, "verdict": "solid",
            "concepts_covered": [], "concepts_missing": [], "depth_rating": "adequate",
            "fluff_detected": False, "teleprompter_speech_flag": False,
            "hr_summary": "ok", "suggested_followups": [], "suggested_followup": None,
        }

    monkeypatch.setattr(interviews_api, "generate_suggested_questions", fake_questions)
    monkeypatch.setattr(interviews_api, "evaluate_live_answer", fake_evaluate)
    return called


# ---- suggested-questions (interviewer token) ---------------------------------------------
def test_suggested_questions_blocks_anonymous(client, db_session, spy_ai):
    s = make_interview_session(db_session)
    res = client.get(SUGGESTED.format(sid=s.id))  # no token header at all
    assert res.status_code in (401, 403, 422)
    assert spy_ai["questions"] == 0  # the model is never reached without auth


def test_suggested_questions_rejects_wrong_token(client, db_session, spy_ai):
    s = make_interview_session(db_session)
    res = client.get(SUGGESTED.format(sid=s.id), headers={"X-Interviewer-Token": "wrong"})
    assert res.status_code == 403
    assert spy_ai["questions"] == 0


def test_suggested_questions_ok_with_interviewer_token(client, db_session, spy_ai):
    s = make_interview_session(db_session)
    res = client.get(SUGGESTED.format(sid=s.id), headers={"X-Interviewer-Token": s.interviewer_join_token})
    assert res.status_code == 200, res.text
    assert spy_ai["questions"] == 1


# ---- evaluate-live-answer (interviewer token) --------------------------------------------
def test_evaluate_blocks_anonymous(client, db_session, spy_ai):
    s = make_interview_session(db_session)
    res = client.post(EVALUATE.format(sid=s.id), json={"candidate_transcript": "a spoken answer about indexing"})
    assert res.status_code in (401, 403, 422)
    assert spy_ai["evaluate"] == 0  # no unauthenticated OpenAI call


def test_evaluate_ok_with_interviewer_token(client, db_session, spy_ai):
    s = make_interview_session(db_session)
    res = client.post(
        EVALUATE.format(sid=s.id),
        json={"candidate_transcript": "a real spoken answer about b-tree indexing and tradeoffs"},
        headers={"X-Interviewer-Token": s.interviewer_join_token},
    )
    assert res.status_code == 200, res.text
    assert spy_ai["evaluate"] == 1


# ---- rate-question-answer (interviewer token; must not mutate when unauthorized) ---------
def _rating_payload():
    return {"question_id": "q1", "question_text": "Explain indexing", "rating": "strong_pass", "accuracy_score": 90}


def test_rate_blocks_and_does_not_mutate(client, db_session):
    s = make_interview_session(db_session)
    res = client.post(RATE.format(sid=s.id), json=_rating_payload())  # no token
    assert res.status_code in (401, 403, 422)
    db_session.expire_all()
    assert (db_session.get(InterviewSession, s.id).qa_evaluations or []) == []  # unchanged


def test_rate_ok_with_interviewer_token(client, db_session):
    s = make_interview_session(db_session)
    res = client.post(RATE.format(sid=s.id), json=_rating_payload(),
                      headers={"X-Interviewer-Token": s.interviewer_join_token})
    assert res.status_code == 200, res.text
    db_session.expire_all()
    evals = db_session.get(InterviewSession, s.id).qa_evaluations
    assert len(evals) == 1 and evals[0]["rating"] == "strong_pass"


# ---- qa-evaluations (interviewer OR HR; candidate blocked) -------------------------------
def test_qa_evaluations_ok_for_interviewer(client, db_session):
    s = make_interview_session(db_session, qa_evaluations=[{"question_id": "q1", "rating": "strong_pass"}])
    res = client.get(QA.format(sid=s.id), headers={"X-Interviewer-Token": s.interviewer_join_token})
    assert res.status_code == 200
    assert res.json()[0]["rating"] == "strong_pass"


def test_qa_evaluations_ok_for_hr(auth_client, db_session):
    s = make_interview_session(db_session, qa_evaluations=[{"question_id": "q1"}])
    res = auth_client.get(QA.format(sid=s.id))  # authenticated via HR cookie
    assert res.status_code == 200


def test_qa_evaluations_blocks_candidate_token(client, db_session):
    s = make_interview_session(db_session)
    # The candidate holds only the join token — it must NOT grant access to evaluations.
    res = client.get(QA.format(sid=s.id), headers={"X-Interview-Token": s.join_token})
    assert res.status_code == 401


def test_qa_evaluations_blocks_anonymous(client, db_session):
    s = make_interview_session(db_session)
    assert client.get(QA.format(sid=s.id)).status_code == 401


# ---- response schema narrowing (no secret leak back to the interviewer) ------------------
def test_interviewer_decision_response_hides_secrets(client, db_session):
    s = make_interview_session(db_session)
    res = client.post(
        DECISION.format(sid=s.id),
        json={"decision": "proceed", "notes": "looked solid"},
        headers={"X-Interviewer-Token": s.interviewer_join_token},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    # SessionCompletionOut carries only completion state.
    assert set(body.keys()) == {"id", "status", "transcript_status"}
    assert not (SECRET_KEYS & set(body.keys()))
