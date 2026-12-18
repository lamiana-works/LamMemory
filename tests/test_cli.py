import json
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        shutil.copytree(ROOT / "demo", self.base / "demo")

    def cli(self, *args, fail=False):
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "lam.py"), "--db", "test.db", *args],
            cwd=self.base, capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode != 0, fail, proc.stderr)
        return proc.stdout

    def sync(self):
        return self.cli("sync", "--claude", "demo/claude", "--codex", "demo/codex")

    def test_explicit_only(self):
        self.cli("sync", fail=True)
        self.assertFalse((self.base / "test.db").exists())

    def test_sources(self):
        self.sync()
        out = self.cli("recall", "商品一覧")
        self.assertIn("codex:shop:2", out)
        self.assertIn("claude:cache:1", out)
        self.assertIn("60秒", self.cli("show", "claude:cache:1", "--context", "1"))
        self.assertIn("TTL", self.cli("search", "一覧", "--source", "codex"))
        self.assertNotIn("TTL", self.cli("search", "商品一覧", "--source", "claude"))

    def test_incremental(self):
        path = self.base / "demo/claude/cache.jsonl"
        raw = path.read_bytes()
        self.sync()
        self.assertEqual(self.sync().count("unchanged=1"), 2)
        self.assertEqual(path.read_bytes(), raw)
        path.write_bytes(raw.replace(b"60", b"90"))
        self.sync()
        self.assertIn("90秒", self.cli("search", "90秒"))
        self.assertNotIn("60秒", self.cli("search", "60秒", "--source", "claude"))

    def test_duplicate(self):
        self.sync()
        nested = self.base / "demo/claude/sub"
        nested.mkdir()
        shutil.copy(nested.parent / "cache.jsonl", nested)
        self.cli("sync", "--claude", "demo/claude", fail=True)
        self.assertIn("cache:1", self.cli("recall", "商品一覧"))

    def test_notes(self):
        self.sync()
        self.cli("entry", "add", "--kind", "decision", "--title", "有効期限", "--body", "TTL 60")
        self.assertIn("TTL 60", self.cli("recall", "有効期限"))
        for cmd in [("autoindex",), ("spine", "codex:shop"), ("reconcile",)]:
            self.cli(*cmd)

    def test_refresh_quotes_without_losing_manual_note(self):
        path = self.base / "demo/claude/cache.jsonl"

        def update(keyword):
            rows = [json.dumps({"type": role, "message": {"content": keyword}})
                    for role in ["user", "assistant"] * 12]
            path.write_text("\n".join(rows), encoding="utf-8")
            self.sync()

        update("original-example")
        self.cli("autoindex")
        self.assertIn("original-example", self.cli("recall", "original-example"))
        self.cli("entry", "add", "--kind", "decision", "--session", "claude:cache",
                 "--title", "manual-note", "--body", "keep-this")
        update("replacement-example")
        self.assertNotIn("original-example", self.cli("recall", "original-example"))
        self.cli("autoindex")
        self.assertIn("keep-this", self.cli("recall", "manual-note"))
        self.cli("autoindex", "--rebuild")
        self.assertIn("keep-this", self.cli("recall", "manual-note"))
        db = sqlite3.connect(self.base / "test.db")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT count(*) FROM entries_fts").fetchone()[0], 2)
        self.assertIn("replacement-example", db.execute(
            "SELECT body FROM index_entries WHERE source='auto'").fetchone()[0])

    def test_mixed_json_lines(self):
        for path in (self.base / "demo").rglob("*.jsonl"):
            data = path.read_bytes()
            prefix = b""
            if path.name.startswith("rollout-"):
                header, data = data.split(b"\n", 1)
                prefix = header + b"\n"
            path.write_bytes(prefix + b'null\n[]\n42\n"str"\n{broken\n'
                             b'{"type":"user","message":123}\n'
                             b'{"type":"response_item","payload":{"type":"message","content":4}}\n'
                             + data)
        self.assertEqual(self.sync().count("Skipped 7 malformed record(s)"), 2)
        out = self.cli("recall", "商品一覧")
        self.assertIn("cache.jsonl#L8", out)
        self.assertIn("rollout-shop.jsonl#L9", out)
        self.assertEqual(self.sync().count("unchanged=1"), 2)

    def test_read_commands_and_validation(self):
        self.cli("status", fail=True)
        self.cli("sync", "--claude", "missing", fail=True)
        self.assertFalse((self.base / "test.db").exists())
        self.sync()
        self.cli("show", "missing", fail=True)
        self.cli("recall", "  ", fail=True)
        for value in ("-1", "0"):
            self.cli("search", "demo", "--limit", value, fail=True)
        self.assertIn("cache.jsonl#L1", self.cli("search", "商品一覧"))

    def test_malformed_unicode_isolated(self):
        bad = {"type": "event_msg", "payload": {"type": "user_message", "message": chr(0xd800)}}
        (self.base / "demo/codex/rollout-bad.jsonl").write_text(json.dumps(bad), encoding="utf8")
        out = self.cli("sync", "--codex", "demo/codex", fail=True)
        self.assertIn("lines [1]", out)
        self.assertIn("TTL", self.cli("recall", "商品一覧"))
