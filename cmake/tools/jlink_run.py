#!/usr/bin/env python3
"""Runs JLinkExe on one of cmake/jlink.cmake's Commander scripts and says whether the script ran to its end.

    python3 jlink_run.py <JLinkExe> <its options...> -CommandFile <script>

JLinkExe's own exit code does not: where a command asks something (`connect` without a device: "Please specify device /
core"), the script is over there and the exit code is 0, `-ExitOnError 1` or not - a download that never happened looks
done. JLinkExe echoes every command it takes ("J-Link>r"), and every script ends in `q`: without that echo this ends with
1 and says so. What JLinkExe says goes through as it comes; its exit code, when it is not 0, is passed on.
"""

import os
import subprocess
import sys


def ran_to_its_end(said: bytes) -> bool:
    """Whether JLinkExe, which said this, took the script's last command."""
    return any(line.strip() == b"J-Link>q" for line in said.splitlines())


def main(command: list[str]) -> int:
    if not command:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        # no terminal to ask on: a question ends the script
        jlink = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        print(f"{command[0]}: {e.strerror}", file=sys.stderr)
        return 1
    said = b""
    with jlink:
        while part := os.read(jlink.stdout.fileno(), 65536):
            said += part
            sys.stdout.buffer.write(part)
            sys.stdout.buffer.flush()
    if jlink.returncode != 0:
        # ended by a signal: negative
        return jlink.returncode if jlink.returncode > 0 else 1
    if not ran_to_its_end(said):
        print("FAILED: JLinkExe stopped before the end of its script (above, behind the last \"J-Link>\"), whatever its "
              "exit code 0 says", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
