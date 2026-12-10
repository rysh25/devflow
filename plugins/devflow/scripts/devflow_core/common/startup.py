"""Explicit startup overrides; no dialogue and no persisted second source."""
import copy
from dataclasses import dataclass
import re

from .arguments import Parser
from .errors import UsageError
from .review import end_stage, every_round
from .settings import INTERVIEW_AUTO_MODES, REVIEWER_KINDS, validate_reviewer, validate_reviewers

# How --review-rounds is written: ASCII digits only, with no sign or leading zero.
REVIEW_ROUNDS_TEXT = re.compile(r"[1-9][0-9]?")


@dataclass(frozen=True)
class Startup:
    body: str
    reviewers: tuple[tuple[str, str, str], ...] = ()
    review_rounds: int | None = None
    interview_auto: str | None = None


def _review_rounds(values: list[str] | None) -> int | None:
    if not values:
        return None
    if len(values) > 1:
        raise UsageError("--review-rounds may be given only once")
    if not REVIEW_ROUNDS_TEXT.fullmatch(values[0]):
        raise UsageError("--review-rounds takes an integer from 1 to 99")
    return int(values[0])


def _interview_auto(values: list[str] | None) -> str | None:
    if not values:
        return None
    if len(values) > 1:
        raise UsageError("--interview-auto may be given only once")
    if values[0] not in INTERVIEW_AUTO_MODES:
        raise UsageError("--interview-auto takes ask or recommended")
    return values[0]


def parse_start(raw: str, workflow: str = "plan") -> Startup:
    """Parse the startup options of a human start command. ``workflow`` is the
    workflow it starts (``plan`` for a flow command): Plan-only options fail elsewhere."""
    remainder = raw.lstrip()
    if not remainder.startswith("--"):
        return Startup(remainder)
    boundary = re.search(r"(?<!\S)--(?=\s|$)", remainder)
    tokens = remainder[:boundary.start() if boundary else len(remainder)].split()
    # The Plan-only error comes first: also when the value or the -- is missing, or the value is wrong.
    if workflow != "plan" and any(token == "--interview-auto" or token.startswith("--interview-auto=")
                                  for token in tokens):
        raise UsageError("--interview-auto applies only to /devflow:plan and /devflow:flow")
    if boundary is None:
        raise UsageError("Startup options require a standalone -- before the request or plan path")
    parser = Parser(prog="devflow startup", add_help=False, allow_abbrev=False)
    parser.add_argument("--reviewer", nargs=3, action="append", metavar=("AGENT", "MODEL", "EFFORT"))
    parser.add_argument("--review-rounds", action="append", metavar="N")
    parser.add_argument("--interview-auto", action="append", metavar="MODE")
    args = parser.parse_args(tokens)
    for kind, model, effort in args.reviewer or []:
        if "'" in model or "'" in effort:
            raise UsageError("Startup model and effort must be names without quotes")
        validate_reviewer({"id": kind, "kind": kind, "command": [kind], "model": model,
                           "effort": effort, "timeout_seconds": 1800})
    return Startup(remainder[boundary.end():].lstrip(), tuple(tuple(row) for row in args.reviewer or []),
                   _review_rounds(args.review_rounds), _interview_auto(args.interview_auto))


def apply_startup(config: dict, startup: Startup) -> dict:
    """Apply --review-rounds, --reviewer and --interview-auto to the effective settings,
    then check the reviewer list against the resulting rounds."""
    if not startup.reviewers and startup.review_rounds is None and startup.interview_auto is None:
        return config
    result = copy.deepcopy(config)
    if startup.interview_auto is not None:
        result["interview_auto"] = startup.interview_auto
    if startup.review_rounds is not None:
        result["review_rounds"] = startup.review_rounds
    if startup.reviewers:
        result["reviewers"] = _replacement_reviewers(config, startup.reviewers)
    result["reviewers"] = validate_reviewers(result["reviewers"], result["review_rounds"])
    return result


def _replacement_reviewers(config: dict, rows: tuple[tuple[str, str, str], ...]) -> list:
    """The every-round reviewers from --reviewer rows, then the configured end-stage
    reviewers unchanged. Command and timeout come from the same kind's configured
    every-round reviewers when they all agree; a replacement's ID skips an end-stage
    reviewer's ID."""
    from .reviewers import CLIS
    kept = end_stage(config["reviewers"])
    taken = {row["id"] for row in kept}
    reviewers, counts = [], {}
    for kind, model, effort in rows:
        if kind not in REVIEWER_KINDS:
            raise UsageError("Unknown reviewer kind: " + kind)
        candidates = [row for row in every_round(config["reviewers"]) if row["kind"] == kind]
        if candidates:
            candidate = candidates[0]
            if any((row["command"], row["timeout_seconds"]) !=
                   (candidate["command"], candidate["timeout_seconds"]) for row in candidates[1:]):
                raise UsageError("Reviewer command/timeout is ambiguous for " + kind)
            command, timeout = candidate["command"], candidate["timeout_seconds"]
        else:
            command, timeout = list(CLIS[kind].command), 1800
        identifier = None
        while identifier is None or identifier in taken:
            counts[kind] = counts.get(kind, 0) + 1
            identifier = kind + (f"-{counts[kind]}" if counts[kind] > 1 else "")
        taken.add(identifier)
        reviewers.append({"id": identifier, "kind": kind, "model": model, "effort": effort,
                          "command": copy.deepcopy(command), "timeout_seconds": timeout})
    return reviewers + copy.deepcopy(kept)
