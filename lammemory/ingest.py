"""Explicit, incremental JSONL import."""
import sqlite3
import sys

from . import normalize, store


def sync(con, source, folder, force=False):
    folder = folder.expanduser().resolve(strict=True)
    if not folder.is_dir():
        raise NotADirectoryError(folder)
    parse, pattern = {
        "claude": (normalize.parse_claude, "*.jsonl"),
        "codex": (normalize.parse_codex, "rollout-*.jsonl"),
    }[source]
    updated = skipped = ignored = failed = 0
    for path in sorted(folder.rglob(pattern)):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(folder):
            continue
        try:
            stat = path.stat()
            old = con.execute("SELECT * FROM sessions WHERE path=?", (str(path),)).fetchone()
            if (not force and old and old["source"] == source
                    and old["src_size"] == stat.st_size and old["src_mtime"] == stat.st_mtime):
                skipped += 1
                continue
            meta, events = parse(str(path))
            meta["checked_stat"] = (stat.st_size, stat.st_mtime_ns)
            meta["expected_revision"] = old["revision"] if old else None
            errors = meta.get("malformed", [])
            if errors:
                print(f"Skipped {len(errors)} malformed record(s) in {path}, lines {errors[:20]}")
            after = path.stat()
            if (stat.st_size, stat.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("File changed during read. Retry sync")
            if not meta.get("history_only") and not normalize.has_dialogue(events):
                # A moved rollout may have a known session ID at a different path.
                if old or con.execute("SELECT 1 FROM sessions WHERE session_id=?",
                                      (meta["session_id"],)).fetchone():
                    raise ValueError("No usable messages. Previous session retained")
                print("Skipped (no conversation):", path)
                ignored += 1
                if errors:
                    failed += 1
                continue
            store.replace_session(con, meta, events)
            if errors:
                print("Partial import of valid records only:", path)
            updated += 1
        except (ValueError, OSError, sqlite3.Error) as exc:
            failed += 1
            print(f"Sync failed for {path}: {exc}", file=sys.stderr)
    print(f"{source}: updated={updated} unchanged={skipped} ignored={ignored} failed={failed}")
    return failed
