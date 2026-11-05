"""Initialize a new container volume, but never migrate or reset existing data."""
import os
from pathlib import Path
import sqlite3
import sys

# This script lives beside, not inside, the backend package in the image.
BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url


def _no_symlinks(path):
    if not path.is_absolute() or any(part == ".." for part in path.parts):
        raise ValueError("CONTAINER_PATH_MUST_BE_ABSOLUTE")
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError("CONTAINER_SYMLINK_PATH_REFUSED")


def prepare_database(database, storage, *, backend=BACKEND):
    import fcntl  # Startup runs inside Linux containers on both desktop platforms.
    database, storage, backend = Path(database), Path(storage), Path(backend)
    _no_symlinks(database)
    _no_symlinks(storage)
    database.parent.mkdir(parents=True, exist_ok=True)
    storage.mkdir(parents=True, exist_ok=True)
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", "sqlite:///" + str(database).replace("%", "%%"))
    heads = set(ScriptDirectory.from_config(config).get_heads())
    lock = database.parent / ".startup.lock"
    _no_symlinks(lock)
    # Only one initializer may inspect/create this named volume at a time.
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if database.exists():
            if not database.is_file():
                raise ValueError("DATABASE_MUST_BE_REGULAR_FILE")
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
                if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("DATABASE_INTEGRITY_FAILED; restore a verified backup")
                try:
                    revisions = {row[0] for row in connection.execute("SELECT version_num FROM alembic_version")}
                except sqlite3.DatabaseError as error:
                    raise RuntimeError("EXISTING_DATABASE_NEEDS_EXPLICIT_MIGRATION; back up first") from error
                if revisions != heads:
                    raise RuntimeError("EXISTING_DATABASE_NEEDS_EXPLICIT_MIGRATION; back up first")
            return "existing"
        if any(Path(str(database) + suffix).exists() or Path(str(database) + suffix).is_symlink()
               for suffix in ("-wal", "-shm", "-journal")):
            raise RuntimeError("ORPHANED_DATABASE_SIDECAR; inspect the volume before starting")
        descriptor = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        command.upgrade(config, "head")
        # Integration initialization creates settings/default project, not demo jobs.
        from app.repository import StateRepository
        repository = StateRepository("sqlite:///" + str(database), backend / "app/seed.json", app_mode="integration")
        repository.engine.dispose()
        return "created"


def main():
    from app.config import Settings
    settings = Settings()
    if settings.app_mode != "integration":
        raise ValueError("CONTAINER_REQUIRES_INTEGRATION_MODE; do not seed mock production data")
    url = make_url(settings.database_url)
    if url.drivername != "sqlite" or not url.database or url.database == ":memory:":
        raise ValueError("CONTAINER_REQUIRES_PERSISTENT_SQLITE")
    status = prepare_database(Path(url.database), settings.storage_root)
    print("Factory database: " + status + "; external engines are not bundled", flush=True)
    os.chdir(BACKEND)
    os.execv(sys.executable, [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0",
                             "--port", "8000", "--workers", "1"])


if __name__ == "__main__":
    main()
