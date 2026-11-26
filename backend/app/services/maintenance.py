"""Offline SQLite backup and conservative workspace maintenance."""

import json
import os
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy.engine import make_url

from app.core.config import AppConfig
from app.core.execution import media_lock, workspace_lock
from app.services.dashboard_jobs import dispatch_path
from app.services.youtube_publications import publication_lock

TEMPORARY_FILES = (".render.mp4", ".licenses.json", "narration.tmp.wav", "narration-retimed.tmp.wav")


def prune_temporary_artifacts(config: AppConfig, now: datetime) -> int:
    cutoff = (now - timedelta(days=config.temporary_artifact_retention_days)).timestamp()
    removed = 0
    if not config.video_output_dir.is_dir():
        return removed
    with media_lock(config):
        for folder in config.video_output_dir.iterdir():
            try:
                if str(UUID(folder.name)) != folder.name:
                    continue
            except ValueError:
                continue
            if folder.is_symlink() or not folder.is_dir():
                continue
            for name in TEMPORARY_FILES:
                path = folder / name
                if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                    removed += 1
    return removed


def database_paths(config: AppConfig) -> dict[str, Path]:
    url = make_url(config.database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:" or url.query:
        raise ValueError("Workspace backup requires an ordinary on-disk SQLite application database.")
    paths = {
        "application": Path(url.database), "research": config.research_checkpoint_path,
        "video": config.video_checkpoint_path, "review": config.youtube_checkpoint_path,
        "cloudflare": config.cloudflare_usage_path,
    }
    result = {name: path.resolve() for name, path in paths.items()}
    if len(set(result.values())) != len(result):
        raise ValueError("Configure separate database files for the application, checkpoints, and usage ledger.")
    return result


def service_lock_path(config: AppConfig) -> Path:
    return config.video_checkpoint_path.with_suffix(".service.db")


@contextmanager
def offline_workspace(config: AppConfig) -> Iterator[None]:
    with (workspace_lock(service_lock_path(config)), media_lock(config),
          workspace_lock(dispatch_path(config)), publication_lock(config)):
        yield


def copy_database(source: Path, target: Path) -> None:
    with (closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src,
          closing(sqlite3.connect(target)) as dst):
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"SQLite integrity check failed for {source.name}.")
        dst.execute("PRAGMA journal_mode=DELETE")


def backup(config: AppConfig, destination: Path) -> None:
    paths = database_paths(config)
    destination = destination.resolve()
    with offline_workspace(config):
        if destination.exists() or not paths["application"].is_file():
            raise ValueError("Use a new backup directory and an existing application database.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".autotube-backup-", dir=destination.parent) as work:
            bundle = Path(work) / "bundle"
            bundle.mkdir(mode=0o700)
            included = []
            for name, source in paths.items():
                if source.is_file():
                    copy_database(source, bundle / f"{name}.sqlite")
                    included.append(name)
            (bundle / "manifest.json").write_text(json.dumps({
                "version": 1, "created_at": datetime.now(UTC).isoformat(), "databases": included,
            }, indent=2) + "\n", encoding="utf-8")
            bundle.rename(destination)


def restore(config: AppConfig, source: Path) -> None:
    paths = database_paths(config)
    with offline_workspace(config):
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        included = manifest["databases"]
        if (manifest["version"] != 1 or not isinstance(included, list) or "application" not in included
                or any(not isinstance(name, str) or name not in paths for name in included)
                or len(set(included)) != len(included)):
            raise ValueError("Unsupported or incomplete backup manifest.")
        for target in paths.values():
            if any(Path(str(target) + suffix).exists() for suffix in ("", "-wal", "-shm", "-journal")):
                raise ValueError("Move existing workspace database files and sidecars to a separate directory first.")

        staged, installed = {}, []
        try:
            for name in included:
                target = paths[name]
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(prefix=".autotube-restore-", dir=target.parent, delete=False) as temp:
                    staged[target] = Path(temp.name)
                copy_database(source / f"{name}.sqlite", staged[target])
            for target, temporary in staged.items():
                os.link(temporary, target)
                installed.append(target)
        except BaseException:
            for target in installed:
                target.unlink()
            raise
        finally:
            for temporary in staged.values():
                temporary.unlink(missing_ok=True)
