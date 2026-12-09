"""R44: memory that the agent can actually read back.

Three defects this file pins, all of which made the agent *less* informed the
longer it ran:

1. **Reflections were never stored.** ``save_reflection_to_memory`` called
   ``record``/``add`` on the ``auto_memory`` module after an ``hasattr`` check;
   neither function existed, so the check was always False and every reflection
   was dropped. It now writes to the project's own ``MemoryKB`` — the store the
   agent recalls from — through ``auto_memory.record``.
2. **A single review comment became a permanent never-rule.** The loop passed a
   hardcoded ``consecutive_count=3`` against ``threshold=3``, so the very first
   occurrence cleared the bar. Promotion now needs a real streak from
   ``issue_streaks``.
3. **Rules never expired.** A never-rule learned once lived forever, so the
   project's "Never:" block only grew. Stale ones are aged out at loop start and
   can be revoked.
"""
from __future__ import annotations

import sqlite3
import time

from kairos.core.persistence import Persistence
from kairos.memory.growth import auto_promote_failure_to_preference
from kairos.memory.retrieval import failure_signature
from kairos.memory_kb import MemoryKB, project_storage_path
from kairos.reflection import Reflection, save_reflection_to_memory


# ---------------------------------------------------------------------------
# 1) reflections land where the agent looks
# ---------------------------------------------------------------------------


def test_reflection_is_stored_in_the_project_memory(tmp_path):
    ok = save_reflection_to_memory(
        "p1",
        Reflection(what_went_well=["read before write"],
                   what_to_improve=["run the tests earlier"]),
        project_dir=tmp_path,
    )
    assert ok is True

    kb = MemoryKB(storage_path=project_storage_path(tmp_path))
    entry = kb.get("reflection:recent", scope="project")
    assert entry is not None, "the reflection was not written to the project store"
    newest = entry.value[0]
    assert newest["project_id"] == "p1"
    assert newest["what_went_well"] == ["read before write"]


def test_reflections_stay_bounded_and_newest_first(tmp_path):
    for i in range(8):
        save_reflection_to_memory(
            "p1", Reflection(what_went_well=[f"round-{i}"]), project_dir=tmp_path)

    kb = MemoryKB(storage_path=project_storage_path(tmp_path))
    value = kb.get("reflection:recent", scope="project").value
    assert len(value) == 5, "the rolling list must not grow without bound"
    assert value[0]["what_went_well"] == ["round-7"]
    assert value[-1]["what_went_well"] == ["round-3"]


def test_reflection_survives_a_memory_layer_without_project_dir(tmp_path,
                                                               monkeypatch):
    """A stub memory layer that only takes (project_id, kind, body) still works."""
    import kairos.reflection as rmod

    calls = []

    class _Layer:
        def record(self, project_id, kind, body):
            calls.append((project_id, kind))

    monkeypatch.setattr(rmod, "_memory_layer", lambda: _Layer())
    assert save_reflection_to_memory("p2", Reflection()) is True
    assert calls == [("p2", "reflection")]


# ---------------------------------------------------------------------------
# 2) promotion needs a real streak
# ---------------------------------------------------------------------------


def _issue(desc: str = "null deref when the list is empty") -> dict:
    return {"file": "src/a.py", "category": "bug", "description": desc}


def test_one_occurrence_does_not_become_a_never_rule(tmp_path):
    db = Persistence(tmp_path / "k.db")
    issue = _issue()
    sig = failure_signature(issue)

    streak = db.bump_issue_streak("p1", sig, round_no=1)
    assert streak == 1
    promoted = auto_promote_failure_to_preference(
        db, "p1", issue, consecutive_count=streak, threshold=3)
    assert promoted is None
    assert db.list_preferences("p1") == []


def test_three_consecutive_occurrences_promote(tmp_path):
    db = Persistence(tmp_path / "k.db")
    issue = _issue()
    sig = failure_signature(issue)

    streaks = [db.bump_issue_streak("p1", sig, round_no=n) for n in (1, 2, 3)]
    assert streaks == [1, 2, 3]
    promoted = auto_promote_failure_to_preference(
        db, "p1", issue, consecutive_count=streaks[-1], threshold=3)
    assert promoted is not None
    prefs = db.list_preferences("p1")
    assert [p["kind"] for p in prefs] == ["never"]


def test_a_skipped_round_resets_the_streak(tmp_path):
    """Consecutive means consecutive: an issue that misses a round starts over."""
    db = Persistence(tmp_path / "k.db")
    issue = _issue()
    sig = failure_signature(issue)

    assert db.bump_issue_streak("p1", sig, 1) == 1
    assert db.bump_issue_streak("p1", sig, 2) == 2
    # Round 3 reported a different issue, so this signature was not seen.
    db.reset_issue_streaks("p1", keep=[])
    assert db.bump_issue_streak("p1", sig, 4) == 1
    promoted = auto_promote_failure_to_preference(
        db, "p1", issue, consecutive_count=1, threshold=3)
    assert promoted is None


def test_reset_keeps_the_signatures_seen_this_round(tmp_path):
    db = Persistence(tmp_path / "k.db")
    a, b = _issue("first bug"), _issue("second bug")
    sig_a, sig_b = failure_signature(a), failure_signature(b)

    db.bump_issue_streak("p1", sig_a, 1)
    db.bump_issue_streak("p1", sig_b, 1)
    db.reset_issue_streaks("p1", keep=[sig_a])
    # a continues (2), b was reset to 0 → next sighting is 1
    assert db.bump_issue_streak("p1", sig_a, 2) == 2
    assert db.bump_issue_streak("p1", sig_b, 2) == 1


# ---------------------------------------------------------------------------
# 3) rules expire, and can be revoked
# ---------------------------------------------------------------------------


def test_stale_auto_rules_expire_but_user_rules_stay(tmp_path):
    db = Persistence(tmp_path / "k.db")
    # One auto-promoted never-rule, one user-typed never-rule, one user "always".
    auto = db.add_preference("p1", "never", "Avoid general issues like: stale",
                             source="auto")
    user_never = db.add_preference("p1", "never", "Never touch the vendored tree")
    keep = db.add_preference("p1", "always", "Use type hints")
    fresh = db.add_preference("p1", "never", "Avoid general issues like: fresh",
                              source="auto")

    # Age the first three past the cut-off; the fourth stays fresh.
    old_ts = time.time() - 40 * 86400
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(
            "UPDATE project_preferences SET created_at = ? WHERE id IN (?, ?, ?)",
            (old_ts, auto, user_never, keep))

    removed = db.expire_stale_preferences("p1", max_age_days=30)
    assert removed == 1, "only the aged *auto* rule should go"
    rules = [p["rule"] for p in db.list_preferences("p1")]
    assert "Use type hints" in rules                     # user rules never expire
    assert "Never touch the vendored tree" in rules       # …even a "never"
    assert any("fresh" in r for r in rules)               # not old enough yet
    assert not any("stale" in r for r in rules)
    assert auto and user_never and keep and fresh  # ids were used above


def test_auto_promoted_rules_are_marked_auto(tmp_path):
    db = Persistence(tmp_path / "k.db")
    issue = _issue("recurs every round")
    sig = failure_signature(issue)
    for n in (1, 2, 3):
        streak = db.bump_issue_streak("p1", sig, n)
    auto_promote_failure_to_preference(db, "p1", issue,
                                       consecutive_count=streak, threshold=3)

    prefs = db.list_preferences("p1")
    assert [p["source"] for p in prefs] == ["auto"]


def test_a_rule_can_be_revoked(tmp_path):
    db = Persistence(tmp_path / "k.db")
    db.add_preference("p1", "never", "Avoid general issues like: null deref")
    db.add_preference("p1", "never", "Avoid general issues like: off by one")

    assert db.revoke_preference("p1", "null deref") == 1
    rules = [p["rule"] for p in db.list_preferences("p1")]
    assert len(rules) == 1 and "off by one" in rules[0]


def test_streaks_are_pruned_when_they_go_quiet(tmp_path):
    db = Persistence(tmp_path / "k.db")
    sig = failure_signature(_issue())
    db.bump_issue_streak("p1", sig, 1)
    with sqlite3.connect(db.db_path) as conn:
        conn.execute("UPDATE issue_streaks SET updated_at = ?",
                     (time.time() - 90 * 86400,))
    assert db.prune_issue_streaks("p1", older_than_days=60) == 1
