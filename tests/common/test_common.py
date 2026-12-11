"""Portable contract tests for the single shared source of storage/budget logic."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from devflow_core.common.storage import (DevFlowError, atomic_json, checked_text, digest,
    file_lock, json_bytes, no_symlinks, read_json, within, writable, writable_text, write_new)
from devflow_core.common import storage
from devflow_core.common.counts import MAX_NAMES, tally
from devflow_core.common.errors import ProcessCleanupError, ReviewerError
from devflow_core.common.review import (REVIEW_LIMIT_REASON, after_review_failure,
                                        all_approved, at_limit, check_fields, check_review_budget, check_rounds,
                                        close_rounds, decide_at_limit, next_reviewer, review_budget, schedule)
from devflow_core.common.settings import read_project_settings
from devflow_core.workflows import WORKFLOWS
from devflow_core.common.environment import (GIT_FACT_SECONDS, PROBE_SECONDS, REVIEW_SETUP_SECONDS, bash_timeout_ms,
                                              python_errors, review_timeout_ms)
from devflow_core.common.paths import msys_path
from devflow_core.common import runs

# The one canonical field error; the plan and implement validator tests share it.
FIELD_ERROR = 'findings[0] has missing or unknown fields (missing: none; unknown: "consequence")'
def limit_question(version, rounds=3, reviews=6, approved="opencode", order="codex, opencode", end="no end stage"):
    """The one canonical review limit question (by default: default settings, 3 rounds
    and 6 reviews used, opencode approving); the plan and implement engine tests share it."""
    return (f"Review rounds used up: all {rounds} rounds ({reviews} reviews). Every-round reviewers approving the "
            f"current version: {approved}. Choose one: (1) continue with one more round (next reviewers in order: "
            f"{order}); (2) stop and end the run as exhausted (no end-stage review); (3) accept the current version "
            f"({version}), run the end stage ({end}) and end the run as accepted (accepted by the human, not approved "
            "by every reviewer).")


def rounds_state(rounds=3, reviewers=("codex", "opencode"), end=(), on_limit="ask", rounds_end=None,
                 status="ready", host="claude"):
    """A run's review fields: ``end`` names the end-stage reviewers."""
    config = {"review_rounds": rounds, "rounds_end_when": "approved", "on_review_limit": on_limit,
              "reviewers": [{"id": name} for name in reviewers] + [{"id": name, "when": "end"} for name in end]}
    return {"config": config, "review_rounds": rounds, "rounds_end": rounds_end, "status": status,
            "owner_host": host, "run_id": "run-1"}


class SharedStorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="devflow common ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_utf8_atomic_round_trip_and_determinism(self):
        path = self.root / "records" / "日本語.json"
        atomic_json(path, {"request": "日本語\nanswer", "version": 1})
        self.assertEqual(read_json(path)["request"], "日本語\nanswer")
        first = path.read_bytes()
        atomic_json(path, {"version": 1, "request": "日本語\nanswer"})
        self.assertEqual(first, path.read_bytes())
        self.assertEqual(len(digest(first)), 64)

    def test_immutable_create_never_replaces_existing_bytes(self):
        path = self.root / "artifact.txt"
        write_new(path, b"original")
        with self.assertRaises(DevFlowError):
            write_new(path, b"replacement")
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_duplicate_keys_and_nonfinite_json_rejected(self):
        path = self.root / "invalid.json"
        for raw in (b'{"a":1,"a":2}', b'{"x":NaN}', b'{"x":Infinity}', b'[]', b'null'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaises(DevFlowError):
                    read_json(path)
        with self.assertRaises(ValueError):
            json_bytes({"x": float("nan")})

    def test_size_limit_is_checked_before_json_load(self):
        path = self.root / "large.json"
        path.write_bytes(b'{"x": "large"}')
        with self.assertRaises(DevFlowError):
            read_json(path, 4)

    def test_text_rejects_empty_binary_missing_and_over_budget(self):
        path = self.root / "text.md"
        for raw in (b"  \n", b"hello\0world", b"\xff"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                with self.assertRaises(DevFlowError):
                    checked_text(path)
        path.write_bytes(b"valid")
        with self.assertRaises(DevFlowError):
            checked_text(path, 2)
        with self.assertRaises(DevFlowError):
            checked_text(self.root / "missing")
        self.assertEqual(checked_text(path), "valid")

    def test_path_must_be_below_base(self):
        self.assertEqual(within(self.root / "draft" / "plan.md", self.root), self.root / "draft" / "plan.md")
        for path in (self.root, self.root / ".." / "escape"):
            with self.subTest(path=path):
                with self.assertRaises(DevFlowError):
                    within(path, self.root)

    def test_symlink_components_fail_closed(self):
        source = self.root / "source"
        source.mkdir()
        link = self.root / "alias"
        try:
            link.symlink_to(source, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Creating symlinks requires OS permission")
        with self.assertRaises(DevFlowError):
            no_symlinks(link / "new.txt")
        with self.assertRaises(DevFlowError):
            write_new(link / "new.txt", b"not allowed")
        self.assertFalse((source / "new.txt").exists())

    def test_lock_is_exclusive_released_and_never_guessed_stale(self):
        path = self.root / "state.lock"
        with file_lock(path):
            record = read_json(path)
            self.assertIn("pid", record)
            with self.assertRaises(DevFlowError):
                with file_lock(path):
                    self.fail("Second lock unexpectedly acquired")
        self.assertFalse(path.exists())
        stale = {"token": "historical", "pid": -123, "host": "unknown"}
        write_new(path, json_bytes(stale))
        with self.assertRaises(DevFlowError):
            with file_lock(path):
                self.fail("Existing lock unexpectedly removed")
        self.assertEqual(read_json(path), stale)

    def test_a_lock_released_right_after_a_failed_attempt_is_taken_on_retry(self):
        path = self.root / "state.lock"
        original, attempts = storage.write_new, []

        def released_after_the_attempt(target, data):
            attempts.append(target)
            if len(attempts) == 1:  # Taken at this attempt, gone before the waiter looks again.
                raise DevFlowError("taken") from FileExistsError(target)
            return original(target, data)

        with patch.object(storage, "write_new", side_effect=released_after_the_attempt):
            with file_lock(path, wait=5):
                self.assertTrue(path.exists())
        self.assertEqual(len(attempts), 2)


class WritableTextTests(unittest.TestCase):
    """Text a record (UTF-8) cannot hold: JSON accepts escaped unpaired surrogates."""

    def test_writable(self):
        for text in ("", "plain", "日本語と絵文字 😀", "\U0001F600"):
            with self.subTest(text=text):
                self.assertTrue(writable(text))
        for text in ("\ud800", "ok \udfff", "\udc80 end"):
            with self.subTest(text=text):
                self.assertFalse(writable(text))

    def test_writable_text_escapes_only_what_a_record_cannot_hold(self):
        self.assertEqual(writable_text("日本語 😀"), "日本語 😀")
        self.assertEqual(writable_text("bad \ud800 here"), "bad \\ud800 here")
        self.assertTrue(writable(writable_text("\ud800\udfff")))
        json_bytes({"message": writable_text("a \ud800")})


class CountTests(unittest.TestCase):
    def test_names_are_cut_and_missing_or_unwritable_ones_are_unnamed(self):
        counts = {}
        for name in ("read", "read", "x" * 100, "", None, 7, "\ud800tool", "a" * 63 + "\ud800"):
            tally(counts, name, "(unnamed)")
        self.assertEqual(counts, {"read": 2, "x" * 64: 1, "(unnamed)": 5})
        json_bytes(counts)
        # A name cut at 64 characters is checked after the cut.
        counts = {}
        tally(counts, "a" * 64 + "\ud800", "(untyped)")
        self.assertEqual(counts, {"a" * 64: 1})

    def test_distinct_names_are_bounded(self):
        counts = {}
        for index in range(MAX_NAMES + 3):
            tally(counts, f"name-{index}", "(unnamed)")
        self.assertEqual(len(counts), MAX_NAMES + 1)
        self.assertEqual(counts["(other)"], 3)


class FieldCheckTests(unittest.TestCase):
    EXPECTED = {"id", "evidence"}

    def message(self, value, label="findings[0]"):
        with self.assertRaises(ReviewerError) as caught:
            check_fields(value, self.EXPECTED, label)
        return str(caught.exception)

    def test_exact_fields_pass(self):
        self.assertIsNone(check_fields({"evidence": "e", "id": "F1"}, self.EXPECTED, "findings[0]"))

    def test_canonical_message(self):
        self.assertEqual(self.message({"id": "F1", "evidence": "e", "consequence": "c"}), FIELD_ERROR)

    def test_missing_only(self):
        self.assertEqual(self.message({}, "Review"),
                         'Review has missing or unknown fields (missing: "evidence", "id"; unknown: none)')

    def test_names_are_sorted_whatever_the_input_order(self):
        for order in (("b", "a", "c"), ("c", "b", "a")):
            with self.subTest(order=order):
                value = {"id": "F1", "evidence": "e", **{name: 1 for name in order}}
                self.assertTrue(self.message(value).endswith('(missing: none; unknown: "a", "b", "c")'))

    def test_at_most_eight_names_per_category(self):
        value = {f"x{index:02d}": 1 for index in range(10)}
        shown = ", ".join(f'"x{index:02d}"' for index in range(8))
        self.assertEqual(self.message(value),
                         'findings[0] has missing or unknown fields '
                         f'(missing: "evidence", "id"; unknown: {shown}, and 2 more)')

    def test_long_names_are_cut_before_escaping(self):
        name = "n" * 100
        self.assertIn(f'unknown: "{"n" * 64}")', self.message({"id": "F1", "evidence": "e", name: 1}))

    def test_control_and_bidirectional_characters_are_escaped(self):
        message = self.message({"id": "F1", "evidence": "e", "a\n\u202eb": 1})
        self.assertIn('unknown: "a\\n\\u202eb")', message)
        self.assertNotIn("\n", message)
        self.assertNotIn("\u202e", message)

    def test_non_objects_are_rejected(self):
        for value in (None, [], "id", 1):
            with self.subTest(value=value):
                self.assertEqual(self.message(value), "findings[0] must be a JSON object")


class SharedReviewTests(unittest.TestCase):
    def setUp(self):
        self.reviewers = [{"id": "codex"}, {"id": "opencode"}]

    def test_rounds_settings_are_strict(self):
        valid = {"review_rounds": 1, "rounds_end_when": "approved", "on_review_limit": "ask"}
        check_rounds(valid)
        for key, bad in (("review_rounds", 0), ("review_rounds", True), ("review_rounds", 2.0),
                         ("rounds_end_when", "never"), ("on_review_limit", "continue")):
            with self.subTest(key=key, value=bad):
                with self.assertRaisesRegex(DevFlowError, key + " must be"):
                    check_rounds({**valid, key: bad})

    def test_the_schedule_repeats_the_rounds_then_runs_the_end_stage_once_each(self):
        state = rounds_state(rounds=2, end=("too-much",))
        self.assertEqual([schedule(state, used)[1]["id"] for used in range(4)],
                         ["codex", "opencode", "codex", "opencode"])
        self.assertEqual(schedule(state, 4), ("limit", None))
        state["rounds_end"] = {"reason": "accepted", "review_count": 4, "version": "v"}
        self.assertEqual(schedule(state, 4)[1]["id"], "too-much")
        self.assertEqual(schedule(state, 5), ("done", None))
        # Rounds that end early go straight to the end stage.
        state["rounds_end"] = {"reason": "approved", "review_count": 2, "version": "v"}
        self.assertEqual((schedule(state, 2)[1]["id"], schedule(state, 3)), ("too-much", ("done", None)))
        # The request that handles the limit starts no reviewer, also with on_review_limit accept.
        self.assertIsNone(next_reviewer(rounds_state(rounds=1, end=("too-much",), on_limit="accept"), 2))

    def test_the_rounds_end_on_approval_or_a_round_without_critical_or_high(self):
        state = rounds_state()
        close_rounds(state, 1, "v", {"codex"}, lambda n: [])
        self.assertIsNone(state["rounds_end"])
        close_rounds(state, 2, "v", {"codex", "opencode"}, lambda n: [])
        self.assertEqual(state["rounds_end"], {"reason": "approved", "review_count": 2, "version": "v"})
        state = rounds_state()
        state["config"]["rounds_end_when"] = "no_critical_high"
        findings = {1: [{"severity": "medium"}], 2: [{"severity": "low"}], 3: None, 4: [{"severity": "medium"}],
                    5: [{"severity": "high"}], 6: []}
        for used in range(1, 7):
            close_rounds(state, used, "v", set(), findings.get)
            # Review 3 failed and review 5 has a high finding: only the first round ends them.
            self.assertEqual(state["rounds_end"] and state["rounds_end"]["review_count"], None if used < 2 else 2)
        self.assertEqual(state["rounds_end"]["reason"], "no_critical_high")
        state = rounds_state()
        state["config"]["rounds_end_when"] = "no_critical_high"
        close_rounds(state, 2, "v", set(), {1: None, 2: []}.get)
        self.assertIsNone(state["rounds_end"])

    def test_a_single_reviewer_reviews_every_attempt(self):
        state = rounds_state(reviewers=("codex",))
        self.assertEqual([next_reviewer(state, used)["id"] for used in range(3)], ["codex"] * 3)
        self.assertTrue(all_approved([{"id": "codex"}], {"codex": "A"}, "A"))

    def test_same_digest_required_from_every_reviewer(self):
        self.assertFalse(all_approved(self.reviewers, {"codex": "A"}, "A"))
        self.assertFalse(all_approved(self.reviewers, {"codex": "A", "opencode": "B"}, "A"))
        self.assertTrue(all_approved(self.reviewers, {"codex": "A", "opencode": "A"}, "A"))
        self.assertFalse(all_approved([], {}, "A"))


class SharedSettingsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="devflow settings ")
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name).resolve()
        self.path = self.project / "devflow.config.json"

    def config(self, workflow, host="claude"):
        return WORKFLOWS[workflow].load_config(read_project_settings(self.project, host, WORKFLOWS))

    def test_empty_project_is_inert(self):
        self.assertEqual(self.config("plan")["review_rounds"], 3)
        self.assertEqual(self.config("implement")["review_rounds"], 3)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_legacy_configuration_is_not_implicitly_imported(self):
        # Files named after the former standalone components are ignored.
        for name in ("plan" + "flow", "build" + "flow"):
            atomic_json(self.project / (name + ".config.json"), {"review_rounds": 1})
        self.assertEqual(self.config("plan")["review_rounds"], 3)
        self.assertEqual(self.config("implement")["review_rounds"], 3)

    def test_common_values_and_workflow_override_are_separate(self):
        reviewers = self.config("plan")["reviewers"]
        reviewers[0]["id"] = "synthetic"
        atomic_json(self.path, {"schema_version": 1, "review_rounds": 3,
                              "reviewers": reviewers,
                              "plan": {"review_rounds": 2, "grill_skill": "interview"},
                              "implement": {"checks": []}})
        plan = self.config("plan")
        implement = self.config("implement")
        self.assertEqual(plan["review_rounds"], 2)
        self.assertEqual(implement["review_rounds"], 3)
        self.assertNotIn("checks", plan)
        self.assertNotIn("grill_skill", implement)
        plan["reviewers"][0]["id"] = "changed"
        self.assertEqual(implement["reviewers"][0]["id"], "synthetic")
        self.assertEqual(self.config("plan")["reviewers"][0]["id"], "synthetic")

    def test_each_flow_sets_its_own_rounds_within_99_reviews(self):
        atomic_json(self.path, {"schema_version": 1, "review_rounds": 3,
                                "plan": {"review_rounds": 1}, "implement": {"review_rounds": 49}})
        self.assertEqual(self.config("plan")["review_rounds"], 1)
        self.assertEqual(self.config("implement")["review_rounds"], 49)
        for value, error in ((0, "at least 1"), (50, "at most 99")):
            with self.subTest(value=value):
                atomic_json(self.path, {"schema_version": 1, "implement": {"review_rounds": value}})
                with self.assertRaisesRegex(DevFlowError, error):
                    self.config("implement")
        # End-stage reviewers count toward the 99 reviews (49 × 2 + 2); every reviewer at the end is an error.
        reviewers = self.config("plan")["reviewers"]
        atomic_json(self.path, {"schema_version": 1, "review_rounds": 49,
                                "reviewers": reviewers + [{**reviewers[0], "id": f"end-{n}", "when": "end"}
                                                          for n in (1, 2)]})
        with self.assertRaisesRegex(DevFlowError, "at most 99"):
            self.config("plan")
        atomic_json(self.path, {"schema_version": 1, "reviewers": [{**reviewers[0], "when": "end"}]})
        with self.assertRaisesRegex(DevFlowError, 'at least one reviewer whose when is "every_round"'):
            self.config("plan")
        atomic_json(self.path, {"schema_version": 1, "reviewers": [{**reviewers[0], "when": "first"}]})
        with self.assertRaisesRegex(DevFlowError, "when must be"):
            self.config("plan")

    def test_unknown_top_level_and_schema_versions_fail(self):
        names = ("plan", "implement")
        for value in ({"unknown": 1}, {"schema_version": True}, {"schema_version": 2},
                      {"schema_version": "1"}, {"plan": []}, {"implement": "other"}):
            with self.subTest(value=value):
                atomic_json(self.path, value)
                with self.assertRaises(DevFlowError):
                    read_project_settings(self.project, "claude", names)

    def test_top_level_keys_come_from_the_caller_registry(self):
        atomic_json(self.path, {"schema_version": 1, "deploy": {}})
        with self.assertRaisesRegex(DevFlowError, "deploy"):
            read_project_settings(self.project, "claude", ("plan", "implement"))
        read_project_settings(self.project, "claude", ("plan", "implement", "deploy"))

    def test_symlink_configuration_is_rejected(self):
        target = self.project / "other.json"
        atomic_json(target, {})
        try:
            self.path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Creating symlinks requires OS permission")
        with self.assertRaises(DevFlowError):
            self.config("implement")

    def test_the_rounds_settings_layer_with_the_existing_precedence(self):
        keys = ("review_rounds", "on_review_limit")
        local = self.project / "devflow.config.local.json"
        modes = ("accept", "ask")
        for flow in ("plan", "implement"):
            with self.subTest(flow=flow):
                self.assertEqual(tuple(self.config(flow)[key] for key in keys), (3, "ask"))
                # Every layer sets both keys, in the order the README gives (earliest first).
                layers = [(self.path, ()), (self.path, (flow,)), (self.path, ("hosts", "claude")),
                          (self.path, ("hosts", "claude", flow)), (local, ()), (local, (flow,)),
                          (local, ("hosts", "claude")), (local, ("hosts", "claude", flow))]
                documents = {self.path: {"schema_version": 1}, local: {"schema_version": 1}}
                values = []
                for number, (path, names) in enumerate(layers):
                    holder = documents[path]
                    for name in names:
                        holder = holder.setdefault(name, {})
                    value = (number + 1, modes[number % 2])
                    holder.update(zip(keys, value))
                    values.append(value)
                for path, document in documents.items():
                    atomic_json(path, document)
                # Remove the layers from the last to the first; the next earlier one takes over both keys.
                for (path, names), value in reversed(list(zip(layers, values))):
                    self.assertEqual(tuple(self.config(flow)[key] for key in keys), value)
                    holder = documents[path]
                    for name in names:
                        holder = holder[name]
                    for key in keys:
                        del holder[key]
                    atomic_json(path, documents[path])
                self.assertEqual(tuple(self.config(flow)[key] for key in keys), (3, "ask"))
                # Another launch host's block never applies.
                atomic_json(self.path, {"schema_version": 1, "hosts": {"codex": {"on_review_limit": "accept"}}})
                local.unlink()
                self.assertEqual(self.config(flow)["on_review_limit"], "ask")
                self.assertEqual(self.config(flow, host="codex")["on_review_limit"], "accept")
                self.path.unlink()

    def test_binary_changes_is_an_implement_setting_read_as_ask_when_frozen_without_it(self):
        from devflow_core.implement.config import binary_changes_mode
        key, local = "binary_changes", self.project / "devflow.config.local.json"
        self.assertEqual(self.config("implement")[key], "warn")
        # Each Implement layer overrides the earlier one, in the README's order (earliest first).
        layers = [(self.path, ("implement",)), (self.path, ("hosts", "claude", "implement")),
                  (local, ("implement",)), (local, ("hosts", "claude", "implement"))]
        documents = {self.path: {"schema_version": 1}, local: {"schema_version": 1}}
        values = []
        for number, (path, names) in enumerate(layers):
            holder = documents[path]
            for name in names:
                holder = holder.setdefault(name, {})
            holder[key] = ("ask", "warn")[number % 2]
            values.append(holder[key])
        for path, document in documents.items():
            atomic_json(path, document)
        for (path, names), value in reversed(list(zip(layers, values))):
            self.assertEqual(self.config("implement")[key], value)
            holder = documents[path]
            for name in names:
                holder = holder[name]
            del holder[key]
            atomic_json(path, documents[path])
        self.assertEqual(self.config("implement")[key], "warn")
        local.unlink()
        # Another launch host's block never applies.
        atomic_json(self.path, {"schema_version": 1, "hosts": {"codex": {"implement": {key: "ask"}}}})
        self.assertEqual(self.config("implement")[key], "warn")
        self.assertEqual(self.config("implement", host="codex")[key], "ask")
        # Not a shared setting: the root and hosts.<host> refuse it, naming where it is.
        for document, error in (({key: "ask"}, "Unknown devflow.config.json keys: binary_changes"),
                                ({"hosts": {"claude": {key: "ask"}}},
                                 "devflow.config.json: hosts.claude: unknown keys: binary_changes")):
            with self.subTest(document=document):
                atomic_json(self.path, {"schema_version": 1, **document})
                with self.assertRaisesRegex(DevFlowError, error):
                    self.config("implement")
        for bad in ("never", True, 1, None):
            for document, position in (({"implement": {key: bad}}, "implement"),
                                       ({"hosts": {"claude": {"implement": {key: bad}}}}, "hosts.claude.implement")):
                with self.subTest(value=bad, position=position):
                    atomic_json(self.path, {"schema_version": 1, **document})
                    with self.assertRaisesRegex(DevFlowError,
                                                f'devflow.config.json: {position}: binary_changes must be "warn" or "ask"'):
                        self.config("implement")
        # A run frozen by 0.14.0 has no value: it reads as ask.
        self.assertEqual(binary_changes_mode({}), "ask")

    def test_interview_auto_is_a_plan_setting_read_as_ask_when_frozen_without_it(self):
        from devflow_core.plan.config import interview_auto
        key, local = "interview_auto", self.project / "devflow.config.local.json"
        self.assertEqual(self.config("plan")[key], "ask")
        # Each Plan layer overrides the earlier one, in the README's order (earliest first).
        layers = [(self.path, ("plan",)), (self.path, ("hosts", "claude", "plan")),
                  (local, ("plan",)), (local, ("hosts", "claude", "plan"))]
        documents = {self.path: {"schema_version": 1}, local: {"schema_version": 1}}
        values = []
        for number, (path, names) in enumerate(layers):
            holder = documents[path]
            for name in names:
                holder = holder.setdefault(name, {})
            holder[key] = ("recommended", "ask")[number % 2]
            values.append(holder[key])
        for path, document in documents.items():
            atomic_json(path, document)
        for (path, names), value in reversed(list(zip(layers, values))):
            self.assertEqual(self.config("plan")[key], value)
            holder = documents[path]
            for name in names:
                holder = holder[name]
            del holder[key]
            atomic_json(path, documents[path])
        self.assertEqual(self.config("plan")[key], "ask")
        local.unlink()
        # Another launch host's block never applies.
        atomic_json(self.path, {"schema_version": 1, "hosts": {"codex": {"plan": {key: "recommended"}}}})
        self.assertEqual(self.config("plan")[key], "ask")
        self.assertEqual(self.config("plan", host="codex")[key], "recommended")
        # Not a shared setting: the root and hosts.<host> refuse it, naming where it is.
        for document, error in (({key: "ask"}, "Unknown devflow.config.json keys: interview_auto"),
                                ({"hosts": {"claude": {key: "ask"}}},
                                 "devflow.config.json: hosts.claude: unknown keys: interview_auto")):
            with self.subTest(document=document):
                atomic_json(self.path, {"schema_version": 1, **document})
                with self.assertRaisesRegex(DevFlowError, error):
                    self.config("plan")
        for bad in ("auto", True, 1, None):
            for document, position in (({"plan": {key: bad}}, "plan"),
                                       ({"hosts": {"claude": {"plan": {key: bad}}}}, "hosts.claude.plan")):
                with self.subTest(value=bad, position=position):
                    atomic_json(self.path, {"schema_version": 1, **document})
                    with self.assertRaisesRegex(DevFlowError,
                                                f'devflow.config.json: {position}: interview_auto must be "ask" or "recommended"'):
                        self.config("plan")
        # A run frozen by 0.15.0 has no value: it reads as ask.
        self.assertEqual(interview_auto({}), "ask")

    def test_the_removed_setting_names_its_place_and_its_replacement(self):
        local = self.project / "devflow.config.local.json"
        removed = {"auto_accept_at_review_limit": ("0.13.0", "use on_review_limit"),
                   "max_reviews": ("0.21.0", "use review_rounds"),
                   "review_limit_auto": ("0.21.0", "use on_review_limit"),
                   "review_limit_auto_extra_reviews": ("0.21.0", "has no replacement"),
                   "review_limit_auto_final": ("0.21.0", "use on_review_limit")}
        for key, (version, guidance) in removed.items():
            places = {"": {key: 1}, "plan": {"plan": {key: 1}}, "implement": {"implement": {key: 1}},
                      "hosts.claude": {"hosts": {"claude": {key: 1}}},
                      "hosts.claude.plan": {"hosts": {"claude": {"plan": {key: 1}}}},
                      "hosts.codex.implement": {"hosts": {"codex": {"implement": {key: 1}}}},
                      "hosts.devin": {"hosts": {"devin": {key: 1}}}}
            for path in (self.path, local):
                for position, document in places.items():
                    with self.subTest(key=key, file=path.name, position=position):
                        atomic_json(path, {"schema_version": 1, **document})
                        where = f"{path.name}: " + (f"{position}: " if position else "")
                        for flow, host in (("plan", "claude"), ("implement", "codex")):
                            with self.assertRaises(DevFlowError) as caught:
                                self.config(flow, host=host)
                            self.assertTrue(str(caught.exception).startswith(
                                f"{where}{key} was removed in DevFlow {version}"), str(caught.exception))
                            self.assertIn(guidance, str(caught.exception))
                        path.unlink()

    def test_the_removed_allow_dirty_names_its_place(self):
        for path in (self.path, self.project / "devflow.config.local.json"):
            for position, document in (("implement", {"implement": {"allow_dirty": True}}),
                                       ("hosts.claude.implement", {"hosts": {"claude": {"implement": {"allow_dirty": False}}}})):
                with self.subTest(file=path.name, position=position):
                    atomic_json(path, {"schema_version": 1, **document})
                    with self.assertRaises(DevFlowError) as caught:
                        self.config("implement", host="claude")
                    self.assertTrue(str(caught.exception).startswith(
                        f"{path.name}: {position}: allow_dirty was removed in DevFlow 0.14.0; Implement no longer asks"),
                        str(caught.exception))
                    path.unlink()


class ReviewBudgetTests(unittest.TestCase):
    def test_the_listed_next_reviewer_is_the_one_that_will_be_dispatched(self):
        state = rounds_state(reviewers=("codex", "opencode", "second"), end=("too-much",))
        for used in range(9):
            with self.subTest(used=used):
                budget = review_budget(state, used)
                self.assertEqual(budget["next_reviewer"], schedule(state, used)[1]["id"])
                self.assertEqual((budget["review_count"], budget["review_rounds"], budget["rounds_end"]),
                                 (used, 3, None))
        self.assertIsNone(review_budget(state, 9)["next_reviewer"])
        self.assertIsNone(review_budget(dict(state, status="completed"), 2)["next_reviewer"])


class ReviewLimitTests(unittest.TestCase):
    """The question when the rounds are used up and the human's answer (shared by both flows)."""

    def ask(self, state, used, approved=()):
        asked = []
        at_limit(state, used, set(approved), "v1", lambda reason, questions: asked.append((reason, questions)))
        return asked

    def test_the_limit_asks_the_canonical_question(self):
        state = rounds_state()
        self.assertEqual(self.ask(state, 6, {"opencode"}), [(REVIEW_LIMIT_REASON, [limit_question("v1")])])
        self.assertEqual(state["status"], "ready")  # The flow's escalate callback sets awaiting_human.
        asked = self.ask(rounds_state(end=("too-much",)), 6)
        self.assertEqual(asked[0][1][0], limit_question("v1", approved="none", end="too-much"))

    def test_on_review_limit_accept_ends_the_rounds_without_a_question(self):
        state = rounds_state(on_limit="accept")
        self.assertEqual(self.ask(state, 6), [])
        self.assertEqual((state["status"], state["rounds_end"]),
                         ("ready", {"reason": "auto_accepted", "review_count": 6, "version": "v1"}))

    def test_a_round_past_the_ceiling_ends_without_a_question(self):
        state = rounds_state(rounds=49)
        self.assertEqual(self.ask(state, 98), [])
        self.assertEqual(state["status"], "exhausted")
        state = rounds_state(rounds=48, end=("too-much",))
        self.assertEqual(len(self.ask(state, 96)), 1)
        self.assertEqual(state["status"], "ready")  # 49 × 2 + 1 = 99 still fits: asked.

    def test_answers(self):
        state = rounds_state()
        decide_at_limit(state, "continue", "ready_review", 6, "v1")
        self.assertEqual((state["review_rounds"], state["status"]), (4, "ready_review"))
        check_review_budget(state, 6)
        state = rounds_state()
        decide_at_limit(state, "stop", "ready", 6, "v1")
        self.assertEqual((state["review_rounds"], state["status"], state["rounds_end"]), (3, "exhausted", None))
        # Accepting ends the rounds; the run goes on to the end stage.
        state = rounds_state()
        decide_at_limit(state, "accept", "ready", 6, "v1")
        self.assertEqual(state, {**rounds_state(), "rounds_end": {"reason": "accepted", "review_count": 6,
                                                                  "version": "v1"}})
        for decision in ("cancel", "", None):
            with self.subTest(decision=decision):
                with self.assertRaisesRegex(DevFlowError, "continue, stop or accept"):
                    decide_at_limit(rounds_state(), decision, "ready", 6, "v1")

    def test_corrupt_counts_are_never_reset(self):
        end = {"reason": "approved", "review_count": 2, "version": "v"}
        check_review_budget(rounds_state(rounds=4, end=("too-much",)), 9)
        check_review_budget(rounds_state(end=("too-much",), rounds_end=end), 3)
        check_review_budget({**rounds_state(end=("too-much",), rounds_end=end), "status": "completed"}, 3)
        for fields, used in (({"review_rounds": 2}, 0), ({"review_rounds": 50}, 0), ({"review_rounds": True}, 0),
                             ({}, 7), ({}, -1), ({}, True),
                             ({"rounds_end": end}, 4), ({"rounds_end": {**end, "review_count": 7}}, 7),
                             ({"rounds_end": {**end, "reason": "other"}}, 2),
                             ({"status": "completed"}, 2), ({"status": "accepted", "rounds_end": end}, 2),
                             ({"status": "auto_accepted", "rounds_end": {**end, "reason": "auto_accepted"}}, 2)):
            with self.subTest(fields=fields, used=used):
                with self.assertRaisesRegex(DevFlowError, "never reset"):
                    check_review_budget({**rounds_state(), **fields}, used)


class PathTests(unittest.TestCase):
    def test_msys_paths_become_windows_paths_on_every_os(self):
        for value, expected in (("/c/Users/x", "C:/Users/x"), ("/d", "D:/"), ("/C/", "C:/"), ("/tmp/x", "/tmp/x"),
                                ("C:/x", "C:/x"), ("/cc/x", "/cc/x"), ("rel", "rel")):
            with self.subTest(value=value):
                self.assertEqual(msys_path(value), expected)

    def test_msys_or_cygwin_python_is_a_doctor_error(self):
        self.assertEqual(python_errors("linux"), [])
        self.assertEqual(python_errors("win32"), [])
        for platform in ("msys", "cygwin"):
            with self.subTest(platform=platform):
                self.assertEqual(python_errors(platform, "/usr/bin/python3"),
                                 [f"On Windows, DevFlow needs a native Windows Python; uv selected {platform} "
                                  "Python at /usr/bin/python3"])


class GitEnvironmentTests(unittest.TestCase):
    def test_the_users_configuration_files_are_kept_and_repository_variables_dropped(self):
        from devflow_core.common.git import git_environment
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": "/home/u/.gitconfig-work", "GIT_CONFIG_NOSYSTEM": "1",
                                     "GIT_DIR": "/elsewhere/.git", "GIT_INDEX_FILE": "/elsewhere/index"}):
            env = git_environment()
        self.assertEqual((env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]), ("/home/u/.gitconfig-work", "1"))
        self.assertNotIn("GIT_DIR", env)
        self.assertNotIn("GIT_INDEX_FILE", env)
        self.assertEqual((env["GIT_TERMINAL_PROMPT"], env["GIT_OPTIONAL_LOCKS"]), ("0", "0"))


class RunGitTests(unittest.TestCase):
    """Each way a Git process can fail is its own error; the output is never limited."""

    def run_with(self, completed, **options):
        from devflow_core.common import git
        with patch.object(git, "run_bounded", return_value=completed) as bounded, \
                patch.object(git, "git_executable", return_value="git"):
            return git.run_git(Path("."), "status", **options), bounded

    def test_failures_are_named(self):
        from devflow_core.common.process import Completed
        for completed, message in ((Completed(None, b"", b"", True, False, None, 1.0), "git exceeded 7 seconds"),
                                   (Completed(0, b"", b"", False, True, None, 1.0), "descendant retained output pipes"),
                                   (Completed(0, b"", b"", False, False, "cannot read stdout: EIO", 1.0),
                                    "Cannot inspect Git repository: cannot read stdout: EIO"),
                                   (Completed(128, b"", b"fatal: bad", False, False, None, 1.0), r"failed \(128\): fatal: bad")):
            with self.subTest(message=message), self.assertRaisesRegex(DevFlowError, message):
                self.run_with(completed, timeout=7)

    def test_standard_input_and_a_large_output_pass_through(self):
        from devflow_core.common.process import Completed
        output = b"x" * (9 * 1024 * 1024)  # Larger than the 8 MiB limit of 0.5.x.
        result, bounded = self.run_with(Completed(0, output, b"", False, False, None, 1.0), data=b"./a.txt\n")
        self.assertEqual(result, output)
        self.assertEqual(bounded.call_args.kwargs["data"], b"./a.txt\n")

    def test_content_reads_wait_by_their_size(self):
        from devflow_core.common.git import TIMEOUT_SECONDS, content_timeout
        self.assertEqual(content_timeout(0), TIMEOUT_SECONDS)
        self.assertEqual(content_timeout(1), TIMEOUT_SECONDS + 1)
        self.assertEqual(content_timeout(10 * 1024 * 1024 * 3), TIMEOUT_SECONDS + 3)


class EnvironmentTests(unittest.TestCase):
    def test_bash_timeout_is_the_process_limit_plus_the_runners_margin(self):
        self.assertEqual(bash_timeout_ms(900), 960000)
        # The longest review (3600 s) stays inside the 2-hour cap Claude Code puts on
        # an unattended background command's timeout.
        self.assertLess(review_timeout_ms(3600), 7200000)

    def test_versions_newer_than_the_checked_ones_are_warned_about(self):
        from devflow_core.common.environment import CHECKED_VERSIONS, version_warnings
        self.assertEqual(set(CHECKED_VERSIONS), {"claude", "codex", "opencode", "devin"})
        self.assertEqual(version_warnings("codex", "codex-cli 0.166.0"), [])
        self.assertEqual(version_warnings("codex", "codex-cli 0.150.2"), [])
        self.assertEqual(version_warnings("opencode", "opencode v2.2.5"), [])
        self.assertEqual(version_warnings("claude", None), [])
        self.assertEqual(version_warnings("claude", "not a version"), [])
        newer = version_warnings("opencode", "opencode v3.0.0")
        self.assertEqual(len(newer), 1)
        self.assertTrue(newer[0].startswith("OpenCode 3.0.0 is newer than 2.2.5"))
        self.assertIn("docs/validation.md", newer[0])
        self.assertIn("Claude Code 2.2.0", version_warnings("claude", "2.2.0 (Claude Code)")[0])
        # A reviewer CLI added later, with no checked version yet, gets no warning.
        self.assertEqual(version_warnings("a-new-cli", "9.9.9"), [])

    def test_review_timeout_covers_the_work_before_the_reviewer(self):
        # Three CLI checks (version, the subcommand's help, and the CLI's check of the
        # directory it starts in) and the git call that describes the workspace run
        # before the reviewer, in the same Bash call.
        self.assertEqual(REVIEW_SETUP_SECONDS, 3 * PROBE_SECONDS + GIT_FACT_SECONDS)
        self.assertEqual((PROBE_SECONDS, GIT_FACT_SECONDS), (15, 10))
        self.assertEqual(review_timeout_ms(900), 1015000)
        self.assertEqual(review_timeout_ms(1800), 1915000)  # The default reviewer limit.
        from devflow_core.common import reviewers
        from devflow_core.common.process import Completed
        from devflow_core.implement import workspace
        # What the probes and the git call actually wait for.
        waited = []

        def bounded(argv, **options):
            waited.append(options["timeout"])
            text = " ".join(reviewers.CLIS["devin"].flags())
            return Completed(0, f"devin 1.0.0 {text}".encode(), b"", False, False, None, 0.0)
        with patch.object(reviewers, "run_bounded", bounded), patch.object(reviewers, "_resolve", lambda prefix: prefix):
            reviewers.preflight({"id": "devin", "kind": "devin", "command": ["devin"], "model": "m", "effort": "e",
                                 "timeout_seconds": 10}, cwd=Path.cwd())
        self.assertEqual(waited, [PROBE_SECONDS, PROBE_SECONDS, PROBE_SECONDS])
        with patch.object(workspace, "run_git", return_value=b"main\n") as git:
            self.assertEqual(workspace.branch(Path("."), "git"), "main")
        self.assertEqual(git.call_args.kwargs["timeout"], GIT_FACT_SECONDS)

    def test_released_run_formats_have_names_and_unreleased_ones_are_generic(self):
        self.assertEqual(runs.RELEASES, {1: "0.1.x", 2: "0.2.x", 3: "0.3.x", 6: "0.4.x", 7: "0.5.x", 8: "0.6.x",
                                         9: "0.7.x", 10: "0.8.x–0.12.x", 11: "0.13.x–0.20.x",
                                         12: "0.21.x"})
        for version, release in runs.RELEASES.items():
            with self.subTest(version=version):
                self.assertEqual(runs.release_name(version), release)
        # Formats 4 and 5 were never released (0.4.0 development); they are named generically.
        self.assertEqual(runs.SCHEMA_VERSION, 13)
        self.assertEqual(runs.release_name(4), "an older version (run format 4)")
        self.assertEqual(runs.release_name(5), "an older version (run format 5)")
        self.assertEqual(runs.release_name(14), "an older version (run format 14)")


class AfterReviewFailureTests(unittest.TestCase):
    """The one ordinary-failure policy shared by both flows."""

    def state(self, host="claude"):
        return rounds_state(host=host)

    def earlier(self, number, reviewer_id="codex", status="failed"):
        return {"number": number, "reviewer_id": reviewer_id, "status": status}

    def test_an_ordinary_failure_returns_the_ready_status(self):
        self.assertEqual(after_review_failure(1, self.state(), "ready_review", "codex", [], RuntimeError("x"), False),
                         ("ready_review", None))

    def test_the_same_reviewer_failing_twice_in_a_row_pauses_with_context(self):
        earlier = [self.earlier(1)]
        status, reason = after_review_failure(3, self.state(), "ready_review", "codex", earlier,
                                              RuntimeError("down"), False)
        self.assertEqual(status, "paused_error")
        self.assertIn("codex", reason)
        self.assertIn("reviews 1 and 3", reason)
        self.assertIn("/devflow:resume run-1", reason)

    def test_the_resume_command_follows_the_run_host(self):
        earlier = [self.earlier(2)]
        _, reason = after_review_failure(4, self.state(host="codex"), "ready", "codex", earlier,
                                         RuntimeError("down"), False)
        self.assertIn("$devflow:resume run-1", reason)
        _, reason = after_review_failure(4, self.state(host="devin"), "ready", "codex", earlier,
                                         RuntimeError("down"), False)
        self.assertIn("/devflow:resume run-1", reason)

    def test_a_success_or_another_reviewer_between_failures_breaks_the_streak(self):
        for earlier in ([self.earlier(1, status="succeeded")],
                        [self.earlier(1, status="dispatched")],
                        [self.earlier(1, reviewer_id="opencode")],
                        [self.earlier(1, reviewer_id="opencode"), self.earlier(2, status="succeeded")]):
            with self.subTest(earlier=earlier):
                self.assertEqual(after_review_failure(3, self.state(), "ready", "codex", earlier,
                                                      RuntimeError("x"), False), ("ready", None))

    def test_at_the_limit_an_ordinary_failure_leaves_the_run_ready(self):
        for earlier in ([], [self.earlier(4)]):
            with self.subTest(earlier=earlier):
                self.assertEqual(after_review_failure(6, self.state(), "ready", "codex", earlier,
                                                      RuntimeError("x"), False), ("ready", None))

    def test_a_cleanup_failure_pauses_at_any_point_including_the_limit(self):
        for used in (1, 6):
            with self.subTest(used=used):
                self.assertEqual(after_review_failure(used, self.state(), "ready", "codex", [],
                                                      ProcessCleanupError("leftover"), False),
                                 ("paused_error", None))
        # The cleanup check wins even when the content also changed.
        self.assertEqual(after_review_failure(6, self.state(), "ready", "codex", [],
                                              ProcessCleanupError("leftover"), True),
                         ("paused_error", None))

    def test_changed_content_pauses_also_at_the_limit(self):
        self.assertEqual(after_review_failure(2, self.state(), "ready", "codex", [], RuntimeError("x"), True),
                         ("paused_error", None))
        self.assertEqual(after_review_failure(6, self.state(), "ready", "codex", [], RuntimeError("x"), True),
                         ("paused_error", None))
        # In the end stage too, while an end-stage reviewer remains.
        state = rounds_state(end=("first", "second"),
                             rounds_end={"reason": "approved", "review_count": 2, "version": "v"})
        self.assertEqual(after_review_failure(3, state, "ready", "first", [], RuntimeError("x"), True),
                         ("paused_error", None))
        self.assertEqual(after_review_failure(3, state, "ready", "first", [], RuntimeError("x"), False),
                         ("ready", None))
        # A reviewer that failed while the content changed reports both facts as one failure.
        self.assertEqual(after_review_failure(2, self.state(), "ready", "codex",
                                              [self.earlier(1, status="succeeded")], None, True),
                         ("paused_error", None))


if __name__ == "__main__":
    unittest.main()
