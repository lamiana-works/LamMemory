"""LamMemory v1 — ストア（SQLite）。

方針:
- 原文は消さない。ここは索引と検索のための器で、生ログは元の場所に残る。
- 各イベントは src_path / src_line を持つので、常に原文の行へ戻れる。
- 取り込みはセッション単位のトランザクション。途中で落ちても壊れない。
"""

from collections import Counter, defaultdict, deque
import json
from pathlib import Path
import os
import sqlite3
from .normalize import time_key
import time

DEFAULT_DB = os.path.expanduser("~/.lammemory/index.sqlite3")

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sessions (
  session_id     TEXT PRIMARY KEY,
  source         TEXT NOT NULL,          -- codex | claude
  path           TEXT NOT NULL,
  project        TEXT,
  cwd            TEXT,
  thread_id      TEXT,                   -- CODEX のスレッドid（ファイルをまたいで再出現する）
  parent_session TEXT,                   -- CODEX subagent の親スレッド / task の親セッション
  thread_root    TEXT,
  started_at     TEXT,
  ended_at       TEXT,
  n_events       INTEGER DEFAULT 0,
  src_size       INTEGER,
  src_mtime      REAL,
  ingested_at    TEXT
);

CREATE TABLE IF NOT EXISTS events (
  event_id   TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  seq        INTEGER NOT NULL,
  ts         TEXT,
  source     TEXT,
  actor      TEXT,                       -- user | assistant | tool | system | meta
  kind       TEXT,                       -- message | tool_use | tool_result | reasoning | meta
  node_id    TEXT,                       -- Claude uuid
  parent_id  TEXT,                       -- Claude parentUuid（木は属性として保持）
  body       TEXT,
  truncated  INTEGER DEFAULT 0,
  src_path   TEXT,
  src_line   INTEGER,
  meta       TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_session ON events(session_id, seq);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
  body, event_id UNINDEXED, tokenize='trigram'
);

-- 索引エントリ: 決定 / WHY / 却下 / 未確立 / 観察
CREATE TABLE IF NOT EXISTS index_entries (
  entry_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  kind       TEXT NOT NULL,              -- decision | why | rejected | unknown | observation | memo
  title      TEXT NOT NULL,
  body       TEXT,
  scope      TEXT,                       -- プロジェクト等のスコープタグ
  provenance TEXT,                       -- 誰が・いつ・何を根拠に（json）
  confidence TEXT,                       -- high | medium | low | bottom(=分からない)
  fmt        TEXT DEFAULT 'ja',          -- ja(自然文) | lmx(圧縮記法)
  source     TEXT,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_entries_session ON index_entries(session_id);

CREATE TABLE IF NOT EXISTS entry_events (
  entry_id INTEGER NOT NULL,
  event_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_entry_events ON entry_events(entry_id);

CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
  title, body, entry_id UNINDEXED, tokenize='trigram'
);
"""


# --- 全文検索に載せる範囲 -------------------------------------------------
FTS_SKIP_KINDS = set(["tool_result", "tool_use"])
FTS_MAX = 8000            # 1イベントあたり索引に載せる先頭文字数


def _fts_target(e):
    if not e.get("body"):
        return False
    if e.get("source") == "codex" and e.get("parent_id"):
        return False
    return e.get("kind") not in FTS_SKIP_KINDS


APP_ID = 0x4C414D33
REQUIRED = {
    "sessions": {"session_id", "path", "src_mtime", "src_size", "ingested_at"},
    "events": {"event_id", "session_id", "node_id", "src_path", "seq", "body"},
    "events_fts": {"body", "event_id"},
    "index_entries": {"entry_id", "provenance", "fmt", "scope", "source"},
    "entries_fts": {"body", "title", "entry_id"},
    "entry_events": {"entry_id", "event_id"},
}


def _validate(con):
    marker = con.execute("PRAGMA application_id").fetchone()[0]
    if marker not in (0, APP_ID):
        raise ValueError("Not a LamMemory database")
    for table, columns in REQUIRED.items():
        actual = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if not columns <= actual:
            raise ValueError("Not a compatible LamMemory database")
    return marker


def _upgrade(con):
    # Maintain an indexed reverse mapping for FTS5's UNINDEXED event_id.
    with con:
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("PRAGMA application_id").fetchone()[0]:
            con.execute("CREATE TABLE fts_lookup (id INTEGER PRIMARY KEY, event_id TEXT UNIQUE)")
            con.execute("INSERT INTO fts_lookup SELECT rowid, event_id FROM events_fts")
            con.execute("ALTER TABLE sessions ADD COLUMN max_id INTEGER DEFAULT 0")
            con.execute("ALTER TABLE sessions ADD COLUMN revision INTEGER DEFAULT 0")
            con.execute(f"PRAGMA application_id={APP_ID}")


def connect(db_path=None, *, readonly=False):
    path = Path(db_path or DEFAULT_DB).expanduser().resolve()
    fresh = not path.exists()
    if fresh and not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ro" if readonly else ("rwc" if fresh else "rw")
    con = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    con.create_function("lam_time", 1, time_key, deterministic=True)
    try:
        if fresh and not readonly:
            if con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                _validate(con)
            else:
                con.executescript(SCHEMA)
        marker = _validate(con)
        if not readonly and not marker:
            if con.execute("SELECT 1 FROM sessions WHERE source NOT IN ('claude','codex') LIMIT 1").fetchone():
                raise ValueError("Unsupported database sources. Use a separate index.")
            _upgrade(con)
        return con
    except Exception:
        con.close()
        raise


def _evidence(meta):
    if not meta or ("evidence_sha256" not in meta and "tool_sha256" not in meta):
        return None
    fields = json.loads(meta)
    return fields.get("evidence_sha256") or fields.get("tool_sha256")


def _same_message_evidence(old, new):
    """Old facts must survive. New, independently validated facts can arrive later."""
    before = json.loads(old["meta"] or "{}")
    after = json.loads(new.get("meta") or "{}")
    for key in ("message_sha256", "completion_sha256", "enclosing_turn"):
        if key in before and before[key] != after.get(key):
            return False
    if new["source"] == "claude":
        # Pre-RC15 rows can still have the former visible preview. New rows
        # also cover the complete ordered block content, beyond both limits.
        if "visible_quote" in before:
            return before["visible_quote"] == after.get("visible_quote")
        if "visible_quote" in after and "message_sha256" not in before:
            # Legacy thinking-only groups predate the preview. A newly mixed
            # group cannot be reconstructed unambiguously from their rendering.
            return not after["visible_quote"] and (old["body"] or "").startswith("[thinking] ")
        return True
    prior = before.get("message_context")
    current = after.get("message_context")
    if not prior:
        return True
    return bool(current and prior[:2] == current[:2]
                and (not prior[2] or prior[2] == current[2]))


def _check_legacy_completions(con, sid, events):
    """Old completion digests carry no item key. Never guess a target.

    On the first upgrade of an unbound, cited Codex item preserve the
    previously verifiable completion set. A first late append is fine.
    """
    available = Counter((e.get("parent_id"), _evidence(e.get("meta"))) for e in events
                        if e["kind"] == "event:item_completed")
    for row in con.execute("SELECT parent_id,meta FROM events WHERE session_id=? "
                           "AND kind='event:item_completed'", (sid,)):
        digest = _evidence(row["meta"])
        if digest:
            key = (row["parent_id"], digest)
            if not available[key]:
                raise ValueError("Legacy completion evidence changed. Previous session retained")
            available[key] -= 1



def _evidence_changed(old, new):
    if new is None or new["source"] not in ("codex", "claude"):
        return False
    if old["kind"] == "message" and new["kind"] == "message":
        return not _same_message_evidence(old, new)
    prior = _evidence(old["meta"])
    current = _evidence(new.get("meta"))
    if prior:
        return current != prior
    if not current:
        return False
    # Permit upgrades of unpinned rows, except for missing legacy inputs
    # during an operation that must prove the previous transcript survived.
    return (new["source"] == "codex" and old["kind"] == "tool_use"
            and (old["body"] or "").endswith("] None"))


def _check_partial_update(con, sid, events):
    """Allow valid appends past bad lines only if every indexed record survives."""
    previous = con.execute(
        "SELECT src_line,actor,kind,node_id,ts,body,truncated,meta FROM events "
        "WHERE session_id=? ORDER BY seq", (sid,))
    incoming = iter(events)
    for row in previous:
        expected = tuple(row)[:-1]
        for e in incoming:
            if _evidence_changed(row, e):
                if (row["src_line"] == e["src_line"] and row["kind"] == "tool_use"
                        and e["source"] == "codex" and not _evidence(row["meta"])
                        and (row["body"] or "").endswith("] None")):
                    raise ValueError("Legacy tool input unavailable. Preserve the old index and "
                                     "check the log separately. Previous session retained")
                continue
            actual = (e.get("src_line"), e.get("actor"), e.get("kind"), e.get("node_id"),
                      e.get("ts"), e.get("body"), e.get("truncated", 0))
            if actual == expected:
                break
            # Older Codex importers flagged some tools differently, even
            # with byte-for-byte identical stored text and source identity.
            if (e.get("source") == "codex" and e["kind"] in ("tool_use", "tool_result")
                    and actual[:6] == expected[:6]):
                break
            # Older imports left some inherited message bodies empty. Allow
            # filling just those placeholders at the same source line.
            if (e.get("source") == "codex" and e.get("parent_id") and e["kind"] == "message"
                    and expected[5] == "" and actual[5] and actual[:5] == expected[:5]
                    and actual[6] == expected[6]):
                break
        else:
            raise ValueError("Incomplete input. Previous session retained")


def _check_origin_changes(con, sid, events):
    """Cancel unchanged records first. Only residual ambiguity needs text matching."""
    old = con.execute(
        "SELECT node_id,actor,kind,ts,body,parent_id FROM events WHERE session_id=?",
        (sid,)).fetchall()
    multiplicity = [Counter(r["node_id"] for r in rows if r["node_id"]) for rows in (old, events)]
    nodes = defaultdict(lambda: [0, 0])
    residual = Counter()
    for rows, delta in ((old, -1), (events, 1)):
        for row in rows:
            node = row["node_id"]
            side = int(bool(row["parent_id"]))
            if node:
                nodes[node][side] += delta
            if row["body"]:
                key = (row["actor"], row["kind"], row["ts"], row["body"])
                residual[side, node, key] += delta
    bodies = defaultdict(lambda: [0, 0])
    ambiguous = set()
    for (side, node, key), delta in residual.items():
        if delta:
            bodies[key][side] += delta
            if not node or any(c[node] > 1 for c in multiplicity):
                ambiguous.add(key)
    if (any(a * b < 0 for a, b in nodes.values())
            or any(bodies[k][0] * bodies[k][1] < 0 for k in ambiguous)):
        raise ValueError("Codex record crossed history boundary. Previous session retained")


def _verified_legacy_append(con, sid, events, previous_end):
    """An old log with no mode needs a previously recorded child header and intact prefix."""
    rows = con.execute(
        "SELECT src_line,kind,actor,node_id,ts,body,parent_id,truncated "
        "FROM events WHERE session_id=? ORDER BY seq", (sid,)).fetchall()
    if not (previous_end < len(rows) <= len(events)):
        return False
    header = rows[previous_end]
    if (header["kind"] != "session_meta" or not header["node_id"]
            or header["node_id"] != rows[0]["node_id"]):
        return False
    return all(all(old[k] == new[k] for k in old.keys()) for old, new in zip(rows, events))



def _check_fork(con, sid, events):
    """Validate the inherited prefix under the session write lock.

    Return a line-to-origin mapping only on the first verified import of
    a legacy fork that predates the per-event parent marker.
    """
    if not sid.startswith("codex:"):
        return {}
    old = con.execute(
        "SELECT e.kind,e.node_id,e.parent_id,s.parent_session,s.n_events "
        "FROM events e JOIN sessions s USING(session_id) "
        "WHERE e.session_id=? AND e.seq=2", (sid,)).fetchone()
    if not old:
        return {}
    parent = events[1].get("parent_id") if len(events) > 1 else None
    if old["parent_id"]:
        if old["parent_id"] != parent:
            raise ValueError("Codex fork parent changed. Previous session retained")
        previous_end = con.execute(
            "SELECT max(seq) FROM events WHERE session_id=? AND parent_id IS NOT NULL",
            (sid,)).fetchone()[0]
        incoming_end = max(e["seq"] for e in events if e.get("parent_id"))
        first = con.execute("SELECT meta FROM events WHERE session_id=? AND seq=1",
                            (sid,)).fetchone()
        mode = json.loads(first[0] or "{}").get("fork_mode") if first else None
        if (events[0].get("open_history") and mode != "open"
                and not (mode is None and previous_end == incoming_end
                         and _verified_legacy_append(con, sid, events, previous_end))):
            raise ValueError("Unverified loss of Codex history boundary. Previous session retained")
        if previous_end != incoming_end:
            # A fork without a boundary can gain more inherited records
            # until its child header arrives. Never reclassify an old row.
            if not (previous_end == old["n_events"] and incoming_end > previous_end
                    and events[0].get("open_history")):
                raise ValueError("Codex history boundary changed. Previous session retained")
        _check_origin_changes(con, sid, events)
        return {}
    if not parent:
        return {}
    if (old["kind"] != "session_meta" or old["node_id"] != parent
            or old["parent_session"] != parent):
        raise ValueError("Unverified Codex fork. Previous session retained")
    _check_partial_update(con, sid, events)
    return {e["src_line"]: e["parent_id"] for e in events if e.get("parent_id")}


def _assign_ids(con, sid, events, origins=None):
    """Keep old references for matching nodes or identical records, never recycle IDs."""
    state = con.execute("SELECT max_id, revision FROM sessions WHERE session_id=?", (sid,)).fetchone()
    high, revision = tuple(state) if state else (0, 0)
    known = defaultdict(deque)
    legacy = _check_fork(con, sid, events) if origins is None else origins
    codex = sid.startswith("codex:")

    def identity(e):
        origin = e.get("parent_id") if codex else None
        node = e.get("node_id")
        # A Claude UUID identifies the whole message, including multiple prose
        # segments separated by tools. Never assign a segment by ordinal alone.
        if node and sid.startswith(("claude:", "codex:")):
            return (origin, e.get("actor"), e.get("kind"), node, e.get("body"))
        return (origin, e.get("actor"), e.get("kind"), node, None if node else (e.get("ts"), e.get("body")))

    for row in con.execute("SELECT event_id,actor,kind,node_id,ts,body,parent_id,src_line,meta "
                           "FROM events WHERE session_id=? ORDER BY seq", (sid,)):
        suffix = row["event_id"].rsplit(":", 1)[-1]
        if suffix.isdecimal():
            high = max(high, int(suffix))
        record = dict(row)
        if legacy:
            record["parent_id"] = legacy.get(record["src_line"])
        fingerprint = _evidence(record["meta"]) if sid.startswith(("claude:", "codex:")) else None
        known[identity(record), fingerprint].append(record)
    for e in events:
        key = identity(e)
        fingerprint = _evidence(e.get("meta")) if sid.startswith(("claude:", "codex:")) else None
        previous = known.get((key, fingerprint))
        if not previous and fingerprint:
            # Only legacy rows lack the fingerprint. Direct links must still
            # pass the independent check below before any changes commit.
            previous = known.get((key, None))
        if previous and e["kind"] == "message" and e["source"] in ("codex", "claude"):
            # Match the same content and context even if equal previews are
            # reordered. A changed fact must not reuse the previous ID.
            candidate = next((r for r in previous if _same_message_evidence(r, e)), None)
            if candidate is not None:
                previous.remove(candidate)
                e["event_id"] = candidate["event_id"]
                continue
            previous = None
        if previous:
            e["event_id"] = previous.popleft()["event_id"]
        else:
            high += 1
            e["event_id"] = f"{sid}:{high}"
    return high, revision + 1


def clear_auto_entries(con, session_id=None):
    """Invalidate generated quotes within the caller's transaction."""
    sql = "SELECT entry_id FROM index_entries WHERE source='auto'"
    params = ()
    if session_id is not None:
        sql += " AND session_id=?"
        params = (session_id,)
    ids = con.execute(sql, params).fetchall()
    for table in ("entries_fts", "entry_events", "index_entries"):
        con.executemany(f"DELETE FROM {table} WHERE entry_id=?", ids)
    return len(ids)


def recover_codex_fork(con, path, *, session_id, child, parent, end):
    """Opt-in repair of one verified RC9 fork on a backed-up DB copy."""
    from .normalize import parse_codex
    path = str(Path(path).resolve(strict=True))
    st = os.stat(path)
    meta, events = parse_codex(path)
    if (not child or not parent or parent == child or meta["session_id"] != session_id
            or meta["thread_id"] != child or meta["parent_session"] != parent
            or meta["malformed"] or len(events) < 3 or events[1]["parent_id"] != parent
            or events[0].get("fork_end") != end or type(end) is not int
            or not any(e["kind"] == "message" and e["body"] and not e["parent_id"]
                       for e in events)):
        raise ValueError("Corrected fork does not match the requested identity and boundary")
    meta["repair_stat"] = (st.st_size, st.st_mtime_ns)
    return replace_session(con, meta, events, _repair=True)


def _repair_origins(con, prior, meta, events):
    # Called only under the session write lock. Never infer a repair from sync.
    st = os.stat(meta["path"])
    if (not prior or prior["path"] != meta["path"]
            or meta["repair_stat"] != (st.st_size, st.st_mtime_ns)):
        raise ValueError("Missing session, path mismatch or concurrent source edit")
    rows = con.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq",
                       (meta["session_id"],)).fetchall()
    child, parent = meta["thread_id"], meta["parent_session"]
    old_parent, old_cwd = con.execute(
        "SELECT parent_session, cwd FROM sessions WHERE session_id=?",
        (meta["session_id"],)).fetchone()
    # In the missing-first-header case the old owner was the parent.
    expected_cwd = meta["cwd"] if prior["thread_id"] == child else events[0].get("parent_cwd")
    if old_cwd != expected_cwd:
        raise ValueError("Working directory changed during recovery")
    if prior["thread_id"] == child and old_parent != parent:
        raise ValueError("Parent identity changed during recovery")
    if len(rows) < 2 or rows[0]["kind"] != "session_meta":
        raise ValueError("Unrecognized previous header")
    previous = json.loads(rows[0]["meta"] or "{}")
    if previous.get("fork_mode"):
        raise ValueError("Already classified fork. Recovery refused")
    if (prior["thread_id"] == parent and rows[0]["src_line"] == 2
            and rows[0]["node_id"] == parent and not any(r["parent_id"] for r in rows)):
        expected = events[1:]
        shift = 0
    elif (prior["thread_id"] == child and rows[0]["node_id"] == child
          and not any(r["parent_id"] for r in rows) and events[0].get("vscode_fork")):
        # RC10 did not mark headerless local exports. Do not relabel a
        # possible local turn even when an operator supplies a parent header.
        kinds = {r["kind"] for r in rows}
        if (previous.get("originator") != "codex_vscode"
                or {"event:task_started", "turn_context", "event:item_completed"} <= kinds):
            raise ValueError("Unverified headerless export. Recovery refused")
        expected = events[:1] + events[2:]
        shift = 1
    elif (prior["thread_id"] == child and rows[0]["node_id"] == child
          and all(r["parent_id"] == parent for r in rows[1:])):
        expected = events
        shift = 0
    else:
        raise ValueError("Previous session does not match a supported RC9 repair")
    if len(expected) != len(rows):
        raise ValueError("Unexpected record count during recovery")
    origins = {}
    for i, (row, event) in enumerate(zip(rows, expected)):
        if (row["src_line"] + (shift if i else 0) != event["src_line"]
                or row["truncated"] or event["truncated"] or _evidence_changed(row, event)
                or any(row[k] != event[k] for k in ("node_id", "actor", "kind", "ts", "body"))):
            raise ValueError("Original record changed. Recovery cancelled")
        origins[row["src_line"]] = event["parent_id"]
    return origins



def _protect_references(con, sid, events, *, repairing):
    """Compare manual evidence under the write lock, before deleting old rows."""
    prefix = sid + ":"
    refs = con.execute(
        "SELECT l.event_id AS target, e.session_id, e.actor, e.kind, e.node_id, "
        "e.body, e.parent_id, e.truncated, e.ts, e.src_line, e.meta FROM entry_events l "
        "JOIN index_entries i ON i.entry_id=l.entry_id "
        "LEFT JOIN events e ON e.event_id=l.event_id "
        "WHERE i.source='manual' AND substr(l.event_id,1,?)=?",
        (len(prefix), prefix)).fetchall()
    if not refs:
        return
    incoming = {e["event_id"]: e for e in events}
    checked_legacy = False
    for row in refs:
        eid = row["target"]
        new = incoming.get(eid)
        if row["session_id"] != sid:
            # A pre-existing dangling reference must not acquire an unrelated target.
            if new is not None:
                raise ValueError(f"Unresolved manual reference would be reused: {eid}")
            continue
        if (not checked_legacy and not repairing and sid.startswith("codex:")
                and row["kind"] == "message" and row["node_id"]):
            info = json.loads(row["meta"] or "{}")
            if "message_sha256" not in info and not info.get("message_context"):
                _check_legacy_completions(con, sid, events)
                checked_legacy = True
        # Match the legacy tool clipping exception in _check_partial_update.
        # The stored body and identity must still match exactly.
        legacy_tool = (new is not None and new["source"] == "codex"
                       and row["kind"] in ("tool_use", "tool_result")
                       and new["src_line"] == row["src_line"] and new.get("ts") == row["ts"])
        if (new is not None and new["source"] in ("claude", "codex")
                and _evidence(new.get("meta")) and not _evidence(row["meta"])):
            raise ValueError(f"Legacy citation lacks evidence for {eid}. "
                             "Preserve the old index and compare separately. Previous session retained")
        if (new is None or _evidence_changed(row, new)
                or any(new.get(k) != row[k] for k in ("actor", "kind", "node_id", "body"))
                or (new["truncated"] != row["truncated"] and not legacy_tool)
                or (not repairing and new.get("parent_id") != row["parent_id"])):
            raise ValueError(f"Manual evidence would change: {eid}. Previous session retained")



def replace_session(con, meta, events, *, _repair=False):
    """1セッションを丸ごと入れ替える。原子的。"""
    sid = meta["session_id"]
    # SQLite LIKE and some FTS5 versions stop at NUL. Leave source files intact.
    for event in events:
        if event.get("body"):
            event["body"] = event["body"].replace(chr(0), "\ufffd")
    with con:
        con.execute("BEGIN IMMEDIATE")
        prior = con.execute("SELECT path, thread_id, revision FROM sessions WHERE session_id=?", (sid,)).fetchone()
        origins = _repair_origins(con, prior, meta, events) if _repair else None
        if prior and meta["source"] == "claude":
            owner = meta.get("thread_id")
            if prior["thread_id"] and prior["thread_id"] != owner:
                raise ValueError("Claude session identity changed or disappeared. Previous session retained")
            path = Path(prior["path"])
            subagent = path.parent.name == "subagents"
            if not prior["thread_id"] and owner:
                # RC12 did not persist the owner. Identical text and UUIDs
                # cannot verify a conflicting identity on the first upgrade.
                expected = path.parent.parent.name if subagent else path.stem
                if owner != expected:
                    raise ValueError("Unverified legacy Claude owner. Previous session retained")
            first = con.execute("SELECT meta FROM events WHERE session_id=? AND seq=1",
                                (sid,)).fetchone()
            previous_agent = json.loads(first[0] or "{}").get("agent_id") if first else None
            agent = json.loads(events[0].get("meta") or "{}").get("agent_id") if events else None
            if previous_agent and agent != previous_agent:
                raise ValueError("Claude agent changed or disappeared. Previous session retained")
            if not previous_agent and agent and not (subagent and path.stem == "agent-" + agent):
                raise ValueError("Unverified legacy Claude agent. Previous session retained")
        if not _repair and prior and meta["source"] == "codex" and prior["thread_id"]:
            if prior["thread_id"] != meta.get("thread_id"):
                raise ValueError(f"Thread identity changed for {sid}. Existing session and notes retained.")
        if "checked_stat" in meta:
            current = os.stat(meta["path"])
            if (current.st_size, current.st_mtime_ns) != meta["checked_stat"]:
                raise ValueError("File changed before commit. Retry sync")
            if prior and prior["path"] == meta["path"] and prior["revision"] != meta["expected_revision"]:
                raise ValueError("Session changed during sync. Retry sync")
        if prior and prior["path"] != meta["path"]:
            if meta["source"] != "codex" or os.path.exists(prior["path"]):
                raise ValueError(f"Duplicate session: {sid}")
            # Even a matching thread ID does not prove a copy is complete.
            _check_partial_update(con, sid, events)
        if prior and (meta.get("malformed") or meta.get("history_only")):
            _check_partial_update(con, sid, events)
        high, revision = _assign_ids(con, sid, events, origins)
        _protect_references(con, sid, events, repairing=_repair)
        clear_auto_entries(con, sid)
        ids = con.execute(
            "SELECT f.id FROM events e JOIN fts_lookup f ON f.event_id=e.event_id "
            "WHERE e.session_id=?", (sid,)).fetchall()
        con.executemany("DELETE FROM events_fts WHERE rowid=?", ids)
        con.executemany("DELETE FROM fts_lookup WHERE id=?", ids)
        con.execute("DELETE FROM events WHERE session_id=?", (sid,))
        con.execute("DELETE FROM sessions WHERE session_id=?", (sid,))
        con.execute(
            "INSERT INTO sessions(session_id, source, path, project, cwd, thread_id,"
            " parent_session, thread_root, started_at, ended_at, n_events, src_size,"
            " src_mtime, ingested_at, max_id, revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, meta.get("source"), meta.get("path"), meta.get("project"), meta.get("cwd"),
             meta.get("thread_id"),
             meta.get("parent_session"), meta.get("thread_root"), meta.get("started_at"),
             meta.get("ended_at"), len(events), meta.get("src_size"), meta.get("src_mtime"),
             time.strftime("%Y-%m-%dT%H:%M:%S"), high, revision))
        con.executemany(
            "INSERT INTO events(event_id, session_id, seq, ts, source, actor, kind, node_id,"
            " parent_id, body, truncated, src_path, src_line, meta)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(e["event_id"], sid, e["seq"], e.get("ts"), e.get("source"), e.get("actor"),
              e.get("kind"), e.get("node_id"), e.get("parent_id"), e.get("body"),
              e.get("truncated", 0), e.get("src_path"), e.get("src_line"), e.get("meta"))
             for e in events])
        for e in events:
            if _fts_target(e):
                cur = con.execute("INSERT INTO events_fts(body,event_id) VALUES(?,?)",
                                  (e["body"][:FTS_MAX], e["event_id"]))
                con.execute("INSERT INTO fts_lookup(id,event_id) VALUES(?,?)",
                            (cur.lastrowid, e["event_id"]))
    return len(events)


def add_entry(con, *args, **kwargs):
    with con:
        return insert_entry(con, *args, **kwargs)


def insert_entry(con, kind, title, body, scope=None, session_id=None, provenance=None,
              confidence="medium", source="manual", event_ids=None, fmt="ja"):
    """Save a local index entry."""
    title = title.replace(chr(0), "\ufffd")
    body = (body or "").replace(chr(0), "\ufffd")
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    if event_ids is not None:
        event_ids = tuple(event_ids)
        for target in event_ids:
            found = con.execute("SELECT session_id FROM events WHERE event_id=?", (target,)).fetchone()
            if not found or (session_id is not None and found[0] != session_id):
                raise ValueError(f"Unknown or mismatched event reference: {target}")
    if session_id is not None and not con.execute(
            "SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone():
        raise ValueError(f"Unknown session: {session_id}")
    cur = con.execute(
        "INSERT INTO index_entries(session_id, kind, title, body, scope, provenance,"
        " confidence, fmt, source, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (session_id, kind, title, body, scope, provenance, confidence, fmt, source,
         time.strftime("%Y-%m-%dT%H:%M:%S")))
    eid = cur.lastrowid
    con.execute("INSERT INTO entries_fts(title, body, entry_id) VALUES(?,?,?)",
                (title, body or "", eid))
    if event_ids:
        con.executemany("INSERT INTO entry_events(entry_id, event_id) VALUES(?,?)",
                        [(eid, x) for x in event_ids])
    return eid
