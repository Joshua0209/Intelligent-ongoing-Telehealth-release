"""`telehealth-cloud wearable ...`: the operator's side of the Garmin integration (docs/track-a/garmin-design.md).

    issue-code      a single-use enrolment code for one participant (shown once)
    load            read the raw objects the receiver stored into the wearable tables
    refresh-tokens  renew the stored Garmin tokens that are close to expiry
    predict         forecast the distribution of tomorrow's RHR for every participant with a model file and store it
    withdraw        a participant leaves the study

They run where the AWS credentials are: `load`, `refresh-tokens` and `withdraw` as scheduled or one-off ECS
tasks (they reach the telemetry database), `issue-code` from the operator's own shell. `predict` needs only the
telemetry database and a model file (`--model` or TELEHEALTH_RISK_MODEL_FILE), no AWS name. Names come from the
environment the stack's outputs describe:

    TELEHEALTH_WEARABLE_TABLE             DynamoDB table of the authorization registry
    TELEHEALTH_WEARABLE_BUCKET            S3 bucket of the raw objects
    TELEHEALTH_WEARABLE_TOKEN_PREFIX      Secrets Manager prefix of the stored tokens
    TELEHEALTH_WEARABLE_CLIENT_SECRET_ID  Secrets Manager secret with the Garmin client id and secret
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime

import boto3
import psycopg
from botocore.exceptions import BotoCoreError, ClientError

from telehealth_cloud import wearable_loader
from telehealth_cloud.garmin_oauth import Client, GarminApi, TokenVault
from telehealth_cloud.garmin_registry import LinkRegistry
from telehealth_cloud.risk import predict as risk_predict
from telehealth_cloud.risk.forecast import load_forecaster

DEFAULT_CODE_TTL_DAYS = 14.0


@dataclass(frozen=True)
class AwsNames:
    table: str | None = None
    bucket: str | None = None
    token_prefix: str | None = None
    client_secret_id: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AwsNames:
        env = os.environ if env is None else env
        return cls(
            table=env.get("TELEHEALTH_WEARABLE_TABLE"),
            bucket=env.get("TELEHEALTH_WEARABLE_BUCKET"),
            token_prefix=env.get("TELEHEALTH_WEARABLE_TOKEN_PREFIX"),
            client_secret_id=env.get("TELEHEALTH_WEARABLE_CLIENT_SECRET_ID"),
        )

    def need(self, *fields: str) -> None:
        missing = [f"TELEHEALTH_WEARABLE_{field.upper()}" for field in fields if not getattr(self, field)]
        if missing:
            raise ValueError("set " + ", ".join(missing))


def add_commands(commands: argparse._SubParsersAction) -> None:  # noqa: SLF001 - argparse has no public name for it
    wearable = commands.add_parser("wearable", help="Garmin wearable data: enrolment codes, loader, tokens, withdrawal")
    sub = wearable.add_subparsers(dest="wearable_command", required=True)

    code = sub.add_parser("issue-code", help="create a single-use enrolment code for a participant and print it")
    code.add_argument("--participant", required=True, help="the study participant code the Garmin account will belong to")
    code.add_argument("--deployment", required=True)
    code.add_argument("--ttl-days", type=float, default=DEFAULT_CODE_TTL_DAYS)

    loader = sub.add_parser("load", help="load the raw Garmin objects in S3 into the wearable tables")
    loader.add_argument("--reload", action="store_true", help="read every object again, for example after a period was corrected")

    sub.add_parser("refresh-tokens", help="renew stored Garmin tokens whose refresh token expires within 30 days")

    predict = sub.add_parser("predict", help="forecast the distribution of tomorrow's RHR for every participant and store it")
    predict.add_argument("--model", default=os.environ.get("TELEHEALTH_RISK_MODEL_FILE"), help="the risk-model.v2 file, a path or s3://bucket/key (restricted: it is never committed)")
    predict.add_argument("--as-of", type=date.fromisoformat, help="the last origin day, YYYY-MM-DD (default: today, UTC; the forecast is about the day after the origin day, so with the 07:00 Taipei schedule, when UTC is still the day before, the newest origin is Taipei's yesterday and its target is Taipei's today)")
    predict.add_argument("--days", type=int, default=7, help="how many origin days to forecast, ending on --as-of; a late or corrected day is replaced")
    predict.add_argument(
        "--min-history-days",
        type=int,
        help="proof of concept: forecast with fewer days of RHR than the model was trained to need (real days only, nothing filled in); the rows say so",
    )

    withdraw = sub.add_parser(
        "withdraw",
        help="a participant leaves the study: end the periods, revoke their codes, unregister at Garmin, drop tokens",
    )
    withdraw.add_argument("--participant", required=True)
    data = withdraw.add_mutually_exclusive_group(required=True)
    data.add_argument(
        "--delete-data", dest="delete_data", action="store_true", help="also delete their raw objects and database rows"
    )
    data.add_argument(
        "--keep-data", dest="delete_data", action="store_false", help="keep what was collected, as the consent document says"
    )


def _api(names: AwsNames) -> GarminApi:
    names.need("client_secret_id")
    secret = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=names.client_secret_id)["SecretString"])
    return GarminApi(Client(secret["client_id"], secret["client_secret"]))


def run(args: argparse.Namespace, database_url: str, names: AwsNames | None = None) -> int:
    names = names or AwsNames.from_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return _dispatch(args, database_url, names)
    except (ValueError, KeyError, wearable_loader.WithdrawFailed) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except (ClientError, BotoCoreError, psycopg.Error) as error:
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, database_url: str, names: AwsNames) -> int:
    match args.wearable_command:
        case "issue-code":
            names.need("table")
            if not args.ttl_days > 0:
                raise ValueError("--ttl-days must be positive")
            registry = LinkRegistry(boto3.resource("dynamodb").Table(names.table))
            code = registry.issue_code(args.participant, args.deployment, args.ttl_days * 86400)
            print(f"participant: {args.participant}\nenrollment_code: {code}")
            print(f"valid for {args.ttl_days:g} days, single use; shown once, only its hash is stored")
            return 0
        case "load":
            names.need("table", "bucket")
            registry = LinkRegistry(boto3.resource("dynamodb").Table(names.table))
            with psycopg.connect(database_url, autocommit=True) as conn:
                try:
                    report = wearable_loader.load(conn, boto3.client("s3"), names.bucket, registry, reload=args.reload)
                except wearable_loader.LoaderBusy:
                    print("another loader run or a withdrawal holds the lock; nothing done")
                    return 1
            print(
                f"objects {report.objects}, loaded {report.loaded}, unauthorized records {report.unauthorized},"
                f" rejected records {report.rejected}, unreadable objects {report.failed_objects}, "
                + ", ".join(f"{name} {count}" for name, count in sorted(report.outcomes.items()))
            )
            return 0 if report.ok else 1
        case "predict":
            if not args.model:
                raise ValueError("no model file: give --model or set TELEHEALTH_RISK_MODEL_FILE")
            forecaster = load_forecaster(args.model, min_history_days=args.min_history_days)
            as_of = args.as_of or datetime.now(UTC).date()
            with psycopg.connect(database_url, autocommit=True) as conn:
                report = risk_predict.predict(conn, forecaster, as_of=as_of, days=args.days)
            print(risk_predict.describe(report))
            return 0
        case "refresh-tokens":
            names.need("token_prefix", "client_secret_id")
            vault = TokenVault(boto3.client("secretsmanager"), names.token_prefix)
            refreshed, failed = wearable_loader.refresh_tokens(vault, _api(names))
            print(f"refreshed {refreshed}, failed {failed}")
            return 0 if not failed else 1
        case "withdraw":
            names.need("table", "token_prefix", "client_secret_id")
            if args.delete_data:
                names.need("bucket")
            registry = LinkRegistry(boto3.resource("dynamodb").Table(names.table))
            vault = TokenVault(boto3.client("secretsmanager"), names.token_prefix)
            with psycopg.connect(database_url, autocommit=True) as conn:
                report = wearable_loader.withdraw(
                    args.participant,
                    registry=registry,
                    vault=vault,
                    api=_api(names),
                    s3=boto3.client("s3"),
                    bucket=names.bucket or "",
                    conn=conn if args.delete_data else None,
                    delete_data=args.delete_data,
                )
            if not report.users:
                print(f"no Garmin account is linked to participant {args.participant!r}; revoked {report.codes_revoked} unused code(s)")
                return 0 if report.codes_revoked else 1
            print(
                f"{len(report.users)} Garmin account(s); unregistered {report.unregistered}, failed {report.failed};"
                f" revoked {report.codes_revoked} unused code(s); deleted {report.objects_deleted} objects and"
                f" {report.rows_deleted} rows"
            )
            if report.shared:
                print(
                    f"{len(report.shared)} account(s) also had periods of another participant: their data was not"
                    " deleted and needs a decision by hand"
                )
            return 0 if not report.failed else 1
    raise ValueError(f"unknown command {args.wearable_command!r}")
