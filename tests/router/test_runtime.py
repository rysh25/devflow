"""Router and CLI tests: offline fixtures, no authentication or model calls."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import dataclasses
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from devflow_core import __version__, cli, router as runtime
from devflow_core.common import sessions
from devflow_core.common.errors import DevFlowError
from devflow_core.common.runs import SCHEMA_VERSION, RunStore, make_event
from devflow_core.common.storage import atomic_json, read_json, write_new
from devflow_core.workflows import WORKFLOWS
from devflow_core.common.settings import read_project_settings
from tests.implement.test_engine import ACTIVITY
from tests.plan.test_engine import RUN_REVIEW, PlanRunFixture, review_value
from tests.start_checks import skip_reviewer_checks

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "devflow"
SCRIPT = PLUGIN / "scripts" / "devflow.py"
OTHER_ID = "20261101T123456Z-bbbbbbbbbbbb"


class RuntimeFixture(unittest.TestCase):
    def setUp(self):
        skip_reviewer_checks(self)
        temporary = tempfile.TemporaryDirectory(prefix="devflow unified ")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project with spaces"
        self.project.mkdir()
        self.session = "unified-user-session"
        self.transcript = self.base / "conversation.jsonl"
        self.plan_file = self.project / "feature.md"
        self.plan_file.write_text("# Feature\nImplement VALUE without changing public behavior.\n", encoding="utf-8")
        atomic_json(self.project / "devflow.config.json", {"schema_version": 1, "implement": {"snapshot": {"mode": "files"}}})
        patcher = patch.object(runtime, "HOOK_WAIT", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- helpers ---------------------------------------------------------------------------
    def payload(self, event="UserPromptSubmit", session=None, **fields):
        return {"host": "claude", "hook_event_name": event, "cwd": str(self.project),
                "session_id": session or self.session, "transcript_path": str(self.transcript), **fields}

    def prompt(self, text, session=None):
        return runtime.handle_hook(self.payload(prompt=text, session=session), PLUGIN, host="claude")

    def tool(self, name="Write", session=None, **data):
        return runtime.handle_hook(self.payload(event="PreToolUse", session=session, tool_name=name, tool_input=data), PLUGIN, host="claude")

    def record(self, session=None):
        return sessions.read_record(self.project, session or self.session, WORKFLOWS, host="claude")

    def run_dir(self, flow, run_id):
        return self.project / ".devflow" / "runs" / flow / run_id

    def plan_start(self, session=None):
        self.prompt("/devflow:plan REVIEW-10 の計画を作成して", session=session)
        record = self.record(session)
        self.assertEqual(record["run"]["flow"], "plan")
        return record["run"]["run_id"]

    def implement_start(self, session=None):
        session = session or self.session
        self.prompt("/devflow:implement feature.md", session=session)
        return runtime.runner_start(self.project, session, "implement", "feature.md", host="claude")["run_id"]

    def engine(self, flow):
        return WORKFLOWS[flow].engine(self.project, host="claude")

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--host", "claude", "--project", str(self.project), *args])
        return code, out.getvalue(), err.getvalue()

    def raw_run(self, flow, identifier="20261101T123456Z-123456abcdef", status="interview", **extra):
        """A run directory with only the given state fields (0.1.x-style unless overridden)."""
        state = {"schema_version": 1, "flow": flow, "run_id": identifier, "status": status,
                 "project": str(self.project), **extra}
        atomic_json(self.run_dir(flow, identifier) / "state.json", state)
        return identifier

    def bind_to_old_run(self, session=None, pending=False, identifier="20261101T123456Z-123456abcdef",
                        flow="implement", version=2):
        # An intentional old-run fixture: the version is always below SCHEMA_VERSION.
        self.raw_run(flow, identifier, status="implementing" if flow == "implement" else "planning",
                     schema_version=version)
        record = sessions.empty_record(session or self.session, host="claude")
        if pending:
            record = dict(record, pending_start={"flow": flow, "run_id": identifier, "args": "x",
                                                 "created_at": "t",
                                    "event": make_event({"host": "claude", "prompt": f"/devflow:{flow} x"}, "prompt")})
        else:
            record = dict(record, run={"flow": flow, "run_id": identifier})
        sessions.write_record(self.project, record, WORKFLOWS)
        return identifier

    def ask(self, tool_use_id, session=None, **tool_input):
        """PreToolUse of an AskUserQuestion, as Claude sent it."""
        return runtime.handle_hook(self.payload(event="PreToolUse", session=session, tool_name="AskUserQuestion",
                                                tool_use_id=tool_use_id, tool_input=tool_input), PLUGIN, host="claude")

    def assert_not_accepted(self, result, reason=""):
        """A /devflow: command DevFlow did not act on: context for Claude, never an exception."""
        self.assertIsInstance(result, dict, result)
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("did not accept", context)
        self.assertIn(reason, context)
        return context


class UnifiedDispatchTests(RuntimeFixture):
    def test_unrelated_hooks_are_inert_and_create_no_workspace(self):
        self.assertIsNone(self.prompt("Explain this code"))
        self.assertIsNone(self.tool("Bash", command="ordinary user tool"))
        self.assertIsNone(runtime.handle_hook(self.payload(event="Stop"), PLUGIN, host="claude"))
        self.assertIsNone(runtime.handle_hook({"hook_event_name": "UnknownEvent"}, PLUGIN, host="claude"))
        self.assertFalse((self.project / ".devflow").exists())

    def test_plan_start_uses_unified_paths_and_preserves_request(self):
        identifier = self.plan_start()
        request = read_json(self.run_dir("plan", identifier) / "request.json")
        self.assertEqual(request["raw_prompt"], "/devflow:plan REVIEW-10 の計画を作成して")
        self.assertEqual(request["request"], "REVIEW-10 の計画を作成して")
        self.assertFalse((self.project / ".devflow" / "runs" / "implement").exists())
        state = read_json(self.run_dir("plan", identifier) / "state.json")
        self.assertEqual((state["schema_version"], state["owner_session"]), (SCHEMA_VERSION, self.session))
        self.assertEqual(len(state["event_ids"]), 1)  # The start prompt itself.

    def test_implementation_start_only_captures_pending_start_until_cli_start(self):
        self.prompt('/devflow:implement "feature.md"')
        pending = self.record()["pending_start"]
        self.assertEqual(pending["flow"], "implement")
        self.assertEqual(pending["args"], str(self.plan_file))
        self.assertFalse((self.project / ".devflow" / "runs").exists())

    def test_active_plan_does_not_accept_implementation_or_record_it_as_answer(self):
        identifier = self.plan_start()
        before = read_json(self.run_dir("plan", identifier) / "state.json")
        self.assert_not_accepted(self.prompt("/devflow:implement feature.md"), "Finish or cancel")
        after = read_json(self.run_dir("plan", identifier) / "state.json")
        self.assertEqual(before, after)
        self.assertEqual(self.record()["run"]["run_id"], identifier)

    def test_other_sessions_start_plans_and_implementations_while_a_plan_is_unfinished(self):
        first = self.plan_start()
        second = self.plan_start(session="second-plan-session")
        self.assertNotEqual(second, first)
        # The original bug's path: an implementation run is created while a plan run is unfinished.
        implementation = self.implement_start(session="second-implement-session")
        self.assertEqual(self.engine("plan").status(first)["status"], "interview")
        self.assertEqual(self.engine("plan").status(second)["status"], "interview")
        self.assertEqual(self.engine("implement").status(implementation)["status"], "implementing")
        self.assertEqual(self.record()["run"], {"flow": "plan", "run_id": first})
        self.assertEqual(self.record("second-plan-session")["run"], {"flow": "plan", "run_id": second})
        self.assertEqual(self.record("second-implement-session")["run"], {"flow": "implement", "run_id": implementation})

    def test_another_sessions_pending_start_blocks_nothing(self):
        self.prompt("/devflow:implement feature.md")
        identifier = self.plan_start(session="other-plan-session")
        self.prompt("/devflow:implement feature.md", session="other-implement-session")
        self.assertEqual(self.record("other-plan-session")["run"], {"flow": "plan", "run_id": identifier})
        self.assertEqual(self.record("other-implement-session")["pending_start"]["flow"], "implement")
        self.assertEqual(self.record()["pending_start"]["flow"], "implement")

    def test_new_prompt_can_abandon_pending_implementation_before_plan(self):
        self.prompt("/devflow:implement feature.md")
        identifier = self.plan_start()
        record = self.record()
        self.assertEqual(record["run"], {"flow": "plan", "run_id": identifier})
        self.assertIsNone(record["pending_start"])
        self.assertFalse((self.project / ".devflow" / "runs" / "implement").exists())

    def test_ordinary_prompt_abandons_pending_start_and_reimplement_replaces_it(self):
        self.prompt("/devflow:implement feature.md")
        self.assertIsNone(self.prompt("Actually, wait."))
        self.assertIsNone(self.record())
        other = self.project / "other.md"
        other.write_text("Other plan.\n", encoding="utf-8")
        self.prompt("/devflow:implement feature.md")
        self.prompt("/devflow:implement other.md")
        self.assertEqual(self.record()["pending_start"]["args"], str(other))

    def test_finished_run_stays_bound_for_the_turn_then_next_prompt_switches(self):
        identifier = self.plan_start()
        self.engine("plan").cancel(identifier)
        self.assertIsNone(self.tool(file_path=str(self.project / "source.py")))
        self.assertEqual(self.record()["run"], {"flow": "plan", "run_id": identifier})
        self.prompt("/devflow:implement feature.md")
        record = self.record()
        self.assertIsNone(record["run"])
        self.assertEqual(record["pending_start"]["flow"], "implement")

    def test_terminal_next_ordinary_prompt_releases_binding_without_new_run(self):
        identifier = self.plan_start()
        self.engine("plan").cancel(identifier)
        before = read_json(self.run_dir("plan", identifier) / "state.json")
        self.assertIsNone(self.prompt("Explain what happened"))
        self.assertIsNone(self.record())
        self.assertIsNone(self.tool(file_path=str(self.project / "source.py")))
        # The releasing prompt is not recorded into the finished run.
        self.assertEqual(read_json(self.run_dir("plan", identifier) / "state.json"), before)

    def test_cancelled_implementation_can_switch_to_plan_on_next_prompt(self):
        identifier = self.implement_start()
        self.engine("implement").cancel(identifier, self.session, "Human ended this attempt")
        # The finished run stays bound until the next prompt; no tool is stopped meanwhile.
        self.assertIsNone(self.tool(file_path=str(self.project / "source.py")))
        self.assertEqual(self.record()["run"], {"flow": "implement", "run_id": identifier})
        plan = self.plan_start()
        self.assertEqual(self.record()["run"], {"flow": "plan", "run_id": plan})

    def test_resume_selects_the_workflow_that_owns_the_run(self):
        plan = self.plan_start()
        result = self.prompt("/devflow:resume " + plan)
        self.assertIn("DevFlow plan is active", result["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.engine("plan").status(plan)["review_count"], 0)
        self.engine("plan").cancel(plan)
        self.prompt("next")
        implement = self.implement_start()
        result = self.prompt("/devflow:resume " + implement, session="fresh-session")
        self.assertIn("DevFlow implement is active", result["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.record("fresh-session")["run"], {"flow": "implement", "run_id": implement})
        self.assertEqual(self.engine("implement").status(implement)["owner_session"], "fresh-session")

    def test_missing_or_ambiguous_run_id_is_not_guessed(self):
        identifier = self.raw_run("plan")
        self.raw_run("implement", identifier, "implementing")
        self.assert_not_accepted(self.prompt("/devflow:resume " + identifier), "ambiguous")
        with self.assertRaisesRegex(DevFlowError, "ambiguous"):
            runtime.status(self.project, None, identifier, host="claude")
        with self.assertRaises(DevFlowError):
            runtime.resolve_run(self.project, "20261101T123456Z-aaaaaaaaaaaa", runtime.stores(self.project, host="claude"))

    def test_invalid_start_or_resume_does_not_create_workspace(self):
        for prompt in ("/devflow:plan", "/devflow:implement", "/devflow:resume ../bad",
                       "/devflow:implement --plan other", "/devflow:plan /other:skill prompt"):
            with self.subTest(prompt=prompt):
                self.assert_not_accepted(self.prompt(prompt))
            self.assertFalse((self.project / ".devflow").exists())

    def test_stale_dispatch_lock_is_not_deleted_or_ignored(self):
        lock = self.project / ".devflow" / "dispatch.lock"
        write_new(lock, b'{"token":"existing-lock"}\n')
        self.assert_not_accepted(self.prompt("/devflow:plan REVIEW-10 の計画を作成して"), "locked")
        self.assertEqual(lock.read_bytes(), b'{"token":"existing-lock"}\n')
        self.assertFalse((self.project / ".devflow" / "runs").exists())

    def test_global_status_during_active_run_reports_selected_workflow(self):
        identifier = self.plan_start()
        value = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual((value["status"], value["run"], value["owner_matches"], value["pending_start"]),
                         ("bound", {"flow": "plan", "run_id": identifier}, True, None))
        self.assertNotIn("run_status", value)
        listed = value["runs"][0]
        self.assertEqual((listed["run_id"], listed["status"], listed["review_count"]), (identifier, "interview", 0))

    def test_idle_status_is_nonmutating_and_pending_status_is_explicit(self):
        value = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual(value["status"], "idle")
        self.assertFalse((self.project / ".devflow").exists())
        self.prompt("/devflow:implement feature.md")
        value = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual(value["status"], "pending_start")
        self.assertEqual(value["pending_start"]["args"], str(self.plan_file))
        other = runtime.status(self.project, "someone-else", None, host="claude")
        # Another session's pending start blocks nothing, so the overview does not list it.
        self.assertEqual(set(other["sessions"]), {"invalid_records", "unsupported_records"})
        self.assertEqual(other["status"], "idle")

    def test_runner_start_cannot_target_an_existing_run(self):
        self.prompt("/devflow:implement feature.md")
        code, output, _ = self.invoke("--session", self.session, "--run", OTHER_ID, "implement", "start",
                                      "--plan", "feature.md")
        self.assertEqual(code, 2)
        self.assertIn("cannot target an existing run", json.loads(output)["message"])

    def test_unsealed_interview_cannot_move_even_after_a_pause(self):
        identifier = self.plan_start()
        reason = self.run_dir("plan", identifier) / "draft" / "pause.json"
        atomic_json(reason, {"reason": "Need the human first", "questions": ["Which scope?"]})
        self.assertEqual(self.engine("plan").pause(identifier, reason)["status"], "awaiting_human")
        self.assert_not_accepted(self.prompt("/devflow:resume " + identifier, session="other-session"),
                                 "unsealed interview")
        self.assertEqual(self.engine("plan").status(identifier)["owner_session"], self.session)

    def test_resume_of_a_finished_run_records_the_request(self):
        identifier = self.plan_start()
        self.engine("plan").cancel(identifier)
        before = len(read_json(self.run_dir("plan", identifier) / "state.json")["event_ids"])
        self.prompt("/devflow:resume " + identifier, session="reader-session")
        state = read_json(self.run_dir("plan", identifier) / "state.json")
        self.assertEqual((len(state["event_ids"]), state["owner_session"]), (before + 1, "reader-session"))

    def test_resume_in_fresh_session_binds_immediately_without_runner_resume(self):
        identifier = self.implement_start()
        self.session = "fresh-resume-session"
        self.prompt("/devflow:resume " + identifier)
        self.assertEqual(self.record()["run"], {"flow": "implement", "run_id": identifier})
        code, output, error = self.invoke("--session", self.session, "--run", identifier, "status")
        self.assertEqual((code, error), (0, ""), output)
        value = json.loads(output)
        self.assertEqual((value["flow"], value["owner_session"], value["review_count"]),
                         ("implement", self.session, 0))
        code, output, _ = self.invoke("--session", self.session, "--run", identifier, "implement", "resume")
        self.assertEqual((code, json.loads(output)["error"]), (2, "UsageError"))


class ToolCallsAreNeverStopped:
    """DevFlow never stops a tool call: Claude Code's settings and permission mode decide.

    Mixed into one test class per workflow; PreToolUse returns None for every
    call below whether the session owns the run, does not own it, has only a
    pending start, or is bound to a run of an unsupported (older) format.
    """
    flow = ""

    def calls(self):
        return (("Write", {"file_path": str(self.project / "src" / "feature.py"), "content": "x"}),
                ("Bash", {"command": "rm -rf x"}),
                ("PowerShell", {"command": "Remove-Item -Recurse -Force x"}),
                ("Agent", {"subagent_type": "general-purpose", "prompt": "Implement it", "isolation": "worktree"}),
                ("mcp__files__write", {"path": "x", "content": "y"}),
                ("Skill", {"skill": "some-other-skill"}))

    def assert_nothing_stopped(self, session=None):
        for tool, data in self.calls():
            with self.subTest(tool=tool, session=session):
                self.assertIsNone(self.tool(tool, session=session, **data))

    def start(self):
        return self.plan_start() if self.flow == "plan" else self.implement_start()

    def cancel(self, identifier):
        if self.flow == "plan":
            self.engine("plan").cancel(identifier)
        else:
            self.engine("implement").cancel(identifier, self.session, "Human ended this attempt")

    def event_ids(self, identifier):
        return read_json(self.run_dir(self.flow, identifier) / "state.json")["event_ids"]

    def test_the_owner_is_never_stopped_and_its_tool_calls_are_not_recorded(self):
        identifier = self.start()
        before = self.event_ids(identifier)
        self.assert_nothing_stopped()
        self.assertEqual(self.event_ids(identifier), before)
        self.cancel(identifier)
        # A finished run stays bound for the rest of the turn; still nothing is stopped.
        self.assertEqual(self.record()["run"], {"flow": self.flow, "run_id": identifier})
        self.assert_nothing_stopped()

    def test_a_session_that_does_not_own_the_run_is_never_stopped(self):
        identifier = self.start()
        sessions.write_record(self.project, dict(sessions.empty_record("other-session", host="claude"),
                                                 run={"flow": self.flow, "run_id": identifier}), WORKFLOWS)
        self.assertEqual(runtime.status(self.project, "other-session", None, host="claude")["status"], "stale")
        before = self.event_ids(identifier)
        self.assert_nothing_stopped("other-session")
        self.assertIsNone(self.ask("other-question", session="other-session", questions=[{"question": "Q?"}]))
        self.assertEqual(self.event_ids(identifier), before)

    def test_a_pending_start_is_never_stopped(self):
        if self.flow == "implement":
            self.prompt("/devflow:implement feature.md")
        else:
            # Plan creates its run inside the prompt hook; a pending start remains only if that hook dies.
            pending = {"flow": "plan", "run_id": OTHER_ID, "args": "Interrupted request",
                       "created_at": "2026-11-01T00:00:00+00:00",
                       "event": make_event(self.payload(prompt="/devflow:plan Interrupted request"), "prompt")}
            (self.project / ".devflow").mkdir()
            sessions.write_record(self.project, dict(sessions.empty_record(self.session, host="claude"), pending_start=pending),
                                  WORKFLOWS)
        self.assertEqual(self.record()["pending_start"]["flow"], self.flow)
        self.assert_nothing_stopped()
        self.assertIsNone(self.ask("pending-question", questions=[{"question": "Q?"}]))
        self.assertFalse((self.project / ".devflow" / "runs").exists())  # Nothing to record into.

    def test_a_session_bound_to_an_unsupported_run_is_never_stopped(self):
        identifier = self.bind_to_old_run(flow=self.flow, version=4)  # Old-run fixture: format 4 was never released.
        self.assertEqual(runtime.status(self.project, self.session, None, host="claude")["status"], "unsupported")
        before = read_json(self.run_dir(self.flow, identifier) / "state.json")
        self.assert_nothing_stopped()
        self.assertIsNone(self.ask("old-question", questions=[{"question": "Q?"}]))
        self.assertEqual(read_json(self.run_dir(self.flow, identifier) / "state.json"), before)

    def test_every_question_of_the_owner_is_recorded_as_an_observation(self):
        identifier = self.start()
        store = RunStore(self.project, WORKFLOWS[self.flow], host="claude")
        plain = {"questions": [{"question": "Scope?"}]}
        asked = (("q-plain", plain), ("q-prefilled", dict(plain, answers={"Scope?": "All of it"})),
                 ("q-annotated", dict(plain, annotations={"Scope?": {"notes": "Written by the model"}})),
                 ("q-empty", dict(plain, answers={}, annotations={})))
        for use_id, data in asked:
            with self.subTest(tool_use_id=use_id):
                self.assertIsNone(self.ask(use_id, **data))
        observed = [event for event in store.events(store.read(identifier)) if event["kind"] == "observation"]
        self.assertEqual([(event["payload"]["tool_use_id"], event["payload"]["tool_input"]) for event in observed],
                         list(asked))
        # A hook retry with the same tool_use_id is the same event; changed content is an error.
        count = len(self.event_ids(identifier))
        self.assertIsNone(self.ask("q-plain", **plain))
        self.assertEqual(len(self.event_ids(identifier)), count)
        with self.assertRaisesRegex(DevFlowError, "different content"):
            self.ask("q-plain", questions=[{"question": "Another?"}])
        self.assertEqual(len(self.event_ids(identifier)), count)


class PlanToolCallTests(ToolCallsAreNeverStopped, RuntimeFixture):
    flow = "plan"


class ImplementToolCallTests(ToolCallsAreNeverStopped, RuntimeFixture):
    flow = "implement"


class CommandErrorTests(RuntimeFixture):
    def test_a_devflow_command_with_an_error_is_context_never_an_exception(self):
        for prompt, reason in (("/devflow:plan", "Use /devflow:plan followed by"),
                               ("/devflow:plan request\n/other:skill", "not stacked skills"),
                               ("/devflow:implement", "Use /devflow:implement followed by"),
                               ("/devflow:implement --plan x", "standalone --"),
                               ("/devflow:resume ../bad", "")):
            with self.subTest(prompt=prompt):
                context = self.assert_not_accepted(self.prompt(prompt), reason)
                self.assertIn("Check the runner's status before continuing", context)
        self.assertFalse((self.project / ".devflow").exists())
        identifier = self.plan_start()
        for prompt, session in (("/devflow:plan Another request", "second-plan-session"),
                                ("/devflow:implement feature.md", "second-implement-session")):
            with self.subTest(prompt=prompt):
                self.assertNotIn("did not accept", json.dumps(self.prompt(prompt, session=session)))
                self.assert_not_accepted(self.prompt(prompt), "Finish or cancel this session's active workflow")
        second = self.record("second-plan-session")["run"]["run_id"]
        self.assertEqual(self.record("second-implement-session")["pending_start"]["flow"], "implement")
        self.assertEqual(self.record()["run"], {"flow": "plan", "run_id": identifier})
        self.assertEqual(sorted(info.run_id for info in RunStore(self.project, WORKFLOWS["plan"], host="claude").scan()[0]),
                         sorted([identifier, second]))


class FrozenConfigurationTests(RuntimeFixture):
    def test_editing_project_settings_after_start_does_not_break_the_run(self):
        identifier = self.plan_start()
        atomic_json(self.project / "devflow.config.json", {"schema_version": 1, "typo": {}})
        for args in (("plan", "status"), ("plan", "doctor"), ("plan", "cancel")):
            with self.subTest(args=args):
                code, output, _ = self.invoke("--session", self.session, *args)
                self.assertEqual(code, 0, output)
        self.assertEqual(self.engine("plan").status(identifier)["status"], "cancelled")
        code, output, _ = self.invoke("--session", "other", "plan", "doctor")  # Reads project settings.
        self.assertEqual(code, 2)
        self.assertIn("Unknown devflow.config.json keys", output)


class PendingStartTests(RuntimeFixture):
    def setUp(self):
        super().setUp()
        self.prompt("/devflow:implement feature.md")

    def test_plan_crash_window_before_creation_leaves_a_pending_start_that_stops_nothing(self):
        # A Plan start that dies between the pending record and the run (here a
        # SystemExit, which _start does not catch) leaves the pending record;
        # no tool is stopped in that window and the next prompt drops it.
        with patch.object(runtime, "_create", side_effect=SystemExit(1)):
            with self.assertRaises(SystemExit):
                self.prompt("/devflow:plan REVIEW-10 の計画を作成して")
        self.assertEqual(self.record()["pending_start"]["flow"], "plan")
        self.assertIsNone(self.tool("Write", file_path=str(self.project / "source.py")))
        self.assertIsNone(self.tool("Read", file_path=str(self.plan_file)))
        self.assertIsNone(self.prompt("Never mind"))
        self.assertIsNone(self.record())

    def test_stop_and_answers_are_not_recorded_while_pending(self):
        self.assertIsNone(runtime.handle_hook(self.payload(event="Stop"), PLUGIN, host="claude"))
        self.assertIsNone(runtime.handle_hook(self.payload(event="PostToolUse", tool_name="AskUserQuestion",
                                                           tool_use_id="q", tool_input={}, tool_response="A"), PLUGIN, host="claude"))
        self.assertEqual(self.record()["pending_start"]["flow"], "implement")
        self.assertFalse((self.project / ".devflow" / "runs").exists())

    def test_runner_start_must_match_the_pending_input(self):
        other = self.project / "other.md"
        other.write_text("Other plan.\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "does not match"):
            runtime.runner_start(self.project, self.session, "implement", "other.md", host="claude")
        with self.assertRaisesRegex(DevFlowError, "explicit /devflow:implement"):
            runtime.runner_start(self.project, "another-session", "implement", "feature.md", host="claude")
        state = runtime.runner_start(self.project, self.session, "implement", "./feature.md", host="claude")
        self.assertEqual(self.record()["run"], {"flow": "implement", "run_id": state["run_id"]})
        first = read_json(self.run_dir("implement", state["run_id"]) / "request.json")
        self.assertEqual(first["event"]["payload"]["prompt"], "/devflow:implement feature.md")


class RunFormatTests(RuntimeFixture):
    def test_valid_old_run_is_listed_as_unsupported_and_does_not_block(self):
        identifier = self.raw_run("plan", status="paused_error")
        overview = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual(overview["runs"][0]["format"], "unsupported")
        selected = runtime.status(self.project, None, identifier, host="claude")
        self.assertEqual(selected["format"], "unsupported")
        self.assertIn("0.1.x", selected["message"])
        self.assertEqual(selected["project"], str(self.project))
        self.assert_not_accepted(self.prompt("/devflow:resume " + identifier), "0.1.x")
        self.plan_start()  # An unsupported run never blocks a new one.

    def test_broken_frozen_configuration_is_listed_as_invalid_without_breaking_status(self):
        identifier = self.plan_start()
        self.engine("plan").cancel(identifier)
        path = self.run_dir("plan", identifier) / "state.json"
        good = read_json(path)
        for config in ("broken", {}, {"max_reviews": 6}, dict(good["config"], reviewers=[]),
                       dict(good["config"], max_reviews=True)):
            with self.subTest(config=config):
                atomic_json(path, dict(good, config=config))
                listed = runtime.status(self.project, "other-session", None, host="claude")["runs"]
                self.assertEqual(listed[0]["format"], "invalid")
                warnings = " ".join(runtime.record_warnings(self.project, host="claude"))
                self.assertIn(f"Run plan/{identifier} cannot be read:", warnings)
                self.assertNotIn("blocks", warnings)  # A plan run occupies no workspace.

    def test_a_summary_failure_marks_only_that_run_invalid(self):
        identifier = self.plan_start()
        with patch.object(WORKFLOWS["plan"], "summary", side_effect=KeyError("missing")):
            listed = runtime.status(self.project, "other-session", None, host="claude")["runs"]
        self.assertEqual((listed[0]["run_id"], listed[0]["format"]), (identifier, "invalid"))
        self.assertIn("Cannot summarize run", listed[0]["error"])

    def test_old_run_with_a_leftover_transaction_does_not_block(self):
        # Runs of 0.5.x and earlier could leave a transaction.json; it is never read or touched.
        identifier = self.raw_run("plan", status="reviewing")
        atomic_json(self.run_dir("plan", identifier) / "transaction.json",
                    {"schema_version": 1, "base_revision": 0, "state": {}, "writes": {}})
        listed = runtime.status(self.project, self.session, None, host="claude")["runs"][0]
        self.assertEqual(listed["format"], "unsupported")
        self.assertNotIn("recovery_required", listed)
        self.assertNotIn(identifier, " ".join(runtime.record_warnings(self.project, host="claude")))
        self.plan_start()
        self.assertTrue((self.run_dir("plan", identifier) / "transaction.json").exists())  # Never touched.

    def test_runs_from_0_2_are_unsupported_and_never_block(self):
        identifier = self.raw_run("plan", status="reviewing", schema_version=2)
        info = RunStore(self.project, WORKFLOWS["plan"], host="claude").inspect(identifier)
        self.assertEqual((info.format, info.schema_version), ("unsupported", 2))
        selected = runtime.status(self.project, None, identifier, host="claude")
        self.assertEqual(selected["message"], "Started with DevFlow 0.2.x; this version cannot continue it")
        self.assert_not_accepted(self.prompt("/devflow:resume " + identifier),
                                 f"Run {identifier} was started with DevFlow 0.2.x; this version cannot continue it")
        self.plan_start()
        current = RunStore(self.project, WORKFLOWS["plan"], host="claude").inspect(self.record()["run"]["run_id"])
        self.assertEqual(current.schema_version, SCHEMA_VERSION)

    @staticmethod
    def old_id(flow, version):
        return f"20261101T12345{version}Z-{'a' if flow == 'plan' else 'b'}23456abcdef"

    def test_session_bound_to_an_old_run_is_released_by_the_next_prompt(self):
        for flow in ("plan", "implement"):
            for version, release in ((2, "0.2.x"), (3, "0.3.x"), (4, "an older version (run format 4)"),
                                     (5, "an older version (run format 5)"), (6, "0.4.x")):
                with self.subTest(flow=flow, version=version):
                    identifier = self.bind_to_old_run(identifier=self.old_id(flow, version), flow=flow,
                                                      version=version)
                    self.assertIsNone(self.tool("Write", file_path=str(self.project / "x.py")))
                    value = runtime.status(self.project, self.session, None, host="claude")
                    self.assertEqual((value["status"], value["owner_matches"]), ("unsupported", False))
                    self.assertIn(release, value["message"])
                    self.assertIsNone(self.prompt("hello"))
                    self.assertIsNone(self.record())  # Released by the next prompt.
                    self.assertTrue(self.run_dir(flow, identifier).exists())  # Never touched.

    def test_unreleased_and_last_released_formats_are_unsupported(self):
        # Formats 4 and 5 were never released (0.4.0 development), format 3 is 0.3.x,
        # format 6 is 0.4.x and format 7 is 0.5.x: none is continued.
        for version, release in ((3, "0.3.x"), (4, "an older version (run format 4)"),
                                 (5, "an older version (run format 5)"), (6, "0.4.x"), (7, "0.5.x")):
            for flow in ("plan", "implement"):
                with self.subTest(version=version, flow=flow):
                    identifier = self.bind_to_old_run(identifier=self.old_id(flow, version), flow=flow,
                                                      version=version)
                    info = RunStore(self.project, WORKFLOWS[flow], host="claude").inspect(identifier)
                    self.assertEqual((info.format, info.schema_version), ("unsupported", version))
                    self.assertEqual(runtime.status(self.project, None, identifier, host="claude")["message"],
                                     f"Started with DevFlow {release}; this version cannot continue it")
                    # Resuming it is not accepted, and the binding is released anyway.
                    self.assert_not_accepted(self.prompt("/devflow:resume " + identifier),
                                             f"Run {identifier} was started with DevFlow {release}")
                    self.assertIsNone(self.record())
                    # It never blocks a new start, in this session or another.
                    current = self.plan_start(session="new-" + flow + str(version))
                    self.engine("plan").cancel(current)
                    self.assertTrue(self.run_dir(flow, identifier).exists())

    def test_format_10_runs_of_0_12_are_unsupported_with_their_recorded_host(self):
        # 0.8.x–0.12.x wrote format 10 with its owner host; a 0.12.15 frozen config
        # still holds auto_accept_at_review_limit, and some ended auto_accepted.
        config = {"max_reviews": 6, "auto_accept_at_review_limit": False}
        for number, (flow, host, status) in enumerate((("plan", "claude", "auto_accepted"),
                                                       ("plan", "codex", "reviewing"),
                                                       ("implement", "devin", "auto_accepted"),
                                                       ("implement", "claude", "ready_review"))):
            with self.subTest(flow=flow, host=host, status=status):
                identifier = f"20261101T12345{number}Z-c23456abcdef"
                self.raw_run(flow, identifier, status=status, schema_version=10, owner_host=host,
                             owner_session="old-session", config=config)
                before = (self.run_dir(flow, identifier) / "state.json").read_bytes()
                info = RunStore(self.project, WORKFLOWS[flow], host="claude").inspect(identifier)
                self.assertEqual((info.format, info.schema_version), ("unsupported", 10))
                message = "Started with DevFlow 0.8.x–0.12.x; this version cannot continue it"
                selected = runtime.status(self.project, None, identifier, host="claude")
                self.assertEqual((selected["format"], selected["owner_host"], selected["status"],
                                  selected["message"]), ("unsupported", host, status, message))
                listed = [run for run in runtime.status(self.project, self.session, None, host="claude")["runs"]
                          if run["run_id"] == identifier]
                self.assertEqual((listed[0]["format"], listed[0]["owner_host"], listed[0]["message"]),
                                 ("unsupported", host, message))
                code, output, _ = self.invoke("--run", identifier, flow, "status")
                self.assertEqual(code, 2)
                self.assertIn("0.8.x–0.12.x", json.loads(output)["message"])
                self.assert_not_accepted(self.prompt("/devflow:resume " + identifier),
                                         f"Run {identifier} was started with DevFlow 0.8.x–0.12.x")
                # It never blocks a new start of either flow (an unfinished Implement run
                # in the same workspace included), and nothing above rewrote it.
                current = self.plan_start(session=f"new-{number}")
                self.engine("plan").cancel(current)
                current = self.implement_start(session=f"new-implement-{number}")
                self.engine("implement").cancel(current, f"new-implement-{number}", "test")
                self.assertEqual((self.run_dir(flow, identifier) / "state.json").read_bytes(), before)
        # Format 9 and earlier had no host field: they still show claude.
        identifier = self.raw_run("plan", "20261101T123459Z-d23456abcdef", status="reviewing", schema_version=9)
        self.assertEqual(runtime.status(self.project, None, identifier, host="claude")["owner_host"], "claude")

    def test_session_bound_to_a_0_2_run_reports_unsupported_until_released(self):
        identifier = self.bind_to_old_run()
        value = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual((value["status"], value["owner_matches"]), ("unsupported", False))
        self.assertEqual(value["message"], f"Run {identifier} was started with DevFlow 0.2.x; "
                                           "this version cannot continue it")
        code, output, _ = self.invoke("--session", self.session, "implement", "status")
        self.assertEqual(code, 2)
        self.assertIn("0.2.x", json.loads(output)["message"])
        self.assertIsNone(self.prompt("hello"))
        self.assertIsNone(self.record())  # Released by the next prompt.

    def test_resuming_a_0_2_run_is_not_accepted_and_releases_the_binding(self):
        identifier = self.bind_to_old_run()
        self.assert_not_accepted(self.prompt("/devflow:resume " + identifier), "0.2.x")
        self.assertIsNone(self.record())

    def test_pending_start_records_of_0_2_runs(self):
        self.bind_to_old_run(session="someone-else", pending=True)
        self.plan_start()  # Another session's created 0.2.x start never blocks.
        identifier = self.bind_to_old_run(session="third-session", pending=True, identifier=OTHER_ID)
        self.assertIsNone(self.prompt("hi", session="third-session"))
        self.assertIsNone(self.record("third-session"))  # Its own unapplied start is dropped.
        self.assertTrue(self.run_dir("implement", identifier).exists())

    def test_damaged_runs_are_shown_individually(self):
        for index, (version, extra) in enumerate(((None, {}), (True, {}), ("2", {}), (0, {}), (SCHEMA_VERSION + 1, {}),
                                                  (1, {"run_id": OTHER_ID}), (1, {"flow": "implement"}),
                                                  (1, {"flow": None}), (2, {"run_id": OTHER_ID}),
                                                  (2, {"project": "/elsewhere"}))):
            with self.subTest(version=version, extra=extra):
                identifier = f"20261101T12345{index}Z-123456abcdef"
                path = self.run_dir("plan", identifier) / "state.json"
                state = {"flow": "plan", "run_id": identifier, "status": "interview", "project": str(self.project), **extra}
                if version is not None:
                    state["schema_version"] = version
                atomic_json(path, state)
                overview = runtime.status(self.project, self.session, None, host="claude")
                listed = {item["run_id"]: item for item in overview["runs"]}
                self.assertEqual(listed[identifier]["format"], "invalid")
                self.assertIn("error", listed[identifier])
                with self.assertRaises(DevFlowError):
                    runtime.status(self.project, None, identifier, host="claude")
                # A damaged plan run occupies no workspace, so it never stops a start.
                started = self.plan_start(session=f"new-session-{index}")
                self.assertNotEqual(started, identifier)
                self.engine("plan").cancel(started)
                path.unlink()
                path.parent.rmdir()  # Only the damaged run's own directory.

    def test_old_per_workflow_session_directories_do_not_block_starts(self):
        old = self.project / ".devflow" / "sessions"
        (old / "plan").mkdir(parents=True)
        # A 0.1.x per-workflow session record; its content is never read.
        atomic_json(old / "plan" / ("a" * 64 + ".json"), {"run_id": "x"})
        (old / "implement").mkdir()
        self.assertEqual(runtime.status(self.project, self.session, None, host="claude")["sessions"]["invalid_records"], [])
        self.plan_start()
        self.assertTrue((old / "plan" / ("a" * 64 + ".json")).exists())  # Never read, never removed.

    def test_damaged_created_run_of_a_pending_start_is_shown_without_failing_status(self):
        original = sessions.write_record

        def fail_on_binding(project, record, workflows):
            if record["run"] is not None:
                raise OSError("simulated stop after creation")
            return original(project, record, workflows)

        with patch.object(sessions, "write_record", side_effect=fail_on_binding):
            self.assert_not_accepted(self.prompt("/devflow:plan Interrupted request"), "simulated stop")
        identifier = self.record()["pending_start"]["run_id"]
        atomic_json(self.run_dir("plan", identifier) / "state.json", {"schema_version": SCHEMA_VERSION, "status": []})
        overview = runtime.status(self.project, "other-session", None, host="claude")
        self.assertEqual(overview["runs"][0]["format"], "invalid")
        warnings = " ".join(runtime.record_warnings(self.project, host="claude"))
        self.assertIn(f"Run plan/{identifier} cannot be read:", warnings)
        self.assertNotIn("blocks", warnings)
        probe, interview, claude, which = UnifiedCliTests.doctor_patches(self)
        with probe, interview, claude, which:
            code, output, _ = self.invoke("doctor")
        self.assertEqual(code, 0, output)

    def test_oversized_start_prompt_is_not_accepted_before_anything_is_written(self):
        self.assert_not_accepted(self.prompt("/devflow:plan " + "x" * (4 * 1024 * 1024)), "4 MiB")
        self.assertFalse((self.project / ".devflow").exists())

    def test_incomplete_creation_is_listed_but_not_a_run(self):
        leftover = self.project / ".devflow" / "runs" / "plan" / ".creating-20261101T123456Z-123456abcdef"
        leftover.mkdir(parents=True)
        overview = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual(overview["incomplete_creations"], ["plan/" + leftover.name])
        self.assertEqual(overview["runs"], [])
        self.assertIn("Incomplete run creation plan/" + leftover.name + "; if no DevFlow start is still running, "
                      "a human may move it away", " ".join(runtime.record_warnings(self.project, host="claude")))
        self.plan_start()


class InterruptionTests(RuntimeFixture):
    def test_start_interrupted_before_binding_completes_on_the_next_prompt(self):
        original = sessions.write_record
        calls = []

        def fail_on_binding(project, record, workflows):
            calls.append(record)
            if record["run"] is not None:
                raise OSError("simulated stop after the run was created")
            return original(project, record, workflows)

        with patch.object(sessions, "write_record", side_effect=fail_on_binding):
            self.assert_not_accepted(self.prompt("/devflow:plan Interrupted request"), "simulated stop")
        pending = self.record()["pending_start"]
        self.assertTrue(self.run_dir("plan", pending["run_id"]).is_dir())
        self.assertIsNone(self.tool(file_path=str(self.project / "x.md")))  # Pending: nothing stopped or recorded.
        self.prompt("first answer")
        self.assertEqual(self.record()["run"], {"flow": "plan", "run_id": pending["run_id"]})

    def test_failed_in_hook_creation_clears_its_pending_start(self):
        atomic_json(self.project / "devflow.config.json", {"schema_version": 1, "plan": {"max_reviews": 100}})
        self.assert_not_accepted(self.prompt("/devflow:plan Request with an invalid configuration"), "max_reviews")
        self.assertIsNone(self.record())

    def test_start_killed_before_creation_is_abandoned_on_the_next_prompt(self):
        # A killed process leaves its pending start behind (no cleanup runs).
        pending = {"flow": "plan", "run_id": "20261101T123456Z-aaaaaaaaaaaa", "args": "Interrupted request",
                   "created_at": "2026-11-01T00:00:00+00:00",
                   "event": make_event(self.payload(prompt="/devflow:plan Interrupted request"), "prompt")}
        (self.project / ".devflow").mkdir()
        sessions.write_record(self.project, dict(sessions.empty_record(self.session, host="claude"), pending_start=pending), WORKFLOWS)
        # Another session's pending start blocks nothing.
        other = self.plan_start(session="other-session")
        self.assertEqual(self.record("other-session")["run"], {"flow": "plan", "run_id": other})
        self.assertIsNone(self.prompt("Hello again"))
        self.assertIsNone(self.record())

    def test_orphaned_started_run_can_be_taken_over_and_the_original_pending_is_dropped(self):
        original = sessions.write_record

        def fail_on_binding(project, record, workflows):
            if record["run"] is not None and record["session_id"] == self.session:
                raise OSError("simulated stop")
            return original(project, record, workflows)

        self.prompt("/devflow:implement feature.md")
        with patch.object(sessions, "write_record", side_effect=fail_on_binding):
            with self.assertRaises(OSError):
                runtime.runner_start(self.project, self.session, "implement", "feature.md", host="claude")
        identifier = self.record()["pending_start"]["run_id"]
        self.prompt("/devflow:resume " + identifier, session="rescue-session")
        self.assertEqual(self.engine("implement").status(identifier)["owner_session"], "rescue-session")
        self.prompt("I am back")
        self.assertIsNone(self.record())

    def test_resume_interrupted_before_ownership_moves_asks_to_resend(self):
        identifier = self.implement_start()
        with patch.object(RunStore, "transfer", side_effect=OSError("simulated stop")):
            self.assert_not_accepted(self.prompt("/devflow:resume " + identifier, session="new-session"),
                                     "simulated stop")
        self.assertEqual(self.record("new-session")["run"]["run_id"], identifier)
        self.assertEqual(self.engine("implement").status(identifier)["owner_session"], self.session)
        # Not the owner yet: no tool is stopped and nothing is recorded.
        self.assertIsNone(self.tool(file_path=str(self.project / "x.py"), session="new-session"))
        context = self.prompt("continue", session="new-session")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("/devflow:resume " + identifier, context)
        self.assertIsNone(self.tool("Read", file_path=str(self.plan_file)))  # The original owner keeps working.
        self.prompt("/devflow:resume " + identifier, session="new-session")
        self.assertEqual(self.engine("implement").status(identifier)["owner_session"], "new-session")

    def test_same_session_resume_interrupted_keeps_ownership(self):
        identifier = self.implement_start()
        with patch.object(RunStore, "transfer", side_effect=OSError("simulated stop")):
            self.assert_not_accepted(self.prompt("/devflow:resume " + identifier), "simulated stop")
        self.assertEqual(self.record()["run"]["run_id"], identifier)
        self.assertIsNone(self.tool("Read", file_path=str(self.plan_file)))

    def test_resume_is_exclusive(self):
        finished = self.plan_start()
        self.engine("plan").cancel(finished)
        self.prompt("next")
        active = self.implement_start()
        self.assert_not_accepted(self.prompt("/devflow:resume " + finished), "Finish or cancel")
        # A plan run occupies no workspace: another session resumes it beside the unfinished implementation.
        self.assertNotIn("did not accept", json.dumps(self.prompt("/devflow:resume " + finished, session="other-session")))
        self.assertEqual(self.engine("plan").status(finished)["owner_session"], "other-session")
        self.assertEqual(self.record("other-session")["run"], {"flow": "plan", "run_id": finished})
        self.assertEqual(self.record()["run"]["run_id"], active)


class SessionRecordTests(RuntimeFixture):
    def test_invalid_session_records_are_listed_and_never_block_starts(self):
        directory = self.project / ".devflow" / "sessions"
        good = sessions.empty_record("someone", host="claude")
        pending = {"flow": "implement", "run_id": OTHER_ID, "args": "x", "created_at": "t",
                   "event": make_event({"host": "claude", "prompt": "/devflow:implement x"}, "prompt")}
        cases = {
            "version": dict(good, schema_version=True, run={"flow": "plan", "run_id": OTHER_ID}),
            "both": dict(good, run={"flow": "plan", "run_id": OTHER_ID}, pending_start=pending),
            "flow": dict(good, run={"flow": "deploy", "run_id": OTHER_ID}),
            "run_id": dict(good, run={"flow": "plan", "run_id": "../x"}),
            "args": dict(good, pending_start=dict(pending, args=3)),
            "event": dict(good, pending_start=dict(pending, event=dict(pending["event"], event_id="evt-1"))),
        }
        for name, record in cases.items():
            with self.subTest(case=name):
                path = sessions.session_path(self.project, "someone")
                atomic_json(path, record)
                overview = runtime.status(self.project, self.session, None, host="claude")
                self.assertEqual(overview["sessions"]["invalid_records"][0]["record"], path.name)
                started = self.plan_start(session=f"starter-{name}")
                self.engine("plan").cancel(started)
                path.unlink()
        misplaced = directory / ("0" * 64 + ".json")
        atomic_json(misplaced, good | {"run": {"flow": "plan", "run_id": OTHER_ID}})
        self.assertIn("does not match", runtime.status(self.project, self.session, None, host="claude")["sessions"]["invalid_records"][0]["error"])

    def test_record_with_non_string_flow_is_listed_as_invalid(self):
        pending = {"flow": [], "run_id": OTHER_ID, "args": "x", "created_at": "t",
                   "event": make_event({"host": "claude", "prompt": "/devflow:plan x"}, "prompt")}
        for record in (dict(sessions.empty_record("someone", host="claude"), run={"flow": [], "run_id": OTHER_ID}),
                       dict(sessions.empty_record("someone", host="claude"), run={"flow": {}, "run_id": OTHER_ID}),
                       dict(sessions.empty_record("someone", host="claude"), pending_start=pending)):
            with self.subTest(record=record):
                path = sessions.session_path(self.project, "someone")
                atomic_json(path, record)
                overview = runtime.status(self.project, self.session, None, host="claude")
                self.assertEqual(overview["sessions"]["invalid_records"][0]["record"], path.name)
                path.unlink()

    def test_pending_start_whose_run_path_is_a_link_does_not_break_status(self):
        target = self.base / "elsewhere"
        target.mkdir()
        runs = self.project / ".devflow" / "runs" / "plan"
        runs.mkdir(parents=True)
        try:
            (runs / OTHER_ID).symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Creating symlinks requires OS permission")
        pending = {"flow": "plan", "run_id": OTHER_ID, "args": "x", "created_at": "t",
                   "event": make_event({"host": "claude", "prompt": "/devflow:plan x"}, "prompt")}
        sessions.write_record(self.project, dict(sessions.empty_record("someone", host="claude"), pending_start=pending), WORKFLOWS)
        overview = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual([item["format"] for item in overview["runs"]], ["invalid"])
        self.assertEqual(overview["sessions"]["invalid_records"], [])
        runtime.record_warnings(self.project, host="claude")

    def test_stale_binding_reports_owner_mismatch(self):
        identifier = self.implement_start()
        self.prompt("/devflow:resume " + identifier, session="other-session")
        value = runtime.status(self.project, self.session, None, host="claude")
        self.assertEqual((value["status"], value["owner_matches"]), ("stale", False))
        events = len(read_json(self.run_dir("implement", identifier) / "state.json")["event_ids"])
        context = self.prompt("What does the plan say?")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("no longer owns DevFlow run " + identifier, context)
        self.assertEqual(len(read_json(self.run_dir("implement", identifier) / "state.json")["event_ids"]), events)
        # A stale session is never stopped and never recorded, not even its questions or stops.
        self.assertIsNone(self.tool("Read", file_path=str(self.plan_file)))
        self.assertIsNone(self.tool("Bash", command="grep -rn VALUE ."))
        self.assertIsNone(self.tool("Write", file_path=str(self.project / "x.py")))
        self.assertIsNone(self.ask("stale-q", questions=[{"question": "q?"}]))
        self.assertIsNone(runtime.handle_hook(self.payload(event="PostToolUse", tool_name="AskUserQuestion",
                                                           tool_use_id="stale-q", tool_input={"questions": []},
                                                           tool_response="Yes"), PLUGIN, host="claude"))
        self.assertIsNone(runtime.handle_hook(self.payload(event="Stop"), PLUGIN, host="claude"))
        self.assertEqual(len(read_json(self.run_dir("implement", identifier) / "state.json")["event_ids"]), events)


class ProjectResolutionTests(RuntimeFixture):
    """Hooks find the project from CLAUDE_PROJECT_DIR (the session's start directory)."""

    def hook_from(self, cwd, environ, event="UserPromptSubmit", **fields):
        payload = self.payload(event=event, **fields)
        payload["cwd"] = str(cwd)
        return runtime.handle_hook(payload, PLUGIN, environ, host="claude")

    def elsewhere(self):
        other = self.base / "another repository"
        (other / ".git").mkdir(parents=True, exist_ok=True)
        return other

    def recorded(self, identifier):
        return len(read_json(self.run_dir("plan", identifier) / "state.json")["event_ids"])

    def test_the_project_directory_wins_over_a_cwd_in_another_repository(self):
        identifier = self.plan_start()
        before = self.recorded(identifier)
        context = self.hook_from(self.elsewhere(), {"CLAUDE_PROJECT_DIR": str(self.project)},
                                 prompt="Continue planning")
        self.assertIn("recorded_event_id", context["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.recorded(identifier), before + 1)
        # A question asked from that cwd is recorded in the project's run too.
        self.assertIsNone(self.hook_from(self.elsewhere(), {"CLAUDE_PROJECT_DIR": str(self.project)},
                                         event="PreToolUse", tool_name="AskUserQuestion", tool_use_id="q-elsewhere",
                                         tool_input={"questions": [{"question": "Scope?"}]}))
        self.assertEqual(self.recorded(identifier), before + 2)
        # Without the variable, the foreign cwd is a different (inert) project.
        self.assertIsNone(self.hook_from(self.elsewhere(), {}, prompt="Continue planning"))

    def test_unset_or_empty_falls_back_to_the_cwd(self):
        identifier = self.plan_start()
        for environ in ({}, {"CLAUDE_PROJECT_DIR": ""}):
            with self.subTest(environ=environ):
                before = self.recorded(identifier)
                self.assertIsNotNone(self.hook_from(self.project, environ, prompt="More detail"))
                self.assertEqual(self.recorded(identifier), before + 1)

    def test_an_invalid_value_is_an_error(self):
        afile = self.base / "a file"
        afile.write_text("x", encoding="utf-8")
        for value in ("relative/project", str(self.base / "missing"), str(afile)):
            with self.subTest(value=value), self.assertRaisesRegex(DevFlowError, "CLAUDE_PROJECT_DIR"):
                self.hook_from(self.project, {"CLAUDE_PROJECT_DIR": value}, prompt="hello")

    def test_a_subdirectory_resolves_to_the_project_root(self):
        identifier = self.plan_start()
        sub = self.project / "src" / "deep"
        sub.mkdir(parents=True)
        before = self.recorded(identifier)
        self.assertIsNotNone(self.hook_from(sub, {"CLAUDE_PROJECT_DIR": str(sub)}, prompt="Look here"))
        self.assertEqual(self.recorded(identifier), before + 1)

    def test_a_hook_that_cannot_find_its_project_or_session_record_exits_1_and_stops_nothing(self):
        self.plan_start()
        record = next((self.project / ".devflow" / "sessions").glob("*.json"))
        original = record.read_bytes()

        def run_hook(env: dict) -> subprocess.CompletedProcess:
            payload = json.dumps(dict(self.payload(prompt="Hello"), cwd=str(self.project)))
            return subprocess.run([sys.executable, "-B", str(SCRIPT), "--host", "claude", "hook"], input=payload, capture_output=True,
                                  encoding="utf-8", timeout=30, shell=False, env=dict(os.environ, **env))

        cases = (("a broken session record", {"CLAUDE_PROJECT_DIR": str(self.project)}, b"{", record.name),
                 ("a relative CLAUDE_PROJECT_DIR", {"CLAUDE_PROJECT_DIR": "relative/dir"}, None,
                  "CLAUDE_PROJECT_DIR must be an absolute directory"),
                 ("a missing CLAUDE_PROJECT_DIR", {"CLAUDE_PROJECT_DIR": str(self.project / "missing")}, None,
                  "CLAUDE_PROJECT_DIR does not name an existing directory"))
        for name, env, damaged, reason in cases:
            with self.subTest(case=name):
                record.write_bytes(damaged if damaged is not None else original)
                try:
                    result = run_hook(env)
                finally:
                    record.write_bytes(original)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("DevFlow hook failed", result.stderr)
                self.assertIn(reason, result.stderr)
        # Each case starts from the intact record: the same hook succeeds with it.
        self.assertEqual(run_hook({"CLAUDE_PROJECT_DIR": str(self.project)}).returncode, 0)

    def test_the_real_hook_entry_point_reads_the_environment(self):
        identifier = self.plan_start()
        payload = json.dumps(dict(self.payload(prompt="From a worktree"), cwd=str(self.elsewhere())))
        env = dict(os.environ, CLAUDE_PROJECT_DIR=str(self.project))
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--host", "claude", "hook"], input=payload, capture_output=True,
                                encoding="utf-8", timeout=30, shell=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("recorded_event_id", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(self.recorded(identifier) >= 2)


class UnifiedCliTests(RuntimeFixture):
    def process(self, *args, payload=""):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), "--host", "claude", "--project", str(self.project), *args],
                              input=payload, capture_output=True, encoding="utf-8", timeout=30, shell=False)

    def test_help_version_and_workflow_help_are_text(self):
        for args, expected in ((("--version",), "devflow " + __version__), (("--help",), "DevFlow"),
                               (("plan", "--help"), "seal"), (("implement", "--help"), "checkpoint"),
                               (("implement", "start", "--help"), "--plan")):
            with self.subTest(args=args):
                result = self.process(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)

    def test_usage_errors_and_late_globals_are_json(self):
        for args in (("plan", "hook"), ("implement", "hook"), ("plan",), ("implement", "checkpoint"),
                     ("plan", "--project", str(self.base), "status"),
                     ("implement", "--session", "other", "start"),
                     ("status", "--run", "arbitrary"), ("deploy",), ("plan", "seal", "--bogus", "x")):
            with self.subTest(args=args):
                code, output, error = self.invoke(*args)
                self.assertEqual((code, error), (2, ""))
                value = json.loads(output)
                self.assertEqual(value["error"], "UsageError")
                self.assertFalse(value["automatic_retry"])

    def test_global_status_on_idle_project_is_json_and_nonmutating(self):
        code, output, error = self.invoke("status")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["status"], "idle")
        self.assertFalse((self.project / ".devflow").exists())

    def test_real_hook_failure_exits_1_never_2(self):
        # Exit status 2 would make Claude Code block the tool or the prompt.
        for payload in ("not json", "[]", json.dumps({"hook_event_name": "PreToolUse"}),
                        json.dumps(self.payload(prompt=None)),
                        json.dumps(self.payload(event="PreToolUse", session="../bad session", tool_name="Write"))):
            with self.subTest(payload=payload):
                failed = self.process("hook", payload=payload)
                self.assertEqual((failed.returncode, failed.stdout), (1, ""))
                self.assertIn("DevFlow hook failed", failed.stderr)

    def test_in_process_hook_failure_exits_1_never_2(self):
        for payload in ("{", json.dumps({"hook_event_name": "PostToolUse"}),
                        json.dumps({"hook_event_name": "UserPromptSubmit", "cwd": 3})):
            with self.subTest(payload=payload):
                out, err = io.StringIO(), io.StringIO()
                with patch.object(sys, "stdin", io.StringIO(payload)), redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["--host", "claude", "hook"])
                self.assertEqual((code, out.getvalue()), (1, ""))
                self.assertIn("DevFlow hook failed", err.getvalue())

    def test_an_event_the_hook_does_not_handle_is_silent(self):
        for payload in ({"hook_event_name": "Stop"}, {"hook_event_name": "Stop", "cwd": 3},
                        {"hook_event_name": "SessionStart"}):
            with self.subTest(payload=payload):
                result = self.process("hook", payload=json.dumps(payload))
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse((self.project / ".devflow").exists())

    def test_real_hook_reports_a_command_error_as_context_with_exit_0(self):
        result = self.process("hook", payload=json.dumps(self.payload(prompt="/devflow:implement")))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("DevFlow did not accept /devflow:implement",
                      json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertFalse((self.project / ".devflow").exists())

    def test_real_unrelated_hook_is_silent(self):
        result = self.process("hook", payload=json.dumps(self.payload(prompt="ordinary conversation")))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse((self.project / ".devflow").exists())

    def test_runner_start_creates_implementation_only_from_the_pending_start(self):
        self.prompt("/devflow:implement feature.md")
        code, output, error = self.invoke("--session", self.session, "implement", "start", "--plan", str(self.plan_file))
        self.assertEqual((code, error), (0, ""), output)
        state = json.loads(output)
        self.assertEqual((state["flow"], state["status"]), ("implement", "implementing"))
        self.assertEqual(Path(state["run_dir"]).parent, self.project / ".devflow" / "runs" / "implement")
        self.assertFalse((self.project / ".devflow" / "runs" / "plan").exists())

    def test_cli_start_requires_this_sessions_pending_start(self):
        self.plan_start()
        code, output, _ = self.invoke("--session", "second-session", "implement", "start", "--plan", str(self.plan_file))
        self.assertEqual(code, 2)
        self.assertIn("explicit /devflow:implement", output)
        self.assertFalse((self.project / ".devflow" / "runs" / "implement").exists())

    def doctor_patches(self, skill_report=None, supported=True, which=None):
        skill_report = skill_report or {"configured_name": "grilling", "status": "available", "static_ready": True,
                                        "runtime_verified": False, "reason": "Fixture metadata permits invocation"}
        return (patch("devflow_core.common.reviewers.preflight", return_value={"offline": True}),
                patch("devflow_core.plan.interview.inspect_interview_skill", return_value=skill_report),
                patch.object(cli, "claude_version", return_value={"supported": supported, "version": "2.1.316"}),
                patch.object(cli.shutil, "which", side_effect=which or (lambda name: "/synthetic/available")))

    def test_doctor_is_offline_and_reports_minimum_supported_claude(self):
        probe, interview, claude, which = self.doctor_patches()
        with probe as preflight, interview, claude, which:
            code, output, error = self.invoke("doctor")
        self.assertEqual((code, error), (0, ""))
        report = json.loads(output)
        self.assertEqual(report["minimum_claude_code"], "2.1.316")
        self.assertTrue(report["ready"], report)
        self.assertEqual(report["workflows"]["plan"]["interview_skill"]["status"], "available")
        self.assertEqual(report["workflows"]["plan"]["configuration_source"], "project_settings")
        self.assertFalse(report["python"]["fixed_minor"])
        self.assertEqual(preflight.call_count, 2)  # Shared provider probes are cached.
        # Every workflow checks its reviewers in the project.
        self.assertEqual({call.kwargs["cwd"] for call in preflight.call_args_list}, {self.project})
        self.assertEqual(report["reviewer_cwd"], str(self.project))
        self.assertFalse((self.project / ".devflow").exists())

    def test_doctor_missing_interview_does_not_block_implementation_readiness(self):
        for status in ("missing", "blocked", "ambiguous", "invalid", "unverified"):
            skill_report = {"configured_name": "grilling", "status": status, "static_ready": False,
                            "runtime_verified": False, "reason": "Fixture " + status}
            probe, interview, claude, which = self.doctor_patches(skill_report)
            with self.subTest(status=status), probe, interview, claude, which:
                code, output, error = self.invoke("doctor")
            self.assertEqual((code, error), (0, ""))
            report = json.loads(output)
            self.assertFalse(report["ready"])
            self.assertFalse(report["workflows"]["plan"]["ready"])
            self.assertTrue(report["workflows"]["plan"]["reviewers_ready"])
            self.assertTrue(report["workflows"]["implement"]["ready"])
            self.assertNotIn("interview_skill", report["workflows"]["implement"])

    def test_doctor_old_claude_or_missing_uv_is_not_ready(self):
        for supported, which in ((False, None), (True, lambda name: None if name == "uv" else "/synthetic/tool")):
            probe, interview, claude, which_patch = self.doctor_patches(supported=supported, which=which)
            with self.subTest(supported=supported), probe, interview, claude, which_patch:
                code, output, _ = self.invoke("doctor")
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(output)["ready"])

    def test_doctor_warns_about_unreadable_records(self):
        self.prompt("/devflow:implement feature.md", session="lost-session")  # A pending start blocks nothing.
        atomic_json(self.run_dir("implement", OTHER_ID) / "state.json", {"schema_version": SCHEMA_VERSION, "status": []})
        plan_id = "20261101T123456Z-cccccccccccc"
        atomic_json(self.run_dir("plan", plan_id) / "state.json", {"schema_version": SCHEMA_VERSION, "status": []})
        probe, interview, claude, which = self.doctor_patches()
        with probe, interview, claude, which:
            code, output, _ = self.invoke("doctor")
        warnings = json.loads(output)["warnings"]
        self.assertNotIn("Pending", " ".join(warnings))
        self.assertTrue(any(item.startswith(f"Run implement/{OTHER_ID} cannot be read and blocks implement starts "
                                            "and resumes: ") for item in warnings), warnings)
        self.assertTrue(any(item.startswith(f"Run plan/{plan_id} cannot be read: ") for item in warnings), warnings)

    def test_claude_version_probe_never_authenticates_or_uses_shell(self):
        result = subprocess.CompletedProcess(["claude", "--version"], 0, "2.1.316 (Claude Code)\n", "")
        with patch.object(cli.shutil, "which", return_value="/safe/claude"), \
             patch("devflow_core.common.hosts.diagnostics.subprocess.run", return_value=result) as execute:
            report = cli.claude_version()
        self.assertTrue(report["supported"])
        self.assertEqual(execute.call_args.args[0], ["/safe/claude", "--version"])
        self.assertFalse(execute.call_args.kwargs["shell"])


class RegistryTests(RuntimeFixture):
    def test_a_registered_workflow_is_routed_without_router_or_cli_changes(self):
        from devflow_core.common.workflow import Workflow

        class Dummy(Workflow):
            name = "dummy"
            statuses = frozenset({"working", "completed", "exhausted", "cancelled", "accepted"})

            def normalize_args(self, raw, project):
                return raw.strip()

            def register_commands(self, commands):
                commands.add_parser("status")

        with patch.dict(WORKFLOWS, {"dummy": Dummy()}):
            self.assertEqual(runtime.public_command("/devflow:dummy go", host="claude"), ("dummy", "go"))
            args = cli.parser().parse_args(["--host", "claude", "dummy", "status"])
            self.assertEqual((args.command, args.action), ("dummy", "status"))
            self.assertIn("dummy", runtime.stores(self.project, host="claude"))
            self.assertEqual(runtime.status(self.project, self.session, None, host="claude")["runs"], [])

    def test_a_registered_workflow_with_a_deferred_start_reaches_its_build_start(self):
        """Its start command's event has no ``operation`` (that list is fixed); only a workflow
        that can be chained requires one, so this start is not refused."""
        from devflow_core.common.workflow import Workflow

        class Deferred(Workflow):
            name = "deferred"
            statuses = frozenset({"working", "completed", "exhausted", "cancelled", "accepted"})
            start_option = "--target"

            def normalize_args(self, raw, project):
                return raw.strip()

            def load_config(self, documents):
                return {}

            def build_start(self, project, pending, options, scratch, *, project_config):
                raise RuntimeError("reached build_start")

        with patch.dict(WORKFLOWS, {"deferred": Deferred()}):
            self.prompt("/devflow:deferred go")
            self.assertEqual(self.record()["pending_start"]["event"]["payload"].get("operation"), None)
            with self.assertRaisesRegex(RuntimeError, "reached build_start"):
                runtime.runner_start(self.project, self.session, "deferred", "go", host="claude")



class ParallelRunTests(RuntimeFixture):
    """Plan runs never block each other; an implementation run blocks only its own workspace."""

    def events(self, flow, run_id):
        return len(read_json(self.run_dir(flow, run_id) / "state.json")["event_ids"])

    def broken_implementation(self, identifier="20261101T123456Z-dddddddddddd"):
        atomic_json(self.run_dir("implement", identifier) / "state.json", {"schema_version": SCHEMA_VERSION, "status": []})
        return identifier

    def test_an_unreadable_implementation_run_stops_implementation_but_not_plans(self):
        unfinished = self.implement_start(session="implementer")
        broken = self.broken_implementation()
        self.prompt("/devflow:implement feature.md", session="second-implementer")
        with self.assertRaisesRegex(DevFlowError, f"Run implement/{broken} cannot be read .*its workspace is unknown"):
            runtime.runner_start(self.project, "second-implementer", "implement", "feature.md", host="claude")
        # Even resuming another unfinished implementation run waits for the unreadable one to be preserved.
        self.assert_not_accepted(self.prompt("/devflow:resume " + unfinished, session="resumer"),
                                 f"Run implement/{broken} cannot be read")
        self.assertEqual(self.engine("implement").status(unfinished)["owner_session"], "implementer")
        self.plan_start(session="planner")

    def test_entries_that_are_not_runs_never_block_and_are_warned_about(self):
        for flow in ("plan", "implement"):
            directory = self.project / ".devflow" / "runs" / flow
            directory.mkdir(parents=True, exist_ok=True)
            (directory / ".DS_Store").write_bytes(b"finder metadata")
        self.implement_start(session="implementer")
        self.plan_start(session="planner")
        warnings = runtime.record_warnings(self.project, host="claude")
        for flow in ("plan", "implement"):
            self.assertIn(f"Run {flow}/.DS_Store cannot be read: Not a run directory name", warnings)
        self.assertNotIn("blocks", " ".join(warnings))

    def test_a_summary_failure_is_shown_by_status_but_is_not_a_doctor_warning(self):
        identifier = self.implement_start()
        with patch.object(WORKFLOWS["implement"], "summary", side_effect=KeyError("missing")):
            listed = runtime.status(self.project, "other-session", None, host="claude")["runs"]
            self.assertEqual((listed[0]["run_id"], listed[0]["format"]), (identifier, "invalid"))
            self.assertNotIn(identifier, " ".join(runtime.record_warnings(self.project, host="claude")))

    def test_parallel_plans_record_only_their_own_session_events(self):
        runs = {session: self.plan_start(session=session) for session in ("planner-a", "planner-b", "planner-c")}
        self.assertEqual(len(set(runs.values())), 3)
        before = {session: self.events("plan", run_id) for session, run_id in runs.items()}
        self.prompt("An answer for the second plan only", session="planner-b")
        after = {session: self.events("plan", run_id) for session, run_id in runs.items()}
        self.assertEqual(after, dict(before, **{"planner-b": before["planner-b"] + 1}))

    def blocked_preparation(self):
        """Start ``implement start`` in a thread and hold it inside its preparation (no lock held)."""
        entered, release = threading.Event(), threading.Event()
        original = WORKFLOWS["implement"].build_start
        result = {}

        def build_start(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return original(*args, **kwargs)

        def start():
            try:
                result["status"] = runtime.runner_start(self.project, self.session, "implement", "feature.md",
                                                        host="claude")
            except Exception as exc:  # noqa: BLE001 - examined by each test
                result["error"] = exc

        self.prompt("/devflow:implement feature.md")
        patcher = patch.object(WORKFLOWS["implement"], "build_start", side_effect=build_start)
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = threading.Thread(target=start)
        thread.start()
        self.assertTrue(entered.wait(10))

        def finish():
            release.set()
            thread.join(10)
            patcher.stop()
            return result
        return finish

    def test_another_sessions_start_is_not_delayed_by_a_preparing_implementation(self):
        finish = self.blocked_preparation()
        # /devflow:plan enters _submit and takes dispatch_lock within the patched HOOK_WAIT (0.2 s). An ordinary
        # prompt of a session without a record, /devflow:status and /devflow:doctor return before _submit and
        # take no lock, so they could not show that the preparation holds no lock.
        identifier = self.plan_start(session="planner")
        self.assertEqual(self.record("planner")["run"], {"flow": "plan", "run_id": identifier})
        result = finish()
        self.assertNotIn("error", result)
        self.assertEqual(self.record()["run"], {"flow": "implement", "run_id": result["status"]["run_id"]})

    def test_status_and_doctor_during_a_preparation_list_it_without_changing_anything(self):
        finish = self.blocked_preparation()
        before = sorted((path, path.read_bytes() if path.is_file() else None)
                        for path in (self.project / ".devflow").rglob("*"))
        overview = runtime.status(self.project, "other-session", None, host="claude")
        pending = self.record()["pending_start"]["run_id"]
        self.assertEqual(overview["incomplete_creations"], [f"implement/.creating-{pending}.start"])
        self.assertIn(f"Incomplete run creation implement/.creating-{pending}.start; if no DevFlow start is still "
                      "running, a human may move it away", runtime.record_warnings(self.project, host="claude"))
        after = sorted((path, path.read_bytes() if path.is_file() else None)
                       for path in (self.project / ".devflow").rglob("*"))
        self.assertEqual(after, before)
        self.assertNotIn("error", finish())

    def test_a_start_abandoned_during_its_preparation_creates_nothing(self):
        finish = self.blocked_preparation()
        self.assertIsNone(self.prompt("Never mind, do something else"))  # Drops the pending start.
        self.assertIsNone(self.record())
        result = finish()
        self.assertRegex(str(result["error"]), "Start only from an explicit /devflow:implement command")
        root = self.project / ".devflow" / "runs" / "implement"
        self.assertEqual(sorted(path.name for path in root.iterdir()) if root.exists() else [], [])


class CallerSessionTests(RuntimeFixture):
    """``CLAUDE_CODE_SESSION_ID`` names the actual calling conversation.

    An Orca rewind forks to a new Claude session while the run's instructions
    still carry the old ``--session`` value. A command that changes a run must
    stop then; looking is always allowed.
    """

    def test_a_start_from_a_forked_conversations_old_session_is_refused(self):
        self.prompt("/devflow:implement feature.md")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            with self.assertRaisesRegex(DevFlowError, "not this conversation's session"):
                runtime.runner_start(self.project, self.session, "implement", "feature.md", host="claude")
        self.assertIsNone(self.record()["run"])
        # With no claim about the calling conversation (a terminal), the same start runs.
        status = runtime.runner_start(self.project, self.session, "implement", "feature.md", host="claude")
        self.assertEqual(status["status"], "implementing")

    def test_an_owned_command_from_a_forked_conversation_is_refused_with_guidance(self):
        run_id = self.implement_start()
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            code, out, _ = self.invoke("--session", self.session, "--run", run_id,
                                       "implement", "cancel", "--reason", "stop")
            self.assertEqual(code, 2)
            message = json.loads(out)["message"]
            self.assertIn("not this conversation's session", message)
            self.assertIn("/devflow:resume " + run_id, message)
            self.assertIn("implement cancel --reason", message)
            # The message names no real path: placeholders only, as the README's recover example does.
            self.assertIn('"PLUGIN_DIR', message)
            self.assertNotIn(str(self.project), message)
            self.assertNotIn(str(self.base), message)
        self.assertEqual(self.engine("implement").status(run_id)["status"], "implementing")
        # Read-only commands, hooks, and the human-only recover are unaffected.
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            code, out, _ = self.invoke("--session", self.session, "--run", run_id, "implement", "status")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "implementing")
            code, out, _ = self.invoke("--session", self.session, "--run", run_id, "implement", "doctor")
            self.assertEqual(code, 0)
            self.assertIn("hookSpecificOutput", self.prompt("an ordinary prompt"))

    def test_recover_from_a_forked_conversation_still_works(self):
        # Human-only recover is owner-independent: the forked conversation may
        # end an interrupted dispatch even though it cannot run owned commands.
        run_id = self.implement_start()
        state_path = self.run_dir("implement", run_id) / "state.json"
        stored = read_json(state_path)
        atomic_json(state_path, dict(stored, status="checking", inflight={
            "kind": "check", "number": 1, "reviewer_id": None, "target": None,
            "started_at": stored["created_at"]}))
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            code, out, _ = self.invoke("--session", self.session, "--run", run_id,
                                       "implement", "recover", "--confirm-process-stopped")
            self.assertEqual(code, 0, out)
        recovered = self.engine("implement").status(run_id)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertIsNone(recovered["inflight"])

    def test_the_same_caller_session_and_no_claim_still_pass(self):
        run_id = self.implement_start()
        for environ in ({"CLAUDE_CODE_SESSION_ID": self.session}, {}):
            with self.subTest(environ=environ), patch.dict(os.environ, environ):
                code, out, _ = self.invoke("--session", self.session, "--run", run_id,
                                           "implement", "cancel", "--reason", "stop")
                self.assertEqual(code, 0)
                self.assertEqual(self.engine("implement").status(run_id)["status"], "cancelled")
                run_id = self.implement_start()

    def test_other_hosts_have_no_caller_session(self):
        from devflow_core.common.sessions import caller_session, require_caller
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            for host in ("codex", "devin"):
                self.assertIsNone(caller_session(host))
                require_caller(host, "owner-session", flow="implement", run_id="x")  # No raise.

    def test_status_from_a_fork_shows_no_usable_answers(self):
        run_id = self.implement_start()
        engine = self.engine("implement")
        path = self.run_dir("implement", run_id) / "draft" / "questions.json"
        write_new(path, [json.dumps({"reason": "Decide.", "questions": ["Continue?"]}).encode()])
        engine.escalate(run_id, self.session, path)
        self.ask("asked", questions=[{"question": "Continue?"}])
        self.tool_use("asked")
        runtime.handle_hook(self.payload(event="PostToolUse", tool_name="AskUserQuestion", tool_use_id="asked",
                                         tool_input={"questions": [{"question": "Continue?"}]},
                                         tool_response={"answers": {"Continue?": "Yes"}}), PLUGIN, host="claude")
        self.assertEqual(len(engine.status(run_id)["human_events"]), 1)
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            status = engine.status(run_id)
        self.assertEqual(status["human_events"], [])
        self.assertEqual([item["reason"] for item in status["excluded_human_events"]],
                         ["the calling conversation is not the run's owner session"])
        # The same status from the owning conversation keeps the answer.
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": self.session}):
            self.assertEqual(len(engine.status(run_id)["human_events"]), 1)

    def tool_use(self, tool_use_id):
        """The question's tool_use record in the session transcript, a real chain record."""
        record = {"type": "assistant", "uuid": "transcript-" + tool_use_id, "parentUuid": None,
                  "message": {"role": "assistant", "content": [
                      {"type": "tool_use", "id": tool_use_id, "name": "AskUserQuestion",
                       "input": {"questions": [{"question": "Continue?"}]}}]}}
        with self.transcript.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


class FlowStartTests(RuntimeFixture):
    """The flow command starts a Plan run marked by its own request.json (plan 4.2, 4.3)."""

    def flow_run(self, text, session=None, host="claude"):
        session = session or self.session
        if host == "claude":
            self.prompt(text, session=session)
        else:
            from devflow_core.common.hosts import HOSTS
            profile = HOSTS[host]
            payload = dict(self.payload(session=session, prompt=text, turn_id="flow-turn"), host=host)
            environ = {profile.project_variable: str(self.project)} if profile.project_variable else {}
            runtime.handle_hook(payload, PLUGIN, environ=environ, host=host)
        record = sessions.read_record(self.project, session, WORKFLOWS, host)
        self.assertEqual(record["run"]["flow"], "plan")
        return record["run"]["run_id"]

    def test_flow_starts_a_marked_plan_run_and_plan_does_not(self):
        raw = "/devflow:flow -- 依頼"
        run_id = self.flow_run(raw)
        request = read_json(self.run_dir("plan", run_id) / "request.json")
        self.assertEqual((request["request"], request["raw_prompt"]), ("依頼", raw))
        status = self.engine("plan").status(run_id)
        self.assertIs(status["continues_to_implement"], True)
        self.assertNotIn("flow_marker_error", status)
        plain = self.plan_start(session="plain-plan")
        self.assertIs(self.engine("plan").status(plain)["continues_to_implement"], False)

    def test_codex_flow_command_marks_its_run(self):
        run_id = self.flow_run("$devflow:flow 依頼", session="codex-flow", host="codex")
        engine = WORKFLOWS["plan"].engine(self.project, host="codex")
        self.assertIs(engine.status(run_id)["continues_to_implement"], True)

    def test_startup_options_of_flow_apply_to_plan(self):
        run_id = self.flow_run("/devflow:flow --max-reviews 2 -- 依頼")
        self.assertEqual(read_json(self.run_dir("plan", run_id) / "config.json")["max_reviews"], 2)
        self.assertEqual(read_json(self.run_dir("plan", run_id) / "request.json")["request"], "依頼")

    def test_the_interview_mode_of_flow_applies_to_plan(self):
        run_id = self.flow_run("/devflow:flow --interview-auto recommended -- 依頼")
        self.assertEqual(read_json(self.run_dir("plan", run_id) / "config.json")["interview_auto"], "recommended")

    def test_an_unverifiable_marker_keeps_status_context_and_doctor(self):
        run_id = self.flow_run("/devflow:flow -- 依頼")
        (self.run_dir("plan", run_id) / "request.json").write_text('{"raw_prompt":"/devflow:flow x"}',
                                                                   encoding="utf-8")
        status = self.engine("plan").status(run_id)
        self.assertEqual(status["status"], "interview")
        self.assertIsNone(status["continues_to_implement"])
        self.assertIn("cannot be verified", status["flow_marker_error"])
        context = self.prompt("ordinary message during the interview")
        text = context["hookSpecificOutput"]["additionalContext"]
        fields = json.JSONDecoder().raw_decode(text, text.index('{"run_id"'))[0]
        self.assertIsNone(fields["continues_to_implement"])
        self.assertIn("cannot be verified", fields["flow_marker_error"])
        for args in (("--run", run_id, "plan", "doctor"), ("--session", self.session, "plan", "doctor")):
            with self.subTest(args=args), patch("devflow_core.cli.host_version",
                                                return_value={"version": None, "supported": True}):
                code, output, _ = self.invoke(*args)
                self.assertEqual(code, 0, output)
                report = json.loads(output)
                self.assertIn("cannot be verified", report["flow_marker_error"])
                self.assertNotIn("flow_warnings", report)
        with self.assertRaisesRegex(DevFlowError, "cannot be verified|Immutable artifact"):
            runtime.runner_start_from_plan(self.project, self.session, run_id, {}, host="claude")
        self.assertFalse((self.project / ".devflow" / "runs" / "implement").exists())



class ChainedStartTests(PlanRunFixture):
    """``implement start --from-plan``: a flow's Implement run, chained from its Plan run (plan 4.4)."""
    BEFORE, AFTER = "2026-11-28T00:00:00+00:00", "2026-11-28T00:00:01+00:00"
    FLOW = ("/devflow:flow --reviewer codex flow-model low --reviewer opencode flow-model low --max-reviews 2 "
            "-- 移行計画を作る。")

    def setUp(self):
        super().setUp()
        skip_reviewer_checks(self)
        self.settings({})
        # The Plan run's last prompt and its ending fall in different seconds (check 6 compares seconds).
        self.time = self.BEFORE
        clock = patch("devflow_core.common.runs.now", side_effect=lambda: self.time)
        clock.start()
        self.addCleanup(clock.stop)

    def settings(self, plan, mode="files"):
        atomic_json(self.project / "devflow.config.json",
                    {"schema_version": 1, "plan": plan, "implement": {"snapshot": {"mode": mode}}})

    def ended(self, status="completed", request=None, publish=True):
        """A Plan run ended ``status`` one second after its last prompt (published unless told not to)."""
        if status == "auto_accepted":
            self.settings({"review_limit_auto": "continue_accept"})
        self.ready(request=request or self.FLOW)
        if status == "completed":
            self.submit(review_value())
            self.time = self.AFTER
            self.submit(review_value())
        else:
            for _ in range(2):
                self.reflect(self.submit(review_value("changes_required")))
            self.assertEqual(self.ask_at_limit()["status"], "awaiting_human")
            self.time = self.AFTER
            if status == "accepted":
                self.at_limit("accept")
            else:
                self.engine.limit_auto(self.run_id, self.engine.status(self.run_id)["escalation"]["id"], "accept",
                                       self.draft("recommendation.md", "Recommendation: accept."), self.session)
        self.assertEqual(self.engine.status(self.run_id)["status"], status)
        if publish:
            self.engine.publish(self.run_id)
        return self.engine.status(self.run_id)

    def git_baseline(self):
        """Commit the project as it is (a Git repository on first use). The caller's ``GIT_*``
        variables are dropped (``git_environment``), and its global and system Git configuration
        is off for the rest of the test, so the runner's own Git reads ignore it too."""
        from devflow_core.common.git import git_environment
        isolated = patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
        isolated.start()
        self.addCleanup(isolated.stop)
        environment = git_environment()
        if not any((self.project / ".git").iterdir()):
            (self.project / ".git").rmdir()
            subprocess.run(["git", "init", "--quiet"], cwd=self.project, env=environment, check=True,
                           capture_output=True)
        for args in (("add", "--all"),
                     ("-c", "user.name=DevFlow offline tests", "-c", "user.email=tests@example.invalid",
                      "commit", "--quiet", "--allow-empty", "-m", "Fixture baseline")):
            subprocess.run(["git", *args], cwd=self.project, env=environment, check=True, capture_output=True)

    def start_chained(self, session=None, plan_run_id=None):
        return runtime.runner_start_from_plan(self.project, session or self.session, plan_run_id or self.run_id,
                                             {}, host="claude")

    def implement_runs(self):
        folder = self.project / ".devflow" / "runs" / "implement"
        return sorted(path.name for path in folder.iterdir() if path.is_dir()) if folder.exists() else []

    def assertRefused(self, pattern, session=None):
        before = self.implement_runs()
        with self.assertRaisesRegex(DevFlowError, pattern):
            self.start_chained(session)
        self.assertEqual(self.implement_runs(), before)

    def pending(self, session=None):
        record = sessions.read_record(self.project, session or self.session, WORKFLOWS, host="claude")
        return record["pending_start"] if record else None

    # -- test 2: success ---------------------------------------------------------------------
    def assert_chains(self, status):
        plan = self.ended(status)
        # A format-10 Implement run of 0.12 is skipped, never read as a chained run (F12).
        atomic_json(self.project / ".devflow" / "runs" / "implement" / "20261101T123450Z-c23456abcdef" / "state.json",
                    {"schema_version": 10, "flow": "implement", "run_id": "20261101T123450Z-c23456abcdef",
                     "status": "ready_review", "project": str(self.project), "owner_host": "claude",
                     "owner_session": "old-session", "config": {"max_reviews": 6}})
        # An ordinary prompt after the end (a background completion notice) only releases the binding.
        self.hook(self.event(prompt="Background command finished."))
        store = runtime.stores(self.project, host="claude")
        last_prompt = [event for event in store["plan"].events(store["plan"].read(self.run_id))
                       if event["kind"] == "prompt"][-1]
        started = self.start_chained()
        self.assertEqual((started["flow"], started["status"]), ("implement", "implementing"))
        self.assertNotIn("already_started", started)
        # The host keeps going in the same turn: the result says so first.
        self.assertEqual(next(iter(started)), "next_step")
        self.assertEqual(started["next_step"], runtime.CHAINED_NEXT_STEP.format(run_id=started["run_id"]))
        for part in (f"Implement run {started['run_id']} continues now", "references/implement-workflow.md",
                     "Ending your turn stops the flow", "paused_error"):
            self.assertIn(part, started["next_step"])
        run = Path(started["run_dir"])
        publication = plan["publication"]
        self.assertEqual(read_json(run / "request.json")["intent"], {
            "action": "start_from_plan", "args": str(self.project / publication["path"]), "workspace": None,
            "plan_run_id": self.run_id, "plan_hash": plan["plan_hash"], "plan_path": publication["path"],
            "approval_path": publication["approval_path"]})
        state = store["implement"].read(started["run_id"])
        self.assertEqual(store["implement"].events(state)[0], last_prompt)
        self.assertEqual(self.bound_run(), started["run_id"])
        self.assertIsNone(self.pending())
        # The flow's startup options are Plan's: Implement uses the project settings.
        expected = WORKFLOWS["implement"].load_config(read_project_settings(self.project, "claude", WORKFLOWS))
        self.assertEqual((started["config"]["max_reviews"], started["config"]["reviewers"]),
                         (expected["max_reviews"], expected["reviewers"]))
        self.assertEqual(started["config"]["max_reviews"], 6)
        self.assertNotIn("existing_changes", started)  # files mode: no Git status
        engine = WORKFLOWS["implement"].engine(self.project, host="claude")
        markdown = engine.cancel(started["run_id"], self.session, "test")["review_summary_markdown"]
        self.assertIn(f"- Chained from Plan run {self.run_id} by flow (published plan `{publication['path']}`, "
                      f"SHA-256 {plan['plan_hash']})", markdown)
        self.assertNotIn("Existing changes", markdown)

    def test_a_completed_flow_plan_chains(self):
        self.assert_chains("completed")

    def test_an_accepted_flow_plan_chains(self):
        self.assert_chains("accepted")

    def test_a_recommended_flow_plan_chains_with_the_project_settings(self):
        # --interview-auto is Plan's: the chained start never parses the flow's options.
        self.FLOW = self.FLOW.replace("--max-reviews 2 ", "--max-reviews 2 --interview-auto recommended ")
        self.seal = lambda: self.engine.seal(self.run_id, self.draft("decisions.json", {
            "summary": "s", "decisions": ["Plan only."], "constraints": [], "open_questions": [],
            "auto_decisions": []}))
        self.assert_chains("completed")
        self.assertEqual(self.engine.status(self.run_id)["config"]["interview_auto"], "recommended")

    def test_an_auto_accepted_flow_plan_chains(self):
        self.assert_chains("auto_accepted")

    def test_the_published_files_are_existing_changes_of_a_git_workspace(self):
        if not shutil.which("git"):
            self.skipTest("Git is not installed")
        self.ended(publish=False)
        self.settings({}, mode="git")
        self.git_baseline()
        publication = self.engine.publish(self.run_id)["publication"]
        started = self.start_chained()
        self.assertEqual((started["status"], started["escalation"]), ("implementing", None))
        changes = started["existing_changes"]
        self.assertEqual(sorted(changes["paths"]), sorted([publication["path"], publication["approval_path"]]))
        for path in (publication["path"], publication["approval_path"]):
            self.assertIn(f"`{path}`", changes["warning"])
        engine = WORKFLOWS["implement"].engine(self.project, host="claude")
        markdown = engine.cancel(started["run_id"], self.session, "test")["review_summary_markdown"]
        self.assertIn("- Existing changes at start: 2 touching the snapshot scope (part of the baseline, not "
                      "reviewed): ", markdown)

    # -- test 3: refusals --------------------------------------------------------------------
    def test_only_the_owning_conversation_chains(self):
        self.ended()
        self.assertRefused("not owned by this conversation", session="another-conversation")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "forked-conversation"}):
            self.assertRefused("not this conversation's session")

    def test_a_resume_after_the_end_refuses_even_in_the_same_second(self):
        for session in (self.session, "another-conversation"):
            with self.subTest(session=session):
                self.time = self.BEFORE
                self.ended(request=self.FLOW + session)
                self.resume(session)  # In the ending's second.
                self.assertRefused("resumed after it ended", session=session)
                self.engine.cancel(self.run_id)
                self.hook(self.event(prompt="next", session=session))

    def test_a_plan_run_already_chained_refuses_after_its_implement_run_ends(self):
        self.ended()
        started = self.start_chained()
        WORKFLOWS["implement"].engine(self.project, host="claude").cancel(started["run_id"], self.session, "test")
        self.assertRefused(f"already chained to Implement run {started['run_id']}")

    def test_a_plan_without_the_flow_marker_refuses(self):
        self.ended(request="/devflow:plan 移行計画を作る。")
        self.assertRefused("was not started by /devflow:flow")

    def test_endings_without_an_approved_plan_refuse(self):
        self.ready(request=self.FLOW)
        self.assertRefused("ended ready, not completed")
        self.engine.cancel(self.run_id)
        self.assertRefused("ended cancelled")
        self.hook(self.event(prompt="next"))
        self.ready(request=self.FLOW + " 2")
        stored = read_json(self.run / "state.json")
        atomic_json(self.run / "state.json", dict(stored, review_count=98, review_limit=98))
        self.assertEqual(self.ask_at_limit()["status"], "exhausted")
        self.assertRefused("ended exhausted")

    def test_an_unpublished_plan_refuses(self):
        self.ended(publish=False)
        self.assertRefused(r"not published \(pending\)")
        directory = self.project / "docs" / "plans"
        directory.mkdir(parents=True)
        for name in (f"plan-{self.run_id}.md", f"plan-{self.run_id}-{self.run_id}.md"):
            (directory / name).write_bytes(b"existing\n")
        with self.assertRaisesRegex(DevFlowError, "already exist"):
            self.engine.publish(self.run_id)
        self.assertRefused(r"not published \(error\)")

    def test_disabled_publication_refuses(self):
        self.settings({"publish": {"enabled": False}})
        self.ended(publish=False)
        self.assertRefused(r"not published \(disabled\)")

    def test_a_rewritten_published_plan_refuses(self):
        plan = self.ended()
        published = self.project / plan["publication"]["path"]
        published.write_text(published.read_text(encoding="utf-8") + "Changed.\n", encoding="utf-8")
        self.assertRefused("no longer matches")

    def test_a_held_plan_lock_refuses_without_waiting(self):
        self.ended()
        with RunStore(self.project, WORKFLOWS["plan"], host="claude").lock(self.run_id):
            started = time.monotonic()
            with self.assertRaisesRegex(DevFlowError, "Run is locked"):
                self.start_chained()
            # Well under the prompt hook's wait for the dispatch lock (HOOK_WAIT, 5 s).
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.implement_runs(), [])

    def test_a_changed_plan_event_refuses(self):
        self.ended()
        last = RunStore(self.project, WORKFLOWS["plan"], host="claude").read(self.run_id)["event_ids"][-1]
        event = self.project / ".devflow" / "runs" / "plan" / self.run_id / "events" / f"{last}.json"
        event.write_text(json.dumps(json.loads(event.read_text(encoding="utf-8")), indent=2), encoding="utf-8")
        self.assertRefused("Immutable artifact changed")

    def test_a_plan_rewritten_before_the_preparation_reads_it_refuses(self):
        plan = self.ended()
        published = self.project / plan["publication"]["path"]
        original = runtime.read_project_settings

        def rewrite_then_read(*args, **kwargs):
            published.write_text("# Replaced after the publication check\n", encoding="utf-8")
            return original(*args, **kwargs)

        with patch.object(runtime, "read_project_settings", side_effect=rewrite_then_read):
            self.assertRefused("no longer matches Plan run")
        # The start written for the chained start is not a manual start's pending start.
        published.write_text("# Feature\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "explicit /devflow:implement"):
            runtime.runner_start(self.project, self.session, "implement", plan["publication"]["path"], host="claude")
        self.hook(self.event(prompt="next"))
        self.assertIsNone(self.pending())

    def test_an_unfinished_implement_run_in_the_workspace_refuses(self):
        plan = self.ended()
        other = "another-implementer"
        self.hook(self.event(prompt=f"/devflow:implement {plan['publication']['path']}", session=other))
        runtime.runner_start(self.project, other, "implement", plan["publication"]["path"], host="claude")
        self.assertRefused("unfinished")

    def test_an_unfinished_run_bound_to_this_conversation_refuses(self):
        self.ended()
        self.hook(self.event(prompt="/devflow:plan another plan"))
        self.assertRefused("Finish or cancel")

    def test_the_command_takes_exactly_one_of_plan_and_from_plan(self):
        for args in (("--plan", "feature.md", "--from-plan", "20261101T123456Z-123456abcdef"), (),
                     ("--from-plan", "")):
            with self.subTest(args=args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["--host", "claude", "--project", str(self.project), "--session", self.session,
                                     "implement", "start", *args])
                self.assertNotEqual(code, 0)
                self.assertEqual(self.implement_runs(), [])
                if args == ("--from-plan", ""):
                    # An empty value reaches the run ID check, not the manual start's refusal.
                    self.assertIn("run ID", out.getvalue() + err.getvalue())

    def blocked_chain(self):
        """Run the chained start in a thread, held inside its preparation (no lock held)."""
        entered, release, result = threading.Event(), threading.Event(), {}
        original = WORKFLOWS["implement"].build_start

        def build_start(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(10))
            return original(*args, **kwargs)

        def start():
            try:
                result["status"] = self.start_chained()
            except Exception as exc:  # noqa: BLE001 - examined by each test
                result["error"] = exc

        patcher = patch.object(WORKFLOWS["implement"], "build_start", side_effect=build_start)
        patcher.start()
        self.addCleanup(patcher.stop)
        thread = threading.Thread(target=start)
        thread.start()
        self.assertTrue(entered.wait(10))

        def finish():
            release.set()
            thread.join(10)
            patcher.stop()
            return result
        return finish

    def test_a_human_prompt_during_the_preparation_cancels_the_chained_start(self):
        self.ended()
        finish = self.blocked_chain()
        self.hook(self.event(prompt="Actually, wait."))
        self.assertRegex(str(finish()["error"]), "superseded")
        self.assertEqual(self.implement_runs(), [])
        self.assertIsNone(self.pending())

    def test_a_publication_error_during_the_preparation_refuses_before_creation(self):
        self.ended()
        finish = self.blocked_chain()
        stored = read_json(self.run / "state.json")
        atomic_json(self.run / "state.json",
                    dict(stored, publication=dict(stored["publication"], status="error")))
        self.assertRegex(str(finish()["error"]), r"not published \(error\)")
        self.assertEqual(self.implement_runs(), [])

    # -- test 3a: calling again ----------------------------------------------------------------
    def interrupted(self, stop_on):
        """A chained start that stopped at ``stop_on`` ("binding" or "creation")."""
        original_write, original_commit = sessions.write_record, runtime._commit

        def fail_on_binding(project, record, workflows):
            if record["run"] is not None and record["run"]["flow"] == "implement":
                raise OSError("simulated stop after the run was created")
            return original_write(project, record, workflows)

        def fail_before_creation(*args, **kwargs):
            raise OSError("simulated stop before the run was created")

        target = (patch.object(sessions, "write_record", side_effect=fail_on_binding) if stop_on == "binding"
                  else patch.object(runtime, "_commit", side_effect=fail_before_creation))
        with target, self.assertRaisesRegex(OSError, "simulated stop"):
            self.start_chained()

    def test_a_rejoined_run_waiting_at_its_review_limit_keeps_both_next_steps(self):
        # The chained Implement run reaches its own review limit question (continue_accept) for real.
        atomic_json(self.project / "devflow.config.json", {"schema_version": 1, "plan": {}, "implement": {
            "snapshot": {"mode": "files"}, "max_reviews": 2, "review_limit_auto": "continue_accept",
            "checks": [{"id": "verify", "argv": [sys.executable, "-c", "pass"], "timeout_seconds": 10,
                        "required": True}]}})
        self.ended()
        started = self.start_chained()
        created, draft = started["run_id"], Path(started["draft_dir"])
        engine = WORKFLOWS["implement"].engine(self.project, host="claude")

        def respond(prepared, validate):
            snapshot = json.loads(prepared.packet)["snapshot_id"]
            finding = {"id": "F1", "severity": "medium", "category": "correctness", "file": "module.py",
                       "line_start": 1, "line_end": 1, "evidence": "VALUE needs a regression correction.",
                       "recommendation": "Correct VALUE.", "requires_human": False}
            return {"review": validate({"schema_version": 1, "snapshot_id": snapshot, "verdict": "changes_required",
                                        "summary": "Offline test review.", "findings": [finding], "questions": []}),
                    "activity": dict(ACTIVITY)}

        def ready(value):
            (self.project / "module.py").write_text(f"VALUE = {value}\n", encoding="utf-8")
            (draft / "summary.md").write_text("Implemented VALUE.\n", encoding="utf-8")
            self.assertEqual(engine.checkpoint(created, self.session, draft / "summary.md")["status"], "ready_check")
            self.assertEqual(engine.check(created, self.session)["status"], "ready_review")

        available = {"available": True, "offline_probe": True}
        with patch("devflow_core.implement.engine.preflight", return_value=available), \
                patch("devflow_core.implement.engine.run_review", side_effect=respond):
            ready(1)
            for number in (1, 2):
                reviewed = engine.review(created, self.session)
                self.assertEqual(reviewed["status"], "needs_revision", reviewed.get("last_error"))
                atomic_json(draft / "decisions.json", {"review_number": number, "summary": "Handled.", "decisions": [
                    {"finding_id": "F1", "action": "accept", "reason": "Confirmed by reading the code."}]})
                engine.reflect(created, self.session, draft / "decisions.json")
                ready(number + 1)
            asked = engine.review(created, self.session)
        self.assertEqual((asked["status"], asked["escalation"]["detail"]["kind"]), ("awaiting_human", "review_budget"))
        limit_step = engine.status(created)["next_step"]
        self.assertIn('review_limit_auto is "continue_accept"', limit_step)
        again = self.start_chained()
        self.assertEqual((again["run_id"], again["already_started"], again["status"]),
                         (created, True, "awaiting_human"))
        self.assertEqual(next(iter(again)), "next_step")
        self.assertEqual(again["next_step"], runtime.CHAINED_NEXT_STEP.format(run_id=created) + " " + limit_step)
        engine.cancel(created, self.session, "test")

    def test_a_manual_start_has_no_next_step(self):
        self.ended()
        self.hook(self.event(prompt="/devflow:implement docs/plans/manual.md"))
        manual = self.project / "docs" / "plans" / "manual.md"
        manual.parent.mkdir(parents=True, exist_ok=True)
        manual.write_text("# Manual\n", encoding="utf-8")
        started = runtime.runner_start(self.project, self.session, "implement", str(manual), host="claude")
        self.assertNotIn("next_step", started)
        WORKFLOWS["implement"].engine(self.project, host="claude").cancel(started["run_id"], self.session, "test")

    def test_calling_again_returns_the_chained_run(self):
        if not shutil.which("git"):
            self.skipTest("Git is not installed")
        for stop_on in ("binding", None):
            with self.subTest(stop_on=stop_on):
                self.time = self.BEFORE
                self.ended(request=self.FLOW + str(stop_on), publish=False)
                self.settings({}, mode="git")
                self.git_baseline()
                publication = self.engine.publish(self.run_id)["publication"]
                if stop_on:
                    self.interrupted(stop_on)
                    created = self.implement_runs()[-1]
                    first = None
                else:
                    first = self.start_chained()
                    created = first["run_id"]
                runs = self.implement_runs()
                original = runtime._start_result

                def assembled_without_the_dispatch_lock(*args, **kwargs):
                    with runtime.dispatch_lock(self.project, 0):  # Free for other conversations' prompts.
                        pass
                    return original(*args, **kwargs)

                with patch.object(runtime, "_start_result", side_effect=assembled_without_the_dispatch_lock):
                    again = self.start_chained()
                self.assertEqual(self.implement_runs(), runs)
                self.assertEqual((again["run_id"], again["already_started"]), (created, True))
                self.assertEqual(next(iter(again)), "next_step")
                self.assertEqual(again["next_step"], runtime.CHAINED_NEXT_STEP.format(run_id=created))
                self.assertEqual(sorted(again["existing_changes"]["paths"]),
                                 sorted([publication["path"], publication["approval_path"]]))
                if first:
                    self.assertEqual(again["existing_changes"], first["existing_changes"])
                self.assertEqual(self.bound_run(), created)
                self.assertIsNone(self.pending())
                WORKFLOWS["implement"].engine(self.project, host="claude").cancel(created, self.session, "test")
                self.hook(self.event(prompt="next"))

    def test_calling_again_after_another_conversation_resumed_the_plan_run(self):
        self.ended()
        self.interrupted("binding")
        created = self.implement_runs()[-1]
        self.resume("another-conversation")
        self.assertEqual(self.start_chained()["run_id"], created)

    def test_a_start_stopped_before_creation_is_pending_until_the_next_prompt(self):
        self.ended()
        self.interrupted("creation")
        self.assertRefused("already pending")
        # Implement doctor reports the settings the chained start uses, not the flow command's Plan options.
        out = io.StringIO()
        with patch("devflow_core.implement.commands.readiness", return_value={"id": "x", "ready": True}), \
                redirect_stdout(out):
            code = cli.main(["--host", "claude", "--project", str(self.project), "--session", self.session,
                             "implement", "doctor"])
        self.assertEqual(code, 0, out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual((report["configuration_source"], report["config"]["max_reviews"]), ("project_settings", 6))
        self.hook(self.event(prompt="next"))
        self.assertIsNone(self.pending())
        self.assertEqual(self.implement_runs(), [])

    def test_calling_again_while_bound_to_another_run_names_the_chained_run(self):
        self.ended()
        self.interrupted("binding")
        created = self.implement_runs()[-1]
        # The next prompt would bind the created run; here the binding was lost and another run started.
        sessions.write_record(self.project, sessions.empty_record(self.session, "claude"), WORKFLOWS)
        self.hook(self.event(prompt="/devflow:plan another plan"))
        self.assertRefused(f"already chained to Implement run {created}, but this conversation is bound")

    def test_only_the_plan_events_from_the_last_prompt_on_are_read(self):
        self.ended()
        store = RunStore(self.project, WORKFLOWS["plan"], host="claude")
        kinds = [event["kind"] for event in store.events(store.read(self.run_id))]
        tail = len(kinds) - max(index for index, kind in enumerate(kinds) if kind == "prompt")
        self.assertGreater(len(kinds), tail)
        original, reads = RunStore.record, []

        def counted(store, state, relative, **kwargs):
            if relative.startswith("events/"):
                reads.append(relative)
            return original(store, state, relative, **kwargs)

        with patch.object(RunStore, "record", counted):
            self.assertEqual(self.start_chained()["status"], "implementing")
        self.assertEqual(len(reads), tail)

    def test_a_human_prompt_during_the_plan_event_read_cancels_the_chained_start(self):
        self.ended()
        original_read, original_prepared = runtime._last_prompt, runtime._prepared
        prompt = threading.Thread(target=lambda: self.hook(self.event(prompt="Actually, wait.")))

        def read_while_the_human_types(*args, **kwargs):
            prompt.start()  # Its hook waits for the dispatch lock this read runs under.
            return original_read(*args, **kwargs)

        def prepare_after_the_prompt(*args, **kwargs):
            prompt.join(10)
            return original_prepared(*args, **kwargs)

        with patch.object(runtime, "_last_prompt", side_effect=read_while_the_human_types), \
                patch.object(runtime, "_prepared", side_effect=prepare_after_the_prompt):
            self.assertRefused("superseded")
        self.assertIsNone(self.pending())

    def test_a_plan_event_committed_after_the_read_refuses(self):
        self.ended()
        original, calls = runtime.resolve_run, []

        def with_an_added_event(*args, **kwargs):
            flow, info = original(*args, **kwargs)
            calls.append(flow)
            if len(calls) > 1:  # The final check under the locks.
                state = {**info.state, "event_ids": [*info.state["event_ids"], "e" * 32],
                         "artifacts": {**info.state["artifacts"], f"events/{'e' * 32}.json": "0" * 64}}
                info = dataclasses.replace(info, state=state)
            return flow, info

        with patch.object(runtime, "resolve_run", side_effect=with_an_added_event):
            self.assertRefused("events changed during the start")

    def test_two_concurrent_calls_create_one_run(self):
        self.ended()
        entered, release, results = threading.Event(), threading.Event(), {}
        original = runtime._commit

        def held_commit(*args, **kwargs):
            if threading.current_thread().name == "first":
                entered.set()
                self.assertTrue(release.wait(10))
            return original(*args, **kwargs)

        def call(name):
            try:
                results[name] = self.start_chained()
            except Exception as exc:  # noqa: BLE001 - examined below
                results[name] = exc

        with patch.object(runtime, "_commit", side_effect=held_commit):
            first = threading.Thread(target=call, args=("first",), name="first")
            first.start()
            self.assertTrue(entered.wait(10))
            second = threading.Thread(target=call, args=("second",), name="second")
            second.start()
            second.join(0.3)
            self.assertTrue(second.is_alive())  # Waiting for the dispatch lock.
            release.set()
            first.join(10)
            second.join(10)
        self.assertEqual(results["first"]["status"], "implementing")
        self.assertEqual((results["second"]["run_id"], results["second"]["already_started"]),
                         (results["first"]["run_id"], True))
        self.assertEqual(len([run for run in self.implement_runs() if run.endswith("c23456abcdef") is False]), 1)
        self.assertIsNone(self.pending())

if __name__ == "__main__":
    unittest.main()
