# LamMemory user guide

[Home](../README.md) · [日本語](USAGE.ja.md) · [Compatibility and upgrades](COMPATIBILITY.md)

## Start with the demo

Use the [README walkthrough](../README.md) first. The examples below run from the folder containing `lam.py` in PowerShell on Windows or a terminal on Linux. Keep the `lammemory/` folder beside the script. Use the same Python interpreter for every command.

~~~sh
python lam.py --db demo.sqlite3 status
python lam.py --db demo.sqlite3 search "Cache" --source codex --project shop --limit 5
python lam.py --db demo.sqlite3 show codex:shop:2 --context 1
python lam.py --db demo.sqlite3 spine codex:shop
~~~

- `status` prints the database path, imported sessions, event counts and date range. The fresh sample contains four events across two sessions, including a metadata record. Only three are conversation messages.
- `search` returns matching events, newest first. The source and project filters apply to this search. Omit the filters if the project name is unknown.
- `show` takes an event ID such as `codex:shop:2`. It displays stored text, the original path and line, and nearby event previews. Compare the source file when exact wording matters. IDs belong to one database.
- `spine` takes a **session** ID, here `codex:shop`. Find the session ID on the first line of `show`. A timeline can omit material and shorten text.

## Save a decision

Run the following once in the demo. Each `entry add` creates a new note. The example attaches a note to an existing session.

~~~sh
python lam.py --db demo.sqlite3 entry add --kind decision --title "Cache TTL" --body "60 seconds" --session claude:cache
python lam.py --db demo.sqlite3 recall "Cache TTL"
~~~

The note appears under `索引` (index). `生ログ` lists conversation matches separately. A note ID such as `#1` cannot be passed to `show`. Other note kinds are `why`, `rejected`, `observation`, `unknown` and `memo`.

For sessions with more than 20 events, `autoindex` can extract quotes. It does not summarize discussions. Zero generated quotes is expected for the demo. `reconcile` lists longer sessions without a manual note. Run `python lam.py --help` or `python lam.py entry --help` for options.

## Import only the folders you intend to search

The following example reads **both entire directory trees**. Check that the paths exist on your machine. To limit scope, pass one flag or replace the paths with dedicated folders of your own. Quote paths containing spaces. Keep the database and its sidecar files in a private, unsynced location outside the project.

~~~sh
python lam.py --db ~/.lammemory/work.sqlite3 sync --claude ~/.claude/projects --codex ~/.codex/sessions
python lam.py --db ~/.lammemory/work.sqlite3 search "Cache" --limit 10
~~~

Claude Code files match `*.jsonl` and Codex files match `rollout-*.jsonl`. Keep the two trees separate. Session filenames must be unique within a source. If unrelated files share a name, use separate databases. The importer reads the source files without editing them. Shell history can retain queries and note text.

## Refresh and recover

1. Run the same `sync` again after a session. It skips files with unchanged size and modification time. A nonzero exit can accompany a partial import. Read warnings and check `status`.
2. Updated sessions lose stale generated quotes. Re-run `autoindex` with the same database if you use those quotes. Preserve manual notes separately before a rebuild. A new database starts empty.
3. If an update is held, preserve the old database and logs. Wait for a writer or file copy to finish. Check malformed lines and repeated filenames. Compare a fresh index in a different location before considering `--force`. See the [upgrade notes](COMPATIBILITY.md) for older releases.

## If a search misses a message

- Check the database path in `status`, run `sync` with the correct source flags and try a distinctive literal phrase without filters. A result reports what a participant said. Verify implementation claims against code or tests.
- At three or more characters, conversation search uses a trigram index over up to the first 8,000 characters of an eligible event. Shorter terms scan stored text and can be slower. The stored body is limited to 20,000 characters. Tool arguments can be limited to 4,000. Tool calls and results are excluded from normal search. Check the original file for omitted text.
- If SQLite reports a missing FTS5 module or trigram tokenizer, run this in-memory check. It should print the SQLite version and finish without an error. If it fails, use a Python build with both features.

~~~sh
python -c "import sqlite3; print(sqlite3.sqlite_version); sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE probe USING fts5(body, tokenize=trigram)')"
~~~

For a reproducible issue, use [fictional records only](../CONTRIBUTING.md). Keep real logs and search output private.
