"""`telehealth-edge collect | uplink | heartbeat | enroll | replay`."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import ssl
import tempfile
import threading
from pathlib import Path

from .config import CLOCK_MODES, ORIGINS, Settings


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="telehealth-edge", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--db", type=Path, help="SQLite file (env TELEHEALTH_DB)")
        sub.add_argument("--clock", choices=CLOCK_MODES, help="how to judge the Pi clock (env TELEHEALTH_CLOCK)")

    collect = commands.add_parser("collect", help="read the UNO serial stream into SQLite")
    add_common(collect)
    collect.add_argument(
        "--port", help="serial URL or path (env TELEHEALTH_SERIAL_PORT); e.g. rfc2217://localhost:4000"
    )
    collect.add_argument("--device-id", help="local device identity (env TELEHEALTH_DEVICE_ID)")
    collect.add_argument("--origin", choices=ORIGINS, help="stored with every stream (env TELEHEALTH_ORIGIN)")
    collect.add_argument(
        "--deployment-id",
        help="bind every saved record to this deployment and queue it for the cloud (env TELEHEALTH_DEPLOYMENT_ID)",
    )

    uplink = commands.add_parser("uplink", help="freeze queued records into batches and send them to the cloud")
    add_common(uplink)
    uplink.add_argument("--cloud-url", help="ingest base URL (env TELEHEALTH_CLOUD_URL)")

    heartbeat = commands.add_parser("heartbeat", help="report this Pi's state to the cloud and apply the configuration it answers with")
    add_common(heartbeat)
    heartbeat.add_argument("--cloud-url", help="device API base URL (env TELEHEALTH_CLOUD_URL)")

    enroll = commands.add_parser("enroll", help="pair this Pi with the cloud: claim token in, client certificate out")
    enroll.add_argument("--identity-dir", type=Path, help="where the key, certificate and CA are kept (env TELEHEALTH_IDENTITY_DIR)")
    enroll.add_argument("--provision-url", required=True, help="the pairing listener, e.g. https://provision.example:8444")
    enroll.add_argument("--reporter-id", required=True, help="the id the operator registered for this Pi")
    enroll.add_argument(
        "--claim-token", help="one-time pairing token (env TELEHEALTH_CLAIM_TOKEN, which keeps it out of the shell history)"
    )
    enroll.add_argument("--ca-cert", type=Path, help="PEM of the project root CA; kept and used for every later connection")

    play = commands.add_parser("replay", help="play a scenario file through a virtual serial port")
    play.add_argument("scenario", type=Path)
    play.add_argument("--link", type=Path, default=Path(tempfile.gettempdir()) / "telehealth-uno-sim")
    play.add_argument("--speed", type=float, default=1.0, help="time scale; above 1 compresses every wait")
    play.add_argument("--interval-ms", type=int, default=1000, help="cadence until a boot line sets one")
    play.add_argument("--plug-delay", type=float, default=2.0, help="seconds of silence after a (re)plug")
    play.add_argument("--loop", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.command == "replay":
        from .replay import run

        try:
            run(
                args.scenario,
                args.link,
                speed=args.speed,
                loop=args.loop,
                interval_ms=args.interval_ms,
                plug_delay_s=args.plug_delay,
            )
        except KeyboardInterrupt:
            pass
        return

    if args.command == "enroll":
        raise SystemExit(_enroll(args))

    settings = _settings(args)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    if args.command == "collect":
        from .collector import run_collector

        run_collector(settings, stop)
    else:
        from .heartbeat import run_heartbeat
        from .identity import IdentityError
        from .uplink import run_uplink

        try:
            (run_uplink if args.command == "uplink" else run_heartbeat)(settings, stop)
        except IdentityError as error:
            raise SystemExit(f"error: {error}") from error


def _enroll(args: argparse.Namespace) -> int:
    from . import identity

    token = args.claim_token or os.environ.get("TELEHEALTH_CLAIM_TOKEN")
    if not token:
        print("error: a claim token is required (--claim-token or TELEHEALTH_CLAIM_TOKEN)")
        return 2
    identity_dir = args.identity_dir or Path(os.environ.get("TELEHEALTH_IDENTITY_DIR", str(Settings.identity_dir)))
    ca_pem = args.ca_cert.read_bytes() if args.ca_cert else None
    try:
        # The pairing connection trusts the CA given now; the cloud's certificates come from the same CA.
        context = ssl.create_default_context(cadata=ca_pem.decode() if ca_pem else None)
        validity = identity.enroll(identity_dir, args.reporter_id, token, identity.https_sender(args.provision_url, context), ca_pem)
    except identity.IdentityError as error:
        print(f"error: {error}")
        return 1
    print(f"paired as {args.reporter_id}; certificate valid until {validity.not_after:%Y-%m-%d %H:%M} UTC; stored in {identity_dir}")
    return 0


def _settings(args: argparse.Namespace) -> Settings:
    return Settings.from_env(
        role=args.command,
        db_path=args.db,
        clock_mode=args.clock,
        serial_port=getattr(args, "port", None),
        device_id=getattr(args, "device_id", None),
        origin=getattr(args, "origin", None),
        deployment_id=getattr(args, "deployment_id", None),
        cloud_url=getattr(args, "cloud_url", None),
    )


if __name__ == "__main__":
    main()
