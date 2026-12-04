"""Saves the teacher's settings, the sorting results and the teacher's decisions in local JSON files.

The files live in Flask's instance folder, which is kept out of Git.
"""

import json
import os
import threading
from datetime import datetime

_lock = threading.Lock()


def _empty():
    """An empty state, with no results and no decisions."""
    return {"results": {}, "decisions": {}}


class Store:
    def __init__(self, folder, default_settings=None):
        """Sets where the state and settings files are saved."""
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, "state.json")
        self.settings_path = os.path.join(folder, "settings.json")
        self.default_settings = default_settings or {}

    # ---------- the teacher's settings ----------

    def load_settings(self):
        """Reads the teacher's settings, or the sample settings if none are saved yet."""
        with _lock:
            if not os.path.exists(self.settings_path):
                return json.loads(json.dumps(self.default_settings))
            with open(self.settings_path, encoding="utf-8") as f:
                return json.load(f)

    def save_settings(self, settings):
        """Saves the teacher's settings."""
        with _lock:
            tmp = self.settings_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(settings, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.settings_path)

    def reset_settings(self):
        """Removes the teacher's settings, so the sample settings are used again."""
        with _lock:
            if os.path.exists(self.settings_path):
                os.remove(self.settings_path)

    # ---------- results and decisions ----------

    def load(self):
        """Reads the saved results and decisions."""
        with _lock:
            if not os.path.exists(self.path):
                return _empty()
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)

    def save(self, state):
        """Saves the results and decisions safely, so a half-written file is never left behind."""
        with _lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)

    def save_results(self, results):
        """Saves new sorting results and clears the old decisions."""
        state = self.load()
        state["results"] = results
        state["decisions"] = {}
        state["sorted_at"] = datetime.now().isoformat(timespec="minutes") if results else None
        state["group_texts"] = {}
        self.save(state)

    def update_result(self, key, result):
        """Saves a changed result for one email, like a new draft."""
        state = self.load()
        state["results"][key] = result
        self.save(state)

    def decide(self, key, status, final_text=""):
        """Saves the teacher's decision on an email or a group."""
        state = self.load()
        state["decisions"][key] = {
            "status": status,
            "final_text": final_text,
            "decided_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        self.save(state)

    def undo_decision(self, key):
        """Takes a saved reply out of the drafts, so the email is open again."""
        state = self.load()
        state["decisions"].pop(key, None)
        self.save(state)

    def keep_group_text(self, item_id, text):
        """Remembers an edited "one reply for all" text, so Edit again can show it."""
        state = self.load()
        state.setdefault("group_texts", {})[item_id] = text
        self.save(state)

    def reset(self):
        """Removes all results and decisions."""
        self.save(_empty())
