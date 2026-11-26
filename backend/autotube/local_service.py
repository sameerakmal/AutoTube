"""Run the single workspace service or print its launchd user agent."""

import argparse
import logging
import os
import plistlib
import sys
from logging.handlers import RotatingFileHandler

import uvicorn
from alembic.command import upgrade
from alembic.config import Config

from app.core.config import BACKEND_DIR, AppConfig
from app.core.execution import workspace_lock
from app.main import create_app
from app.services.maintenance import service_lock_path

LABEL = "com.autotube.local"


def launch_agent(port: int) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "autotube.local_service", "--port", str(port)],
        "WorkingDirectory": str(BACKEND_DIR),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ExitTimeOut": 120,
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--print-launch-agent", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.print_launch_agent:
        sys.stdout.buffer.write(launch_agent(args.port))
        return

    os.umask(0o077)
    config = AppConfig()
    with workspace_lock(service_lock_path(config)):
        config.log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            config.log_dir / "autotube.log", maxBytes=config.log_max_bytes,
            backupCount=config.log_backups, encoding="utf-8",
        )
        logging.basicConfig(handlers=[handler], level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s %(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        migration = Config(str(BACKEND_DIR / "alembic.ini"))
        upgrade(migration, "head")
        # Request access logs are disabled for the managed local service.
        uvicorn.run(create_app(config), host=args.host, port=args.port, log_config=None,
                    access_log=False, timeout_graceful_shutdown=60)


if __name__ == "__main__":
    main()
