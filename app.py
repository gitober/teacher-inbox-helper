"""Teacher Inbox Helper: a small Flask app that helps a teacher answer student emails faster.

Run with:  flask --app app run
"""

import json
import os
import re
import threading
from datetime import datetime

from flask import Flask, abort, flash, redirect, render_template, request, url_for

import assistant
from store import Store

BASE = os.path.dirname(os.path.abspath(__file__))


def load_json(name):
    """Reads a JSON file from the data folder."""
    with open(os.path.join(BASE, "data", name), encoding="utf-8") as f:
        return json.load(f)


# The sample settings. The teacher can change them on the Settings page.
DEFAULT_SETTINGS = load_json("course_info.json")
EMAILS = load_json("sample_emails.json")
EMAILS_BY_ID = {e["id"]: e for e in EMAILS}

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "local-demo-only")
store = Store(app.instance_path, DEFAULT_SETTINGS)

# Set DEMO_MODE=1 to skip the AI model and use the keyword rules.
DEMO_MODE = os.environ.get("DEMO_MODE") == "1"

STATUS_LABELS = {
    "approved": "Saved to drafts",
    "rejected": "Draft removed",
    "answered_by_announcement": "Answered in one reply for all",
}

progress = {"running": False, "done": 0, "total": len(EMAILS)}
progress_lock = threading.Lock()


def settings():
    """Gets the teacher's settings, updated to the newest format."""
    return assistant.normalise_settings(store.load_settings())


def ai_ready():
    """Tells whether the AI is on, and the message shown at the top of the page."""
    if DEMO_MODE:
        return False, "AI is off (demo mode). Emails are sorted with simple keyword rules."
    return assistant.model_status()


def find_group(item_id, results, cfg):
    """Finds the group of emails that ask about the same course info item."""
    groups = assistant.group_similar(EMAILS, results, cfg)
    return next((g for g in groups if g["item"]["id"] == item_id), None)


def student_emails(cfg):
    """Only emails from student addresses go to the helper and the AI."""
    return [e for e in EMAILS if assistant.is_student_email(e, cfg)]


def run_analysis(use_model, cfg):
    """Sorts all student emails in the background and keeps count for the progress page."""
    results = {}
    for email in student_emails(cfg):
        results[email["id"]] = assistant.analyse_email(email, cfg, use_model=use_model)
        with progress_lock:
            progress["done"] += 1
    store.save_results(results)
    with progress_lock:
        progress["running"] = False


def sorted_label(value):
    """Turns the saved sorting time into plain words, like "today at 11:20"."""
    if not value:
        return None
    when = datetime.fromisoformat(value)
    if when.date() == datetime.now().date():
        return f"today at {when:%H:%M}"
    return f"on {when.day} {when:%b} at {when:%H:%M}"


@app.template_filter("status_label")
def status_label(status):
    """Turns a saved status into words for the page, like "Saved to drafts"."""
    return STATUS_LABELS.get(status, status)


@app.context_processor
def common():
    """Gives every page the settings, course names and AI status."""
    ready, message = ai_ready()
    cfg = settings()
    return {
        "ai_ready": ready,
        "ai_message": message,
        "categories": assistant.CATEGORIES,
        "cfg": cfg,
        "course_names": {c["id"]: c["name"] for c in cfg["courses"]},
        "placeholder": assistant.DECISION_PLACEHOLDER,
    }


# ---------- inbox ----------

@app.route("/")
def inbox():
    """Shows the inbox, grouped into sections, with the urgent emails first."""
    with progress_lock:
        if progress["running"]:
            return redirect(url_for("analysing"))
    cfg = settings()
    state = store.load()
    results, decisions = state["results"], state["decisions"]

    students = student_emails(cfg)
    student_ids = {e["id"] for e in students}
    left_out = [e for e in EMAILS if e["id"] not in student_ids]
    rows = [
        {"email": e, "result": results.get(e["id"]), "decision": decisions.get(e["id"])}
        for e in students
    ]
    order = {"high": 0, "normal": 1, "low": 2}
    # Urgent emails always come first, even when the course info has an answer.
    needs_you = [
        r for r in rows
        if r["result"] and (r["result"]["needs_teacher"] or r["result"]["urgency"] == "high")
    ]
    needs_you.sort(key=lambda r: order[r["result"]["urgency"]])
    groups = assistant.group_similar(EMAILS, results, cfg) if results else []
    for group in groups:
        group["decision"] = decisions.get(f"group:{group['item']['id']}")
    grouped_ids = {e["id"] for g in groups for e in g["emails"]}
    attention_ids = {r["email"]["id"] for r in needs_you}
    others = [r for r in rows if r["result"] and r["email"]["id"] not in grouped_ids | attention_ids]
    others.sort(key=lambda r: order[r["result"]["urgency"]])

    return render_template(
        "inbox.html",
        analysed=bool(results),
        all_count=len(EMAILS),
        student_count=len(students),
        left_out=left_out,
        sorted_at=sorted_label(state.get("sorted_at")),
        needs_you=needs_you,
        groups=groups,
        others=others,
        rows=rows,
        open_count=sum(1 for r in needs_you if not r["decision"]),
        saved=sum(1 for d in decisions.values() if d["status"] == "approved"),
    )


@app.post("/analyse")
def analyse():
    """Starts sorting the emails and shows the progress page."""
    with progress_lock:
        if progress["running"]:
            return redirect(url_for("analysing"))
        cfg = settings()
        progress.update(running=True, done=0, total=max(len(student_emails(cfg)), 1))
    use_model = ai_ready()[0]
    threading.Thread(target=run_analysis, args=(use_model, cfg), daemon=True).start()
    return redirect(url_for("analysing"))


@app.route("/analysing")
def analysing():
    """Shows the progress page until sorting is done."""
    with progress_lock:
        snapshot = dict(progress)
    if not snapshot["running"]:
        return redirect(url_for("inbox"))
    return render_template("analysing.html", progress=snapshot)


@app.post("/reset")
def reset():
    """Makes the inbox unsorted again and removes saved drafts."""
    store.reset()
    flash("Test data reset. Your emails are unsorted again and your saved drafts were removed.")
    return redirect(url_for("inbox"))


# ---------- one email ----------

@app.route("/email/<email_id>")
def email_detail(email_id):
    """Shows one email, what the helper found and the reply draft."""
    email = EMAILS_BY_ID.get(email_id) or abort(404)
    state = store.load()
    result = state["results"].get(email_id)
    if not result:
        return redirect(url_for("inbox"))
    items = assistant.items_by_id(settings())
    return render_template(
        "email.html",
        email=email,
        result=result,
        item=items.get(result["course_item"]),
        related=items.get(result.get("related_item")),
        decision=state["decisions"].get(email_id),
    )


@app.post("/email/<email_id>/decide")
def decide_email(email_id):
    """Saves the reply to drafts, or marks the draft as not used."""
    if email_id not in EMAILS_BY_ID:
        abort(404)
    action = request.form.get("action")
    text = request.form.get("reply", "").strip()
    if action == "approve":
        if assistant.DECISION_PLACEHOLDER in text:
            flash(f"Please replace {assistant.DECISION_PLACEHOLDER} with your own answer before saving.")
            return redirect(url_for("email_detail", email_id=email_id))
        store.decide(email_id, "approved", text)
        flash("Saved to your email drafts. Nothing has been sent yet.")
    elif action == "reject":
        store.decide(email_id, "rejected")
        flash("Draft removed. You can still write a new reply from the email's page.")
    return redirect(url_for("inbox"))


@app.post("/email/<email_id>/new-reply")
def new_reply(email_id):
    """After "Don't use this draft": opens the email again with a fresh starter draft."""
    email = EMAILS_BY_ID.get(email_id) or abort(404)
    result = store.load()["results"].get(email_id) or abort(404)
    result["draft_reply"] = assistant.code_draft(email, settings(), result["course_item"])
    result["draft_source"] = "course_info" if result["course_item"] else "template"
    store.update_result(email_id, result)
    store.undo_decision(email_id)
    return redirect(url_for("email_detail", email_id=email_id))


@app.post("/group/<item_id>/new-reply")
def new_group_reply(item_id):
    """After "Don't use this draft" on one reply for all: opens it again with a fresh draft."""
    store.keep_group_text(item_id, "")
    store.undo_decision(f"group:{item_id}")
    return redirect(url_for("group_detail", item_id=item_id))


@app.post("/email/<email_id>/ai-draft")
def ai_draft(email_id):
    """Asks the AI for a personal reply for one email. Only runs when the teacher clicks."""
    email = EMAILS_BY_ID.get(email_id) or abort(404)
    result = store.load()["results"].get(email_id) or abort(404)
    if not ai_ready()[0]:
        flash("AI is off, so it can't write a reply right now.")
        return redirect(url_for("email_detail", email_id=email_id))
    draft, reason = assistant.write_ai_draft(email, settings(), result.get("related_item"))
    if draft is None:
        if reason == assistant.UNREACHABLE:
            flash("The AI could not be reached, so your draft stays as it was.")
        else:
            if reason.startswith("promised"):
                flash("The AI reply wasn't used, because it promised something only you can decide. Your draft stays as it was.")
            else:
                flash("The AI's reply couldn't be read, so your draft stays as it was. Please try again.")
    else:
        result["draft_reply"] = draft
        result["draft_source"] = "ai"
        store.update_result(email_id, result)
        flash("The AI wrote a reply. Check it carefully before saving.")
    return redirect(url_for("email_detail", email_id=email_id))


# ---------- one reply for many students ----------

@app.route("/group/<item_id>")
def group_detail(item_id):
    """Shows a group of similar emails and one reply for all of them."""
    cfg = settings()
    state = store.load()
    group = find_group(item_id, state["results"], cfg) or abort(404)
    return render_template(
        "group.html",
        group=group,
        draft=state.get("group_texts", {}).get(item_id) or assistant.announcement(group["item"], cfg),
        decision=state["decisions"].get(f"group:{item_id}"),
    )


@app.post("/group/<item_id>/decide")
def decide_group(item_id):
    """Saves the one reply for all, or marks it as not used."""
    group = find_group(item_id, store.load()["results"], settings()) or abort(404)
    if request.form.get("action") == "approve":
        store.decide(f"group:{item_id}", "approved", request.form.get("reply", "").strip())
        for email in group["emails"]:
            store.decide(email["id"], "answered_by_announcement")
        flash(f"Saved to your email drafts. Nothing has been sent yet. This one reply answers {len(group['emails'])} emails.")
    else:
        store.decide(f"group:{item_id}", "rejected")
        flash("Draft removed. The emails stay in your inbox.")
    return redirect(url_for("inbox"))


# ---------- email drafts ----------

@app.route("/drafts")
def drafts():
    """Shows all the replies the teacher has saved."""
    items = assistant.items_by_id(settings())
    saved = []
    for key, decision in store.load()["decisions"].items():
        if decision["status"] != "approved":
            continue
        if key.startswith("group:"):
            item_id = key.split(":", 1)[1]
            item = items.get(item_id)
            subject = f"{item['course_name']}: {item['title']}" if item else "Course announcement"
            saved.append({"kind": "group", "id": item_id, "to": "Everyone on the course (Moodle or BCC)",
                          "subject": subject, "text": decision["final_text"], "at": decision["decided_at"]})
        elif key in EMAILS_BY_ID:
            email = EMAILS_BY_ID[key]
            saved.append({"kind": "email", "id": key, "to": email["from"], "subject": "Re: " + email["subject"],
                          "text": decision["final_text"], "at": decision["decided_at"]})
    return render_template("drafts.html", saved=saved)


def reopen(kind, item_id, keep_text):
    """Takes a saved reply out of the drafts. With keep_text, the saved text goes back into the editor."""
    state = store.load()
    if kind == "email":
        decision = state["decisions"].get(item_id)
        result = state["results"].get(item_id)
        if not decision or not result:
            abort(404)
        if keep_text and decision.get("final_text"):
            result["draft_reply"] = decision["final_text"]
            result["draft_source"] = "edited"
            store.update_result(item_id, result)
        store.undo_decision(item_id)
        return url_for("email_detail", email_id=item_id)
    if kind == "group":
        decision = state["decisions"].get(f"group:{item_id}")
        if not decision:
            abort(404)
        if keep_text and decision.get("final_text"):
            store.keep_group_text(item_id, decision["final_text"])
        store.undo_decision(f"group:{item_id}")
        # The emails that this one reply answered are open again too.
        for key, d in state["decisions"].items():
            if d["status"] == "answered_by_announcement" and state["results"].get(key, {}).get("course_item") == item_id:
                store.undo_decision(key)
        return url_for("group_detail", item_id=item_id)
    abort(404)


@app.post("/drafts/<kind>/<item_id>/edit")
def edit_draft(kind, item_id):
    """Opens a saved reply again so the teacher can edit it."""
    target = reopen(kind, item_id, keep_text=True)
    flash("Your saved reply is back here. Edit it and save it again when you're ready.")
    return redirect(target)


@app.post("/drafts/<kind>/<item_id>/remove")
def remove_draft(kind, item_id):
    """Removes a saved reply and puts the email back in the inbox."""
    reopen(kind, item_id, keep_text=False)
    flash("Draft removed. The email is back in your inbox, not answered yet.")
    return redirect(url_for("drafts"))


# ---------- try your own email ----------

@app.route("/try", methods=["GET", "POST"])
def try_email():
    """Lets the teacher write a test email and see how it would be sorted."""
    result, email = None, None
    if request.method == "POST":
        body = request.form.get("body", "").strip()[:3000]
        if body:
            email = {
                "id": "try",
                "from": request.form.get("sender", "").strip()[:80] or "Test Student",
                "subject": request.form.get("subject", "").strip()[:150] or "(no subject)",
                "body": body,
            }
            result = assistant.analyse_email(email, settings(), use_model=ai_ready()[0])
    return render_template("try.html", result=result, email=email)


# ---------- settings ----------

MAX_TITLE, MAX_TEXT, MAX_WORD, MAX_NAME = 80, 600, 30, 80


def split_words(text):
    """Turns text from a form field into a list of words, split by commas or new lines."""
    words = [w.strip().lower() for w in re.split(r"[,\n]", text or "")]
    return [w[:MAX_WORD] for w in words if w]


def make_id(title, taken):
    """Makes a short id from a title, like "exam-date", that is not taken yet."""
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "item"
    new_id, n = base, 2
    while new_id in taken:
        new_id, n = f"{base}-{n}", n + 1
    return new_id


def read_settings_form(form, current):
    """Turns the settings form into a settings dict. Returns (settings, error).

    The form has one card per course. Each course has its own name, its own words that
    point to it, its own course info items and its own rule for extension requests.
    """
    known_courses = {c["id"] for c in current["courses"]}
    known_items = {i["id"] for i in assistant.all_items(current)}
    deleted_courses = set(form.getlist("course_delete"))
    deleted_items = set(form.getlist("delete"))

    # 1. The courses
    courses, keys = [], {}
    for key, name, words in zip(form.getlist("course_key"), form.getlist("course_name"), form.getlist("course_keywords")):
        name = name.strip()[:MAX_NAME]
        if key in deleted_courses:
            continue
        if key == "__newcourse":
            if not name:
                continue  # the empty "add a course" card
            course_id = make_id(name, known_courses | {c["id"] for c in courses})
        elif key in known_courses:
            if not name:
                return None, "Each course needs a name."
            course_id = key
        else:
            continue
        course = {"id": course_id, "name": name, "keywords": split_words(words), "extension_item": None, "items": []}
        courses.append(course)
        keys[key] = course
    if not courses:
        return None, "Keep at least one course."

    # 2. The course info items, each inside its own course
    taken = set()
    rows = zip(form.getlist("item_course"), form.getlist("item_id"), form.getlist("item_title"),
               form.getlist("item_text"), form.getlist("item_keywords"))
    for course_key, form_id, title, text, words in rows:
        course = keys.get(course_key)
        title, text = title.strip(), text.strip()
        if course is None or (form_id and form_id in deleted_items):
            continue
        if not form_id and not title and not text:
            continue  # an empty "add a new item" row
        if not title or not text:
            return None, "Each course info item needs both a title and an answer."
        if len(title) > MAX_TITLE or len(text) > MAX_TEXT:
            return None, f"Keep titles under {MAX_TITLE} characters and answers under {MAX_TEXT}."
        item_id = form_id
        if not item_id or item_id not in known_items or item_id in taken:
            item_id = make_id(title, taken | known_items)
        taken.add(item_id)
        course["items"].append({"id": item_id, "title": title, "text": text, "keywords": split_words(words)})
        # The rule for extension requests: an existing item, "__new__" for the new row, or none.
        chosen = form.get(f"ext__{course_key}", "")
        if (form_id and chosen == form_id) or (not form_id and chosen == "__new__"):
            course["extension_item"] = item_id

    return {
        "teacher": form.get("teacher", "").strip()[:MAX_NAME] or "[Teacher name]",
        "student_domains": [d.lstrip("@") for d in split_words(form.get("student_domains", ""))],
        "urgent_words": split_words(form.get("urgent_words", "")),
        "courses": courses,
    }, None


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    """Shows the settings page and saves the changes."""
    if request.method == "POST":
        new_settings, error = read_settings_form(request.form, settings())
        if error:
            flash(error)
        else:
            store.save_settings(new_settings)
            # Old results may point to info that changed, so the emails are sorted again from scratch.
            store.reset()
            flash("Settings saved. Sort your emails again to use them.")
        return redirect(url_for("settings_page"))
    return render_template("settings.html")


@app.post("/settings/restore")
def restore_settings():
    """Puts the sample settings back and makes the inbox unsorted again."""
    store.reset_settings()
    store.reset()
    flash("Sample settings restored. Sort your emails again to use them.")
    return redirect(url_for("settings_page"))


@app.route("/about")
def about():
    """Shows the About & privacy page."""
    return render_template("about.html", model=assistant.OLLAMA_MODEL)


if __name__ == "__main__":
    app.run(debug=True)
