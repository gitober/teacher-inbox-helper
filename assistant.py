"""The AI part: reads and sorts student emails, and writes personal drafts on request.

How the work is split:
- The local AI model reads each email and suggests a category, the matching
  course info item and a one-line summary. This is a short answer, so it is
  fast enough on a normal laptop.
- Replies to questions the course info already answers are written by code,
  word for word from the course info, so the facts are always right.
- For emails that need the teacher, the AI can write a personal draft when the
  teacher asks for one. It is checked by code before it is shown.
- The code decides the urgency from the teacher's own urgent words, and the teacher
  edits and saves every reply. Nothing is ever sent automatically.
- The courses, their course info and the urgent words come from the teacher's Settings page.
  One inbox holds emails for all of the teacher's courses.

If the model is not running, or its answer fails the checks, a simple
rule-based fallback is used instead and the result says so.
"""

import json
import os
import re
import urllib.error
import urllib.request

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "bonsai-2:4b")
MODEL_TIMEOUT_SECONDS = 180

CATEGORIES = {
    "deadline": "Deadline question",
    "instructions": "Instructions or materials",
    "submission": "How to submit",
    "grading": "Grading",
    "exam": "Exam",
    "group_work": "Group work",
    "technical": "Technical problem",
    "extension_request": "Extension request",
    "personal": "Personal matter",
    "other": "Other",
}

# Categories where only the teacher can decide what happens.
TEACHER_DECIDES = {"extension_request", "personal"}

MAX_SUMMARY = 200
MAX_DRAFT = 1500
DECISION_PLACEHOLDER = "[Write your answer here]"

# Things a draft must never promise. Only the teacher can decide these.
FORBIDDEN_PATTERNS = [
    r"\bextension (is |has been )?(granted|approved)\b",
    r"\b(i|we) (have |will )?(grant|approve)d?\b",
    r"\byou (can|may) have (an |a )?(extra|more) (days?|time)\b",
    r"\b(grade|mark) (has been|will be|is now) (changed|raised|updated)\b",
    r"\bi will (change|raise|update) your (grade|mark)\b",
    r"\bguarantee",
]

# The urgent words and the course info come from the teacher's settings page.


# ---------- talking to the local model ----------

def model_status():
    """Returns (is_ready, message) for the banner at the top of the page."""
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=2) as response:
            data = json.load(response)
    except (urllib.error.URLError, OSError, ValueError):
        return False, "AI is off. Emails are sorted with simple keyword rules."
    names = [m.get("name", "") for m in data.get("models", [])]
    if OLLAMA_MODEL not in names:
        return False, "AI is off, because the AI model isn't downloaded yet. Emails are sorted with simple keyword rules."
    return True, "AI is on. Emails stay on this computer."


def _post_chat(body):
    """Sends one request to the local Ollama model and returns its answer."""
    request = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=MODEL_TIMEOUT_SECONDS) as response:
        return json.load(response)["message"]["content"]


def ask_ollama(system_prompt, user_prompt, schema, max_tokens):
    """Sends one request to the local Ollama model and returns its text answer."""
    body = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "format": schema,
        # Some models first write hidden "thinking" before the answer. That used up the
        # whole answer limit and left the answer empty, so thinking is turned off.
        "think": False,
        # A small context and a cap on answer length keep it fast on a laptop CPU.
        "options": {"temperature": 0.2, "num_ctx": 2048, "num_predict": max_tokens},
        "keep_alive": "10m",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        return _post_chat(body)
    except urllib.error.HTTPError as error:
        # An older Ollama or a model without thinking may not accept the setting, so try without it.
        if error.code != 400:
            raise
        body.pop("think")
        return _post_chat(body)


STUDENT = "[Student]"
UNREACHABLE = "could not be reached"


def without_name(text, email):
    """Removes the student's name before the text goes to the model.

    The model doesn't need to know who wrote the email to sort it, so it never sees the name.
    The teacher still sees everything in the app. This only catches the sender's own name,
    so it's a best effort, not a full anonymisation.
    """
    for part in email["from"].split():
        if len(part) > 1:
            text = re.sub(rf"\b{re.escape(part)}\b", STUDENT, text, flags=re.IGNORECASE)
    return text


def _parse(raw_text):
    """Reads the AI's answer as JSON, or says why it couldn't."""
    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        return None, "was not valid JSON"
    if not isinstance(data, dict):
        return None, "was not a JSON object"
    return data, None


# ---------- the teacher's settings and courses ----------

def normalise_settings(settings):
    """Turns settings saved by an older version (one course) into the current shape (a list of courses)."""
    if "courses" in settings:
        return settings
    return {
        "teacher": settings.get("teacher", "[Teacher name]"),
        "student_domains": settings.get("student_domains", []),
        "urgent_words": settings.get("urgent_words", []),
        "courses": [{
            "id": "course-1",
            "name": settings.get("course", "My course"),
            "keywords": [],
            "extension_item": settings.get("extension_item"),
            "items": settings.get("items", []),
        }],
    }


def all_items(settings, course_id=None):
    """Every course info item, each marked with its course. Optionally only one course's items."""
    return [
        dict(item, course_id=course["id"], course_name=course["name"])
        for course in settings["courses"]
        if course_id is None or course["id"] == course_id
        for item in course["items"]
    ]


def items_by_id(settings):
    """Gives all course info items, found by their id."""
    return {i["id"]: i for i in all_items(settings)}


def courses_by_id(settings):
    """Gives all courses, found by their id."""
    return {c["id"]: c for c in settings["courses"]}


def email_text(email):
    """Joins the subject and body into one lowercase text for keyword matching."""
    return f"{email['subject']} {email['body']}".lower()


def keyword_score(text, words):
    """Counts how well a text matches a list of keywords."""
    # Longer words are more specific, so they count for more ("presentation" beats "when").
    return sum(len(word) for word in words if word and word.lower() in text)


def find_course(text, settings):
    """Finds the course the email clearly names, using each course's own words. None if unclear."""
    scores = sorted(
        ((keyword_score(text, c.get("keywords", [])), c["id"]) for c in settings["courses"]),
        reverse=True,
    )
    if not scores or scores[0][0] == 0:
        return None
    if len(scores) > 1 and scores[1][0] == scores[0][0]:
        return None  # two courses match equally well, so it isn't clear
    return scores[0][1]


# ---------- step 1: read and sort (fast, runs for every email) ----------

SORT_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "course_item": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["category", "course_item", "summary"],
}


def build_sort_prompts(email, settings):
    """Writes the instructions the AI gets for sorting one email."""
    items = "\n".join(f"- {i['id']}: {i['title']} (course: {i['course_name']})" for i in all_items(settings))
    system_prompt = (
        "You sort student emails for a university teacher who teaches several courses. "
        "If the student asks about their own grade or feedback, or wants to meet, choose personal. "
        "Answer only with JSON. Keep the summary to one short sentence in English."
    )
    user_prompt = (
        f"Course information items:\n{items}\n\n"
        f"Categories: {', '.join(CATEGORIES)}\n\n"
        f"Email, subject \"{without_name(email['subject'], email)}\":\n{without_name(email['body'], email)}\n\n"
        "Return JSON with category (one of the categories), course_item (the id of the item "
        "that answers the email, or \"none\") and summary (what the student wants, one sentence)."
    )
    return system_prompt, user_prompt


def check_sort(raw_text, settings):
    """Checks the model's sorting answer. Returns (clean_result, None) or (None, reason)."""
    data, reason = _parse(raw_text)
    if data is None:
        return None, reason
    category = data.get("category")
    if category not in CATEGORIES:
        return None, "had an unknown topic"
    course_item = data.get("course_item") or "none"
    if course_item != "none" and course_item not in items_by_id(settings):
        return None, "pointed to course info that does not exist"
    summary = str(data.get("summary", "")).strip()
    if not summary or len(summary) > MAX_SUMMARY:
        return None, "had an empty or too long summary"
    return {
        "category": category,
        "course_item": None if course_item == "none" else course_item,
        "summary": summary,
    }, None


# ---------- rule-based fallback for sorting ----------

# Words that show an email is about the student's own grade or feedback. These always go to the
# teacher, even if the AI thinks it's a general grading question.
PERSONAL_WORDS = (
    r"\b(my grade|my mark|my result|my feedback|go through|feedback together|"
    r"arvosanani|arvosanastani|palautteeni|palautteesta)\b"
)

# Fixed word lists for the topic. Used only when the AI is off or its answer failed the checks.
# They are checked in this order, so the first match wins.
CATEGORY_RULES = [
    ("extension_request", r"\b(sick|ill|doctor|sairas|extra days|more time|extension|lisäaika)\b"),
    ("personal", PERSONAL_WORDS),
    ("technical", r"\b(error|upload|login|log in|not working|virhe|connect|access denied|vpn|yhteys)\b"),
    ("grading", r"\b(grade|graded|count|arvosana|arviointi)\b"),
    ("exam", r"(exam|retake|tentti|uusinta)"),
    ("group_work", r"\b(group|team|ryhmä)"),
    ("submission", r"\b(submit|report|palauta)"),
    ("instructions", r"\b(instruction|pdf|materials?|ohje)"),
    ("deadline", r"\b(deadline|due|määräaika|milloin)\b"),
]

# How strong a keyword match must be before it can overrule the AI. "when" alone (4) is
# too weak, but "uusinta" + "tentti" (13) is a clear match.
CLEAR_MATCH = 6


def match_item_with_score(text, settings, course_id=None):
    """Finds the course info item whose keywords (set by the teacher) best match the text.

    If the email clearly names a course, only that course's items are considered.
    """
    best, best_score = None, 0
    for item in all_items(settings, course_id):
        score = keyword_score(text, item.get("keywords", []))
        if score > best_score:
            best, best_score = item["id"], score
    return best, best_score


def match_item(text, settings, course_id=None):
    """Finds the course info item that best matches the text."""
    return match_item_with_score(text, settings, course_id)[0]


def rule_based_sort(email, settings):
    """A simple keyword fallback, used when the AI model is not available."""
    text = email_text(email)
    category = next((c for c, pattern in CATEGORY_RULES if re.search(pattern, text)), "other")
    best_item = None if category == "personal" else match_item(text, settings, find_course(text, settings))

    if category in TEACHER_DECIDES or best_item is None:
        summary = "Needs your personal reply."
    else:
        summary = f"Asks about: {items_by_id(settings)[best_item]['title'].lower()}."
    return {"category": category, "course_item": best_item, "summary": summary}


# ---------- second opinion from the keyword rules ----------

def second_opinion(email, settings, result):
    """Small local models are weaker in other languages than English, like Finnish.

    The teacher's keywords overrule the AI in two cases, and the result says so:
    - the AI says "personal" or "other", but the keywords clearly match one course info item
    - the AI picked a course info item none of whose keywords appear in the email,
      while another item clearly matches
    """
    text = email_text(email)
    if re.search(PERSONAL_WORDS, text):
        return result  # it really is about the student's own matter
    best_item, best_score = match_item_with_score(text, settings, find_course(text, settings))
    if not best_item or best_score < CLEAR_MATCH:
        return result

    unsure = result["category"] in ("personal", "other") and not result["course_item"]
    ai_item = items_by_id(settings).get(result["course_item"])
    wrong_item = (
        ai_item is not None and ai_item["id"] != best_item
        and keyword_score(text, ai_item.get("keywords", [])) == 0
    )
    if not (unsure or wrong_item):
        return result

    rules = rule_based_sort(email, settings)
    if rules["category"] in TEACHER_DECIDES | {"other"}:
        return result
    rules["source"] = "rules"
    rules["note"] = (
        "The AI wasn't sure about this one, so the keyword rules picked the topic."
        if unsure else
        "The AI's choice didn't fit this email, so the keyword rules picked the topic."
    )
    return rules


# ---------- which course an email belongs to ----------

def place_in_course(email, settings, result):
    """Decides the email's course, and makes sure its course info comes from that same course.

    The course the email names (from each course's own words) wins. If the AI picked an item
    from another course, the code looks for the right item in the named course instead.
    """
    text = email_text(email)
    named = find_course(text, settings)
    items = items_by_id(settings)
    item = items.get(result["course_item"])

    if named and item and item["course_id"] != named:
        result["course_item"] = match_item(text, settings, named)
        item = items.get(result["course_item"])

    if named:
        result["course_id"] = named
    elif item:
        result["course_id"] = item["course_id"]
    else:
        result["course_id"] = None
    return result


# ---------- which emails go to the helper ----------

def is_student_email(email, settings):
    """True if the sender's address ends with one of the student domains in the teacher's settings.

    Only these emails go to the helper and the AI. If no domains are set, every email goes.
    """
    domains = [d.strip().lstrip("@").lower() for d in settings.get("student_domains", []) if d.strip()]
    if not domains:
        return True
    address = email.get("address", "").strip().lower()
    return "@" in address and address.rsplit("@", 1)[1] in domains


# ---------- replies written by code ----------

def first_name(email):
    """The first name for the greeting. Falls back to "there" if the name is missing or is an email address."""
    parts = email.get("from", "").split()
    if not parts or "@" in parts[0]:
        return "there"
    return parts[0]


def code_draft(email, settings, course_item):
    """A friendly reply written by code. Facts come word for word from the course info."""
    if course_item:
        item = items_by_id(settings)[course_item]
        middle = (
            f"Thanks for your message! {item['text']}\n\n"
            "Hope this helps, and just let me know if anything is still unclear."
        )
    else:
        middle = f"Thanks for your message. {DECISION_PLACEHOLDER}"
    return f"Hi {first_name(email)},\n\n{middle}\n\nBest,\n{settings['teacher']}"


def announcement(item, settings):
    """One friendly message for everyone, word for word from the course info, so it stays accurate."""
    return (
        "Hi everyone!\n\n"
        "A few of you asked about this, so here's a quick reminder for the whole group. "
        f"{item['text']}\n\n"
        "Hope this helps, and feel free to message me if anything is still unclear.\n\n"
        f"Best,\n{settings['teacher']}"
    )


# ---------- decided by code, not by the model ----------

def find_urgent_word(email, words):
    """Returns the first urgent word (from the teacher's settings) found in the email, or None."""
    text = f"{email['subject']} {email['body']}"
    for word in words:
        if word and re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE):
            return word
    return None


def decide_urgency(email, category, course_item, words):
    """Returns (urgency, reason). Decided by code from the teacher's urgent words, not by the AI."""
    word = find_urgent_word(email, words)
    if word:
        return "high", word
    if category in TEACHER_DECIDES or course_item is None:
        return "normal", None
    return "low", None


def analyse_email(email, settings, use_model=True, ask=ask_ollama):
    """Reads and sorts one email. `ask` can be swapped for a fake model in tests."""
    result, note = None, None
    if use_model:
        try:
            raw = ask(*build_sort_prompts(email, settings), schema=SORT_SCHEMA, max_tokens=120)
            result, reason = check_sort(raw, settings)
            if result is None:
                note = "Sorted with keyword rules this time, because the AI's answer couldn't be read."
        except (urllib.error.URLError, OSError, KeyError, ValueError):
            note = "Sorted with keyword rules, because the AI couldn't be reached."
    else:
        note = "Sorted with keyword rules, because AI is off."

    if result is None:
        result = rule_based_sort(email, settings)
        result["source"] = "rules"
    else:
        result["source"] = "ai"
        result = second_opinion(email, settings, result)

    # Questions about the student's own grade or feedback are personal, whatever the model says.
    if result["category"] not in TEACHER_DECIDES and re.search(PERSONAL_WORDS, email_text(email)):
        result["category"] = "personal"

    result = place_in_course(email, settings, result)

    # Extension requests and personal matters always go to the teacher,
    # whatever the model says. The matching course rule is still shown to help them decide.
    result["related_item"] = None
    if result["category"] in TEACHER_DECIDES:
        result["related_item"] = result["course_item"]
        result["course_item"] = None
    # For extension requests, the teacher has chosen which rule each course uses, so the code uses that one.
    course = courses_by_id(settings).get(result["course_id"])
    if result["category"] == "extension_request" and course:
        own_items = {i["id"] for i in course["items"]}
        if course.get("extension_item") in own_items:
            result["related_item"] = course["extension_item"]

    result["note"] = result.get("note") or note
    result["needs_teacher"] = result["category"] in TEACHER_DECIDES or result["course_item"] is None
    result["urgency"], result["urgent_word"] = decide_urgency(
        email, result["category"], result["course_item"], settings.get("urgent_words", [])
    )
    result["draft_reply"] = code_draft(email, settings, result["course_item"])
    result["draft_source"] = "course_info" if result["course_item"] else "template"
    return result


# ---------- step 2: a personal AI draft, only when the teacher asks ----------

DRAFT_SCHEMA = {
    "type": "object",
    "properties": {"draft_reply": {"type": "string"}},
    "required": ["draft_reply"],
}


def build_draft_prompts(email, settings, related_item):
    """Writes the instructions the AI gets for a personal reply."""
    rule = ""
    item = items_by_id(settings).get(related_item)
    if item:
        rule = f"Related course rule: {item['text']}\n\n"
    system_prompt = (
        "You help a university teacher reply to a student email. Write a short, warm and "
        "friendly draft that a teacher could send. Use only facts given to you. Never approve "
        "extensions, change grades or promise anything. Those decisions belong to the teacher, "
        f"so write {DECISION_PLACEHOLDER} where the decision goes. Reply in the student's "
        f"language, start with \"Hi {STUDENT},\" and sign it as {settings['teacher']}. "
        "Answer only with JSON."
    )
    user_prompt = (
        f"{rule}Email, subject \"{without_name(email['subject'], email)}\":\n{without_name(email['body'], email)}\n\n"
        "Return JSON with draft_reply."
    )
    return system_prompt, user_prompt


def check_draft(raw_text):
    """Checks the AI's reply, so it is not empty, too long or promising an extension or a grade."""
    data, reason = _parse(raw_text)
    if data is None:
        return None, reason
    draft = str(data.get("draft_reply", "")).strip()
    if not draft or len(draft) > MAX_DRAFT:
        return None, "was empty or too long"
    for pattern in FORBIDDEN_PATTERNS:
        if re.search(pattern, draft, re.IGNORECASE):
            return None, "promised something only the teacher can decide"
    return draft, None


def write_ai_draft(email, settings, related_item, ask=ask_ollama):
    """Asks the model for a personal draft. Returns (draft, None) or (None, reason)."""
    try:
        raw = ask(*build_draft_prompts(email, settings, related_item), schema=DRAFT_SCHEMA, max_tokens=300)
    except (urllib.error.URLError, OSError, KeyError, ValueError):
        return None, UNREACHABLE
    draft, reason = check_draft(raw)
    if draft is not None:
        # The model only saw [Student], so the code puts the real first name back.
        draft = draft.replace(STUDENT, first_name(email))
    return draft, reason


def group_similar(emails, results, settings):
    """Groups emails answered by the same course info item, so one reply can answer them all.

    Items belong to one course, so groups never mix courses.
    """
    groups = {}
    for email in emails:
        result = results.get(email["id"])
        if result and result["course_item"] and not result["needs_teacher"]:
            groups.setdefault(result["course_item"], []).append(email)
    items = items_by_id(settings)
    return [
        {"item": items[item_id], "emails": group}
        for item_id, group in sorted(groups.items(), key=lambda g: -len(g[1]))
        if len(group) >= 2 and item_id in items
    ]
