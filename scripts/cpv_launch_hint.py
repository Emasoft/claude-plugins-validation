"""Launch command that CPV prints for its own scripts (TRDD-DH9JVMUC).

WHY: CPV prints commands for the user to run. A relative script path, run from
inside an untrusted plugin folder, executes that plugin's own file, and a bare
uv run executes an interpreter planted in the plugin's .venv. The printed command
therefore uses uvx and the ABSOLUTE path of the running CPV install, so neither
the current directory nor the plugin can supply the code that runs.
"""

from __future__ import annotations

import shlex
from pathlib import Path


def cpv_run_command(script: str, *args: str) -> str:
    """Return the shell command that runs one CPV script from this install.

    The script path is absolute, resolved from this module's own folder. Each
    argument is shell-quoted, because an argument can be a path chosen by a
    scanned plugin (a folder name with spaces or shell syntax). A caller appends
    placeholders such as <path> as literal text after the returned string.
    """
    script_path = Path(__file__).resolve().parent / script
    parts = [
        "uvx --python '>=3.12' --with pyyaml --with pathspec python",
        shlex.quote(str(script_path)),
    ]
    parts.extend(shlex.quote(arg) for arg in args)
    return " ".join(parts)
