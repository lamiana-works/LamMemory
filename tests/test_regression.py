"""Regression cases from the RC2 review, using synthetic records only."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from lammemory import autoindex, ingest, normalize, search, store


def turn(text, **meta):
    return dict(type="user", message={"content": text}, **meta)


def many(tag, date="2026-01-01T00:00:00Z"):
    return [turn(f"{tag}-{i}", timestamp=date) for i in range(22)]


class DataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve(strict=True) / "テスト space"
        self.root.mkdir()
        self.path = self.root / "index.db"
        self.con = store.connect(self.path)
        self.addCleanup(self.con.close)

    def write(self, rows, name="a.jsonl"):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
        return path

    def sync(self, source="claude", failed=0):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(ingest.sync(self.con, source, self.root, force=True), failed)

    def query(self, sql):
        return [tuple(x) for x in self.con.execute(sql)]

    def fork_log(self, end=3, inherited="parent text", local="child text"):
        child = dict(id="child", cwd="/work/child", parent_thread_id="parent",
                     forked_from_id="parent", subagent_history_start_ordinal=end)
        return [dict(type="session_meta", payload=child),
                dict(type="session_meta", payload=dict(id="parent", cwd="/work/parent")),
                dict(type="event_msg", payload=dict(type="user_message", message=inherited)),
                dict(type="event_msg", payload=dict(type="user_message", message=local))]

    # RC15: keep source attribution, displayed text and manual references together.
    def context15(self, name="first"):
        return [dict(type="session_meta", payload={"id": "child"}),
                dict(type="event_msg", payload={"type": "task_started", "turn_id": name}),
                dict(type="turn_context", payload={"turn_id": name, "cwd": "/test"})]

    def import15(self, rows, fail=0):
        path = self.write(rows, "rollout-c.jsonl")
        content = path.read_bytes()
        self.sync("codex", failed=fail)
        self.assertEqual(path.read_bytes(), content)
        return self.query("SELECT event_id,body,meta FROM events ORDER BY seq")

    def test_rc15_first_completion_rejects_conflict_before_pin_is_locked(self):
        m, done = self.paired()
        rows = self.context15() + [m]
        original = self.import15(rows)
        store.add_entry(self.con, "why", "pin", "proof", event_ids=[original[-1][0]])
        bad = self.paired(turn_id="elsewhere")[1]
        for wrong in (rows + [bad], self.context15() + [bad, m]):
            self.assertEqual(self.import15(wrong, 1), original)
        restored = self.import15(rows + [done])
        self.assertEqual(restored[-2][0], original[-1][0])
        self.assertEqual(self.import15(rows + [done]), restored)

    def test_rc15_unpinned_completion_requires_same_turn(self):
        m, bad = self.paired(turn_id="other")
        self.assertEqual(self.import15(self.context15() + [m, bad], 1), [])
        self.assertTrue(self.import15(self.context15("other") + [m, bad]))

    def test_rc15_correct_late_completion_after_next_start(self):
        m, done = self.paired()
        rows = self.context15() + [m] + self.context15("next")[1:] + [done]
        self.assertTrue(self.import15(rows))
        self.assertTrue(search.search_events(self.con, "evidence"))

    def test_rc15_disagreeing_plain_completion(self):
        m, done = self.paired()
        done["payload"]["item"]["content"] = [{"type": "Text", "text": "different"}]
        self.assertEqual(self.import15([m, done], 1), [])
        self.assertFalse(search.search_events(self.con, "evidence"))

    def test_rc15_conflicting_speaker_or_duplicate(self):
        m, done = self.paired()
        other = self.paired()[1]
        other["payload"]["item"]["type"] = "UserMessage"
        self.import15([other, m], 1)
        self.import15([done, m, other], 1)
        self.assertEqual(len(self.import15([done, done, m])), 3)

    def test_rc15_citation_suffix_kept_only_on_message(self):
        m, done = self.paired()
        suffix = ("\n<oai-mem-citation>\n<citation_entries>test</citation_entries>\n"
                  "<rollout_ids></rollout_ids>\n</oai-mem-citation>")
        m["payload"]["content"][0]["text"] += suffix
        done["payload"]["item"]["content"] = [{"type": "Text", "text": "evidence"}]
        old = self.import15([done, m])
        self.assertEqual(old[-1][1], "evidence" + suffix)
        m["payload"]["content"][0]["text"] += "\nextra text"
        self.assertEqual(self.import15([done, m], 1), old)

    def test_rc15_foreign_error_is_not_searchable(self):
        rows = self.context15() + [self.paired()[0]]
        old = self.import15(rows)
        end = dict(type="event_msg", payload=dict(type="task_complete", thread_id="other",
                   error={"message": "outside"}))
        self.assertEqual(self.import15(rows + [end], 1), old)
        self.assertFalse(search.search_events(self.con, "outside"))
        end["payload"]["thread_id"] = "child"
        self.import15(rows + [end])
        self.assertTrue(search.search_events(self.con, "outside"))

    def test_rc15_no_cross_boundary_context(self):
        h = self.fork_log(end=6)[:2]
        m, done = self.paired("parent", "parent-turn")
        rows = h + self.context15("parent-turn")[1:] + [m, done] + list(self.paired())
        self.import15(rows)
        self.assertEqual([r["src_line"] for r in search.search_events(self.con, "evidence")], [7])

    def test_rc15_legacy_missing_completion_and_recovery(self):
        m, done = self.paired()
        rows = self.context15() + [done, m]
        target = self.import15(rows)[-1][0]
        with self.con:
            self.con.execute("UPDATE events SET meta=? WHERE event_id=?", ('{"role":"assistant"}', target))
        store.add_entry(self.con, "why", "pin", "source", event_ids=[target])
        old = self.query("SELECT event_id,body,meta FROM events ORDER BY seq")
        self.assertEqual(self.import15(self.context15() + [m], 1), old)
        self.assertEqual(self.import15(rows)[-1][0], target)

    def test_rc15_unverified_turn_reassignment_changes_unpinned_id(self):
        m, done = self.paired()
        target = self.import15([m, done])[0][0]
        second = self.import15([m, self.paired(turn_id="changed")[1]])
        self.assertNotEqual(second[0][0], target)

    def test_rc15_cited_long_message_digest(self):
        m, _ = self.paired()
        m["payload"]["content"][0]["text"] = "a" * 20001
        state = self.import15([m])
        store.add_entry(self.con, "why", "pin", "source", event_ids=[state[0][0]])
        m["payload"]["content"][0]["text"] += "b"
        self.assertEqual(self.import15([m], 1), state)

    def claude15(self, parts, failed=0, damaged=False):
        rows = [turn("question"), dict(type="assistant", uuid="answer",
                message={"role": "assistant", "content": parts})]
        if damaged:
            rows.append(dict(type="assistant", message={}))
        self.write(rows)
        self.sync(failed=failed)
        return self.query("SELECT event_id,body,meta FROM events WHERE node_id='answer'")[0]

    def test_rc15_visible_to_thinking_reference(self):
        parts = [dict(type="thinking", thinking="draft"), dict(type="text", text="answer")]
        old = self.claude15(parts)
        store.add_entry(self.con, "why", "pin", "source", event_ids=[old[0]])
        bad = [dict(type="thinking", thinking="draft\nanswer")]
        self.assertEqual(self.claude15(bad, 1), old)
        self.assertEqual(self.claude15(bad, 1, damaged=True), old)
        self.assertEqual(self.claude15(parts), old)

    def test_rc15_visible_change_beyond_quote_preview(self):
        text = "x" * 750
        a = [dict(type="text", text=text), dict(type="thinking", thinking="draft"),
             dict(type="text", text="answer")]
        b = [dict(type="text", text=text), dict(type="thinking", thinking="draft\nanswer")]
        old = self.claude15(a)
        store.add_entry(self.con, "why", "pin", "source", event_ids=[old[0]])
        self.assertEqual(self.claude15(b, 1), old)

    def test_rc15_unpinned_claude_boundary_has_new_identity(self):
        old = self.claude15([dict(type="thinking", thinking="draft"), dict(type="text", text="reply")])
        current = self.claude15([dict(type="thinking", thinking="draft\nreply")])
        self.assertEqual(old[1], current[1])
        self.assertNotEqual(old[0], current[0])


    def test_rc14_legacy_claude_owner(self):
        row = turn("kept", uuid="known", sessionId="a")
        self.write([row])
        self.sync()
        with self.con:
            self.con.execute("UPDATE sessions SET thread_id=NULL")
        store.add_entry(self.con, "why", "pin", "source", event_ids=["claude:a:1"])
        self.write([dict(row, sessionId="foreign"), turn("stranger", sessionId="foreign")])
        self.sync(failed=1)
        self.assertEqual(self.query("SELECT thread_id FROM sessions"), [(None,)])
        self.assertFalse(search.search_events(self.con, "stranger"))
        self.write([row, turn("restored", sessionId="a")])
        self.sync()
        self.assertTrue(search.search_events(self.con, "restored"))
        self.assertEqual(self.query("SELECT event_id FROM entry_events"), [("claude:a:1",)])

    def test_rc14_renamed_claude_with_known_owner(self):
        first = turn("start", sessionId="actual-owner")
        self.write([first], "export.jsonl")
        self.sync()
        self.write([first, turn("next", sessionId="actual-owner")], "export.jsonl")
        self.sync()
        self.assertTrue(search.search_events(self.con, "next"))

    def test_rc14_sibling_agent_and_missing_id(self):
        name = "root/subagents/agent-blue.jsonl"
        first = turn("original", sessionId="root", agentId="blue", uuid="row")
        self.write([first], name)
        self.sync()
        for rows in ([first, turn("sibling", sessionId="root", agentId="red")],
                     [dict(first, agentId="red")], [turn("changed", sessionId="root")],
                     [first, turn("unverified", sessionId="root")]):
            self.write(rows, name)
            self.sync(failed=1)
            self.assertEqual(self.query("SELECT body FROM events"), [("original",)])
        self.write([first, turn("later", sessionId="root", agentId="blue")], name)
        self.sync()
        self.assertTrue(search.search_events(self.con, "later"))

    def test_rc14_agent_marker_survives_first_summary(self):
        first = dict(type="summary", summary="summary")
        row = turn("response", sessionId="root", agentId="one")
        name = "root/subagents/export.jsonl"
        self.write([first, row], name)
        self.sync()
        self.write([first, dict(row, agentId="two")], name)
        self.sync(failed=1)
        self.assertEqual(json.loads(self.query("SELECT meta FROM events WHERE seq=1")[0][0])["agent_id"], "one")

    def test_rc14_role_conflict(self):
        self.write(many("kept"))
        self.sync()
        autoindex.autoindex(self.con, store)
        before = self.query("SELECT entry_id,body FROM index_entries")
        self.write(many("kept") + [dict(type="assistant", message=dict(role="user", content="not-a-reply"))])
        self.sync(failed=1)
        self.assertEqual(self.query("SELECT entry_id,body FROM index_entries"), before)
        self.assertFalse(search.search_events(self.con, "not-a-reply"))

    @staticmethod
    def paired(owner="child", turn_id="first"):
        msg = dict(type="response_item", payload=dict(type="message", role="assistant", id="node",
                   content=[dict(type="output_text", text="evidence")]))
        done = dict(type="event_msg", payload=dict(type="item_completed", thread_id=owner,
                    turn_id=turn_id, item=dict(type="AgentMessage", id="node")))
        return msg, done

    def test_rc14_foreign_completion_and_order(self):
        head = dict(type="session_meta", payload=dict(id="child"))
        msg, done = self.paired()
        for pair in ([msg, done], [done, msg]):
            self.write([head]+pair, "rollout-c.jsonl")
            self.sync("codex")
            before = self.query("SELECT event_id,body,meta FROM events ORDER BY seq")
            done["payload"]["thread_id"] = "other"
            self.write([head]+pair, "rollout-c.jsonl")
            self.sync("codex", failed=1)
            self.assertEqual(self.query("SELECT event_id,body,meta FROM events ORDER BY seq"), before)
            done["payload"]["thread_id"] = "child"

    def test_rc14_boundary_scoped_completion_ids(self):
        header = self.fork_log(end=4)[:2]
        pmsg, pdone = self.paired("parent", "parent-turn")
        msg, done = self.paired()
        self.write(header + [pmsg, pdone, msg, done], "rollout-c.jsonl")
        self.sync("codex")
        hits = search.search_events(self.con, "evidence")
        self.assertEqual([r["src_line"] for r in hits], [5])
        self.write(header + [pmsg, done, msg, done], "rollout-c.jsonl")
        self.sync("codex", failed=1)
        self.write(header + [pmsg, pdone, msg, pdone], "rollout-c.jsonl")
        self.sync("codex", failed=1)

    def test_rc14_pinned_turn_and_late_completion(self):
        head = dict(type="session_meta", payload=dict(id="child"))
        msg, done = self.paired()
        self.write([head, msg], "rollout-c.jsonl")
        self.sync("codex")
        store.add_entry(self.con, "why", "pin", "source", event_ids=["codex:c:2"])
        self.write([head, msg, done], "rollout-c.jsonl")
        self.sync("codex")
        before = self.query("SELECT event_id,meta FROM events ORDER BY seq")
        for tail in ([], [self.paired(turn_id="second")[1]]):
            self.write([head, msg]+tail, "rollout-c.jsonl")
            self.sync("codex", failed=1)
            self.assertEqual(self.query("SELECT event_id,meta FROM events ORDER BY seq"), before)
        self.write([head, msg, done, self.fork_log()[-1]], "rollout-c.jsonl")
        self.sync("codex")
        self.assertEqual(self.query("SELECT event_id FROM entry_events"), [("codex:c:2",)])

    def test_rc14_conflicting_turns(self):
        msg, done = self.paired()
        msg["payload"]["turn_id"] = "other"
        self.write([msg,done], "rollout-c.jsonl")
        self.sync("codex", failed=1)
        del msg["payload"]["turn_id"]
        self.write([msg,done,self.paired(turn_id="other")[1]], "rollout-c.jsonl")
        self.sync("codex", failed=1)
        self.assertFalse(self.query("SELECT * FROM sessions"))

    def test_rc14_headerless_explicit_thread(self):
        msg, done = self.paired()
        self.write([msg, done], "rollout-c.jsonl")
        self.sync("codex")
        self.write([msg, self.paired("new")[1]], "rollout-c.jsonl")
        self.sync("codex", failed=1)
        self.assertEqual(self.query("SELECT thread_id FROM sessions"), [("child",)])

    def test_rc14_structured_result(self):
        msg, _ = self.paired()
        output = dict(type="function_call_output", output=[dict(type="input_text", text="ok")])
        rows = [msg, dict(type="response_item", payload=output)]
        self.write(rows, "rollout-c.jsonl")
        self.sync("codex")
        for kind in ("input_text", "text", "output_text"):
            output["output"] = [dict(type=kind)]
            self.write(rows, "rollout-c.jsonl")
            self.sync("codex", failed=1)
            self.assertIn("ok", self.query("SELECT body FROM events WHERE kind='tool_result'")[0][0])
        for value in ([], [dict(type="input_text", text="")], {"summary":"value"}):
            output["output"] = value
            self.write(rows, "rollout-c.jsonl")
            self.sync("codex")

    def test_rc14_inline_message_owner(self):
        head = dict(type="session_meta", payload=dict(id="child"))
        for kind in ("user_message", "agent_message"):
            msg = dict(type="event_msg", payload=dict(type=kind, thread_id="elsewhere", message="foreign"))
            self.write([head, msg], "rollout-c.jsonl")
            self.sync("codex", failed=1)
        self.assertFalse(search.search_events(self.con, "foreign"))

    def test_rc13_missing_output_and_valid_empty(self):
        for kind in ("function_call_output","custom_tool_call_output","local_shell_call_output"):
            data = dict(type=kind, call_id="one", output="saved")
            rows = [dict(type="event_msg",payload=dict(type="user_message",message="visible")),
                    dict(type="response_item",payload=data)]
            def refresh(rc):
                self.write(rows,"rollout-a.jsonl")
                self.sync("codex",failed=rc)
                return self.query("SELECT body FROM events WHERE kind='tool_result'")
            self.assertEqual(refresh(0),[("saved",)])
            for bad in (None,False,123):
                data["output"]=bad
                self.assertEqual(refresh(1),[("saved",)])
            del data["output"]
            self.assertEqual(refresh(1),[("saved",)])
            data["output"]=""
            self.assertEqual(refresh(0),[("",)])

    def test_rc13_malformed_claude_tool_groups(self):
        call=dict(type="tool_use",name="demo",id="A",input={})
        result=dict(type="tool_result",tool_use_id="A",content="")
        rows=[turn("keep"),dict(type="assistant",message=dict(content=[call])),turn([result])]
        self.write(rows)
        self.sync()
        orig=self.query("SELECT event_id,body FROM events ORDER BY seq")
        for block,field in [(call,"input"),(result,"content")]:
            value=block.pop(field)
            self.write(rows)
            self.sync(failed=1)
            self.assertEqual(self.query("SELECT event_id,body FROM events ORDER BY seq"),orig)
            block[field]=value
        result["content"]=[dict(type="text")]
        self.write(rows)
        self.sync(failed=1)
        result["content"]=[]
        self.write(rows)
        self.sync()

    def test_rc13_output_identity_and_call_body(self):
        call=dict(type="function_call",name="job",arguments="left",call_id="a")
        result=dict(type="function_call_output",id="result",call_id="a",output="ok")
        rows=[dict(type="event_msg",payload=dict(type="user_message",message="sample")),
              dict(type="response_item",payload=call),dict(type="response_item",payload=result)]
        def save(rc):
            self.write(rows,"rollout-a.jsonl")
            self.sync("codex",failed=rc)
        save(0)
        initial=self.query("SELECT event_id,body,meta FROM events WHERE kind='tool_result'")
        store.add_entry(self.con,"why","source","saved",event_ids=[initial[0][0]])
        rows.append(dict(type="event_msg",payload=dict(type="user_message",message="after")))
        save(0)
        for data,field,value in ((result,"call_id","b"),(call,"arguments","right")):
            old=data[field]
            data[field]=value
            save(1)
            self.assertEqual(self.query("SELECT event_id,body,meta FROM events WHERE kind='tool_result'"),initial)
            data[field]=old
        save(0)

    def test_rc13_output_digest_past_limit_and_duplicate_ids(self):
        def load(pairs,rc):
            rows=[dict(type="event_msg",payload=dict(type="user_message",message="sample"))]
            for key,tail in pairs:
                rows.append(dict(type="response_item",payload=dict(
                    type="custom_tool_call_output",call_id=key,output="x"*20000+tail)))
            self.write(rows,"rollout-a.jsonl")
            self.sync("codex",failed=rc)
            return self.query("SELECT event_id FROM events WHERE kind='tool_result' ORDER BY seq")
        initial=load([("one","a"),("two","b")],0)
        store.add_entry(self.con,"why","pin","old",event_ids=[initial[1][0]])
        self.assertEqual(load([("two","b"),("one","a")],0),initial[::-1])
        self.assertEqual(load([("two","c"),("one","a")],1),initial[::-1])
        self.assertEqual(load([("one","a")],1),initial[::-1])

    def test_rc13_nested_item_and_turn_binding(self):
        event=dict(type="item_completed",thread_id="local",turn_id="T",item=dict(id="one",text="first"))
        rows=[dict(type="event_msg",payload=dict(type="user_message",message="sample")),
              dict(type="event_msg",payload=event)]
        self.write(rows,"rollout-a.jsonl")
        self.sync("codex")
        store.add_entry(self.con,"why","source","proof",event_ids=["codex:a:2"])
        for target,key in [(event["item"],"id"),(event,"turn_id"),(event["item"],"text")]:
            value=target[key]
            target[key]="changed"
            self.write(rows,"rollout-a.jsonl")
            self.sync("codex",failed=1)
            target[key]=value
        self.write(rows,"rollout-a.jsonl")
        self.sync("codex")

    def test_rc13_claude_multiblock_reference(self):
        blocks=[dict(type="tool_result",tool_use_id=key,content="ok") for key in ("a","b")]
        self.write([turn("sample"),turn(blocks,uuid="result")])
        self.sync()
        store.add_entry(self.con,"why","source","proof",event_ids=["claude:a:2"])
        blocks[-1]["tool_use_id"]="unrelated"
        self.write([turn("sample"),turn(blocks,uuid="result")])
        self.sync(failed=1)
        self.assertEqual(self.query("SELECT event_id FROM entry_events"),[("claude:a:2",)])

    def test_rc13_claude_ownership(self):
        first=turn("original",sessionId="session-a")
        self.write([first])
        self.sync()
        foreign=turn("foreign",sessionId="session-b")
        for rows in ([first,foreign],[foreign],[turn("id missing")]):
            self.write(rows)
            self.sync(failed=1)
            self.assertFalse(search.search_events(self.con,"foreign"))
            self.assertEqual(len(search.search_events(self.con,"original")),1)
        self.write([first,turn("added",sessionId="session-a")])
        self.sync()
        self.assertEqual(len(search.search_events(self.con,"added")),1)

    def test_rc13_subagent_declares_parent(self):
        name="folder/parent/subagents/agent-one.jsonl"
        self.write([turn("valid",sessionId="parent")],name)
        self.sync()
        self.write([turn("different",sessionId="wrong")],name)
        self.sync(failed=1)
        self.assertEqual(len(search.search_events(self.con,"valid")),1)

    def test_rc13_partial_fork_identifiers(self):
        for field in ("forked_from_id","parent_thread_id"):
            head=dict(id="child",subagent_history_start_ordinal=3,**{field:"parent"})
            rows=[dict(type="session_meta",payload=head),
                  dict(type="event_msg",payload=dict(type="thread_settings_applied",thread_id="parent")),
                  dict(type="event_msg",payload=dict(type="user_message",message="mixed"))]
            self.write(rows,"rollout-a.jsonl")
            self.sync("codex",failed=1)
            self.assertFalse(search.search_events(self.con,"mixed"))
            rows[1]["payload"]["thread_id"]="child"
            rows[2]["payload"]["message"]="local"
            self.write(rows,"rollout-a.jsonl")
            self.sync("codex")
            self.assertEqual(len(search.search_events(self.con,"local")),1)
            head.update(parent_thread_id="parent",forked_from_id="different")
            self.write(rows,"rollout-a.jsonl")
            self.sync("codex",failed=1)

    def test_rc13_legacy_unverified_reference(self):
        rows=[dict(type="event_msg",payload=dict(type="user_message",message="sample")),
              dict(type="response_item",payload=dict(type="function_call_output",
                    id="result",call_id="c",output="same"))]
        self.write(rows,"rollout-a.jsonl")
        self.sync("codex")
        with self.con:
            self.con.execute("UPDATE events SET meta=NULL WHERE kind='tool_result'")
        store.add_entry(self.con,"why","source","proof",event_ids=["codex:a:2"])
        self.write(rows+[rows[0]],"rollout-a.jsonl")
        self.sync("codex",failed=1)
        self.assertEqual(self.query("SELECT meta,body FROM events JOIN entry_events USING(event_id)"),
                         [(None,"same")])


    def test_rc12_prefix_cannot_acquire_later_owner(self):
        rows = [dict(type="event_msg",payload=dict(type="user_message",message="earlier")),
                dict(type="session_meta",payload=dict(id="other"))]
        self.write(rows, "rollout-c.jsonl")
        self.sync("codex", failed=1)
        self.assertFalse(self.query("SELECT * FROM sessions"))

    def test_rc12_parent_setting_and_local_turns(self):
        def ev(t, **kw):
            return dict(type="event_msg", payload=dict(type=t, **kw))
        child = self.fork_log()[0]
        child["payload"].update(originator="codex_vscode",
            source={"subagent":{"thread_spawn":{"parent_thread_id":"parent"}}})
        settings = ev("thread_settings_applied",thread_id="parent")
        def run(t):
            return [ev("task_started", turn_id=t),
                    dict(type="turn_context",payload=dict(turn_id=t,cwd="/work/child")),
                    ev("user_message",message="quoted "+t),
                    ev("item_completed",turn_id=t,thread_id="child"), ev("task_complete")]
        def load(rows,fail):
            child["payload"]["subagent_history_start_ordinal"] = 1+len(rows)
            self.write([child]+rows,"rollout-c.jsonl")
            self.sync("codex", failed=fail)
        load([settings]+run("one"),1)
        load(run("one")+[settings]+run("two"),0)
        load(run("one")+[settings]+run("two")[:-2],1)
        self.assertEqual(len(search.search_events(self.con,"quoted two")),1)

    def test_rc12_missing_type_cannot_erase_answer(self):
        first = dict(type="event_msg",payload=dict(type="user_message",message="question"))
        answer = dict(type="response_item",payload=dict(type="message",role="assistant",
                      content=[dict(type="output_text",text="old answer")]))
        def load(row,fail):
            self.write([first,row],"rollout-a.jsonl")
            self.sync("codex",failed=fail)
        load(answer,0)
        for kind in ("event_msg","response_item"):
            for bad in ({},dict(type=" "),dict(type=None)):
                load(dict(type=kind,payload=bad),1)
                self.assertEqual(len(search.search_events(self.con,"old answer")),1)
        self.write([first,answer,dict(type="event_msg",payload=dict(type="new_kind"))],
                   "rollout-a.jsonl")
        self.sync("codex")
        self.assertEqual(self.query("SELECT kind FROM events WHERE seq=3"),[("event:new_kind",)])

    def test_rc12_tool_input_sources(self):
        rows = [dict(type="event_msg",payload=dict(type="user_message",message="sample"))]
        for kind,key,value in (("custom_tool_call","input","custom-value"),
                               ("function_call","arguments","function-value"),
                               ("local_shell_call","action",dict(command=["shell-value"]))):
            rows.append(dict(type="response_item",payload={"type":kind,"name":"demo",key:value}))
        self.write(rows,"rollout-a.jsonl")
        self.sync("codex")
        bodies=self.query("SELECT body FROM events WHERE kind='tool_use' ORDER BY seq")
        for row,term in zip(bodies,("custom-value","function-value","shell-value"),strict=True):
            self.assertIn(term,row[0])
            self.assertEqual(search.search_events(self.con,term),[])

    def test_rc12_pin_full_tool_input(self):
        def load(value,fail):
            self.write([dict(type="event_msg",payload=dict(type="user_message",message="sample")),
                        dict(type="response_item",payload=dict(type="custom_tool_call",
                             call_id="one",name="demo",input=value))],"rollout-a.jsonl")
            self.sync("codex",failed=fail)
        prefix="x"*4000
        load(prefix+"a",0)
        sql="SELECT event_id,body,truncated,meta FROM events WHERE kind='tool_use'"
        before=self.query(sql)
        self.assertEqual(before[0][2],1)
        self.assertTrue(before[0][1].endswith(prefix))
        store.add_entry(self.con,"why","proof","sample",event_ids=[before[0][0]])
        load(prefix+"b",1)
        self.assertEqual(self.query(sql),before)
        load("new",1)
        load(prefix+"a",0)
        self.assertEqual(self.query(sql),before)

    def test_rc12_legacy_tool_link_held(self):
        self.write([dict(type="event_msg",payload=dict(type="user_message",message="sample")),
                    dict(type="response_item",payload=dict(type="custom_tool_call",
                         name="demo",input="real input"))],"rollout-a.jsonl")
        self.sync("codex")
        with self.con:
            self.con.execute("UPDATE events SET body='[tool:demo] None',meta=NULL WHERE kind='tool_use'")
        eid=self.query("SELECT event_id FROM events WHERE kind='tool_use'")[0][0]
        store.add_entry(self.con,"why","old","manual",event_ids=[eid])
        self.sync("codex",failed=1)
        self.assertEqual(self.query("SELECT e.event_id,e.body FROM entry_events j JOIN events e USING(event_id)"),
                         [(eid,"[tool:demo] None")])

    def test_rc12_only_quote_visible_messages(self):
        thought=dict(type="thinking",thinking="draft")
        text=dict(type="text",text="visible answer")
        self.write(many("question")+[
            dict(type="assistant",message=dict(content=[thought,text])),
            dict(type="assistant",message=dict(content=[thought]))])
        self.sync()
        autoindex.autoindex(self.con,store)
        note=self.query("SELECT body FROM index_entries WHERE source='auto'")[0][0]
        self.assertIn("last-asst: visible answer",note)
        self.assertNotIn("draft",note)

    def test_rc12_read_opaque_provenance(self):
        for value in ("[]","null","bad",'"text"'):
            store.add_entry(self.con,"memo","new title","sample",provenance=value)
        self.assertEqual(len(search.recall(self.con,"sample")["entries"]),4)

    def test_rc11_legacy_tool_flag_with_manual_link(self):
        rows = self.fork_log() + [dict(type="response_item", timestamp="2026-01-01T00:00:00Z",
            payload=dict(type="function_call_output",id="tool",output="unchanged"))]
        self.write(rows,"rollout-child.jsonl")
        self.sync("codex")
        target = self.query("SELECT event_id FROM events WHERE kind='tool_result'")[0][0]
        store.add_entry(self.con,"why","proof","retained",session_id="codex:child",event_ids=[target])
        with self.con:
            self.con.execute("UPDATE events SET truncated=1 WHERE kind='tool_result'")
        self.sync("codex")
        self.assertEqual(self.query("SELECT event_id,body FROM entry_events JOIN events USING(event_id)"),
                         [(target,"unchanged")])
        rows[-1]["payload"]["output"] = "replacement"
        self.write(rows,"rollout-child.jsonl")
        self.sync("codex",failed=1)
        self.assertEqual(self.query("SELECT body FROM events WHERE kind='tool_result'"),[("unchanged",)])

    def test_rc11_evidence_survives_short_copy(self):
        rows = [turn("one", uuid="a"), turn("two", uuid="b")]
        self.write(rows)
        self.sync()
        previous = self.query("SELECT event_id, body FROM events ORDER BY seq")
        target = previous[1][0]
        store.add_entry(self.con, "why", "evidence", "keep", session_id="claude:a",
                        event_ids=(x for x in [target]))
        for bad in (rows[:1], [rows[0], turn("different", uuid="b")]):
            self.write(bad)
            self.sync(failed=1)
            self.assertEqual(self.query("SELECT event_id, body FROM events ORDER BY seq"), previous)
            self.assertEqual(search.search_events(self.con, "two")[0]["event_id"], target)
        self.write(rows+[turn("three",uuid="c")])
        self.sync()
        self.assertEqual(self.query("SELECT body FROM entry_events JOIN events USING(event_id)"), [("two",)])

    def test_rc11_link_creation_is_atomic(self):
        self.write([turn("one")])
        self.write([turn("two")], "other.jsonl")
        self.sync()
        for wrong in ("claude:a:2", "claude:other:1"):
            with self.assertRaises(ValueError):
                store.add_entry(self.con, "why", "check", "test", session_id="claude:a",
                                event_ids=["claude:a:1", wrong])
        self.write([turn("one"),turn("later")])
        self.sync()
        for table in ("entry_events","entries_fts","index_entries"):
            self.assertEqual(self.query("SELECT count(*) FROM "+table),[(0,)])

    def test_rc11_no_child_identity(self):
        for value in (None, "", "  "):
            rows = self.fork_log()
            rows[0]["payload"]["id"] = value
            self.write(rows, "rollout-child.jsonl")
            self.sync("codex",failed=1)
            self.assertFalse(self.query("SELECT * FROM sessions"))
        rows[0]["payload"].pop("id")
        rows[0]["payload"]["session_id"] = "child"
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")
        self.assertEqual(self.query("SELECT thread_id FROM sessions"),[("child",)])

    def test_rc11_same_turn_only(self):
        rows = self.fork_log(5)
        rows[0]["payload"].update(originator="codex_vscode",
            source={"subagent":{"thread_spawn":{"parent_thread_id":"parent"}}})
        rows[1:3] = [dict(type="event_msg",payload=dict(type="task_started",turn_id="T")),
                     dict(type="turn_context",payload=dict(cwd="/work/parent",turn_id="T")),
                     dict(type="event_msg",payload=dict(type="item_completed",thread_id="child",turn_id="T"))]
        name = "rollout-child.jsonl"
        self.write(rows,name)
        self.sync("codex",failed=1)
        rows[2]["payload"]["cwd"] = "/work/child"
        rows[3]["payload"]["turn_id"] = "other"
        self.write(rows,name)
        self.sync("codex",failed=1)
        rows[3]["payload"]["turn_id"] = "T"
        path = self.write(rows,name)
        self.sync("codex")
        before = self.query("SELECT event_id,parent_id FROM events ORDER BY seq")
        self.write(rows[:1]+[self.fork_log()[1]]+rows[1:],name)
        with self.assertRaises(ValueError):
            store.recover_codex_fork(self.con, path, session_id="codex:child", child="child", parent="parent", end=5)
        self.assertEqual(self.query("SELECT event_id,parent_id FROM events ORDER BY seq"),before)

    def test_rc11_distinct_nodes_with_unchanged_repeat(self):
        name = "rollout-child.jsonl"
        rows = self.fork_log(inherited="repeat", local="repeat")
        rows[2]["payload"]["id"] = "A"
        self.write(rows,name)
        self.sync("codex")
        old = search.search_events(self.con,"repeat")[0]["event_id"]
        rows[2]["payload"]["message"] = "changed"
        rows.append(dict(type="event_msg",payload=dict(type="user_message",message="repeat",id="C")))
        self.write(rows,name)
        self.sync("codex")
        ids = [r["event_id"] for r in search.search_events(self.con,"repeat")]
        self.assertIn(old,ids)
        self.assertEqual(len(ids),2)

    def test_rc11_old_open_prefix(self):
        name = "rollout-child.jsonl"
        rows = self.fork_log(None)
        rows.insert(3,dict(type="session_meta",payload=dict(id="child",cwd="/work/child")))
        self.write(rows,name)
        self.sync("codex")
        with self.con:
            self.con.execute("UPDATE events SET meta=NULL WHERE seq=1")
        self.write(rows[:4]+[self.fork_log(local="changed")[-1]],name)
        self.sync("codex",failed=1)
        self.write(rows+[self.fork_log(local="later")[-1]],name)
        self.sync("codex")
        self.assertTrue(search.search_events(self.con,"later"))

    def test_rc11_recovery_checks_directory(self):
        rows = self.fork_log(None)
        name = "rollout-child.jsonl"
        path = self.write(rows,name)
        self.sync("codex")
        with self.con:
            self.con.execute("UPDATE events SET meta=NULL WHERE seq=1")
        fixed = self.fork_log()
        fixed[0]["payload"]["cwd"] = "/work/elsewhere"
        self.write(fixed,name)
        with self.assertRaisesRegex(ValueError,"directory"):
            store.recover_codex_fork(self.con, path, session_id="codex:child", child="child", parent="parent", end=3)
        self.assertEqual(self.query("SELECT project FROM sessions"),[("child",)])


    def test_rc9_same_boundary_shift(self):
        name = "rollout-child.jsonl"
        rows = self.fork_log()
        self.write(rows, name)
        self.sync("codex")
        sql = "SELECT event_id,parent_id,body FROM events ORDER BY seq"
        before = self.query(sql)
        new = self.fork_log(local="extra record")[-1]
        for changed in (rows[:2]+[new]+rows[2:], rows[:2]+rows[3:]+[new]):
            self.write(changed, name)
            self.sync("codex", failed=1)
            self.assertEqual(self.query(sql), before)
            self.assertFalse(search.search_events(self.con, "parent text"))
            self.assertEqual(search.search_events(self.con, "child text")[0]["event_id"], before[-1][0])

    def test_rc9_node_moves_with_edit(self):
        rows = self.fork_log()
        rows[2]["payload"]["id"] = "stable"
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")
        changed = self.fork_log(inherited="new parent", local="edited child")
        changed[-1]["payload"]["id"] = "stable"
        self.write(changed, "rollout-child.jsonl")
        self.sync("codex", failed=1)
        self.assertTrue(search.search_events(self.con, "child text"))

    def test_rc9_missing_parent(self):
        for end in (99, 3, 2):
            rows = self.fork_log(end)
            self.write(rows[:1]+rows[2:], "rollout-child.jsonl")
            self.sync("codex", failed=1)
            self.assertFalse(self.query("SELECT * FROM sessions"))

    def test_rc9_broken_parent(self):
        rows = self.fork_log()
        p = self.write(rows, "rollout-child.jsonl")
        p.write_text("\n".join([json.dumps(rows[0]), "{", json.dumps(rows[2]),
                                json.dumps(rows[3])]), encoding="utf8")
        self.sync("codex", failed=1)
        self.assertFalse(self.query("SELECT * FROM sessions"))

    def test_rc9_headerless_subagent(self):
        rows = self.fork_log()
        rows[0]["payload"]["source"] = {"subagent": {"thread_spawn": {}}}
        rows[0]["payload"]["originator"] = "codex_vscode"
        rows[1] = dict(type="event_msg", payload=dict(type="task_started"))
        self.write(rows[:3], "rollout-child.jsonl")
        self.sync("codex", failed=1)
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex", failed=1)


    def test_rc10_bad_first(self):
        rows = self.fork_log()
        file = self.write(rows, "rollout-child.jsonl")
        file.write_text("{\n" + "\n".join(map(json.dumps, rows[1:])), encoding="utf8")
        self.sync("codex", failed=1)
        self.assertFalse(self.query("SELECT * FROM sessions"))
        self.write(rows, file.name)
        self.sync("codex")
        self.assertFalse(search.search_events(self.con, "parent text"))

    def test_rc10_boundary_loss(self):
        name = "rollout-child.jsonl"
        self.write(self.fork_log()[:3], name)
        self.sync("codex")
        self.write(self.fork_log(None), name)
        self.sync("codex", failed=1)
        self.assertEqual(self.query("SELECT n_events FROM sessions"), [(3,)])
        self.write(self.fork_log(), name)
        self.sync("codex")
        self.assertTrue(search.search_events(self.con, "child text"))

    def test_rc10_open_append(self):
        rows = self.fork_log(None)
        self.write(rows[:3], "rollout-child.jsonl")
        self.sync("codex")
        self.write(rows[:3]+[rows[2],rows[0],rows[3]], "rollout-child.jsonl")
        self.sync("codex")
        self.assertTrue(search.search_events(self.con, "child text"))
        self.assertFalse(search.search_events(self.con, "parent text"))

    def test_rc10_distinct_nodes(self):
        rows = self.fork_log()
        rows[2]["payload"]["id"] = "A"
        rows[3]["payload"]["id"] = "B"
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")
        rows[2]["payload"]["message"] = "edited"
        rows.append(dict(type="event_msg", payload=dict(type="user_message", id="C",
                                                       message="parent text")))
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")
        self.assertEqual(self.query("SELECT node_id FROM events WHERE body='parent text'"), [("C",)])

    def test_rc10_vscode_evidence(self):
        rows = self.fork_log()
        rows[0]["payload"].update(originator="codex_vscode",
            source={"subagent":{"thread_spawn":{"parent_thread_id":"parent"}}})
        del rows[1]
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex", failed=1)
        rows[1] = dict(type="event_msg", payload=dict(type="item_completed",thread_id="parent"))
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex", failed=1)
        rows[1]["payload"]["thread_id"] = "child"
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex", failed=1)
        rows[1:1] = [dict(type="event_msg", payload=dict(type="task_started")),
                     dict(type="turn_context", payload={})]
        rows[0]["payload"]["subagent_history_start_ordinal"] = len(rows)
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex", failed=1)
        rows[2]["payload"]["cwd"] = "/work/child"
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")


    def test_rc8_fork_blank_line_numbers(self):
        rows = self.fork_log()
        rows.extend([rows[-1]] * 19)
        p = self.write(rows, "rollout-child.jsonl")
        p.write_text("\n \t\n".join(map(json.dumps, rows)), encoding="utf8")
        self.sync("codex")
        self.assertEqual(self.query("SELECT src_line,parent_id FROM events WHERE seq IN (3,4) ORDER BY seq"),
                         [(5,"parent"),(7,None)])
        self.assertFalse(search.search_events(self.con,"parent text"))
        self.assertFalse(search.search_events(self.con,"pa"))
        autoindex.autoindex(self.con,store)
        self.assertEqual(self.query("SELECT title FROM index_entries"),[("child text",)])

    def test_rc8_fork_dates(self):
        rows = self.fork_log(4)
        rows.insert(3, dict(type="event_msg",payload=dict(type="agent_message",message="more history")))
        rows[1]["timestamp"] = "2024-01-01T00:00:00Z"
        rows[2]["timestamp"] = "2025-06-01T00:00:00Z"
        rows[3]["timestamp"] = "2027-01-01T00:00:00Z"
        rows[4]["timestamp"] = "2026-12-17T05:00:00Z"
        self.write(rows + [rows[4]]*19,"rollout-child.jsonl")
        self.sync("codex")
        self.assertEqual(self.query("SELECT started_at,ended_at FROM sessions"),
                         [(rows[4]["timestamp"], rows[4]["timestamp"])])
        self.assertEqual(autoindex.autoindex(self.con,store,since="2026-01-01")[0],1)

    def test_rc8_changed_boundary(self):
        name = "rollout-child.jsonl"
        file = self.write(self.fork_log(), name)
        self.sync("codex")
        before = self.query("SELECT event_id,parent_id,body FROM events ORDER BY seq")
        for moved in (False,True):
            if moved:
                target = self.root/"archive"/name
                target.parent.mkdir()
                file.rename(target)
                name = "archive/" + name
            for end in (2,4,99):
                self.write(self.fork_log(end), name)
                self.sync("codex",failed=1)
                self.assertEqual(self.query("SELECT event_id,parent_id,body FROM events ORDER BY seq"),before)
        self.write(self.fork_log(), name)
        self.sync("codex")
        self.assertEqual(self.query("SELECT path FROM sessions"),[(str(target.resolve()),)])

    def test_rc8_fork_identity(self):
        name = "rollout-child.jsonl"
        for node in (None, "same-node"):
            rows = self.fork_log(inherited="repeat", local="repeat")
            for row in rows[2:]:
                row["payload"]["id"] = node
            self.write(rows, name)
            self.sync("codex")
            child = search.search_events(self.con,"repeat")[0]["event_id"]
            old = self.query("SELECT event_id FROM events WHERE seq=3")[0][0]
            rows[2]["payload"]["message"] = "edited"
            self.write(rows, name)
            self.sync("codex")
            self.assertEqual(search.search_events(self.con,"repeat")[0]["event_id"],child)
            self.assertFalse(self.con.execute("SELECT 1 FROM events WHERE event_id=?",(old,)).fetchone())

    def test_rc8_unknown_boundary(self):
        rows = self.fork_log(77)
        self.write(rows,"rollout-child.jsonl")
        self.sync("codex",failed=1)
        self.assertEqual(self.query("SELECT count(*) FROM sessions"),[(0,)])
        rows = self.fork_log()
        p = self.write(rows,"rollout-child.jsonl")
        p.write_text("\n".join([json.dumps(rows[0]),json.dumps(rows[1]),"{bad",
                                json.dumps(rows[2]),json.dumps(rows[3])]), encoding="utf8")
        self.sync("codex",failed=1)
        self.assertEqual(self.query("SELECT count(*) FROM sessions"),[(0,)])

    def test_rc8_legacy_fork_ids(self):
        rows = self.fork_log(inherited="repeat",local="repeat")
        self.write(rows,"rollout-child.jsonl")
        self.sync("codex")
        ids = self.query("SELECT event_id FROM events ORDER BY seq")
        with self.con:
            self.con.execute("UPDATE events SET parent_id=NULL,meta=NULL")
        self.sync("codex")
        self.assertEqual(self.query("SELECT event_id FROM events ORDER BY seq"),ids)
        self.assertEqual(search.search_events(self.con,"repeat")[0]["event_id"],ids[3][0])

    def test_history_only_and_metadata(self):
        # No child utterance. Keep source rows, but no inherited search hit.
        rows = [dict(type="session_meta", payload=dict(id="child", parent_thread_id="parent",
                      forked_from_id="parent", subagent_history_start_ordinal=3, cwd="/home/child")),
                dict(type="session_meta",payload=dict(id="parent",cwd="/other")),
                dict(type="event_msg",payload=dict(type="user_message",message="parent-only",id="id")),
                dict(type="response_item",payload=dict(type="agent_message",author="a",recipient="b",
                     content=[dict(type="input_text",text="metadata")])),
                dict(type="response_item",payload=dict(id="tool",type="function_call_output",output="same"))]
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")
        self.assertEqual(self.query("SELECT count(*) FROM events"), [(5,)])
        self.assertFalse(search.search_events(self.con,"parent-only"))
        with self.con:
            self.con.execute("UPDATE events SET truncated=1 WHERE kind='tool_result'")
        self.sync("codex")
        self.assertEqual(self.query("SELECT body FROM events WHERE kind='tool_result'"), [("same",)])
        rows[-1]["payload"]["output"]="different"
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex", failed=1)
        self.assertEqual(self.query("SELECT body FROM events WHERE kind='tool_result'"), [("same",)])
        rows[-1]["payload"]["output"]="same"
        rows.append(dict(type="event_msg",payload=dict(type="user_message",message="child-only")))
        self.write(rows, "rollout-child.jsonl")
        self.sync("codex")
        self.assertEqual(len(search.search_events(self.con,"child-only")),1)
        self.write(rows[:-1], "rollout-child.jsonl")
        self.sync("codex", failed=1)
        self.assertEqual(len(search.search_events(self.con,"child-only")),1)

    def test_linked_fork(self):
        def header(t, **more):
            return dict(type="session_meta", payload=dict(id=t, cwd="/work/" + t, **more))
        def text(s):
            return dict(type="event_msg", payload=dict(type="user_message", message=s))

        file = "rollout-child.jsonl"
        start = header("child", parent_thread_id="parent", forked_from_id="parent",
                       subagent_history_start_ordinal=3)
        rows = [start, header("parent"), text("inherited XY"), text("child message")]
        self.write(rows + [text("other")] * 20, file)
        self.sync("codex")
        self.assertEqual(self.query("SELECT thread_id,project,parent_session FROM sessions"),
                         [("child","child","parent")])
        self.assertEqual(self.query("SELECT src_line,parent_id FROM events WHERE body='inherited XY'"),
                         [(3, "parent")])
        for term in ("inherited", "XY"):
            self.assertFalse(search.search_events(self.con, term))
        local = search.search_events(self.con, "child message", project="child")[0]
        self.assertEqual(local["src_line"], 4)
        self.assertNotIn("inherited", " ".join(search.spine(self.con, "codex:child")))
        autoindex.autoindex(self.con, store)
        self.assertEqual(self.query("SELECT title FROM index_entries"), [("child message",)])
        self.write(rows + [text("other")] * 20 + [text("appended")], file)
        self.sync("codex")
        self.assertEqual(len(search.search_events(self.con, "appended")), 1)
        self.assertEqual(search.search_events(self.con, "child message")[0]["event_id"], local["event_id"])
        self.write(rows + [header("parent"),text("foreign")], file)
        self.sync("codex",failed=1)
        self.assertFalse(search.search_events(self.con,"foreign"))

    def test_invalid_header_or_role(self):
        file = "rollout-first.jsonl"
        original = [dict(type="session_meta",payload=dict(id="first")),
                    dict(type="event_msg",payload=dict(type="user_message",message="original"))]
        self.write(original,file)
        self.sync("codex")
        for extra in (dict(parent_thread_id=0), dict(cwd=[]), dict(forked_from_id=12)):
            self.write(original + [dict(type="session_meta",payload=dict(id="second",**extra)),
                                  dict(type="event_msg",payload=dict(type="user_message",message="foreign"))],file)
            self.sync("codex",failed=1)
            self.assertFalse(search.search_events(self.con,"foreign"))
        for kwargs in ({},{"role":""},{"role":"   "}):
            self.write([original[0],dict(type="response_item",payload=dict(
                type="message",content=[dict(type="input_text",text="anonymous")],**kwargs))],file)
            self.sync("codex",failed=1)
            self.assertEqual(len(search.search_events(self.con,"original")),1)
            self.assertFalse(search.search_events(self.con,"anonymous"))

    def test_archive_known_truncation(self):
        start = [dict(type="session_meta",payload=dict(id="known"))]
        lines = [dict(type="event_msg",payload=dict(type="user_message",message=s))
                 for s in ("earlier","latest","appended")]
        p = self.write(start+lines[:2],"rollout-known.jsonl")
        self.sync("codex")
        dest = self.root/"archive"/p.name
        dest.parent.mkdir()
        p.rename(dest)
        self.write(start+lines[:1],"archive/"+p.name)
        self.sync("codex",failed=1)
        self.assertEqual(len(search.search_events(self.con,"latest")),1)
        self.write(start+lines,"archive/"+p.name)
        self.sync("codex")
        self.assertEqual(search.search_events(self.con,"appended")[0]["src_path"],str(dest.resolve()))

    def test_fraction_lengths(self):
        from lammemory.normalize import time_key
        epoch = time_key("2026-01-01T00:00:00Z")
        for f in ("1","12","123","1234","12345","123456","1234567","123456789"):
            self.assertEqual(time_key("2026-01-01T09:00:00."+f+"+09:00"),epoch+int(f[:6].ljust(6,"0")))
        self.assertIsNone(time_key("2026-01-01T09:00:00.Z"))

    def test_limit_skips_unquotable(self):
        self.write([turn("x",timestamp="2026-04-01")] * 22)
        self.write([turn("z",timestamp="2026-03-01")] * 22, "b.jsonl")
        self.write(many("march","2026-02-01"),"c.jsonl")
        self.write(many("older"),"d.jsonl")
        self.sync()
        for expected in ("march-0","older-0"):
            self.assertEqual(autoindex.autoindex(self.con,store,limit=1)[0],1)
            self.assertIn((expected,),self.query("SELECT title FROM index_entries"))
        self.assertEqual(autoindex.autoindex(self.con,store,limit=1)[0],0)

    def test_show_one_snapshot(self):
        import lam
        from types import SimpleNamespace
        self.write([turn("before1"),turn("before2")])
        self.sync()
        event_id = self.query("SELECT event_id FROM events WHERE seq=1")[0][0]
        reader = self.con
        with closing(store.connect(self.path)) as writer:
            def update():
                self.write([turn("after1"),turn("after2")])
                with redirect_stdout(StringIO()):
                    ingest.sync(writer, "claude", self.root, force=True)
            class Interleave:
                def execute(self,sql,*args):
                    if "BETWEEN" in sql:
                        update()
                    return reader.execute(sql,*args)
            output = StringIO()
            with redirect_stdout(output):
                lam.cmd_show(SimpleNamespace(event_id=event_id,context=1),Interleave())
            self.assertIn("before2",output.getvalue())
            self.assertNotIn("after",output.getvalue())
            self.assertTrue(search.search_events(reader,"after2"))

    def test_tool_only_claude_keeps_conversation(self):
        self.write([turn("original message")])
        self.sync()
        store.add_entry(self.con, "memo", "retain", "note", session_id="claude:a")
        before = self.query("SELECT event_id,body FROM events")
        call = {"type": "tool_use", "name": "example", "input": {}}
        for blocks in ([call], [{"type": "tool_result", "content": "done"}],
                       [{"type": "thinking", "thinking": "planning"}, call]):
            self.write([{"type": "assistant", "message": {"content": blocks}}])
            self.sync(failed=1)
            self.assertEqual(self.query("SELECT event_id,body FROM events"), before)
            self.assertEqual(len(search.search_events(self.con, "original")), 1)
        self.write([turn([call, {"type": "text", "text": "updated message"}])])
        self.sync()
        self.assertEqual(len(search.search_events(self.con, "updated")), 1)
        self.assertEqual(self.query("SELECT body FROM index_entries"), [("note",)])

    def test_tool_only_codex_keeps_conversation(self):
        name = "rollout-protect.jsonl"
        self.write([dict(type="event_msg", payload=dict(type="user_message", message="original"))], name)
        self.sync("codex")
        for payload in [dict(type="function_call", arguments="data"),
                        dict(type="function_call_output", output="result"),
                        dict(type="reasoning", summary=[dict(text="planning")]),
                        dict(type="message", role="developer", content=[dict(text="instruction")])]:
            self.write([dict(type="response_item", payload=payload)], name)
            self.sync("codex", failed=1)
            self.assertEqual(len(search.search_events(self.con, "original")), 1)

    def test_mixed_threads_are_isolated(self):
        def meta(key, thread):
            return {"type": "session_meta", "payload": {key: thread, "cwd": "/app/" + thread}}

        def msg(text):
            return dict(type="event_msg", payload=dict(type="user_message", message=text))

        name = "rollout-check.jsonl"
        first = [meta("id", "one"), msg("original")]
        mixed = first + [meta("session_id", "two"), msg("foreign")]
        self.write(mixed, name)
        self.write([msg("independent")], "rollout-good.jsonl")
        self.sync("codex", failed=1)
        self.assertEqual(self.query("SELECT session_id FROM sessions"), [("codex:good",)])
        self.write(first, name)
        self.sync("codex")
        store.add_entry(self.con, "memo", "title", "note", session_id="codex:check")
        self.write(first + [meta("id", "two"), msg("foreign")], name)
        self.sync("codex", failed=1)
        self.assertEqual(self.query("SELECT thread_id,project,body FROM sessions "
                                    "JOIN index_entries USING(session_id)"), [("one", "one", "note")])
        self.assertEqual(len(search.search_events(self.con, "original")), 1)
        self.assertFalse(search.search_events(self.con, "foreign"))
        self.write(first + [meta("session_id", "one"), msg("appended")], name)
        self.sync("codex")
        self.assertEqual(len(search.search_events(self.con, "appended")), 1)

    def test_foreign_db_and_missing_path(self):
        p = self.root / "other.db"
        with self.assertRaises(sqlite3.Error):
            store.connect(p, readonly=True)
        self.assertFalse(p.exists())
        with closing(sqlite3.connect(p)) as other:
            other.execute("CREATE TABLE example(id INTEGER)")
        before = p.read_bytes()
        for readonly in (False, True):
            with self.assertRaises(ValueError):
                store.connect(p, readonly=readonly)
        self.assertEqual(p.read_bytes(), before)
        with closing(store.connect(self.path, readonly=True)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("CREATE TABLE unexpected(value TEXT)")

    def test_notes_and_literals(self):
        for kind in ("decision", "decision", "rejected"):
            store.add_entry(self.con, kind, kind, "shared")
        found = search.recall(self.con, "shared")["entries"]
        self.assertCountEqual([r["kind"] for r in found], ["decision", "decision", "rejected"])
        self.assertEqual(len({r["entry_id"] for r in found}), 3)
        for q in ("_", "%", "sha_ed"):
            self.assertEqual(search.search_entries(self.con, q), [])
        with self.assertRaises(ValueError):
            store.add_entry(self.con, "memo", "t", "b", session_id="missing")
        self.write([turn("abc"), turn("20%"), turn("a_b")])
        self.sync()
        for q in ("_", "%"):
            self.assertEqual(len(search.search_events(self.con, q)), 1)

    def test_repeated_turns_and_tool_limits(self):
        event = {"type": "event_msg", "payload": {"type": "user_message", "message": "again"}}
        reply = {"type": "event_msg", "payload": {"type": "agent_message", "message": "again"}}
        self.write([event, event, reply,
                    {"type": "response_item", "payload": {"type": "function_call_output",
                                                          "output": "z" * 21000}}],
                   "rollout-test.jsonl")
        self.sync("codex")
        self.assertEqual(len(search.search_events(self.con, "again")), 3)
        self.assertEqual(self.query("SELECT truncated FROM events WHERE kind='tool_result'"), [(1,)])

    def test_text_mixed_with_tools(self):
        self.write([turn([{"type": "text", "text": "first plan"},
                          {"type": "tool_use", "input": {"command": "qq-hidden"}}]),
                    turn([{"type": "tool_result", "content": "output"},
                          {"type": "text", "text": "second plan"}])])
        self.sync()
        for q in ("pl", "plan"):
            self.assertEqual(len(search.search_events(self.con, q)), 2)
        for q in ("qq", "qq-hidden"):
            self.assertEqual(search.search_events(self.con, q), [])

    def test_damage_preserves_previous_session(self):
        self.write([turn("retained")])
        self.sync()
        self.write([turn("partial"), turn([{"type": "text", "text": 42}]), turn(chr(0xd800))])
        self.write([turn("other")], "b.jsonl")
        self.sync(failed=1)
        self.assertEqual(self.query("SELECT body FROM events ORDER BY body"), [("other",), ("retained",)])
        self.write([turn("partial"), turn("complete")])
        self.sync()
        self.assertEqual(search.search_events(self.con, "retained"), [])

    def test_ambiguous_name_does_not_stop_other_files(self):
        self.write([turn("first")])
        self.write([turn("second")], "sub/a.jsonl")
        self.write([turn("last")], "z.jsonl")
        self.sync(failed=1)
        self.assertEqual(self.query("SELECT body FROM events ORDER BY body"), [("first",), ("last",)])

    def test_filtered_rebuild_and_rollback(self):
        self.write(many("old"))
        self.write(many("new", "2026-02-01T00:00:00Z"), "b.jsonl")
        self.sync()
        autoindex.autoindex(self.con, store)
        sql = "SELECT entry_id, session_id FROM index_entries ORDER BY session_id"
        before = self.query(sql)
        self.assertEqual(len(before), 2)
        for options in ({"limit": 1}, {"since": "2026-02-01"}):
            autoindex.autoindex(self.con, store, rebuild=True, **options)
            self.assertEqual(self.query(sql)[0], before[0])
            self.assertEqual(len(self.query(sql)), 2)
        saved = self.query(sql)
        self.con.execute("CREATE TRIGGER fail BEFORE INSERT ON index_entries "
                         "BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            autoindex.autoindex(self.con, store, rebuild=True)
        self.assertEqual(self.query(sql), saved)
        self.assertEqual(len(search.search_entries(self.con, "old-0")), 1)

    def test_interleaved_sync(self):
        self.write(many("old"))
        self.sync()
        original = autoindex.build_entry
        with closing(store.connect(self.path)) as other:
            def overlap(con, row):
                quote = original(con, row)
                if "old-0" in quote[0]:
                    self.write(many("new"))
                    with redirect_stdout(StringIO()):
                        ingest.sync(other, "claude", self.root, force=True)
                return quote
            with patch.object(autoindex, "build_entry", overlap):
                autoindex.autoindex(self.con, store)
        self.assertEqual(self.query("SELECT title FROM index_entries"), [("new-0",)])

    def test_stable_ids_and_time(self):
        a = turn("clockA", uuid="a", timestamp="2026-01-01T10:00:00+09:00")
        b = turn("clockB", uuid="b", timestamp="2026-01-01T04:00:00Z")
        self.write([a, b])
        self.sync()
        self.assertEqual(search.search_events(self.con, "clock", limit=1)[0]["body"], "clockB")
        self.assertEqual(search.status(self.con)["span"][1], b["timestamp"])
        self.write([turn("insert"), a, b])
        self.sync()
        self.assertEqual(self.query("SELECT body FROM events WHERE event_id='claude:a:2'"), [("clockB",)])
        self.write([turn("replacement")])
        self.sync()
        self.assertEqual(self.query("SELECT body FROM events WHERE event_id='claude:a:2'"), [])
        self.assertEqual(self.query("SELECT count(*) FROM fts_lookup"), [(1,)])
        self.assertEqual(self.query("PRAGMA integrity_check"), [("ok",)])

    def test_legacy_schema_upgrade(self):
        path = self.root / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(store.SCHEMA)
            db.execute("INSERT INTO events_fts(body,event_id) VALUES('old','claude:a:1')")
            db.execute("INSERT INTO sessions(session_id,path,source) VALUES(?,?,?)",
                       ("claude:a", str(self.root / "a.jsonl"), "claude"))
            db.execute("INSERT INTO events(event_id,session_id,seq,body) VALUES('claude:a:1','claude:a',1,'old')")
            db.commit()
        with closing(store.connect(path, readonly=True)) as db:
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], 0)
        self.write([turn("new")])
        with closing(store.connect(path)) as db, redirect_stdout(StringIO()):
            self.assertEqual(ingest.sync(db, "claude", self.root, force=True), 0)
            self.assertEqual(db.execute("SELECT body FROM events_fts").fetchall()[0][0], "new")
            self.assertEqual(db.execute("SELECT count(*) FROM events_fts").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM fts_lookup").fetchone()[0], 1)

    def test_append_past_old_damage(self):
        for source, filename in (("claude", "a.jsonl"), ("codex", "rollout-extra.jsonl")):
            with self.subTest(source=source):
                def record(text):
                    if source == "claude":
                        return turn(text)
                    return {"type": "event_msg", "payload": {"type": "user_message", "message": text}}

                first = record(source + " before")
                path = self.write([first], filename)
                with path.open("a", encoding="utf8") as f:
                    f.write("{broken\n")
                self.sync(source)
                key = search.search_events(self.con, source + " before")[0]["event_id"]
                for text in ("later", "again"):
                    with path.open("a", encoding="utf8") as f:
                        f.write(json.dumps(record(source + " " + text)) + "\n")
                    self.sync(source)
                self.assertEqual(search.search_events(self.con, source + " later")[0]["src_line"], 3)
                self.assertEqual(len(search.search_events(self.con, source + " again")), 1)
                self.assertEqual(search.search_events(self.con, source + " before")[0]["event_id"], key)
                self.write([None, record("unrelated"), record("other"), record("longer"),
                            record("more")], filename)
                self.sync(source, failed=1)
                self.assertEqual(len(search.search_events(self.con, source + " before")), 1)
                self.assertEqual(search.search_events(self.con, "unrelated"), [])

    def test_mixed_message_references_follow_prose(self):
        def mixed(*texts):
            blocks = []
            for text in texts:
                if blocks:
                    blocks.append({"type": "tool_use", "name": "demo", "input": {}})
                blocks.append({"type": "text", "text": text})
            self.write([dict(type="assistant", uuid="one-message", message={"content": blocks})])
            self.sync()
            return {body: eid for eid, body in self.query(
                "SELECT event_id,body FROM events WHERE kind='message'")}

        start = mixed("alpha", "beta")
        inserted = mixed("inserted", "alpha", "beta")
        self.assertEqual(start["alpha"], inserted["alpha"])
        self.assertEqual(start["beta"], inserted["beta"])
        self.assertNotIn(inserted["inserted"], start.values())
        reordered = mixed("beta", "alpha")
        self.assertEqual(start, reordered)
        edited = mixed("beta", "different")
        self.assertEqual(edited["beta"], start["beta"])
        self.assertNotIn(start["alpha"], edited.values())

    def test_thread_binding(self):
        def load(thread, text, fail=0):
            self.write([{"type":"session_meta","payload":{"id":thread}},
                        {"type":"event_msg","payload":{"type":"user_message","message":text}}],
                       "rollout-same.jsonl")
            self.sync("codex", failed=fail)
        load("first","original")
        store.add_entry(self.con,"decision","old note","keep",session_id="codex:same")
        load("second","other thread",1)
        self.assertEqual(self.query("SELECT thread_id,body FROM sessions JOIN index_entries USING(session_id)"),
                         [("first","keep")])
        self.assertEqual(len(search.search_events(self.con,"original")),1)
        load("first","normal update")
        self.assertEqual(len(search.search_events(self.con,"normal")),1)

    def test_late_writer(self):
        self.write([turn("base")])
        self.sync()
        self.write([turn("base"),turn("middle")])
        original = store.replace_session
        with closing(store.connect(self.path)) as b:
            def commit_first(con,meta,events):
                if con is self.con:
                    self.write([turn("base"),turn("middle"),turn("latest")])
                    self.assertEqual(ingest.sync(b,"claude",self.root),0)
                return original(con,meta,events)
            with patch.object(store,"replace_session",commit_first):
                self.sync(failed=1)
        self.assertEqual(len(search.search_events(self.con,"latest")),1)

    def test_recall_snapshot(self):
        self.write(many("policyOLD"))
        self.sync()
        autoindex.autoindex(self.con,store)
        original=search.search_events
        with closing(store.connect(self.path)) as other:
            def overlap(*args, **kwargs):
                self.write(many("policyNEWVALUE"))
                meta, events=ingest.normalize.parse_claude(str(self.root/"a.jsonl"))
                store.replace_session(other,meta,events)
                return original(*args,**kwargs)
            with patch.object(search,"search_events",overlap):
                r=search.recall(self.con,"policy",1)
        self.assertIn("OLD",r["entries"][0]["title"])
        self.assertIn("OLD",r["events"][0]["snippet"])
        self.assertIn("NEW",search.recall(self.con,"policy")["events"][0]["snippet"])
        self.assertFalse(self.con.in_transaction)

    def test_literal_tags(self):
        literal="Example </env> precedes <env>."
        self.write([turn(literal)]+many("quoted"))
        self.sync()
        self.assertEqual(autoindex.autoindex(self.con,store)[0],1)
        self.assertEqual(self.query("SELECT title FROM index_entries"),[(literal,)])
        self.assertEqual(autoindex._strip_wrappers("<env>noise</env> text"),"text")

    def test_unsorted_span(self):
        first="2026-01-01T02:00:00+01:00"
        last="2026-01-01T01:30:00Z"
        self.write([turn("later",timestamp=last),turn("earlier",timestamp=first)])
        self.sync()
        self.assertEqual(tuple(search.status(self.con)["span"]),(first,last))

    def test_fractional_order(self):
        self.write([turn("clock new",timestamp="2026-01-01T00:00:00.000400Z"),
                    turn("clock old",timestamp="2026-01-01T00:00:00.000100Z")])
        self.sync()
        self.assertEqual(search.search_events(self.con,"clock",limit=1)[0]["body"],"clock new")

    def test_nul_text(self):
        self.write([turn("head"+chr(0)+"hiddenphrase")])
        self.sync()
        store.add_entry(self.con,"memo","sample","head"+chr(0)+"hiddenphrase")
        for q in ("hi","hiddenphrase"):
            self.assertEqual(len(search.search_events(self.con,q)),1)
            self.assertEqual(len(search.search_entries(self.con,q)),1)

    def test_archive_path(self):
        def row(s):
            return {"type":"event_msg","payload":{"type":"user_message","message":s}}
        source=self.write([row("original")],"rollout-item.jsonl")
        self.sync("codex")
        dest=self.root/"archive"/source.name
        dest.parent.mkdir()
        source.rename(dest)
        self.sync("codex")
        self.assertEqual(search.search_events(self.con,"original")[0]["src_path"],str(dest.resolve()))
        dest.rename(source)
        self.write([row("unrelated")],source.name)
        self.sync("codex",failed=1)
        self.assertEqual(len(search.search_events(self.con,"original")),1)

    def test_blank_replacement(self):
        self.write([turn("must retain"),turn("other")])
        self.sync()
        self.write([turn([{"type":"text","text":""}]),turn("other")])
        self.sync(failed=1)
        self.assertEqual(len(search.search_events(self.con,"must retain")),1)
        def cx(text):
            return {"type":"event_msg","payload":{"type":"user_message","message":text}}
        self.write([cx("keep codex"),cx("ok")],"rollout-test.jsonl")
        self.sync("codex")
        bad={"type":"response_item","payload":{"type":"message","role":"user","content":[{}]}}
        self.write([bad,cx("ok")],"rollout-test.jsonl")
        self.sync("codex",failed=1)
        self.assertEqual(len(search.search_events(self.con,"keep codex")),1)


class AsyncDeliveryTests(unittest.TestCase):
    """Synthetic examples of the supported Codex delivery format."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "rollout-example.jsonl"
        self.con = store.connect(self.path.with_suffix(".db"))
        self.addCleanup(self.con.close)
        self.rows = [self.row("session_meta", id="local")] + self.delivery()

    @staticmethod
    def row(kind, **payload):
        return dict(type=kind, payload=payload, timestamp="2026-01-01T00:00:00Z")

    def delivery(self, turn="one", owner="local", key="first", notice=False):
        text = "非同期の確認\n- 選択肢甲\n- 選択肢乙"
        extra = {"questions": [dict(title="非同期の確認", options=["選択肢甲", "選択肢乙"])]}
        if notice:
            text, extra = "通知のみ", {}
        args = extra or {"message": text}
        return [
            self.row("event_msg", type="task_started", turn_id=turn),
            self.row("turn_context", turn_id=turn),
            self.row("response_item", type="function_call", status="completed", id="fc-" + key,
                     name="send_message_to_user_async" if notice else "request_user_input_async",
                     call_id="call-" + key, arguments=json.dumps(args, ensure_ascii=False),
                     internal_chat_message_metadata_passthrough=dict(turn_id=turn, private="内部秘密")),
            self.row("event_msg", type="item_completed", thread_id=owner, turn_id=turn,
                     item=dict(id=key, type="AgentMessage", phase="final_answer", delivery="async",
                               content=[dict(type="Text", text=text)], **extra)),
        ]

    def parse(self):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf8")
        return normalize.parse_codex(str(self.path))

    def sync(self):
        meta, events = self.parse()
        store.replace_session(self.con, meta, events)

    def hits(self, q="非同期"):
        return search.search_events(self.con, q)

    def test_question_notice_and_filters(self):
        self.rows += self.delivery("two", key="second", notice=True)
        self.sync()
        for term in ("非同期", "選択肢乙", "通知", "通知のみ"):
            self.assertEqual([r["actor"] for r in self.hits(term)], ["assistant"])
            self.assertEqual(len(search.recall(self.con, term)["events"]), 1)
            self.assertFalse(search.search_events(self.con, term, source="claude"))
            self.assertFalse(search.search_events(self.con, term, project="other"))
        for term in ("内部秘密", "request_user_input_async", "options", "call-first", "秘密"):
            self.assertFalse(self.hits(term))

    def test_duplicate_completion(self):
        self.rows.append(self.rows[-1])
        self.sync()
        self.assertEqual(len(self.hits()), 1)

    def test_existing_message(self):
        for at in (3, 5):
            for key in ("first", "another"):
                self.rows = self.rows[:1] + self.delivery()
                text = self.rows[-1]["payload"]["item"]["content"][0]["text"]
                self.rows.insert(at, self.row("event_msg", id=key, type="agent_message", message=text))
                self.sync()
                self.assertEqual([r["kind"] for r in self.hits()], ["message"])

    def test_repeated_question_across_turns(self):
        self.rows += self.delivery("two", key="second")
        self.sync()
        self.assertEqual([r["src_line"] for r in self.hits()], [9, 5])

    def test_parent_and_child_share_item_id(self):
        child = self.row("session_meta", id="child", parent_thread_id="local",
                         forked_from_id="local", subagent_history_start_ordinal=6)
        self.rows = [child] + self.rows + self.delivery(owner="child")
        self.sync()
        self.assertEqual([r["src_line"] for r in self.hits()], [10])

    def test_foreign_completion(self):
        self.rows[-1]["payload"]["thread_id"] = "other"
        with self.assertRaises(ValueError):
            self.parse()

    def test_interrupted_pair(self):
        for row in (self.row("event_msg", type="task_complete"), self.row("world_state"),
                    self.row("event_msg", type="turn_aborted")):
            self.rows = self.rows[:1] + self.delivery()
            self.rows.insert(-1, row)
            self.assertFalse(self.parse()[1][-1]["body"])

    def test_unverified_delivery(self):
        for index, field, value in (
            (1, "turn_id", "bad"), (2, "turn_id", "bad"), (2, "thread_id", "other"),
            (3, "name", "exec"), (3, "status", "failed"), (3, "arguments", "broken"),
            (3, "arguments", "{}"), (3, "turn_id", "other"),
            (3, "internal_chat_message_metadata_passthrough", {"turn_id": "other"}),
            (4, "turn_id", "other"), (4, "thread_id", None), (4, "turn_id", None), (4, "role", "user"),
            (5, "type", "UserMessage"), (5, "delivery", "sync"), (5, "phase", "analysis"),
            (5, "questions", []), (5, "id", None), (5, "role", "user"), (5, "turn_id", "other"),
            (5, "content", [dict(type="Text", text="wrong")]),
            (5, "content", [dict(type="Hidden", text="secret")]),
        ):
            with self.subTest(index=index, field=field):
                self.rows = self.rows[:1] + self.delivery()
                target = self.rows[index]["payload"] if index < 5 else self.rows[-1]["payload"]["item"]
                target[field] = value
                self.assertFalse(self.parse()[1][-1]["body"])

    def test_missing_evidence(self):
        for index in range(5):
            self.rows = [self.row("session_meta", id="local")] + self.delivery()
            self.rows.pop(index)
            self.assertFalse(normalize.has_dialogue(self.parse()[1]))

    def test_append_and_citation(self):
        self.sync()
        eid = self.hits()[0]["event_id"]
        store.add_entry(self.con, "memo", "fixture", "test", event_ids=[eid])
        self.rows += self.delivery("two", key="second", notice=True)
        self.sync()
        self.assertEqual([r["event_id"] for r in self.hits()], [eid])
        self.rows[4]["payload"]["item"]["delivery"] = "sync"
        with self.assertRaises(ValueError):
            self.sync()
        self.assertEqual([r["event_id"] for r in self.hits()], [eid])
