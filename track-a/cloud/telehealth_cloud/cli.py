"""`telehealth-cloud migrate | serve | reconcile | admin | wearable`."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading

import uvicorn

from telehealth_cloud import admin, wearable_cli
from telehealth_cloud.app import create_app
from telehealth_cloud.config import Settings
from telehealth_cloud.db import CONTROL_MIGRATIONS, READER_ROLE, migrate, set_reader_password
from telehealth_cloud.device_app import create_device_app
from telehealth_cloud.provisioning import create_provisioning_app
from telehealth_cloud.query_app import create_query_app
from telehealth_cloud.reconcile import run_loop


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telehealth-cloud", description=__doc__)
    parser.add_argument("--database-url", help="telemetry store; default: TELEHEALTH_DATABASE_URL")
    parser.add_argument("--control-database-url", help="control store; default: TELEHEALTH_CONTROL_DATABASE_URL")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="apply pending schema migrations to the telemetry and control stores")
    admin.add_commands(commands)
    wearable_cli.add_commands(commands)
    serve = commands.add_parser(
        "serve",
        help="run the ingest service; --role provisioning, device or query runs the other services",
    )
    serve.add_argument("--role", choices=("ingest", "provisioning", "device", "query"), default="ingest")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    reconcile = commands.add_parser(
        "reconcile", help="compare what each Pi delivered with what the cloud holds and request a backfill for a gap"
    )
    reconcile.add_argument("--interval", type=float, default=30.0, help="seconds between comparisons")
    args = parser.parse_args(argv)

    settings = Settings.from_env(database_url=args.database_url, control_database_url=args.control_database_url)
    if args.command == "migrate":
        for store, url, directory in (
            ("telemetry", settings.database_url, "migrations"),
            ("control", settings.control_database_url, CONTROL_MIGRATIONS),
        ):
            applied = migrate(url, directory)
            print(f"{store}: applied " + (", ".join(applied) or "nothing, already up to date"))
            if settings.reader_password:
                set_reader_password(url, settings.reader_password)
                print(f"{store}: login enabled for {READER_ROLE}")
        return 0
    if args.command == "admin":
        return admin.run(args, settings.control_database_url)
    if args.command == "wearable":
        return wearable_cli.run(args, settings.database_url)
    # The services' own loggers (rejections with their reason, warnings) log below the root logger's default
    # level, so without this they are dropped and only uvicorn's access lines reach the output.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "reconcile":
        if not args.interval > 0:
            parser.error("--interval must be positive")
        stop = threading.Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stop.set())
        run_loop(settings, args.interval, stop)
        return 0
    apps = {
        "ingest": create_app,
        "provisioning": create_provisioning_app,
        "device": create_device_app,
        "query": create_query_app,
    }
    # uvicorn's proxy-headers middleware rewrites the client address from X-Forwarded-For when the socket peer is
    # loopback, and the Query API's rate limits read that address. Its own source rule (`admission.client_source`,
    # TELEHEALTH_TRUSTED_PROXY_HOPS) is the one place that decides which hops to trust, so the middleware is off there.
    # The other services read no client address: identity comes from the certificate headers the gateway overwrites.
    uvicorn.run(apps[args.role](settings), host=args.host, port=args.port, proxy_headers=args.role != "query")
    return 0


if __name__ == "__main__":
    sys.exit(main())
