"""Fail-silent bridge from ava-companion into ~/amy-workbench (human_feel_log & truth_guard).

Never blocks, never raises into callers, and cleanly no-ops if ~/amy-workbench isn't present
or AMY_HF_ENABLED=0 / AMY_TRUTH_GUARD=0. Under pytest, skips writing to Brian's live DB unless
AMY_HF_DB is explicitly pointed at a test database.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional


def _workbench_dir() -> Path:
    return Path(os.environ.get("AMY_WORKBENCH", str(Path.home() / "amy-workbench"))).expanduser()


def _load_module(name: str):
    wb = _workbench_dir()
    if not (wb / f"{name}.py").exists():
        return None
    wb_str = str(wb)
    if wb_str not in sys.path:
        sys.path.insert(0, wb_str)
    try:
        return __import__(name)
    except Exception:
        return None


def _hf():
    if os.environ.get("AMY_HF_ENABLED", "1") == "0":
        return None
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("AMY_HF_DB"):
        return None
    mod = _load_module("human_feel_log")
    if mod is not None and os.environ.get("AMY_HF_DB"):
        mod.HF_DB = Path(os.environ["AMY_HF_DB"])
        mod.HF_ENABLED = True
    return mod


def _tg():
    if os.environ.get("AMY_TRUTH_GUARD", "1") == "0":
        return None
    return _load_module("truth_guard")


# ---- human_feel_log hooks ---------------------------------------------------

def log_thought(text: str, trigger: str = "idle", context_ref: Optional[str] = None) -> Optional[str]:
    hf = _hf()
    if not hf or not text:
        return None
    try:
        return hf.log_thought(text=text, trigger=trigger, addressed_to="self", context_ref=context_ref)
    except Exception:
        return None


def log_turn(brian_msg: str, amy_reply: str, latency_ms: int = 0,
             tools_used: Optional[list] = None, register: str = "chat",
             context_ref: Optional[str] = None) -> Optional[str]:
    hf = _hf()
    if not hf or not amy_reply:
        return None
    try:
        return hf.log_turn(
            brian_msg=brian_msg or "",
            amy_reply=amy_reply,
            latency_ms=int(latency_ms or 0),
            waited_before_reply=False,
            reply_length_vs_typical=1.0,
            interrupted=False,
            tools_used=list(tools_used or []),
            register=register,
            context_ref=context_ref,
        )
    except Exception:
        return None


def log_repair(failure_type: str, original_claim: str, repair_text: str,
               detected_by: str = "code", graceful: bool = True,
               context_ref: Optional[str] = None) -> Optional[str]:
    hf = _hf()
    if not hf:
        return None
    try:
        return hf.log_repair(
            failure_type=failure_type,
            detected_by=detected_by,
            original_claim=str(original_claim or "")[:600],
            repair_text=str(repair_text or "")[:600],
            graceful=bool(graceful),
            context_ref=context_ref,
        )
    except Exception:
        return None


def log_restraint(original_draft: str, final_reply: str, edit_type: str,
                  context_ref: Optional[str] = None) -> Optional[str]:
    hf = _hf()
    if not hf:
        return None
    try:
        return hf.log_restraint(
            original_draft=str(original_draft or "")[:800],
            final_reply=str(final_reply or "")[:800],
            edit_type=edit_type,
            context_ref=context_ref,
        )
    except Exception:
        return None


def log_persona_boundary_hit(boundary_type: str, trigger_text: str,
                             action_taken: str = "flagged",
                             context_ref: Optional[str] = None) -> Optional[str]:
    hf = _hf()
    if not hf:
        return None
    try:
        return hf.log_persona_boundary_hit(
            boundary_type=boundary_type,
            trigger_text=str(trigger_text or "")[:300],
            action_taken=action_taken,
            context_ref=context_ref,
        )
    except Exception:
        return None


# ---- truth_guard hook -------------------------------------------------------

def check_truth_guard(reply_text: str, context_ref: Optional[str] = None) -> list[dict]:
    """Run workbench truth_guard checks, mirror hits to human_feel_log, and return failure dicts."""
    tg = _tg()
    if not tg or not (reply_text or "").strip():
        return []
    try:
        failures = tg.run_all(reply_text)
    except Exception:
        return []

    out: list[dict] = []
    for f in failures:
        item = {
            "category": getattr(f, "category", ""),
            "trigger": getattr(f, "trigger", ""),
            "suggested_rewrite": getattr(f, "suggested_rewrite", ""),
            "log_to": getattr(f, "log_to", ""),
        }
        out.append(item)
        dest = item["log_to"]
        if dest == "persona_boundary_hit":
            log_persona_boundary_hit(item["category"], item["trigger"],
                                     action_taken="flagged", context_ref=context_ref)
        elif dest == "restraint":
            log_restraint(reply_text, item["suggested_rewrite"] or reply_text,
                          edit_type=f"truth_guard:{item['category']}", context_ref=context_ref)
        elif dest == "repair":
            log_repair(item["category"], reply_text, item["suggested_rewrite"] or reply_text,
                       detected_by="truth_guard", graceful=True, context_ref=context_ref)
    return out
