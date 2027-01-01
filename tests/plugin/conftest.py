"""A fake Hermes host for the adapter.

Everything the adapter needs from Hermes comes from the SDK call being served
(``services.redaction``, ``services.tools``, ``services.llm``, ``services.data_dir`` and
``session.cwd``), so this harness is small on purpose: if an adapter change needs a host
module here, it has reached into Hermes internals and should not have.

Set ``HERMES_SRC`` to a hermes-agent checkout (v1.1.0 or newer) for ``hermes_sdk``.
"""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

if os.environ.get("HERMES_SRC"):
    sys.path.insert(0, os.environ["HERMES_SRC"])


class FakeLlm:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def complete(self, messages, **kwargs) -> str:
        self.calls.append({"messages": messages, **kwargs})
        return self.reply


class FakeCtx:
    """The SDK services and session, as far as house-style uses them."""

    def __init__(
        self,
        home: Path,
        *,
        reply: str = "",
        cwd: Path | None = None,
        redactor: Callable[[str], str] | None = None,
        remote: dict[str, str] | None = None,
        task_cwd: str = "",
    ) -> None:
        self.hooks: dict[str, Callable] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self.llm = FakeLlm(reply)
        self._cwd = str(cwd or "")
        self.redactor = redactor
        self.remote = dict(remote or {})
        self.task_cwd = task_cwd
        self.redact_calls: list[str] = []
        self.tool_calls: list[tuple[str, dict]] = []
        self.data_dir = home / "plugin-data" / "house-style"
        self.services = SimpleNamespace(
            data_dir=self.data_dir,
            redaction=SimpleNamespace(redact=self.redact_text),
            tools=SimpleNamespace(call=lambda name, args: self.call_tool(name, args)),
            llm=self.llm,
        )

    @property
    def session(self) -> SimpleNamespace:
        return SimpleNamespace(cwd=self._cwd)

    def set_cwd(self, path: Path) -> None:
        self._cwd = str(path)

    # -- redaction -------------------------------------------------------
    def redact_text(self, text: str) -> str:
        self.redact_calls.append(text)
        if self.redactor is not None:
            return self.redactor(text)
        return text

    # -- tool calls ------------------------------------------------------
    def call_tool(self, tool_name: str, args: dict) -> object:
        """Tool results as the SDK hands them back: decoded JSON."""
        self.tool_calls.append((tool_name, args))
        if tool_name == "terminal":
            # A result Hermes could not decode arrives as its original text.
            return (
                self.task_cwd if self.task_cwd.startswith("{") else {"output": self.task_cwd, "exit_code": 0}
            )
        if tool_name != "read_file":
            return {"error": f"Tool {tool_name!r} is not available to this call"}
        text = self.remote.get(str(args.get("path")))
        if text is None:
            return {"error": f"no such file: {args.get('path')}"}
        numbered = enumerate(text.splitlines(), start=1)
        return {"content": "\n".join(f"{index}|{line}" for index, line in numbered)}

    # -- the declared surfaces, called the way Hermes calls them ---------
    def bind(self, module: Any) -> None:
        def post_tool_call(**fields: Any) -> None:
            event = {"task_id": None, "session_id": None, "turn_id": None, "status": None, **fields}
            module._tool_finished(self, SimpleNamespace(**event))

        def on_session_start(session_id: str = "", **_: Any) -> None:
            module._session_started(self, SimpleNamespace(session_id=session_id))

        def command(raw_args: str = "", **kwargs: Any) -> str:
            call = SimpleNamespace(
                services=self.services, session=self.session, session_id=str(kwargs.get("session_id") or "")
            )
            return module._house_style(call, raw_args)

        self.hooks = {"post_tool_call": post_tool_call, "on_session_start": on_session_start}
        self.commands = {"house-style": {"handler": command}}


@dataclass
class FakeHost:
    home: Path
    repo: Path
    ctx: FakeCtx
    plugin: Any

    @property
    def data_dir(self) -> Path:
        return self.home / "plugin-data" / "house-style"

    def scan(self, root: Path) -> list[Any]:
        """The signals a scan finds, run as part of a Hermes call."""
        with self.plugin._serving(self.ctx):
            return self.plugin.engine().scan(root).signals


def build_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reply: str = "",
    redactor: Callable[[str], str] | None = None,
    remote: dict[str, str] | None = None,
    task_cwd: str = "",
) -> tuple[FakeHost, FakeCtx]:
    home = tmp_path / "hermes-home"
    repo = tmp_path / "project"
    (repo / "pkg").mkdir(parents=True)
    module = importlib.reload(importlib.import_module("house_style_hermes.plugin"))
    ctx = FakeCtx(home, reply=reply, cwd=repo, redactor=redactor, remote=remote, task_cwd=task_cwd)
    ctx.bind(module)
    return FakeHost(home=home, repo=repo, ctx=ctx, plugin=module), ctx


@pytest.fixture()
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    built, _ = build_host(tmp_path, monkeypatch)
    return built


@pytest.fixture()
def host_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def build(**kwargs) -> FakeHost:
        return build_host(tmp_path, monkeypatch, **kwargs)[0]

    return build
