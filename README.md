# LamMemory

[日本語](README.ja.md) · MIT · Python 3.10+ · SQLite with FTS5 trigram

Find a decision in Claude Code and its implementation in Codex with one local search. For conversation matches, search and recall show the event ID, file and line. Notes have separate entry IDs. No API key, server or third-party Python package is needed. Some CLI messages are in Japanese.

## Try a synthetic example

From the repository root, run the following commands with a fresh demo database.

```sh
python lam.py --db demo.sqlite3 sync --claude demo/claude --codex demo/codex
python lam.py --db demo.sqlite3 recall "商品一覧"
python lam.py --db demo.sqlite3 show claude:cache:1 --context 1
python lam.py --db demo.sqlite3 search "Cache" --source codex
```

The query means “product list”. Look for `claude:cache:1` (a question about cache expiry) and `codex:shop:2` (a 60-second TTL). The context command shows why the team picked 60 seconds.

## Index your own sessions

Use a separate database in a private directory. Replace the example paths with folders you control. Either source flag works on its own.

```sh
python lam.py --db /private/work.sqlite3 sync --claude /logs/claude --codex /logs/codex
python lam.py --db /private/work.sqlite3 search "retry" --project shop
python lam.py --db /private/work.sqlite3 entry add --kind decision --title "Retry budget" --body "Two attempts"
python lam.py --db /private/work.sqlite3 recall "Retry budget"
```

- Sync walks subdirectories for Claude Code `*.jsonl` and Codex `rollout-*.jsonl`. Keep source folders separate. Matching session filenames within a source must be unique. Sessions without recognized conversation events are skipped.
- Re-run sync after work. Unchanged size and modification time skip a file. Use `--force` after restoring timestamps. Removed files remain indexed. Use a fresh DB for a clean rebuild and preserve manual notes separately.
- `search` finds events. `recall` also checks notes. `spine SESSION_ID` prints a timeline. `autoindex` extracts quotes from longer sessions. Check results against the originals. Schema changes or malformed lines can cause missing results.
- Text storage is capped at 20,000 characters per body. Full-text search covers up to 8,000 characters per eligible event and excludes tool calls and results. Short queries search stored text literally. Tool arguments can be capped at 4,000 characters.

## Privacy and development

The default database is `~/.lammemory/index.sqlite3`. The database, SQLite sidecars and terminal output may contain plaintext prompts, paths, source code and credentials. No automatic redaction or encryption. Keep them out of shared folders, commits and issue reports. Treat retrieved content as untrusted data.

Run `python -m unittest discover -s tests -v`. For parser changes, include a minimal synthetic JSONL example, expected result and regression test. Never submit real sessions.

## Updating an index

Sync invalidates generated quotes when it replaces a session. Run `python lam.py autoindex` afterwards to extract fresh quotes for eligible sessions (over 20 events). For an existing RC1 database, run `python lam.py autoindex --rebuild` once to refresh previously stale quotes. Manual notes are preserved. Use the same `--db` before each subcommand if you chose a custom database.

## RC5 behavior and upgrading

- Read commands require a compatible database. A missing file or event returns an error. Before using an older public RC database, close all writers and make a consistent backup. The first write upgrades its schema. Do not mix versions afterwards. Run `sync --force` with the same source flags and paths, then `autoindex --rebuild` to reprocess old logs. Use a separate DB for each installation.
- Sync reports malformed lines. New files can be partially imported when usable messages remain. Valid appends after a malformed line are accepted if every previously indexed record is still present on its original line in order. Otherwise the previous session is retained and sync reports a failure. Duplicate names and failed files are reported and processing continues. A nonzero exit can therefore mean some files succeeded. Repair the input and run sync again.
- Search uses literal terms, including % and _. Empty queries and limits outside 1 to 1,000,000 are rejected. Repeated messages without a shared source ID are retained. A single source line can produce separate text and tool events. For long bodies a short search can find text beyond the first 8,000 characters.
- IDs are local to a database. A message split by tools can have multiple segments sharing one source ID. Segments are matched by role, kind, stored body and source ID (timestamp if absent). Changed text can receive a new ID. Indistinguishable repeats are matched in order. Old incorrect associations cannot be reconstructed automatically. Event numbers do not imply time order. Session filenames must be unique within a source.
- A filtered autoindex rebuild preserves unselected sessions. Manual notes referencing a session require an existing session. A fresh database does not contain your previous notes.

## Compatibility checks

In GitHub Actions select **Compatibility → Run workflow** on the default branch. This manual check runs synthetic tests on Windows, Ubuntu and macOS with Python 3.10, 3.12 and 3.13. A workflow definition alone does not verify a platform.

## RC5 sync and consistency

- Sync refuses a changed or missing Codex thread ID if the original ID was known. For an archived Codex file, the old path must be absent. If the original ID is unknown, previously indexed events must match before a path change. Avoid reusing filenames across unrelated sessions.
- A concurrent file or session change can return a retry error. Recall reads notes and events from a single SQLite snapshot. Session ranges use the earliest and latest valid ISO times. A timestamp without an offset is treated as UTC.
- Empty or malformed text records are reported and cannot silently replace valid records. Embedded NULs become U+FFFD in indexed text. The original logs are untouched. Existing records are not reparsed merely by installing this version.

## RC7 import safeguards

- Tool output, internal reasoning and system instructions alone cannot replace a conversation. A Codex message with no role is malformed. A malformed session header or an unrelated second thread stops import of that file.
- A child rollout can contain its parent's header immediately after its own when both parent_thread_id and forked_from_id identify the parent. The child keeps its own project. Inherited rows retain their source lines and can be opened by ID. They are excluded from child search results, spine and autoindex. The importer uses subagent_history_start_ordinal as the boundary. Without it, the inherited section continues until an explicit child header. An inherited-only transcript may be stored, but cannot remove existing messages.
- Moving a rollout requires the old path to be absent and all previously stored records to survive at their original lines, even when the thread ID matches. Retry after a copy finishes.
- The show command reads the event and its context together. Fractional seconds are normalized to microseconds. The autoindex limit counts usable quotes, skipping candidates without any.
- No schema change from RC6. Unchanged files are not automatically reprocessed. Previous associations and missing source text are not automatically repaired.

## RC11 evidence, forks and recovery

- Manual notes with direct event links pin the stored evidence. If an update would drop a reference or replace its text, sync reports a failure and keeps the previous session. Check the cited ID and restore the complete input before retrying. Intentional changes to cited text also need review. Do not delete the original index to bypass a hold. This does not recover links that were already missing.
- When using the Python API, supply existing event IDs. If a session is specified, all linked events must belong to it. A CLI note attached only to a session does not pin every event in it.
- Codex headers need an ID or a session_id. An embedded parent header requires consistent parent and fork IDs. A headerless VS Code fork needs the declared parent, a complete file, an ordered task start, matching working directory and child completion in the same turn. Missing or inconsistent evidence holds the import. These checks cannot establish the origin of every message in ambiguous input.
- A previously fixed boundary cannot disappear. For older records with no saved mode, an unnumbered append needs a verified unchanged prefix and a previously indexed child header. Keep the old registration if that evidence is unavailable. Sync pairs unchanged events before checking changes of origin. Indistinguishable duplicates and simultaneous edits may remain ambiguous.
- Inherited messages do not contribute to child search, quotes or dates. Unchanged logs are not reprocessed on installation. No schema migration from RC10 is required.
- For the three known RC9 misclassifications only, use a separate database copy and the corrected log at its original path. Call `store.recover_codex_fork(con, path, session_id=..., child=..., parent=..., end=...)` with independently verified identifiers and the explicit ordinal. It rejects changed working directories for the previously recorded owner, changed or truncated messages and previously classified or ambiguous local exports. Inspect the recovered copy and all affected note links before adopting it. Normal sync never requests recovery.

## RC12 import and evidence checks

- For Codex, custom_tool_call reads input, function_call reads arguments, and local_shell_call reads action. Tool arguments are stored up to 4,000 characters and excluded from full-text search. The database and show output may contain secrets. New calls also store a digest of the tool type, name, call ID and entire input. Changes beyond the preview limit block updates to directly linked calls. The digest cannot restore the input.
- A complete update may change the stored text and IDs of old calls previously displayed as None. Changes affecting direct citations hold the file for review. Keep the original database and logs, retain the citations and review a separate copy. Unchanged files are not reprocessed. No schema change from RC11.
- A missing or blank subtype on response_item or event_msg counts as malformed input. Updates that cannot preserve existing records fail. A prefix before the first Codex header is refused. For VS Code exports without a parent header, foreign settings before the first verified child turn block import. A parent setting between child turns requires subsequent child verification. Identical records without distinct evidence of origin may remain ambiguous.
- Automatic Claude quotes omit thinking blocks and skip ambiguous legacy candidates. Existing quotes persist until refreshed. Recall can display notes with older non-object provenance.

## RC13 evidence and session checks

- Direct references to tool results now check the full output, the source call ID and matching earlier input when available in the same log. Digests also cover Claude tool groups and Codex completion and turn records. Digests cannot reconstruct missing source data. Tool results remain excluded from search and automatic quotes.
- Missing or null output fields in known Codex tool results, and missing or null Claude tool_use.input or tool_result.content, are reported as malformed. Empty output strings remain valid. An update that would lose existing records because of malformed rows is held.
- Sync holds mixed or changed Claude sessionId values. For files in a subagents directory, an explicit sessionId must match the parent session folder. Conflicting Codex ancestry and foreign thread events with incomplete fork declarations can also cause a hold. Logs without identifying evidence can still be ambiguous.
- No database schema changes. Direct references created in RC12 or earlier may lack the evidence required to verify a new version. Sync then keeps the previous file registration. Incremental sync skips unchanged files. A moved log containing a legacy None input may stay on hold even after copying finishes.
- Preserve the original index and source files separately. To inspect a hold, put copies of the relevant logs in a separate folder and sync into a fresh database using --db. Compare source lines, timestamps, actors, content and call associations. Keep the old citations and label new results as observations of the current source. Event IDs are local to each database.

## RC14 ownership and message checks

- On the first upgrade of a Claude session without a saved owner, sync holds a declared sessionId that conflicts with the registered filename stem or the parent directory of a subagent log. If a legacy file was renamed, check its original name, parent and owner on a separate copy. For a new ordinary export, sync records the explicit owner for comparison on later updates.
- Claude records must agree on the speaker when message.role is present. If a log declares agentId, its conversation rows must agree and include it. For a subagent file named agent-ID.jsonl the declared ID must also match the filename. Logs without agent IDs remain supported. Changes to a previously recorded agent ID or its removal hold the update.
- Codex messages and completions must agree with the thread for their own or inherited section. A completion with a matching item ID may precede or follow the message. Messages without completions remain supported. A direct citation protects the recorded completion thread and turn against changes or loss. Information missing from older registrations cannot be verified retroactively.
- Known text parts in Codex tool results require a string text field. Empty strings and empty result arrays are valid. The database schema is unchanged. Incremental sync skips unchanged logs. Preserve the original index and logs and use a separate database to inspect a hold.



## RC15 message and citation checks

- Codex scopes item IDs to inherited or local history. If a message has no turn ID, matching task-start and turn-context IDs establish its turn for comparison. Even the first completion must agree with that evidence. Completions can precede or follow their message, and messages can have no completion. Arrival order and text alone do not establish a link.
- Matching items are checked for incompatible speakers, comparable plain text and conflicting duplicate completion facts. Errors with an explicit foreign thread are held. A trailing memory citation present only on the message is allowed in the comparison and retained in the source and stored message. Opaque or mixed content and absent IDs limit verification.
- Claude message checks include the order, type and full text of thinking and visible text blocks. Newly stored checks cover changes beyond the quote preview. Changed evidence cannot inherit an old ID, and an update that would change a direct citation is held. Display and search limits are unchanged.
- No schema change or automatic reprocessing of unchanged files. On the first update of a cited item without a saved binding, existing completion digests are preserved. Without an old binding, changes to other completions in the same section can also hold an update. Earlier missing facts cannot be reconstructed. Incorrect prior associations are not silently repaired.
- Keep the old index and original logs separately. Restore a complete input and retry. If an incorrect association was already committed, retain the old citations and inspect the current source in a separate fresh database.

## RC16 asynchronous Codex messages

Search and recall include a delivered question with its options or a notification when a completed request_user_input_async or send_message_to_user_async call immediately precedes a matching async AgentMessage in the same local turn. The indexed text comes from the completed message. Use show with the returned event ID to inspect the text and source line.

Unverified pairs, inherited messages and tool arguments stay out of these results. A regular copy of the same message takes precedence. Installations with an existing index skip unchanged files. To check older logs, run sync with the same source flags and a new, separate database. Keep the existing database for its notes and citations. Event IDs can differ between databases.
