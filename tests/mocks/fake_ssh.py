#!/usr/bin/env python3
"""Execute an SSH remote command locally, including Git's receive-pack."""

import json
import os
import subprocess
import sys


def main() -> int:
    args = sys.argv[1:]
    if log := os.environ.get("FAKE_SSH_LOG"):
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(args) + "\n")

    port = "22"
    i = 0
    while i < len(args) and args[i].startswith("-"):
        option = args[i]
        if option == "-G":  # Git checks whether this transport accepts OpenSSH options.
            return 0
        if option not in {"-o", "-p", "-i"} or i + 1 == len(args):
            print(f"fake ssh: unsupported option {option}", file=sys.stderr)
            return 2
        if option == "-p":
            port = args[i + 1]
        i += 2

    if len(args) < i + 2:
        print("fake ssh: expected a destination and remote command", file=sys.stderr)
        return 2
    destination, *command = args[i:]
    if os.environ.get("FAKE_SSH_UNREACHABLE") == "1":
        address = destination.rsplit("@", 1)[-1]
        print(f"ssh: connect to host {address} port {port}: Connection refused", file=sys.stderr)
        return 255
    return subprocess.run(["/bin/sh", "-c", " ".join(command)], check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
