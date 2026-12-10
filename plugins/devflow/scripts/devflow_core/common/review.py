"""Shared review rounds, approval and verdict mechanics; domain policy remains in each flow."""
import re
from typing import Callable, Collection

from .errors import DevFlowError, ProcessCleanupError, ReviewerError, shown_name
from .hosts import host_profile
from .runs import TERMINAL

# The ceiling of one run's total reviews (review_rounds times the every-round
# reviewers, plus the end-stage reviewers): review records use two-digit numbers (reviews/NN).
TOTAL_REVIEW_CEILING = 99
# The kind of the human question opened when the rounds are used up (escalation detail).
REVIEW_BUDGET = "review_budget"
REVIEW_LIMIT_REASON = "The review rounds are used up without the rounds ending"
REVIEW_LIMIT_QUESTION = ("Review rounds used up: all {rounds} rounds ({reviews} reviews). "
                         "Every-round reviewers approving the current version: {approved}. "
                         "Choose one: (1) continue with one more round (next reviewers in order: {order}); "
                         "(2) stop and end the run as exhausted (no end-stage review); "
                         "(3) accept the current version ({version}), run the end stage ({end}) and end the run as "
                         "accepted (accepted by the human, not approved by every reviewer).")
#: The answers to the review limit question, in the order it lists them.
LIMIT_DECISIONS = ("continue", "stop", "accept")
#: ``last_error`` gains this prefix when one reviewer fails twice in a row.
REPEATED_FAILURE_REASON = ("Reviewer {reviewer} failed in reviews {previous} and {current} in a row; "
                           "fix the cause (for example sign-in, a usage limit or Devin's directory trust), "
                           "then use {resume} {run_id}.")
# Field names in a rejected response come from the model: show a bounded,
# escaped, deterministic selection.
SHOWN_FIELD_NAMES = 8
#: The values of the review round settings and of a reviewer's ``when``.
ROUNDS_END_WHEN = ("approved", "no_critical_high")
ON_REVIEW_LIMIT = ("ask", "accept")
WHEN = ("every_round", "end")
#: The run's ending status for each way the rounds ended.
END_STATUS = {"approved": "completed", "no_critical_high": "completed", "accepted": "accepted",
              "auto_accepted": "auto_accepted"}


def every_round(reviewers: list) -> list:
    """The reviewers of each round, in configured order."""
    return [reviewer for reviewer in reviewers if reviewer.get("when", "every_round") == "every_round"]


def end_stage(reviewers: list) -> list:
    """The reviewers who review once each after the rounds end, in configured order."""
    return [reviewer for reviewer in reviewers if reviewer.get("when") == "end"]


def check_rounds(config: dict) -> None:
    """The review round settings of an effective configuration (AD5)."""
    rounds = config.get("review_rounds")
    if type(rounds) is not int or rounds < 1:
        raise DevFlowError("review_rounds must be an integer of at least 1")
    if config.get("rounds_end_when") not in ROUNDS_END_WHEN or type(config.get("rounds_end_when")) is not str:
        raise DevFlowError('rounds_end_when must be "approved" or "no_critical_high"')
    if config.get("on_review_limit") not in ON_REVIEW_LIMIT or type(config.get("on_review_limit")) is not str:
        raise DevFlowError('on_review_limit must be "ask" or "accept"')


def check_total(reviewers: list, rounds: int) -> None:
    """At least one every-round reviewer, and every review the settings allow fits the ceiling."""
    count = len(every_round(reviewers))
    if not count:
        raise DevFlowError('Configure at least one reviewer whose when is "every_round"')
    if rounds * count + len(end_stage(reviewers)) > TOTAL_REVIEW_CEILING:
        raise DevFlowError(f"review_rounds times the every-round reviewers, plus the end-stage reviewers, "
                           f"must be at most {TOTAL_REVIEW_CEILING}")


def schedule(state: dict, used: int) -> tuple[str, dict | None]:
    """What comes after ``used`` reviews — the one place that orders reviews:
    ``("review", reviewer)``, ``("limit", None)`` (the rounds are used up) or
    ``("done", None)`` (the rounds and the end stage are over)."""
    reviewers = state["config"]["reviewers"]
    rounds, ended = every_round(reviewers), state["rounds_end"]
    if ended is None:
        if used < state["review_rounds"] * len(rounds):
            return "review", rounds[used % len(rounds)]
        return "limit", None
    end = end_stage(reviewers)
    index = used - ended["review_count"]
    return ("review", end[index]) if index < len(end) else ("done", None)


def next_reviewer(state: dict, used: int) -> dict | None:
    """The reviewer the next review request runs, or None (the request handles the
    limit or the end and starts no reviewer)."""
    return schedule(state, used)[1]


def end_rounds(state: dict, reason: str, used: int, version: str) -> None:
    state["rounds_end"] = {"reason": reason, "review_count": used, "version": version}


def close_rounds(state: dict, used: int, version: str, approved: Collection[str],
                 round_findings: Callable[[int], list | None]) -> None:
    """After a succeeded review within the rounds: end them when every every-round
    reviewer approves ``version``, or, with rounds_end_when no_critical_high, when this
    review ends a round whose reviews all succeeded without a critical or high finding.
    ``round_findings(number)`` gives a review's findings, or None when it did not succeed."""
    if state["rounds_end"] is not None:
        return
    rounds = every_round(state["config"]["reviewers"])
    if all(reviewer["id"] in approved for reviewer in rounds):
        end_rounds(state, "approved", used, version)
    elif state["config"]["rounds_end_when"] == "no_critical_high" and used % len(rounds) == 0:
        reviews = [round_findings(number) for number in range(used - len(rounds) + 1, used + 1)]
        if all(findings is not None and not any(f["severity"] in ("critical", "high") for f in findings)
               for findings in reviews):
            end_rounds(state, "no_critical_high", used, version)


def code_span(text: str) -> str:
    """``text`` as one CommonMark code span, so a path's commas, brackets or asterisks
    never read as separators or formatting: fenced by one backtick more than its longest
    backtick run, padded with a space when it starts or ends with a backtick."""
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def all_approved(reviewers: list, approvals: dict, artifact_digest: str) -> bool:
    return bool(reviewers) and all(approvals.get(r["id"]) == artifact_digest for r in reviewers)


def after_review_failure(used: int, state: dict, ready_status: str, reviewer_id: str,
                         earlier: list[dict], review_error: BaseException | None,
                         content_changed: bool) -> tuple[str, str | None]:
    """The status after a review that failed or was interrupted, and the reason the
    human should see, if one applies.

    ``used`` is the review's number after the attempt was reserved (the count of
    attempts used); ``earlier`` the reviews before it, each holding ``number``,
    ``reviewer_id`` and ``status`` (``succeeded``, ``failed`` or, for an
    interrupted review left dispatched, ``dispatched``); ``review_error`` the
    exception the reviewer execution raised (``None`` when it succeeded); and
    ``content_changed`` whether the runner's own check after the review found
    the reviewed content changed.

    In order: a ``ProcessCleanupError`` from the reviewer execution (a child may
    still run) and a content change pause as ``paused_error``, also at the limit; when no review remains the status is ``ready_status``
    (the next review request asks the human or ends the run); otherwise, when the
    reviewer's own most recent earlier review also failed, it pauses as
    ``paused_error`` with ``REPEATED_FAILURE_REASON`` — a recovered review's
    record reads ``failed``, so it counts — and any other failure returns
    ``ready_status`` so the next reviewer runs (an end-stage reviewer reviews once,
    so its failure always moves on). Returns ``(status, reason)``.
    """
    if isinstance(review_error, ProcessCleanupError) or content_changed:
        return "paused_error", None
    if schedule(state, used)[0] != "review":
        return ready_status, None
    for round_ in reversed(earlier):
        if round_["reviewer_id"] == reviewer_id:
            if round_["status"] == "failed":
                return "paused_error", REPEATED_FAILURE_REASON.format(
                    reviewer=reviewer_id, previous=round_["number"], current=used,
                    resume=host_profile(state["owner_host"]).command_prefix + "resume",
                    run_id=state["run_id"])
            break
    return ready_status, None


def at_limit(state: dict, used: int, approved: Collection[str], version: str,
             escalate: Callable[[str, list[str]], None]) -> None:
    """When the rounds are used up; the request that handles it starts no reviewer.
    With on_review_limit accept, end the rounds as ``auto_accepted`` (the end stage
    follows with the next request). With ask, end the run as exhausted when one more
    round would pass the ceiling, otherwise open the review_budget question.
    ``approved`` holds the reviewers approving the current version, named by ``version``."""
    config = state["config"]
    if config["on_review_limit"] == "accept":
        end_rounds(state, "auto_accepted", used, version)
        return
    rounds, end = every_round(config["reviewers"]), end_stage(config["reviewers"])
    if (state["review_rounds"] + 1) * len(rounds) + len(end) > TOTAL_REVIEW_CEILING:
        state["status"] = "exhausted"
        return
    approving = [reviewer["id"] for reviewer in rounds if reviewer["id"] in approved]
    escalate(REVIEW_LIMIT_REASON, [REVIEW_LIMIT_QUESTION.format(
        rounds=state["review_rounds"], reviews=used,
        approved=", ".join(approving) or "none", order=", ".join(r["id"] for r in rounds), version=version,
        end=", ".join(r["id"] for r in end) or "no end stage")])


def decide_at_limit(state: dict, decision: str, return_status: str, used: int, version: str) -> None:
    """Apply an answer to the review_budget question: continue adds one round and
    returns to ``return_status``; stop ends as exhausted; accept ends the rounds as
    ``accepted`` and returns to ``return_status`` for the end stage."""
    if decision == "continue":
        state["review_rounds"] += 1
        state["status"] = return_status
    elif decision == "stop":
        state["status"] = "exhausted"
    elif decision == "accept":
        end_rounds(state, "accepted", used, version)
        state["status"] = return_status
    else:
        raise DevFlowError("The review limit question takes continue, stop or accept")


VERDICTS = ("pass", "changes_required", "human_required")


def _field_names(names: list[str]) -> str:
    if not names:
        return "none"
    shown = [shown_name(name) for name in names[:SHOWN_FIELD_NAMES]]
    if len(names) > SHOWN_FIELD_NAMES:
        shown.append(f"and {len(names) - SHOWN_FIELD_NAMES} more")
    return ", ".join(shown)


def check_fields(value: object, expected: set[str] | frozenset[str], label: str) -> None:
    """Require exactly the expected keys, naming the missing and unknown ones."""
    if not isinstance(value, dict):
        raise ReviewerError(f"{label} must be a JSON object")
    actual = set(value)
    missing, unknown = sorted(expected - actual), sorted(actual - expected)
    if missing or unknown:
        raise ReviewerError(f"{label} has missing or unknown fields "
                            f"(missing: {_field_names(missing)}; unknown: {_field_names(unknown)})")


def check_verdict(verdict: str, findings: list, questions: list) -> None:
    """Cross-field rules every review shares, whatever its finding fields."""
    if verdict not in VERDICTS:
        raise ReviewerError("Unsupported review verdict")
    human = bool(questions) or any(finding["requires_human"] for finding in findings)
    if verdict == "pass" and (findings or questions):
        raise ReviewerError("A pass cannot contain findings or questions")
    if verdict == "changes_required" and (not findings or human):
        raise ReviewerError("changes_required needs findings and cannot include human decisions")
    if verdict == "human_required" and not questions:
        raise ReviewerError("human_required needs at least one explicit human question")


def check_review_config(config: object) -> None:
    """The review settings a run's frozen configuration must keep (for any workflow)."""
    if not isinstance(config, dict):
        raise DevFlowError("Frozen run configuration must be an object")
    check_rounds(config)
    reviewers = config.get("reviewers")
    if (not isinstance(reviewers, list) or not reviewers
            or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in reviewers)):
        raise DevFlowError("Frozen run configuration has no valid reviewers")
    check_total(reviewers, config["review_rounds"])


def check_review_budget(state: dict, used: object) -> None:
    """The run's rounds start at review_rounds and grow one at a time within the ceiling;
    the reviews used never pass the rounds plus the end stage; the rounds' end lies within
    them, and an ending status matches how the rounds ended."""
    config = state["config"]
    rounds, ended = state["review_rounds"], state["rounds_end"]
    count, end = len(every_round(config["reviewers"])), len(end_stage(config["reviewers"]))
    valid = (type(rounds) is int and config["review_rounds"] <= rounds
             and rounds * count + end <= TOTAL_REVIEW_CEILING
             and type(used) is int and 0 <= used <= rounds * count + end)
    if valid and ended is not None:
        valid = (isinstance(ended, dict) and set(ended) == {"reason", "review_count", "version"}
                 and ended["reason"] in END_STATUS and type(ended["review_count"]) is int
                 and isinstance(ended["version"], str)
                 and 0 <= ended["review_count"] <= rounds * count and 0 <= used - ended["review_count"] <= end)
    if valid and state["status"] in ("completed", "accepted", "auto_accepted"):
        valid = ended is not None and END_STATUS[ended["reason"]] == state["status"]
    if valid and (ended or {}).get("reason") == "auto_accepted":
        valid = config["on_review_limit"] == "accept"
    if not valid:
        raise DevFlowError("Incompatible/corrupt run state; never reset the review count")


def review_budget(state: dict, used: int) -> dict:
    """Reviews and rounds used, how the rounds ended, and who reviews next (none when
    a question or the end comes first, or once finished)."""
    upcoming = next_reviewer(state, used) if state["status"] not in TERMINAL else None
    return {"review_count": used, "review_rounds": state["review_rounds"], "rounds_end": state["rounds_end"],
            "next_reviewer": upcoming["id"] if upcoming else None}
