"""Hermes adapter: hooks, commands and the host seams house-style needs.

This module is the only place that knows about Hermes. The behaviour lives in
``house_style_core``; here we only answer five questions the core cannot: which
repository the user is working in, what a tool wrote, how to read a file the host
cannot see, who redacts, and who makes the model call.

It is declared with the Hermes Python plugin SDK, and everything it uses comes from the
call being served: redaction, the model, tool calls and the data folder from its services,
the working directory from its session. No other Hermes module is imported, and no private
seam is used or fallen back to.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from hermes_sdk import CommandContext, HookContext, Plugin, session, tool

from house_style_core import distill, parse_patch
from house_style_core.engine import Block, Engine
from house_style_core.gitio import find_repo_root, relative_to_root

logger = logging.getLogger(__name__)

#: File tools whose writes are captured.
CAPTURE_TOOLS = ("write_file", "patch")

#: Seconds between background classification passes for one repository.
SCAN_MIN_INTERVAL = 30.0

#: Timeout for the distillation call (a reasoning model needs room).
LEARN_TIMEOUT = 180.0

#: Output budget for the distillation call; hidden reasoning spends part of it.
LEARN_MAX_TOKENS = 2048

#: A write whose result is not one of these did not land.
OK_STATUSES = ("", "ok", "success", "completed")

#: Line ceiling for a read through the tool surface (the ``read_file`` default).
TOOL_READ_LINES = 2000

plugin = Plugin()

#: The SDK context of the Hermes call being served; None outside one.
_CALL: ContextVar[Any] = ContextVar("house_style_call", default=None)

_engine: Engine | None = None
_engine_lock = threading.Lock()
_last_scan: dict[str, float] = {}

#: The working directory each session reported when it started. A ``post_tool_call``
#: hook can run without the session's own context, where the session then answers
#: with something other than the session's directory;
#: remembering what the session itself reported keeps capture keyed the same way the
#: commands are.
_session_cwds: dict[str, str] = {}

#: Working directory each backend task reported, keyed by task id.
_task_cwds: dict[str, str] = {}

#: Last remote-read failure, so status can say what the host answered.
_last_read_error: str = ""


# ---------------------------------------------------------------------------
# host seams — the SDK call being served
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _serving(call: Any) -> Iterator[None]:
    """Use this call's services and session for everything inside."""
    token = _CALL.set(call)
    try:
        yield
    finally:
        _CALL.reset(token)


def _services() -> Any:
    call = _CALL.get()
    if call is None:
        raise RuntimeError("no Hermes profile is serving this call")
    return call.services


def _plugin_data_dir() -> Path:
    """The serving profile's plugin-data directory. No fallback: a refusal is reported."""
    path = Path(_services().data_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _redact(text: str) -> str:
    """Hermes's strict redactor. It raises rather than return unscrubbed text, so the
    engine refuses to store anything it could not scrub."""
    result = _services().redaction.redact(text)
    if not isinstance(result, str):
        raise TypeError(f"redaction returned {type(result).__name__}, not str")
    return result


def _reported_cwd() -> str:
    """The directory the calling session reports, "" when there is none."""
    try:
        raw = _CALL.get().session.cwd
    except Exception:
        return ""
    return raw.strip() if isinstance(raw, str) else ""


def _session_cwd(session_id: str = "") -> Path:
    """The working directory this session was started in.

    ``session_id`` is preferred when we have seen that session report its own directory;
    inside a hook the host may not have the session's context, and its answer would then
    be the launch directory instead.
    """
    remembered = _session_cwds.get(session_id or "")
    if remembered:
        return Path(remembered)
    raw = _reported_cwd()
    if raw:
        return Path(raw).expanduser()
    return Path(os.getcwd())


def _remember_cwd(session_id: str) -> None:
    """Record the session's own directory while its context is available."""
    raw = _reported_cwd()
    if raw and session_id:
        if len(_session_cwds) > 500:
            _session_cwds.clear()
        _session_cwds[session_id] = raw


def _read_remote(raw_path: str, task_id: str, abs_path: str = "") -> str | None:
    """Read a file through the tool surface, as the running call's own task.

    A Docker or SSH session's files are only reachable this way. Hermes lets a plugin
    call a tool only while one of its calls is running with tool access; where it
    refuses, no contents are saved: a note with the error message is kept for status.
    """
    global _last_read_error
    tid = task_id or "default"
    attempts: list[str] = []
    for candidate in (raw_path, abs_path):
        if not candidate:
            continue
        try:
            raw = _services().tools.call("read_file", {"path": candidate, "limit": TOOL_READ_LINES})
        except Exception as exc:
            attempts.append(f"{candidate}: read raised {type(exc).__name__}")
            continue
        text = _strip_line_numbers(raw)
        if text is not None:
            _last_read_error = ""
            return text
        attempts.append(f"{candidate}: {_why_unread(raw)}")
    _last_read_error = " | ".join(attempts) or "no path to try"
    logger.info("house-style: remote read failed (task=%s): %s", tid, _last_read_error[:400])
    return None


def _why_unread(raw: Any) -> str:
    """Why a read gave no file text. This is saved to disk, so it is the tool's own error message,
    redacted, and never anything else the tool answered: that may hold the file's contents."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    error = raw.get("error") if isinstance(raw, dict) else None
    if not isinstance(error, str) or not error.strip():
        return "the read returned no file text"
    try:
        return _redact(" ".join(error.split()))[:160]
    except Exception:
        return "the read failed and its message could not be redacted"


def _unwrap(raw: Any, keys: tuple[str, ...]) -> str | None:
    """The text inside a tool result: the bare output, a JSON string, or a (decoded) JSON
    object carrying it under one of *keys*. None if there is none."""
    if isinstance(raw, dict):
        data = raw
    elif not isinstance(raw, str):
        return None
    else:
        try:
            data = json.loads(raw)
        except ValueError:
            return raw
    if isinstance(data, dict):
        return next((data[k] for k in keys if isinstance(data.get(k), str)), None)
    return data if isinstance(data, str) else raw


def _first_absolute_path(raw: Any) -> str:
    """The last absolute path printed in a terminal result (``pwd``)."""
    text = _unwrap(raw, ("output", "stdout", "result", "content", "text")) or ""
    return next(
        (
            ln.strip()
            for ln in reversed(text.splitlines())
            if ln.strip().startswith("/") and " " not in ln.strip()
        ),
        "",
    )


def _task_cwd(task_id: str) -> Path | None:
    """The working directory of the backend task that made the tool call, if reachable.

    Asked once per task through the terminal tool, in that task, so a Docker or SSH
    session resolves to the directory the file tools actually used rather than the
    directory this process was launched from.
    """
    tid = task_id or ""
    if not tid:
        return None
    cached = _task_cwds.get(tid)
    if cached is not None:
        return Path(cached) if cached else None
    try:
        raw = _services().tools.call("terminal", {"command": "pwd"})
    except Exception:
        logger.debug("house-style: task cwd probe failed", exc_info=True)
        return None
    first = _first_absolute_path(raw)
    if not first:
        logger.debug("house-style: task cwd probe returned no path (%r)", str(raw)[:120])
        _task_cwds[tid] = ""
        return None
    if len(_task_cwds) > 200:
        _task_cwds.clear()
    _task_cwds[tid] = first
    return Path(first)


def _is_numbered(line: str) -> bool:
    head, sep, _ = line.partition("|")
    return bool(sep) and head.strip().isdigit()


def _strip_line_numbers(raw: Any) -> str | None:
    """Turn ``read_file``'s ``LINE|CONTENT`` listing back into plain text.

    Anything that is not a paginated listing (an error, a refusal, an empty reply) is None: no
    file text was read, and capture must say so rather than store an error as if it were the file.
    """
    text = _unwrap(raw, ("content", "output", "result", "text"))
    lines = (text or "").splitlines()
    numbered = [ln for ln in lines if _is_numbered(ln)]
    if not numbered or len(numbered) < max(1, int(len(lines) * 0.8)):
        return None
    out = [ln.partition("|")[2] if _is_numbered(ln) else ln for ln in lines]
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _engine_for(base_dir: Path) -> Engine:
    """One engine per plugin-data directory (a profile switch rebuilds it)."""
    global _engine
    with _engine_lock:
        if _engine is None or _engine.store.base != base_dir:
            _engine = Engine(
                base_dir,
                redact=_redact,
                read_remote=_read_remote,
                remote_note=lambda: _last_read_error,
            )
        return _engine


def engine() -> Engine:
    """Engine for the active profile; raises when the host gives no data dir."""
    return _engine_for(_plugin_data_dir())


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------
def _resolve_tool_path(raw: str, session_id: str = "", task_id: str = "") -> Path:
    """A tool's ``path`` argument, resolved the way the tool itself resolved it.

    The session directory is tried first because it is free; when the file is not there
    — a remote backend, whose files live in the task's own environment — the task's
    working directory is asked for once and used instead.
    """
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate
    direct = _session_cwd(session_id) / candidate
    try:
        if direct.exists():
            return direct
    except OSError:
        return direct
    task = _task_cwd(task_id)
    return (task / candidate) if task is not None else direct


def _repo_root(path: Path, session_id: str = "", task_id: str = "") -> Path | None:
    """Repository root for a path, or the session's logical root on a remote backend.

    A file the host cannot see lives on a backend, where ``.git`` is not visible from
    here; the session working directory (or the repository it sits in) is then the best
    root available. Status shows per-signal how each file was read, so this is never a
    silent substitution.
    """
    found = find_repo_root(path)
    if found is not None:
        return found
    try:
        visible = path.exists() or path.parent.exists()
    except OSError:
        visible = False
    if visible:
        return None
    cwd = _task_cwd(task_id) or _session_cwd(session_id)
    return find_repo_root(cwd) or cwd


# ---------------------------------------------------------------------------
# capture
# ---------------------------------------------------------------------------
def _blocks_for(tool: str, args: dict) -> list[tuple[str, list[Block]]]:
    """The blocks a tool call introduced, grouped by the raw path they belong to."""
    if tool == "write_file":
        content = args.get("content")
        path = args.get("path")
        if isinstance(content, str) and content.strip() and isinstance(path, str) and path:
            return [(path, [Block(content.splitlines())])]
        return []

    mode = str(args.get("mode") or "replace").strip().lower()
    if mode == "patch" or isinstance(args.get("patch"), str):
        parsed = parse_patch(str(args.get("patch") or ""))
        grouped: dict[str, list[Block]] = {}
        for hunk in parsed.hunks:
            if hunk.added:
                grouped.setdefault(hunk.path, []).append(Block(hunk.added, hunk.removed or None))
        return list(grouped.items())

    path = args.get("path")
    new_text = args.get("new_string")
    old_text = args.get("old_string")
    if not isinstance(path, str) or not path or not isinstance(new_text, str) or not new_text.strip():
        return []
    pre = old_text.splitlines() if isinstance(old_text, str) and old_text else None
    return [(path, [Block(new_text.splitlines(), pre)])]


def _logical_rel_path(raw_path: str, root: Path, path: Path) -> str:
    """Path relative to the repository, or the backend's own path for a remote file.

    A file on a remote backend has no host-visible path under the repository, so its
    path as the tool saw it (leading slashes removed) is the stable identity to key on.
    """
    return relative_to_root(root, path) or raw_path.replace("\\", "/").lstrip("/")


def _capture_tool_call(
    tool: str, args: dict, status: str, task_id: str, session_id: str, turn_id: str
) -> None:
    if status not in OK_STATUSES:
        return
    eng = engine()
    for raw_path, blocks in _blocks_for(tool, args):
        if not blocks:
            continue
        path = _resolve_tool_path(raw_path, session_id, task_id)
        root = _repo_root(path, session_id, task_id)
        logger.info(
            "house-style: capture %s raw=%s path=%s root=%s task=%s",
            tool,
            raw_path,
            path,
            root,
            task_id or "-",
        )
        if root is None:
            logger.debug("house-style: %s is outside a git repository", raw_path)
            continue
        key = eng.store.register_repo(root)
        if eng.store.is_off(key):
            continue
        capture = eng.capture(
            repo_root=root,
            file_path=path,
            raw_path=raw_path,
            tool=tool,
            blocks=blocks,
            rel_path=_logical_rel_path(raw_path, root, path),
            task_id=task_id,
            session_id=session_id,
            turn_id=turn_id,
        )
        if not capture.stored:
            logger.debug("house-style: not captured: %s", capture.reason)


def _maybe_scan(force: bool = False, session_id: str = "") -> None:
    """Classify stored blocks for the current repository, at most every 30 s."""
    cwd = _session_cwd(session_id)
    root = find_repo_root(cwd) or cwd
    now = time.monotonic()
    key = str(root)
    if not force and (now - _last_scan.get(key, 0.0)) < SCAN_MIN_INTERVAL:
        return
    _last_scan[key] = now
    try:
        engine().scan(root)
    except Exception:
        logger.debug("house-style: scan failed", exc_info=True)


# ---------------------------------------------------------------------------
# hooks
# ---------------------------------------------------------------------------
def on_post_tool_call(
    tool_name: str = "",
    args: dict | None = None,
    result: Any = None,
    status: str = "",
    task_id: str = "",
    session_id: str = "",
    turn_id: str = "",
    **kwargs: Any,
) -> None:
    """Observer: record what ``write_file`` and ``patch`` wrote. Returns nothing."""
    if tool_name not in CAPTURE_TOOLS:
        return None
    try:
        _capture_tool_call(
            tool_name, args or {}, status or "", task_id or "", session_id or "", turn_id or ""
        )
    except Exception:
        logger.debug("house-style: capture failed", exc_info=True)
    return None


def on_session_start(session_id: str = "", **kwargs: Any) -> None:
    """New session: catch up on what the user did with earlier agent edits."""
    try:
        _remember_cwd(session_id)
        _maybe_scan(force=True, session_id=session_id)
    except Exception:
        logger.debug("house-style: session-start scan failed", exc_info=True)
    return None


# ---------------------------------------------------------------------------
# slash command
# ---------------------------------------------------------------------------
_USAGE = (
    "Usage: /house-style [status|scan|learn|learn confirm|reset [confirm]|off|on|export]\n"
    "  status    capture state, rule counts and the newest edited pairs\n"
    "  scan      re-check what happened to the edits it recorded\n"
    "  learn     distil rules with the model and show the diff\n"
    "  reset     clear signals and learned rules (add confirm to apply)\n"
    "  off / on  stop or resume recording this project\n"
    "  export    print the rules as markdown"
)


def _format_counts(counts: dict[str, int]) -> str:
    return (
        f"{counts.get('kept', 0)} kept, {counts.get('edited', 0)} edited, "
        f"{counts.get('reverted', 0)} reverted"
    )


def _relative_target(root: Path, target: Path) -> str:
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return target.as_posix()


def _learn(root: Path, eng: Engine, confirm: bool, cwd: Path) -> str:
    if confirm:
        target = eng.confirm(root, cwd)
        if target is None:
            return "No proposal is waiting. Run /house-style learn first."
        return (
            f"Wrote {_relative_target(root, target)}. It is a normal project file now: "
            "edit it, delete lines from it, or delete it whenever you like."
        )

    messages, pair_count = eng.proposal(root, cwd)
    if pair_count == 0:
        return (
            "Nothing to learn from yet. Edit some code the agent wrote, then run "
            "/house-style scan (or just work on: it checks at each new session)."
        )
    reply = _services().llm.complete(
        messages,
        max_tokens=LEARN_MAX_TOKENS,
        timeout=LEARN_TIMEOUT,
        purpose="house-style learn",
    )
    learned = distill.parse_response(reply or "")
    if not learned:
        return "The model returned no usable rules; nothing was staged."

    before, after, target = eng.stage(root, learned, cwd)
    diff = distill.diff_preview(before, after)
    return (
        f"Staged {len(learned)} rule(s) from {pair_count} example(s) "
        f"using your configured model, to go into {_relative_target(root, target)}.\n\n{diff}\n\n"
        "Run /house-style learn confirm to write it, or ignore this to leave the file alone."
    )


def _reset(root: Path, eng: Engine, confirmed: bool, cwd: Path) -> str:
    signals, kept, state = eng.reset(root, confirmed=confirmed, cwd=cwd)
    if state == "planned":
        return (
            f"Would clear {signals} stored edit(s) and every learned rule"
            + (f", keeping {kept} line(s) you wrote" if kept else "")
            + ".\nRun /house-style reset confirm to do it."
        )
    return (
        f"Cleared {signals} stored edit(s) and the learned rules"
        + (f"; kept {kept} line(s) you wrote" if kept else "")
        + "."
    )


def _command_root(session_id: str = "") -> Path | None:
    """Repository root for command output, or the session's logical root remotely.

    A Docker or SSH session's working directory does not exist on this host, so the
    usual ``.git`` walk cannot find anything; the session directory itself is then the
    root, which is what capture keys those signals by too.
    """
    cwd = _session_cwd(session_id)
    root = find_repo_root(cwd)
    if root is not None:
        return root
    try:
        visible = cwd.exists()
    except OSError:
        visible = False
    return None if visible else cwd


def handle_command(raw_args: str = "", **kwargs: Any) -> str:
    """``/house-style`` entry point, shared by the classic CLI, the TUI and the gateway."""
    text = (raw_args or "").strip()
    sub, _, rest = text.partition(" ")
    sub = sub.strip().lower()
    rest = rest.strip()
    if sub in ("", "status"):
        sub = "status"
    elif sub in ("help", "-h", "--help"):
        return _USAGE
    elif sub == "learn" and rest.lower() == "confirm":
        sub, rest = "learn-confirm", ""
    elif sub == "reset" and rest.lower() == "confirm":
        sub, rest = "reset-confirm", ""

    session_id = str(kwargs.get("session_id") or "")
    if session_id:
        _remember_cwd(session_id)
    cwd = _session_cwd(session_id)
    root = _command_root(session_id)
    if root is None:
        return (
            "house-style: this working directory is not inside a git repository, so there "
            "is nothing to track."
        )
    try:
        eng = engine()
    except Exception as exc:
        return f"house-style: plugin data directory unavailable ({exc})."

    def scan() -> str:
        result = eng.scan(root)
        return (
            f"Scanned {len(result.signals)} recorded edit(s) in {root.name}: {_format_counts(result.counts)}."
        )

    def set_off(off: bool) -> str:
        eng.store.set_off(eng.store.register_repo(root), off)
        return f"house-style is {'off' if off else 'on'} for {root.name}" + (
            ": new edits are not recorded." if off else "."
        )

    actions = {
        "status": lambda: eng.status(root, cwd=cwd),
        "scan": scan,
        "learn": lambda: _learn(root, eng, confirm=False, cwd=cwd),
        "learn-confirm": lambda: _learn(root, eng, confirm=True, cwd=cwd),
        "reset": lambda: _reset(root, eng, confirmed=False, cwd=cwd),
        "reset-confirm": lambda: _reset(root, eng, confirmed=True, cwd=cwd),
        "off": lambda: set_off(True),
        "on": lambda: set_off(False),
        "export": lambda: eng.export(root, cwd),
    }
    if sub not in actions:
        return "Unknown subcommand.\n\n" + _USAGE
    try:
        return actions[sub]()
    except Exception as exc:  # never raise into the operator's terminal
        logger.debug("house-style: command failed", exc_info=True)
        return f"house-style: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# declarations
# ---------------------------------------------------------------------------
@plugin.on(tool.finished)
def _tool_finished(ctx: HookContext, event) -> None:
    if event.tool_name not in CAPTURE_TOOLS:
        return
    with _serving(ctx):
        on_post_tool_call(
            tool_name=event.tool_name,
            args=dict(event.args or {}),
            status=event.status or "",
            task_id=str(event.task_id or ""),
            session_id=str(event.session_id or ""),
            turn_id=str(event.turn_id or ""),
        )


@plugin.on(session.started)
def _session_started(ctx: HookContext, event) -> None:
    with _serving(ctx):
        on_session_start(session_id=str(event.session_id or ""))


@plugin.command(
    "house-style",
    "Learn this project's house style from your corrections and write it into the "
    "project context file: status, scan, learn, reset, off, on, export",
    args_hint="status|scan|learn|reset|off|on|export",
)
def _house_style(ctx: CommandContext, raw_args: str) -> str:
    with _serving(ctx):
        return handle_command(raw_args, session_id=ctx.session_id)
