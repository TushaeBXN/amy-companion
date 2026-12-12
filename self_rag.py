"""Self-directed RAG index for Amy — hybrid SQLite FTS5 + Ollama vector retrieval.

Lets Amy choose which local files, codebases, workbench docs, PDFs, or research notes to index,
keeps tracked files fresh during idle worker ticks, and supports hybrid semantic + BM25 search
with zero external vector DBs and automatic keyword fallback if Ollama is busy or offline.
"""
import hashlib
import os
import re
import sqlite3
import struct
import threading
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "rag_index.db"
EMBED_MODEL = os.environ.get("AMY_EMBED_MODEL", "nomic-embed-text")
MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_EXTENSIONS = {
    ".md", ".txt", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".yml",
    ".toml", ".html", ".css", ".sh", ".sql", ".csv", ".rst", ".log", ".pdf",
}
SKIP_DIRS = {".git", "venv", ".venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _to_blob(vec) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _from_blob(blob: bytes) -> np.ndarray:
    return np.array(struct.unpack(f"<{len(blob) // 4}f", blob), dtype=np.float32)


def _default_embed(text: str):
    import ollama
    r = ollama.embed(model=EMBED_MODEL, input=text)
    embeddings = (r.embeddings if hasattr(r, "embeddings") else r.get("embeddings")) or []
    if not embeddings:
        raise RuntimeError(f"empty embedding response from {EMBED_MODEL}")
    return np.array(embeddings[0], dtype=np.float32)


def default_allowed_roots() -> list[Path]:
    roots = [
        HERE,
        Path(os.environ.get("AMY_WORKBENCH", str(Path.home() / "amy-workbench"))),
        Path.home() / "amy-images",
    ]
    extra = os.environ.get("AMY_RAG_ROOTS", "").strip()
    if extra:
        for item in extra.split(os.pathsep):
            if item.strip():
                roots.append(Path(item.strip()).expanduser())
    return [r.resolve() for r in roots]


def chunk_text(text: str, size: int = 900, overlap: int = 150) -> list[str]:
    """Split text into overlapping chunks preferring paragraph or line boundaries."""
    cleaned = re.sub(r"\r\n?", "\n", text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= size:
        return [cleaned]
    chunks: list[str] = []
    start = 0
    n = len(cleaned)
    step_floor = max(1, size - overlap)
    while start < n:
        end = min(n, start + size)
        if end < n:
            cut = cleaned.rfind("\n\n", start + step_floor // 2, end)
            if cut == -1:
                cut = cleaned.rfind("\n", start + step_floor // 2, end)
            if cut == -1:
                cut = cleaned.rfind(" ", start + step_floor // 2, end)
            if cut > start:
                end = cut
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(start + 1, end - overlap)
    return chunks


def _read_text_file(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        return "\n\n".join((p.extract_text() or "") for p in reader.pages)
    return path.read_text(encoding="utf-8", errors="replace")


def _fts_query(raw: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(raw or "")
    if not tokens:
        return ""
    # Deduplicate preserving order; cap at 12 terms so FTS queries stay snappy.
    seen, kept = set(), []
    for t in tokens:
        tl = t.lower()
        if tl not in seen and len(tl) >= 2:
            seen.add(tl)
            kept.append(f'"{tl}"')
        if len(kept) >= 12:
            break
    return " OR ".join(kept)


def _default_engram_search(query: str, n: int = 5) -> list[dict]:
    import json as _json
    import engram_bridge as _eb
    raw = _eb.search(query, n=n)
    data = _json.loads(raw) if isinstance(raw, str) else raw
    return data if isinstance(data, list) else []


def _default_engram_add(content: str, room: str = "rag", source_ref: str = "") -> str:
    import engram_bridge as _eb
    return _eb.add_memory(content=content, wing="amy", room=room, hall="facts",
                          source="tool", source_ref=source_ref)


class SelfRAG:
    def __init__(self, db_path: Path | str = DEFAULT_DB, embed_fn=None,
                 allowed_roots: list[Path | str] | None = None,
                 engram_search_fn=None, engram_add_fn=None):
        self.db_path = Path(db_path)
        self.embed_fn = _default_embed if embed_fn is None else embed_fn
        self.engram_search_fn = _default_engram_search if engram_search_fn is None else engram_search_fn
        self.engram_add_fn = _default_engram_add if engram_add_fn is None else engram_add_fn
        self._roots = ([Path(r).expanduser().resolve() for r in allowed_roots]
                       if allowed_roots is not None else default_allowed_roots())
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
                CREATE TABLE IF NOT EXISTS sources (
                    path         TEXT PRIMARY KEY,
                    label        TEXT NOT NULL,
                    kind         TEXT NOT NULL DEFAULT 'file',
                    sha256       TEXT NOT NULL,
                    mtime        REAL NOT NULL DEFAULT 0,
                    chunk_count  INTEGER NOT NULL DEFAULT 0,
                    indexed_at   TEXT NOT NULL,
                    auto_refresh INTEGER NOT NULL DEFAULT 1,
                    tags         TEXT NOT NULL DEFAULT ''
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS chunks (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT NOT NULL,
                    chunk_idx   INTEGER NOT NULL,
                    text        TEXT NOT NULL,
                    emb         BLOB
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_path)")
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    text,
                    source_path UNINDEXED,
                    chunk_id UNINDEXED
                )
            """)
            conn.commit()

    def _safe_path(self, raw_path: str | Path) -> tuple[Path | None, str]:
        try:
            p = Path(raw_path).expanduser().resolve()
        except Exception as e:
            return None, f"invalid path: {e}"
        if not any(p == r or str(p).startswith(str(r) + os.sep) for r in self._roots):
            roots_str = ", ".join(str(r) for r in self._roots)
            return None, f"Blocked: '{p}' is outside allowed RAG roots ({roots_str})."
        return p, ""

    def _try_embed(self, text: str) -> bytes | None:
        if not self.embed_fn:
            return None
        try:
            vec = self.embed_fn(text)
            if vec is None:
                return None
            return _to_blob(np.asarray(vec, dtype=np.float32).tolist())
        except Exception:
            return None

    def _upsert_chunks(self, source_key: str, label: str, kind: str, content: str,
                       mtime: float, tags: str, auto_refresh: bool) -> dict:
        digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT sha256, chunk_count FROM sources WHERE path=?", (source_key,)).fetchone()
            if row and row["sha256"] == digest:
                # Update metadata if tags/label changed without re-embedding unchanged text.
                conn.execute(
                    "UPDATE sources SET mtime=?, tags=?, auto_refresh=? WHERE path=?",
                    (mtime, tags.strip(), int(bool(auto_refresh)), source_key),
                )
                conn.commit()
                return {"status": "unchanged", "chunks": row["chunk_count"], "path": source_key, "label": label}

            pieces = chunk_text(content)
            conn.execute("DELETE FROM chunks WHERE source_path=?", (source_key,))
            conn.execute("DELETE FROM chunks_fts WHERE source_path=?", (source_key,))

            embedded = 0
            for idx, piece in enumerate(pieces):
                blob = self._try_embed(piece)
                if blob is not None:
                    embedded += 1
                cur = conn.execute(
                    "INSERT INTO chunks (source_path, chunk_idx, text, emb) VALUES (?,?,?,?)",
                    (source_key, idx, piece, blob),
                )
                conn.execute(
                    "INSERT INTO chunks_fts (text, source_path, chunk_id) VALUES (?,?,?)",
                    (piece, source_key, cur.lastrowid),
                )

            conn.execute(
                """
                INSERT INTO sources (path, label, kind, sha256, mtime, chunk_count, indexed_at, auto_refresh, tags)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    label=excluded.label, kind=excluded.kind, sha256=excluded.sha256,
                    mtime=excluded.mtime, chunk_count=excluded.chunk_count,
                    indexed_at=excluded.indexed_at, auto_refresh=excluded.auto_refresh,
                    tags=excluded.tags
                """,
                (source_key, label, kind, digest, mtime, len(pieces),
                 time.strftime("%Y-%m-%dT%H:%M:%S"), int(bool(auto_refresh)), tags.strip()),
            )
            conn.commit()
        return {"status": "indexed", "chunks": len(pieces), "embedded": embedded,
                "path": source_key, "label": label}

    def _try_engram_sync(self, label: str, text: str, source_ref: str) -> bool:
        if not self.engram_add_fn:
            return False
        try:
            collapsed = re.sub(r"\s+", " ", text or "").strip()[:600]
            snippet = f"[{label}] {collapsed}"
            self.engram_add_fn(snippet, room="rag", source_ref=source_ref)
            return True
        except Exception:
            return False

    def index_file(self, path: str | Path, label: str = "", tags: str = "",
                   auto_refresh: bool = True, sync_engram: bool = False) -> dict:
        p, err = self._safe_path(path)
        if err or p is None:
            return {"status": "error", "error": err}
        if not p.is_file():
            return {"status": "error", "error": f"file not found: {p}"}
        size = p.stat().st_size
        if size > MAX_FILE_BYTES:
            return {"status": "error", "error": f"file too large ({size} bytes > {MAX_FILE_BYTES})"}
        try:
            content = _read_text_file(p)
        except Exception as e:
            return {"status": "error", "error": f"could not read {p.name}: {e}"}
        if not content.strip():
            return {"status": "error", "error": f"no readable text in {p.name}"}
        res = self._upsert_chunks(str(p), label or p.name, "file", content,
                                  p.stat().st_mtime, tags, auto_refresh)
        if sync_engram and res.get("status") == "indexed":
            res["engram_synced"] = self._try_engram_sync(res["label"], content, str(p))
        return res

    def index_dir(self, path: str | Path, tags: str = "", max_files: int = 40,
                  extensions: set[str] | None = None, auto_refresh: bool = True) -> dict:
        root, err = self._safe_path(path)
        if err or root is None:
            return {"status": "error", "error": err}
        if not root.is_dir():
            return {"status": "error", "error": f"directory not found: {root}"}
        exts = extensions or DEFAULT_EXTENSIONS
        cap = max(1, min(int(max_files or 40), 200))
        indexed = unchanged = skipped = total_chunks = 0
        count = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in sorted(dirnames) if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in sorted(filenames):
                if count >= cap:
                    break
                if fn.startswith("."):
                    continue
                fp = Path(dirpath) / fn
                if fp.suffix.lower() not in exts:
                    continue
                count += 1
                res = self.index_file(fp, label=str(fp.relative_to(root)), tags=tags, auto_refresh=auto_refresh)
                if res["status"] == "indexed":
                    indexed += 1
                    total_chunks += res.get("chunks", 0)
                elif res["status"] == "unchanged":
                    unchanged += 1
                else:
                    skipped += 1
            if count >= cap:
                break
        return {
            "status": "ok",
            "dir": str(root),
            "indexed": indexed,
            "unchanged": unchanged,
            "skipped": skipped,
            "chunks": total_chunks,
        }

    def index_note(self, label: str, text: str, tags: str = "", sync_engram: bool = True) -> dict:
        lbl = (label or "").strip()
        if not lbl or not (text or "").strip():
            return {"status": "error", "error": "Provide both label and text to index a note."}
        slug = re.sub(r"[^a-z0-9_-]+", "-", lbl.lower()).strip("-")[:60] or "note"
        source_key = f"note://{slug}"
        res = self._upsert_chunks(source_key, lbl, "note", text, time.time(), tags, False)
        if sync_engram and res.get("status") == "indexed":
            res["engram_synced"] = self._try_engram_sync(lbl, text, source_key)
        return res

    def _search_engram(self, query: str, n: int) -> list[dict]:
        if not self.engram_search_fn:
            return []
        try:
            hits = self.engram_search_fn(query, n)
        except Exception:
            return []
        out = []
        for h in hits or []:
            if not isinstance(h, dict):
                continue
            # Never surface superseded memories as current facts.
            if str(h.get("status") or "").upper() == "OUTDATED":
                continue
            text = str(h.get("text") or "").strip()
            if not text:
                continue
            wing = h.get("wing") or "amy"
            room = h.get("room") or "general"
            out.append({
                "origin": "engram",
                "source_path": f"engram://{wing}/{room}/{h.get('id', '')}",
                "label": f"engram:{wing}/{room}",
                "tags": str(h.get("hall") or ""),
                "chunk_idx": 0,
                "score": round(float(h.get("score") or 0.0), 3),
                "text": text,
            })
        return out

    def search(self, query: str, k: int = 5, tag: str = "", include_engram: bool = True) -> list[dict]:
        """Hybrid vector + FTS5 BM25 search across indexed local files AND Engram memory."""
        q = (query or "").strip()
        if not q:
            return []
        k = max(1, min(int(k or 5), 20))
        tag_filter = (tag or "").strip().lower()

        with self._conn() as conn:
            sources = {
                r["path"]: dict(r)
                for r in conn.execute("SELECT * FROM sources").fetchall()
            }
            if tag_filter:
                allowed_paths = {
                    p for p, s in sources.items()
                    if tag_filter in (s.get("tags") or "").lower()
                }
            else:
                allowed_paths = set(sources.keys())

            # 1. FTS5 BM25 keyword scores
            bm25_scores: dict[int, float] = {}
            fts_q = _fts_query(q)
            if fts_q and allowed_paths:
                try:
                    rows = conn.execute(
                        "SELECT chunk_id, source_path, bm25(chunks_fts) AS rank "
                        "FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY rank LIMIT ?",
                        (fts_q, k * 6),
                    ).fetchall()
                    for r in rows:
                        if r["source_path"] in allowed_paths:
                            # SQLite bm25() returns smaller/more-negative numbers for better matches.
                            bm25_scores[int(r["chunk_id"])] = 1.0 / (1.0 + max(0.0, float(r["rank"]) + 10.0) / 10.0)
                except sqlite3.OperationalError:
                    pass

            # 2. Vector cosine similarity scores (if embeddings are available)
            vec_scores: dict[int, float] = {}
            q_vec = None
            if self.embed_fn and allowed_paths:
                try:
                    raw_q = self.embed_fn(q)
                    if raw_q is not None:
                        q_vec = np.asarray(raw_q, dtype=np.float32)
                        q_vec = q_vec / (np.linalg.norm(q_vec) + 1e-9)
                except Exception:
                    q_vec = None

            if q_vec is not None:
                for r in conn.execute("SELECT id, source_path, emb FROM chunks WHERE emb IS NOT NULL").fetchall():
                    if r["source_path"] not in allowed_paths:
                        continue
                    try:
                        v = _from_blob(r["emb"])
                        if v.shape != q_vec.shape:
                            continue
                        v = v / (np.linalg.norm(v) + 1e-9)
                        sim = float(np.dot(q_vec, v))
                        if sim > 0:
                            vec_scores[int(r["id"])] = sim
                    except Exception:
                        continue

            cand_ids = set(bm25_scores.keys()) | set(vec_scores.keys())
            results = []
            if cand_ids:
                fused = []
                for cid in cand_ids:
                    vs = vec_scores.get(cid, 0.0)
                    bs = bm25_scores.get(cid, 0.0)
                    score = (0.65 * vs + 0.35 * bs) if vec_scores else bs
                    fused.append((score, cid))
                fused.sort(reverse=True)
                top_ids = [cid for _, cid in fused[:k]]
                score_map = dict((cid, sc) for sc, cid in fused[:k])

                placeholders = ",".join("?" * len(top_ids))
                chunk_rows = {
                    int(r["id"]): dict(r)
                    for r in conn.execute(
                        f"SELECT id, source_path, chunk_idx, text FROM chunks WHERE id IN ({placeholders})",
                        top_ids,
                    ).fetchall()
                }
                for cid in top_ids:
                    ch = chunk_rows.get(cid)
                    if not ch:
                        continue
                    src = sources.get(ch["source_path"], {})
                    results.append({
                        "origin": "rag",
                        "source_path": ch["source_path"],
                        "label": src.get("label", ch["source_path"]),
                        "tags": src.get("tags", ""),
                        "chunk_idx": ch["chunk_idx"],
                        "score": round(score_map[cid], 3),
                        "text": ch["text"],
                    })

        if include_engram and not tag_filter:
            results.extend(self._search_engram(q, n=k))
            results.sort(key=lambda r: r.get("score", 0.0), reverse=True)
            results = results[:k]
        return results

    def list_sources(self, tag: str = "") -> list[dict]:
        tag_filter = (tag or "").strip().lower()
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT path, label, kind, chunk_count, indexed_at, auto_refresh, tags "
                "FROM sources ORDER BY indexed_at DESC"
            ).fetchall()]
        if tag_filter:
            rows = [r for r in rows if tag_filter in (r.get("tags") or "").lower()]
        return rows

    def remove_source(self, target: str) -> tuple[bool, str]:
        t = (target or "").strip()
        if not t:
            return False, "Provide a path or label to remove."
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT path, label FROM sources WHERE path=? OR label=? LIMIT 1", (t, t)
            ).fetchone()
            if not row:
                return False, f"No indexed source matching '{t}'."
            p = row["path"]
            conn.execute("DELETE FROM chunks WHERE source_path=?", (p,))
            conn.execute("DELETE FROM chunks_fts WHERE source_path=?", (p,))
            conn.execute("DELETE FROM sources WHERE path=?", (p,))
            conn.commit()
        return True, f"Removed '{row['label']}' ({p}) from RAG index."

    def refresh_stale(self, max_files: int = 5) -> dict:
        """Re-index tracked files whose mtime changed on disk; prune deleted files."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT path, label, mtime, tags FROM sources WHERE kind='file' AND auto_refresh=1"
            ).fetchall()
        updated = removed = checked = 0
        for r in rows:
            if updated + removed >= max_files:
                break
            p = Path(r["path"])
            checked += 1
            if not p.exists():
                self.remove_source(r["path"])
                removed += 1
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if abs(mtime - float(r["mtime"])) > 0.01:
                res = self.index_file(p, label=r["label"], tags=r["tags"], auto_refresh=True)
                if res.get("status") == "indexed":
                    updated += 1
        return {"checked": checked, "updated": updated, "removed": removed}


_default: SelfRAG | None = None


def get_default() -> SelfRAG:
    global _default
    if _default is None:
        _default = SelfRAG()
    return _default
