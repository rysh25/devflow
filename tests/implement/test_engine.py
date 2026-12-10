"""Offline end-to-end engine invariants, with real snapshots, hooks and checks.

Only the paid reviewer entry points are mocked.  Disk writes in these tests are
temporary fixture setup, simulated external edits, or explicit crash fixtures.
Runs start the documented way: the ``/devflow:implement`` prompt hook records a
pending start, then the runner's ``implement start`` creates the run.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from devflow_core import router
from devflow_core.common import runs, sessions
from devflow_core.common import summary as summary_module
from devflow_core.common.errors import DevFlowError, ProcessCleanupError, ReviewerError
from devflow_core.common.paths import PLUGIN_ROOT
from devflow_core.common.storage import atomic_write_json, digest, json_bytes, read_json
from devflow_core.implement import checks as checks_module
from devflow_core.implement import engine as engine_module
from devflow_core.implement.engine import Engine
from devflow_core.workflows import WORKFLOWS
from devflow_core.common.review import REVIEW_LIMIT_REASON
from tests.common.test_common import limit_question
from tests.plan.test_engine import UNWRITABLE, raise_unwritable, unwritable_activity

ACTIVITY = {"tool_call_count": 2, "tool_calls": {"command_execution": 2}, "other_events": {}}
EVENT_ID = r"\A[a-f0-9]{32}\Z"


class InjectedStop(Exception):
    """A process stopped at a chosen moment (power loss, a killed command)."""


def in_thread(function):
    """Run ``function`` in another thread (a concurrent process stand-in); return or re-raise."""
    outcome = {}

    def target():
        try:
            outcome["value"] = function()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            outcome["error"] = exc

    thread = threading.Thread(target=target)
    thread.start()
    thread.join(60)
    if thread.is_alive():
        raise AssertionError("Concurrent call did not finish; a lock is held across the external process")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


class EngineFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="devflow implement engine ")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project with spaces"
        self.project.mkdir()
        self.plan = self.base / "independent plan.md"
        self.plan.write_text("# Feature\n\nImplement VALUE with regression coverage.\n", encoding="utf-8")
        self.source = self.project / "module.py"
        self.source.write_text("VALUE = 0\n", encoding="utf-8")
        self.config = {
            "snapshot": {"mode": "files"},
            "checks": [{"id": "verify", "argv": [sys.executable, "-c", "print('validation-ok')"], "timeout_seconds": 10, "required": True}],
        }
        self.write_config()
        self.engine = Engine(self.project, host="claude")
        self.session = "claude-engine-session"
        self.transcript = self.base / "claude-transcript.jsonl"
        self._chain_tail = None  # Last uuid written to the transcript (chain records link to it).
        self.run_id = None
        self.packets = []
        self.reviewers = []
        self.response_kind = "pass"
        self.alter = None  # Optional in-place change to a review before validation.
        self.questions = 0
        self.addCleanup(patch.stopall)
        self.preflight_patch = patch("devflow_core.implement.engine.preflight",
                                     return_value={"available": True, "offline_probe": True})
        self.preflight = self.preflight_patch.start()
        # The reviewer checks start runs in the workspace (build_start imports preflight when it runs).
        self.start_preflight = patch("devflow_core.common.reviewers.preflight",
                                     return_value={"available": True, "offline_probe": True}).start()
        self.reviewer = patch("devflow_core.implement.engine.run_review", side_effect=self.respond).start()

    def write_config(self):
        atomic_write_json(self.project / "devflow.config.json", {"schema_version": 1, "implement": self.config})

    def hook(self, event, session=None, **fields):
        payload = {"hook_event_name": event, "cwd": str(self.project), "session_id": session or self.session,
                   "transcript_path": str(self.transcript), **fields}
        return router.handle_hook(payload, PLUGIN_ROOT, host="claude")

    def prompt(self, text, session=None):
        """Submit a real prompt; return the event ID it was recorded as (None if not recorded)."""
        result = self.hook("UserPromptSubmit", session, prompt=text)
        context = (result or {}).get("hookSpecificOutput", {}).get("additionalContext", "")
        if '{"' not in context:
            return None
        fields, _ = json.JSONDecoder().raw_decode(context, context.index('{"'))
        return fields.get("recorded_event_id")

    def tool_use(self, tool_use_id, tool_input):
        """The question's ``tool_use`` record in the session transcript, a real chain record."""
        uuid = "transcript-" + tool_use_id
        record = {"type": "assistant", "uuid": uuid, "parentUuid": self._chain_tail,
                  "message": {"role": "assistant", "content": [{"type": "tool_use", "id": tool_use_id,
                      "name": "AskUserQuestion", "input": tool_input}]}}
        self._chain_tail = uuid
        with self.transcript.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    def ask(self, session=None, **fields):
        """A human AskUserQuestion: the question as Claude sent it (PreToolUse, recorded as an
        observation without answers), then the answered result (PostToolUse); returns the latter's output."""
        asked = {key: value for key, value in fields["tool_input"].items() if key not in sessions.SCREEN_FILLED_QUESTION_FIELDS}
        if isinstance(fields.get("tool_use_id"), str) and fields["tool_use_id"]:
            self.tool_use(fields["tool_use_id"], asked)
        self.hook("PreToolUse", session, tool_name="AskUserQuestion", tool_use_id=fields["tool_use_id"], tool_input=asked)
        return self.hook("PostToolUse", session, tool_name="AskUserQuestion", **fields)

    def answer(self, text="Yes, I independently verified this version.", session=None):
        self.questions += 1
        result = self.ask(session, tool_use_id=f"question-{self.questions}",
                          tool_input={"questions": [{"question": "Continue with this exact version?"}]},
                          tool_response={"answers": {"Continue with this exact version?": text}})
        return re.search(r"as event ([a-f0-9]{32})", result["hookSpecificOutput"]["additionalContext"]).group(1)

    def start(self, session=None):
        identity = session or self.session
        self.prompt(f'/devflow:implement "{self.plan}"', identity)
        status = router.runner_start(self.project, identity, "implement", str(self.plan), host="claude")
        self.run_id = status["run_id"]
        self.run = Path(status["run_dir"])
        self.draft = Path(status["draft_dir"])
        return status

    def runs(self):
        root = self.project / ".devflow" / "runs" / "implement"
        return sorted(path.name for path in root.iterdir()) if root.exists() else []

    def state(self):
        return read_json(self.run / "state.json")

    def draft_text(self, name, text):
        path = self.draft / name
        path.write_text(text, encoding="utf-8")
        return path

    def checkpoint(self, text="Implemented VALUE; preserve existing project changes."):
        return self.engine.checkpoint(self.run_id, self.session, self.draft_text("summary.md", text))

    def ready(self, value=1):
        self.source.write_text(f"VALUE = {value}\n", encoding="utf-8")
        result = self.checkpoint()
        self.assertEqual(result["status"], "ready_check")
        return self.engine.check(self.run_id, self.session)

    def resume(self, session=None):
        """The only resume: the user's explicit /devflow:resume prompt, handled in the hook."""
        identity = session or self.session
        self.prompt(f"/devflow:resume {self.run_id}", identity)
        self.session = identity
        return self.engine.status(self.run_id)

    def respond(self, prepared, validate):
        config, work_dir, cwd, probe = prepared.config, prepared.work_dir, prepared.cwd, prepared.probe
        packet = json.loads(prepared.packet)
        self.packets.append(packet)
        self.reviewers.append(copy.deepcopy(config))
        self.assertNotEqual(Path(work_dir).resolve(), self.project)
        # The reviewer starts in the workspace and reads the code itself.
        self.assertEqual(Path(cwd), Path(packet["workspace"]["path"]))
        self.assertTrue(json.loads(prepared.schema))
        self.assertIn(WORKFLOWS["implement"].resource("reviewer.md").read_text().rstrip(), prepared.prompt.decode("utf-8"))
        self.assertEqual(probe, {"available": True, "offline_probe": True})
        review = {"schema_version": 1, "snapshot_id": packet["snapshot_id"], "verdict": self.response_kind,
                  "summary": "Independent offline test review.", "findings": [], "questions": []}
        if self.response_kind in {"changes_required", "human_required"}:
            review["findings"] = [{"id": "F1", "severity": "high", "category": "correctness", "file": "module.py",
                "line_start": 1, "line_end": 1, "evidence": "VALUE needs a regression correction.",
                "recommendation": "Correct VALUE and validate the behavior.", "requires_human": self.response_kind == "human_required"}]
        if self.response_kind == "human_required":
            review["questions"] = ["Which intended VALUE is correct?"]
        if self.alter:
            self.alter(review)
        # The real adapter validates with the workflow's validator before returning.
        return {"review": validate(review), "activity": dict(ACTIVITY)}

    def review(self):
        return self.engine.review(self.run_id, self.session)

    def run_checks_with(self, during):
        """Patch ``run_checks`` so ``during`` runs before the real checks."""
        original = checks_module.run_checks

        def wrapper(*args, **kwargs):
            during()
            return original(*args, **kwargs)

        return patch.object(checks_module, "run_checks", side_effect=wrapper)

    def reflect(self, action="accept"):
        state = self.state()
        last = state["attempts"][-1]
        review = read_json(self.run / last["review_path"])
        value = {"review_number": last["number"], "summary": "Address the independent review with evidence.",
            "decisions": [{"finding_id": item["id"], "action": action, "reason": "Confirmed by reading the implementation and check evidence."} for item in review["findings"]]}
        path = self.draft / "decisions.json"
        atomic_write_json(path, value)
        return self.engine.reflect(self.run_id, self.session, path)

    def at_limit(self, decision, reason="The user chose this at the review limit question."):
        """Answer the pending review limit question on the question screen and resolve it."""
        evidence = self.answer("Continue with two more reviews." if decision == "continue" else "Stop here.")
        return self.engine.resolve(self.run_id, self.session, evidence, decision, reason)

    def fail_until_last(self):
        """Use five attempts on reviewer failures (each resumed), leaving one."""
        self.reviewer.side_effect = DevFlowError("Unsuccessful independent review")
        for _ in range(5):
            self.review()
            self.resume()
        self.reviewer.side_effect = self.respond

    def escalate(self):
        path = self.draft / "questions.json"
        atomic_write_json(path, {"reason": "A product decision is required.", "questions": ["Which VALUE should be implemented?"]})
        return self.engine.escalate(self.run_id, self.session, path)

    def tool(self, name="Write", **tool_input):
        return self.hook("PreToolUse", tool_name=name, tool_input=tool_input)

    def assertNotAccepted(self, text, reason, session=None):
        """Submit a /devflow: command DevFlow does not accept: it adds context naming the reason, never raises."""
        context = self.hook("UserPromptSubmit", session, prompt=text)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("did not accept", context)
        self.assertIn(reason, context)

    def assertFinalReportSaved(self, status):
        path = self.run / status["report_path"]
        self.assertTrue(path.is_file())
        self.assertEqual(read_json(path), status["report"])
        self.assertEqual(digest(path.read_bytes()), self.state()["artifacts"][status["report_path"]])


class HostSettingsUpgradeTests(EngineFixture):
    settings_path = "nested/DEVFLOW.CONFIG.DEVIN.LOCAL.JSON"

    def old_scope(self):
        snapshot = engine_module.snapshot
        return patch.multiple(snapshot, _ALWAYS_EXCLUDED=snapshot._ALWAYS_EXCLUDED - snapshot.HOST_CONFIG_FILES,
                              HOST_CONFIG_FILES=frozenset())

    def add_settings(self):
        path = self.project / self.settings_path
        path.parent.mkdir(exist_ok=True)
        path.write_text("private fixture\n", encoding="utf-8")
        return path

    def assert_blocked_before_review(self, attempts):
        self.preflight.reset_mock()
        self.reviewer.reset_mock()
        with self.assertRaisesRegex(DevFlowError, f"{self.settings_path}.*cancel and restart"):
            self.review()
        self.preflight.assert_not_called()
        self.reviewer.assert_not_called()
        self.assertEqual(len(self.state()["attempts"]), attempts)

    def test_legacy_baseline_is_blocked_before_capture_and_diff(self):
        self.add_settings()
        with self.old_scope():
            self.start()
        with patch.object(engine_module.snapshot, "capture") as capture:
            with self.assertRaisesRegex(DevFlowError, f"{self.settings_path}.*cancel and restart"):
                self.checkpoint()
        capture.assert_not_called()
        self.assertEqual(self.state()["checkpoint_count"], 0)

    def test_legacy_context_path_gets_the_migration_error_before_capture(self):
        self.add_settings()
        self.config["snapshot"]["context_paths"] = [self.settings_path]
        self.write_config()
        with self.old_scope():
            self.start()
        with self.assertRaisesRegex(DevFlowError, f"{self.settings_path}.*cancel and restart"):
            self.checkpoint()
        self.assertEqual(self.state()["checkpoint_count"], 0)

    def test_current_legacy_candidate_is_blocked_before_reviewer_probe(self):
        with self.old_scope():
            self.start()
            self.add_settings()
            self.assertEqual(self.ready()["status"], "ready_review")
        self.assert_blocked_before_review(attempts=0)

    def assert_unchanged_legacy_setting_blocks_review(self, context_paths):
        self.add_settings()
        self.config["snapshot"]["context_paths"] = context_paths
        self.write_config()
        with self.old_scope():
            self.start()
            self.assertEqual(self.ready()["status"], "ready_review")
        candidate = read_json(self.run / self.state()["candidate"]["path"])
        self.assertEqual([change["path"] for change in candidate["changes"]], ["module.py"])
        with patch.object(engine_module.snapshot, "capture") as capture:
            self.assert_blocked_before_review(attempts=0)
        capture.assert_not_called()

    def test_unchanged_legacy_baseline_setting_blocks_review_before_capture(self):
        self.assert_unchanged_legacy_setting_blocks_review([])

    def test_unchanged_legacy_context_path_blocks_review_before_capture(self):
        self.assert_unchanged_legacy_setting_blocks_review([self.settings_path])

    def test_prior_review_history_is_blocked_even_after_settings_are_deleted(self):
        with self.old_scope():
            self.start()
            settings = self.add_settings()
            self.assertEqual(self.ready()["status"], "ready_review")
            self.assertEqual(self.review()["status"], "ready_review")
        settings.unlink()
        self.assertEqual(self.ready(2)["status"], "ready_review")
        self.assert_blocked_before_review(attempts=1)

    def test_prior_human_validation_without_a_review_is_checked(self):
        self.config["checks"] = []
        self.write_config()

        def validate(value):
            self.assertEqual(self.ready(value)["status"], "awaiting_human")
            result = self.engine.resolve(self.run_id, self.session, self.answer(), "continue",
                                         "The fixture was manually checked.")
            self.assertEqual(result["status"], "ready_review")

        with self.old_scope():
            self.start()
            settings = self.add_settings()
            validate(1)
        settings.unlink()
        validate(2)
        self.assert_blocked_before_review(attempts=0)

    def test_candidate_must_name_the_snapshot_in_its_record(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        with self.engine._lock(self.run_id):
            state = self.engine._state(self.run_id)
            state["candidate"]["snapshot_id"] = "0" * 64
            self.engine._save(state)
        with self.assertRaisesRegex(DevFlowError, "record does not match the referenced snapshot ID"):
            self.review()
        self.preflight.assert_not_called()
        self.assertEqual(self.state()["attempts"], [])

    def test_prior_attempt_snapshot_id_is_checked_even_for_a_cached_record(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        self.assertEqual(self.review()["status"], "ready_review")
        self.assertEqual(self.ready(2)["status"], "ready_review")
        with self.engine._lock(self.run_id):
            state = self.engine._state(self.run_id)
            state["attempts"][0]["snapshot_path"] = state["candidate"]["path"]
            self.engine._save(state)
        self.preflight.reset_mock()
        with self.assertRaisesRegex(DevFlowError, "record does not match the referenced snapshot ID"):
            self.review()
        self.preflight.assert_not_called()
        self.assertEqual(len(self.state()["attempts"]), 1)

    def test_oversized_baseline_is_detected_before_opening_it_for_review(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        baseline = self.run / "baseline.json"
        baseline.write_bytes(b"x" * 1025)
        opening = Path.open

        def open_record(path, *args, **kwargs):
            self.assertNotEqual(path, baseline)
            return opening(path, *args, **kwargs)

        with patch.object(runs, "JSON_LIMIT", 1024), patch.object(Path, "open", autospec=True, side_effect=open_record):
            with self.assertRaisesRegex(DevFlowError, "Record exceeds 1024 bytes: baseline.json"):
                self.review()
        self.preflight.assert_not_called()
        self.assertEqual(self.state()["attempts"], [])

    def test_changed_checkpoint_during_probe_is_not_reserved(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        probe = self.preflight.return_value

        def preflight(*_, **__):
            self.assertEqual(self.ready(2)["status"], "ready_review")
            return probe

        self.preflight.side_effect = preflight
        with self.assertRaisesRegex(DevFlowError, "run changed during the reviewer check"):
            self.review()
        self.reviewer.assert_not_called()
        self.assertEqual(self.state()["attempts"], [])

    def test_new_unchecked_checkpoint_during_probe_has_retry_guidance(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        probe = self.preflight.return_value

        def preflight(*_, **__):
            self.source.write_text("VALUE = 2\n", encoding="utf-8")
            self.assertEqual(self.checkpoint()["status"], "ready_check")
            return probe

        self.preflight.side_effect = preflight
        with self.assertRaisesRegex(DevFlowError, "retry when the current checkpoint is ready for review"):
            self.review()
        self.reviewer.assert_not_called()
        self.assertEqual(self.state()["attempts"], [])

    def test_prompt_during_probe_does_not_change_review_inputs(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        probe = self.preflight.return_value
        revision = self.state()["state_revision"]

        def preflight(*_, **__):
            self.assertIsNotNone(self.prompt("When will this review finish?"))
            self.assertGreater(self.state()["state_revision"], revision)
            return probe

        self.preflight.side_effect = preflight
        result = self.review()
        self.assertEqual(result["attempts"][0]["status"], "succeeded")
        self.reviewer.assert_called_once()


class EngineFlowTests(EngineFixture):
    def test_start_preflights_every_reviewer_in_the_workspace(self):
        # Each reviewer is checked once, in the workspace, before the baseline is captured.
        from devflow_core.implement import snapshot
        order, capture = [], snapshot.capture
        self.start_preflight.side_effect = lambda provider, cwd: order.append((provider["id"], cwd)) or {}

        def captured(*args, **kwargs):
            order.append("baseline")
            return capture(*args, **kwargs)
        with patch.object(snapshot, "capture", side_effect=captured):
            status = self.start()
        self.assertEqual(status["status"], "implementing")
        ids = [provider["id"] for provider in self.state()["config"]["reviewers"]]
        self.assertEqual(order, [(reviewer, self.project) for reviewer in ids] + ["baseline"])
        self.preflight.assert_not_called()  # the per-review check did not run
        self.reviewer.assert_not_called()
        self.assertNotIn("capabilities", self.state())  # the results are not kept

    def test_a_reviewer_refused_at_start_creates_no_run_and_the_same_command_starts_again(self):
        self.start_preflight.side_effect = ReviewerError("Devin does not trust the reviewer directory")
        self.prompt(f'/devflow:implement "{self.plan}"')
        with self.assertRaisesRegex(ReviewerError, "does not trust"):
            router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])
        # An ordinary message discards the pending start, so start alone cannot be retried.
        self.prompt("I trusted it in Devin.")
        with self.assertRaises(DevFlowError):
            router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])
        # The human types the same command again: the start succeeds.
        self.start_preflight.side_effect = None
        status = self.start()
        self.assertEqual(status["status"], "implementing")
        self.assertEqual(status["review_count"], 0)

    def test_a_workspace_replaced_during_the_start_checks_creates_no_run(self):
        from devflow_core.implement import snapshot
        moved = self.base / "moved project"

        def replace(provider, cwd):
            if not moved.exists():  # once, during the first reviewer's check
                self.project.rename(moved)
                self.project.mkdir()
            return {}
        self.start_preflight.side_effect = replace
        self.prompt(f'/devflow:implement "{self.plan}"')
        with patch.object(snapshot, "capture") as capture:
            with self.assertRaises(DevFlowError):
                router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        capture.assert_not_called()
        # No run directory; the scratch directory moved away with the project is not a run.
        root = moved / ".devflow" / "runs" / "implement"
        self.assertEqual([path.name for path in root.iterdir() if not path.name.startswith(".")]
                         if root.exists() else [], [])

    def test_start_plan_change_during_baseline_is_rejected_before_run(self):
        from devflow_core.implement import snapshot
        original_capture = snapshot.capture
        original = self.plan.read_bytes()
        def change_after_capture(project, config, copies=None):
            result = original_capture(project, config, copies)
            self.plan.write_bytes(original + b"Changed during baseline capture.\n")
            return result
        self.prompt(f'/devflow:implement "{self.plan}"')
        with patch("devflow_core.implement.snapshot.capture", side_effect=change_after_capture):
            with self.assertRaisesRegex(DevFlowError, "plan changed during startup"):
                router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])
        self.reviewer.assert_not_called()

    def test_a_baseline_too_large_to_read_back_creates_no_run(self):
        from devflow_core.common import storage
        self.prompt(f'/devflow:implement "{self.plan}"')
        with patch.object(storage, "JSON_LIMIT", 64):
            with self.assertRaisesRegex(DevFlowError, r"Record baseline.json would be .* over the 64 MiB JSON limit; "
                                                      r"it was not saved\. The snapshot scope has 1 files; narrow "
                                                      r"snapshot.include or snapshot.exclude and start again"):
                router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])  # No run, no creation or scratch directory left.
        self.reviewer.assert_not_called()

    def test_start_retains_exact_bom_crlf_plan_bytes_and_review_hash(self):
        raw = b"\xef\xbb\xbf" + "# Feature\r\n\r\n日本語の計画を保持。\r\n".encode("utf-8")
        self.plan.write_bytes(raw)
        self.start()
        self.assertEqual((self.run / "plan.md").read_bytes(), raw)
        self.assertEqual(self.state()["source_digest"], digest(raw))
        self.assertEqual(self.state()["artifacts"]["plan.md"], digest(raw))
        self.ready()
        self.review()
        self.assertEqual(self.packets[-1]["plan"].encode("utf-8"), raw)
        self.assertEqual(self.packets[-1]["plan_sha256"], digest(raw))

    def test_start_rejects_invalid_utf8_empty_bom_and_nul_plans(self):
        self.prompt(f'/devflow:implement "{self.plan}"')
        for raw in (b"\xff\xfe", b"", b"\xef\xbb\xbf \r\n", b"# Feature\x00"):
            with self.subTest(raw=raw):
                self.plan.write_bytes(raw)
                with self.assertRaises(DevFlowError):
                    router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])
        self.preflight.assert_not_called()
        self.reviewer.assert_not_called()

    def test_standalone_markdown_plan_is_copied_without_plan_workflow_dependency(self):
        status = self.start()
        self.assertEqual(status["status"], "implementing")
        self.assertEqual((self.run / "plan.md").read_text(encoding="utf-8"), self.plan.read_text(encoding="utf-8"))
        self.assertEqual(status["plan_source"], str(self.plan))
        self.assertEqual(status["review_count"], 0)
        self.assertFalse((self.project / ".devflow" / "runs" / "plan").exists())
        self.preflight.assert_not_called()
        self.reviewer.assert_not_called()
        request = read_json(self.run / "request.json")
        self.assertEqual(request["intent"], {"action": "start", "args": str(self.plan), "workspace": None})
        self.assertIn(str(self.plan), request["event"]["payload"]["prompt"])
        self.assertEqual(request["event"]["event_id"], self.state()["event_ids"][0])

    def test_unified_run_and_session_paths_are_distinct_and_private(self):
        status = self.start()
        self.assertEqual(status["flow"], "implement")
        self.assertEqual(self.run, self.project / ".devflow" / "runs" / "implement" / self.run_id)
        record = sessions.session_path(self.project, self.session)
        self.assertEqual(record.parent, self.project / ".devflow" / "sessions")
        self.assertEqual(read_json(record)["run"], {"flow": "implement", "run_id": self.run_id})
        for legacy in ("build", "plan"):
            self.assertFalse((self.project / ("." + legacy + "flow")).exists())
        self.assertFalse((self.project / ".devflow" / "runs" / "plan").exists())
        baseline = read_json(self.run / "baseline.json")
        self.assertNotIn("devflow.config.json", baseline["files"])
        self.assertFalse(any(".devflow" in name for name in baseline["files"]))

    def test_unrelated_plan_history_cannot_contaminate_implementation_snapshot(self):
        self.start()
        self.ready()
        original = self.state()["candidate"]["snapshot_id"]
        plan_history = self.project / ".devflow" / "runs" / "plan" / "independent-history" / "interview.md"
        plan_history.parent.mkdir(parents=True)
        plan_history.write_text("Private planning context that must not be part of the code review.\n", encoding="utf-8")
        reviewed = self.review()
        self.assertEqual(reviewed["candidate"]["snapshot_id"], original)
        self.assertNotIn("Private planning context", str(self.packets))

    def test_start_requires_real_explicit_intent_and_exact_plan_path(self):
        with self.assertRaisesRegex(DevFlowError, "explicit /devflow:implement"):
            router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.prompt(f'/devflow:implement "{self.plan}"')
        other = self.base / "different.md"
        other.write_text("Do something different.\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "does not match"):
            router.runner_start(self.project, self.session, "implement", str(other), host="claude")
        with self.assertRaisesRegex(DevFlowError, "explicit /devflow:implement"):
            router.runner_start(self.project, "another-session", "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])
        # The same file spelled with a redundant "." component is the same request.
        started = router.runner_start(self.project, self.session, "implement",
                                      os.path.join(str(self.base), ".", self.plan.name), host="claude")
        self.assertEqual(started["plan_source"], str(self.plan))
        self.reviewer.assert_not_called()

    def test_two_independent_passes_for_same_snapshot_complete(self):
        self.start()
        self.assertEqual(self.ready()["status"], "ready_review")
        first = self.review()
        self.assertEqual(first["status"], "ready_review")
        self.assertEqual(first["next_reviewer"], "opencode")
        final = self.review()
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["review_count"], 2)
        self.assertEqual([r["kind"] for r in self.reviewers], ["codex", "opencode"])
        self.assertEqual([r["effort"] for r in self.reviewers], ["high", "high"])
        self.assertEqual(len(set(final["approvals"].values())), 1)
        self.assertTrue(final["report"]["all_reviewers_approved"])
        self.assertFalse(final["report"]["automatic_commit_push_deploy"])
        self.assertEqual(final["report"]["validation"]["status"], "passed")
        self.assertFinalReportSaved(final)
        self.assertIn(b"validation-ok", (self.run / "check-processes" / "001" / "verify.stdout.log").read_bytes())

    def test_packets_include_plan_full_changes_checks_and_review_history(self):
        context = self.project / "unchanged.txt"
        context.write_text("This stable API contract is context.\n", encoding="utf-8")
        self.config["snapshot"]["context_paths"] = ["unchanged.txt"]
        self.write_config()
        self.start()
        self.ready()
        self.review()
        self.review()
        first, second = self.packets
        self.assertEqual(first["kind"], "code_review")
        self.assertEqual(first["plan"], self.plan.read_bytes().decode("utf-8"))
        self.assertIn("Implemented VALUE", first["implementation_summary"])
        self.assertEqual(first["schema_version"], 2)
        changed = next(x for x in first["changes"] if x["path"] == "module.py")
        # Only where the change is: mode, size and hash, never the contents.
        self.assertEqual(changed["change"], "modified")
        self.assertEqual(set(changed["before"]), {"mode", "size", "sha256"})
        self.assertEqual(changed["after"]["size"], len(self.source.read_bytes()))
        self.assertNotIn("VALUE = 1", json.dumps(first["changes"]))
        diff = Path(first["diff_path"]).read_text(encoding="utf-8")
        self.assertEqual(Path(first["diff_path"]), self.run / "snapshots" / "001.diff")
        self.assertFalse((self.run / "reviews" / "01" / "changes.diff").exists())
        self.assertIn("diff --git a/module.py b/module.py\n", diff)
        self.assertIn("+VALUE = 1", diff)
        self.assertEqual(first["context_paths"], ["unchanged.txt"])
        self.assertNotIn("This stable API contract", json.dumps(first))
        self.assertEqual(first["workspace"]["path"], str(self.project.resolve()))
        self.assertEqual(first["plan_path"], str(self.run / "plan.md"))
        self.assertEqual(first["check_results"]["status"], "passed")
        result = first["check_results"]["results"][0]
        self.assertNotIn("stdout", result)
        self.assertTrue(Path(result["stdout_path"]).is_file())
        self.assertEqual(self.state()["attempts"][0]["activity"], ACTIVITY)
        # status shows each round's tool calls, as the final report does.
        rounds = self.engine.status(self.run_id)["reviews"]
        self.assertEqual([(r["number"], r["reviewer_id"], r["status"], r["verdict"], r["tool_calls"]) for r in rounds],
                         [(1, "codex", "succeeded", "pass", ACTIVITY["tool_calls"]),
                          (2, "opencode", "succeeded", "pass", ACTIVITY["tool_calls"])])
        self.assertEqual(first["previous_reviews"], [])
        self.assertEqual(second["previous_reviews"][0]["review"]["verdict"], "pass")
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])

    def test_an_answer_follow_up_count_reaches_the_attempt_record_and_status(self):
        self.start()
        self.ready()
        respond = self.reviewer.side_effect
        def reasked(prepared, validate):
            result = respond(prepared, validate)
            return {**result, "activity": {**result["activity"], "answer_follow_ups": 1}}
        self.reviewer.side_effect = reasked
        reviewed = self.review()
        self.assertEqual(reviewed["reviews"][0]["answer_follow_ups"], 1)
        self.assertEqual(self.state()["attempts"][0]["activity"]["answer_follow_ups"], 1)

    def test_a_follow_up_failure_message_reaches_the_attempt_record_and_status(self):
        self.start()
        self.ready()
        message = ("The answer follow-up failed: the reviewer was asked once, in the same session, to send "
                   "its review again with the refusal's reason and the required output schema after its "
                   "first answer was refused (Invalid reviewer JSON); "
                   "the follow-up failed (Invalid reviewer JSON); "
                   "its records are in /run/review-processes/01/follow-up")
        self.reviewer.side_effect = ReviewerError(message)
        self.review()
        state = self.state()
        self.assertEqual(state["attempts"][-1]["error"], message)
        self.assertEqual(state["last_error"], message)

    def test_code_change_invalidates_prior_approval_and_requires_fresh_checks(self):
        self.start()
        self.ready()
        self.review()
        original = self.state()["candidate"]["snapshot_id"]
        self.source.write_text("VALUE = 2\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "Code changed"):
            self.review()
        self.assertEqual(len(self.state()["attempts"]), 1)
        refreshed = self.checkpoint()
        self.assertEqual(refreshed["approvals"], {})
        self.assertNotEqual(refreshed["candidate"]["snapshot_id"], original)
        with self.assertRaises(DevFlowError):
            self.review()
        self.engine.check(self.run_id, self.session)
        self.assertEqual(self.review()["status"], "ready_review")
        final = self.review()
        self.assertEqual(final["status"], "completed")
        self.assertEqual([r["kind"] for r in self.reviewers], ["codex", "opencode", "codex"])

    def test_review_is_gated_on_checkpoint_and_successful_checks(self):
        self.config["checks"][0]["argv"] = [sys.executable, "-c", "raise SystemExit(1)"]
        self.write_config()
        self.start()
        with self.assertRaises(DevFlowError):
            self.review()
        self.checkpoint()
        with self.assertRaises(DevFlowError):
            self.review()
        result = self.engine.check(self.run_id, self.session)
        self.assertEqual(result["status"], "implementing")
        self.assertEqual(result["validation"]["status"], "failed")
        with self.assertRaises(DevFlowError):
            self.review()
        self.reviewer.assert_not_called()
        self.assertEqual(len(self.state()["attempts"]), 0)

    def test_attempt_is_durably_reserved_before_dispatch(self):
        self.start()
        self.ready()

        def observe(*args, **kwargs):
            stored = self.state()
            self.assertEqual(stored["status"], "reviewing")
            self.assertEqual(len(stored["attempts"]), 1)
            attempt = stored["attempts"][0]
            self.assertEqual(attempt["status"], "dispatched")
            self.assertEqual(stored["inflight"]["kind"], "review")
            self.assertEqual(stored["inflight"]["number"], 1)
            self.assertEqual(stored["inflight"]["target"], attempt["snapshot_id"])
            packet = self.run / attempt["packet_path"]
            self.assertTrue(packet.is_file())
            self.assertEqual(digest(packet.read_bytes()), attempt["packet_sha256"])
            # No lock is held while the external reviewer runs.
            self.assertFalse((self.run / "state.lock").exists())
            return self.respond(*args, **kwargs)

        self.reviewer.side_effect = observe
        result = self.review()
        self.assertEqual(result["review_count"], 1)
        self.assertIsNone(result["inflight"])

    def test_final_prompt_rejected_before_artifacts_and_reservation(self):
        self.start()
        self.ready()
        before = (self.run / "state.json").read_bytes()
        with patch("devflow_core.common.reviewers.MAX_PACKET_BYTES", 1):
            with self.assertRaisesRegex(ReviewerError, "byte limit"):
                self.engine.review(self.run_id, self.session)
        self.reviewer.assert_not_called()
        self.assertEqual((self.run / "state.json").read_bytes(), before)
        self.assertFalse((self.run / "reviews").exists())
        self.assertFalse((self.run / "review-processes").exists())

    def test_preflight_failure_before_dispatch_does_not_consume_attempt(self):
        self.start()
        self.ready()
        self.preflight.side_effect = DevFlowError("Requested model CLI capability unavailable")
        with self.assertRaises(DevFlowError):
            self.review()
        self.assertEqual(len(self.state()["attempts"]), 0)
        self.assertEqual(self.state()["status"], "ready_review")
        self.assertIsNone(self.state()["inflight"])
        self.assertFalse((self.run / "reviews").exists())
        self.reviewer.assert_not_called()

    def test_review_checks_the_reviewer_in_the_verified_workspace(self):
        self.start()
        self.ready()
        self.review()
        self.assertEqual(self.preflight.call_args.kwargs["cwd"], self.project)

    def test_a_workspace_that_fails_verification_starts_no_reviewer_check(self):
        self.start()
        self.ready()
        with patch.object(engine_module, "verify_workspace", side_effect=DevFlowError("workspace replaced")):
            with self.assertRaisesRegex(DevFlowError, "workspace replaced"):
                self.review()
        self.preflight.assert_not_called()
        state = self.state()
        self.assertEqual((state["status"], state["attempts"], state["inflight"]), ("ready_review", [], None))

    def test_devin_refusing_the_workspace_before_a_review_does_not_consume_attempt(self):
        from tests.common.test_devin import FAKE_DEVIN
        fake = self.base / "fake devin.py"
        fake.write_text(FAKE_DEVIN, encoding="utf-8")
        self.config["reviewers"] = [{"id": "devin", "kind": "devin", "command": [sys.executable, str(fake), "untrusted"],
                                     "model": "swe-2", "effort": "high", "timeout_seconds": 30}]
        self.write_config()
        self.start()
        self.ready()
        self.preflight_patch.stop()  # The real check runs before any reservation.
        with self.assertRaisesRegex(ReviewerError, "Devin does not trust the reviewer directory"):
            self.review()
        state = self.state()
        self.assertEqual((state["status"], state["attempts"], state["inflight"]), ("ready_review", [], None))
        self.assertFalse((self.run / "reviews").exists())
        self.assertFalse((self.run / "review-processes").exists())
        self.reviewer.assert_not_called()

    def test_missing_reviewer_cli_fails_preflight_without_consuming_attempt(self):
        missing = str(self.base / "no such reviewer cli")
        self.config["reviewers"] = [
            {"id": "codex", "kind": "codex", "command": [missing], "model": "m", "effort": "high", "timeout_seconds": 10},
            {"id": "opencode", "kind": "opencode", "command": [missing], "model": "m", "effort": "high", "timeout_seconds": 10},
        ]
        self.write_config()
        self.start()
        self.ready()
        self.preflight_patch.stop()  # The real local probe runs before any reservation.
        with self.assertRaisesRegex(DevFlowError, "not found"):
            self.review()
        state = self.state()
        self.assertEqual((state["status"], state["attempts"], state["inflight"]), ("ready_review", [], None))
        self.assertFalse((self.run / "reviews").exists())
        self.assertFalse((self.run / "review-processes").exists())
        self.reviewer.assert_not_called()

    def test_oversized_packet_fails_before_dispatch_without_truncation(self):
        self.config["snapshot"]["max_packet_bytes"] = 1024
        self.write_config()
        self.start()
        self.ready()
        with self.assertRaisesRegex(DevFlowError, "packet exceeds"):
            self.review()
        self.assertEqual(self.state()["status"], "ready_review")
        self.assertEqual(len(self.state()["attempts"]), 0)
        self.reviewer.assert_not_called()

    def test_failed_dispatches_count_and_alternate_without_resume_reset(self):
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("Offline simulated provider failure")
        for number in range(1, 7):
            result = self.review()
            self.assertEqual(result["review_count"], number)
            # A failure moves on to the next configured reviewer; only the same
            # reviewer's second consecutive failure pauses. The last failure
            # leaves no attempt to retry: the next review request asks the human.
            expected = "ready_review" if number in {1, 2, 6} else "paused_error"
            self.assertEqual(result["status"], expected)
            if expected == "paused_error":
                self.assertIn("failed in reviews", result["last_error"])
                resumed = self.resume()
                self.assertEqual(resumed["review_count"], number)
                self.assertEqual(resumed["status"], "ready_review")
        self.assertEqual([call.args[0].config["kind"] for call in self.reviewer.call_args_list], ["codex", "opencode"] * 3)
        self.assertIsNone(result["next_reviewer"])
        self.assertEqual(self.review()["status"], "awaiting_human")
        self.assertEqual(self.reviewer.call_count, 6)
        stopped = self.at_limit("stop")
        self.assertEqual(stopped["status"], "exhausted")
        self.assertFalse(stopped["report"]["all_reviewers_approved"])
        with self.assertRaises(DevFlowError):
            self.review()
        self.assertEqual(self.reviewer.call_count, 6)

    def test_unknown_outcome_requires_human_recovery_and_keeps_attempt(self):
        self.start()
        self.ready()
        self.reviewer.side_effect = KeyboardInterrupt("simulated caller interruption")
        with self.assertRaises(KeyboardInterrupt):
            self.review()
        self.assertEqual(self.state()["status"], "reviewing")
        self.assertIsNotNone(self.state()["inflight"])
        self.assertEqual(len(self.state()["attempts"]), 1)
        self.assertEqual([r["status"] for r in self.engine.status(self.run_id)["reviews"]], ["dispatched"])
        self.assertNotAccepted(f"/devflow:resume {self.run_id}", "may still be running")
        self.assertNotAccepted(f"/devflow:resume {self.run_id}", "may still be running", "new-claude-session")
        with self.assertRaisesRegex(DevFlowError, "confirm"):
            self.engine.recover(self.run_id)
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertIsNone(recovered["inflight"])
        self.assertEqual(recovered["review_count"], 1)
        self.assertEqual(recovered["attempts"][0]["status"], "failed")
        self.assertEqual([r["status"] for r in recovered["reviews"]], ["failed"])
        self.reviewer.side_effect = self.respond
        self.resume("new-claude-session")
        self.assertEqual(self.review()["attempts"][-1]["reviewer_id"], "opencode")

    def test_wrong_snapshot_or_malformed_result_never_approves(self):
        self.start()
        self.ready()

        expected = self.state()["candidate"]["snapshot_id"]
        self.alter = lambda review: review.update(snapshot_id="different-snapshot")
        result = self.review()
        self.assertEqual(result["status"], "ready_review")
        self.assertEqual(result["approvals"], {})
        self.assertEqual(result["review_count"], 1)
        # The snapshot check lives in the answer checks now: its message is the
        # attempt's error (the fake reviewer cannot be asked again).
        self.assertEqual(result["attempts"][0]["error"],
                         f"snapshot_id must be the snapshot under review: {expected}")

        self.alter = lambda review: review.update(unexpected="not allowed")
        result = self.review()
        self.assertEqual(result["status"], "ready_review")
        self.assertEqual(result["review_count"], 2)
        self.assertEqual(result["approvals"], {})

    def test_reviewer_failure_keeps_other_approvals_for_the_same_snapshot(self):
        self.start()
        self.ready()
        self.assertEqual(self.review()["status"], "ready_review")  # codex passes
        snapshot = self.state()["candidate"]["snapshot_id"]
        self.alter = lambda review: review.update(unexpected="not allowed")
        failed = self.review()  # opencode: a reply with an extra field
        self.assertEqual(failed["status"], "ready_review")
        self.assertEqual(failed["approvals"], {"codex": snapshot})
        failed = self.review()  # codex fails too; its earlier pass still counts
        self.assertEqual(failed["status"], "ready_review")
        self.assertEqual(failed["approvals"], {"codex": snapshot})
        self.alter = None
        final = self.review()  # opencode passes
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["review_count"], 4)
        self.assertEqual([r["id"] for r in self.reviewers], ["codex", "opencode", "codex", "opencode"])
        self.assertEqual([a["status"] for a in final["attempts"]], ["succeeded", "failed", "failed", "succeeded"])
        self.assertEqual(final["approvals"], {"codex": snapshot, "opencode": snapshot})

    def test_repeated_failure_by_the_same_reviewer_pauses(self):
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("Offline simulated provider failure")
        first, second, third = self.review(), self.review(), self.review()
        # Each reviewer's first failure moves on to the next configured reviewer.
        self.assertEqual(first["status"], "ready_review")
        self.assertEqual(second["status"], "ready_review")
        # Codex's own previous round (review 1) also failed: the run pauses.
        self.assertEqual(third["status"], "paused_error")
        self.assertEqual(third["attempts"][2]["reviewer_id"], "codex")
        self.assertIn("Reviewer codex failed in reviews 1 and 3 in a row", third["last_error"])
        self.assertIn(f"/devflow:resume {self.run_id}", third["last_error"])
        self.assertTrue(third["last_error"].endswith("Reviewer error: Offline simulated provider failure"))
        # The attempt's own record keeps the plain message.
        self.assertEqual(third["attempts"][2]["error"], "Offline simulated provider failure")
        self.assertEqual(self.resume()["status"], "ready_review")

    def test_a_repeated_failure_after_the_other_reviewer_passed_pauses(self):
        self.start()
        self.ready()
        # codex fails, opencode passes, codex fails in its own next round.
        def sequence(prepared, validate):
            if prepared.config["id"] == "opencode":
                return self.respond(prepared, validate)
            raise DevFlowError("codex down")

        self.reviewer.side_effect = sequence
        self.assertEqual(self.review()["status"], "ready_review")
        passed = self.review()
        self.assertEqual(passed["status"], "ready_review")
        snapshot = passed["attempts"][1]["snapshot_id"]
        failed = self.review()
        # Codex's own previous round failed too: the run pauses even though
        # opencode approved in between, and that approval is kept.
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("Reviewer codex failed in reviews 1 and 3 in a row", failed["last_error"])
        self.assertEqual(failed["approvals"], {"opencode": snapshot})

    def test_process_cleanup_failure_pauses_at_any_point(self):
        self.start()
        self.ready()
        self.reviewer.side_effect = ProcessCleanupError(
            "A child process did not terminate; stop it manually before continuing")
        failed = self.review()
        self.assertEqual(failed["status"], "paused_error")
        self.assertEqual(failed["attempts"][0]["status"], "failed")
        self.assertIn("did not terminate", failed["last_error"])
        self.assertEqual(self.resume()["status"], "ready_review")

    def test_process_cleanup_failure_pauses_even_at_the_limit(self):
        self.config["review_rounds"] = 1
        self.write_config()
        self.start()
        self.ready()
        # An ordinary failure advances to the next reviewer; the cleanup failure
        # at the limit still pauses instead of asking the human.
        self.reviewer.side_effect = DevFlowError("Unsuccessful independent review")
        self.assertEqual(self.review()["status"], "ready_review")
        self.reviewer.side_effect = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; stop them manually before continuing")
        failed = self.review()
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("kept its output pipes open", failed["last_error"])
        self.assertEqual(self.resume()["status"], "ready_review")
        # From ready_review, the next review request asks the human at the limit.
        asked = self.review()
        self.assertEqual(asked["status"], "awaiting_human")
        self.assertEqual(self.reviewer.call_count, 2)

    def single_reviewer(self, rounds=4):
        self.config["reviewers"] = [{"id": "codex", "kind": "codex", "command": ["fixture", "--go"],
                                     "model": "fixture-model", "effort": "high", "timeout_seconds": 30}]
        self.config["review_rounds"] = rounds
        self.write_config()

    def test_the_single_configured_reviewer_passing_after_a_failure_completes(self):
        self.single_reviewer()
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("codex down")
        self.assertEqual(self.review()["status"], "ready_review")
        self.reviewer.side_effect = self.respond
        result = self.review()
        # With one reviewer the next round is the same reviewer; a pass completes.
        self.assertEqual(result["status"], "completed")
        self.assertEqual([c.args[0].config["id"] for c in self.reviewer.call_args_list],
                         ["codex", "codex"])

    def test_the_single_configured_reviewer_failing_again_after_resume_pauses(self):
        self.single_reviewer()
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("codex down")
        self.assertEqual(self.review()["status"], "ready_review")
        failed = self.review()
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("failed in reviews 1 and 2 in a row", failed["last_error"])
        self.assertEqual(self.resume()["status"], "ready_review")
        # Resume does not restart the count: one more failure pauses again.
        failed = self.review()
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("failed in reviews 2 and 3 in a row", failed["last_error"])

    def test_the_single_configured_reviewers_second_failure_at_the_limit_asks(self):
        self.single_reviewer(rounds=2)
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("codex down")
        self.assertEqual(self.review()["status"], "ready_review")
        # The second consecutive failure lands at the limit: ready for the
        # budget question rather than the repeated-failure pause.
        self.assertEqual(self.review()["status"], "ready_review")
        asked = self.review()
        self.assertEqual(asked["status"], "awaiting_human")
        self.assertEqual(self.reviewer.call_count, 2)
        self.assertEqual(self.at_limit("stop")["status"], "exhausted")

    def test_a_failed_round_sets_last_error_until_the_next_review(self):
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("codex down")
        failed = self.review()
        self.assertEqual((failed["status"], failed["last_error"]), ("ready_review", "codex down"))
        self.assertIsNotNone(self.state()["last_error"])
        # The next review request clears it before dispatching the next reviewer.
        self.reviewer.side_effect = self.respond
        passed = self.review()
        self.assertIsNone(passed["last_error"])
        self.assertIsNone(self.state()["last_error"])

    def test_a_recovered_round_counts_as_a_failure_for_the_same_reviewer(self):
        self.start()
        self.ready()
        self.reviewer.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.review()
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual((recovered["status"], recovered["attempts"][0]["status"]),
                         ("paused_error", "failed"))
        self.resume()
        # Codex's own previous round is the recovered one, whose record is a failure.
        self.reviewer.side_effect = DevFlowError("down")
        self.assertEqual(self.review()["status"], "ready_review")  # opencode fails once
        failed = self.review()  # codex fails again
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("Reviewer codex failed in reviews 1 and 3 in a row", failed["last_error"])

    def test_a_cleanup_failure_checking_the_workspace_after_a_review_pauses(self):
        self.start()
        self.ready()
        with self.patch_current_after_dispatch():
            failed = self.review()
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("kept pipes", failed["last_error"])

    def test_a_cleanup_failure_checking_the_workspace_pauses_also_with_accept(self):
        self.config.update(review_rounds=1, on_review_limit="accept")
        self.write_config()
        self.start()
        self.ready()
        self.reviewer.side_effect = DevFlowError("codex down")
        self.assertEqual(self.review()["status"], "ready_review")
        self.reviewer.side_effect = self.respond
        with self.patch_current_after_dispatch():
            failed = self.review()
        # A child may still run: nothing is decided at the limit before a human checks.
        self.assertEqual((failed["status"], failed["rounds_end"]), ("paused_error", None))

    def patch_current_after_dispatch(self, error=None):
        """_current works at dispatch (before the reviewer) and raises the given error
        (a ProcessCleanupError by default) at finish (the workspace check after the
        review ran)."""
        error = error if error is not None else ProcessCleanupError("descendants kept pipes")
        real_current = self.engine._current
        calls = []

        def flaky(state):
            calls.append(1)
            if len(calls) > 1:
                raise error
            return real_current(state)

        return patch.object(self.engine, "_current", side_effect=flaky)

    def test_a_raw_oserror_checking_the_workspace_pauses(self):
        self.start()
        self.ready()
        with self.patch_current_after_dispatch(NotADirectoryError("lost a directory")):
            failed = self.review()
        # A filesystem error in the post-review check is treated like a changed
        # workspace: the round is finalized, not left in reviewing.
        self.assertEqual(failed["status"], "paused_error")
        self.assertEqual(failed["attempts"][0]["status"], "failed")
        self.assertIn("lost a directory", failed["attempts"][0]["error"])
        self.assertIn("lost a directory", failed["last_error"])

    def test_reviewer_failure_and_workspace_oserror_record_both_messages(self):
        self.start()
        self.ready()

        def reviewer(prepared, validate):
            raise ReviewerError("provider down")

        self.reviewer.side_effect = reviewer
        with self.patch_current_after_dispatch(NotADirectoryError("lost a directory")):
            failed = self.review()
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("provider down; ", failed["attempts"][0]["error"])
        self.assertIn("lost a directory", failed["attempts"][0]["error"])
        self.assertIn("provider down; ", failed["last_error"])
        self.assertIn("lost a directory", failed["last_error"])

    def test_an_interrupt_wrapped_by_post_review_cleanup_stays_in_reviewing(self):
        self.start()
        self.ready()
        wrapped = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; "
            "stop them manually before continuing")
        wrapped.__cause__ = KeyboardInterrupt("simulated caller interruption")
        # The post-review workspace check fails cleanup around an interrupt; the
        # interrupt itself propagates and the reservation stays for recovery.
        with self.patch_current_after_dispatch(wrapped):
            with self.assertRaises(KeyboardInterrupt):
                self.review()
        self.assertEqual(self.state()["status"], "reviewing")
        recovered = self.engine.recover(self.run_id, confirmed=True)
        # A recovered round pauses while attempts remain; its record is a failure.
        self.assertEqual(recovered["status"], "paused_error")
        self.assertEqual(recovered["attempts"][0]["status"], "failed")

    def undecodable_name(self):
        """A file name with undecodable UTF-8 bytes; skip when the filesystem
        (for example APFS) refuses to create it."""
        bad = os.fsencode(self.project) + b"/bad-\xff-name.py"
        try:
            os.close(os.open(bad, os.O_WRONLY | os.O_CREAT, 0o644))
            os.unlink(bad)
        except OSError:
            self.skipTest("the filesystem rejects undecodable UTF-8 file names")
        return bad

    @unittest.skipIf(os.name != "posix", "POSIX file names can hold undecodable bytes")
    def test_an_undecodable_file_name_during_review_is_a_failed_round(self):
        self.start()
        self.ready()
        bad = self.undecodable_name()

        def reviewer(prepared, validate):
            # A file whose name does not decode as UTF-8 appears during the review.
            os.close(os.open(bad, os.O_WRONLY | os.O_CREAT, 0o644))
            return self.respond(prepared, validate)

        self.reviewer.side_effect = reviewer
        try:
            failed = self.review()
        finally:
            if os.path.exists(bad):
                os.unlink(bad)
        # The snapshot signature's encoding failure is a content problem, not a
        # stuck round: the attempt is finalized like a changed workspace.
        self.assertEqual(failed["status"], "paused_error")
        self.assertEqual(failed["attempts"][0]["status"], "failed")
        self.assertIn("cannot be encoded", failed["attempts"][0]["error"])
        self.assertIn("cannot be encoded", failed["last_error"])

    @unittest.skipIf(os.name != "posix", "POSIX file names can hold undecodable bytes")
    def test_reviewer_failure_and_an_undecodable_file_name_record_both(self):
        self.start()
        self.ready()
        bad = self.undecodable_name()

        def reviewer(prepared, validate):
            os.close(os.open(bad, os.O_WRONLY | os.O_CREAT, 0o644))
            raise ReviewerError("provider down")

        self.reviewer.side_effect = reviewer
        try:
            failed = self.review()
        finally:
            if os.path.exists(bad):
                os.unlink(bad)
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("provider down; ", failed["attempts"][0]["error"])
        self.assertIn("cannot be encoded", failed["attempts"][0]["error"])

    def test_reviewer_failure_and_workspace_change_record_both_messages(self):
        self.start()
        self.ready()

        def reviewer(prepared, validate):
            self.source.write_text("VALUE = 99\n", encoding="utf-8")
            raise ReviewerError("provider down")

        self.reviewer.side_effect = reviewer
        failed = self.review()
        # A content change during the review never auto-continues.
        self.assertEqual(failed["status"], "paused_error")
        self.assertEqual(failed["attempts"][0]["status"], "failed")
        self.assertIn("provider down; ", failed["attempts"][0]["error"])
        self.assertIn("changed since checkpoint", failed["attempts"][0]["error"])

    def test_sixth_correction_is_checked_then_stopping_at_the_limit_leaves_it_unreviewed(self):
        self.start()
        self.ready()
        self.response_kind = "changes_required"
        for number in range(1, 7):
            result = self.review()
            self.assertEqual(result["status"], "needs_revision")
            self.assertEqual(result["review_count"], number)
            self.assertEqual(self.reflect()["status"], "implementing")
            result = self.ready(number + 1)
            self.assertEqual(result["status"], "ready_review")
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 7\n")
        self.assertEqual(self.review()["status"], "awaiting_human")
        self.assertEqual(self.reviewer.call_count, 6)
        result = self.at_limit("stop")
        self.assertEqual(result["status"], "exhausted")
        self.assertEqual((result["report"]["review_rounds"], result["report"]["rounds_end"]), (3, None))
        self.assertEqual(result["review_count"], 6)
        self.assertEqual(result["validation"]["status"], "passed")
        self.assertTrue(result["report"]["unreviewed_final_changes"])
        self.assertFalse(result["report"]["all_reviewers_approved"])
        self.assertEqual([r["kind"] for r in self.reviewers], ["codex", "opencode"] * 3)
        self.assertEqual(len(result["reflections"]), 6)
        self.assertFinalReportSaved(result)
        with self.assertRaises(DevFlowError):
            self.review()

    def test_single_pass_at_sixth_attempt_is_not_completion(self):
        self.start()
        self.ready()
        self.fail_until_last()
        result = self.review()
        self.assertEqual(result["status"], "ready_review")
        self.assertEqual(set(result["approvals"]), {"opencode"})
        self.assertEqual(self.review()["status"], "awaiting_human")
        result = self.at_limit("stop")
        self.assertEqual(result["status"], "exhausted")
        self.assertFalse(result["report"]["all_reviewers_approved"])

    def test_the_limit_question_keeps_approvals_and_continue_dispatches_the_seventh_review(self):
        self.start()
        self.ready()
        self.fail_until_last()
        passed = self.review()  # the sixth review: opencode approves
        snapshot = passed["candidate"]["snapshot_id"]
        self.assertEqual(passed["approvals"], {"opencode": snapshot})
        self.preflight.reset_mock()
        asked = self.review()
        # No reviewer starts and no CLI is probed at the limit.
        self.preflight.assert_not_called()
        self.assertEqual(self.reviewer.call_count, 6)
        self.assertEqual(asked["status"], "awaiting_human")
        self.assertEqual(asked["escalation"]["detail"]["kind"], "review_budget")
        self.assertEqual((asked["escalation"]["reason"], asked["escalation"]["questions"]),
                         (REVIEW_LIMIT_REASON, [limit_question(snapshot)]))
        self.assertEqual(read_json(self.run / asked["escalations"][-1])["detail"]["kind"], "review_budget")
        self.assertEqual(asked["approvals"], {"opencode": snapshot})
        # The resume command is never the answer.
        self.resume()
        self.assertEqual(self.engine.status(self.run_id)["human_events"], [])
        evidence = self.answer("Continue with one more round.")
        with self.assertRaisesRegex(DevFlowError, "continue/stop/accept"):
            self.engine.resolve(self.run_id, self.session, evidence, "cancel", "Cancel is not this question's answer.")
        continued = self.engine.resolve(self.run_id, self.session, evidence, "continue", "The user chose one more round.")
        self.assertEqual((continued["status"], continued["review_rounds"], continued["next_reviewer"]),
                         ("ready_review", 4, "codex"))
        self.assertEqual(continued["approvals"], {"opencode": snapshot})
        self.assertEqual(continued["config"]["review_rounds"], 3)
        self.assertEqual(read_json(self.run / continued["resolutions"][-1])["decision"], "continue")
        final = self.review()  # the seventh review: codex approves the same snapshot
        self.assertEqual(self.reviewers[-1]["id"], "codex")
        self.assertEqual(self.reviewer.call_count, 7)
        self.assertEqual((final["status"], final["review_count"]), ("completed", 7))
        self.assertEqual((final["report"]["review_rounds"], final["report"]["rounds_end"]["reason"]), (4, "approved"))

    def test_stop_answers_only_the_limit_question(self):
        self.start()
        self.escalate()
        evidence = self.answer("Implement VALUE = 1.")
        with self.assertRaisesRegex(DevFlowError, "continue/cancel"):
            self.engine.resolve(self.run_id, self.session, evidence, "stop", "Stop is only for the review limit.")
        self.assertEqual(self.engine.resolve(self.run_id, self.session, evidence, "continue", "Use 1.")["status"],
                         "implementing")

    def test_a_code_change_during_the_last_review_pauses_also_with_accept(self):
        self.config.update(review_rounds=1, on_review_limit="accept")
        self.write_config()
        self.start()
        self.ready()
        self.assertEqual(self.review()["status"], "ready_review")  # codex approves

        def edit_during_review(*args, **kwargs):
            self.source.write_text("VALUE = 2\n", encoding="utf-8")
            return self.respond(*args, **kwargs)

        self.reviewer.side_effect = edit_during_review
        failed = self.review()
        # Nothing is accepted until the human resumes and the new version is checked.
        self.assertEqual((failed["status"], failed["review_count"], failed["rounds_end"]), ("paused_error", 2, None))
        self.assertIn("changed since checkpoint", failed["last_error"])
        self.assertEqual(self.resume()["status"], "ready_review")
        with self.assertRaisesRegex(DevFlowError, "changed since checkpoint"):
            self.review()
        self.assertEqual(self.checkpoint()["approvals"], {})
        self.assertEqual(self.engine.check(self.run_id, self.session)["status"], "ready_review")
        self.assertEqual(self.review()["status"], "auto_accepted")
        self.assertEqual(self.reviewer.call_count, 2)

    def test_manual_validation_at_the_limit_leads_to_the_question(self):
        self.config.update(checks=[], review_rounds=1)
        self.write_config()
        self.start()
        self.response_kind = "changes_required"
        for value in (1, 2):
            self.assertEqual(self.ready(value)["status"], "awaiting_human")
            evidence = self.answer(f"I validated VALUE = {value}.")
            self.engine.resolve(self.run_id, self.session, evidence, "continue", "Manually validated.")
            self.assertEqual(self.review()["status"], "needs_revision")
            self.reflect()
        self.assertEqual(self.ready(3)["status"], "awaiting_human")
        evidence = self.answer("I validated VALUE = 3.")
        validated = self.engine.resolve(self.run_id, self.session, evidence, "continue", "Manually validated.")
        self.assertEqual((validated["status"], validated["review_count"]), ("ready_review", 2))
        self.assertEqual(self.review()["escalation"]["detail"]["kind"], "review_budget")

    def test_reflection_requires_one_explicit_disposition_per_finding(self):
        self.start()
        self.ready()
        self.response_kind = "changes_required"
        self.review()
        path = self.draft / "invalid-decisions.json"
        atomic_write_json(path, {"review_number": 1, "summary": "Missing evidence", "decisions": []})
        with self.assertRaisesRegex(DevFlowError, "Missing finding"):
            self.engine.reflect(self.run_id, self.session, path)
        self.assertEqual(self.state()["status"], "needs_revision")
        self.assertEqual(self.state()["reflections"], [])
        result = self.reflect("reject")
        self.assertEqual(result["status"], "implementing")
        self.assertEqual(result["approvals"], {})


class RoundsTests(EngineFixture):
    """One combination of the rounds in Implement: on_review_limit accept, then an end stage."""

    def test_accept_by_the_setting_runs_the_end_stage_and_ends_after_its_fix_is_checked(self):
        reviewers = WORKFLOWS["implement"].load_config(())["reviewers"]
        self.config.update(review_rounds=1, on_review_limit="accept",
                           reviewers=reviewers + [{**reviewers[0], "id": f"final-{n}", "when": "end"} for n in (1, 2)])
        self.write_config()
        self.start()
        self.ready(1)
        self.response_kind = "changes_required"
        for value in (2, 3):
            self.assertEqual(self.review()["status"], "needs_revision")
            self.reflect()
            self.assertEqual(self.ready(value)["status"], "ready_review")
        # The rounds are used up with a finding left: the request ends the rounds without a
        # question and starts no reviewer; the end stage starts with the next request.
        limit = self.review()
        self.assertEqual((limit["status"], limit["rounds_end"]["reason"], limit["escalation"], limit["next_reviewer"]),
                         ("ready_review", "auto_accepted", None, "final-1"))
        self.assertEqual(self.reviewer.call_count, 2)
        self.assertEqual(self.review()["status"], "needs_revision")
        self.reflect()
        # The fix of the end stage's finding is checked before the next end-stage reviewer sees it.
        self.source.write_text("VALUE = 4\n", encoding="utf-8")
        self.assertEqual(self.checkpoint()["status"], "ready_check")
        with self.assertRaises(DevFlowError):
            self.review()
        self.assertEqual(self.engine.check(self.run_id, self.session)["status"], "ready_review")
        # final-2 reviews the checked fix once; its own fix is checked, and no review follows.
        self.assertEqual(self.review()["status"], "needs_revision")
        attempts = self.state()["attempts"]
        self.assertEqual([attempt["reviewer_id"] for attempt in attempts], ["codex", "opencode", "final-1", "final-2"])
        self.assertNotEqual(attempts[2]["snapshot_id"], attempts[3]["snapshot_id"])
        self.reflect()
        self.assertEqual(self.ready(6)["status"], "ready_review")
        # The run ends with the next request, once the workspace still holds the checked checkpoint.
        self.source.write_text("VALUE = 7\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "changed since checkpoint"):
            self.review()
        self.assertEqual(self.state()["status"], "ready_review")
        self.source.write_text("VALUE = 6\n", encoding="utf-8")
        ended = self.review()
        self.assertEqual((ended["status"], ended["review_count"]), ("auto_accepted", 4))
        self.assertEqual(self.reviewer.call_count, 4)
        self.assertFinalReportSaved(ended)
        report = ended["report"]
        self.assertEqual((report["rounds_end"]["reason"], report["final_snapshot_reviewed"]), ("auto_accepted", False))
        # The report and its summary count the same reviewers, end stage included.
        self.assertEqual((report["all_reviewers_approved"],
                          report["review_summary"]["approval"]["all_reviewers_approved"]), (False, False))
        self.assertIn(summary_module.UNREVIEWED_TEXT, report["warning"])
        self.assertIn("- End stage: review 3 final-1 changes_required, review 4 final-2 changes_required\n",
                      ended["review_summary_markdown"])


class HumanEvidenceTests(EngineFixture):
    def test_missing_automated_checks_require_real_manual_evidence(self):
        self.config["checks"] = []
        self.write_config()
        self.start()
        original_event = self.state()["event_ids"][0]
        result = self.ready()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(result["validation"]["status"], "not_configured")
        self.assertEqual(result["human_events"], [])
        with self.assertRaises(DevFlowError):
            self.review()
        with self.assertRaisesRegex(DevFlowError, "AFTER"):
            self.engine.resolve(self.run_id, self.session, original_event, "continue", "Old start event is not evidence.")
        evidence = self.answer("I ran the documented manual cases on this exact version; VALUE is correct.")
        self.assertEqual([item["event_id"] for item in self.engine.status(self.run_id)["human_events"]], [evidence])
        result = self.engine.resolve(self.run_id, self.session, evidence, "continue", "The user manually validated this exact snapshot.")
        self.assertEqual(result["status"], "ready_review")
        self.assertEqual(result["validation"]["status"], "human_attested")
        self.assertEqual(result["validation"]["kind"], "manual")
        self.review()
        self.assertEqual(self.packets[-1]["validation"]["kind"], "manual")
        self.assertEqual(self.packets[-1]["human_resolutions"][-1]["human_event"]["event_id"], evidence)
        self.assertEqual(self.review()["status"], "completed")

    def test_changed_snapshot_cannot_reuse_manual_answer(self):
        self.config["checks"] = []
        self.write_config()
        self.start()
        self.ready()
        evidence = self.answer()
        self.source.write_text("VALUE = 999\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "Code changed"):
            self.engine.resolve(self.run_id, self.session, evidence, "continue", "Approved earlier version only.")
        self.assertEqual(self.state()["status"], "awaiting_human")
        self.assertEqual(self.state()["resolutions"], [])
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.assertEqual(self.engine.resolve(self.run_id, self.session, evidence, "continue", "The restored exact version was manually validated.")["status"], "ready_review")

    def test_only_post_escalation_human_events_can_resolve(self):
        self.start()
        old_event = self.prompt("Prefer a small implementation.")
        self.assertRegex(old_event, EVENT_ID)
        self.escalate()
        for event in (old_event, "evt-" + "f" * 32, "f" * 32):
            with self.subTest(event=event), self.assertRaises(DevFlowError):
                self.engine.resolve(self.run_id, self.session, event, "continue", "Not a new actual answer.")
        command = self.prompt(f"/devflow:resume {self.run_id}")
        self.assertRegex(command, EVENT_ID)
        with self.assertRaisesRegex(DevFlowError, "resume command are not answers"):
            self.engine.resolve(self.run_id, self.session, command, "continue", "A command is not approval.")
        ordinary = self.prompt("Use VALUE = 1; continue with the existing scope.")
        with self.assertRaisesRegex(DevFlowError, "AskUserQuestion"):
            self.engine.resolve(self.run_id, self.session, ordinary, "continue", "An ordinary prompt is not approval evidence.")
        self.assertEqual(self.engine.status(self.run_id)["human_events"], [])
        event = self.answer("Use VALUE = 1; continue with the existing scope.")
        result = self.engine.resolve(self.run_id, self.session, event, "continue", "The user selected VALUE = 1.")
        self.assertEqual(result["status"], "implementing")
        self.assertIsNone(result["escalation"])
        saved = read_json(self.run / result["resolutions"][0])
        self.assertEqual(saved["human_event"]["event_id"], event)
        self.assertEqual(saved["human_event"]["kind"], "question")
        self.assertIn("Use VALUE = 1; continue with the existing scope.", saved["human_event"]["answer_text"])

    def test_string_answer_text_is_the_exact_human_text(self):
        self.start()
        self.escalate()
        self.ask(tool_use_id="string-answer", tool_input={"questions": [{"question": "Which VALUE?"}]},
                 tool_response="Use VALUE = 3, please.")
        self.assertEqual([item["answer_text"] for item in self.engine.status(self.run_id)["human_events"]],
                         ["Use VALUE = 3, please."])

    def test_resume_rebinds_owner_and_establishes_new_human_boundary(self):
        self.start()
        self.escalate()
        old_event = self.answer("Old-session answer before handoff.")
        self.assertEqual([item["event_id"] for item in self.engine.status(self.run_id)["human_events"]], [old_event])
        old_session = self.session
        result = self.resume("new-human-session")
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(result["owner_session"], self.session)
        self.assertEqual(result["escalation"]["session_id"], self.session)
        self.assertEqual(result["human_events"], [])
        stored = self.state()
        self.assertEqual(result["escalation"]["boundary"], len(stored["event_ids"]))
        # The old session keeps only a stale pointer; its audit trail stays in the run.
        stale = router.status(self.project, old_session, None, host="claude")
        self.assertEqual((stale["status"], stale["owner_matches"]), ("stale", False))
        self.assertIn(old_event, stored["event_ids"])
        self.assertTrue((self.run / "events" / (old_event + ".json")).is_file())
        with self.assertRaises(DevFlowError):
            self.engine.resolve(self.run_id, old_session, old_event, "continue", "Old owner cannot resolve.")
        with self.assertRaises(DevFlowError):
            self.engine.resolve(self.run_id, self.session, old_event, "continue", "Old event cannot transfer.")
        resume_event = stored["event_ids"][-1]
        self.assertEqual(read_json(self.run / "events" / (resume_event + ".json"))["payload"]["prompt"],
                         f"/devflow:resume {self.run_id}")
        with self.assertRaises(DevFlowError):
            self.engine.resolve(self.run_id, self.session, resume_event, "continue", "Resume is not an answer.")
        # A stale session's question is never recorded: neither the question
        # (PreToolUse) nor its answer reaches the run (no event, no hook context).
        events_before = read_json(self.run / "state.json")["event_ids"]
        self.assertIsNone(self.ask(old_session, tool_use_id="stale-1",
                                   tool_input={"questions": [{"question": "Continue with this exact version?"}]},
                                   tool_response={"answers": {"Continue with this exact version?": "Yes"}}))
        self.assertEqual(read_json(self.run / "state.json")["event_ids"], events_before)
        event = self.answer("New owner confirms VALUE = 1 after seeing the question.")
        self.assertEqual([item["event_id"] for item in self.engine.status(self.run_id)["human_events"]], [event])
        result = self.engine.resolve(self.run_id, self.session, event, "continue", "New-session explicit answer.")
        self.assertEqual(result["status"], "implementing")
        self.assertEqual(result["review_count"], 0)

    def test_human_required_review_pauses_before_reflection(self):
        self.start()
        self.ready()
        self.response_kind = "human_required"
        result = self.review()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(result["review_count"], 1)
        self.assertEqual(result["escalation"]["questions"], ["Which intended VALUE is correct?"])
        with self.assertRaises(DevFlowError):
            self.reflect()
        event = self.answer("VALUE = 2 is required; adjust accordingly.")
        result = self.engine.resolve(self.run_id, self.session, event, "continue", "The user clarified the intended value.")
        self.assertEqual(result["status"], "needs_revision")
        self.assertEqual(self.reflect()["status"], "implementing")
        self.assertEqual(self.ready(2)["status"], "ready_review")
        self.response_kind = "pass"
        self.review()
        packet = self.packets[-1]
        self.assertEqual(len(packet["reflections"]), 1)
        self.assertEqual(len(packet["human_resolutions"]), 1)

    def test_critical_finding_escalates_even_without_model_human_flag(self):
        self.start()
        self.ready()
        self.response_kind = "changes_required"

        self.alter = lambda review: review["findings"][0].update(severity="critical")
        result = self.review()
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(result["escalation"]["detail"]["kind"], "review_decision")

    def test_cancel_is_terminal_without_faking_validation_or_review(self):
        self.start()
        self.escalate()
        event = self.answer("Cancel this implementation.")
        result = self.engine.resolve(self.run_id, self.session, event, "cancel", "The user declined the change.")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["review_count"], 0)
        self.assertIsNone(result["validation"])
        self.assertFalse(result["report"]["all_reviewers_approved"])
        self.assertFinalReportSaved(result)

    def test_the_final_report_lists_only_questions_the_model_prefilled(self):
        self.start()
        self.answer()  # An ordinary question: recorded at PreToolUse without answers.
        prefilled = {"questions": [{"question": "Ship it?"}], "answers": {"Ship it?": "Yes"}}
        self.hook("PreToolUse", None, tool_name="AskUserQuestion", tool_use_id="prefilled-1", tool_input=prefilled)
        observed = [json.loads((self.run / "events" / f"{event_id}.json").read_text(encoding="utf-8"))
                    for event_id in self.state()["event_ids"]]
        events = {event["payload"].get("tool_use_id"): event["event_id"] for event in observed
                  if event["kind"] == "observation"}
        # A subagent's prefilled question is not the interview's.
        self.hook("PreToolUse", None, tool_name="AskUserQuestion", tool_use_id="subagent-1", agent_id="agent-1",
                  tool_input=prefilled)
        self.assertEqual(self.engine.status(self.run_id)["prefilled_questions"], 1)
        result = self.engine.cancel(self.run_id, self.session, "Stop here.")
        self.assertEqual(result["report"]["prefilled_question_events"], [events["prefilled-1"]])
        self.assertNotIn(events["question-1"], result["report"]["prefilled_question_events"])

    def test_cancel_is_saved_even_if_an_event_file_is_damaged(self):
        # Review finding: the final report lists prefilled questions; a damaged
        # event file is reported there instead of blocking the cancellation.
        self.start()
        event_id = self.state()["event_ids"][0]
        (self.run / "events" / f"{event_id}.json").write_text("{}", encoding="utf-8")
        result = self.engine.cancel(self.run_id, self.session, "Stop here.")
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.state()["status"], "cancelled")
        self.assertIsNone(result["report"]["prefilled_question_events"])
        self.assertIn("Invalid human event record", result["report"]["prefilled_question_events_error"])
        self.assertFinalReportSaved(result)
        # Status is display only: it reports the unreadable events instead of failing.
        self.assertEqual(result["human_events"], [])
        self.assertIsNone(result["prefilled_questions"])
        self.assertIn("Invalid human event record", result["events_error"])
        self.assertIsNone(self.engine.status(self.run_id)["prefilled_questions"])


LINE = ("- Binary changes not inspected: {} at the current checkpoint (contents not in the review packet or diff; "
        "no human inspection recorded): {}")


class BinaryChangesTests(EngineFixture):
    def binary(self, name="asset.bin", data=b"\x00binary\xffcontent"):
        (self.project / name).write_bytes(data)
        return digest(data)

    def ask_mode(self):
        self.config["binary_changes"] = "ask"
        self.write_config()

    def asked(self, result):
        """The paths the open binary_changes question names."""
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(result["escalation"]["detail"]["kind"], "binary_changes")
        prefix = "Review these binary changes independently and confirm whether their contents are acceptable: "
        [question] = result["escalation"]["questions"]
        self.assertTrue(question.startswith(prefix))
        return question[len(prefix):].split(", ")

    def inspected(self):
        return sorted((entry["path"], entry["before_sha256"], entry["after_sha256"])
                      for entry in (self.state()["binary_attestation"] or {"inspected": []})["inspected"])

    def inspect(self):
        evidence = self.answer("I inspected the binary files with their native viewers.")
        result = self.engine.resolve(self.run_id, self.session, evidence, "continue", "The user inspected them.")
        self.assertEqual(result["status"], "ready_check")
        return result

    def text_change(self, value):
        self.source.write_text(f"VALUE = {value}\n", encoding="utf-8")
        result = self.checkpoint()
        self.assertEqual(result["status"], "ready_check")
        return result

    def change_state(self, change):
        state = self.state()
        change(state)
        atomic_write_json(self.run / "state.json", state)

    def freeze(self, change):
        """Change the frozen configuration as an older version froze it (state, config.json and its digest agree)."""
        def apply(state):
            change(state["config"])
            data = json_bytes(state["config"])
            (self.run / "config.json").write_bytes(data)
            state["artifacts"]["config.json"] = digest(data)
        self.change_state(apply)

    def test_ask_asks_and_records_each_inspected_change(self):
        self.ask_mode()
        self.start()
        sha = self.binary()
        result = self.checkpoint()
        self.assertEqual(self.asked(result), ["asset.bin"])
        self.assertEqual(result["escalation"]["reason"], "The review packet and diff do not contain binary contents, "
                                                         "and no human inspection of these changes is recorded")
        self.assertEqual(result["escalation"]["detail"]["snapshot_id"], result["candidate"]["snapshot_id"])
        self.assertNotIn("uninspected_binary_changes", result)
        with self.assertRaises(DevFlowError):
            self.engine.check(self.run_id, self.session)
        result = self.inspect()
        self.assertEqual(result["binary_attestation"], {"inspected": [
            {"path": "asset.bin", "before_sha256": None, "after_sha256": sha, "resolution": "resolutions/001.json"}]})
        self.engine.check(self.run_id, self.session)
        self.review()
        packet = self.packets[-1]
        self.assertEqual([x["path"] for x in packet["changes"] if x["binary"]], ["asset.bin"])
        self.assertIn("Binary files", Path(packet["diff_path"]).read_text(encoding="utf-8"))
        self.assertEqual(packet["uninspected_binary_changes"], [])
        self.assertNotIn("binary_attestation", packet)

    def test_ask_asks_only_about_binary_changes_with_no_recorded_inspection(self):
        self.ask_mode()
        kept = self.binary("kept.bin", b"\x00kept")  # in the baseline
        self.start()
        first = self.binary("a.bin", b"\x00first")
        self.assertEqual(self.asked(self.checkpoint()), ["a.bin"])
        self.inspect()
        self.text_change(2)  # the same binary is not asked again
        second_b = self.binary("b.bin", b"\x00b")
        self.assertEqual(self.asked(self.checkpoint()), ["b.bin"])
        self.inspect()
        second = self.binary("a.bin", b"\x00second")
        self.assertEqual(self.asked(self.checkpoint()), ["a.bin"])
        # Only records matching this checkpoint's binary changes stay.
        self.assertEqual(self.inspected(), [("b.bin", None, second_b)])
        self.inspect()
        self.assertEqual(self.inspected(), [("a.bin", None, second), ("b.bin", None, second_b)])
        (self.project / "kept.bin").unlink()  # a deletion is asked too
        self.assertEqual(self.asked(self.checkpoint()), ["kept.bin"])
        self.inspect()
        self.assertIn(("kept.bin", kept, None), self.inspected())
        (self.project / "b.bin").unlink()  # added and removed: no longer a change
        self.text_change(3)
        self.assertEqual(self.inspected(), [("a.bin", None, second), ("kept.bin", kept, None)])
        self.binary("a.bin", b"\x00first")  # back to an earlier content: asked again
        self.assertEqual(self.asked(self.checkpoint()), ["a.bin"])
        self.inspect()
        self.assertEqual(self.inspected(), [("a.bin", None, first), ("kept.bin", kept, None)])
        self.text_change(4)  # everything inspected
        self.engine.check(self.run_id, self.session)
        self.review()
        self.assertEqual(self.packets[-1]["uninspected_binary_changes"], [])

    def test_warn_is_the_default_and_warns_when_the_binary_changes_differ(self):
        self.start()
        self.binary()
        result = self.checkpoint()
        self.assertEqual((result["status"], result["escalation"]), ("ready_check", None))
        warning = result["uninspected_binary_changes"]
        self.assertEqual((warning["count"], warning["paths"]), (1, ["asset.bin"]))
        self.assertTrue(warning["warning"].startswith(
            "Checkpoint 1 has 1 binary changes with no recorded human inspection: `asset.bin`. The review packet and "
            "diff do not contain the files' contents"))
        self.assertIn('binary_changes setting is "warn", so DevFlow does not ask the human', warning["warning"])
        self.assertIsNone(self.state()["binary_attestation"])
        self.assertNotIn("uninspected_binary_changes", self.text_change(2))
        self.binary(data=b"\x00changed")
        self.assertEqual(self.checkpoint()["uninspected_binary_changes"]["paths"], ["asset.bin"])
        self.binary("new.bin", b"\x00new")  # every uninspected change is listed, not only the new one
        self.assertEqual(self.checkpoint()["uninspected_binary_changes"]["paths"], ["asset.bin", "new.bin"])
        (self.project / "asset.bin").unlink()
        (self.project / "new.bin").unlink()
        self.assertNotIn("uninspected_binary_changes", self.text_change(3))

    def test_warn_does_not_warn_when_every_binary_change_has_an_inspection_record(self):
        self.start()
        first, second = self.binary("a.bin", b"\x00a"), self.binary("b.bin", b"\x00b")
        self.checkpoint()
        # As a run answered by an older version left it.
        self.change_state(lambda state: state.update(binary_attestation={"inspected": [
            {"path": "a.bin", "before_sha256": None, "after_sha256": first, "resolution": "resolutions/001.json"},
            {"path": "b.bin", "before_sha256": None, "after_sha256": second, "resolution": "resolutions/001.json"}]}))
        (self.project / "b.bin").unlink()
        self.assertNotIn("uninspected_binary_changes", self.checkpoint())
        self.assertEqual(self.inspected(), [("a.bin", None, first)])

    def test_uninspected_binary_changes_reach_the_packet_and_the_summary(self):
        self.start()
        self.binary()
        self.checkpoint()
        self.engine.check(self.run_id, self.session)
        self.review()
        self.assertEqual(self.packets[-1]["uninspected_binary_changes"], ["asset.bin"])
        self.assertNotIn("binary_attestation", self.packets[-1])
        self.assertEqual(engine_module.summary_source(self.engine.store, self.state())["uninspected_binary_changes"],
                         ["`asset.bin`"])
        result = self.engine.cancel(self.run_id, self.session, "Stop here.")
        line = LINE.format(1, "`asset.bin`")
        self.assertIn(line, result["review_summary_markdown"])
        self.assertIn(line, summary_module.render(result["report"]["review_summary"]))
        self.start()
        self.ready()
        self.assertNotIn("Binary changes not inspected",
                         self.engine.cancel(self.run_id, self.session, "Stop here.")["review_summary_markdown"])

    def test_a_cancelled_ask_run_reports_the_uninspected_changes(self):
        self.ask_mode()
        self.start()
        self.binary()
        self.checkpoint()
        result = self.engine.cancel(self.run_id, self.session, "Stop at the question.")
        self.assertIn(LINE.format(1, "`asset.bin`"), result["review_summary_markdown"])

    def test_a_run_frozen_without_the_setting_asks(self):
        self.start()
        self.freeze(lambda config: config.pop("binary_changes"))  # as 0.14.0 froze it
        self.binary()
        self.assertEqual(self.asked(self.checkpoint()), ["asset.bin"])

    def test_a_0_14_0_attestation_counts_for_its_checkpoint_until_the_next_one_converts_it(self):
        self.start()
        sha = self.binary()
        self.checkpoint()
        self.freeze(lambda config: config.pop("binary_changes"))
        snapshot_id = self.state()["candidate"]["snapshot_id"]
        old = {"snapshot_id": snapshot_id, "resolution": "resolutions/001.json"}
        self.change_state(lambda state: state.update(binary_attestation=old))
        self.engine.check(self.run_id, self.session)
        self.assertEqual(engine_module.summary_source(self.engine.store, self.state())["uninspected_binary_changes"], [])
        self.review()
        self.assertEqual(self.packets[-1]["uninspected_binary_changes"], [])
        self.assertEqual(self.state()["binary_attestation"], old)
        self.text_change(2)
        self.assertEqual(self.state()["binary_attestation"], {"inspected": [
            {"path": "asset.bin", "before_sha256": None, "after_sha256": sha, "resolution": "resolutions/001.json"}]})

    def test_a_0_14_0_attestation_of_another_snapshot_does_not_count(self):
        self.start()
        self.binary()
        self.checkpoint()
        self.freeze(lambda config: config.pop("binary_changes"))
        self.change_state(lambda state: state.update(
            binary_attestation={"snapshot_id": "0" * 64, "resolution": "resolutions/001.json"}))
        self.source.write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(self.asked(self.checkpoint()), ["asset.bin"])

    def test_an_unknown_attestation_shape_is_refused(self):
        self.start()
        entry = {"path": "asset.bin", "before_sha256": None, "after_sha256": "0" * 64, "resolution": "resolutions/001.json"}
        for bad in ({"inspected": "all"}, {"inspected": [{**entry, "resolution": None}]},
                    {"inspected": [{**entry, "path": ["asset.bin"]}]}, {"inspected": [{**entry, "after_sha256": 1}]},
                    {"inspected": [entry, {**entry, "resolution": "resolutions/002.json"}]},
                    {"snapshot_id": "0" * 64, "resolution": None}, {"snapshot_id": None, "resolution": "resolutions/001.json"}):
            with self.subTest(bad=bad):
                self.change_state(lambda state: state.update(binary_attestation=bad))
                with self.assertRaisesRegex(DevFlowError, "Incompatible/corrupt run state: binary_attestation"):
                    self.checkpoint()

    def test_an_answer_keeps_only_the_records_matching_the_checkpoint(self):
        self.ask_mode()
        self.start()
        sha = self.binary()
        self.asked(self.checkpoint())
        stale = {"path": "asset.bin", "before_sha256": None, "after_sha256": "0" * 64, "resolution": "resolutions/000.json"}
        self.change_state(lambda state: state.update(binary_attestation={"inspected": [stale]}))
        self.inspect()
        self.assertEqual(self.inspected(), [("asset.bin", None, sha)])

    def test_the_setting_stays_frozen_when_the_project_settings_change(self):
        self.start()
        self.ask_mode()
        self.binary()
        result = self.checkpoint()
        self.assertEqual(result["status"], "ready_check")
        self.assertIn("uninspected_binary_changes", result)


class RecoveryAndIntegrityTests(EngineFixture):
    def test_mutating_check_failure_can_resume_with_fresh_process_logs(self):
        marker = self.base / "check-ran-once"
        script = ("from pathlib import Path\n"
            f"marker = Path({str(marker)!r})\n"
            "if not marker.exists():\n"
            "    Path('module.py').write_text('VALUE = 2\\n', encoding='utf-8')\n"
            "    marker.write_text('done', encoding='utf-8')\n"
            "print('validated current files')\n")
        self.config["checks"][0]["argv"] = [sys.executable, "-c", script]
        self.write_config()
        self.start()
        first = self.ready()
        self.assertEqual(first["status"], "paused_error")
        self.assertIsNone(first["inflight"])
        self.assertIn("Code changed", first["last_error"])
        self.assertEqual(first["review_count"], 0)
        self.assertEqual(self.resume()["status"], "implementing")
        self.checkpoint("Inspected the one-time generated correction before retrying checks.")
        second = self.engine.check(self.run_id, self.session)
        self.assertEqual(second["status"], "ready_review", second.get("last_error"))
        logs = list((self.run / "check-processes").glob("*/verify.stdout.log"))
        self.assertEqual(len(logs), 2, "Every launched check must retain a distinct diagnostic directory.")

    def test_check_budget_requires_human_authorization_not_automatic_retry(self):
        self.config["checks"][0]["argv"] = [sys.executable, "-c", "from pathlib import Path; raise SystemExit(0 if 'VALUE = 1' in Path('module.py').read_text() else 1)"]
        self.write_config()
        self.start()
        for number in range(1, 4):
            self.checkpoint()
            result = self.engine.check(self.run_id, self.session)
            self.assertEqual(result["check_attempts"], number)
        self.assertEqual(result["status"], "awaiting_human")
        self.assertEqual(result["escalation"]["detail"]["kind"], "check_budget")
        self.reviewer.assert_not_called()
        event = self.answer("I inspected the test failure; correct VALUE and allow another bounded check cycle.")
        resolved = self.engine.resolve(self.run_id, self.session, event, "continue", "The user authorized further check attempts.")
        self.assertEqual(resolved["check_attempts"], 0)
        self.assertEqual(resolved["review_count"], 0)
        self.assertEqual(self.ready()["status"], "ready_review")

    def test_another_session_can_resume_a_finished_run_beside_an_unfinished_one(self):
        # This fixture uses files mode, so both runs share the project workspace.
        first = self.start()
        first_id = first["run_id"]
        self.engine.cancel(first_id, self.session, "Finished this attempt; retain audit records.")
        second = self.start()
        self.assertNotEqual(second["run_id"], first_id)
        other_session = "separate-session"
        # A finished run occupies no workspace, so its resume is not an occupancy conflict.
        self.hook("UserPromptSubmit", other_session, prompt=f"/devflow:resume {first_id}")
        self.assertEqual(read_json(sessions.session_path(self.project, other_session))["run"],
                         {"flow": "implement", "run_id": first_id})
        self.assertEqual(read_json(sessions.session_path(self.project, self.session))["run"],
                         {"flow": "implement", "run_id": second["run_id"]})
        self.assertEqual(self.engine.status(first_id)["owner_session"], other_session)
        self.assertEqual(self.state()["status"], "implementing")
        self.assertEqual(self.state()["owner_session"], self.session)

    def test_unbound_live_run_is_not_orphaned_and_blocks_another_start(self):
        self.start()
        original_id = self.run_id
        # Simulate losing the session's pointer to its run (for example a
        # session record moved away by a human); the run itself remains.
        sessions.session_path(self.project, self.session).unlink()
        identity = "another-start-session"
        # The start prompt is accepted as a pending start; the workspace is checked when the run is created.
        self.hook("UserPromptSubmit", identity, prompt=f'/devflow:implement "{self.plan}"')
        self.assertIsNotNone(read_json(sessions.session_path(self.project, identity))["pending_start"])
        with self.assertRaisesRegex(DevFlowError, f"Another unfinished implement run \\({original_id}\\) uses this workspace"):
            router.runner_start(self.project, identity, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [original_id])
        self.assertEqual(self.state()["status"], "implementing")
        self.assertEqual(self.resume()["owner_session"], self.session)

    def test_terminal_report_is_immutable_across_explicit_resume(self):
        self.start()
        self.ready()
        self.review()
        completed = self.review()
        self.assertFinalReportSaved(completed)
        original_path = self.run / completed["report_path"]
        original_bytes = original_path.read_bytes()
        resumed = self.resume("terminal-report-session")
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["review_count"], 2)
        self.assertFinalReportSaved(resumed)
        # The report is made once, when the run ends; a later resume keeps it.
        self.assertEqual(resumed["report_path"], completed["report_path"])
        self.assertEqual(original_path.read_bytes(), original_bytes)
        self.assertEqual(self.reviewer.call_count, 2)

    def test_terminal_report_tampering_is_detected_when_the_report_is_read(self):
        self.start()
        self.ready()
        self.review()
        completed = self.review()
        path = self.run / completed["report_path"]
        path.write_bytes(path.read_bytes() + b"tampered")
        # Resume only checks its listed preconditions; reading the report verifies it.
        with self.assertRaisesRegex(DevFlowError, "terminal report was modified"):
            self.engine.status(self.run_id)
        self.assertEqual(self.reviewer.call_count, 2)

    def test_only_optional_checks_cannot_satisfy_validation_gate(self):
        self.config["checks"][0]["required"] = False
        self.write_config()
        self.prompt(f'/devflow:implement "{self.plan}"')
        with self.assertRaises(DevFlowError):
            router.runner_start(self.project, self.session, "implement", str(self.plan), host="claude")
        self.assertEqual(self.runs(), [])
        self.reviewer.assert_not_called()

    def test_immutable_artifact_tampering_is_detected_before_further_work(self):
        self.start()
        for relative in ("plan.md", "baseline.json", "config.json", "request.json"):
            path = self.run / relative
            original = path.read_bytes()
            try:
                path.write_bytes(original + b"\nTAMPERED\n")
                with self.subTest(artifact=relative), self.assertRaisesRegex(DevFlowError, "Immutable artifact"):
                    self.checkpoint()
            finally:
                path.write_bytes(original)
        self.assertEqual(self.state()["checkpoint_count"], 0)
        self.reviewer.assert_not_called()

    def test_original_plan_change_or_deletion_cannot_be_silently_adopted(self):
        self.start()
        original = self.plan.read_bytes()
        self.plan.write_text("A different request.\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "Original plan"):
            self.checkpoint()
        self.plan.unlink()
        with self.assertRaisesRegex(DevFlowError, "Original plan"):
            self.checkpoint()
        self.plan.write_bytes(original)
        self.assertEqual(self.checkpoint()["status"], "ready_check")

    def test_a_review_rounds_edit_outside_its_bounds_is_corrupt(self):
        self.start()
        # Below the configured rounds, past the 99-review ceiling, or not a number.
        for rounds in (2, 50, "4", True):
            with self.subTest(rounds=rounds):
                stored = self.state()
                stored["review_rounds"] = rounds
                atomic_write_json(self.run / "state.json", stored)
                with self.assertRaisesRegex(DevFlowError, "never reset"):
                    self.engine.status(self.run_id)
                stored["review_rounds"] = 3
                atomic_write_json(self.run / "state.json", stored)

    def test_state_configuration_drift_cannot_expand_budget(self):
        self.start()
        stored = self.state()
        stored["config"]["review_rounds"] = 50
        atomic_write_json(self.run / "state.json", stored)
        with self.assertRaises(DevFlowError):
            self.checkpoint()
        self.reviewer.assert_not_called()

    def test_more_attempts_than_the_review_limit_is_corrupt_not_reset(self):
        self.start()
        stored = self.state()
        stored["attempts"] = [{} for _ in range(7)]
        atomic_write_json(self.run / "state.json", stored)
        with self.assertRaisesRegex(DevFlowError, "never reset"):
            self.engine.status(self.run_id)
        self.assertEqual(len(read_json(self.run / "state.json")["attempts"]), 7)

    def stopped_commit(self):
        """Stop every save just before ``state.json`` is replaced (its records are already written)."""
        original = runs.atomic_json

        def stop(path, value):
            if Path(path).name == "state.json" and Path(path).parent == self.run:
                raise InjectedStop("stopped before the commit")
            return original(path, value)
        return patch.object(runs, "atomic_json", side_effect=stop)

    def test_a_checkpoint_stopped_before_the_commit_is_simply_run_again(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        with self.stopped_commit(), self.assertRaises(InjectedStop):
            self.checkpoint()
        stopped = self.state()
        self.assertEqual((stopped["status"], stopped["checkpoint_count"]), ("implementing", 0))
        leftovers = sorted(path.name for path in (self.run / "snapshots").iterdir())
        self.assertTrue(leftovers)
        self.assertFalse(any(name.startswith("snapshots/") for name in stopped["artifacts"]))
        # The command is run again; the leftovers are replaced and committed once.
        result = self.checkpoint("Implemented VALUE after the stopped save.")
        self.assertEqual((result["status"], result["checkpoint_count"]), ("ready_check", 1))
        self.assertEqual(sorted(path.name for path in (self.run / "snapshots").iterdir()), leftovers)
        self.assertIn("after the stopped save", (self.run / result["candidate"]["summary"]).read_text(encoding="utf-8"))
        self.engine.store.verify_artifacts(self.state())

    def test_a_changed_committed_record_stops_the_run_and_is_never_rewritten(self):
        self.start()
        plan = self.run / "plan.md"
        plan.write_bytes(b"A different plan.\n")
        with self.assertRaisesRegex(DevFlowError, "Immutable artifact changed or is missing: plan.md"):
            self.checkpoint()
        self.assertEqual(plan.read_bytes(), b"A different plan.\n")
        self.assertEqual(self.state()["checkpoint_count"], 0)

    def test_an_answer_whose_save_stopped_is_never_an_answer(self):
        self.start()
        self.ready()
        self.escalate()
        question = {"questions": [{"question": "Which VALUE should be implemented?"}]}
        self.hook("PreToolUse", tool_name="AskUserQuestion", tool_use_id="stopped", tool_input=question)
        with self.stopped_commit(), self.assertRaises(InjectedStop):
            self.hook("PostToolUse", tool_name="AskUserQuestion", tool_use_id="stopped", tool_input=question,
                      tool_response={"answers": {"Which VALUE should be implemented?": "1"}})
        self.assertEqual(self.engine.status(self.run_id)["human_events"], [])

    def test_a_check_whose_last_save_stopped_waits_for_human_recovery(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.assertEqual(self.checkpoint()["status"], "ready_check")
        original = runs.atomic_json
        saves = []

        def stop_the_last(path, value):
            if Path(path).name == "state.json" and Path(path).parent == self.run:
                saves.append(value["status"])
                if value["status"] != "checking":
                    raise InjectedStop("stopped before the commit")
            return original(path, value)
        with patch.object(runs, "atomic_json", side_effect=stop_the_last), self.assertRaises(InjectedStop):
            self.engine.check(self.run_id, self.session)
        stopped = self.state()
        self.assertEqual((stopped["status"], stopped["inflight"]["kind"]), ("checking", "check"))
        logs = list((self.run / "check-processes").glob("*/verify.stdout.log"))
        self.assertTrue(logs)
        with self.assertRaisesRegex(DevFlowError, "Cannot perform this action in checking"):
            self.engine.check(self.run_id, self.session)
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual((recovered["status"], recovered["inflight"]), ("paused_error", None))
        self.assertIsNone(recovered["validation"])
        self.assertTrue(all(path.exists() for path in logs))

    def test_a_review_whose_last_save_stopped_waits_for_human_recovery(self):
        self.start()
        self.ready()
        original = runs.atomic_json

        def stop_the_last(path, value):
            if Path(path).name == "state.json" and Path(path).parent == self.run and value["status"] != "reviewing":
                raise InjectedStop("stopped before the commit")
            return original(path, value)
        with patch.object(runs, "atomic_json", side_effect=stop_the_last), self.assertRaises(InjectedStop):
            self.review()
        stopped = self.state()
        self.assertEqual((stopped["status"], stopped["inflight"]["kind"]), ("reviewing", "review"))
        with self.assertRaisesRegex(DevFlowError, "Cannot perform this action in reviewing"):
            self.review()
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual((recovered["review_count"], recovered["attempts"][0]["status"]), (1, "failed"))

    def test_stale_lock_requires_human_recovery_and_is_not_auto_deleted(self):
        self.start()
        lock = self.run / "state.lock"
        content = json_bytes({"token": "old-token", "pid": 999999999, "host": "unreachable-host", "created_at": "2000-01-01T00:00:00+00:00"})
        lock.write_bytes(content)
        impatient = Engine(self.project, lock_wait=0.2, host="claude")
        with self.assertRaisesRegex(DevFlowError, "locked"):
            impatient.checkpoint(self.run_id, self.session, self.draft_text("summary.md", "Blocked by a stale lock."))
        self.assertEqual(lock.read_bytes(), content)
        self.assertEqual(self.state()["checkpoint_count"], 0)

    def test_source_edits_are_never_stopped_but_invalidate_stale_results(self):
        # Decision D1: DevFlow does not stop any tool. Changed code is detected
        # by the snapshot hash instead, before and after every check and review.
        self.start()
        for path in (self.source, self.plan, self.run / "state.json", self.draft / "notes.md"):
            self.assertIsNone(self.tool(file_path=str(path)))
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        self.assertIsNone(self.tool(file_path=str(self.source)))
        self.source.write_text("VALUE = 1\n# edited after the checkpoint\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "changed since checkpoint"):
            self.engine.check(self.run_id, self.session)
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.assertEqual(self.engine.check(self.run_id, self.session)["status"], "ready_review")

        def edit_during_review(*args, **kwargs):
            self.assertIsNone(self.tool(file_path=str(self.source)))
            self.source.write_text("VALUE = 2\n", encoding="utf-8")
            return self.respond(*args, **kwargs)

        self.reviewer.side_effect = edit_during_review
        result = self.review()
        self.assertEqual(result["status"], "paused_error")
        self.assertIn("changed since checkpoint", result["last_error"])
        self.assertEqual(result["review_count"], 1)
        self.assertEqual(result["attempts"][-1]["status"], "failed")
        # The reviewer ran to the end: what it did stays on the failed round.
        self.assertEqual([(r["status"], r["tool_calls"]) for r in result["reviews"]],
                         [("failed", ACTIVITY["tool_calls"])])

    def test_event_appended_from_another_thread_during_review_survives(self):
        self.start()
        self.ready()
        recorded = []

        def dispatch(*args, **kwargs):
            recorded.append(in_thread(lambda: self.prompt("A note typed while the reviewer runs.")))
            recorded.append(in_thread(lambda: self.engine.store.append_event(
                self.run_id, {"host": "claude", "session_id": self.session, "hook_event_name": "UserPromptSubmit",
                              "prompt": "A second note."}, "prompt")))
            self.assertEqual(self.state()["status"], "reviewing")
            return self.respond(*args, **kwargs)

        self.reviewer.side_effect = dispatch
        result = self.review()
        self.assertEqual((result["status"], result["review_count"]), ("ready_review", 1))
        self.assertEqual(len(recorded), 2)
        for event_id in recorded:
            self.assertRegex(event_id, EVENT_ID)
            self.assertIn(event_id, self.state()["event_ids"])

    def test_event_appended_from_another_thread_during_check_survives(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        recorded = []

        def during():
            self.assertEqual(self.state()["status"], "checking")
            self.assertEqual(self.state()["inflight"]["kind"], "check")
            self.assertFalse((self.run / "state.lock").exists())
            recorded.append(in_thread(lambda: self.prompt("A note typed while checks run.")))

        with self.run_checks_with(during):
            result = self.engine.check(self.run_id, self.session)
        self.assertEqual(result["status"], "ready_review")
        self.assertIsNone(result["inflight"])
        self.assertRegex(recorded[0], EVENT_ID)
        self.assertIn(recorded[0], self.state()["event_ids"])

    def test_concurrent_reviews_do_not_both_run(self):
        self.start()
        self.ready()
        refusals = []

        def dispatch(*args, **kwargs):
            for action in (lambda other: other.review(self.run_id, self.session),
                           lambda other: other.check(self.run_id, self.session)):
                with self.assertRaisesRegex(DevFlowError, "reviewing") as caught:
                    in_thread(lambda: action(Engine(self.project, host="claude")))
                refusals.append(str(caught.exception))
            return self.respond(*args, **kwargs)

        self.reviewer.side_effect = dispatch
        result = self.review()
        self.assertEqual(len(refusals), 2)
        self.assertEqual(self.reviewer.call_count, 1)
        self.assertEqual(result["review_count"], 1)
        self.assertEqual(sorted(path.name for path in (self.run / "reviews").iterdir()), ["01"])

    def test_concurrent_checks_do_not_both_run(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        refusals = []

        def during():
            with self.assertRaisesRegex(DevFlowError, "checking") as caught:
                in_thread(lambda: Engine(self.project, host="claude").check(self.run_id, self.session))
            refusals.append(str(caught.exception))

        with self.run_checks_with(during):
            result = self.engine.check(self.run_id, self.session)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(result["status"], "ready_review")
        self.assertEqual(result["check_attempts"], 1)
        self.assertEqual(sorted(path.name for path in (self.run / "check-processes").iterdir()), ["001"])

    def test_recover_at_the_review_limit_leads_to_the_question(self):
        self.start()
        self.ready()
        self.fail_until_last()
        self.reviewer.side_effect = KeyboardInterrupt("simulated caller interruption")
        with self.assertRaises(KeyboardInterrupt):
            self.review()
        self.assertEqual((self.state()["status"], len(self.state()["attempts"])), ("reviewing", 6))
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertIsNone(recovered["inflight"])
        self.assertEqual(recovered["review_count"], 6)
        self.assertEqual(recovered["attempts"][-1]["status"], "failed")
        self.assertEqual(self.resume()["status"], "ready_review")
        self.assertEqual(self.review()["status"], "awaiting_human")
        stopped = self.at_limit("stop")
        self.assertFalse(stopped["report"]["all_reviewers_approved"])
        self.assertFinalReportSaved(stopped)

    def test_recover_during_check_gives_paused_error_and_resumes_to_implementing(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()

        def interrupted():
            raise KeyboardInterrupt("simulated caller interruption")

        with self.run_checks_with(interrupted), self.assertRaises(KeyboardInterrupt):
            self.engine.check(self.run_id, self.session)
        self.assertEqual(self.state()["status"], "checking")
        self.assertNotAccepted(f"/devflow:resume {self.run_id}", "may still be running")
        with self.assertRaisesRegex(DevFlowError, "child processes"):
            self.engine.cancel(self.run_id, self.session, "Cannot cancel while a check may run.")
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertEqual(recovered["resume_status"], "implementing")
        self.assertIsNone(recovered["inflight"])
        self.assertEqual(recovered["check_attempts"], 1)
        self.assertEqual(recovered["review_count"], 0)
        self.assertEqual(self.resume()["status"], "implementing")

    def test_an_interrupted_check_keeps_the_interrupt_when_cleanup_failed(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()

        def interrupted(*args, **kwargs):
            raise ProcessCleanupError(
                "A child process did not terminate; stop it manually before continuing") \
                from KeyboardInterrupt("simulated caller interruption")

        # The wrapped interrupt is re-raised as itself: the run stays in checking
        # for human recovery instead of recording an ordinary check error.
        with patch.object(checks_module, "run_bounded", side_effect=interrupted), \
                self.assertRaises(KeyboardInterrupt):
            self.engine.check(self.run_id, self.session)
        self.assertEqual(self.state()["status"], "checking")
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertEqual(recovered["resume_status"], "implementing")

    def test_an_interrupt_wrapped_by_post_check_cleanup_stays_in_checking(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()

        wrapped = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; "
            "stop them manually before continuing")
        wrapped.__cause__ = KeyboardInterrupt("simulated caller interruption")

        # The pre-check workspace read passes; the post-check verification (which
        # also reaches run_bounded through Git) fails cleanup around an interrupt.
        # The interrupt itself propagates: the reservation stays for recovery.
        with patch.object(self.engine, "_current",
                          side_effect=[self.engine._current(self.state()), wrapped]) as current:
            with self.assertRaises(KeyboardInterrupt):
                self.engine.check(self.run_id, self.session)
        self.assertEqual(current.call_count, 2)
        self.assertEqual(self.state()["status"], "checking")
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertEqual(recovered["resume_status"], "implementing")

    def assertLate(self, kind, number, *, error):
        late = sorted((self.run / "late").glob(f"{kind}-{number:03}-*.json"))
        self.assertEqual(len(late), 1, late)
        value = read_json(late[0])
        self.assertEqual(value["reservation"]["kind"], kind)
        self.assertEqual(value["reservation"]["number"], number)
        if error:
            self.assertIsNone(value["result"])
            self.assertTrue(value["error"])
        else:
            self.assertIsNotNone(value["result"])
            self.assertIsNone(value["error"])
        return value

    def test_stale_review_result_after_recover_or_cancel_goes_to_late(self):
        self.start()
        self.ready()
        frozen = {}

        def recover_meanwhile(*args, **kwargs):
            # A human wrongly recovers while the reviewer is still running.
            in_thread(lambda: Engine(self.project, host="claude").recover(self.run_id, confirmed=True))
            frozen["state"] = (self.run / "state.json").read_bytes()
            return self.respond(*args, **kwargs)

        self.reviewer.side_effect = recover_meanwhile
        with self.assertRaisesRegex(DevFlowError, "stale review"):
            self.review()
        self.assertEqual((self.run / "state.json").read_bytes(), frozen["state"])
        self.assertEqual(self.state()["status"], "paused_error")
        self.assertFalse((self.run / "reviews" / "01" / "review.json").exists())
        self.assertEqual(self.assertLate("review", 1, error=False)["result"]["review"]["verdict"], "pass")

        self.resume()

        def recover_and_cancel_meanwhile(*args, **kwargs):
            in_thread(lambda: Engine(self.project, host="claude").recover(self.run_id, confirmed=True))
            in_thread(lambda: Engine(self.project, host="claude").cancel(self.run_id, self.session, "Stop this run."))
            frozen["state"] = (self.run / "state.json").read_bytes()
            raise DevFlowError("Reviewer failed after the run was cancelled")

        self.reviewer.side_effect = recover_and_cancel_meanwhile
        with self.assertRaisesRegex(DevFlowError, "stale review"):
            self.review()
        self.assertEqual((self.run / "state.json").read_bytes(), frozen["state"])
        self.assertEqual(self.state()["status"], "cancelled")
        self.assertIn("Reviewer failed", self.assertLate("review", 2, error=True)["error"])

    def test_stale_check_result_after_recover_or_cancel_goes_to_late(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        frozen = {}

        def recover_and_cancel_meanwhile():
            in_thread(lambda: Engine(self.project, host="claude").recover(self.run_id, confirmed=True))
            in_thread(lambda: Engine(self.project, host="claude").cancel(self.run_id, self.session, "Stop this run."))
            frozen["state"] = (self.run / "state.json").read_bytes()

        with self.run_checks_with(recover_and_cancel_meanwhile):
            with self.assertRaisesRegex(DevFlowError, "stale check"):
                self.engine.check(self.run_id, self.session)
        self.assertEqual((self.run / "state.json").read_bytes(), frozen["state"])
        self.assertEqual(self.state()["status"], "cancelled")
        self.assertEqual(self.state()["check_history"], [])
        self.assertEqual(self.assertLate("check", 1, error=False)["result"]["status"], "passed")

    def test_stale_failed_check_after_recover_goes_to_late(self):
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        frozen = {}

        def recover_then_fail():
            in_thread(lambda: Engine(self.project, host="claude").recover(self.run_id, confirmed=True))
            frozen["state"] = (self.run / "state.json").read_bytes()
            raise DevFlowError("Check process could not be launched")

        with self.run_checks_with(recover_then_fail):
            with self.assertRaisesRegex(DevFlowError, "stale check"):
                self.engine.check(self.run_id, self.session)
        self.assertEqual((self.run / "state.json").read_bytes(), frozen["state"])
        self.assertEqual(self.state()["status"], "paused_error")
        self.assertIn("could not be launched", self.assertLate("check", 1, error=True)["error"])


@unittest.skipUnless(shutil.which("git"), "Native git is unavailable")
class DirtyGitProjectTests(EngineFixture):
    def git(self, *args):
        environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        environment.pop("GIT_DIR", None)
        environment.pop("GIT_WORK_TREE", None)
        return subprocess.run([shutil.which("git"), *args], cwd=self.project, env=environment,
                              capture_output=True, check=True, text=True, timeout=15).stdout

    def initialize_git(self):
        self.config["snapshot"]["mode"] = "git"
        self.write_config()
        self.git("init", "--quiet")
        self.git("add", "module.py", "devflow.config.json")
        self.git("-c", "user.name=DevFlow offline tests", "-c", "user.email=tests@example.invalid", "commit", "--quiet", "-m", "Fixture baseline")
        self.source.write_text("VALUE = 41  # Existing user edit\n", encoding="utf-8")
        (self.project / "user-notes.txt").write_text("Do not discard my work.\n", encoding="utf-8")

    def test_existing_dirty_tree_is_retained_and_reported_without_a_question(self):
        self.initialize_git()
        previous_head = self.git("rev-parse", "HEAD").strip()
        original = self.source.read_bytes()
        result = self.start()
        self.assertEqual(result["status"], "implementing")
        self.assertEqual((result["escalation"], result["escalations"]), (None, []))
        changes = result["existing_changes"]
        self.assertIn("module.py", changes["paths"])
        self.assertIn("user-notes.txt", changes["paths"])
        self.assertEqual(changes["count"], len(changes["paths"]))
        self.assertIn(f"The workspace had {changes['count']} uncommitted changes touching the snapshot scope at "
                      "start: ", changes["warning"])
        self.assertIn("`module.py`", changes["warning"])
        self.assertIn("DevFlow never discards or commits them.", changes["warning"])
        baseline = read_json(self.run / "baseline.json")
        self.assertTrue(baseline["git"]["dirty"])
        # The edit made before the run is kept once, as a copy; the record holds no contents.
        copy = baseline["files"]["module.py"]["source"]["copy"]
        self.assertEqual(copy, "baseline/" + digest(original))
        self.assertEqual((self.run / copy).read_bytes(), original)
        self.assertNotIn(original.decode("utf-8").strip(), (self.run / "baseline.json").read_text(encoding="utf-8"))
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual((self.project / "user-notes.txt").read_text(encoding="utf-8"), "Do not discard my work.\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), previous_head)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_a_files_mode_start_reports_no_existing_changes(self):
        self.assertEqual(self.config["snapshot"]["mode"], "files")
        result = self.start()
        self.assertEqual(result["status"], "implementing")
        self.assertNotIn("existing_changes", result)

    def test_an_old_run_waiting_on_the_dirty_worktree_question_still_resolves(self):
        """A run as 0.13.0's build_start left it at its dirty_worktree question (plan test 6)."""
        self.initialize_git()
        workflow = WORKFLOWS["implement"]
        original = workflow.build_start

        def build_start_0_13_0(*args, **kwargs):
            fields, artifacts = original(*args, **kwargs)
            config = dict(fields["config"], allow_dirty=False)
            escalation = {"id": "E001", "reason": "Existing changes require explicit acknowledgement",
                          "questions": ["The worktree has existing changes. Preserve them and continue from "
                                        "this captured baseline?"],
                          "return_status": "implementing",
                          "detail": {"kind": "dirty_worktree", "snapshot_id": None, "review_number": 0}}
            artifacts.update({"config.json": json_bytes(config), "escalations/001.json": json_bytes(
                {**escalation, "boundary": 1, "created_at": "2026-11-27T00:00:00+00:00"})})
            fields.update(config=config, status="awaiting_human", escalation=escalation,
                          escalations=["escalations/001.json"])
            return fields, artifacts

        with patch.object(workflow, "build_start", side_effect=build_start_0_13_0):
            result = self.start()
        self.assertEqual((result["status"], result["escalation"]["detail"]["kind"]),
                         ("awaiting_human", "dirty_worktree"))
        self.assertFalse(self.engine.status(self.run_id)["config"]["allow_dirty"])
        event = self.answer("Preserve the existing edits and use them as the implementation baseline.")
        self.assertEqual([item["event_id"] for item in self.engine.status(self.run_id)["human_events"]], [event])
        result = self.engine.resolve(self.run_id, self.session, event, "continue",
                                     "The user acknowledged the dirty baseline.")
        self.assertEqual(result["status"], "implementing")

    def clean_git(self, **files):
        """A clean committed repository holding module.py and ``files``."""
        self.config["snapshot"]["mode"] = "git"
        self.write_config()
        for name, text in files.items():
            (self.project / name).write_text(text, encoding="utf-8")
        self.git("init", "--quiet")
        self.git("add", "--all")
        self.git("-c", "user.name=DevFlow offline tests", "-c", "user.email=tests@example.invalid", "commit", "--quiet", "-m", "Fixture baseline")

    def test_deleting_a_committed_binary_is_asked_about_in_ask_mode(self):
        data = b"\x00committed binary"
        (self.project / "asset.bin").write_bytes(data)
        self.config["binary_changes"] = "ask"
        self.clean_git()
        self.start()
        (self.project / "asset.bin").unlink()
        result = self.checkpoint()
        self.assertEqual((result["status"], result["escalation"]["detail"]["kind"]), ("awaiting_human", "binary_changes"))
        self.assertTrue(result["escalation"]["questions"][0].endswith(": asset.bin"))
        evidence = self.answer("I checked that removing the binary is intended.")
        self.engine.resolve(self.run_id, self.session, evidence, "continue", "The user confirmed the deletion.")
        self.assertEqual(self.state()["binary_attestation"], {"inspected": [
            {"path": "asset.bin", "before_sha256": digest(data), "after_sha256": None,
             "resolution": "resolutions/001.json"}]})

    def test_no_record_holds_the_contents_of_an_unchanged_file(self):
        sentinel = "UNCHANGED-FILE-CONTENTS-5d2c41"
        self.clean_git(**{"stable.py": f"# {sentinel}\n"})
        self.start()
        self.ready()
        self.review()
        self.assertEqual(sorted(path.name for path in (self.run / "reviews" / "01").iterdir()), ["packet.json", "review.json"])
        self.assertFalse((self.run / "baseline").exists())  # Git holds every start-time byte.
        for path in self.run.rglob("*"):
            if path.is_file():
                with self.subTest(path=path.relative_to(self.run)):
                    self.assertNotIn(sentinel.encode(), path.read_bytes())

    def test_a_large_diff_is_written_once(self):
        self.clean_git()
        self.start()
        self.source.write_text("".join(f"VALUE_{index} = {index}\n" for index in range(300_000)), encoding="utf-8")
        result = self.checkpoint()
        diff = self.run / result["candidate"]["diff"]
        self.assertEqual(result["candidate"]["diff"], "snapshots/001.diff")
        self.assertGreater(diff.stat().st_size, 3_000_000)
        large = [path.relative_to(self.run).as_posix() for path in self.run.rglob("*")
                 if path.is_file() and path.stat().st_size > 1_000_000]
        self.assertEqual(large, ["snapshots/001.diff"])

    def test_an_interrupt_wrapped_by_post_check_git_cleanup_stays_in_checking(self):
        self.clean_git()
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        wrapped = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; "
            "stop them manually before continuing")
        wrapped.__cause__ = KeyboardInterrupt("simulated caller interruption")
        # The post-check workspace verification's rev-parse fails cleanup around
        # an interrupt; the workspace wrapper lets the interrupt out and the
        # reservation stays for recovery.
        patcher = patch("devflow_core.implement.workspace.run_git", side_effect=wrapped)
        try:
            with self.run_checks_with(patcher.start), self.assertRaises(KeyboardInterrupt):
                self.engine.check(self.run_id, self.session)
        finally:
            patcher.stop()
        self.assertEqual(self.state()["status"], "checking")
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertEqual(recovered["resume_status"], "implementing")

    def test_an_ordinary_git_cleanup_failure_in_post_check_is_recorded(self):
        self.clean_git()
        self.start()
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.checkpoint()
        wrapped = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; "
            "stop them manually before continuing")
        wrapped.__cause__ = RuntimeError("reader start failed")
        # An ordinary cleanup cause stays wrapped and is recorded as a
        # verification failure: paused, never left dispatched.
        patcher = patch("devflow_core.implement.workspace.run_git", side_effect=wrapped)
        try:
            with self.run_checks_with(patcher.start):
                failed = self.engine.check(self.run_id, self.session)
        finally:
            patcher.stop()
        self.assertEqual(failed["status"], "paused_error")
        self.assertIn("no longer valid", failed["last_error"])
        self.assertIn("kept its output pipes open", failed["last_error"])
        self.assertIsNone(failed["inflight"])

    def test_an_interrupt_wrapped_by_post_review_git_cleanup_stays_in_reviewing(self):
        self.clean_git()
        self.start()
        self.ready()
        wrapped = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; "
            "stop them manually before continuing")
        wrapped.__cause__ = KeyboardInterrupt("simulated caller interruption")
        patcher = patch("devflow_core.implement.workspace.run_git", side_effect=wrapped)
        started = []

        def reviewer(prepared, validate):
            patcher.start()  # fails the post-review workspace verification
            started.append(1)
            return self.respond(prepared, validate)

        self.reviewer.side_effect = reviewer
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.review()
        finally:
            if started:
                patcher.stop()
        self.assertEqual(self.state()["status"], "reviewing")
        recovered = self.engine.recover(self.run_id, confirmed=True)
        self.assertEqual(recovered["status"], "paused_error")
        self.assertEqual(recovered["attempts"][0]["status"], "failed")

    def test_an_ordinary_git_cleanup_failure_in_post_review_is_recorded(self):
        from devflow_core.implement import snapshot as snapshot_module
        self.clean_git()
        self.start()
        self.ready()
        wrapped = ProcessCleanupError(
            "A child process's descendants kept its output pipes open; "
            "stop them manually before continuing")
        wrapped.__cause__ = RuntimeError("reader start failed")
        real_git = snapshot_module.run_git

        def flaky_git(root, *args, **kwargs):
            if "ls-files" in args:
                raise wrapped
            return real_git(root, *args, **kwargs)

        patcher = patch("devflow_core.implement.snapshot.run_git", side_effect=flaky_git)
        started = []

        def reviewer(prepared, validate):
            patcher.start()  # fails the post-review snapshot's ls-files
            started.append(1)
            return self.respond(prepared, validate)

        self.reviewer.side_effect = reviewer
        try:
            failed = self.review()
        finally:
            if started:
                patcher.stop()
        # An ordinary cleanup cause stays wrapped: the verification failure is
        # recorded and the run pauses instead of staying dispatched.
        self.assertEqual(failed["status"], "paused_error")
        self.assertEqual(failed["attempts"][0]["status"], "failed")
        self.assertIn("kept its output pipes open", failed["attempts"][0]["error"])
        self.assertIn("kept its output pipes open", failed["last_error"])


class SummaryAndAcceptanceTests(EngineFixture):
    """0.7.0: the review summary, accepting at the review limit, and the terminal report."""

    def at_the_limit(self):
        self.config["review_rounds"] = 1
        self.write_config()
        self.start()
        self.ready()
        self.review()  # codex approves checkpoint 1
        self.response_kind = "changes_required"
        self.review()  # opencode finds F1 in checkpoint 1
        self.reflect()
        self.ready(2)
        asked = self.review()
        self.assertEqual(asked["escalation"]["detail"]["kind"], "review_budget")
        return asked

    def accept(self):
        evidence = self.answer("Accept and finish.")
        return self.engine.resolve(self.run_id, self.session, evidence, "accept", "The user accepted this version.")

    def with_output(self, lines, error=None):
        """The reviewer CLI printed ``lines``; ``error`` fails the attempt after that."""
        def reviewer(prepared, validate):
            work_dir = prepared.work_dir
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            (Path(work_dir) / "invocation.json").write_text(json.dumps({"cli_version": "codex-cli 9.9.9"}), encoding="utf-8")
            (Path(work_dir) / "stdout.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
            if error is not None:
                raise error
            return self.respond(prepared, validate)
        self.reviewer.side_effect = reviewer

    def test_accepting_ends_as_accepted_with_the_verified_checkpoint(self):
        asked = self.at_the_limit()
        self.assertEqual(asked["review_summary"]["status"], "awaiting_human")
        self.assertIn("- Status: awaiting_human (review limit question)", asked["review_summary_markdown"])
        self.assertEqual(asked["review_summary"]["approval"]["current_version"]["label"], "checkpoint 2")
        accepted = self.accept()
        self.assertEqual((accepted["status"], accepted["review_rounds"], accepted["rounds_end"]["reason"]),
                         ("accepted", 1, "accepted"))
        self.assertFinalReportSaved(accepted)
        report = accepted["report"]
        candidate = accepted["candidate"]["snapshot_id"]
        resolution = read_json(self.run / accepted["resolutions"][-1])
        self.assertEqual((resolution["decision"], resolution["snapshot_id"]), ("accept", candidate))
        self.assertEqual(report["human_acceptance"], {
            "event_ids": [resolution["human_event"]["event_id"]], "answer": resolution["human_event"]["answer_text"],
            "version": candidate, "accepted_at": resolution["created_at"], "record": accepted["resolutions"][-1]})
        self.assertEqual(report["warning"], "Accepted by the human at the review limit without approval from every reviewer.")
        self.assertFalse(report["all_reviewers_approved"])
        self.assertFalse(report["final_snapshot_reviewed"])
        summary = report["review_summary"]
        self.assertEqual(summary["approval"]["latest_version_reviewed"], report["final_snapshot_reviewed"])
        self.assertEqual(summary["reviews"][1]["fix"]["file_changes"], [{"path": "module.py", "change": "modified"}])
        self.assertEqual(summary["reviews"][1]["findings"][0]["location"], "module.py:1-1")
        # After the end, status rebuilds the same summary from the report's capture.
        self.assertEqual(accepted["review_summary"], summary)
        self.assertIn("- Status: accepted — accepted by the human", accepted["review_summary_markdown"])
        self.assertNotIn("review_summary_markdown", report)

    def test_accepting_needs_the_checkpoint_in_the_workspace_and_its_validation(self):
        self.at_the_limit()
        self.source.write_text("VALUE = 99\n", encoding="utf-8")
        with self.assertRaisesRegex(DevFlowError, "Cannot accept: Code changed since checkpoint.*Restore the workspace"):
            self.accept()
        self.assertEqual(self.state()["status"], "awaiting_human")
        self.source.write_text("VALUE = 2\n", encoding="utf-8")
        with self.engine._lock(self.run_id):
            state = self.engine._state(self.run_id)
            state["validation"] = None
            with self.assertRaisesRegex(DevFlowError, "no passing checks or human validation"):
                self.engine._accept_current(state)
        self.assertEqual(self.accept()["status"], "accepted")

    def test_cancel_never_changes_an_ended_run(self):
        self.at_the_limit()
        accepted = self.accept()
        cancelled = self.engine.cancel(self.run_id, self.session, "Too late.")
        self.assertEqual((cancelled["status"], cancelled["state_revision"], cancelled["report_path"]),
                         ("accepted", accepted["state_revision"], accepted["report_path"]))

    def test_a_completed_report_summarizes_the_review_saved_with_it(self):
        self.start()
        self.ready()
        self.review()
        completed = self.review()
        self.assertEqual(completed["status"], "completed")
        summary = completed["report"]["review_summary"]
        self.assertEqual([entry["verdict"] for entry in summary["reviews"]], ["pass", "pass"])
        self.assertTrue(summary["approval"]["all_reviewers_approved"])
        self.assertIsNone(completed["report"]["warning"])

    def test_the_terminal_summary_follows_the_reports_workspace_capture(self):
        self.start()
        self.ready()
        self.review()
        self.source.write_text("VALUE = 5\n", encoding="utf-8")  # changed after the review, never reviewed
        cancelled = self.engine.cancel(self.run_id, self.session, "Stopping.")
        report = cancelled["report"]
        self.assertFalse(report["final_snapshot_reviewed"])
        current = report["review_summary"]["approval"]["current_version"]
        self.assertEqual(current, {"id": report["workspace_snapshot_id_at_report"],
                                   "label": "workspace at report (not a checkpoint)"})
        self.assertFalse(report["review_summary"]["approval"]["latest_version_reviewed"])
        # Status never captures the workspace again.
        with patch("devflow_core.implement.engine.snapshot.capture", side_effect=AssertionError("captured")):
            self.assertEqual(self.engine.status(self.run_id)["review_summary"], report["review_summary"])

    def test_a_failed_capture_is_unknown_in_the_summary(self):
        self.start()
        self.ready()
        with patch("devflow_core.implement.engine.snapshot.capture", side_effect=DevFlowError("unreadable")):
            cancelled = self.engine.cancel(self.run_id, self.session, "Stopping.")
        summary = cancelled["report"]["review_summary"]
        self.assertEqual(summary["approval"]["current_version"], {"id": None, "label": "unknown (workspace capture failed)"})
        self.assertFalse(summary["approval"]["latest_version_reviewed"])
        self.assertEqual(cancelled["review_summary"], summary)

    def test_an_oversized_report_still_ends_the_run_and_status_shows_the_summary(self):
        from devflow_core.common import summary as summary_module
        from devflow_core.implement import workflow as workflow_module
        real = workflow_module.check_json_size
        def refuse_reports(name, data):
            if name.startswith("reports/"):
                raise DevFlowError("over the limit")
            return real(name, data)
        for ending in ("accept", "stop", "cancel"):
            with self.subTest(ending=ending):
                self.setUp()
                self.at_the_limit()
                with patch.object(workflow_module, "check_json_size", side_effect=refuse_reports):
                    if ending == "accept":
                        ended = self.accept()
                    elif ending == "stop":
                        ended = self.at_limit("stop")
                    else:
                        ended = self.engine.cancel(self.run_id, self.session, "Stopping.")
                self.assertEqual(ended["status"], {"accept": "accepted", "stop": "exhausted", "cancel": "cancelled"}[ending])
                report = ended["report"]
                self.assertEqual((report["review_summary"], report["review_summary_error"]),
                                 (None, summary_module.TOO_LARGE))
                if ending == "accept":
                    self.assertEqual(report["human_acceptance"]["version"], ended["candidate"]["snapshot_id"])
                self.assertIsNotNone(ended["review_summary"])
                self.assertIn("DevFlow review summary", ended["review_summary_markdown"])

    def test_a_summary_that_cannot_be_built_never_blocks_the_end(self):
        self.start()
        self.ready()
        with patch("devflow_core.implement.engine.summary_source", side_effect=DevFlowError("damaged record")):
            cancelled = self.engine.cancel(self.run_id, self.session, "Stopping.")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNone(cancelled["report"]["review_summary"])
        self.assertIn("damaged record", cancelled["report"]["review_summary_error"])

    def test_attempts_keep_their_checkpoint_and_tokens_whatever_the_outcome(self):
        self.start()
        self.ready()
        usage = {"type": "turn.completed", "usage": {"input_tokens": 11}}
        self.with_output([usage])
        self.review()
        first = self.state()["attempts"][0]
        self.assertEqual((first["snapshot_path"], first["tokens"]), ("snapshots/001.json", {"input_tokens": 11}))
        step = {"type": "step_finish", "part": {"tokens": {"input": 4}}}
        self.with_output([step], error=DevFlowError("invalid answer"))
        self.review()
        second = self.state()["attempts"][1]
        self.assertEqual((second["status"], second["tokens"]), ("failed", {"input": 4}))
        summary = self.engine.cancel(self.run_id, self.session, "Stopping.")["report"]["review_summary"]
        self.assertEqual([entry["cli_version"] for entry in summary["reviews"]], ["codex-cli 9.9.9", "codex-cli 9.9.9"])
        self.assertEqual(summary["reviews"][1]["error"], "invalid answer")

    def test_a_recovered_attempt_keeps_its_tokens(self):
        self.start()
        self.ready()
        self.with_output([{"type": "turn.completed", "usage": {"input_tokens": 3}}], error=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.review()
        recovered = self.engine.recover(self.run_id, confirmed=True)
        attempt = recovered["attempts"][0]
        self.assertEqual((attempt["status"], attempt["tokens"]), ("failed", {"input_tokens": 3}))

    def test_cancelling_with_deeply_nested_process_records_still_ends_the_run(self):
        self.start()
        self.ready()
        deep = "[" * 100000 + "]" * 100000
        def reviewer(prepared, validate):
            work_dir = prepared.work_dir
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            (Path(work_dir) / "invocation.json").write_text(deep, encoding="utf-8")
            (Path(work_dir) / "stdout.jsonl").write_text(deep + "\n", encoding="utf-8")
            return self.respond(prepared, validate)
        self.reviewer.side_effect = reviewer
        reviewed = self.review()
        self.assertIsNone(reviewed["attempts"][0]["tokens"])
        cancelled = self.engine.cancel(self.run_id, self.session, "Stopping.")
        self.assertEqual(cancelled["status"], "cancelled")
        entry = cancelled["report"]["review_summary"]["reviews"][0]
        self.assertEqual((entry["cli_version"], entry["cli_version_source"]),
                         (None, "review-processes/01/invocation.json"))

    def test_cancelling_with_metadata_a_record_cannot_hold_still_ends_the_run(self):
        self.start()
        self.ready()
        def reviewer(prepared, validate):
            work_dir = prepared.work_dir
            Path(work_dir).mkdir(parents=True, exist_ok=True)
            (Path(work_dir) / "invocation.json").write_text(json.dumps({"cli_version": "codex \ud800"}), encoding="utf-8")
            (Path(work_dir) / "stdout.jsonl").write_text(json.dumps(
                {"type": "turn.completed", "usage": {"\ud800": 1}}) + "\n", encoding="utf-8")
            return self.respond(prepared, validate)
        self.reviewer.side_effect = reviewer
        self.assertIsNone(self.review()["attempts"][0]["tokens"])
        cancelled = self.engine.cancel(self.run_id, self.session, "Stopping.")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIsNone(cancelled["report"]["review_summary"]["reviews"][0]["cli_version"])

    # -- 0.7.2: the short summary's tool calls and question records ----------------------------
    def test_the_limit_question_records_the_number_of_reviews(self):
        asked = self.at_the_limit()
        self.assertEqual(asked["escalation"]["detail"]["review_number"], 2)
        self.assertEqual([entry["tool_call_count"] for entry in asked["review_summary"]["reviews"]],
                         [ACTIVITY["tool_call_count"]] * 2)
        self.assertIn("| 2 | opencode | checkpoint 1 | changes_required | high 1; accept 1 | 2 |",
                      asked["review_summary_markdown"])
        accepted = self.accept()
        summary = accepted["report"]["review_summary"]
        self.assertEqual([(item["review_number"], item["question_kind"], item["decision"])
                          for item in summary["human_decisions"]], [(2, "review_budget", "accept")])
        self.assertRegex(accepted["review_summary_markdown"],
                         r"- Human decisions:\n  - After 2 reviews, review_budget: accept \(.+\)\n$")

    def test_a_reviewer_that_did_not_run_to_the_end_has_no_tool_calls(self):
        self.start()
        self.ready()
        self.with_output([], error=ReviewerError("timed out"))
        self.review()
        ended = self.engine.cancel(self.run_id, self.session, "Stop here.")
        self.assertEqual([entry["tool_call_count"] for entry in ended["report"]["review_summary"]["reviews"]], [None])
        self.assertIn("| 1 | codex | checkpoint 1 | failed | — | unknown |", ended["review_summary_markdown"])

    def test_a_question_recorded_before_0_7_2_has_no_number(self):
        records = {"escalations/001.json": {"id": "E001", "questions": ["Continue?"],
                                            "detail": {"kind": "review_decision", "snapshot_id": None}},
                   "resolutions/001.json": {"escalation_id": "E001", "decision": "continue", "interpretation": "Go on.",
                                            "human_event": {"event_id": "e1", "answer_text": "Yes."},
                                            "created_at": "2026-11-05T00:00:00+00:00"}}
        decisions, acceptance = engine_module.human_decisions(
            {"escalations": ["escalations/001.json"], "resolutions": ["resolutions/001.json"]}, records.__getitem__)
        self.assertEqual((decisions[0]["review_number"], decisions[0]["question_kind"], decisions[0]["questions"],
                          acceptance), (None, "review_decision", ["Continue?"], None))


class UnwritableReviewerTextTests(EngineFixture):
    """0.7.1: reviewer output holding text a record cannot hold never stops a save."""

    def test_reviewer_text_a_record_cannot_hold_never_stops_a_save(self):
        self.start()
        self.ready()
        for number, kind in enumerate(UNWRITABLE, start=1):
            with self.subTest(kind=kind):
                self.reviewer.side_effect = lambda *args, kind=kind, **kwargs: raise_unwritable(kind)
                failed = self.review()
                self.assertEqual(failed["attempts"][number - 1]["error"], UNWRITABLE[kind])
                json.dumps(self.engine.status(self.run_id), ensure_ascii=False).encode("utf-8")  # runner output
                if number <= 2:
                    # Each reviewer's first failure moves on to the next reviewer.
                    self.assertEqual(failed["status"], "ready_review")
                    self.assertEqual(failed["last_error"], UNWRITABLE[kind])
                else:
                    # The same reviewer's second consecutive failure pauses.
                    self.assertEqual(failed["status"], "paused_error")
                    self.assertIn("failed in reviews", failed["last_error"])
                    self.assertTrue(failed["last_error"].endswith(f"Reviewer error: {UNWRITABLE[kind]}"))
                    self.resume()
        # A successful review whose activity names cannot be held counts them as unnamed.
        def with_unwritable_names(prepared, validate):
            return {**self.respond(prepared, validate), "activity": unwritable_activity()}
        self.reviewer.side_effect = with_unwritable_names
        reviewed = self.review()
        self.assertEqual(reviewed["attempts"][4]["activity"]["tool_calls"], {"(unnamed)": 1})
        # A late failure (after recovery) is kept with its text escaped.
        def recovered_then_failed(*args, **kwargs):
            self.engine.recover(self.run_id, confirmed=True)
            raise_unwritable("opencode error")
        self.reviewer.side_effect = recovered_then_failed
        with self.assertRaisesRegex(DevFlowError, "stale review"):
            self.review()
        late = list((self.run / "late").glob("review-006-*.json"))
        self.assertEqual(len(late), 1)
        self.assertEqual(read_json(late[0])["error"], UNWRITABLE["opencode error"])
        cancelled = self.engine.cancel(self.run_id, self.session, "Stopping.")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFinalReportSaved(cancelled)
        json.dumps(self.engine.status(self.run_id), ensure_ascii=False).encode("utf-8")


if __name__ == "__main__":
    unittest.main()
