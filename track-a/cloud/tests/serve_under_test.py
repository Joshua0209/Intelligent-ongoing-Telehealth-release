"""Run the ingest service for the acceptance tests, optionally dying at an exact point.

    before_commit  after the rows are written, before the transaction commits
    after_commit   after the transaction committed, before the response is sent

`os._exit` skips every cleanup handler, like `kill -9`: nothing is rolled back by this process, the
database server notices the dead connection by itself. The service code carries no fault hooks.
"""

from __future__ import annotations

import argparse
import os

import uvicorn

import telehealth_cloud.store as store
from telehealth_cloud.app import create_app
from telehealth_cloud.config import Settings

DIED = 70


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fault", choices=("none", "before_commit", "after_commit"), default="none")
    args = parser.parse_args()

    if args.fault == "before_commit":
        write_points = store._write_points

        def die_before_commit(*call_args: object, **call_kwargs: object) -> None:
            write_points(*call_args, **call_kwargs)
            os._exit(DIED)

        store._write_points = die_before_commit
    elif args.fault == "after_commit":
        accept = store.Store.accept

        def die_after_commit(self: store.Store, batch: object) -> store.Receipt:
            accept(self, batch)
            os._exit(DIED)

        store.Store.accept = die_after_commit

    uvicorn.run(create_app(Settings.from_env()), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
