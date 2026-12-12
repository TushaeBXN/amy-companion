"""Amy's web browsing: the part that runs inside her process (see browse_worker.py for the browser).

The browser lives in its own process so a crash or a leak can't take Amy down. It starts on
the first use, restarts if it dies, is killed if it hangs, and shuts itself down after a few idle
minutes (a page costs 0.5-1 GB, and her model needs the memory), and is restarted if it ever grows
past 1.5 GB. It refuses to run while an image job holds the machine."""
import hashlib
import json
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

import browse_policy as policy
import heavy_job

HERE = Path(__file__).resolve().parent
LOG = HERE / "logs" / "browse.log"
IDLE_S = 180
CALL_TIMEOUT_S = 45
MAX_TREE_MB = 1500
STUCK_REPEAT_LIMIT = 3

_STATE_ACTIONS = {"click", "fill", "type", "press", "select", "scroll"}


class BrowseError(RuntimeError):
    pass


def _snapshot_sig(text: str) -> str:
    """Compact fingerprint of a returned page snapshot for stuck-loop detection."""
    if not text or not text.startswith("[WEB PAGE:"):
        return ""
    lines = text.splitlines()
    head = "\n".join(lines[:4])
    body = text[:1200]
    return hashlib.sha1((head + "\n" + body).encode("utf-8", errors="ignore")).hexdigest()[:16]


class Browser:
    def __init__(self, cmd=None, allow_private: bool = False, idle_s: float = IDLE_S,
                 call_timeout: float = CALL_TIMEOUT_S, max_mb: float = MAX_TREE_MB,
                 mode: str | None = None, headless: bool | None = None,
                 profile_dir: str | None = None, allow_images: bool | None = None,
                 max_tabs: int | None = None):
        self._custom_cmd = cmd is not None
        self.allow_private = allow_private
        self.mode = policy.normalize_mode(mode if mode is not None else os.environ.get("AMY_BROWSE_MODE"))
        self.headless = (os.environ.get("AMY_BROWSE_VISIBLE", "0") != "1") if headless is None else headless
        self.profile_dir = profile_dir if profile_dir is not None else (os.environ.get("AMY_BROWSE_PROFILE") or None)
        self.allow_images = (os.environ.get("AMY_BROWSE_IMAGES", "0") == "1") if allow_images is None else allow_images
        self.max_tabs = max_tabs
        self.cmd = cmd if cmd is not None else self._build_cmd()
        self.idle_s, self.call_timeout, self.max_mb = idle_s, call_timeout, max_mb
        self._lock = threading.Lock()
        self._proc = None
        self._timer = None
        self._next_id = 0
        self._recent_sigs: list[str] = []

    def _build_cmd(self) -> list[str]:
        args = [sys.executable, str(HERE / "browse_worker.py"), "--mode", self.mode]
        if self.allow_private:
            args.append("--allow-private")
        if not self.headless:
            args.append("--visible")
        if self.profile_dir:
            args += ["--profile-dir", str(self.profile_dir)]
        if self.allow_images:
            args.append("--allow-images")
        if self.max_tabs is not None:
            args += ["--max-tabs", str(self.max_tabs)]
        return args

    # -- process management -----------------------------------------------------------
    def _alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start(self):
        if not self._custom_cmd:
            self.cmd = self._build_cmd()
        self._proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, text=True, bufsize=1, cwd=str(HERE))

    def _tree_mb(self) -> float:
        """Memory of the browser and everything it started (Chromium, Playwright's driver)."""
        try:
            out = subprocess.run(["ps", "-axo", "pid=,ppid=,rss="], capture_output=True, text=True, timeout=5).stdout
            kids, rss = {}, {}
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 3:
                    pid, ppid, r = map(int, parts)
                    kids.setdefault(ppid, []).append(pid)
                    rss[pid] = r
            total, stack = 0, [self._proc.pid]
            while stack:
                p = stack.pop()
                total += rss.get(p, 0)
                stack += kids.get(p, [])
            return total / 1024
        except Exception:
            return 0.0

    def _kill(self):
        self._recent_sigs.clear()
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"action": "close"}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass

    def _arm_idle_timer(self):
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(self.idle_s, self.shutdown)
        self._timer.daemon = True
        self._timer.start()

    def shutdown(self):
        """Close the browser and free its memory. Safe to call any time."""
        if self._timer:
            self._timer.cancel()
        with self._lock:
            self._kill()

    def _check_stuck(self, action: str, result: str) -> str:
        if action == "open":
            self._recent_sigs.clear()
            sig = _snapshot_sig(result)
            if sig:
                self._recent_sigs.append(sig)
            return result
        if action not in _STATE_ACTIONS:
            return result
        sig = _snapshot_sig(result)
        if not sig:
            return result
        self._recent_sigs.append(sig)
        if len(self._recent_sigs) > STUCK_REPEAT_LIMIT + 1:
            self._recent_sigs = self._recent_sigs[-(STUCK_REPEAT_LIMIT + 1):]
        # N consecutive actions produced the exact same page state (unchanged from prior snapshot)
        if (len(self._recent_sigs) >= STUCK_REPEAT_LIMIT
                and len(set(self._recent_sigs[-STUCK_REPEAT_LIMIT:])) == 1):
            return (f"[STUCK_LOOP: The page did not change after {STUCK_REPEAT_LIMIT} actions. "
                    "Try scroll, screenshot(annotate=True) to inspect visually, a different element, "
                    "or tell Brian you are stuck.]\n" + result)
        return result

    # -- the call ---------------------------------------------------------------------
    def call(self, **cmd) -> str:
        busy = heavy_job.held()
        if busy:
            return f"Browsing is off while {busy} runs, because it needs the memory. Try again in a few minutes."
        with self._lock:
            req_mode = cmd.pop("mode", None)
            if req_mode is not None and not self._custom_cmd:
                new_mode = policy.normalize_mode(req_mode)
                if new_mode != self.mode:
                    self.mode = new_mode
                    self._kill()
            if not self._alive():
                self._start()
            self._next_id += 1
            cmd["id"] = self._next_id
            t0 = time.time()
            try:
                self._proc.stdin.write(json.dumps(cmd) + "\n")
                self._proc.stdin.flush()
                ready, _, _ = select.select([self._proc.stdout], [], [], self.call_timeout)
                if not ready:
                    self._kill()
                    raise BrowseError(f"the browser took longer than {self.call_timeout:.0f}s and was stopped")
                line = self._proc.stdout.readline()
                if not line:
                    self._kill()
                    raise BrowseError("the browser closed unexpectedly; it will restart on the next call")
                reply = json.loads(line)
            except (BrokenPipeError, ValueError, OSError) as e:
                self._kill()
                raise BrowseError(f"the browser stopped responding ({type(e).__name__}); it will restart on the next call")
            if reply.get("id") != cmd["id"]:
                self._kill()
                raise BrowseError("browser protocol out of sync; restarted for the next call")
            self._log(cmd, reply, time.time() - t0, self.mode)
            if self._tree_mb() > self.max_mb:       # a leak or a monster page: start clean next time
                self._kill()
            else:
                self._arm_idle_timer()
            if not reply.get("ok"):
                raise BrowseError(reply.get("error") or "unknown browser error")
            return self._check_stuck(str(cmd.get("action") or ""), reply["result"])

    @staticmethod
    def _log(cmd: dict, reply: dict, secs: float, mode: str = policy.DEFAULT_MODE):
        """One line per call (action, address or element, outcome), so you can see where she went.
        Never logs typed text (which could contain sensitive input)."""
        try:
            LOG.parent.mkdir(exist_ok=True)
            what = (cmd.get("url")
                    or (f"n={cmd.get('n')}" if cmd.get("n") is not None else "")
                    or (f"tab={cmd.get('tab')}" if cmd.get("tab") is not None else "")
                    or cmd.get("selector")
                    or cmd.get("direction")
                    or cmd.get("key")
                    or "")
            res_str = str(reply.get("result", ""))
            with open(LOG, "a") as f:
                outcome = ("ERROR" if not reply.get("ok") else
                           "NEEDS_APPROVAL" if res_str.startswith("NEEDS_APPROVAL") else
                           "BLOCKED" if res_str.startswith("Blocked") else "ok")
                f.write(f"{time.strftime('%F %T')} {cmd.get('action')} {what} {outcome} {secs:.1f}s\n")
        except Exception:
            pass


_default = Browser()


def call(**cmd) -> str:
    return _default.call(**cmd)


def shutdown():
    _default.shutdown()
