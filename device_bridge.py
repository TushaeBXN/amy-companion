"""Async cross-device messaging bridge for Amy (LAN / Tailscale / mobile / multi-machine).

Provides:
- Device registry (Mac mini, Intel MacBook Pro, phone, GB10, etc.) with optional push endpoints.
- Non-blocking SQLite WAL message queue supporting BOTH push delivery (background HTTP with
  exponential backoff retries) and pull delivery (GET /bridge/pull/{device} + POST /bridge/ack/{id})
  for sleeping or NAT-ed devices.
- Constant-time bearer/header token auth (`AMY_BRIDGE_TOKEN`; loopback-only when unset).
- Optional wake-up task injection into `tasks.json` when an inbound device message arrives.
"""
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "device_bridge.db"
LOCAL_DEVICE = os.environ.get("AMY_DEVICE_NAME", "amy-mac-mini")
MAX_ATTEMPTS = 5
MAX_PAYLOAD_CHARS = 8000


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _emit(event: str, data: dict):
    try:
        import event_log as _el
        _el.emit(event, data, source="device_bridge")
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


def verify_token(provided: str, client_host: str = "") -> bool:
    """Authenticate bridge requests. Requires AMY_BRIDGE_TOKEN remotely; allows loopback if unset."""
    expected = (os.environ.get("AMY_BRIDGE_TOKEN") or "").strip()
    if expected:
        return bool(provided) and hmac.compare_digest(provided.strip(), expected)
    host = (client_host or "").strip().lower()
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


def _valid_http_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.hostname)
    except ValueError:
        return False


def _default_http_post(endpoint: str, body: dict, headers: dict, timeout: int = 8) -> tuple[bool, str]:
    import requests
    r = requests.post(endpoint, json=body, headers=headers, timeout=timeout)
    if r.ok:
        return True, r.text[:500]
    return False, f"HTTP {r.status_code}: {r.text[:200]}"


class DeviceBridge:
    def __init__(self, db_path: Path | str = DEFAULT_DB, tasks_file: Path | str | None = None,
                 local_device: str = LOCAL_DEVICE, sender=None):
        self.db_path = Path(db_path)
        self.tasks_file = Path(tasks_file) if tasks_file else (HERE / "tasks.json")
        self.local_device = local_device
        self._sender = sender or _default_http_post
        self._lock = threading.Lock()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    name         TEXT PRIMARY KEY,
                    endpoint     TEXT NOT NULL DEFAULT '',
                    capabilities TEXT NOT NULL DEFAULT '',
                    last_seen    TEXT NOT NULL,
                    meta         TEXT NOT NULL DEFAULT '{}'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id          TEXT PRIMARY KEY,
                    direction   TEXT NOT NULL,
                    from_device TEXT NOT NULL,
                    to_device   TEXT NOT NULL,
                    topic       TEXT NOT NULL,
                    payload     TEXT NOT NULL,
                    reply_to    TEXT NOT NULL DEFAULT '',
                    status      TEXT NOT NULL DEFAULT 'queued',
                    attempts    INTEGER NOT NULL DEFAULT 0,
                    next_retry  REAL NOT NULL DEFAULT 0,
                    last_error  TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bridge_dir_status ON messages(direction, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bridge_to_status ON messages(to_device, status)")
            conn.commit()

    # -- devices ----------------------------------------------------------------------
    def register_device(self, name: str, endpoint: str = "", capabilities: str = "",
                        meta: dict | None = None) -> dict:
        dev = (name or "").strip()[:80]
        if not dev:
            return {"ok": False, "error": "device name is required"}
        ep = (endpoint or "").strip()[:300]
        if ep and not _valid_http_url(ep):
            return {"ok": False, "error": f"invalid endpoint URL '{ep}' (must be http or https)"}
        now = _iso_now()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO devices (name, endpoint, capabilities, last_seen, meta)
                VALUES (?,?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET
                    endpoint=CASE WHEN excluded.endpoint != '' THEN excluded.endpoint ELSE devices.endpoint END,
                    capabilities=CASE WHEN excluded.capabilities != '' THEN excluded.capabilities ELSE devices.capabilities END,
                    last_seen=excluded.last_seen,
                    meta=excluded.meta
                """,
                (dev, ep, str(capabilities or "")[:300], now, json.dumps(meta or {})),
            )
            conn.commit()
        _emit("DeviceRegistered", {"device": dev, "has_endpoint": bool(ep)})
        return {"ok": True, "device": dev, "endpoint": ep, "last_seen": now}

    def list_devices(self) -> list[dict]:
        with self._conn() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY last_seen DESC").fetchall()]

    def _get_device(self, name: str) -> dict | None:
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM devices WHERE name=?", (name,)).fetchone()
            return dict(r) if r else None

    # -- outbound ---------------------------------------------------------------------
    def send(self, to_device: str, topic: str, payload, from_device: str = "",
             reply_to: str = "", dispatch_async: bool = True) -> dict:
        target = (to_device or "").strip()[:80]
        top = (topic or "message").strip()[:120]
        if not target:
            return {"ok": False, "error": "to_device is required"}
        body_str = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        body_str = body_str[:MAX_PAYLOAD_CHARS]
        mid = uuid.uuid4().hex[:12]
        now = _iso_now()
        sender_dev = (from_device or self.local_device)[:80]

        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO messages (id, direction, from_device, to_device, topic, payload,
                                      reply_to, status, attempts, next_retry, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,'queued',0,0,?,?)
                """,
                (mid, "out", sender_dev, target, top, body_str, str(reply_to or "")[:40], now, now),
            )
            conn.commit()

        _emit("DeviceMessageQueued", {"id": mid, "to": target, "topic": top})
        dev = self._get_device(target)
        delivery_mode = "push" if (dev and dev.get("endpoint")) else "pull"
        if delivery_mode == "push" and dispatch_async:
            threading.Thread(target=self._deliver_one, args=(mid,), daemon=True).start()
        return {"ok": True, "id": mid, "to_device": target, "topic": top,
                "status": "queued", "delivery": delivery_mode}

    def _deliver_one(self, msg_id: str) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id=? AND direction='out'", (msg_id,)).fetchone()
            if not row or row["status"] in ("delivered", "acked"):
                return True
            msg = dict(row)
            dev_row = conn.execute("SELECT * FROM devices WHERE name=?", (msg["to_device"],)).fetchone()
            if not dev_row or not dev_row["endpoint"]:
                return False
            endpoint = dev_row["endpoint"]

        token = (os.environ.get("AMY_BRIDGE_TOKEN") or "").strip()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Amy-Bridge-Token"] = token
        body = {
            "id": msg["id"],
            "from_device": msg["from_device"],
            "to_device": msg["to_device"],
            "topic": msg["topic"],
            "payload": msg["payload"],
            "reply_to": msg["reply_to"],
            "created_at": msg["created_at"],
        }
        try:
            ok, detail = self._sender(endpoint, body, headers, 8)
        except Exception as e:
            ok, detail = False, str(e)[:240]

        now_iso = _iso_now()
        attempts = int(msg["attempts"]) + 1
        with self._lock, self._conn() as conn:
            if ok:
                conn.execute(
                    "UPDATE messages SET status='delivered', attempts=?, last_error='', updated_at=? WHERE id=?",
                    (attempts, now_iso, msg_id),
                )
            else:
                backoff = min(3600, 30 * (2 ** (attempts - 1)))
                new_status = "failed" if attempts >= MAX_ATTEMPTS else "queued"
                conn.execute(
                    "UPDATE messages SET status=?, attempts=?, next_retry=?, last_error=?, updated_at=? WHERE id=?",
                    (new_status, attempts, time.time() + backoff, detail[:240], now_iso, msg_id),
                )
            conn.commit()
        return ok

    def flush_outbox(self, limit: int = 10) -> dict:
        """Attempt delivery for due queued outbound messages whose target device has an endpoint."""
        now = time.time()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT m.id FROM messages m
                JOIN devices d ON d.name = m.to_device
                WHERE m.direction='out' AND m.status='queued'
                  AND d.endpoint != '' AND m.next_retry <= ?
                ORDER BY m.created_at ASC LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        delivered = failed = 0
        for r in rows:
            if self._deliver_one(r["id"]):
                delivered += 1
            else:
                failed += 1
        return {"attempted": len(rows), "delivered": delivered, "failed": failed}

    # -- pull & ack (for phones / laptops behind NAT) ---------------------------------
    def pull(self, device: str, limit: int = 10) -> list[dict]:
        dev = (device or "").strip()
        if not dev:
            return []
        now = _iso_now()
        with self._lock, self._conn() as conn:
            # Touch device last_seen on poll
            conn.execute(
                "INSERT INTO devices (name, last_seen) VALUES (?,?) "
                "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen",
                (dev, now),
            )
            rows = conn.execute(
                """
                SELECT id, from_device, to_device, topic, payload, reply_to, created_at
                FROM messages
                WHERE direction='out' AND to_device=? AND status IN ('queued', 'in_flight')
                ORDER BY created_at ASC LIMIT ?
                """,
                (dev, max(1, min(int(limit or 10), 50))),
            ).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                ph = ",".join("?" * len(ids))
                conn.execute(f"UPDATE messages SET status='in_flight', updated_at=? WHERE id IN ({ph})",
                             [now, *ids])
            conn.commit()
        return [dict(r) for r in rows]

    def ack(self, msg_id: str, reply_payload=None, from_device: str = "") -> dict:
        mid = (msg_id or "").strip()
        now = _iso_now()
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not row:
                return {"ok": False, "error": f"unknown message id '{mid}'"}
            conn.execute("UPDATE messages SET status='acked', updated_at=? WHERE id=?", (now, mid))
            conn.commit()
        reply_info = None
        if reply_payload not in (None, ""):
            reply_info = self.receive(
                from_device=from_device or row["to_device"],
                topic=f"re:{row['topic']}",
                payload=reply_payload,
                reply_to=mid,
                wake=True,
            )
        return {"ok": True, "id": mid, "status": "acked", "reply": reply_info}

    # -- inbound ----------------------------------------------------------------------
    def _inject_wake_task(self, from_device: str, topic: str):
        try:
            try:
                with open(self.tasks_file, encoding="utf-8") as f:
                    data = json.load(f)
            except (FileNotFoundError, json.JSONDecodeError):
                data = {"tasks": []}
            if any(str(t.get("id", "")).startswith("once-bridge-") for t in data.get("tasks", [])):
                return
            tid = "once-bridge-" + datetime.now(timezone.utc).strftime("%m%d-%H%M%S")
            data.setdefault("tasks", []).append({
                "id": tid,
                "once": True,
                "owner": "amy",
                "prompt": (
                    f"Device '{from_device}' sent an async bridge message (topic: {topic}). "
                    "Call device_bridge action=inbox to read unread device messages, handle or "
                    "coordinate the request, and reply with device_bridge action=reply if appropriate."
                ),
            })
            self.tasks_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = str(self.tasks_file) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.tasks_file)
        except Exception:
            pass

    def receive(self, from_device: str, topic: str, payload, to_device: str = "",
                reply_to: str = "", wake: bool = True) -> dict:
        src = (from_device or "unknown-device").strip()[:80]
        top = (topic or "message").strip()[:120]
        body_str = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        body_str = body_str[:MAX_PAYLOAD_CHARS]
        mid = uuid.uuid4().hex[:12]
        now = _iso_now()
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO devices (name, last_seen) VALUES (?,?) "
                "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen",
                (src, now),
            )
            conn.execute(
                """
                INSERT INTO messages (id, direction, from_device, to_device, topic, payload,
                                      reply_to, status, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,'unread',?,?)
                """,
                (mid, "in", src, (to_device or self.local_device)[:80], top, body_str,
                 str(reply_to or "")[:40], now, now),
            )
            conn.commit()
        _emit("DeviceMessageReceived", {"id": mid, "from": src, "topic": top})
        _diary(f"Device '{src}' sent bridge message ({top}): {body_str[:160]}", ["device_bridge", src])
        if wake:
            self._inject_wake_task(src, top)
        return {"ok": True, "id": mid, "status": "received", "ts": now}

    def inbox(self, unread_only: bool = True, limit: int = 15, from_device: str = "") -> list[dict]:
        clauses = ["direction='in'"]
        params: list = []
        if unread_only:
            clauses.append("status='unread'")
        if from_device:
            clauses.append("from_device=?")
            params.append(from_device.strip())
        params.append(max(1, min(int(limit or 15), 50)))
        sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
        with self._conn() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def mark_read(self, msg_id: str) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE messages SET status='read', updated_at=? WHERE id=? AND direction='in'",
                (_iso_now(), msg_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def status(self) -> dict:
        with self._conn() as conn:
            dev_n = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
            unread = conn.execute("SELECT COUNT(*) FROM messages WHERE direction='in' AND status='unread'").fetchone()[0]
            queued = conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out' AND status IN ('queued','in_flight')").fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM messages WHERE direction='out' AND status='failed'").fetchone()[0]
        return {"local_device": self.local_device, "devices": dev_n,
                "unread_inbox": unread, "queued_outbox": queued, "failed_outbox": failed}


_default: DeviceBridge | None = None


def get_default() -> DeviceBridge:
    global _default
    if _default is None:
        _default = DeviceBridge()
    return _default
