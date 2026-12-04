"""Tests for the Flask pages, run in demo mode (no AI model needed)."""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DEMO_MODE"] = "1"

import pytest  # noqa: E402

import app as app_module  # noqa: E402
from store import Store  # noqa: E402


@pytest.fixture
def client(tmp_path):
    app_module.store = Store(str(tmp_path), app_module.DEFAULT_SETTINGS)
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        yield client


def analyse(client):
    client.post("/analyse")
    for _ in range(100):
        if not app_module.progress["running"]:
            break
        time.sleep(0.05)


def page(client, url):
    return client.get(url).get_data(as_text=True)


def test_inbox_before_sorting(client):
    html = page(client, "/")
    assert "Sort my emails" in html
    assert "Aino Virtanen" in html
    assert "Test version." in html


def test_sorting_groups_and_flags(client):
    analyse(client)
    html = page(client, "/")
    assert "3 students asked: Assignment 1 deadline" in html
    assert "Needs your attention" in html
    assert "Urgent" in html
    # The urgent upload problem is listed under attention, before the quick replies.
    assert html.index("Omar Haddad") < html.index("Quick replies")


def test_urgent_email_shows_the_reason(client):
    analyse(client)
    assert "the email mentions &#34;tonight&#34;" in page(client, "/email/e04") \
        or 'the email mentions "tonight"' in page(client, "/email/e04")


def test_extension_request_shows_related_rule(client):
    analyse(client)
    html = page(client, "/email/e05")
    assert "Course rule that may help you decide" in html
    assert "Late submissions" in html


def test_saving_needs_a_real_answer(client):
    analyse(client)
    draft = "Hi Emilia,\n\n[Write your answer here]\n\nBest"
    client.post("/email/e05/decide", data={"action": "approve", "reply": draft})
    assert "e05" not in app_module.store.load()["decisions"]

    client.post("/email/e05/decide", data={"action": "approve", "reply": "Hi Emilia, you can submit by Monday."})
    assert app_module.store.load()["decisions"]["e05"]["status"] == "approved"
    assert "you can submit by Monday" in page(client, "/drafts")


def test_one_reply_for_all_answers_every_email(client):
    analyse(client)
    client.post("/group/a1-deadline/decide", data={"action": "approve", "reply": "Hi everyone, the deadline is Friday."})
    decisions = app_module.store.load()["decisions"]
    for email_id in ["e01", "e02", "e07"]:
        assert decisions[email_id]["status"] == "answered_by_announcement"
    assert "Answered in one reply for all" in page(client, "/email/e01")


def test_try_an_email(client):
    html = client.post("/try", data={"body": "Hi, when is the exam retake?"}).get_data(as_text=True)
    assert "Exam" in html
    assert "4 May 2027" in html


def test_ai_button_when_ai_is_off_changes_nothing(client):
    analyse(client)
    before = app_module.store.load()["results"]["e05"]["draft_reply"]
    client.post("/email/e05/ai-draft")
    assert app_module.store.load()["results"]["e05"]["draft_reply"] == before


def test_ai_reply_is_saved_when_model_answers(client, monkeypatch):
    analyse(client)
    monkeypatch.setattr(app_module, "ai_ready", lambda: (True, "AI is on."))
    monkeypatch.setattr(app_module.assistant, "write_ai_draft",
                        lambda email, course, related: ("Hi Emilia, sorry you've been ill. [Write your answer here]", None))
    client.post("/email/e05/ai-draft")
    assert app_module.store.load()["results"]["e05"]["draft_source"] == "ai"
    assert "sorry you" in page(client, "/email/e05")


# ---------- settings ----------

def settings_form(cfg, **changes):
    """Builds the settings form the same way the page sends it."""
    form = {
        "teacher": cfg["teacher"],
        "student_domains": ", ".join(cfg["student_domains"]),
        "urgent_words": ", ".join(cfg["urgent_words"]),
        "course_key": [c["id"] for c in cfg["courses"]] + ["__newcourse"],
        "course_name": [c["name"] for c in cfg["courses"]] + [""],
        "course_keywords": [", ".join(c["keywords"]) for c in cfg["courses"]] + [""],
        "item_course": [], "item_id": [], "item_title": [], "item_text": [], "item_keywords": [],
    }
    for c in cfg["courses"]:
        form[f"ext__{c['id']}"] = c["extension_item"] or ""
        for i in c["items"] + [{"id": "", "title": "", "text": "", "keywords": []}]:
            form["item_course"].append(c["id"])
            form["item_id"].append(i["id"])
            form["item_title"].append(i["title"])
            form["item_text"].append(i["text"])
            form["item_keywords"].append(", ".join(i["keywords"]))
    form.update(changes)
    return form


def set_field(form, item_id, field, value):
    form[field][form["item_id"].index(item_id)] = value


def new_row(form, course_id):
    """Index of the empty "add a new item" row of a course."""
    return next(n for n, (c, i) in enumerate(zip(form["item_course"], form["item_id"])) if c == course_id and i == "")


def test_settings_change_the_replies(client):
    form = settings_form(app_module.store.load_settings(), teacher="Maria Teacher")
    set_field(form, "a1-deadline", "item_text", "Assignment 1 is now due on Monday 15 March 2027 at 16:00.")
    client.post("/settings", data=form)
    analyse(client)
    html = page(client, "/email/e01") + page(client, "/group/a1-deadline")
    assert "Monday 15 March 2027" in html
    assert "Maria Teacher" in html


def test_add_and_remove_course_info(client):
    form = settings_form(app_module.store.load_settings())
    row = new_row(form, "web-app")
    form["item_title"][row] = "Project presentation day"
    form["item_text"][row] = "The presentations are on Friday 9 April 2027."
    form["item_keywords"][row] = "presentation, esitys"
    form["delete"] = ["teams"]
    client.post("/settings", data=form)
    web = app_module.store.load_settings()["courses"][0]
    ids = [i["id"] for i in web["items"]]
    assert "teams" not in ids
    assert "project-presentation-day" in ids


def test_item_without_answer_is_not_saved(client):
    form = settings_form(app_module.store.load_settings())
    form["item_title"][new_row(form, "web-app")] = "Only a title"
    html = client.post("/settings", data=form, follow_redirects=True).get_data(as_text=True)
    assert "needs both a title and an answer" in html
    assert app_module.store.load_settings() == app_module.DEFAULT_SETTINGS


def test_urgent_words_come_from_settings(client):
    client.post("/settings", data=settings_form(app_module.store.load_settings(), urgent_words="fever"))
    analyse(client)
    result = app_module.store.load()["results"]
    assert result["e05"]["urgency"] == "high"
    assert result["e05"]["urgent_word"] == "fever"
    assert result["e04"]["urgency"] != "high"  # "tonight" is no longer an urgent word


def test_add_and_remove_a_course(client):
    form = settings_form(app_module.store.load_settings())
    form["course_name"][-1] = "Software Testing"
    form["course_keywords"][-1] = "testing, testaus"
    form["course_delete"] = ["databases"]
    client.post("/settings", data=form)
    names = [c["name"] for c in app_module.store.load_settings()["courses"]]
    assert names == ["Web Application Development", "Software Testing"]


def test_cannot_remove_every_course(client):
    form = settings_form(app_module.store.load_settings(), course_delete=["web-app", "databases"])
    html = client.post("/settings", data=form, follow_redirects=True).get_data(as_text=True)
    assert "Keep at least one course" in html


def test_restore_sample_settings(client):
    course = app_module.store.load_settings()
    client.post("/settings", data=settings_form(course, teacher="Someone Else"))
    client.post("/settings/restore")
    assert app_module.store.load_settings() == app_module.DEFAULT_SETTINGS


def test_about_page(client):
    html = page(client, "/about")
    assert "runs on this computer" in html
    assert "[Student]" in html


def test_inbox_shows_when_emails_were_sorted(client):
    analyse(client)
    html = page(client, "/")
    assert "Sorted today at" in html
    assert "Sort my emails again" in html


def test_ai_button_shows_it_is_working(client, monkeypatch):
    analyse(client)
    monkeypatch.setattr(app_module, "ai_ready", lambda: (True, "AI is on."))
    assert "AI is writing your reply" in page(client, "/email/e05")


def test_only_student_emails_are_sorted(client):
    analyse(client)
    results = app_module.store.load()["results"]
    assert len(results) == 16
    for email_id in ["e13", "e14", "e15"]:
        assert email_id not in results
    html = page(client, "/")
    assert "3 non-student emails skipped" in html
    assert "Hanna Saarinen" not in html  # skipped emails are only counted, not listed
    assert "16 student emails" in html
    assert "2 courses" in html


def test_empty_student_domains_lets_every_email_through(client):
    course = app_module.store.load_settings()
    client.post("/settings", data=settings_form(course, student_domains=""))
    analyse(client)
    assert len(app_module.store.load()["results"]) == 19


def test_teacher_picks_the_extension_rule(client):
    form = settings_form(app_module.store.load_settings(), **{"ext__web-app": "a1-deadline"})
    client.post("/settings", data=form)
    analyse(client)
    assert app_module.store.load()["results"]["e05"]["related_item"] == "a1-deadline"


def test_new_item_can_be_the_extension_rule(client):
    form = settings_form(app_module.store.load_settings(), **{"ext__web-app": "__new__"})
    row = new_row(form, "web-app")
    form["item_title"][row] = "Extensions"
    form["item_text"][row] = "Ask for an extension before the deadline and attach a doctor's note."
    client.post("/settings", data=form)
    assert app_module.store.load_settings()["courses"][0]["extension_item"] == "extensions"


def test_try_page_says_it_is_a_preview(client):
    html = page(client, "/try")
    assert "only a preview" in html
    assert "Reading the email" in html
    assert "Student's name" in html or "Student&#39;s name" in html


def test_settings_page_is_easy_to_follow(client):
    html = page(client, "/settings")
    assert "There are 4 things to set up" in html
    assert "<details" in html
    assert "Use for extension requests" in html


def test_sorting_again_asks_first(client):
    analyse(client)
    assert "Sorting again removes your saved drafts" in page(client, "/")


def test_course_shown_next_to_each_name(client):
    analyse(client)
    html = page(client, "/")
    assert "Databases" in html
    assert "Course not clear" in html  # Ville doesn't say which course
    assert "Web Application Development" in page(client, "/email/e01")


# ---------- editing a saved draft again ----------

def test_edit_again_brings_the_saved_text_back(client):
    analyse(client)
    client.post("/email/e05/decide", data={"action": "approve", "reply": "Hi Emilia, you can submit by Monday."})
    client.post("/drafts/email/e05/edit")
    assert "e05" not in app_module.store.load()["decisions"]
    html = page(client, "/email/e05")
    assert "you can submit by Monday" in html
    assert "Your saved reply" in html
    assert "you can submit by Monday" not in page(client, "/drafts")


def test_remove_draft_reopens_the_email(client):
    analyse(client)
    client.post("/email/e01/decide", data={"action": "approve", "reply": "Hi Aino, Friday."})
    client.post("/drafts/email/e01/remove")
    assert "e01" not in app_module.store.load()["decisions"]
    assert "No saved replies yet" in page(client, "/drafts")


def test_edit_again_for_one_reply_for_all(client):
    analyse(client)
    client.post("/group/a1-deadline/decide", data={"action": "approve", "reply": "Hi everyone, Friday at 23:59."})
    client.post("/drafts/group/a1-deadline/edit")
    decisions = app_module.store.load()["decisions"]
    assert "group:a1-deadline" not in decisions
    for email_id in ["e01", "e02", "e07"]:
        assert email_id not in decisions
    assert "Hi everyone, Friday at 23:59." in page(client, "/group/a1-deadline")


def test_quick_reply_explains_why_there_is_no_ai_button(client):
    analyse(client)
    html = page(client, "/email/e06")
    assert "No AI needed" in html
    assert "Let AI write a personal reply" not in html


def test_new_reply_after_rejecting_a_draft(client):
    analyse(client)
    client.post("/email/e05/decide", data={"action": "reject"})
    assert "Write a new reply" in page(client, "/email/e05")
    client.post("/email/e05/new-reply")
    assert "e05" not in app_module.store.load()["decisions"]
    html = page(client, "/email/e05")
    assert "Save to email drafts" in html
    assert "[Write your answer here]" in html


def test_new_group_reply_after_rejecting(client):
    analyse(client)
    client.post("/group/a1-deadline/decide", data={"action": "reject"})
    client.post("/group/a1-deadline/new-reply")
    assert "group:a1-deadline" not in app_module.store.load()["decisions"]
    assert "Hi everyone!" in page(client, "/group/a1-deadline")
