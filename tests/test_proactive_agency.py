"""Tests for Amy's proactive task scheduler, self-directed hybrid RAG, and async cross-device bridge."""
import json
import os
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

import device_bridge as DB
import proactive_scheduler as PS
import self_rag as SR
import tool_select as TS
import tools
import turn_guard as TG
import worker


# ── 1. Proactive task scheduler ──────────────────────────────────────────────

def test_scheduler_add_due_pause_resume_remove_and_system_isolation(tmp_path):
    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps({"tasks": [
        {"id": "sys-brief", "at": "08:00", "on": "daily", "prompt": "Morning brief"},
    ]}))

    now_ts = datetime(2026, 12, 11, 10, 0, 0).timestamp()  # Friday 10:00
    ok, msg = PS.add_task("Check repo issues", title="Check issues", in_minutes=30, tasks_file=tf, now_ts=now_ts)
    assert ok and "amy-check-issues-" in msg
    tid = msg.split()[1]

    tasks = json.loads(tf.read_text())["tasks"]
    added = next(t for t in tasks if t["id"] == tid)
    assert added["owner"] == "amy" and added["once"] is True

    # Not due before run_after, due after run_after
    assert not PS.is_due(added, None, datetime.fromtimestamp(now_ts + 10 * 60))
    assert PS.is_due(added, None, datetime.fromtimestamp(now_ts + 31 * 60))
    assert not PS.is_due(added, now_ts + 31 * 60, datetime.fromtimestamp(now_ts + 35 * 60))

    # Weekday schedule: due on Friday, not on Saturday
    ok2, msg2 = PS.add_task("Weekday review", at="09:00", on="weekdays", tasks_file=tf, now_ts=now_ts)
    assert ok2
    wk_id = msg2.split()[1]
    wk_task = next(t for t in json.loads(tf.read_text())["tasks"] if t["id"] == wk_id)
    assert PS.is_due(wk_task, None, datetime(2026, 12, 11, 10, 0))      # Friday
    assert not PS.is_due(wk_task, None, datetime(2026, 12, 12, 10, 0))  # Saturday

    # Pause / resume / remove own task works
    assert PS.set_enabled(tid, False, tasks_file=tf)[0]
    assert "paused" in PS.list_tasks(tasks_file=tf)
    assert PS.set_enabled(tid, True, tasks_file=tf)[0]
    assert PS.remove_task(tid, tasks_file=tf)[0]

    # System tasks are protected from Amy's edits/deletes
    ok_sys, err_sys = PS.set_enabled("sys-brief", False, tasks_file=tf)
    assert not ok_sys and "Blocked" in err_sys
    ok_rm, err_rm = PS.remove_task("sys-brief", tasks_file=tf)
    assert not ok_rm and "Blocked" in err_rm


def test_scheduler_enforces_validation_and_task_cap(tmp_path):
    tf = tmp_path / "tasks.json"
    assert not PS.add_task("", tasks_file=tf)[0]
    assert not PS.add_task("bad time", at="25:99", tasks_file=tf)[0]
    assert not PS.add_task("bad day", at="09:00", on="funday", tasks_file=tf)[0]
    assert not PS.add_task("too fast", every_hours=0.1, tasks_file=tf)[0]

    for i in range(PS.MAX_AMY_TASKS):
        assert PS.add_task(f"Task {i}", every_hours=2, tasks_file=tf)[0]
    ok, msg = PS.add_task("One too many", every_hours=2, tasks_file=tf)
    assert not ok and "Limit reached" in msg


# ── 2. Self-directed hybrid RAG ──────────────────────────────────────────────

def _toy_embed(text: str) -> np.ndarray:
    t = text.lower()
    return np.array([
        float("quantum" in t or "qubit" in t),
        float("browser" in t or "playwright" in t),
        float("recipe" in t or "pasta" in t),
        0.1,
    ], dtype=np.float32)


def test_self_rag_hybrid_index_search_refresh_and_root_isolation(tmp_path):
    allowed = tmp_path / "workbench"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("top secret")

    rag = SR.SelfRAG(db_path=tmp_path / "rag.db", embed_fn=_toy_embed, allowed_roots=[allowed],
                     engram_search_fn=lambda q, n: [], engram_add_fn=lambda *a, **k: "")

    # Blocks files outside allowed roots
    bad = rag.index_file(outside)
    assert bad["status"] == "error" and "Blocked" in bad["error"]

    # Index directory (skips hidden / venv dirs)
    (allowed / ".git").mkdir()
    (allowed / ".git" / "config").write_text("ignore me")
    doc1 = allowed / "browser_notes.md"
    doc1.write_text("Playwright drives Chromium in a subprocess with Set-of-Mark overlays.")
    doc2 = allowed / "physics.md"
    doc2.write_text("Quantum error correction stabilizes logical qubits across noisy gates.")

    dres = rag.index_dir(allowed, tags="docs")
    assert dres["status"] == "ok" and dres["indexed"] == 2
    # Second run detects unchanged SHA-256
    dres2 = rag.index_dir(allowed, tags="docs")
    assert dres2["indexed"] == 0 and dres2["unchanged"] == 2

    # Hybrid search ranks quantum doc first and supports tag filter
    hits = rag.search("how do qubits stay stable", k=3, tag="docs")
    assert hits and hits[0]["label"] == "physics.md"
    assert rag.search("qubits", k=3, tag="nonexistent") == []

    # Note indexing + keyword fallback when embedder is offline
    assert rag.index_note("M4 Tuning", "Keep Ollama num_ctx fixed at 16384 to avoid model reloads.", tags="ops")["status"] == "indexed"
    rag.embed_fn = lambda _: (_ for _ in ()).throw(RuntimeError("ollama offline"))
    kw_hits = rag.search("num_ctx 16384 reloads", k=3)
    assert kw_hits and kw_hits[0]["label"] == "M4 Tuning"

    # Idle refresh updates modified file and prunes deleted file
    rag.embed_fn = _toy_embed
    doc1.write_text("Playwright now supports hover, find, and visual look mode.")
    os.utime(doc1, (time.time() + 5, time.time() + 5))
    doc2.unlink()
    ref = rag.refresh_stale(max_files=5)
    assert ref["updated"] == 1 and ref["removed"] == 1
    assert any("hover" in h["text"] for h in rag.search("hover visual look", k=3))


# ── 3. Async cross-device messaging bridge ───────────────────────────────────

def test_device_bridge_auth_pull_ack_push_retry_and_wake(tmp_path, monkeypatch):
    # Token auth: loopback allowed when unset, remote blocked; strict match when set
    monkeypatch.delenv("AMY_BRIDGE_TOKEN", raising=False)
    assert DB.verify_token("", "127.0.0.1")
    assert not DB.verify_token("", "192.168.1.50")
    monkeypatch.setenv("AMY_BRIDGE_TOKEN", "s3cr3t-bridge")
    assert not DB.verify_token("wrong", "127.0.0.1")
    assert DB.verify_token("s3cr3t-bridge", "192.168.1.50")

    tasks_file = tmp_path / "tasks.json"
    attempts = []

    def fake_sender(endpoint, body, headers, timeout):
        attempts.append((endpoint, body["topic"], headers.get("X-Amy-Bridge-Token")))
        if body["topic"] == "fail-once" and len(attempts) == 1:
            return False, "connection refused"
        return True, "ok"

    bridge = DB.DeviceBridge(db_path=tmp_path / "bridge.db", tasks_file=tasks_file, sender=fake_sender)

    # Validation rejects non-http endpoints
    assert not bridge.register_device("bad", endpoint="file:///etc/passwd")["ok"]

    # Register pull-only phone and push-capable MacBook Pro
    assert bridge.register_device("iphone", capabilities="notifications,voice")["ok"]
    assert bridge.register_device("macbook-pro", endpoint="http://192.168.1.105:8088/hook", capabilities="ollama")["ok"]

    # Pull/ack flow for NAT-ed phone (plus linked reply back to Amy)
    q = bridge.send("iphone", "briefing", "Morning summary ready", dispatch_async=False)
    assert q["ok"] and q["delivery"] == "pull"
    pulled = bridge.pull("iphone")
    assert len(pulled) == 1 and pulled[0]["id"] == q["id"]
    acked = bridge.ack(q["id"], reply_payload="Thanks, read it!", from_device="iphone")
    assert acked["ok"] and acked["status"] == "acked"
    inbox = bridge.inbox(unread_only=True)
    assert len(inbox) == 1 and inbox[0]["reply_to"] == q["id"]

    # Wake task injected once and deduped
    bridge.receive("macbook-pro", "job-done", "Fine-tune epoch 3 finished", wake=True)
    wake_tasks = [t for t in json.loads(tasks_file.read_text())["tasks"] if t["id"].startswith("once-bridge-")]
    assert len(wake_tasks) == 1

    # Push delivery with retry via flush_outbox
    p = bridge.send("macbook-pro", "fail-once", "run benchmark", dispatch_async=False)
    assert p["delivery"] == "push"
    fl1 = bridge.flush_outbox()
    assert fl1["attempted"] == 1 and fl1["failed"] == 1
    # Fast-forward next_retry to verify retry succeeds
    with bridge._conn() as conn:
        conn.execute("UPDATE messages SET next_retry=0 WHERE id=?", (p["id"],))
        conn.commit()
    fl2 = bridge.flush_outbox()
    assert fl2["delivered"] == 1 and attempts[-1][2] == "s3cr3t-bridge"


# ── 4. Wiring into tools, worker, tool_select, turn_guard ────────────────────

def test_proactive_agency_tools_wired_across_stack(tmp_path, monkeypatch):
    for name in ("schedule_task", "rag_index", "device_bridge"):
        assert name in worker.ALLOWED_TOOLS
        assert any(t["function"]["name"] == name for t in tools.TOOLS)
        assert TG.failed(f"{name}: something went wrong")

    # tool_select routes prompts to the right new tools
    assert "schedule_task" in {t["function"]["name"] for t in TS.select(tools.TOOLS, "schedule a daily check every morning")}
    assert "rag_index" in {t["function"]["name"] for t in TS.select(tools.TOOLS, "index this codebase into rag")}
    assert "device_bridge" in {t["function"]["name"] for t in TS.select(tools.TOOLS, "sync this job to my macbook device")}

    # Every chat tool remains reachable by tool_select
    reachable = set(TS.CORE)
    for names, _ in TS.GROUPS.values():
        reachable |= names
    missing = {t["function"]["name"] for t in tools.chat_tools()} - reachable - {"update_persona"}
    assert not missing, missing

    # Dispatch smoke tests with isolated tmp paths
    monkeypatch.setattr(PS, "TASKS_FILE", tmp_path / "tasks.json")
    assert "Scheduled amy-" in tools.dispatch("schedule_task", {"action": "add", "prompt": "Audit logs", "in_minutes": 15}, None)
    assert "Audit logs" in tools.dispatch("schedule_task", {"action": "list"}, None)

    rag = SR.SelfRAG(db_path=tmp_path / "rag.db", embed_fn=lambda _: None, allowed_roots=[tmp_path],
                     engram_search_fn=lambda q, n: [], engram_add_fn=lambda *a, **k: "")
    monkeypatch.setattr(SR, "_default", rag)
    assert "RAG note indexed" in tools.dispatch("rag_index", {"action": "index_note", "label": "Spec", "text": "Use WAL mode for SQLite concurrency."}, None)
    assert "WAL mode" in tools.dispatch("rag_index", {"action": "search", "query": "SQLite WAL concurrency"}, None)

    br = DB.DeviceBridge(db_path=tmp_path / "bridge.db", tasks_file=tmp_path / "tasks.json")
    monkeypatch.setattr(DB, "_default", br)
    assert "Registered device 'gb10'" in tools.dispatch("device_bridge", {"action": "register", "device": "gb10", "capabilities": "gpu"}, None)
    assert "Queued message" in tools.dispatch("device_bridge", {"action": "send", "device": "gb10", "topic": "train", "payload": "start lora"}, None)
    assert "1 device(s)" in tools.dispatch("device_bridge", {"action": "status"}, None)


def test_self_rag_unifies_engram_search_filters_outdated_and_syncs_notes(tmp_path):
    synced = []

    def fake_engram_search(q, n):
        return [
            {"id": "mem-old", "status": "OUTDATED", "text": "Old wrong fact", "score": 0.99, "wing": "amy", "room": "general"},
            {"id": "mem-cur", "status": "CURRENT", "text": "Engram remembers Amy runs on M4 Mac mini.", "score": 0.92, "wing": "amy", "room": "hardware", "hall": "facts"},
        ]

    def fake_engram_add(content, room="rag", source_ref=""):
        synced.append((content, room, source_ref))
        return "ok"

    rag = SR.SelfRAG(
        db_path=tmp_path / "rag.db",
        embed_fn=lambda _: None,
        allowed_roots=[tmp_path],
        engram_search_fn=fake_engram_search,
        engram_add_fn=fake_engram_add,
    )
    res = rag.index_note("Hardware Note", "Mac mini M4 has 16GB unified memory.", sync_engram=True)
    assert res["engram_synced"] is True
    assert len(synced) == 1 and synced[0][1] == "rag" and synced[0][2] == "note://hardware-note"

    hits = rag.search("Mac mini M4 memory", k=5, include_engram=True)
    origins = {h["origin"] for h in hits}
    assert origins == {"rag", "engram"}
    assert all("Old wrong fact" not in h["text"] for h in hits)
    assert any("engram:amy/hardware" == h["label"] for h in hits)

    # include_engram=False returns only local RAG hits
    rag_only = rag.search("Mac mini M4 memory", k=5, include_engram=False)
    assert rag_only and all(h["origin"] == "rag" for h in rag_only)
