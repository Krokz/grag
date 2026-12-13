"""Hook-started grag processes must not import modules from the user's project."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from grag import brief

SRC = Path(__file__).resolve().parents[1] / "src"
SHADOW = "import sys\nsys.stderr.write('SHADOWED\\n')\nraise SystemExit(3)\n"
EVENT = '{"hook_event_name":"UserPromptSubmit","prompt":"billing retry budget"}'


def _hook_args(project: Path) -> list[str]:
    # The hook command parses JSON, so it imports json (--help does not).
    return ["--db", str(project / ".grag" / "memory.lbdb"), "brief", "hook", "claude"]


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "json.py").write_text(SHADOW, encoding="utf-8")
    return root


def _env(tmp_path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRAG_")}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONPATH=str(SRC))
    return env


def test_unsafe_bootstrap_would_be_shadowed(tmp_path, project):
    # Control: the old one-liner imports the project's json.py.
    old = "import sys; from grag.cli import main; sys.exit(main(sys.argv[1:]))"
    done = subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, "-c", old, *_hook_args(project)], input=EVENT, cwd=project,
                          env=_env(tmp_path), capture_output=True, text=True, check=False)
    assert "SHADOWED" in done.stderr


def test_owner_bootstrap_ignores_the_project_directory(tmp_path, project):
    done = subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, "-c", brief.CLI_BOOTSTRAP, *_hook_args(project)], input=EVENT,
                          cwd=project, env=_env(tmp_path), capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert "SHADOWED" not in done.stderr


def test_lite_hook_fallback_ignores_the_project_directory(tmp_path, project):
    # No owner registration: hook_lite falls back to the full CLI hook.
    done = subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, str(SRC / "grag" / "hook_lite.py"), "--db",
                           str(project / ".grag" / "memory.lbdb"), "claude"],
                          input=EVENT.encode(), cwd=project, env=_env(tmp_path), capture_output=True, check=False)
    assert done.returncode == 0
    assert b"SHADOWED" not in done.stderr, done.stderr
    assert done.stdout == b""
