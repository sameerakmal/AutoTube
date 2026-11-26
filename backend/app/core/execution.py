"""Host-local execution locks. Lock files must remain in place between runs."""

from collections.abc import Iterator
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from threading import local

from app.agents.provider import ResearchProblem
from app.core.config import AppConfig

_held = local()


@contextmanager
def workspace_lock(path: Path, *, busy: str = "Another operation is active in this workspace.") -> Iterator[int]:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with Path(f"{path}.lock").open("a", encoding="utf-8") as lock:
        try:
            flock(lock.fileno(), LOCK_EX | LOCK_NB)
        except BlockingIOError:
            raise ResearchProblem("active_run", busy) from None
        yield lock.fileno()


@contextmanager
def media_lock(config: AppConfig) -> Iterator[None]:
    path = config.video_checkpoint_path.resolve().with_suffix(".media.db")
    held = vars(_held)
    if path in held:
        yield
        return
    with workspace_lock(path) as descriptor:
        held[path] = descriptor
        try:
            yield
        finally:
            del held[path]


def media_descriptors() -> tuple[int, ...]:
    # FFmpeg retains the lock until it exits even if its parent is killed.
    return tuple(vars(_held).values())
