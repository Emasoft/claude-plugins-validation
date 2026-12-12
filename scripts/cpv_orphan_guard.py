#!/usr/bin/env python3
"""Orphan guard: run one command and kill its process group when the caller dies (issue #276).

Usage (POSIX only, started by cpv_skill_scanner._run_in_own_process_group):

    python -I cpv_orphan_guard.py <read-fd> -- <command> [args...]

The caller creates a pipe, keeps the write end and passes only the read end to this guard
(``pass_fds``), starting it as the leader of a new session / process group. The guard starts
``<command>`` as its child in that same group, inheriting stdin/stdout/stderr, and exits with the
child's status (a child killed by signal N makes the guard die by signal N too, so the caller sees
the same ``-N`` returncode it would see without the guard).

Why a pipe and not ``os.getppid()`` polling: when the caller dies for ANY reason (normal exit,
exception, SIGTERM, or SIGKILL, which no handler can see) the kernel closes its write end and
the guard reads EOF at once. A ppid poll needs an interval and can be fooled by PID reuse; the
pipe has neither problem. On EOF the guard kills its whole process group with SIGKILL, which
takes the command and every descendant that stayed in the group, and the guard itself.

Safety: the guard kills its group only when it is that group's leader. Run any other way (for
example by hand from a shell) it kills only its own child, never the caller's group.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading

# Guard exit codes. 3 (refused) and 127 (could not start) are statuses of the guard itself; the
# guarded command could in principle return the same numbers, so they are a diagnostic, not a proof.
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_START_FAILED = 127


def _kill_on_eof(read_fd: int, child: subprocess.Popen[bytes]) -> None:
    """Block on the caller's pipe; on EOF (caller gone) kill the group, or only the child if not leader."""
    while True:
        try:
            data = os.read(read_fd, 4096)
        except OSError:
            data = b""
        if not data:
            break
    if os.getpgrp() == os.getpid():
        os.killpg(os.getpid(), signal.SIGKILL)
    else:
        child.kill()


def main(argv: list[str]) -> int:
    """Run the command after ``--`` under the guard and return (or die by) its exit status."""
    if len(argv) < 4 or argv[2] != "--" or not argv[1].isdigit():
        print("usage: cpv_orphan_guard.py <read-fd> -- <command> [args...]", file=sys.stderr)
        return EXIT_USAGE
    read_fd = int(argv[1])
    executable = argv[3]
    # Validate before exec: run only an absolute path to an existing regular executable file, in
    # list form (never a shell). The caller (cpv_skill_scanner) resolves the scanner binary to an
    # absolute path first; anything else is refused with its own exit code and nothing is started.
    if not (os.path.isabs(executable) and os.path.isfile(executable) and os.access(executable, os.X_OK)):
        print(
            "cpv_orphan_guard: refused: the command must be an absolute path to an existing executable file",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    cmd = [executable, *argv[4:]]
    try:
        # ubs:ignore -- python.taint.command: confirmed false positive, a launcher by design: argv[3] is validated above (absolute path to an existing executable file), list form, no shell, sole caller is cpv_skill_scanner
        child = subprocess.Popen(cmd, shell=False)
    except OSError as exc:
        print(f"cpv_orphan_guard: cannot start the command: {exc.strerror}", file=sys.stderr)
        return EXIT_START_FAILED
    threading.Thread(target=_kill_on_eof, args=(read_fd, child), daemon=True).start()
    returncode = child.wait()
    if returncode < 0:
        # Re-raise the child's signal on the guard so the caller sees the same -N returncode.
        # SIGKILL/SIGSTOP cannot have a disposition set (OSError); their default is already death.
        try:
            signal.signal(-returncode, signal.SIG_DFL)
        except (OSError, ValueError):
            pass
        os.kill(os.getpid(), -returncode)
        return 128 - returncode
    return returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
