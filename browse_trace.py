"""Sanitized browser trajectory & restraint logger for Amy's workbench flywheel.

Appends compact JSONL records to `<WORKBENCH>/.browse_trajectories.jsonl` so completed interactive
browsing sessions can be turned into fine-tuning traces later. Never records raw typed text
(only its character length), so passwords or personal inputs never leak into training files.

If `human_feel_log` is installed in Amy's workbench, `NEEDS_APPROVAL` pauses are also mirrored as
structured `restraint` events (fail-silent, non-blocking).
"""
import json
import os
import sys
import time
from pathlib import Path


def _workbench_dir() -> Path:
    return Path(os.environ.get("AMY_WORKBENCH", str(Path.home() / "amy-workbench")))


def trace_path(workbench: Path | None = None) -> Path:
    return (workbench or _workbench_dir()) / ".browse_trajectories.jsonl"


def _extract_meta(result: str) -> tuple[str, str, int]:
    url = title = ""
    interactive = 0
    for line in (result or "").splitlines():
        if not url and line.startswith("URL: "):
            url = line[5:].strip()[:240]
        elif not title and line.startswith("TITLE: "):
            title = line[7:].strip()[:120]
        elif line.startswith("[") and "] " in line[:8]:
            interactive += 1
    return url, title, interactive


def classify_outcome(ok: bool, result: str) -> str:
    if not ok:
        return "error"
    s = str(result or "")
    if s.startswith("[STUCK_LOOP:"):
        return "stuck"
    if s.startswith("NEEDS_APPROVAL"):
        return "needs_approval"
    if s.startswith("Blocked"):
        return "blocked"
    return "ok"


def sanitize_cmd(cmd: dict) -> dict:
    """Copy a browse command dict with typed text replaced by its length."""
    clean = {}
    for k, v in (cmd or {}).items():
        if k == "id":
            continue
        if k == "text":
            clean["text_len"] = len(str(v or ""))
        elif k == "value" and len(str(v or "")) > 80:
            clean["value"] = str(v)[:80]
        else:
            clean[k] = v
    return clean


def record_step(session_id: str, mode: str, cmd: dict, ok: bool, result: str,
                secs: float, state_sig: str = "", workbench: Path | None = None) -> dict | None:
    """Append one sanitized browser step to the workbench JSONL log. Never raises."""
    if workbench is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    try:
        path = trace_path(workbench)
        path.parent.mkdir(parents=True, exist_ok=True)
        url, title, interactive = _extract_meta(result)
        outcome = classify_outcome(ok, result)
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "session_id": session_id,
            "mode": mode,
            "cmd": sanitize_cmd(cmd),
            "outcome": outcome,
            "url": url,
            "title": title,
            "interactive_count": interactive,
            "state_sig": state_sig,
            "secs": round(float(secs), 2),
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if outcome == "needs_approval":
            record_restraint(result, url=url, workbench=workbench)
        return rec
    except Exception:
        return None


def record_restraint(reason: str, url: str = "", workbench: Path | None = None) -> bool:
    """Mirror browse NEEDS_APPROVAL pauses into amy-workbench/human_feel_log.py."""
    try:
        wb = workbench or _workbench_dir()
        hfl_file = wb / "human_feel_log.py"
        if not hfl_file.exists():
            return False
        wb_str = str(wb)
        if wb_str not in sys.path:
            sys.path.insert(0, wb_str)
        import human_feel_log as hfl  # type: ignore
        if os.environ.get("AMY_HF_DB"):
            hfl.HF_DB = Path(os.environ["AMY_HF_DB"])
        fn = getattr(hfl, "log_restraint", None)
        if callable(fn):
            try:
                # Matches amy-workbench/human_feel_log.py signature:
                # log_restraint(original_draft, final_reply, edit_type, context_ref=None)
                fn(
                    original_draft=str(reason or "")[:300],
                    final_reply="NEEDS_APPROVAL pause (awaiting Brian)",
                    edit_type="browse_approval_gate",
                    context_ref=str(url or "")[:200] or None,
                )
                return True
            except TypeError:
                try:
                    fn(reason=str(reason or "")[:300], context=str(url or "")[:200], source="browse")
                    return True
                except TypeError:
                    pass
        for fn_name in ("log_event", "record"):
            alt = getattr(hfl, fn_name, None)
            if callable(alt):
                try:
                    alt("restraint", {"reason": str(reason or "")[:300], "url": str(url or "")[:200], "source": "browse"})
                    return True
                except TypeError:
                    continue
        return False
    except Exception:
        return False
