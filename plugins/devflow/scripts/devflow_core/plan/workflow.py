"""The plan workflow: statuses and how runs start and move."""
from __future__ import annotations

from pathlib import Path
import re

from ..common.errors import DevFlowError, UsageError
from ..common.hosts import host_profile
from ..common.review import (after_failed_review, check_limit_auto_names, check_review_budget,
                             check_review_config, review_budget)
from ..common.runs import TERMINAL, RunStore
from ..common.settings import SettingsDocument
from ..common.storage import json_bytes, now
from ..common.operations import flow_requested, public_command
from ..common.startup import apply_startup, parse_start
from ..common.workflow import Workflow
from .commands import COMMANDS
from .config import interview_auto

STACKED_COMMAND = re.compile(r"(?:\A|\n)\s*/[A-Za-z][A-Za-z0-9_:-]*(?:\s|\Z)")


def interview_marker(host: str, payload: dict) -> dict:
    """Where the interview starts, in the form the host's interview reader needs."""
    from .transcript import transcript_marker
    kind = host_profile(host).interview
    if kind == "transcript":
        return transcript_marker(payload.get("transcript_path"))
    if kind == "conversation_api":
        return {"host": host, "session_id": payload["session_id"], "turn_id": payload.get("turn_id")}
    return transcript_marker(None)  # Hook records only.


class PlanWorkflow(Workflow):
    commands = COMMANDS
    name = "plan"
    statuses = frozenset({"interview", "planning", "ready", "reviewing", "awaiting_revision",
                          "awaiting_human", "paused_error"}) | TERMINAL
    inflight_statuses = frozenset({"reviewing"})
    state_fields = frozenset({"config", "review_count", "review_limit", "plan_version", "plan_hash", "current_plan",
                              "passes", "transcript_marker", "resolved_escalations", "last_error", "last_review",
                              "final_plan_reviewed", "publication"})
    guidance = ("Planning does not change the project: write runner input files only to the run's draft "
                "directory and leave source and documents unchanged. Ask the human from this conversation.")

    def normalize_args(self, raw: str, project: Path | None = None) -> str:
        request = raw.strip() if isinstance(raw, str) else ""
        if not request:
            raise UsageError("Use /devflow:plan followed by the original planning request.")
        # A slash-starting path with additional '/' is not interpreted as a skill.
        if STACKED_COMMAND.search(request):
            raise UsageError("Start one workflow with one explicit command, not stacked skills.")
        return request

    def build_start(self, project: Path, pending: dict, options: dict,
                    scratch: Path, *, project_config: dict) -> tuple[dict, dict[str, bytes]]:
        # Plan starts inside the prompt hook and has no extra start options; ``options`` is unused.
        from .config import validate_config
        payload = pending["event"]["payload"]
        prompt = payload["prompt"]
        # Keep the request byte-exact apart from the command itself.
        host = payload["host"]
        if host == "codex" and (not isinstance(payload.get("turn_id"), str) or not payload["turn_id"]):
            raise UsageError("Codex Plan requires the actual start turn ID from its hook; do not guess")
        startup = parse_start(public_command(prompt, host)[1], "plan")
        request = startup.body
        config = validate_config(apply_startup(project_config, startup))
        from ..common.focus import resolve
        focus = resolve(project, config)
        fields = {
            "status": "interview", "review_count": 0, "review_limit": config["max_reviews"],
            "plan_version": None, "plan_hash": None,
            "current_plan": None, "passes": [], "config": config,
            "transcript_marker": interview_marker(host, payload),
            "resolved_escalations": [], "last_error": None, "last_review": None,
            "final_plan_reviewed": False, "escalation": None,
            "publication": {"status": "pending" if config["publish"]["enabled"] else "disabled"},
        }
        artifacts = {
            "request.json": json_bytes({"schema_version": 1, "raw_prompt": prompt, "request": request,
                                        "source": host + " UserPromptSubmit", "session_id": payload["session_id"]}),
            "config.json": json_bytes(config),
            **focus,
        }
        return fields, artifacts

    def check_state(self, state: dict) -> None:
        check_review_config(state["config"])
        check_review_budget(state, state["review_count"])
        check_limit_auto_names(state, self.escalation_id_pattern)

    #: Plan question IDs are ``uuid4().hex`` (``engine._escalate``).
    escalation_id_pattern = "[0-9a-f]{32}"

    def limit_auto_question(self, state: dict, escalation_id: str) -> str:
        return f"escalations/{escalation_id}.json"

    def can_transfer(self, state: dict, session: str) -> str | None:
        unsealed = "interview.json" not in state["artifacts"]
        if unsealed and state["status"] not in TERMINAL and state["owner_session"] != session:
            host_name = host_profile(state["owner_host"]).label
            return f"An unsealed interview must resume its original {host_name} session so its transcript remains complete."
        return None

    def on_transfer(self, state: dict) -> None:
        if state["status"] == "paused_error":
            # At the review limit, the next review request asks the human.
            state["status"] = "ready"

    def on_recover(self, store, state: dict) -> None:
        from ..common.reviewers import review_tokens
        number = state["review_count"]
        state["status"] = after_failed_review(number, state, "ready")
        inflight = state["inflight"]
        reviewer = next(r for r in state["config"]["reviewers"] if r["id"] == inflight["reviewer_id"])
        state["last_error"] = {"review_number": number, "provider": inflight["reviewer_id"],
                               "plan_hash": inflight["target"], "message": "Operator confirmed the interrupted "
                               "reviewer process is stopped; attempt remains consumed.",
                               # The human confirmed the process stopped: its output no longer grows.
                               "started_at": inflight["started_at"], "finished_at": now(),
                               "tokens": review_tokens(reviewer, store.run_dir(state["run_id"]) / "review-processes"
                                                       / f"{number:02d}"),
                               "plan_version": state["plan_version"]}
        store.stage(state, f"reviews/{number:02d}/recovery.json", json_bytes(state["last_error"]))

    def context_fields(self, state: dict, run_dir: Path) -> dict:
        budget = self.summary(state)
        return {"review_count": budget["review_count"], "next_reviewer": budget["next_reviewer"],
                "plan_hash": state["plan_hash"],
                "current_plan": str(run_dir / state["current_plan"]) if state["current_plan"] else None,
                "interview_skill": state["config"]["grill_skill"],
                "interview_auto": interview_auto(state["config"]),
                **self.flow_marker(RunStore(Path(state["project"]), self, host=state["owner_host"]), state)}

    def flow_marker(self, store, state: dict) -> dict:
        """``continues_to_implement``: whether the human started this run with the flow command,
        read from its digest-checked ``request.json``. A record that does not verify gives
        ``None`` and ``flow_marker_error`` instead of failing status, context or doctor."""
        try:
            return {"continues_to_implement": flow_requested(store.record_json(state, "request.json"),
                                                             state["owner_host"])}
        except (DevFlowError, KeyError, TypeError, AttributeError) as exc:
            return {"continues_to_implement": None,
                    "flow_marker_error": f"Whether this run continues to Implement cannot be verified: {exc}"}

    def summary(self, state: dict) -> dict:
        return {**review_budget(state, state["review_count"]),
                "publication": state["publication"]}

    def review_summary_source(self, store, state: dict) -> dict:
        from .engine import summary_source
        return summary_source(store, state)

    def frozen_config(self, state: dict) -> dict:
        return state["config"]

    def load_config(self, documents: tuple[SettingsDocument, ...]) -> dict:
        from .config import load_config
        return load_config(documents, self)

    def doctor(self, project: Path, config: dict, *, host: str, frozen: bool = False) -> dict:
        from .interview import inspect_interview_skill
        from ..common.hosts.codex import diagnose_conversation
        if not frozen:
            from ..common.focus import resolve
            resolve(project, config)
        inspection = inspect_interview_skill(project, config["grill_skill"], host=host)
        return {"interview_skill": inspection, "ready": inspection["static_ready"],
                **({"conversation_api": diagnose_conversation(project)}
                   if host_profile(host).interview == "conversation_api" else {}),
                "warnings": ([] if inspection["static_ready"] else
                             ["Planning interview skill " + inspection["configured_name"] + ": " + inspection["reason"]])
                            + ["Interview skill callability is not runtime-verified; static metadata cannot "
                               "establish effective permissions or skillOverrides"]}

    def engine(self, project: Path, session: str | None = None, *, host: str):
        from .engine import Engine
        return Engine(project, session=session, host=host)


WORKFLOW = PlanWorkflow()
