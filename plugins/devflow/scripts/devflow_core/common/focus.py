"""The documents added after a reviewer's instructions: the design balance document and
the focuses that a reviewer's ``focus`` names.

Each is one Markdown document. The runner never interprets it. A run copies the
documents it uses into its records at start, so later edits do not change it.
"""
from __future__ import annotations

from pathlib import Path
import re

from .errors import DevFlowError
from .git import run_git
from .paths import safe_name
from .storage import within

#: The focus documents DevFlow ships.
BUNDLED = Path(__file__).with_name("focus")
FOCUS_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
#: The bundled design balance document; a project's ``design_balance`` setting replaces it.
DESIGN_BALANCE = Path(__file__).with_name("design-balance.md")
#: The largest instruction document a reviewer's input takes.
MAX_DOCUMENT_BYTES = 262144
#: Below the 30-second hook limit that Plan starts within.
GIT_TIMEOUT_SECONDS = 10


def validate_focus(value: object) -> None:
    """A reviewer's ``focus``: a list of focus names."""
    if not isinstance(value, list) or any(not isinstance(name, str) or not FOCUS_NAME.fullmatch(name)
                                          for name in value):
        raise DevFlowError("focus must be a list of lowercase focus names")


def validate_directory(value: object) -> None:
    """``focus_directory``: null, or one project-relative directory."""
    if not _relative(value):
        raise DevFlowError("focus_directory must be null or a project-relative directory")


def validate_design_balance(value: object) -> None:
    """``design_balance``: null, or one project-relative file."""
    if not _relative(value):
        raise DevFlowError("design_balance must be null or a project-relative file")


def _relative(value: object) -> bool:
    return value is None or (isinstance(value, str) and bool(value)
                             and all(safe_name(part) for part in value.split("/")))


def focus_names(config: dict) -> list[str]:
    """Every focus the configured reviewers use, each once."""
    return sorted({name for reviewer in config["reviewers"] for name in reviewer.get("focus", [])})


def resolve(project: Path, config: dict) -> dict[str, bytes]:
    """The run records ``focus/<name>.md`` for the reviewers' focuses: the project's
    ``<focus_directory>/<name>.md`` when Git tracks it, otherwise the bundled document."""
    names = focus_names(config)
    directory = config.get("focus_directory")
    tracked = set(_ls_files(project, "focus_directory", directory)) if names and directory else set()
    records = {}
    for name in names:
        relative = f"{directory}/{name}.md"
        path = Path(project) / relative if relative in tracked else BUNDLED / f"{name}.md"
        try:
            records[f"focus/{name}.md"] = _utf8(path, f"focus {name}")
        except FileNotFoundError:
            raise DevFlowError(f"Focus {name} has no document: neither a tracked "
                               f"{directory or '<focus_directory>'}/{name}.md nor a bundled focus") from None
    return records


def resolve_design_balance(project: Path, config: dict) -> dict[str, bytes]:
    """The run record ``design-balance.md``: the bundled document, or the project file that
    ``design_balance`` names, which must be a regular file Git tracks inside the project."""
    relative = config.get("design_balance")
    if relative is None:
        return {"design-balance.md": _utf8(DESIGN_BALANCE, "the bundled design balance document")}
    where = f"design_balance {relative}"
    modes = [entry.split(" ", 1)[0] for entry in _ls_files(project, where, relative, "-s")
             if entry.split("\t", 1)[-1] == relative]
    if modes not in (["100644"], ["100755"]):
        raise DevFlowError(f"{where} must be a regular file that Git tracks")
    try:
        path = within(Path(project) / relative, Path(project))
        if not path.is_file():
            raise DevFlowError("not a regular file")
        if path.stat().st_size > MAX_DOCUMENT_BYTES:
            raise DevFlowError(f"larger than {MAX_DOCUMENT_BYTES} bytes")
        data = _utf8(path, where)
    except (DevFlowError, OSError) as exc:
        raise DevFlowError(f"Cannot use {where}: {exc}") from exc
    return {"design-balance.md": data}


def texts(store, state: dict, reviewer: dict) -> tuple[str, ...]:
    """The reviewer's focus documents, from the run's verified records."""
    return tuple(store.record(state, f"focus/{name}.md").decode("utf-8") for name in reviewer.get("focus", []))


def design_balance_text(store, state: dict) -> str:
    """The run's design balance document, from its verified record."""
    return store.record(state, "design-balance.md").decode("utf-8")


def _ls_files(project: Path, setting: str, path: str, *options: str) -> list[str]:
    """``git ls-files`` entries under ``path``; ``setting`` names the setting (and path) in errors."""
    try:
        output = run_git(Path(project), "ls-files", "-z", *options, "--", path, timeout=GIT_TIMEOUT_SECONDS)
    except DevFlowError as exc:
        raise DevFlowError(f"{setting} needs a Git project (set it to null to use only the "
                           f"bundled documents): {exc}") from exc
    return [entry for entry in output.decode("utf-8", "surrogateescape").split("\0") if entry]


def _utf8(path: Path, what: str) -> bytes:
    """The bytes of ``path``, when they are UTF-8 text; a missing file raises FileNotFoundError."""
    try:
        data = path.read_bytes()
        data.decode("utf-8")
    except FileNotFoundError:
        raise
    except (OSError, UnicodeError) as exc:
        raise DevFlowError(f"Cannot read {what} as UTF-8 text: {exc}") from exc
    return data
