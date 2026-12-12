"""Proactive task scheduler for Amy — lets her schedule her own delayed, recurring, or idle work.

Writes atomically into `tasks.json` (the same schedule `worker.py` ticks on) with strict ownership
isolation: Amy's self-scheduled tasks always carry `owner="amy"` and an `amy-` ID prefix, capped at
`MAX_AMY_TASKS`, and she can never modify or delete Brian's system tasks.
"""
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS_FILE = HERE / "tasks.json"
MAX_AMY_TASKS = 12
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_VALID_ON = {"daily", "weekdays", *_WEEKDAYS}
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_lock = threading.Lock()


def _emit(event: str, data: dict):
    try:
        import event_log as _el
        _el.emit(event, data, source="proactive_scheduler")
    except Exception:
        pass


def _diary(entry: str, tags: list[str]):
    if os.environ.get("AMY_ENGRAM_DIARY", "1") == "0":
        return
    try:
        import engram_bridge as _eb
        _eb.diary_write(entry, tags=tags)
    except Exception:
        pass


def _load(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {"tasks": []}
    except (FileNotFoundError, json.JSONDecodeError):
        return {"tasks": []}


def _save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def _is_amy_owned(task: dict) -> bool:
    return task.get("owner") == "amy" or str(task.get("id") or "").startswith("amy-")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:24] or "task").strip("-")


def is_due(task: dict, last: float | None, now: datetime) -> bool:
    """Pure due-check shared with worker.py. Supports run_after, weekdays, once, every_hours, at/on."""
    if task.get("enabled") is False:
        return False
    run_after = task.get("run_after")
    if run_after is not None and now.timestamp() < float(run_after):
        return False
    if task.get("once"):
        return not last
    if task.get("every_hours"):
        return not last or (now.timestamp() - float(last)) >= float(task["every_hours"]) * 3600
    if task.get("at"):
        on = str(task.get("on", "daily")).lower()
        today = _WEEKDAYS[now.weekday()]
        if on == "weekdays":
            if now.weekday() >= 5:
                return False
        elif on != "daily" and today != on:
            return False
        skip_on = task.get("skip_on")
        if skip_on and today == str(skip_on).lower():
            return False
        hh, mm = map(int, str(task["at"]).split(":"))
        slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return now >= slot and (not last or float(last) < slot.timestamp())
    return False


def add_task(
    prompt: str,
    title: str = "",
    in_minutes: float | None = None,
    every_hours: float | None = None,
    at: str | None = None,
    on: str = "daily",
    when_idle: bool = False,
    tasks_file: Path | str | None = None,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Schedule a proactive background task owned by Amy."""
    prompt = (prompt or "").strip()
    if not prompt:
        return False, "Provide a clear prompt describing what the scheduled task should do."
    if len(prompt) > 2000:
        prompt = prompt[:2000]

    path = Path(tasks_file) if tasks_file else TASKS_FILE
    now = time.time() if now_ts is None else float(now_ts)

    with _lock:
        data = _load(path)
        tasks = data.setdefault("tasks", [])
        active_amy = [t for t in tasks if _is_amy_owned(t) and t.get("enabled") is not False]
        if len(active_amy) >= MAX_AMY_TASKS:
            return False, (f"Limit reached: you already have {MAX_AMY_TASKS} active scheduled tasks. "
                           "Pause or remove an old one first.")

        tid = f"amy-{_slug(title or prompt)}-{uuid.uuid4().hex[:4]}"
        entry: dict = {
            "id": tid,
            "owner": "amy",
            "title": (title or prompt[:60]).strip(),
            "prompt": prompt,
            "created_at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
            "enabled": True,
        }

        if at:
            at = str(at).strip()
            m = _TIME_RE.match(at)
            if not m:
                return False, f"Invalid time '{at}': use 24-hour HH:MM (e.g. '09:30' or '18:00')."
            day_spec = (on or "daily").strip().lower()
            if day_spec not in _VALID_ON:
                return False, f"Invalid day '{on}': use daily, weekdays, or mon..sun."
            entry["at"] = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
            entry["on"] = day_spec
            when_desc = f"{day_spec} at {entry['at']}"
        elif every_hours is not None:
            hrs = float(every_hours)
            if hrs < 1.0 or hrs > 720.0:
                return False, "every_hours must be between 1 and 720 hours."
            entry["every_hours"] = round(hrs, 2)
            when_desc = f"every {entry['every_hours']:g}h"
        elif in_minutes is not None:
            mins = float(in_minutes)
            if mins < 1.0 or mins > 43200.0:
                return False, "in_minutes must be between 1 and 43200 (30 days)."
            entry["once"] = True
            entry["run_after"] = round(now + mins * 60.0, 1)
            when_desc = f"once in {mins:g} min (after {datetime.fromtimestamp(entry['run_after']).strftime('%Y-%m-%d %H:%M')})"
        else:
            entry["once"] = True
            entry["when_idle"] = True
            when_desc = "once on next idle window"

        if when_idle:
            entry["when_idle"] = True

        tasks.append(entry)
        _save(path, data)

    _emit("TaskScheduled", {"id": tid, "when": when_desc, "title": entry["title"]})
    _diary(f"Scheduled proactive task {tid} ({when_desc}): {entry['title']}", ["scheduler"])
    return True, f"Scheduled {tid} ({when_desc}): {entry['title']}"


def list_tasks(include_all: bool = False, tasks_file: Path | str | None = None) -> str:
    path = Path(tasks_file) if tasks_file else TASKS_FILE
    tasks = _load(path).get("tasks", [])
    shown = tasks if include_all else [t for t in tasks if _is_amy_owned(t)]
    if not shown:
        return "No self-scheduled tasks yet." if not include_all else "No scheduled tasks found."
    lines = ["Scheduled tasks:"]
    for t in shown:
        status = "paused" if t.get("enabled") is False else "active"
        if t.get("once") and t.get("run_after"):
            when = f"once after {datetime.fromtimestamp(float(t['run_after'])).strftime('%Y-%m-%d %H:%M')}"
        elif t.get("once"):
            when = "once (idle)" if t.get("when_idle") else "once"
        elif t.get("every_hours"):
            when = f"every {t['every_hours']}h"
        elif t.get("at"):
            when = f"{t.get('on', 'daily')} at {t['at']}"
        else:
            when = "unscheduled"
        tag = "[amy]" if _is_amy_owned(t) else "[system]"
        title = t.get("title") or str(t.get("prompt") or "")[:60]
        lines.append(f"- {t.get('id')} {tag} ({status}, {when}): {title}")
    return "\n".join(lines)


def set_enabled(task_id: str, enabled: bool, tasks_file: Path | str | None = None) -> tuple[bool, str]:
    tid = (task_id or "").strip()
    if not tid:
        return False, "Provide task_id."
    path = Path(tasks_file) if tasks_file else TASKS_FILE
    with _lock:
        data = _load(path)
        for t in data.get("tasks", []):
            if t.get("id") == tid:
                if not _is_amy_owned(t):
                    return False, f"Blocked: '{tid}' is a system task — you can only modify your own amy-* tasks."
                t["enabled"] = bool(enabled)
                _save(path, data)
                state = "resumed" if enabled else "paused"
                _emit("TaskUpdated", {"id": tid, "enabled": bool(enabled)})
                return True, f"Task {tid} {state}."
    return False, f"No scheduled task found with id '{tid}'."


def remove_task(task_id: str, tasks_file: Path | str | None = None) -> tuple[bool, str]:
    tid = (task_id or "").strip()
    if not tid:
        return False, "Provide task_id."
    path = Path(tasks_file) if tasks_file else TASKS_FILE
    with _lock:
        data = _load(path)
        tasks = data.get("tasks", [])
        for i, t in enumerate(tasks):
            if t.get("id") == tid:
                if not _is_amy_owned(t):
                    return False, f"Blocked: '{tid}' is a system task — you can only remove your own amy-* tasks."
                tasks.pop(i)
                _save(path, data)
                _emit("TaskCancelled", {"id": tid})
                return True, f"Removed scheduled task {tid}."
    return False, f"No scheduled task found with id '{tid}'."
