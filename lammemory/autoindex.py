"""LamMemory — 機械抽出による索引の下地（Pass A）。

**これは要約ではない。** セッションから引用を機械的に抜くだけで、意味の判断はしない。
目的は「索引ゼロで存在すら見えないセッション」を、最初の発言と最後の応答で引ける状態に
すること。confidence は常に `low`、source は `auto` で立てる。

判断を伴う要約（決定 / WHY / 却下）は AI が読んで書く別の工程（Pass B）で、
そちらは source='manual' になる。`reconcile()` は source='manual' の有無だけを見るので、
Pass A のエントリが穴を隠すことはない。
"""

import json

# 索引の役に立たない自動挿入テキスト（本人の発言ではない）
NOISE_HEADS = (
    "<task-notification>", "<system-reminder>", "<local-command", "<command-name>",
    "Caveat: The messages below", "<permissions instructions>", "## Memory",
    "The following is the Codex agent history", "<recommended_plugins>",
    "# AGENTS.md instructions", "<INSTRUCTIONS>", "<env>", "<user-memory",
    "You are Codex", "<available_tools>", "<plugins>",
    '{"risk_level"', '{"outcome"', "{\"risk_level\"",   # guardian サブエージェントの判定JSON
)

# 発言の前後に貼り付く囲みタグ。中身を捨てて、残りを本文として扱う
WRAP_TAGS = (
    "ide_opened_file", "ide_selection", "system-reminder", "recommended_plugins",
    "local-command-stdout", "local-command-stderr", "env", "INSTRUCTIONS",
)

MAX_QUOTE = 700


def _strip_wrappers(t):
    """<tag>...</tag> の囲みを落として、本人が書いた部分だけ残す。"""
    for tag in WRAP_TAGS:
        open_t, close_t = "<" + tag, "</" + tag + ">"
        guard = 0
        while open_t in t and close_t in t and guard < 8:
            a = t.index(open_t)
            b = t.find(close_t, a)
            if b < 0:
                break
            b += len(close_t)
            t = (t[:a] + " " + t[b:]).strip()
            guard += 1
    return t


def _clean(text):
    if not text:
        return None
    t = _strip_wrappers(text.strip())
    for h in NOISE_HEADS:
        if t.startswith(h):
            return None
    if len(t) < 2:
        return None
    return t


def _visible_text(row):
    if row["source"] != "claude":
        return row["body"]
    data = json.loads(row["meta"] or "{}")
    if "visible_quote" in data:
        return data["visible_quote"]
    # Old groups have no reliable block boundaries. Do not guess.
    return None if "[thinking] " in row["body"] else row["body"]


def _first_user(con, sid):
    for r in con.execute(
            "SELECT body,source,meta FROM events WHERE session_id=? AND (source!='codex' OR parent_id IS NULL)"
            " AND actor='user' AND kind='message'"
            " AND body<>'' ORDER BY seq LIMIT 12", (sid,)):
        t = _clean(_visible_text(r))
        if t:
            return t
    return None


def _last_assistant(con, sid):
    for r in con.execute(
            "SELECT body,source,meta FROM events WHERE session_id=? AND (source!='codex' OR parent_id IS NULL)"
            " AND actor='assistant'"
            " AND kind='message' AND body<>'' ORDER BY seq DESC LIMIT 12", (sid,)):
        t = _clean(_visible_text(r))
        if t:
            return t
    return None


def _errors(con, sid):
    rows = con.execute(
        "SELECT body,source,meta FROM events WHERE session_id=? AND (source!='codex' OR parent_id IS NULL)"
        " AND kind='task_complete' AND body<>''"
        " LIMIT 3", (sid,)).fetchall()
    return [r["body"][:200] for r in rows]


def build_entry(con, row):
    """1セッション分の機械抽出エントリを組む。中身が無ければ None。"""
    sid = row["session_id"]
    first = _first_user(con, sid)
    last = _last_assistant(con, sid)
    if not first and not last:
        return None
    title = (first or last).replace("\n", " ")[:120]
    parts = ["A %s sc=%s cf=low src=auto" % ((row["started_at"] or "?")[:10],
                                             row["project"] or "?")]
    parts.append("sess: %s events=%d" % (sid, row["n_events"]))
    if first:
        parts.append("first-user: " + first[:MAX_QUOTE].replace("\n", " / "))
    if last:
        parts.append("last-asst: " + last[:MAX_QUOTE].replace("\n", " / "))
    for e in _errors(con, sid):
        parts.append("err: " + e.replace("\n", " "))
    parts.append("note: 機械抽出。要約ではない。判断が要るなら原文を読むこと")
    return title, "\n".join(parts)


def autoindex(con, store, since=None, limit=None, verbose=False, rebuild=False):
    """Validate selected session revisions under the write lock before replacing."""
    sql = "SELECT s.* FROM sessions s WHERE s.source IN ('claude','codex') AND s.n_events>20"
    if not rebuild:
        sql += (" AND NOT EXISTS (SELECT 1 FROM index_entries e "
                "WHERE e.session_id=s.session_id AND e.source='auto')")
    params = []
    if since:
        sql += " AND lam_time(s.started_at) >= lam_time(?)"
        params.append(since)
    sql += " ORDER BY lam_time(s.started_at) DESC, s.session_id"
    for attempt in range(3):
        # Count usable quotes, not attempted candidates. Validate the entire
        # scanned prefix (including skipped rows) once we have the write lock.
        batch = []
        usable = 0
        for row in con.execute(sql, params):
            built = build_entry(con, row)
            batch.append((row, built))
            if built:
                usable += 1
                if limit is not None and usable >= limit:
                    break
        rows = [row for row, _ in batch]
        with con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute(sql + " LIMIT ?", [*params, len(rows)]).fetchall() != rows:
                continue
            n = 0
            for row, built in batch:
                if rebuild:
                    store.clear_auto_entries(con, row["session_id"])
                if not built:
                    continue
                title, body = built
                store.insert_entry(
                    con, kind="memo", title=title, body=body,
                    scope=(row["project"] or "?"), session_id=row["session_id"],
                    provenance=json.dumps({"by": "autoindex", "src": row["path"],
                                           "started_at": row["started_at"],
                                           "n_events": row["n_events"],
                                           "note": "機械抽出であって要約ではない"},
                                          ensure_ascii=False),
                    confidence="low", source="auto", fmt="lmx")
                n += 1
            return n, len(rows) - n, len(rows)
    raise ValueError("Sessions changed during indexing. Retry after sync completes.")
