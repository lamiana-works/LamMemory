# LamMemory

[日本語](README.ja.md) · [Download RC16](https://github.com/lamiana-works/LamMemory/releases/download/v0.1.0-rc16/LamMemory-0.1.0-rc16-533c1e6.zip) · [Release notes](https://github.com/lamiana-works/LamMemory/releases/tag/v0.1.0-rc16) · [MIT](LICENSE)

**Search Claude Code and Codex conversations together on your own computer.** Find the discussion behind a change, open the surrounding messages and follow the file and line number back to the original log.

LamMemory is a Python command-line tool. It reads the JSONL folders you select and builds a local SQLite index. It needs no model, API key, server or third-party Python package. Some CLI messages are in Japanese.

## Try the included conversation

Imagine finding a 60-second cache setting in a project. Where did it come from? The included example spans two sessions and uses only fictional data.

1. [Download the ZIP](https://github.com/lamiana-works/LamMemory/releases/download/v0.1.0-rc16/LamMemory-0.1.0-rc16-533c1e6.zip), extract it and open a terminal in the folder containing `lam.py`.
2. Use Python 3.10 or newer with SQLite FTS5 trigram support. If needed, replace `python` with `py -3` on Windows or `python3` on Linux.
3. Use a fresh `demo.sqlite3` and run these commands in order.

~~~sh
python lam.py --db demo.sqlite3 sync --claude demo/claude --codex demo/codex
python lam.py --db demo.sqlite3 recall "商品一覧"
python lam.py --db demo.sqlite3 show claude:cache:1 --context 1
python lam.py --db demo.sqlite3 search "Cache" --source codex
~~~

The query means “product list”. On a fresh index, `recall` finds two messages. The notes section is empty because the demo has no saved notes.

| Event | What the example shows |
| --- | --- |
| [`codex:shop:2`](demo/codex/rollout-shop.jsonl#L2) | Codex reports setting the TTL to 60 seconds and passing a cache test. |
| [`claude:cache:1`](demo/claude/cache.jsonl#L1) | The user asks when the product list cache should expire. |

The `show` command reveals the [next reply](demo/claude/cache.jsonl#L2). The reason for expiring the cache is to reflect price changes. The conversation gives no reason for choosing exactly 60 seconds. The final command limits the search to Codex.

## Search your own sessions

**Keep the database private.** The database, its SQLite sidecar files and terminal output can contain plaintext messages, paths, source code and credentials. There is no automatic redaction or encryption. Keep them outside repositories and shared or synced folders.

This example recursively indexes one Codex folder. Check the path and scope first. You can supply a smaller folder, use `--claude ~/.claude/projects` instead, or pass both flags. The CLI expands a leading `~` in these paths.

~~~sh
python lam.py --db ~/.lammemory/work.sqlite3 sync --codex ~/.codex/sessions
python lam.py --db ~/.lammemory/work.sqlite3 status
python lam.py --db ~/.lammemory/work.sqlite3 recall "Cache"
~~~

Repeat `sync` after new conversations. Use the same `--db` **before** each command. Without it the default is `~/.lammemory/index.sqlite3`. Removing a source file leaves the existing indexed copy in place.

[Read the user guide](docs/USAGE.md) for Windows and Linux examples, notes, timelines, troubleshooting and safe updates.

## RC16 status and limits

[**v0.1.0-rc16**](https://github.com/lamiana-works/LamMemory/releases/tag/v0.1.0-rc16) is a prerelease. The [compatibility run](https://github.com/lamiana-works/LamMemory/actions/runs/50376732858) passed 118 tests on each of Windows and Ubuntu with Python 3.10, 3.12 and 3.13. The macOS jobs were cancelled before testing. macOS remains unverified.

- Search matches text, including Japanese substrings. It skips tool calls, tool results and inherited Codex messages. Long messages have [storage and search limits](docs/USAGE.md).
- `recall` searches notes and conversation text. `autoindex` extracts quotes. Check dates and original messages before treating a decision as current.
- The CLI runs when you invoke it. It does not watch folders, resume a chat, send history to another assistant or perform semantic search.
- RC16 includes certain delivered asynchronous Codex questions and notifications. [Import rules and upgrade history](docs/COMPATIBILITY.md) explain how matching and older indexes work.

## Help and contributions

[Report a bug](https://github.com/lamiana-works/LamMemory/issues/new?template=bug_report.yml) with invented records only. [Report security issues privately](SECURITY.md). See [Contributing](CONTRIBUTING.md) to run tests or propose a change. English and Japanese are welcome.
