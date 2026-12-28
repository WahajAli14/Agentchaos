"""A private work folder per batch process.

The mock services' databases and the client-side dedupe store are reset before
every run, so they hold nothing worth keeping; but two processes sharing them
reset each other's state mid-run. Each CLI batch (benchmark, live, replay) gets
its own folder under `<data dir>/work`, removed when it ends. A folder left by
a process that was killed (SIGKILL, SIGTERM, out of memory) is removed by the
next batch that starts: each folder's name carries its owner's host and pid,
and only folders from this host are checked, so a batch in another container or
on another machine sharing the data dir is never touched.
"""

import os
import shutil
import socket
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkDirs:
    services: Path
    control: Path


def work_host() -> str:
    """This host's name, as it appears in a work folder's name (no dashes)."""
    return "".join(c for c in socket.gethostname() if c.isalnum()) or "host"


def _owner(folder: Path) -> tuple[str, int] | None:
    """`<kind>-<host>-<pid>-<random>`: where and by which process the folder was made."""
    parts = folder.name.split("-")
    if len(parts) < 4 or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


def _gone(pid: int) -> bool:
    """True only when this host certainly has no such process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError, ValueError):
        return False  # exists but not ours, or not a checkable pid: leave it
    return False


def remove_abandoned(root: Path) -> None:
    """Remove this host's work folders whose process is gone."""
    if os.name == "nt":
        return  # os.kill(pid, 0) sends Ctrl-C on Windows; leave cleanup to the user
    host = work_host()
    for folder in root.iterdir() if root.exists() else ():
        owner = _owner(folder) if folder.is_dir() else None
        if owner is None or owner[0] != host or owner[1] == os.getpid():
            continue
        if _gone(owner[1]):
            shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def work_dirs(data_dir: Path, prefix: str) -> Iterator[WorkDirs]:
    root = data_dir / "work"
    root.mkdir(parents=True, exist_ok=True)
    remove_abandoned(root)
    work = Path(tempfile.mkdtemp(prefix=f"{prefix}-{work_host()}-{os.getpid()}-", dir=root))
    try:
        yield WorkDirs(work / "services", work / "control")
    finally:
        shutil.rmtree(work, ignore_errors=True)
