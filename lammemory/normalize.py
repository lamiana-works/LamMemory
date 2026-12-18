"""Normalize Claude Code and Codex JSONL files."""

from datetime import datetime, timezone
import hashlib
import io
import json
import os
import re

MAX_BODY = 20000

# Claude 側の、索引にとってノイズな管理行（本文は持たず meta だけ残す）
CLAUDE_NOISE = set([
    "ai-title", "bridge-session", "atis-latch", "queue-operation", "last-prompt",
    "file-history-snapshot", "attachment", "system",
])


_FRACTION = re.compile(r"(\d{2}:\d{2}:\d{2})[.,]([0-9]+)")


def time_key(value):
    """Comparable UTC microseconds. Missing offsets are interpreted as UTC."""
    if not isinstance(value, str) or not value:
        return None
    try:
        # Python 3.10 accepts only 3 or 6 fractional digits. Match newer
        # versions by truncating excess precision rather than rounding.
        stamp = value.removesuffix("Z")
        if "." in stamp or "," in stamp:
            stamp = _FRACTION.sub(lambda m: m[1] + "." + m[2][:6].ljust(6, "0"), stamp, count=1)
        dt = datetime.fromisoformat(stamp)
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        span = dt - datetime(1970, 1, 1)
        return (span.days * 86400 + span.seconds) * 1000000 + span.microseconds
    except (OverflowError, ValueError):
        return None


def _sha1(s):
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()


def _clip(text):
    if text is None:
        return "", 0
    if len(text) <= MAX_BODY:
        return text, 0
    return text[:MAX_BODY], 1


def _digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf8")).hexdigest()


def _valid_claude_block(block):
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    if not isinstance(kind, str) or not kind.strip():
        return False
    if kind == "text":
        return isinstance(block.get("text"), str) and bool(block["text"].strip())
    if kind == "tool_use":
        return isinstance(block.get("input"), dict)
    if kind == "tool_result":
        value = block.get("content")
        # Empty text and empty arrays are legitimate completed outputs.
        return isinstance(value, str) or (isinstance(value, list) and all(
            isinstance(part, dict) and isinstance(part.get("type"), str)
            and part["type"].strip()
            and (part["type"] != "text" or isinstance(part.get("text"), str))
            for part in value))
    return True


def _valid_record(row):
    """Check fields used as text or SQLite values before indexing."""
    if (not isinstance(row, dict) or not isinstance(row.get("type"), str)
            or not row["type"].strip()):
        return False
    fields = ("timestamp", "cwd", "uuid", "parentUuid", "summary")
    if any(row.get(k) is not None and not isinstance(row[k], str) for k in fields):
        return False
    if row["type"] in ("user", "assistant"):
        msg = row.get("message")
        if not isinstance(msg, dict):
            return False
        content = msg.get("content")
        if isinstance(content, str):
            return bool(content.strip())
        if not isinstance(content, list) or not content:
            return False
        return all(_valid_claude_block(b) for b in content)
    if row["type"] in ("session_meta", "response_item", "event_msg", "turn_context"):
        payload = row.get("payload")
        if not isinstance(payload, dict):
            return False
        fields = ("type", "id", "session_id", "parent_thread_id", "cwd", "role")
        if any(payload.get(k) is not None and not isinstance(payload[k], str) for k in fields):
            return False
        # An absent discriminant is damaged input. Keep unknown non-empty
        # variants as metadata so new formats do not block an entire log.
        if row["type"] in ("response_item", "event_msg") and not (payload.get("type") or "").strip():
            return False
        if row["type"] == "session_meta":
            fork = payload.get("forked_from_id")
            if fork is not None and not isinstance(fork, str):
                return False
            ordinal = payload.get("subagent_history_start_ordinal")
            if ordinal is not None and (type(ordinal) is not int or ordinal < 0):
                return False
        if row["type"] == "response_item" and payload.get("type") in (
                "function_call_output", "local_shell_call_output", "custom_tool_call_output"):
            output = payload.get("output")
            # Structured results may also contain non-text parts or opaque data.
            parts = output if isinstance(output, list) else [output]
            if any(isinstance(p, dict) and p.get("type") in ("input_text", "output_text", "text")
                   and not isinstance(p.get("text"), str) for p in parts):
                return False
            return isinstance(output, (str, list, dict))
        if payload.get("type") == "message":
            if row["type"] == "response_item" and not (payload.get("role") or "").strip():
                return False
            blocks = payload.get("content")
            if not isinstance(blocks, list) or not blocks:
                return False
            for block in blocks:
                if not isinstance(block, dict):
                    return False
                if "text" in block or block.get("type") in ("input_text", "output_text", "text"):
                    if not isinstance(block.get("text"), str) or not block["text"].strip():
                        return False
                elif not isinstance(block.get("type"), str) or not block["type"].strip():
                    return False
            return True
        # response_item.agent_message is an inter-agent envelope, not
        # event_msg.agent_message. Preserve its original metadata and line.
        if row["type"] == "event_msg" and payload.get("type") in ("agent_message", "user_message"):
            return isinstance(payload.get("message"), str) and bool(payload["message"].strip())
    return True


def _iter_json_lines(path, errors):
    with io.open(path, "rb") as f:
        for i, raw in enumerate(f, 1):
            if not raw.strip():
                continue
            row = None
            try:
                row = json.loads(raw.decode("utf-8-sig"))
                if b"\\u" in raw:
                    json.dumps(row, ensure_ascii=False).encode("utf8")
                if not _valid_record(row):
                    raise ValueError("Invalid record")
            except (ValueError, RecursionError):
                # A lost header can attach every following message to another thread.
                if ((isinstance(row, dict) and row.get("type") == "session_meta")
                        or (row is None and re.search(rb'"type"\s*:\s*"session_meta"', raw))):
                    raise ValueError(f"Malformed session header at line {i}. File skipped")
                errors.append(i)
                continue
            yield i, row


def _project_from_cwd(cwd):
    if not cwd:
        return None
    parts = cwd.replace(chr(92), "/").rstrip("/").split("/")
    return parts[-1] if parts else None


# ---------------------------------------------------------------- Claude

def _claude_body(msg):
    """Claude の message.content から本文とツール情報を取り出す。"""
    out = []
    kind = "message"
    content = msg.get("content")
    if isinstance(content, str):
        return content, kind
    if isinstance(content, list):
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text" and b.get("text"):
                out.append(b["text"])
            elif t == "thinking" and isinstance(b.get("thinking"), str):
                out.append("[thinking] " + b["thinking"])
            elif t == "tool_use":
                kind = "tool_use"
                inp = b["input"] if isinstance(b.get("input"), dict) else {}
                head = str(inp.get("description") or inp.get("command")
                           or inp.get("file_path") or inp.get("pattern") or "")
                out.append("[tool:%s] %s" % (b.get("name"), head))
                try:
                    out.append(json.dumps(inp, ensure_ascii=False))
                except Exception:
                    pass
            elif t == "tool_result":
                kind = "tool_result"
                c = b.get("content")
                if isinstance(c, str):
                    out.append(c)
                elif isinstance(c, list):
                    for x in c:
                        if isinstance(x, dict) and x.get("type") == "text":
                            out.append(x.get("text") or "")
    return "\n".join([x for x in out if isinstance(x, str) and x]), kind


def has_dialogue(events):
    """Tool calls, internal reasoning and system prompts cannot replace a conversation."""
    return any((e.get("kind") == "message" or
                (e.get("source") == "codex" and e.get("kind") == "event:item_completed"
                 and e.get("actor") == "assistant"))
               and e.get("actor") in ("user", "assistant")
               and not (e.get("source") == "codex" and e.get("parent_id"))
               and e.get("has_text", True) and (e.get("body") or "").strip()
               for e in events)


def parse_claude(path):
    """Claude のセッション jsonl → (meta, events)"""
    sid = os.path.splitext(os.path.basename(path))[0]
    st = os.stat(path)
    events = []
    cwd = None
    project = None
    first_ts = last_ts = earliest = latest = None
    seq = 0
    errors = []
    owner = agent = None
    missing_agent = False
    folder = os.path.dirname(os.path.abspath(path))
    subagent = os.path.basename(folder) == "subagents"
    calls = {}
    for lineno, d in _iter_json_lines(path, errors):
        t = d.get("type")
        if t in ("user", "assistant"):
            role = d["message"].get("role")
            if role is not None and role != t:
                raise ValueError(f"Conflicting Claude message role at line {lineno}")
            if "agentId" in d:
                declared = d["agentId"]
                if (not isinstance(declared, str) or not declared.strip()
                        or (agent is not None and agent != declared)
                        or (subagent and sid.startswith("agent-") and sid != "agent-" + declared)):
                    raise ValueError(f"Conflicting Claude agent identity at line {lineno}")
                agent = declared
            else:
                missing_agent = True
        if t in ("user", "assistant") and "sessionId" in d:
            declared = d["sessionId"]
            if (not isinstance(declared, str) or not declared.strip()
                    or (owner is not None and declared != owner)
                    or (subagent and declared != os.path.basename(os.path.dirname(folder)))):
                raise ValueError(f"Conflicting Claude session identity at line {lineno}")
            owner = declared
        ts = d.get("timestamp")
        instant = time_key(ts)
        if instant is not None:
            if earliest is None or instant < earliest:
                earliest, first_ts = instant, ts
            if latest is None or instant > latest:
                latest, last_ts = instant, ts
        if d.get("cwd") and not cwd:
            cwd = d.get("cwd")
        seq += 1
        eid = "claude:%s:%d" % (sid, seq)
        if t in ("user", "assistant"):
            msg = d.get("message") or {}
            content = msg["content"]
            # Keep prose searchable even if a tool shares the same JSONL record.
            groups = []
            if isinstance(content, list):
                for block in content:
                    name = block.get("type")
                    group = name if name in ("tool_result", "tool_use") else "message"
                    if not groups or groups[-1][0] != group:
                        groups.append((group, []))
                    groups[-1][1].append(block)
            else:
                groups.append(("message", content))
            for index, (_, part) in enumerate(groups):
                if index:
                    seq += 1
                # Preserve original event IDs and bodies, but never use
                # a thinking block as the assistant's published response.
                quote = {}
                if groups[index][0] == "message":
                    # A flat preview cannot distinguish visible prose from
                    # thinking. Preserve both the order and the full content.
                    blocks = ([("text", part)] if isinstance(part, str) else
                              [(b["type"], b.get("thinking" if b["type"] == "thinking" else "text"))
                               for b in part if b["type"] in ("text", "thinking")])
                    quote["message_sha256"] = _digest(blocks)
                if isinstance(part, list) and any(b["type"] == "thinking" for b in part):
                    visible = "\n".join(b["text"] for b in part if b["type"] == "text")
                    quote["visible_quote"] = visible[:700].replace(chr(0), "\ufffd")
                body, kind = _claude_body({"content": part})
                if kind in ("tool_use", "tool_result"):
                    # Include every block in a group, even those outside the preview.
                    related = []
                    for block in part:
                        if kind == "tool_use" and isinstance(block.get("id"), str):
                            calls[block["id"]] = _digest(block)
                        if kind == "tool_result":
                            key = block.get("tool_use_id")
                            related.append(calls.get(key) if isinstance(key, str) else None)
                    quote["evidence_sha256"] = _digest([part, related])
                body, trunc = _clip(body)
                events.append({
                    "event_id": f"claude:{sid}:{seq}", "seq": seq, "ts": ts,
                    "source": "claude", "actor": "tool" if kind == "tool_result" else t,
                    # Thinking and text may share a group. Only real text counts as dialogue.
                    "has_text": isinstance(part, str) or any(b["type"] == "text" for b in part),
                    "kind": kind, "node_id": d.get("uuid"), "parent_id": d.get("parentUuid"),
                    "body": body, "truncated": trunc, "src_path": path, "src_line": lineno,
                    "meta": json.dumps({**quote, "model": msg.get("model"), "block_group": index,
                                        "isSidechain": d.get("isSidechain"),
                                        "gitBranch": d.get("gitBranch"),
                                        "isCompactSummary": d.get("isCompactSummary")},
                                       ensure_ascii=False),
                })
        elif t == "summary":
            body, trunc = _clip(d.get("summary") or "")
            events.append({
                "event_id": eid, "seq": seq, "ts": ts, "source": "claude",
                "actor": "meta", "kind": "summary", "node_id": d.get("uuid"),
                "parent_id": d.get("parentUuid"), "body": body, "truncated": trunc,
                "src_path": path, "src_line": lineno, "meta": None,
            })
        else:
            # 管理行: 本文は持たず、型と行番号だけ残す（原文は src_line で引ける）
            events.append({
                "event_id": eid, "seq": seq, "ts": ts, "source": "claude",
                "actor": "meta", "kind": (t or "unknown"), "node_id": d.get("uuid"),
                "parent_id": d.get("parentUuid"), "body": "", "truncated": 1,
                "src_path": path, "src_line": lineno,
                "meta": json.dumps({"type": t}, ensure_ascii=False),
            })
    if agent is not None:
        if missing_agent:
            raise ValueError("Incomplete Claude agent identity. File skipped")
        # Persist one file-level marker even if a summary precedes the first turn.
        info = json.loads(events[0]["meta"] or "{}")
        info["agent_id"] = agent
        events[0]["meta"] = json.dumps(info, ensure_ascii=False)
    project = _project_from_cwd(cwd)
    meta = {
        "session_id": "claude:" + sid, "source": "claude", "path": path,
        "thread_id": owner,
        "project": project, "cwd": cwd, "parent_session": None, "thread_root": None,
        "started_at": first_ts, "ended_at": last_ts,
        "src_size": st.st_size, "src_mtime": st.st_mtime,
    }
    for e in events:
        e["session_id"] = meta["session_id"]
    meta["malformed"] = errors
    return meta, events


# ---------------------------------------------------------------- CODEX

def _codex_message_text(payload):
    out = []
    for b in payload.get("content") or []:
        if isinstance(b, dict):
            if isinstance(b.get("text"), str):
                out.append(b["text"])
    return "\n".join(out)


def _tool_input(payload):
    """Encode one tool invocation without indexing its arguments as dialogue."""
    tool = payload["type"]
    primary = {"function_call": "arguments", "custom_tool_call": "input",
               "local_shell_call": "action"}[tool]
    value = payload.get(primary)
    if value is None and primary != "arguments":
        value = payload.get("arguments")
    if value is None:
        raise ValueError("Missing Codex tool input. Previous session retained")
    # Track edits beyond the display limit as well as literal NULs.
    encoded = json.dumps([tool, payload.get("name"), payload.get("call_id"), value],
                         ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    args = value if isinstance(value, str) else str(value)
    text = "[tool:%s] %s" % (payload.get("name"), args[:4000])
    return text, len(args) > 4000, {"tool_sha256": hashlib.sha256(encoded.encode()).hexdigest()}


def _verified_local_turn(records, child, cwd, parent):
    """Require an ordered task, context and child completion in the same turn."""
    if not cwd:
        return False
    active = in_context = verified = pending = False
    turn = None
    for kind, token, detail in records:
        if token is not None and (not isinstance(token, str) or not token.strip()):
            return False
        if kind == "thread_settings_applied":
            # A parent setting ahead of the first proven child turn may
            # belong to a lost parent header. A setting *between* verified
            # child turns is also present in ordinary VS Code exports.
            if detail is not None and detail != child:
                if detail != parent or not verified or active:
                    return False
                pending = True
        elif kind == "task_started":
            if detail and detail != child:
                return False
            active, in_context, turn = True, False, token
        elif kind == "turn_context":
            if not detail or os.path.normcase(os.path.normpath(detail)) != os.path.normcase(os.path.normpath(cwd)):
                return False
            in_context = active and token == turn
        elif kind == "item_completed":
            if detail and detail != child:
                return False
            if in_context and detail == child and token == turn:
                verified = True
                pending = False
        else:
            active = in_context = False
    return verified and not pending



# Only a complete trailing memory citation can be absent from the completion.
# Keep the original message (including the citation) in storage and in its digest.
_CITATION = re.compile(
    r"\s*<oai-mem-citation>\s*<citation_entries>.*?</citation_entries>\s*"
    r"<rollout_ids>.*?</rollout_ids>\s*</oai-mem-citation>\s*\Z", re.DOTALL)


def _text_fact(blocks, types):
    """Compare explicit plain text only, never reconstruct opaque/mixed items."""
    if (not isinstance(blocks, list) or not blocks
            or not all(isinstance(b, dict) and b.get("type") in types
                       and isinstance(b.get("text"), str) for b in blocks)):
        return None
    return "\n".join(b["text"] for b in blocks)


def _same_answer(text, completed):
    if text == completed:
        return True
    # A literal opening tag in prose must not hide a conflicting answer.
    body, marker, tail = text.rpartition("<oai-mem-citation>")
    return bool(marker and body.strip() and body.rstrip() == completed.rstrip()
                and _CITATION.fullmatch(marker + tail))


def _async_matches(call, item, text, turn, owner):
    """Corroborate the delivered text. Never return text from tool arguments."""
    if (not owner or not turn or not text or not text.strip() or "\0" in text
            or item.get("type") != "AgentMessage" or item.get("delivery") != "async"
            or item.get("role", "assistant") != "assistant" or call.get("role", "assistant") != "assistant"
            or item.get("phase") != "final_answer" or len(item["content"]) != 1
            or call.get("status") != "completed" or call.get("thread_id", owner) != owner
            or call.get("turn_id", turn) != turn):
        return False
    context = call.get("internal_chat_message_metadata_passthrough")
    if (not isinstance(context, dict) or context.get("turn_id") != turn
            or context.get("thread_id", owner) != owner):
        return False
    try:
        args = json.loads(call.get("arguments"))
    except (ValueError, TypeError, RecursionError):
        return False
    if call["name"] == "send_message_to_user_async":
        return "questions" not in item and args == {"message": text}
    questions = item.get("questions")
    if not isinstance(questions, list) or not questions or args != {"questions": questions}:
        return False
    lines = []
    for q in questions:
        if not isinstance(q, dict) or set(q) - {"title", "options"}:
            return False
        title, options = q.get("title"), q.get("options", [])
        if (not isinstance(title, str) or not title.strip() or not isinstance(options, list)
                or not all(isinstance(o, str) and o.strip() for o in options)):
            return False
        lines.append(title)
        lines.extend("- " + option for option in options)
    return text == "\n".join(lines)


class _CodexEvidence:
    """Resolve explicit evidence within one file before making any row searchable."""

    def __init__(self):
        self.thread = None
        self.scope = None
        self.started = self.turn = None
        self.messages = []
        self.completions = {}
        self.async_call = None
        self.async_owner = None
        self.async_messages = {}

    def observe(self, kind, payload, seq, line, inherited, owner):
        # A context cannot cross from a parent into its child. A completion's
        # arrival time alone says nothing about the turn of its message.
        tag = payload.get("type")
        previous, self.async_call = self.async_call, None
        if self.scope != inherited or kind == "session_meta":
            self.async_owner = None
        if self.scope != inherited:
            self.scope = inherited
            self.started = self.turn = None
        if kind == "event_msg" and tag == "task_started":
            self.started, self.turn = payload.get("turn_id"), None
            self.async_owner = owner if payload.get("thread_id", owner) == owner else None
        elif kind == "turn_context":
            token = payload.get("turn_id")
            self.turn = (token if isinstance(token, str) and token.strip()
                         and token == self.started else None)
            if payload.get("thread_id", owner) != owner:
                self.async_owner = None
        elif (not inherited and kind == "response_item" and tag == "function_call"
              and payload.get("name") in ("request_user_input_async", "send_message_to_user_async")
              and self.turn and owner and owner == self.async_owner):
            self.async_call = (line, payload)
        message = ((kind == "event_msg" and tag in ("user_message", "agent_message"))
                   or (kind == "response_item" and tag == "message"))
        done = kind == "event_msg" and tag == "item_completed"
        terminal = kind == "event_msg" and tag in ("task_complete", "turn_aborted")
        if terminal:
            self.started = self.turn = None
        if not (message or done or (terminal and payload.get("error"))):
            return
        declared = payload.get("thread_id")
        turn = payload.get("turn_id")
        expected = owner or self.thread
        if declared is not None:
            if (not isinstance(declared, str) or not declared.strip()
                    or (expected is not None and expected != declared)):
                raise ValueError(f"Conflicting Codex record owner at line {line}")
            if owner is None:
                if terminal:
                    raise ValueError(f"Unverified Codex error owner at line {line}")
                self.thread = declared
        if turn is not None and (not isinstance(turn, str) or not turn.strip()):
            raise ValueError(f"Invalid Codex turn identity at line {line}")
        if message:
            if self.turn and turn and turn != self.turn:
                raise ValueError(f"Conflicting Codex message turn at line {line}")
            role = (payload.get("role") if kind == "response_item"
                    else "user" if tag == "user_message" else "assistant")
            text = (_text_fact(payload.get("content"), ("input_text", "output_text", "text"))
                    if kind == "response_item" else payload.get("message"))
            key = (inherited, payload.get("id"))
            self.messages.append((seq - 1, key, declared, turn, self.turn, role, text))
        if not done:
            return
        item = payload.get("item")
        item_id = item.get("id") if isinstance(item, dict) else None
        if item_id is None:
            return
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(f"Invalid Codex item identity at line {line}")
        key = (inherited, item_id)
        # Keep comparison facts separate from the full digest on a directly
        # cited completion. Unknown item formats remain individually readable.
        item_type = item.get("type")
        content = item.get("content")
        text = _text_fact(content, ("Text", "text"))
        if item_type in ("AgentMessage", "UserMessage") and isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") in ("Text", "text")
                   and not isinstance(b.get("text"), str) for b in content):
                raise ValueError(f"Invalid Codex completion text at line {line}")
        fact = ((declared, turn), item_type, text)
        if key in self.completions and self.completions[key] != fact:
            raise ValueError(f"Ambiguous Codex completion at line {line}")
        # Only a local, immediately paired, confirmed delivery is dialogue.
        # Existing completion identity, full evidence digest and row count stay intact.
        if (key not in self.completions and not inherited and previous
                and previous[0] + 1 == line and owner == declared and turn == self.turn
                and payload.get("role", "assistant") == "assistant"
                and item.get("thread_id", owner) == owner and item.get("turn_id", turn) == turn
                and _async_matches(previous[1], item, text, turn, owner)):
            self.async_messages[key] = (seq - 1, turn, text)
        self.completions[key] = fact

    def resolve(self, events):
        if self.async_messages:
            # A regular message for this item can precede or follow completion.
            # Do not suppress an identical question in a different turn.
            keys = {m[1] for m in self.messages}
            rendered = {(k[0], t or enclosing, text) for _, k, _, t, enclosing, role, text
                        in self.messages if role == "assistant" and text}
            for key, (index, turn, text) in self.async_messages.items():
                if key not in keys and (False, turn, text) not in rendered:
                    body, truncated = _clip(text)
                    events[index].update(actor="assistant", body=body, truncated=truncated)

        for index, key, declared, turn, enclosing, role, text in self.messages:
            event = events[index]
            info = json.loads(event["meta"] or "{}")
            pair = self.completions.get(key)
            completed = None
            if pair:
                completed, item_type, answer = pair
                if (turn or enclosing) and completed[1] and (turn or enclosing) != completed[1]:
                    raise ValueError("Codex message and completion disagree on turn")
                expected_type = {"assistant": "AgentMessage", "user": "UserMessage"}.get(role)
                if (item_type in ("AgentMessage", "UserMessage") and expected_type
                        and expected_type != item_type):
                    raise ValueError("Codex message and completion disagree on speaker")
                if item_type == expected_type and expected_type and answer is not None and text is not None:
                    if not (text == answer or (role == "assistant" and _same_answer(text, answer))):
                        raise ValueError("Codex message and completion disagree on text")
                info["completion_sha256"] = _digest([item_type, answer])
            if declared or turn or completed:
                info["message_context"] = [declared, turn, completed]
            if enclosing and key[1]:
                info["enclosing_turn"] = enclosing
            if text is not None:
                info["message_sha256"] = _digest([role, text])
            if info:
                event["meta"] = json.dumps(info, ensure_ascii=False)



def parse_codex(path):
    """CODEX の rollout jsonl → (meta, events)"""
    st = os.stat(path)
    events = []
    sid = None
    thread_root = None
    parent = fork = history_end = None
    in_history = False
    linked = False
    vscode_subagent = False
    turn_records = []
    evidence = _CodexEvidence()
    parent_cwd = None
    cwd = None
    first_ts = last_ts = earliest = latest = None
    seen_ids = set()
    calls = {}
    spawn_parent = None
    seq = 0
    errors = []
    for lineno, d in _iter_json_lines(path, errors):
        t = d.get("type")
        ts = d.get("timestamp")
        payload = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        seq += 1
        actor = "meta"
        preclipped = False
        kind = t or "unknown"
        body = ""
        extra = None

        # In incomplete fork headers the strict two-ID branch below cannot run.
        # A single parent field is common, but it cannot explain foreign events.
        if (not linked and sid and not (parent and parent == fork)
                and (parent or fork or spawn_parent or history_end is not None)
                and t == "event_msg" and payload.get("thread_id") not in (None, sid)):
            raise ValueError("Foreign thread event with incomplete Codex fork identity")
        if vscode_subagent and not linked:
            tag = payload.get("type") if t == "event_msg" else t if t == "turn_context" else None
            if tag in ("task_started", "turn_context", "item_completed", "task_complete",
                       "turn_aborted", "thread_settings_applied"):
                detail = payload.get("cwd") if tag == "turn_context" else payload.get("thread_id")
                turn_records.append((tag, payload.get("turn_id"), detail))
        # The boundary counts records. Blank separators affect only src_line.
        if in_history and history_end is not None and seq > history_end:
            in_history = False
        if in_history and errors:
            raise ValueError("Malformed record inside inherited history")

        evidence.observe(t, payload, seq, lineno, in_history, parent if in_history else sid)

        if t == "session_meta":
            thread = payload.get("id") or payload.get("session_id") or None
            if not thread or not thread.strip():
                raise ValueError(f"Missing Codex thread ID at line {lineno}. File skipped")
            if sid and thread and thread != sid:
                # A subagent rollout can embed its parent's header immediately
                # after its own. Never infer ancestry merely from adjacency.
                if not (seq == 2 and thread == parent == fork and not errors):
                    raise ValueError(f"Conflicting Codex thread IDs at line {lineno}. File skipped")
                if history_end is not None and history_end < seq:
                    raise ValueError("Invalid inherited history boundary")
                parent_cwd = payload.get("cwd")
                linked = in_history = True
            else:
                if sid is None:
                    if errors or seq != 1:
                        raise ValueError("Unverified prefix before Codex header. Cannot determine owner")
                    sid = thread
                    thread_root = payload.get("session_id")
                    parent = payload.get("parent_thread_id")
                    fork = payload.get("forked_from_id")
                    history_end = payload.get("subagent_history_start_ordinal")
                    source = payload.get("source")
                    vscode_subagent = (payload.get("originator") == "codex_vscode"
                                       and isinstance(source, dict)
                                       and isinstance(source.get("subagent"), dict))
                    if vscode_subagent:
                        spawn = source["subagent"].get("thread_spawn")
                        if isinstance(spawn, dict):
                            spawn_parent = spawn.get("parent_thread_id")
                        vscode_subagent = bool(parent and spawn_parent == parent)
                    declared = [v for v in (parent, fork, spawn_parent) if v is not None]
                    if (any(not isinstance(v, str) or not v.strip() for v in declared)
                            or len(set(declared)) > 1):
                        raise ValueError("Conflicting Codex fork identities")
                if thread == sid and sid:
                    if in_history and history_end is not None:
                        raise ValueError("Child header conflicts with inherited history boundary")
                    in_history = False
                cwd = payload.get("cwd") or cwd
            bi = payload.get("base_instructions")
            bi_text = bi.get("text") if isinstance(bi, dict) else (bi if isinstance(bi, str) else None)
            if not isinstance(bi_text, str):
                bi_text = None
            extra = {
                "cli_version": payload.get("cli_version"),
                "originator": payload.get("originator"),
                "thread_source": payload.get("thread_source"),
                # system prompt 全文は落とす
                "base_instructions_sha1": _sha1(bi_text) if bi_text else None,
                "base_instructions_len": len(bi_text) if bi_text else 0,
            }
            kind = "session_meta"

        elif t == "response_item":
            pt = payload.get("type")
            if pt == "message":
                role = payload["role"]
                text = _codex_message_text(payload)
                body = text
                actor = {"user": "user", "assistant": "assistant"}.get(role, "system")
                kind = "message"
                extra = {"role": role}
            elif pt in ("function_call", "local_shell_call", "custom_tool_call"):
                actor = "assistant"
                kind = "tool_use"
                body, preclipped, extra = _tool_input(payload)
                if isinstance(payload.get("call_id"), str):
                    calls[in_history, payload["call_id"]] = extra["tool_sha256"]
            elif pt in ("function_call_output", "local_shell_call_output", "custom_tool_call_output"):
                actor = "tool"
                kind = "tool_result"
                body = str(payload["output"])
                call = payload.get("call_id")
                related = calls.get((in_history, call)) if isinstance(call, str) else None
                extra = {"evidence_sha256": _digest([pt, call, payload["output"], related])}
            elif pt == "reasoning":
                actor = "assistant"
                kind = "reasoning"
                summ = payload["summary"] if isinstance(payload.get("summary"), list) else []
                body = "\n".join([s.get("text", "") for s in summ if isinstance(s, dict) and isinstance(s.get("text"), str)])
                extra = {"encrypted": bool(payload.get("encrypted_content"))}
            else:
                kind = "response_item:" + str(pt)

        elif t == "event_msg":
            pt = payload.get("type")
            if pt == "user_message":
                text = payload.get("message") or ""
                body = text
                actor = "user"
                kind = "message"
            elif pt == "agent_message":
                text = payload.get("message") or ""
                body = text
                actor = "assistant"
                kind = "message"
            elif pt == "task_complete":
                kind = "task_complete"
                err = payload.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    body = "[error] " + err["message"]
                    actor = "system"
            else:
                kind = "event:" + str(pt)

        elif t == "turn_context":
            kind = "turn_context"
            extra = {"turn_id": payload.get("turn_id"), "cwd": payload.get("cwd"),
                     "approval_policy": payload.get("approval_policy")}
            if payload.get("cwd") and not cwd and not in_history:
                cwd = payload.get("cwd")

        elif t == "world_state":
            kind = "world_state"
            extra = {"note": "agents_md 等の環境スナップショット。本文は原文参照"}

        # Metadata-only rows can be cited directly too. Their display text may
        # be empty even when the item, turn or source evidence is different.
        if kind.startswith("event:") or kind in ("task_complete", "turn_context", "token_usage_record"):
            extra = dict(extra or {}, evidence_sha256=_digest([t, payload]))

        # Keep original timestamps on inherited rows, but do not use them
        # for child session date filters or ordering.
        if not in_history:
            instant = time_key(ts)
            if instant is not None:
                if earliest is None or instant < earliest:
                    earliest, first_ts = instant, ts
                if latest is None or instant > latest:
                    latest, last_ts = instant, ts

        # Repeated text alone is not proof that two turns were the same.
        if kind == "message" and payload.get("id"):
            key = (in_history, payload["id"], actor, body)
            if key in seen_ids:
                body = ""
            seen_ids.add(key)
        body, trunc = _clip(body)
        trunc = int(preclipped or trunc)
        events.append({
            "event_id": None, "seq": seq, "ts": ts, "source": "codex",
            "actor": actor, "kind": kind, "node_id": payload.get("id"),
            # Keep inherited records addressable by ID and original line.
            "parent_id": parent if in_history else None, "body": body, "truncated": trunc,
            "src_path": path, "src_line": lineno,
            "meta": json.dumps(extra, ensure_ascii=False) if extra else None,
        })

    evidence.resolve(events)

    if linked or (parent and parent == fork):
        first = events[0]
        if linked:
            first["open_history"] = history_end is None
            first["fork_end"] = history_end
            first["vscode_fork"] = vscode_subagent
            first["parent_cwd"] = parent_cwd
            mode = "open" if history_end is None else "fixed"
        else:
            if not (vscode_subagent and parent != sid and history_end == seq and not errors
                    and first["kind"] == "session_meta"
                    and all(e["kind"] != "session_meta" for e in events[1:])
                    and _verified_local_turn(turn_records, sid, cwd, parent)):
                raise ValueError("Missing Codex parent header. Cannot verify inherited history")
            mode = "local"
        info = json.loads(first["meta"])
        info["fork_mode"] = mode
        first["meta"] = json.dumps(info, ensure_ascii=False)
    if history_end is not None and history_end > seq:
        raise ValueError("Incomplete inherited history. Retry when the log is complete")

    # セッションIDは**ファイル単位で一意**にする。CODEX の thread id は
    # ファイルをまたいで再出現するため、それを PK にすると別ファイルを上書きする。
    file_key = os.path.basename(path)
    if file_key.startswith("rollout-"):
        file_key = file_key[len("rollout-"):]
    if file_key.endswith(".jsonl"):
        file_key = file_key[:-len(".jsonl")]
    session_id = "codex:" + file_key
    for e in events:
        e["session_id"] = session_id
        e["event_id"] = "%s:%d" % (session_id, e["seq"])
    meta = {
        "session_id": session_id, "source": "codex", "path": path,
        "project": _project_from_cwd(cwd), "cwd": cwd,
        "thread_id": sid or evidence.thread,
        "parent_session": parent,
        "thread_root": thread_root,
        # A linked fork can contain only inherited conversation and local
        # tool calls. Preserve the transcript but never quote it as local.
        "history_only": not has_dialogue(events) and any(
            e["parent_id"] and e["kind"] == "message" and e["actor"] in ("user", "assistant")
            and e["body"].strip() for e in events),
        "started_at": first_ts, "ended_at": last_ts,
        "src_size": st.st_size, "src_mtime": st.st_mtime,
    }
    meta["malformed"] = errors
    return meta, events
