"""Tests for the AI part, using a fake model so no real model is needed."""

import copy
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import assistant  # noqa: E402

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(BASE, "data", "course_info.json"), encoding="utf-8") as f:
    COURSE = json.load(f)
with open(os.path.join(BASE, "data", "sample_emails.json"), encoding="utf-8") as f:
    EMAILS = json.load(f)
BY_ID = {e["id"]: e for e in EMAILS}
WEB = COURSE["courses"][0]  # Web Application Development
DB = COURSE["courses"][1]  # Databases


def fake_model(answer):
    """Returns a stand-in for the model that always gives the same answer."""
    def ask(system_prompt, user_prompt, schema=None, max_tokens=None):
        return answer if isinstance(answer, str) else json.dumps(answer)
    return ask


def sort_answer(**changes):
    answer = {"category": "deadline", "course_item": "a1-deadline", "summary": "Asks when assignment 1 is due."}
    answer.update(changes)
    return answer


def test_good_ai_sorting_is_used():
    result = assistant.analyse_email(BY_ID["e01"], COURSE, ask=fake_model(sort_answer()))
    assert result["source"] == "ai"
    assert result["course_item"] == "a1-deadline"
    assert result["needs_teacher"] is False
    assert result["urgency"] == "low"


def test_reply_facts_come_from_course_info():
    result = assistant.analyse_email(BY_ID["e01"], COURSE, ask=fake_model(sort_answer()))
    assert result["draft_source"] == "course_info"
    assert WEB["items"][0]["text"] in result["draft_reply"]
    assert result["draft_reply"].startswith("Hi Aino,")


def test_invalid_json_falls_back_to_rules():
    result = assistant.analyse_email(BY_ID["e01"], COURSE, ask=fake_model("not json at all"))
    assert result["source"] == "rules"
    assert "couldn't be read" in result["note"]


def test_unknown_course_item_is_rejected():
    result = assistant.analyse_email(BY_ID["e01"], COURSE, ask=fake_model(sort_answer(course_item="made-up-item")))
    assert result["source"] == "rules"
    assert "couldn't be read" in result["note"]


def test_extension_request_always_goes_to_teacher():
    answer = sort_answer(category="extension_request", course_item="late-policy")
    result = assistant.analyse_email(BY_ID["e05"], COURSE, ask=fake_model(answer))
    assert result["source"] == "ai"
    assert result["course_item"] is None
    assert result["related_item"] == "late-policy"
    assert result["needs_teacher"] is True
    assert assistant.DECISION_PLACEHOLDER in result["draft_reply"]


def test_model_not_reachable_falls_back_to_rules():
    def broken(*args, **kwargs):
        raise OSError("connection refused")
    result = assistant.analyse_email(BY_ID["e01"], COURSE, ask=broken)
    assert result["source"] == "rules"
    assert "couldn't be reached" in result["note"]


def test_urgency_is_decided_by_code():
    # The upload email mentions "tonight", so code marks it high whatever the model says.
    answer = sort_answer(category="technical", course_item="it-help")
    result = assistant.analyse_email(BY_ID["e04"], COURSE, ask=fake_model(answer))
    assert result["urgency"] == "high"


def test_ai_draft_that_grants_an_extension_is_rejected():
    answer = {"draft_reply": "Hi Emilia, your extension is granted. Take a week. [Teacher name]"}
    draft, reason = assistant.write_ai_draft(BY_ID["e05"], COURSE, "late-policy", ask=fake_model(answer))
    assert draft is None
    assert "only the teacher can decide" in reason


def test_good_ai_draft_is_used():
    answer = {"draft_reply": "Hi Emilia, I'm sorry to hear you've been ill. [Write your answer here] Best, [Teacher name]"}
    draft, reason = assistant.write_ai_draft(BY_ID["e05"], COURSE, "late-policy", ask=fake_model(answer))
    assert reason is None
    assert "sorry to hear" in draft


def test_rule_based_results_for_all_sample_emails():
    expected = {
        "e01": "deadline", "e02": "deadline", "e03": "instructions", "e04": "technical",
        "e05": "extension_request", "e06": "submission", "e07": "deadline", "e08": "exam",
        "e09": "group_work", "e10": "personal", "e11": "instructions", "e12": "grading",
    }
    for email_id, category in expected.items():
        result = assistant.analyse_email(BY_ID[email_id], COURSE, use_model=False)
        assert result["category"] == category, email_id


def test_similar_questions_are_grouped():
    students = [e for e in EMAILS if assistant.is_student_email(e, COURSE)]
    results = {e["id"]: assistant.analyse_email(e, COURSE, use_model=False) for e in students}
    groups = assistant.group_similar(students, results, COURSE)
    by_item = {g["item"]["id"]: [e["id"] for e in g["emails"]] for g in groups}
    assert by_item["a1-deadline"] == ["e01", "e02", "e07"]
    assert by_item["instructions"] == ["e03", "e11"]


def test_announcement_is_friendly_and_accurate():
    item = WEB["items"][1]
    text = assistant.announcement(item, COURSE)
    assert item["text"] in text
    assert text.startswith("Hi everyone!")
    assert "Several of you" not in text


def test_model_never_sees_the_student_name():
    seen = []

    def spy(system_prompt, user_prompt, schema=None, max_tokens=None):
        seen.append(system_prompt + user_prompt)
        return json.dumps(sort_answer())

    assistant.analyse_email(BY_ID["e01"], COURSE, ask=spy)
    assistant.write_ai_draft(BY_ID["e01"], COURSE, None, ask=spy)
    for prompt in seen:
        assert "Aino" not in prompt
        assert "Virtanen" not in prompt


def test_real_name_is_put_back_in_the_ai_draft():
    answer = {"draft_reply": "Hi [Student],\n\n[Write your answer here]\n\nBest, [Teacher name]"}
    draft, _ = assistant.write_ai_draft(BY_ID["e05"], COURSE, "late-policy", ask=fake_model(answer))
    assert draft.startswith("Hi Emilia,")


def test_urgency_uses_the_teachers_words():
    course = dict(COURSE, urgent_words=["fever"])
    result = assistant.analyse_email(BY_ID["e05"], course, use_model=False)
    assert result["urgency"] == "high"
    assert result["urgent_word"] == "fever"


def test_rules_use_the_teachers_keywords_for_new_items():
    course = copy.deepcopy(COURSE)
    course["courses"][0]["items"].append({
        "id": "presentation", "title": "Presentation day",
        "text": "Presentations are on Friday 9 April.", "keywords": ["presentation"],
    })
    email = {"id": "x", "from": "Test Student", "subject": "Q", "body": "When is the presentation?"}
    result = assistant.analyse_email(email, course, use_model=False)
    assert result["course_item"] == "presentation"
    assert "Friday 9 April" in result["draft_reply"]


class FakeResponse:
    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps({"message": {"content": self.content}}).encode("utf-8")


def test_thinking_is_turned_off(monkeypatch):
    sent = []

    def fake_urlopen(request, timeout=None):
        sent.append(json.loads(request.data))
        return FakeResponse('{"ok": true}')

    monkeypatch.setattr(assistant.urllib.request, "urlopen", fake_urlopen)
    assert assistant.ask_ollama("s", "u", schema={}, max_tokens=10) == '{"ok": true}'
    assert sent[0]["think"] is False


def test_retries_without_think_if_ollama_refuses_it(monkeypatch):
    sent = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data)
        sent.append(body)
        if "think" in body:
            raise assistant.urllib.error.HTTPError(request.full_url, 400, "bad request", None, None)
        return FakeResponse('{"ok": true}')

    monkeypatch.setattr(assistant.urllib.request, "urlopen", fake_urlopen)
    assert assistant.ask_ollama("s", "u", schema={}, max_tokens=10) == '{"ok": true}'
    assert len(sent) == 2 and "think" not in sent[1]


def test_own_grade_question_goes_to_teacher_even_if_ai_says_grading():
    answer = sort_answer(category="grading", course_item="grading", summary="Asks about the grade.")
    result = assistant.analyse_email(BY_ID["e10"], COURSE, ask=fake_model(answer))
    assert result["category"] == "personal"
    assert result["needs_teacher"] is True
    assert result["course_item"] is None


def test_general_grading_question_stays_grading():
    answer = sort_answer(category="grading", course_item="grading", summary="Asks how the course is graded.")
    result = assistant.analyse_email(BY_ID["e12"], COURSE, ask=fake_model(answer))
    assert result["category"] == "grading"
    assert result["course_item"] == "grading"


def test_student_email_check():
    assert assistant.is_student_email(BY_ID["e01"], COURSE)
    assert not assistant.is_student_email(BY_ID["e14"], COURSE)  # a colleague
    assert not assistant.is_student_email(BY_ID["e15"], COURSE)  # personal Gmail
    assert not assistant.is_student_email({"address": "x@evilstudents.example.fi"}, COURSE)
    assert assistant.is_student_email(BY_ID["e14"], dict(COURSE, student_domains=[]))


def test_extension_rule_comes_from_the_teacher_not_the_ai():
    answer = sort_answer(category="extension_request", course_item="a1-deadline")
    result = assistant.analyse_email(BY_ID["e05"], COURSE, ask=fake_model(answer))
    assert result["related_item"] == "late-policy"


def test_greeting_when_name_is_an_email_address():
    email = {"id": "x", "from": "testi8@example.fi", "subject": "Exam", "body": "When is the retake?"}
    result = assistant.analyse_email(email, COURSE, use_model=False)
    assert result["draft_reply"].startswith("Hi there,")


def test_keyword_rules_overrule_an_unsure_ai():
    # The small model misread Joonas's Finnish retake question as personal.
    answer = sort_answer(category="personal", course_item="none", summary="General question.")
    result = assistant.analyse_email(BY_ID["e08"], COURSE, ask=fake_model(answer))
    assert result["category"] == "exam"
    assert result["course_item"] == "exam"
    assert "keyword rules picked the topic" in result["note"]


def test_real_personal_email_stays_personal():
    answer = sort_answer(category="personal", course_item="none", summary="Wants to discuss the grade.")
    result = assistant.analyse_email(BY_ID["e10"], COURSE, ask=fake_model(answer))
    assert result["category"] == "personal"


def test_weak_keyword_match_does_not_overrule_the_ai():
    email = {"id": "x", "from": "Test Student", "subject": "Hi", "body": "When can I come to talk to you about my situation?"}
    answer = sort_answer(category="personal", course_item="none", summary="Wants to talk.")
    result = assistant.analyse_email(email, COURSE, ask=fake_model(answer))
    assert result["category"] == "personal"


def test_keyword_rules_fix_a_wrong_course_info_item():
    # The AI put Joonas's Finnish retake question under the assignment deadline.
    answer = sort_answer(category="deadline", course_item="a1-deadline", summary="Asks about a deadline.")
    result = assistant.analyse_email(BY_ID["e08"], COURSE, ask=fake_model(answer))
    assert result["course_item"] == "exam"
    assert "didn't fit" in result["note"]


def test_right_ai_choice_is_kept():
    for email_id, item in [("e01", "a1-deadline"), ("e04", "it-help"), ("e06", "submission"), ("e12", "grading")]:
        answer = sort_answer(category="deadline", course_item=item)
        result = assistant.analyse_email(BY_ID[email_id], COURSE, ask=fake_model(answer))
        assert result["course_item"] == item, email_id
        assert result["source"] == "ai", email_id


# ---------- several courses ----------

def test_each_email_gets_its_course():
    expected = {"e01": "web-app", "e04": "web-app", "e16": "databases", "e17": "databases", "e18": "databases"}
    for email_id, course_id in expected.items():
        result = assistant.analyse_email(BY_ID[email_id], COURSE, use_model=False)
        assert result["course_id"] == course_id, email_id


def test_unclear_course_is_marked():
    # Ville doesn't say which course he means.
    result = assistant.analyse_email(BY_ID["e10"], COURSE, use_model=False)
    assert result["course_id"] is None


def test_ai_item_from_the_wrong_course_is_fixed():
    # Sofia names the Databases course, but the AI picks the Web App assignment deadline.
    answer = sort_answer(category="deadline", course_item="a1-deadline")
    result = assistant.analyse_email(BY_ID["e17"], COURSE, ask=fake_model(answer))
    assert result["course_id"] == "databases"
    assert result["course_item"] == "db-project"


def test_groups_never_mix_courses():
    students = [e for e in EMAILS if assistant.is_student_email(e, COURSE)]
    results = {e["id"]: assistant.analyse_email(e, COURSE, use_model=False) for e in students}
    groups = assistant.group_similar(students, results, COURSE)
    by_item = {g["item"]["id"]: [e["id"] for e in g["emails"]] for g in groups}
    assert by_item["db-project"] == ["e17", "e18"]
    assert by_item["db-server"] == ["e16", "e19"]
    for group in groups:
        courses = {results[e["id"]]["course_id"] for e in group["emails"]}
        assert courses == {group["item"]["course_id"]}


def test_each_course_has_its_own_extension_rule():
    email = {"id": "x", "from": "Test Student", "subject": "Database project",
             "body": "I've been sick, could I get more time for the database project?"}
    result = assistant.analyse_email(email, COURSE, use_model=False)
    assert result["course_id"] == "databases"
    assert result["related_item"] == "db-late"


def test_old_one_course_settings_still_work():
    old = {"course": "My course", "teacher": "T", "student_domains": [], "extension_item": None,
           "urgent_words": [], "items": WEB["items"]}
    settings = assistant.normalise_settings(old)
    assert settings["courses"][0]["name"] == "My course"
    assert len(assistant.all_items(settings)) == len(WEB["items"])
