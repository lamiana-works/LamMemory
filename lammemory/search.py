"""LamMemory v1 — 検索と突合。

- 索引（index_entries）を先に引き、次に生イベントを引く。
- 日本語は trigram FTS で拾う。3文字未満の語は FTS が原理的に効かないので LIKE に落ちる。
- 矛盾は自動解決しない。同じ問いに複数の答えが出たら**両方返す**のが仕様。
"""

import json


def _fts_ok(q):
    return len(q.strip()) >= 3


def _fts_q(q):
    """任意の文字列を FTS5 のフレーズ検索として安全に渡す。

    FTS5 は - や AND/OR/NEAR を構文として解釈するので、素の入力を渡すと
    "NO-GO" のような語で構文エラーになる。二重引用符で囲み、内部の " は "" に。
    """
    return '"' + q.replace('"', '""') + '"'


def _snip(text, q, width=160):
    if not text:
        return ""
    t = text.replace("\n", " ")
    low = t.lower()
    i = low.find(q.lower())
    if i < 0:
        return t[:width]
    a = max(0, i - width // 3)
    return ("..." if a else "") + t[a:a + width] + ("..." if a + width < len(t) else "")


def _literal(q):
    if not q.strip():
        raise ValueError("Empty query")
    return "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def search_entries(con, q, limit=20):
    if _fts_ok(q):
        rows = con.execute(
            "SELECT e.* FROM entries_fts f JOIN index_entries e ON e.entry_id=f.entry_id"
            " WHERE entries_fts MATCH ? ORDER BY rank LIMIT ?", (_fts_q(q), limit)).fetchall()
        if rows:
            return rows
    like = _literal(q)
    return con.execute(
        "SELECT * FROM index_entries WHERE title LIKE ? ESCAPE '!' OR body LIKE ? ESCAPE '!' LIMIT ?",
        (like, like, limit)).fetchall()


def search_events(con, q, limit=20, source=None, project=None):
    params = []
    if _fts_ok(q):
        sql = ("SELECT ev.*, s.project, s.source AS ssource FROM events_fts f"
               " JOIN events ev ON ev.event_id=f.event_id"
               " JOIN sessions s ON s.session_id=ev.session_id"
               " WHERE events_fts MATCH ?")
        params.append(_fts_q(q))
    else:
        sql = ("SELECT ev.*, s.project, s.source AS ssource FROM events ev"
               " JOIN sessions s ON s.session_id=ev.session_id"
               " WHERE ev.body LIKE ? ESCAPE '!'")
        params.append(_literal(q))
    sql += " AND (ev.source!='codex' OR ev.parent_id IS NULL)"
    if source:
        sql += " AND ev.source=?"
        params.append(source)
    if project:
        sql += " AND s.project=?"
        params.append(project)
    sql += " AND ev.actor IN ('user','assistant','system') AND ev.kind NOT IN ('tool_use','tool_result') ORDER BY lam_time(ev.ts) DESC, ev.seq DESC LIMIT ?"
    params.append(limit)
    return con.execute(sql, params).fetchall()


def recall(con, q, limit=8):
    """Read notes and events in one snapshot without committing caller changes."""
    con.execute("SAVEPOINT lam_recall")
    try:
        return _recall_snapshot(con, q, limit)
    finally:
        con.execute("RELEASE lam_recall")


def _recall_snapshot(con, q, limit):
    """Preserve IDs, titles and kinds even for verbatim duplicate notes."""
    out = {"query": q, "entries": [], "events": []}
    for r in search_entries(con, q, limit):
        # Preserve opaque, legacy provenance in storage. Project only
        # object fields into the optional display columns.
        try:
            prov = json.loads(r["provenance"] or "{}")
        except (TypeError, ValueError, RecursionError):
            prov = {}
        if not isinstance(prov, dict):
            prov = {}
        item = {
            "entry_id": r["entry_id"], "kind": r["kind"], "title": r["title"],
            "scope": r["scope"] or "?", "confidence": r["confidence"],
            "modified": prov.get("modified"), "file": prov.get("file"),
            "orphan": prov.get("orphan"), "dupes": 1,
            "snippet": _snip(r["body"], q, 220),
        }
        out["entries"].append(item)
    for r in search_events(con, q, limit):
        out["events"].append({
            "event_id": r["event_id"], "ts": r["ts"], "actor": r["actor"],
            "source": r["source"], "project": r["project"],
            "src": "%s#L%s" % (r["src_path"], r["src_line"]),
            "snippet": _snip(r["body"], q, 220),
        })
    return out


def reconcile(con, limit=25):
    """要約されていないセッションを検出する（穴だけ埋めるためのリスト）。

    数えるのは source='manual' のエントリだけ。機械抽出（source='auto'）は
    引用であって要約ではないので、**穴を埋めたことにしない**。
    """
    rows = con.execute(
        "SELECT s.session_id, s.source, s.project, s.started_at, s.n_events, s.path,"
        " (SELECT COUNT(*) FROM index_entries e WHERE e.session_id=s.session_id"
        "  AND e.source='manual') AS n_idx"
        " FROM sessions s WHERE s.source IN ('claude','codex')"
        " AND n_idx=0 AND s.n_events > 20"
        " ORDER BY lam_time(s.started_at) DESC LIMIT ?", (limit,)).fetchall()
    return rows


def status(con):
    out = {}
    out["sessions"] = con.execute(
        "SELECT source, COUNT(*) n, SUM(n_events) ev FROM sessions GROUP BY source").fetchall()
    out["events"] = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    out["entries"] = con.execute(
        "SELECT kind, COUNT(*) n FROM index_entries GROUP BY kind ORDER BY n DESC").fetchall()
    out["indexed_sessions"] = con.execute(
        "SELECT COUNT(DISTINCT e.session_id) FROM index_entries e JOIN sessions s USING(session_id)").fetchone()[0]
    out["gap"] = con.execute(
        "SELECT COUNT(*) FROM sessions s WHERE s.source IN ('claude','codex')"
        " AND s.n_events > 20 AND NOT EXISTS"
        " (SELECT 1 FROM index_entries e WHERE e.session_id=s.session_id"
        "  AND e.source='manual')").fetchone()[0]
    out["auto"] = con.execute(
        "SELECT COUNT(*) FROM index_entries WHERE source='auto'").fetchone()[0]
    out["span"] = con.execute(
        "SELECT (SELECT started_at FROM sessions WHERE lam_time(started_at) IS NOT NULL "
        "ORDER BY lam_time(started_at) LIMIT 1), "
        "(SELECT ended_at FROM sessions WHERE lam_time(ended_at) IS NOT NULL "
        "ORDER BY lam_time(ended_at) DESC LIMIT 1)"
    ).fetchone()
    return out


def spine(con, session_id, max_user=4000, max_asst=700, limit=400):
    """セッションの骨格を返す。ユーザー発言は厚め、応答は頭だけ、ツールは1行。

    Pass B（判断を伴う要約）で読むための圧縮ビュー。原文はいつでも events にある。
    """
    out = []
    rows = con.execute(
        "SELECT seq, ts, actor, kind, body FROM events WHERE session_id=?"
        " AND (source!='codex' OR parent_id IS NULL) AND body<>'' ORDER BY seq LIMIT ?", (session_id, limit)).fetchall()
    for r in rows:
        b = (r["body"] or "").strip()
        if r["kind"] in ("tool_use", "tool_result"):
            head = b.replace(chr(10), " ")[:110]
            out.append("    [%s] %s" % (r["kind"], head))
        elif r["actor"] == "user":
            out.append("USER %s%s%s" % ((r["ts"] or "")[:16], chr(10), b[:max_user]))
        elif r["actor"] == "assistant":
            out.append("ASST %s%s%s" % ((r["ts"] or "")[:16], chr(10), b[:max_asst]))
        else:
            out.append("  (%s) %s" % (r["kind"], b.replace(chr(10), " ")[:80]))
    return out
