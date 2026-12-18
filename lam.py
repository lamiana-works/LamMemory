"""LamMemory command line."""
from pathlib import Path
import argparse
import sqlite3
from datetime import date
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lammemory import autoindex as autoindex_mod, ingest, search, store   # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def cmd_sync(a, con):
    failed = 0
    for source in ("claude", "codex"):
        folder = getattr(a, source)
        if folder:
            try:
                failed += ingest.sync(con, source, Path(folder), a.force)
            except OSError as exc:
                failed += 1
                print(exc, file=sys.stderr)
    cmd_status(a, con)
    if failed:
        raise ValueError(f"{failed} sync failure(s). See diagnostics above.")


def cmd_autoindex(a, con):
    n, skipped, total = autoindex_mod.autoindex(con, store, since=a.since, limit=a.limit,
                                                verbose=True, rebuild=a.rebuild)
    print("機械抽出エントリ %d 件を追加（対象 %d / 中身なしで飛ばした %d）" % (n, total, skipped))
    print("※ これは要約ではない。判断が要る要約は reconcile が引き続き穴として出す。")


def cmd_status(a, con):
    st = search.status(con)
    print("")
    print("== LamMemory store ==")
    print("  DB: %s" % con.execute("PRAGMA database_list").fetchone()[2])
    for r in st["sessions"]:
        print("  %-8s セッション %5d / イベント %8d" % (r["source"], r["n"], r["ev"] or 0))
    print("  イベント合計 %d" % st["events"])
    print("  期間 %s 〜 %s" % (st["span"][0], st["span"][1]))
    print("  索引エントリ:")
    for r in st["entries"]:
        print("    %-12s %d" % (r["kind"], r["n"]))
    print("  索引あり（自動含む） %d / 手動メモなし（20イベント超）%d" %
          (st["indexed_sessions"], st["gap"]))


def cmd_recall(a, con):
    res = search.recall(con, a.query, limit=a.limit)
    print("== 索引 ==")
    if not res["entries"]:
        print("  （該当なし）")
    for e in res["entries"]:
        flag = (" [孤児=唯一の生存記録]" if e.get("orphan") else "") + (" [複製%d]" % e["dupes"] if e.get("dupes", 1) > 1 else "")
        print("  #%-4s %-10s %s%s" % (e["entry_id"], e["kind"], e["title"], flag))
        print("        scope=%s 確度=%s %s" % (e["scope"], e["confidence"], e["modified"] or ""))
        print("        %s" % e["snippet"])
    print("")
    print("== 生ログ ==")
    if not res["events"]:
        print("  （該当なし）")
    for e in res["events"]:
        print("  %-19s %-9s %-9s %s" % (e["ts"] or "-", e["source"], e["actor"],
                                        e["project"] or ""))
        print("        %s" % e["snippet"])
        print("        %s  [%s]" % (e["src"], e["event_id"]))


def cmd_search(a, con):
    rows = search.search_events(con, a.query, limit=a.limit, source=a.source,
                               project=a.project)
    if not rows:
        print("（該当なし）")
    for r in rows:
        print("%-19s %-7s %-9s %-22s %s" % (r["ts"] or "-", r["source"], r["actor"],
                                            (r["project"] or "")[:22], r["event_id"]))
        print(f"   {r['src_path']}#L{r['src_line']}")
        print("   " + search._snip(r["body"], a.query, 200))


def cmd_show(a, con):
    con.execute("SAVEPOINT lam_show")
    try:
        _show_snapshot(a, con)
    finally:
        con.execute("RELEASE lam_show")


def _show_snapshot(a, con):
    row = con.execute("SELECT * FROM events WHERE event_id=?", (a.event_id,)).fetchone()
    if not row:
        raise ValueError("見つかりません: %s" % a.event_id)
    if row["source"] == "codex" and row["parent_id"]:
        print("Inherited from Codex thread", row["parent_id"])
    print("session=%s seq=%s ts=%s actor=%s kind=%s" %
          (row["session_id"], row["seq"], row["ts"], row["actor"], row["kind"]))
    print("原文: %s 行 %s%s" % (row["src_path"], row["src_line"],
                              "  (本文は切り詰め済み)" if row["truncated"] else ""))
    print("-" * 70)
    print(row["body"])
    if a.context:
        print("-" * 70)
        for r in con.execute(
                "SELECT event_id, ts, actor, substr(body,1,200) b FROM events"
                " WHERE session_id=? AND seq BETWEEN ? AND ?"
                " AND (source!='codex' OR parent_id IS ?) ORDER BY seq",
                (row["session_id"], row["seq"] - a.context, row["seq"] + a.context, row["parent_id"])):
            print("  %-9s %-19s %s" % (r["actor"], r["ts"] or "-", (r["b"] or "").replace("\n", " ")[:150]))


def cmd_spine(a, con):
    for line in search.spine(con, a.session_id, max_user=a.max_user,
                             max_asst=a.max_asst, limit=a.limit):
        print(line)


def cmd_reconcile(a, con):
    rows = search.reconcile(con, limit=a.limit)
    print("手動メモなしのセッション（新しい順、20イベント超）: %d 件表示" % len(rows))
    for r in rows:
        print("  %-19s %-7s %-24s events=%-6d %s" %
              (r["started_at"] or "-", r["source"], (r["project"] or "")[:24],
               r["n_events"], r["session_id"]))


def cmd_entry(a, con):
    prov = {"by": "cli", "at": a.at, "basis": a.basis}
    eid = store.add_entry(con, kind=a.kind, title=a.title, body=a.body, scope=a.scope,
                          session_id=a.session, provenance=json.dumps(prov, ensure_ascii=False),
                          confidence=a.confidence, source="manual", fmt=a.fmt)
    print("索引エントリ #%d を追加しました" % eid)


def positive(value):
    number = int(value)
    if not 1 <= number <= 1_000_000:
        raise argparse.ArgumentTypeError("Expected 1..1000000")
    return number


def main():
    p = argparse.ArgumentParser(prog="lam")
    p.add_argument("--db", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("sync", help="Index only the specified JSONL folders")
    q.add_argument("--claude", metavar="DIR")
    q.add_argument("--codex", metavar="DIR")
    q.add_argument("--force", action="store_true")
    q.set_defaults(fn=cmd_sync)

    q = sub.add_parser("status")
    q.set_defaults(fn=cmd_status)

    q = sub.add_parser("recall")
    q.add_argument("query")
    q.add_argument("--limit", type=positive, default=8)
    q.set_defaults(fn=cmd_recall)

    q = sub.add_parser("search")
    q.add_argument("query")
    q.add_argument("--source", default=None)
    q.add_argument("--project", default=None)
    q.add_argument("--limit", type=positive, default=20)
    q.set_defaults(fn=cmd_search)

    q = sub.add_parser("show")
    q.add_argument("event_id")
    q.add_argument("--context", type=int, default=0)
    q.set_defaults(fn=cmd_show)

    q = sub.add_parser("autoindex")
    q.add_argument("--since", default=None, help="YYYY-MM-DD 以降のセッションだけ")
    q.add_argument("--rebuild", action="store_true", help="既存の機械抽出を作り直す")
    q.add_argument("--limit", type=positive, default=None)
    q.set_defaults(fn=cmd_autoindex)

    q = sub.add_parser("spine")
    q.add_argument("session_id")
    q.add_argument("--max-user", dest="max_user", type=positive, default=4000)
    q.add_argument("--max-asst", dest="max_asst", type=positive, default=700)
    q.add_argument("--limit", type=positive, default=400)
    q.set_defaults(fn=cmd_spine)

    q = sub.add_parser("reconcile")
    q.add_argument("--limit", type=positive, default=25)
    q.set_defaults(fn=cmd_reconcile)

    q = sub.add_parser("entry")
    q.add_argument("action", choices=["add"])
    q.add_argument("--kind", required=True,
                   choices=["decision", "why", "rejected", "unknown", "observation", "memo"])
    q.add_argument("--title", required=True)
    q.add_argument("--body", default="")
    q.add_argument("--scope", default=None)
    q.add_argument("--session", default=None)
    q.add_argument("--confidence", default="medium",
                   choices=["high", "medium", "low", "bottom"])
    q.add_argument("--at", default=None)
    q.add_argument("--basis", default=None)
    q.add_argument("--fmt", default="ja", choices=["lmx", "ja"],
                   help="lmx=compact / ja=plain text")
    q.set_defaults(fn=cmd_entry)

    a = p.parse_args()
    if a.cmd == "sync" and not (a.claude or a.codex):
        p.error("Specify --claude DIR or --codex DIR")
    if hasattr(a, "query") and not a.query.strip():
        p.error("Empty query")
    if getattr(a, "context", 0) not in range(1_000_001):
        p.error("Expected context 0..1000000")
    try:
        if getattr(a, "since", None):
            date.fromisoformat(a.since)
        if a.cmd == "sync":
            folders = [Path(folder).expanduser() for folder in (a.claude, a.codex) if folder]
            if not any(path.is_dir() for path in folders):
                raise ValueError("No valid input directory")
        readonly = a.cmd not in {"sync", "entry", "autoindex"}
        con = store.connect(a.db, readonly=readonly)
        try:
            a.fn(a, con)
        finally:
            con.close()
    except (ValueError, OSError, sqlite3.Error) as exc:
        p.exit(1, f"lam: {exc}\n")


if __name__ == "__main__":
    main()
