"""Prepare shared mount roots for the unprivileged Frontdesk containers."""

import os
from pathlib import Path
from pwd import getpwnam
from subprocess import run

MOUNTS = ("documents", "recordings", "acknowledgements")
SERVICE_USER = "frontdesk"


def writable(directory: Path) -> bool:
    return (
        run(
            ["runuser", "-u", SERVICE_USER, "--", "test", "-w", str(directory)], check=False
        ).returncode
        == 0
    )


def main() -> None:
    account = getpwnam(SERVICE_USER)
    for name in MOUNTS:
        directory = Path("/app/.local") / name
        if not writable(directory):
            os.chown(directory, account.pw_uid, account.pw_gid)
        if not writable(directory):
            raise SystemExit(f"The container cannot write to the {name} storage mount.")


if __name__ == "__main__":
    main()
