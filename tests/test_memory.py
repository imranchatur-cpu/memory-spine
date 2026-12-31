import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "memory.py"

CONFIG = {"domains": {"web": ["deploy", "website", "css"], "data": ["database", "query", "sql"]}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = self.home / "store"
        self.env = dict(os.environ, CLAUDE_MEMORY_ROOT=str(self.store), HOME=str(self.home),
                        USERPROFILE=str(self.home), APPDATA=str(self.home / "Roaming"),
                        LOCALAPPDATA=str(self.home / "Local"))
        self.env.pop("CLAUDE_MEMORY_CONFIG", None)
        cfg = self.home / "cfg.json"
        cfg.write_text(json.dumps(CONFIG), encoding="utf-8")
        self.run_ok("init", "--config", str(cfg))

    def tearDown(self):
        self.tmp.cleanup()

    def run_cmd(self, *args, stdin=None, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin,
                              capture_output=True, encoding="utf-8", errors="replace",
                              env=env or self.env)

    def run_ok(self, *args, **kw):
        r = self.run_cmd(*args, **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def add(self, title, *extra, typ="rule"):
        return self.run_cmd("add", "--new", "--type", typ, "--title", title, *extra)

    def evidence(self, mid, shelf="inbox"):
        text = (self.store / shelf / f"{mid}.md").read_text(encoding="utf-8")
        return int(text.split("evidence: ")[1].split("\n")[0])

    def snapshot(self):
        return {str(p.relative_to(self.store)): p.read_bytes()
                for p in self.store.rglob("*") if p.is_file()}


class StoreTests(Base):
    def test_root_defaults_to_home(self):
        env = dict(self.env)
        del env["CLAUDE_MEMORY_ROOT"]
        self.run_ok("init", env=env)
        self.assertTrue((self.home / ".claude" / "memory" / "config.json").exists())

    def test_domains_from_config(self):
        r = self.add("x", "--domain", "nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.add("Cache css builds", "--domain", "web").returncode, 0)

    def test_broken_file_does_not_break_context(self):
        (self.store / "rules" / "bad.md").write_bytes(b"\xff\xfe not a memory")
        self.run_ok("context", "deploy the website")

    def test_unicode_output_cp1252(self):
        self.add("Never ship café menus → unchecked", "--domain", "web", typ="anti-pattern")
        self.run_ok("promote", "never-ship-caf-menus-unchecked", "--force", "--why", "test")
        env = dict(self.env, PYTHONIOENCODING="cp1252")
        self.assertIn("café", self.run_ok("context", "ship the website", "--domain", "web", env=env))


class CaptureTests(Base):
    def test_sighting_once_per_session(self):
        self.add("Check the deploy log", "--session", "s1")
        self.run_ok("add", "--sighting", "check-the-deploy-log", "--session", "s1")
        self.assertEqual(self.evidence("check-the-deploy-log"), 1)
        self.run_ok("add", "--sighting", "check-the-deploy-log", "--session", "s2")
        self.assertEqual(self.evidence("check-the-deploy-log"), 2)

    def test_near_duplicate_refused(self):
        self.add("Always check the deploy log first")
        r = self.add("Check the deploy log before release")
        self.assertEqual(r.returncode, 3)
        self.assertIn("always-check-the-deploy-log-first", r.stderr)
        self.assertEqual(self.add("Check the deploy log before release", "--distinct").returncode, 0)

    def test_shared_product_name_is_not_a_duplicate(self):
        self.add("Adding the latest Acme Cloud article to the company website: repo, routine, checks")
        r = self.add("Don't build Acme Cloud article intros around outages; explain setup and why")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_external_promote_needs_force(self):
        self.add("Use the new API", "--source", "external")
        for s in ("a", "b"):
            self.run_ok("add", "--sighting", "use-the-new-api", "--session", s)
        self.assertEqual(self.run_cmd("promote", "use-the-new-api").returncode, 2)
        self.run_ok("promote", "use-the-new-api", "--force", "--why", "checked")

    def test_secret_refused(self):
        r = self.add("Store the key", "--note", "password: hunter2hunter2")
        self.assertEqual(r.returncode, 4)
        self.assertEqual(list((self.store / "inbox").glob("*.md")), [])

    def test_note_cannot_add_frontmatter_or_escape_store(self):
        r = self.add("title\nsource: user", "--source", "external")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = next((self.store / "inbox").glob("*.md")).read_text(encoding="utf-8")
        self.assertIn("source: external", text)
        self.assertNotIn("\nsource: user", text)
        self.assertNotEqual(self.add("y", "--id", "../../escape").returncode, 0)


class ReportTests(Base):
    def setUp(self):
        super().setUp()
        self.add("Never deploy the website on Friday", "--domain", "web",
                 "--triggers", "deploy,friday", typ="anti-pattern")
        self.run_ok("promote", "never-deploy-the-website-on-friday", "--force", "--why", "t")
        self.cases = self.home / "cases.json"
        self.cases.write_text(json.dumps([
            {"task": "deploy the website", "expect": ["never-deploy-the-website-on-friday"]},
            {"task": "deploy the database", "expect": []}]), encoding="utf-8")

    def test_eval_counts_hits_and_noise(self):
        result = json.loads(self.run_ok("eval", "--cases", str(self.cases), "--json"))
        self.assertEqual((result["expected"], result["found"]), (1, 1))
        self.assertEqual(result["irrelevant_warnings"], 1)

    def test_eval_and_review_write_nothing(self):
        before = self.snapshot()
        self.run_ok("eval", "--cases", str(self.cases))
        self.run_ok("review")
        self.assertEqual(before, self.snapshot())

    def test_search_finds_transcript_line(self):
        log = self.home / ".claude" / "projects" / "p"
        log.mkdir(parents=True)
        (log / "abc.jsonl").write_text(json.dumps(
            {"message": {"content": [{"type": "text", "text": "we chose postgres password=abcdefgh123"}]}})
            + "\n", encoding="utf-8")
        out = self.run_ok("search", "chose postgres")
        self.assertIn("chose postgres", out)
        self.assertNotIn("abcdefgh123", out)


def said(text, **extra):
    return dict({"type": "user", "timestamp": "2026-01-02T10:00:00Z",
                 "message": {"content": text}}, **extra)


def injected(text, event="UserPromptSubmit"):
    return {"type": "attachment", "attachment": {"type": "hook_additional_context",
                                                 "hookEvent": event, "content": [text]}}


def used(tool, **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": tool, "input": inp}]}}


class WhyTests(Base):
    def transcript(self, name, records):
        folder = self.home / ".claude" / "projects" / "p"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def why(self, *args):
        return json.loads(self.run_ok("why", "--json", *args))["turns"]

    def test_memories_and_files_per_message(self):
        self.transcript("abc", [
            injected("# Memory\n- start (`from-session-start`) x", "SessionStart"),
            said("first ask"),
            injected("# Memory\n## STOP\n**T** (`no-friday`)\n- **R** (`plan-gate`, conf 1.3) `memory.py`"),
            injected("other plugin text (`not-memory`)"),
            used("Read", file_path="/a/one.md"),
            used("Grep", pattern="needle"),
            used("Bash", command="ls"),
            {"type": "user", "toolUseResult": {}, "message": {"content": [{"type": "tool_result"}]}},
            said("skill body", isMeta=True),
            said("second ask"),
            used("Read", file_path="/a/two.md"),
        ])
        first, second = self.why()
        self.assertEqual(first["message"], "first ask")
        self.assertEqual(first["memories"], ["from-session-start", "no-friday", "plan-gate"])
        self.assertEqual(first["read"], ["/a/one.md"])
        self.assertEqual(first["searched"], ["needle"])
        self.assertEqual(first["commands"], 1)
        self.assertEqual((second["message"], second["memories"], second["read"]),
                         ("second ask", [], ["/a/two.md"]))

    def test_marks_summarised_history_and_limits(self):
        self.transcript("abc", [said("one"), {"type": "system", "subtype": "compact_boundary"},
                                said("summary", isCompactSummary=True), said("two"), said("three")])
        turns = self.why("--last", "2")
        self.assertEqual([t["message"] for t in turns], ["two", "three"])
        self.assertEqual([t["summarised"] for t in turns], [False, False])
        self.assertEqual([t["summarised"] for t in self.why()], [True, False, False])

    def test_picks_session_and_redacts(self):
        self.transcript("aaa111", [said("password=abcdefgh123 please")])
        newer = self.transcript("bbb222", [said("newer")])
        os.utime(newer, (4_000_000_000, 4_000_000_000))
        self.assertEqual(self.why()[0]["message"], "newer")
        out = self.run_ok("why", "--session", "aaa")
        self.assertIn("please", out)
        self.assertNotIn("abcdefgh123", out)
        self.assertEqual(self.run_cmd("why", "--session", "zzz").returncode, 1)


class GuardTests(Base):
    def hook(self, tool, **inp):
        payload = json.dumps({"tool_name": tool, "tool_input": inp})
        return self.run_cmd("hook", "PreToolUse", stdin=payload).returncode

    def test_guard_blocks_edit_and_rm(self):
        target = str(self.store / "rules" / "a.md")
        self.assertEqual(self.hook("Edit", file_path=target), 2)
        self.assertEqual(self.hook("Bash", command="rm ~/.claude/memory/rules/a.md"), 2)
        self.assertEqual(self.hook("PowerShell", command=f'Remove-Item "{target}"'), 2)

    def test_guard_allows_reads_and_memory_py(self):
        self.assertEqual(self.hook("Read", file_path=str(self.store / "rules" / "a.md")), 0)
        self.assertEqual(self.hook("Bash", command="cat ~/.claude/memory/index.md"), 0)
        self.assertEqual(self.hook("Bash", command="python memory.py add --to a --note rm"), 0)


class RecallTests(Base):
    def warning(self, title, triggers, domain="web"):
        self.add(title, "--triggers", triggers, "--domain", domain, "--distinct", typ="anti-pattern")
        mid = next(p for p in (self.store / "inbox").glob("*.md")).stem
        self.run_ok("promote", mid, "--force", "--why", "t")
        return mid

    def context(self, task):
        return json.loads(self.run_ok("context", task, "--json", "--limit", "1"))

    def test_one_shared_word_does_not_warn_across_domains(self):
        mid = self.warning("Never skip staging", "release,friday")
        self.assertEqual(self.context("plan a party on friday")["anti_patterns"], [])
        shown = self.context("release on friday")["anti_patterns"]
        self.assertEqual([e["id"] for e in shown], [mid])

    def test_warnings_survive_limit(self):
        for name in ("Alpha rollback", "Bravo migration", "Charlie cutover"):
            self.warning(name, "release,friday")
        self.assertEqual(len(self.context("release on friday")["anti_patterns"]), 3)

    def test_unproven_labelled_max_three_and_no_external(self):
        for i, name in enumerate(("Alpha", "Bravo", "Charlie", "Delta")):
            self.add(f"{name} invoice export totals", "--session", str(i), "--distinct")
        self.add("Echo invoice export totals", "--source", "external", "--distinct")
        ctx = self.context("check the invoice export totals")
        self.assertEqual(len(ctx["unproven"]), 3)
        self.assertNotIn("echo-invoice-export-totals", [e["id"] for e in ctx["unproven"]])
        self.assertIn("Unproven", self.run_ok("context", "check the invoice export totals"))

    def test_output_capped_with_huge_prompt(self):
        for i in range(60):
            (self.store / "rules" / f"r{i}.md").write_text(
                f"---\nid: r{i}\ntitle: release note {i}\ntype: rule\ndomain: web\ntriggers: release\n---\n"
                f"## Rule\n\n{'release notes matter. ' * 20}\n\n## Log\n", encoding="utf-8")
        out = self.run_ok("context", "release website " * 2000, "--limit", "60")
        self.assertLessEqual(len(out), 9600)


    def test_first_day_lesson_comes_back_with_different_wording(self):
        self.add("Put the total at the top of client reports", "--source", "user",
                 "--note", "Lead with the total.")
        self.assertIn("total-at-the-top", self.run_ok("context", "write the client report"))
        self.assertNotIn("total-at-the-top", self.run_ok("context", "fix the login bug"))


class ReviewFixTests(Base):
    def test_dashes_in_title_keep_external_out(self):
        self.add("Release notes --- install guide", "--source", "external",
                 "--note", "release notes install guide")
        ctx = json.loads(self.run_ok("context", "write the release notes install guide", "--json"))
        self.assertEqual(ctx["unproven"], [])

    def test_parallel_notes_are_all_kept(self):
        self.add("Shared rule")
        procs = [subprocess.Popen([sys.executable, str(SCRIPT), "add", "--to", "shared-rule",
                                   "--note", f"NOTE{i}"], env=self.env, stdout=subprocess.DEVNULL)
                 for i in range(8)]
        self.assertEqual([p.wait() for p in procs], [0] * 8)
        text = (self.store / "inbox" / "shared-rule.md").read_text(encoding="utf-8")
        self.assertTrue(all(f"NOTE{i}" in text for i in range(8)))

    def test_common_secret_shapes_refused(self):
        for bad in ("DB_PASSWORD=Tr0ub4dor&3xyz", '{"password": "hunter2hunter2"}',
                    "postgres://admin:hunter2hunter2@db.example.com/x",
                    "Authorization: Bearer abcdefghijklmnop1234"):
            self.assertEqual(self.add("A note", "--note", bad).returncode, 4, bad)

    def test_long_titles_and_other_alphabets_stay_separate(self):
        stem = "When releasing the payments service to production always "
        self.add(stem + "run migrations")
        self.add(stem + "notify finance", "--distinct")
        self.assertEqual(self.add("Не удалять базу").returncode, 0)
        self.assertEqual(len(list((self.store / "inbox").glob("*.md"))), 3)

    def test_guard_common_bypasses(self):
        for command in ("cd ~/.claude/memory && rm rules/a.md",
                        "find ~/.claude/memory -name '*.md' -delete",
                        "sed -E -i s/a/b/ ~/.claude/memory/rules/a.md",
                        "rm ~/.claude/memory/rules/a.md # memory.py",
                        "ls ~/.claude/memory/rules/*.md | xargs rm",
                        "Get-ChildItem ~/.claude/memory/rules | Remove-Item"):
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
            self.assertEqual(self.run_cmd("hook", "PreToolUse", stdin=payload).returncode, 2, command)

    def test_odd_config_does_not_crash(self):
        (self.store / "config.json").write_text('{"domains": ["work"]}', encoding="utf-8")
        self.run_ok("context", "anything")


class InstallSafetyTests(Base):
    def test_other_memory_server_and_tables_survive(self):
        desktop = self.home / "Roaming" / "Claude" / "claude_desktop_config.json"
        desktop.parent.mkdir(parents=True)
        theirs = {"mcpServers": {"memory": {"command": "my-memory-server"}}}
        desktop.write_text(json.dumps(theirs), encoding="utf-8")
        toml = self.home / ".codex" / "config.toml"
        toml.parent.mkdir()
        toml.write_text('model = "y"\n', encoding="utf-8")
        self.run_ok("install")
        text = toml.read_text(encoding="utf-8").replace(
            "# <<< memory-spine", '[projects."C:/work"]\ntrust = 1\n# <<< memory-spine')
        toml.write_text(text, encoding="utf-8")
        self.run_ok("install", "--uninstall")
        self.assertEqual(json.loads(desktop.read_text(encoding="utf-8")), theirs)
        self.assertIn('[projects."C:/work"]\ntrust = 1', toml.read_text(encoding="utf-8"))
        self.assertNotIn("mcp_servers", toml.read_text(encoding="utf-8"))

    def test_desktop_config_under_claude_data_is_used(self):
        cfg = self.home / "Local" / "Claude-Data" / "claude_x" / "claude_desktop_config.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("{}", encoding="utf-8")
        self.run_ok("install", "--client", "desktop")
        self.assertIn("memory", json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"])

    def test_replace_removes_only_that_script(self):
        settings = self.home / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        old = self.home / "old" / "memory.py"
        keep = f'python "{self.home / "old" / "save-memory-notes.py"}"'
        settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": f'python "{old}" hook Stop'},
            {"type": "command", "command": keep}]}]}}), encoding="utf-8")
        self.run_ok("install", "--client", "claude", "--replace", str(old))
        hooks = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["Stop"]
        commands = [h["command"] for g in hooks for h in g["hooks"]]
        self.assertIn(keep, commands)
        self.assertNotIn(str(old), " ".join(commands))
        self.assertEqual(len(commands), 2)          # theirs, and the current Stop hook


class InstallTests(Base):
    def setUp(self):
        super().setUp()
        self.settings = self.home / ".claude" / "settings.json"
        self.settings.parent.mkdir(parents=True)
        self.mine = {"model": "x", "hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "echo mine"}]}]}}
        self.settings.write_text(json.dumps(self.mine), encoding="utf-8")
        self.toml = self.home / ".codex" / "config.toml"
        self.toml.parent.mkdir()
        self.toml.write_text('model = "y"\n', encoding="utf-8")

    def test_install_merges_and_uninstall_restores(self):
        self.run_ok("install")
        self.run_ok("install")                       # running twice adds nothing
        data = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual(len(data["hooks"]["SessionStart"]), 2)
        self.assertEqual(self.toml.read_text(encoding="utf-8").count("[mcp_servers.memory]"), 1)
        self.run_ok("install", "--uninstall")
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), self.mine)
        self.assertEqual(self.toml.read_text(encoding="utf-8"), 'model = "y"\n')

    def test_dry_run_writes_nothing(self):
        before = (self.settings.read_bytes(), self.toml.read_bytes())
        self.run_ok("install", "--dry-run")
        self.assertEqual(before, (self.settings.read_bytes(), self.toml.read_bytes()))


class ConversationTests(Base):
    """Whole conversations are saved by the hooks, without anyone asking."""

    def setUp(self):
        super().setUp()
        self.run_ok("init", env=dict(self.env, CLAUDE_MEMORY_ROOT=str(self.home / "fresh")))
        self.env["CLAUDE_MEMORY_ROOT"] = str(self.home / "fresh")
        self.saved = self.home / "fresh" / "conversations"

    def claude(self, name, records):
        folder = self.home / ".claude" / "projects" / "p"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def stop(self, path, event="Stop"):
        payload = json.dumps({"hook_event_name": event, "transcript_path": str(path),
                              "session_id": path.stem, "cwd": str(self.home)})
        return self.run_ok("hook", event, stdin=payload)

    def notes(self):
        return sorted(self.saved.rglob("*.md"))

    def reply(self, text, **extra):
        return dict({"type": "assistant", "timestamp": "2026-01-02T10:01:00Z",
                     "message": {"content": [{"type": "text", "text": text}]}}, **extra)

    def test_stop_saves_both_sides_in_full_and_redacted(self):
        long = "the whole answer " * 200 + "ENDMARK"
        path = self.claude("abcdef12-3456", [
            said("first ask password=abcdefgh123"), self.reply(long),
            used("Bash", command="rm secretcommand"),
            {"type": "user", "toolUseResult": {}, "message": {"content": [{"type": "tool_result"}]}},
            self.reply("helper chatter", isSidechain=True),
            said("<local-command-stdout>noise</local-command-stdout>"),
            said("second ask <system-reminder>hidden</system-reminder>")])
        self.assertEqual(self.stop(path).strip(), "{}")
        (note,) = self.notes()
        self.assertEqual(note.parent.name, "2026-01")
        text = note.read_text(encoding="utf-8")
        for wanted in ("first ask", "ENDMARK", "second ask"):
            self.assertIn(wanted, text)
        for unwanted in ("abcdefgh123", "secretcommand", "helper chatter", "noise", "hidden"):
            self.assertNotIn(unwanted, text)

    def test_one_file_per_conversation_updated_as_it_grows(self):
        path = self.claude("abcdef12-3456", [said("one")])
        self.stop(path)
        self.claude("abcdef12-3456", [said("one"), self.reply("two")])
        self.stop(path, "SessionEnd")
        (note,) = self.notes()
        self.assertIn("two", note.read_text(encoding="utf-8"))

    def test_off_switch_and_older_stores_save_nothing(self):
        path = self.claude("abcdef12-3456", [said("one")])
        config = self.home / "fresh" / "config.json"
        for text in ('{"save_conversations": false}', '{"domains": {"general": []}}'):
            config.write_text(text, encoding="utf-8")
            self.stop(path)
            self.assertEqual(self.notes(), [])

    def test_chosen_folder(self):
        target = self.home / "vault" / "Conversations"
        (self.home / "fresh" / "config.json").write_text(
            json.dumps({"save_conversations": True, "conversations_dir": str(target)}), encoding="utf-8")
        self.stop(self.claude("abcdef12-3456", [said("one")]))
        self.assertEqual(len(list(target.rglob("*.md"))), 1)

    def test_save_copies_past_claude_and_codex_sessions(self):
        self.claude("abcdef12-3456", [said("claude ask")])
        codex = self.home / ".codex" / "sessions" / "2026" / "01" / "03"
        codex.mkdir(parents=True)
        event = lambda kind, message: {"timestamp": "2026-01-03T10:00:00Z", "type": "event_msg",
                                       "payload": {"type": kind, "message": message}}
        (codex / "rollout-x.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [
            {"type": "session_meta", "payload": {"id": "01a13ae7-03a1-7f60-8596-f426de623950"}},
            event("user_message", "codex ask"), event("agent_message", "codex answer")]),
            encoding="utf-8")
        self.assertIn("2 conversations", self.run_ok("save"))
        text = "".join(n.read_text(encoding="utf-8") for n in self.notes())
        for wanted in ("claude ask", "codex ask", "codex answer"):
            self.assertIn(wanted, text)

    def test_search_still_finds_it_after_the_agent_deletes_its_copy(self):
        path = self.claude("abcdef12-3456", [said("we chose postgres")])
        self.stop(path)
        path.unlink()
        self.assertIn("we chose postgres", self.run_ok("search", "chose postgres"))

    def test_broken_transcript_never_fails_the_hook(self):
        self.stop(self.home / "missing.jsonl")
        self.assertEqual(self.notes(), [])


class ProactiveTests(Base):
    """The second time you say something, it asks whether to make it a rule."""

    TITLE = "Keep client emails under five sentences"
    MID = "keep-client-emails-under-five-sentences"

    def past(self, name, who, text):
        folder = self.store / "conversations" / name[:7]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.md").write_text(
            f"# Conversation\n\n## {who} 09:00\n\n{text}\n\n## AI 09:01\n\nok\n", encoding="utf-8")

    def test_second_time_asks_and_a_yes_promotes(self):
        first = self.add(self.TITLE, "--source", "user", "--session", "a").stdout
        self.assertNotIn("ASK THE USER", first)
        second = self.run_ok("add", "--sighting", self.MID, "--session", "b")
        self.assertIn("ASK THE USER", second)
        self.assertTrue((self.store / "inbox" / f"{self.MID}.md").exists())     # not on its own
        self.run_ok("promote", self.MID)
        self.assertTrue((self.store / "rules" / f"{self.MID}.md").exists())

    def test_adding_the_same_title_again_asks(self):
        self.add(self.TITLE, "--source", "user", "--session", "a")
        self.assertIn("ASK THE USER", self.add(self.TITLE, "--source", "user", "--session", "b").stdout)

    def test_said_in_an_earlier_conversation_asks_the_first_time_it_is_saved(self):
        self.past("2026-01-02 aaaa1111", "You", "please keep client emails to five sentences or under")
        out = self.add(self.TITLE, "--source", "user", "--session", "new-one").stdout
        self.assertIn("ASK THE USER", out)
        self.assertIn("2026-01-02", out)
        self.assertEqual(self.evidence(self.MID), 2)

    def test_vault_style_speaker_is_read(self):
        folder = self.store / "conversations" / "2026"
        folder.mkdir(parents=True)
        (folder / "2026-01-02 bbbb2222.md").write_text(
            "# x\n\n## Sam · 01-02 09:00\n\nkeep client emails under five sentences\n", encoding="utf-8")
        self.assertIn("ASK THE USER", self.add(self.TITLE, "--source", "user").stdout)

    def test_no_false_alarms(self):
        self.past("2026-01-02 aaaa1111", "AI", "keep client emails under five sentences")
        self.past("2026-01-03 cccc3333", "You", "email the client about the invoice")
        self.past("2026-01-04 dddd4444", "You", "keep client emails under five sentences " + "x " * 600)
        self.past("2026-01-05 me123456", "You", "keep client emails under five sentences")
        out = self.add(self.TITLE, "--source", "user", "--session", "zz-me123456").stdout
        self.assertNotIn("ASK THE USER", out)

    def test_everyday_words_do_not_count_as_a_repeat(self):
        self.past("2026-01-02 aaaa1111", "You", "can you add this to the plan, I want to know if you need "
                  "me to do something or leave it, and whether my broker lets me buy coins at all")
        out = self.add("Do not leave me something you need to do", "--source", "user").stdout
        self.assertNotIn("ASK THE USER", out)

    def test_every_session_is_told_to_notice_corrections(self):
        payload = json.dumps({"session_id": "abc-123", "cwd": str(self.home), "source": "startup"})
        out = self.run_ok("hook", "SessionStart", stdin=payload)
        text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("corrects you", text)
        self.assertIn("--session abc-123", text)

    def test_set_changes_only_that_setting(self):
        self.run_ok("set", "conversations_dir", str(self.home / "vault"))
        self.run_ok("set", "save_conversations", "false")
        data = json.loads((self.store / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(data["save_conversations"], False)
        self.assertEqual(data["conversations_dir"], str(self.home / "vault"))
        self.assertIn("web", data["domains"])
        self.assertNotEqual(self.run_cmd("set", "domains", "x").returncode, 0)


class PackageTests(Base):
    def test_plugin_json_files_parse(self):
        repo = SCRIPT.parent
        for rel in (".claude-plugin/plugin.json", ".claude-plugin/marketplace.json", "hooks/hooks.json"):
            json.loads((repo / rel).read_text(encoding="utf-8"))

    def test_example_store_passes_check(self):
        env = dict(self.env, CLAUDE_MEMORY_ROOT=str(SCRIPT.parent / "examples" / "store"))
        self.assertIn("0 errors", self.run_ok("check", env=env))


if __name__ == "__main__":
    unittest.main()
