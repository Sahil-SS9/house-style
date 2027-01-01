"""Shared test setup: put ``src`` and this directory on ``sys.path``.

The repo root holds ``__init__.py``, the Hermes entry point, which imports the Hermes plugin SDK. The core
tests need no Hermes, so pytest collects the root as a plain folder rather than a package.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent

for candidate in (_ROOT / "src", _HERE):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))


class _PlainRepoRoot:
    def pytest_collect_directory(self, path, parent):
        if path == _ROOT:
            return pytest.Dir.from_parent(parent, path=path)
        return None


def pytest_configure(config):
    # Registered as a plugin: pytest asks the parent folder's hooks, not this file's, how to collect a folder.
    config.pluginmanager.register(_PlainRepoRoot(), "plain-repo-root")
