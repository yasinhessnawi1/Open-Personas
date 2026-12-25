"""The in-process MCP server of the core tests, for the api's tests: one server, not two.

Loaded by its path, because the test folder of the core package is a package of its own name
(``tests``) and this one is not (see ``conftest.py``).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_FILE = Path(__file__).resolve().parents[2] / "core" / "tests" / "_mcp_server.py"
_spec = importlib.util.spec_from_file_location("core_tests_mcp_server", _FILE)
assert _spec is not None
assert _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module
_spec.loader.exec_module(_module)

URL: str = _module.URL
InProcessMCPServer = _module.InProcessMCPServer
drop_the_line = _module.drop_the_line
never_answer = _module.never_answer
refuse = _module.refuse
serve = _module.serve
