"""Review focuses and the design balance document: settings, where each document comes from,
doctor, and freezing at start."""
import json
from pathlib import Path
import shutil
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


class DesignBalanceTests(RuntimeFixture):
    """``design_balance``: the run record ``design-balance.md``, its checks, and freezing at start."""

    def setUp(self):
        super().setUp()
        _git(self.project, "init", "-q")
        self.document = self.project / "docs" / "balance.md"
        self.document.parent.mkdir()

    def configure(self, value):
        atomic_json(self.project / "devflow.config.json", {
            "schema_version": 1, "design_balance": value, "reviewers": [_reviewer("general")],
            "implement": {"snapshot": {"mode": "files"}, "checks": [
                {"id": "verify", "argv": [sys.executable, "-c", "pass"], "timeout_seconds": 10, "required": True}]}})

    def test_the_run_records_the_bundled_document_by_default(self):
        self.configure(None)
        run = self.implement_start()
        self.assertEqual((self.run_dir("implement", run) / "design-balance.md").read_bytes(),
                         focus.DESIGN_BALANCE.read_bytes())

    def test_the_run_records_the_tracked_document(self):
        self.document.write_bytes(b"## Project balance\n")
        _git(self.project, "add", "docs/balance.md")
        self.configure("docs/balance.md")
        run = self.implement_start()
        self.assertEqual((self.run_dir("implement", run) / "design-balance.md").read_bytes(),
                         b"## Project balance\n")

    def test_a_document_that_cannot_be_used_stops_doctor_and_start(self):
        outside = self.base / "outside.md"
        outside.write_text("outside\n", encoding="utf-8")

        def untracked():
            self.document.write_text("untracked\n", encoding="utf-8")

        def index_symlink():  # a regular file in the work tree that the index holds as a link
            self.document.write_text("link\n", encoding="utf-8")
            blob = subprocess.run(["git", "-C", str(self.project), "hash-object", "-w", "docs/balance.md"],
                                  check=True, capture_output=True, text=True).stdout.strip()
            _git(self.project, "update-index", "--add", "--cacheinfo", f"120000,{blob},docs/balance.md")

        def outside_link():  # a regular file in the index that the work tree replaces with a link
            self.document.write_text("inside\n", encoding="utf-8")
            _git(self.project, "add", "docs/balance.md")
            self.document.unlink()
            self.document.symlink_to(outside)

        def too_large():
            self.document.write_bytes(b"x" * (focus.MAX_DOCUMENT_BYTES + 1))
            _git(self.project, "add", "docs/balance.md")

        def not_utf8():
            self.document.write_bytes(b"\xff\xfe")
            _git(self.project, "add", "docs/balance.md")

        def not_git():
            shutil.rmtree(self.project / ".git")

        for case in (untracked, index_symlink, outside_link, too_large, not_utf8, not_git):
            with self.subTest(case=case.__name__):
                if self.document.is_symlink() or self.document.exists():
                    self.document.unlink()
                if not (self.project / ".git").exists():
                    _git(self.project, "init", "-q")
                _git(self.project, "rm", "-q", "--cached", "--ignore-unmatch", "docs/balance.md")
                try:
                    case()
                except OSError as exc:  # a system that cannot make links
                    self.skipTest(f"cannot prepare {case.__name__}: {exc}")
                self.configure("docs/balance.md")
                for workflow in ("plan", "implement"):
                    with self.assertRaisesRegex(DevFlowError, "design_balance docs/balance.md"):
                        WORKFLOWS[workflow].doctor(self.project, self.config(workflow), host="claude")
                runs = self.project / ".devflow" / "runs" / "implement"
                before = set(runs.iterdir()) if runs.exists() else set()
                with self.assertRaisesRegex(DevFlowError, "design_balance docs/balance.md"):
                    self.implement_start()
                self.assertEqual(set(runs.iterdir()) if runs.exists() else set(), before)

    def config(self, workflow):
        return WORKFLOWS[workflow].load_config(read_project_settings(self.project, "claude", WORKFLOWS))


class PlanDesignBalanceTests(PlanRunFixture):
    def test_plan_reviews_use_the_design_balance_document_frozen_at_start(self):
        (self.project / ".git").rmdir()
        _git(self.project, "init", "-q")
        document = self.project / "docs" / "balance.md"
        document.parent.mkdir()
        document.write_text("## Marker A balance\n", encoding="utf-8")
        _git(self.project, "add", "docs/balance.md")
        atomic_json(self.project / "devflow.config.json", {
            "schema_version": 1, "design_balance": "docs/balance.md", "reviewers": [_reviewer("general")]})
        self.ready()
        document.write_text("## Marker B balance\n", encoding="utf-8")
        _git(self.project, "add", "docs/balance.md")
        prompts = []

        def respond(prepared, validate):
            prompts.append(prepared.prompt.decode("utf-8"))
            return adapter_result(validate(review_value()))

        with patch(RUN_REVIEW, side_effect=respond):
            self.engine.review(self.run_id)
        head = prompts[0].partition("## Required output schema\n")[0]
        self.assertIn("## Marker A balance", head)
        self.assertNotIn("Marker B", head)
        self.assertNotIn(focus.DESIGN_BALANCE.read_text(encoding="utf-8").splitlines()[0], head)
        self.assertLess(head.index("### Recommendations"), head.index("## Marker A balance"))


if __name__ == "__main__":
    unittest.main()
