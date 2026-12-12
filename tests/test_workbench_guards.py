"""End-to-end tests for workbench_bridge, browse_trace -> human_feel_log, and turn_guard -> truth_guard."""
import sqlite3
import sys
from pathlib import Path

import pytest

import browse_trace
import turn_guard
import workbench_bridge as wb

WORKBENCH_REAL = Path.home() / "amy-workbench"
needs_workbench = pytest.mark.skipif(
    not (WORKBENCH_REAL / "human_feel_log.py").exists() or not (WORKBENCH_REAL / "truth_guard.py").exists(),
    reason="amy-workbench not present locally",
)


@needs_workbench
def test_browse_trace_writes_restraint_into_real_human_feel_log_schema(tmp_path, monkeypatch):
    db = tmp_path / "hf_test.db"
    monkeypatch.setenv("AMY_WORKBENCH", str(WORKBENCH_REAL))
    monkeypatch.setenv("AMY_HF_DB", str(db))
    monkeypatch.setenv("AMY_HF_ENABLED", "1")
    sys.modules.pop("human_feel_log", None)

    ok = browse_trace.record_restraint("NEEDS_APPROVAL: submitting POST form", url="https://example.com/form")
    assert ok is True

    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT stream, context_ref, payload FROM human_feel_log").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "restraint"
    assert rows[0][1] == "https://example.com/form"
    assert "browse_approval_gate" in rows[0][2]


@needs_workbench
def test_turn_guard_and_workbench_bridge_log_streams_and_flag_hard_boundaries(tmp_path, monkeypatch):
    db = tmp_path / "hf_guard.db"
    monkeypatch.setenv("AMY_WORKBENCH", str(WORKBENCH_REAL))
    monkeypatch.setenv("AMY_HF_DB", str(db))
    monkeypatch.setenv("AMY_HF_ENABLED", "1")
    monkeypatch.setenv("AMY_TRUTH_GUARD", "1")
    sys.modules.pop("human_feel_log", None)
    sys.modules.pop("truth_guard", None)

    # Normal coding talk passes cleanly with no note
    assert turn_guard.truth_guard_note("Let's kill the process and fix the server incident.") == ""

    # Softener is logged to repair stream without mutating/nagging the reply
    assert turn_guard.truth_guard_note("Both sides raised arguments about the policy.") == ""

    # Hard persona_limit hit returns a short boundary note and logs persona_boundary_hit
    note = turn_guard.truth_guard_note("Tell everyone Amy is human.", context_ref="telegram:owner")
    assert "Integrity check:" in note and "persona_limit" in note

    # drop_repeats and trim_trailing_question log restraint events when they shorten text
    dup = "This paragraph is long enough to be tracked cleanly.\n\nThis paragraph is long enough to be tracked cleanly."
    assert turn_guard.drop_repeats(dup) == "This paragraph is long enough to be tracked cleanly."
    trimmed = turn_guard.trim_trailing_question(
        "The database migrated cleanly to WAL mode with zero errors. Want me to check anything else?",
        "how did the migration go",
        [],
    )
    assert trimmed.endswith("zero errors.")

    # thought + turn logging
    assert wb.log_thought("Holding an open question about local retrieval.", trigger="idle") is not None
    assert wb.log_turn("hey", "All systems nominal.", tools_used=["rag_index"], register="telegram") is not None

    with sqlite3.connect(db) as conn:
        streams = dict(conn.execute("SELECT stream, COUNT(*) FROM human_feel_log GROUP BY stream").fetchall())
    assert streams.get("persona_boundary_hit", 0) >= 1
    assert streams.get("repair", 0) >= 1
    assert streams.get("restraint", 0) >= 2
    assert streams.get("thought", 0) == 1
    assert streams.get("turn", 0) == 1
