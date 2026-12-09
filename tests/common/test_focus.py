"""Review focuses: settings, where each document comes from, doctor, and freezing at start."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from devflow_core.common import focus
from devflow_core.common.errors import DevFlowError
from devflow_core.common.settings import read_project_settings
from devflow_core.common.storage import atomic_json, read_json
from devflow_core.workflows import WORKFLOWS
from tests.plan.test_engine import RUN_REVIEW, PlanRunFixture, adapter_result, review_value
from tests.router.test_runtime import RuntimeFixture

BUNDLED = (focus.BUNDLED / "too_much.md").read_bytes()


def _reviewer(identifier="main", **changes):
    return {"id": identifier, "kind": "codex", "command": ["codex"], "model": "gpt-test", "effort": "high",
            "timeout_seconds": 600, **changes}


def _git(project, *args):
    subprocess.run(["git", "-C", str(project), *args], check=True, capture_output=True)


class FocusSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()

    def test_focus_and_focus_directory_values(self):
        cases = [
            ({"reviewers": [_reviewer(focus=["too_much"])]}, True),
            ({"reviewers": [_reviewer(focus=["too_much", "security-2"])], "focus_directory": "docs/focus"}, True),
            ({"reviewers": [_reviewer(focus=["Too_Much"])]}, False),
            ({"reviewers": [_reviewer(focus="too_much")]}, False),
            ({"focus_directory": "../focus"}, False),
        ]
        for document, valid in cases:
            atomic_json(self.project / "devflow.config.json", {"schema_version": 1, **document})
            for workflow in ("plan", "implement"):
                with self.subTest(document=document, workflow=workflow):
                    load = lambda: WORKFLOWS[workflow].load_config(  # noqa: E731
                        read_project_settings(self.project, "claude", WORKFLOWS))
                    if valid:
                        load()
                    else:
                        with self.assertRaises(DevFlowError):
                            load()


class ResolveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project"
        (self.project / "review-focus").mkdir(parents=True)
        _git(self.project, "init", "-q")
        self.document = self.project / "review-focus" / "too_much.md"

    def resolve(self, *names):
        config = {"reviewers": [_reviewer(focus=list(names or ["too_much"]))], "focus_directory": "review-focus"}
        return focus.resolve(self.project, config)

    def test_bundled_and_tracked_project_documents(self):
        self.assertEqual(self.resolve(), {"focus/too_much.md": BUNDLED})
        # An untracked document is not used.
        self.document.write_bytes(b"project focus\n")
        self.assertEqual(self.resolve(), {"focus/too_much.md": BUNDLED})
        _git(self.project, "add", "review-focus/too_much.md")
        self.assertEqual(self.resolve(), {"focus/too_much.md": b"project focus\n"})

    def test_a_name_without_a_document_is_an_error(self):
        with self.assertRaisesRegex(DevFlowError, "Focus nothing"):
            self.resolve("nothing")


class FocusRunTests(RuntimeFixture):
    def setUp(self):
        super().setUp()
        _git(self.project, "init", "-q")
        (self.project / "review-focus").mkdir()
        self.document = self.project / "review-focus" / "too_much.md"
        self.document.write_text("project focus at start\n", encoding="utf-8")
        _git(self.project, "add", "review-focus/too_much.md")
        atomic_json(self.project / "devflow.config.json", {
            "schema_version": 1, "focus_directory": "review-focus",
            "reviewers": [_reviewer("general"), _reviewer("focused", focus=["too_much"])],
            "implement": {"snapshot": {"mode": "files"}, "checks": [
                {"id": "verify", "argv": [sys.executable, "-c", "pass"], "timeout_seconds": 10, "required": True}]}})

    def config(self, workflow):
        return WORKFLOWS[workflow].load_config(read_project_settings(self.project, "claude", WORKFLOWS))

    def test_doctor_finds_each_focus_unless_the_settings_are_frozen(self):
        for workflow in ("plan", "implement"):
            with self.subTest(workflow=workflow):
                config = self.config(workflow)
                WORKFLOWS[workflow].doctor(self.project, config, host="claude")
                config["reviewers"][1]["focus"] = ["nothing"]
                with self.assertRaisesRegex(DevFlowError, "Focus nothing"):
                    WORKFLOWS[workflow].doctor(self.project, config, host="claude")
                WORKFLOWS[workflow].doctor(self.project, config, host="claude", frozen=True)

    def test_implement_reviews_use_the_focus_documents_frozen_at_start(self):
        run = self.implement_start("implement-session")
        self.document.write_text("changed after start\n", encoding="utf-8")
        _git(self.project, "add", "review-focus/too_much.md")
        engine = self.engine("implement")
        draft = self.run_dir("implement", run) / "draft"
        (self.project / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
        (draft / "summary.md").write_text("Implemented VALUE.\n", encoding="utf-8")
        engine.checkpoint(run, "implement-session", draft / "summary.md")
        self.assertEqual(engine.check(run, "implement-session")["status"], "ready_review")
        prompts = []

        def respond(prepared, validate):
            prompts.append(prepared.prompt.decode("utf-8"))
            snapshot = json.loads(prepared.packet)["snapshot_id"]
            return {"review": validate({"schema_version": 1, "snapshot_id": snapshot, "verdict": "pass",
                                        "summary": "Offline test review.", "findings": [], "questions": []}),
                    "activity": {"tool_call_count": 0, "tool_calls": {}, "other_events": {}}}

        with patch("devflow_core.implement.engine.preflight", return_value={"available": True}), \
                patch("devflow_core.implement.engine.run_review", side_effect=respond):
            engine.review(run, "implement-session")
            engine.review(run, "implement-session")
        self.assertNotIn("project focus at start", prompts[0])  # general
        self.assertIn("project focus at start", prompts[1])  # focused
        self.assertNotIn("changed after start", prompts[1])


class PlanFocusTests(PlanRunFixture):
    def test_plan_reviews_use_the_focus_documents_frozen_at_start(self):
        (self.project / ".git").rmdir()
        _git(self.project, "init", "-q")
        document = self.project / "review-focus" / "too_much.md"
        document.parent.mkdir()
        document.write_text("project focus at start\n", encoding="utf-8")
        _git(self.project, "add", "review-focus/too_much.md")
        atomic_json(self.project / "devflow.config.json", {
            "schema_version": 1, "focus_directory": "review-focus",
            "reviewers": [_reviewer("focused", focus=["too_much"]), _reviewer("general")]})
        self.ready()
        document.write_text("changed after start\n", encoding="utf-8")
        _git(self.project, "add", "review-focus/too_much.md")
        prompts = []

        def respond(prepared, validate):
            prompts.append(prepared.prompt.decode("utf-8"))
            return adapter_result(validate(review_value()))

        with patch(RUN_REVIEW, side_effect=respond):
            self.engine.review(self.run_id)
        self.assertIn("project focus at start", prompts[0])
        self.assertNotIn("changed after start", prompts[0])

if __name__ == "__main__":
    unittest.main()
