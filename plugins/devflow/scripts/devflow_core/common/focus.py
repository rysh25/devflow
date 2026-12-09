"""Review focuses: documents that a reviewer's ``focus`` names, added after its instructions.

A focus is one Markdown document. The runner never interprets it. A run copies the
documents its reviewers use into its records at start, so later edits do not change it.
"""
from __future__ import annotations

from pathlib import Path
import re

from .errors import DevFlowError
from .git import run_git
from .paths import safe_name

#: The focus documents DevFlow ships.
BUNDLED = Path(__file__).with_name("focus")
FOCUS_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
#: Below the 30-second hook limit that Plan starts within.
GIT_TIMEOUT_SECONDS = 10


def validate_focus(value: object) -> None:
    """A reviewer's ``focus``: a list of focus names."""
    if not isinstance(value, list) or any(not isinstance(name, str) or not FOCUS_NAME.fullmatch(name)
                                          for name in value):
        raise DevFlowError("focus must be a list of lowercase focus names")


def validate_directory(value: object) -> None:
    """``focus_directory``: null, or one project-relative directory."""
    if value is not None and (not isinstance(value, str) or not value
                              or not all(safe_name(part) for part in value.split("/"))):
        raise DevFlowError("focus_directory must be null or a project-relative directory")


def focus_names(config: dict) -> list[str]:
    """Every focus the configured reviewers use, each once."""
    return sorted({name for reviewer in config["reviewers"] for name in reviewer.get("focus", [])})


def resolve(project: Path, config: dict) -> dict[str, bytes]:
    """The run records ``focus/<name>.md`` for the reviewers' focuses: the project's
    ``<focus_directory>/<name>.md`` when Git tracks it, otherwise the bundled document."""
    names = focus_names(config)
    directory = config.get("focus_directory")
    tracked = _tracked(project, directory) if names and directory else set()
    records = {}
    for name in names:
        relative = f"{directory}/{name}.md"
        path = Path(project) / relative if relative in tracked else BUNDLED / f"{name}.md"
        try:
            data = path.read_bytes()
            data.decode("utf-8")
        except FileNotFoundError:
            raise DevFlowError(f"Focus {name} has no document: neither a tracked "
                               f"{directory or '<focus_directory>'}/{name}.md nor a bundled focus") from None
        except (OSError, UnicodeError) as exc:
            raise DevFlowError(f"Cannot read focus {name} as UTF-8 text: {exc}") from exc
        records[f"focus/{name}.md"] = data
    return records


def texts(store, state: dict, reviewer: dict) -> tuple[str, ...]:
    """The reviewer's focus documents, from the run's verified records."""
    return tuple(store.record(state, f"focus/{name}.md").decode("utf-8") for name in reviewer.get("focus", []))


def _tracked(project: Path, directory: str) -> set[str]:
    """The paths Git tracks under ``directory``, relative to the project."""
    try:
        output = run_git(Path(project), "ls-files", "-z", "--", directory, timeout=GIT_TIMEOUT_SECONDS)
    except DevFlowError as exc:
        raise DevFlowError(f"focus_directory needs a Git project (set it to null to use only the "
                           f"bundled focuses): {exc}") from exc
    return set(output.decode("utf-8", "surrogateescape").split("\0")) - {""}
