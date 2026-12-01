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
from devflow_core.common.review import (REVIEW_LIMIT_REASON, REPEATED_FAILURE_REASON, after_review_failure,
                                        all_approved, ask_at_limit, check_fields,
                                        check_review_budget, decide_at_limit, next_reviewer, review_budget,
                                        validate_limit)
from devflow_core.common.settings import read_project_settings
from devflow_core.workflows import WORKFLOWS
from devflow_core.common.environment import (GIT_FACT_SECONDS, PROBE_SECONDS, REVIEW_SETUP_SECONDS, bash_timeout_ms,
                                              python_errors, review_timeout_ms)
from devflow_core.common.paths import msys_path
from devflow_core.common import runs

# The one canonical field error; the plan and implement validator tests share it.
FIELD_ERROR = 'findings[0] has missing or unknown fields (missing: none; unknown: "consequence")'
def limit_question(version, used=6, limit=6, approved="opencode", grant=2, new_limit=8, order="codex, opencode"):
    """The one canonical review limit question (by default: default settings, 6 used,
    opencode approving); the plan and implement engine tests share it."""
    return (f"Review limit reached: {used} of {limit} reviews used. Reviewers approving the current version: "
            f"{approved}. Choose one: (1) continue with {grant} more reviews (new limit {new_limit}; next reviewers "
            f"in order: {order}); (2) stop and end the run as exhausted; (3) accept the current version ({version}) "
            "and end the run as accepted (accepted by the human, not approved by every reviewer).")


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

    def test_limit_range_and_no_boolean_integer_coercion(self):
        for value in (None, True, 0, 100, 6.0, "6"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(DevFlowError, "from 1 to 99"):
                    validate_limit(value)
        for value in (1, 6, 99):
            self.assertEqual(validate_limit(value), value)

    def test_alternating_schedule_stays_within_the_limit(self):
        self.assertEqual([next_reviewer(self.reviewers, used, 6)["id"] for used in range(6)],
                         ["codex", "opencode", "codex", "opencode", "codex", "opencode"])
        for used in (-1, 6, True, "0"):
            with self.subTest(used=used):
                with self.assertRaises(DevFlowError):
                    next_reviewer(self.reviewers, used, 6)
        # A raised limit continues the same alternation.
        self.assertEqual([next_reviewer(self.reviewers, used, 8)["id"] for used in (6, 7)], ["codex", "opencode"])
        for limit in (True, "8", 100):
            with self.subTest(limit=limit):
                with self.assertRaises(DevFlowError):
                    next_reviewer(self.reviewers, 0, limit)

    def test_a_single_reviewer_reviews_every_attempt(self):
        self.assertEqual([next_reviewer([{"id": "codex"}], used, 3)["id"] for used in range(3)], ["codex"] * 3)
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
        self.assertEqual(self.config("plan")["max_reviews"], 6)
        self.assertEqual(self.config("implement")["max_reviews"], 6)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_legacy_configuration_is_not_implicitly_imported(self):
        # Files named after the former standalone components are ignored.
        for name in ("plan" + "flow", "build" + "flow"):
            atomic_json(self.project / (name + ".config.json"), {"max_reviews": 2})
        self.assertEqual(self.config("plan")["max_reviews"], 6)
        self.assertEqual(self.config("implement")["max_reviews"], 6)

    def test_common_values_and_workflow_override_are_separate(self):
        reviewers = self.config("plan")["reviewers"]
        reviewers[0]["id"] = "synthetic"
        atomic_json(self.path, {"schema_version": 1, "max_reviews": 6,
                              "reviewers": reviewers,
                              "plan": {"max_reviews": 4, "grill_skill": "interview"},
                              "implement": {"checks": []}})
        plan = self.config("plan")
        implement = self.config("implement")
        self.assertEqual(plan["max_reviews"], 4)
        self.assertEqual(implement["max_reviews"], 6)
        self.assertNotIn("checks", plan)
        self.assertNotIn("grill_skill", implement)
        plan["reviewers"][0]["id"] = "changed"
        self.assertEqual(implement["reviewers"][0]["id"], "synthetic")
        self.assertEqual(self.config("plan")["reviewers"][0]["id"], "synthetic")

    def test_each_flow_sets_its_own_review_count_from_1_to_99(self):
        atomic_json(self.path, {"schema_version": 1, "max_reviews": 6,
                                "plan": {"max_reviews": 3}, "implement": {"max_reviews": 50}})
        self.assertEqual(self.config("plan")["max_reviews"], 3)
        self.assertEqual(self.config("implement")["max_reviews"], 50)
        for value in (0, 100):
            with self.subTest(value=value):
                atomic_json(self.path, {"schema_version": 1, "implement": {"max_reviews": value}})
                with self.assertRaisesRegex(DevFlowError, "from 1 to 99"):
                    self.config("implement")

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

    def test_review_limit_auto_layers_with_the_existing_precedence(self):
        keys = ("review_limit_auto", "review_limit_auto_extra_reviews")
        local = self.project / "devflow.config.local.json"
        modes = ("continue", "continue_accept", "ask")
        for flow in ("plan", "implement"):
            with self.subTest(flow=flow):
                self.assertEqual(tuple(self.config(flow)[key] for key in keys), ("ask", 6))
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
                    value = (modes[number % 3], number + 1)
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
                self.assertEqual(tuple(self.config(flow)[key] for key in keys), ("ask", 6))
                # Another launch host's block never applies.
                atomic_json(self.path, {"schema_version": 1, "hosts": {"codex": {"review_limit_auto": "continue"}}})
                local.unlink()
                self.assertEqual(self.config(flow)["review_limit_auto"], "ask")
                self.assertEqual(self.config(flow, host="codex")["review_limit_auto"], "continue")
                self.path.unlink()

    def test_review_limit_auto_values_are_strict(self):
        from devflow_core.plan.config import validate_config as plan_validate
        from devflow_core.implement.config import validate_config as implement_validate
        bad_values = {"review_limit_auto": ("auto", True, 1, None, ""),
                      "review_limit_auto_extra_reviews": (0, -1, 1.5, 6.0, "6", True, None),
                      "review_limit_auto_final": ("continue", "Accept", True, 1, None, "")}
        for flow, validate in (("plan", plan_validate), ("implement", implement_validate)):
            base = self.config(flow)  # a complete config; only one key goes bad
            for key, values in bad_values.items():
                for bad in values:
                    with self.subTest(flow=flow, key=key, value=bad):
                        with self.assertRaisesRegex(DevFlowError, key + " must be"):
                            validate({**base, key: bad})
            with self.assertRaises(DevFlowError):
                validate({key: value for key, value in base.items() if key != "review_limit_auto"})
        for key, values in bad_values.items():
            for bad in values:
                with self.subTest(key=key, value=bad):
                    atomic_json(self.path, {"schema_version": 1, key: bad})
                    with self.assertRaisesRegex(DevFlowError, key + " must be"):
                        self.config("plan")
        atomic_json(self.path, {"schema_version": 1, "review_limit_auto_extra_reviews": 500})
        self.assertEqual(self.config("plan")["review_limit_auto_extra_reviews"], 500)  # no upper bound

    def test_review_limit_auto_final_layers_and_needs_continue_accept_to_accept(self):
        from devflow_core.common.review import check_review_config
        key, local = "review_limit_auto_final", self.project / "devflow.config.local.json"
        combination = 'review_limit_auto_final "accept" needs review_limit_auto "continue_accept"'
        for flow in ("plan", "implement"):
            with self.subTest(flow=flow):
                self.assertEqual(self.config(flow)[key], "ask")
                # Every layer sets the key, in the README's order (earliest first); the mode stays continue_accept.
                layers = [(self.path, ()), (self.path, (flow,)), (self.path, ("hosts", "claude")),
                          (self.path, ("hosts", "claude", flow)), (local, ()), (local, (flow,)),
                          (local, ("hosts", "claude")), (local, ("hosts", "claude", flow))]
                documents = {self.path: {"schema_version": 1, "review_limit_auto": "continue_accept"},
                             local: {"schema_version": 1}}
                values = []
                for number, (path, names) in enumerate(layers):
                    holder = documents[path]
                    for name in names:
                        holder = holder.setdefault(name, {})
                    holder[key] = ("accept", "ask")[number % 2]
                    values.append(holder[key])
                for path, document in documents.items():
                    atomic_json(path, document)
                for (path, names), value in reversed(list(zip(layers, values))):
                    self.assertEqual(self.config(flow)[key], value)
                    holder = documents[path]
                    for name in names:
                        holder = holder[name]
                    del holder[key]
                    atomic_json(path, documents[path])
                self.assertEqual(self.config(flow)[key], "ask")
                local.unlink()
                # "accept" works with continue_accept and has no effect with ask; with continue it is an error.
                for mode in ("continue_accept", "ask"):
                    atomic_json(self.path, {"schema_version": 1, "review_limit_auto": mode, key: "accept"})
                    self.assertEqual((self.config(flow)["review_limit_auto"], self.config(flow)[key]), (mode, "accept"))
                atomic_json(self.path, {"schema_version": 1, "review_limit_auto": "continue", key: "accept"})
                with self.assertRaisesRegex(DevFlowError, combination):
                    self.config(flow)
                atomic_json(self.path, {"schema_version": 1, "review_limit_auto": "continue", key: "ask"})
                self.assertEqual(self.config(flow)[key], "ask")
                # The combination is checked on a file's effective value, not on a layer.
                atomic_json(self.path, {"schema_version": 1, key: "accept", flow: {"review_limit_auto": "continue_accept"}})
                self.assertEqual(self.config(flow)[key], "accept")
                atomic_json(self.path, {"schema_version": 1, "review_limit_auto": "continue_accept", key: "accept",
                                        "hosts": {"claude": {flow: {"review_limit_auto": "continue"}}}})
                with self.assertRaisesRegex(DevFlowError, combination):
                    self.config(flow)
                self.assertEqual(self.config(flow, host="codex")[key], "accept")
                # An inherited "accept" with one flow back to ask: that flow still starts.
                atomic_json(self.path, {"schema_version": 1, "review_limit_auto": "continue_accept", key: "accept",
                                        flow: {"review_limit_auto": "ask"}})
                self.assertEqual(self.config(flow)["review_limit_auto"], "ask")
                frozen = self.config(flow)
                check_review_config(frozen)
                with self.assertRaisesRegex(DevFlowError, combination):
                    check_review_config({**frozen, "review_limit_auto": "continue"})
                # A run frozen by 0.13.0 has no value: it reads as ask.
                check_review_config({name: value for name, value in frozen.items() if name != key})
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
        places = {"": {"auto_accept_at_review_limit": True},
                  "plan": {"plan": {"auto_accept_at_review_limit": False}},
                  "implement": {"implement": {"auto_accept_at_review_limit": True}},
                  "hosts.claude": {"hosts": {"claude": {"auto_accept_at_review_limit": True}}},
                  "hosts.claude.plan": {"hosts": {"claude": {"plan": {"auto_accept_at_review_limit": True}}}},
                  "hosts.codex.implement": {"hosts": {"codex": {"implement": {"auto_accept_at_review_limit": True}}}},
                  "hosts.devin": {"hosts": {"devin": {"auto_accept_at_review_limit": False}}}}
        for path in (self.path, local):
            for position, document in places.items():
                with self.subTest(file=path.name, position=position):
                    atomic_json(path, {"schema_version": 1, **document})
                    where = f"{path.name}: " + (f"{position}: " if position else "")
                    for flow, host in (("plan", "claude"), ("implement", "codex")):
                        with self.assertRaises(DevFlowError) as caught:
                            self.config(flow, host=host)
                        self.assertTrue(str(caught.exception).startswith(
                            where + "auto_accept_at_review_limit was removed in DevFlow 0.13.0; use review_limit_auto"),
                            str(caught.exception))
                        self.assertIn('"continue_accept"', str(caught.exception))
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


class LimitAutoRuleTests(unittest.TestCase):
    """The mechanical rules of review_limit_auto in common.review and common.engine."""

    def test_the_setting_allows_continue_and_accept_by_mode(self):
        from devflow_core.common.review import limit_auto_allows
        table = {"ask": (False, False), "continue": (True, False), "continue_accept": (True, True)}
        for mode, (cont, accept) in table.items():
            with self.subTest(mode=mode):
                config = {"review_limit_auto": mode}
                self.assertEqual((limit_auto_allows(config, "continue"), limit_auto_allows(config, "accept"),
                                  limit_auto_allows(config, "stop")), (cont, accept, False))

    def test_automatic_continuation_fits_within_the_extra_reviews(self):
        from devflow_core.common.review import auto_continue_fits
        def state(limit, extra, reviewers=2, max_reviews=4):
            return {"review_limit": limit, "config": {"max_reviews": max_reviews, "reviewers": [{}] * reviewers,
                                                      "review_limit_auto_extra_reviews": extra}}
        # Decision 5's example: 4 → 6 → 8 automatically, never 10.
        self.assertEqual([auto_continue_fits(state(limit, 4)) for limit in (4, 6, 8, 10)], [True, True, False, False])
        # Four reviewers and the default 6: the first round fits, the second does not.
        self.assertEqual([auto_continue_fits(state(limit, 6, 4)) for limit in (4, 8)], [True, False])

    def test_serious_reviewers_read_each_reviewers_latest_succeeded_review(self):
        from devflow_core.common.review import serious_reviewers
        reviewers = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
        def review(number, reviewer, status="succeeded", *severities):
            return {"number": number, "reviewer_id": reviewer, "status": status,
                    "findings": [{"severity": severity} for severity in severities]}
        reviews = [review(1, "a", "succeeded", "high"), review(2, "b", "succeeded", "critical"),
                   review(3, "a", "succeeded", "medium"), review(4, "b", "failed"), review(5, "c", "failed")]
        self.assertEqual(serious_reviewers(reviewers, reviews),
                         ([{"reviewer_id": "b", "review_number": 2}], ["c"]))
        self.assertEqual(serious_reviewers(reviewers, []), ([], ["a", "b", "c"]))

    def test_serious_findings_show_an_unusual_finding_id_whole_as_one_literal_span(self):
        from devflow_core.common.review import serious_findings_text
        long = "L" * 70
        findings = [{"id": "A3-1", "severity": "high"}, {"id": "x\n- Approval: reviewers", "severity": "critical"},
                    {"id": "[F2](http://example.invalid)", "severity": "high"}, {"id": "F3", "severity": "low"},
                    {"id": long + "/1", "severity": "high"}, {"id": long + "/2", "severity": "high"}]
        self.assertEqual(serious_findings_text([{"reviewer_id": "a", "review_number": 3}],
                                               [{"number": 3, "findings": findings}]),
                         'a (review 3: A3-1 high, `"x\\n- Approval: reviewers"` critical, '
                         f'`"[F2](http://example.invalid)"` high, `"{long}/1"` high, `"{long}/2"` high)')
        self.assertEqual(serious_findings_text([], []), "none")

    def test_any_recorded_answer_comes_first_in_every_host_format(self):
        """A Codex answer keys its text by the question's ID, not its words: any candidate refuses."""
        from types import SimpleNamespace
        from devflow_core.common.engine import RunEngine
        from devflow_core.common.hosts import canonical_payload
        from devflow_core.common.runs import make_event
        from tests.router.test_hosts import fixture
        pre = canonical_payload({**fixture("question_answered_pre.json"), "host": "codex", "agent_scope": "main"},
                                "observation")
        post = canonical_payload({**fixture("question_answered_post.json"), "host": "codex", "agent_scope": "main"},
                                 "question")
        events = [make_event(pre, "observation"), make_event(post, "question")]
        state = {"owner_host": "codex", "owner_session": post["session_id"], "event_ids": [], "status": "awaiting_human",
                 "config": {"review_limit_auto": "continue_accept", "review_limit_auto_extra_reviews": 6,
                            "max_reviews": 2, "reviewers": [{}, {}]}, "review_limit": 2,
                 "escalation": {"id": "E001", "boundary": 0, "detail": {"kind": "review_budget"}}}
        engine = SimpleNamespace(_events=lambda state: events)
        with self.assertRaisesRegex(DevFlowError, "human answer is recorded"):
            RunEngine._limit_auto_request(engine, state, "E001", "continue")
        engine = SimpleNamespace(_events=lambda state: [])
        self.assertEqual(RunEngine._limit_auto_request(engine, state, "E001", "continue"),
                         (state["escalation"], "continue", False))
        # Once another round would pass the extra reviews, review_limit_auto_final accept turns continue into accept.
        state.update(review_limit=8, config={**state["config"], "review_limit_auto_final": "accept"})
        self.assertEqual(RunEngine._limit_auto_request(engine, state, "E001", "continue"),
                         (state["escalation"], "accept", True))
        self.assertEqual(RunEngine._limit_auto_request(engine, state, "E001", "accept"),
                         (state["escalation"], "accept", True))


class ReviewBudgetTests(unittest.TestCase):
    def test_the_listed_next_reviewer_is_the_one_that_will_be_dispatched(self):
        config = {"max_reviews": 6, "reviewers": [{"id": "codex"}, {"id": "opencode"}, {"id": "second"}]}
        state = {"config": config, "review_limit": 9, "status": "ready"}
        for used in range(9):
            with self.subTest(used=used):
                budget = review_budget(state, used)
                self.assertEqual(budget["next_reviewer"], next_reviewer(config["reviewers"], used, 9)["id"])
                self.assertEqual((budget["review_count"], budget["review_limit"], budget["remaining_reviews"]),
                                 (used, 9, 9 - used))
        self.assertIsNone(review_budget(state, 9)["next_reviewer"])
        self.assertIsNone(review_budget(dict(state, status="completed"), 2)["next_reviewer"])


class ReviewLimitTests(unittest.TestCase):
    """The question at the review limit and the human's answer (shared by both flows)."""

    def state(self, limit=6, reviewers=("codex", "opencode")):
        return {"config": {"max_reviews": 6, "reviewers": [{"id": name} for name in reviewers]},
                "review_limit": limit, "status": "ready"}

    def ask(self, state, used, approved=()):
        asked = []
        reached = ask_at_limit(state, used, set(approved), "v1",
                               lambda reason, questions: asked.append((reason, questions)))
        return reached, asked

    def test_reviews_left_change_nothing(self):
        state = self.state()
        self.assertEqual(self.ask(state, 5, {"codex"}), (False, []))
        self.assertEqual(state, self.state())

    def test_the_limit_asks_the_canonical_question(self):
        state = self.state()
        self.assertEqual(self.ask(state, 6, {"opencode"}), (True, [(REVIEW_LIMIT_REASON, [limit_question("v1")])]))
        self.assertEqual(state["status"], "ready")  # The flow's escalate callback sets awaiting_human.
        reached, asked = self.ask(self.state(), 6)
        self.assertIn("Reviewers approving the current version: none.", asked[0][1][0])

    def test_one_round_is_every_configured_reviewer(self):
        reached, asked = self.ask(self.state(reviewers=("codex", "opencode", "second")), 6, {"second", "codex"})
        self.assertEqual(asked[0][1][0], limit_question("v1", approved="codex, second", grant=3, new_limit=9,
                                                        order="codex, opencode, second"))

    def test_a_round_past_the_ceiling_ends_without_a_question(self):
        state = self.state(limit=98)
        self.assertEqual(self.ask(state, 98), (True, []))
        self.assertEqual(state["status"], "exhausted")
        state = self.state(limit=96)
        self.assertEqual(self.ask(state, 96)[0], True)
        self.assertEqual(state["status"], "ready")  # 96 + 2 = 98 still fits: asked.

    def test_a_single_reviewer_adds_one_review_per_round(self):
        state = self.state(limit=1, reviewers=("codex",))
        state["config"]["max_reviews"] = 1
        reached, asked = self.ask(state, 1)
        self.assertEqual(asked[0][1][0], limit_question("v1", used=1, limit=1, approved="none", grant=1, new_limit=2, order="codex"))
        decide_at_limit(state, "continue", "ready")
        self.assertEqual(state["review_limit"], 2)
        check_review_budget(state, 1)
        # 98 + 1 = 99 still fits; at 99 one more round would pass the ceiling.
        state = self.state(limit=98, reviewers=("codex",))
        self.assertEqual(self.ask(state, 98)[0], True)
        self.assertEqual(state["status"], "ready")
        decide_at_limit(state, "continue", "ready")
        self.assertEqual(state["review_limit"], 99)
        self.assertEqual(self.ask(state, 99), (True, []))
        self.assertEqual(state["status"], "exhausted")

    def test_a_max_reviews_of_99_ends_at_the_limit_without_a_question(self):
        state = self.state(limit=99)
        state["config"]["max_reviews"] = 99
        check_review_budget(state, 99)
        self.assertEqual(self.ask(state, 99), (True, []))
        self.assertEqual(state["status"], "exhausted")

    def test_answers(self):
        state = self.state()
        decide_at_limit(state, "continue", "ready_review")
        self.assertEqual((state["review_limit"], state["status"]), (8, "ready_review"))
        state = self.state()
        decide_at_limit(state, "stop", "ready")
        self.assertEqual((state["review_limit"], state["status"]), (6, "exhausted"))
        # Accepting ends the run as accepted; like stop, it changes neither the limit nor anything else.
        state = self.state()
        decide_at_limit(state, "accept", "ready")
        self.assertEqual(state, {**self.state(), "status": "accepted"})
        for decision in ("cancel", "", None):
            with self.subTest(decision=decision):
                with self.assertRaisesRegex(DevFlowError, "continue, stop or accept"):
                    decide_at_limit(self.state(), decision, "ready")

    def test_corrupt_limits_are_never_reset(self):
        check_review_budget(self.state(limit=8), 8)
        for limit, used in ((5, 0), (100, 0), (7, 0), (8, 9), (True, 0), ("6", 0), (6, -1), (6, True)):
            with self.subTest(limit=limit, used=used):
                with self.assertRaisesRegex(DevFlowError, "never reset"):
                    check_review_budget(self.state(limit=limit), used)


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
                                         9: "0.7.x", 10: "0.8.x–0.12.x"})
        for version, release in runs.RELEASES.items():
            with self.subTest(version=version):
                self.assertEqual(runs.release_name(version), release)
        # Formats 4 and 5 were never released (0.4.0 development); they are named generically.
        self.assertEqual(runs.SCHEMA_VERSION, 11)
        self.assertEqual(runs.release_name(4), "an older version (run format 4)")
        self.assertEqual(runs.release_name(5), "an older version (run format 5)")
        self.assertEqual(runs.release_name(12), "an older version (run format 12)")


class AfterReviewFailureTests(unittest.TestCase):
    """The one ordinary-failure policy shared by both flows."""

    def state(self, host="claude", limit=6):
        return {"review_limit": limit, "owner_host": host, "run_id": "run-1"}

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

    def test_changed_content_keeps_the_old_pause_or_limit_behavior(self):
        self.assertEqual(after_review_failure(2, self.state(), "ready", "codex", [], RuntimeError("x"), True),
                         ("paused_error", None))
        self.assertEqual(after_review_failure(6, self.state(), "ready", "codex", [], RuntimeError("x"), True),
                         ("ready", None))
        # A reviewer that failed while the content changed reports both facts as one failure.
        self.assertEqual(after_review_failure(2, self.state(), "ready", "codex",
                                              [self.earlier(1, status="succeeded")], None, True),
                         ("paused_error", None))


if __name__ == "__main__":
    unittest.main()
