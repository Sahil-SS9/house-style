"""Directory-plugin entry point.

Hermes mounts a repo-root ``plugin.yaml`` + ``__init__.py`` as ``hermes_plugins.<slug>`` with the
plugin directory *not* on ``sys.path``. The sibling packages live under ``src/``, which goes to the
front of the path, so the plugin always runs its own copy and never an older installed one.
"""

from __future__ import annotations

import sys
from pathlib import Path

from hermes_sdk import Plugin

_SRC = str(Path(__file__).resolve().parent / "src")
if _SRC in sys.path:
    sys.path.remove(_SRC)
sys.path.insert(0, _SRC)

from house_style_hermes.plugin import plugin as _declared  # noqa: E402

plugin = Plugin()
plugin.include(_declared)
