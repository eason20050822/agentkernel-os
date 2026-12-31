"""Read a local review queue, or apply one explicit, independently verified decision.

No HTTP routes, network calls, refunds, new jobs or automatic restarts. Writing
requires a local operator with both file access and an up-to-date review ticket.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from pydantic import Field, ValidationError

from backend.kernel.journal import IntegrityError
from backend.kernel.outbox import Review, resolve
from backend.kernel.store import EventStore
from backend.models import Contract, Key


class Ticket(Contract):
    run_id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,128}$")
    step: Key
    review: Review


def queue(path: Path) -> list[dict]:
    # mode=ro also prevents typos from creating a new, empty journal.
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as reader:
        reader.row_factory = sqlite3.Row
        rows = reader.execute(
            """SELECT o.run_id,o.step,o.policy,o.idempotency_key,o.request_hash,
                      o.fencing_token,o.updated_seq,r.state
               FROM side_effect_outbox o JOIN runs r ON r.run_id=o.run_id
               WHERE o.phase='AMBIGUOUS_SIDE_EFFECT' AND r.status=o.phase
               ORDER BY o.updated_seq"""
        )
        result = []
        for row in rows:
            item = dict(row)
            state = json.loads(item.pop("state"))
            item["stop_after_review"] = state.get("stop_after_review", {}).get("terminal")
            result.append(item)
        return result


def apply_ticket(path: Path, ticket: Ticket) -> dict:
    if not any(
        row["run_id"] == ticket.run_id
        and row["step"] == ticket.step
        and row["fencing_token"] == ticket.review.fencing_token
        for row in queue(path)
    ):
        raise IntegrityError("no matching open review")
    with EventStore(path, full_sync=True) as store:
        store.replay(ticket.run_id)
        # resolve compares the generation again under BEGIN IMMEDIATE.
        status = resolve(store, ticket.run_id, ticket.step, ticket.review)
        store.replay(ticket.run_id)
        return {"run_id": ticket.run_id, "step": ticket.step, "status": status}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True, help="existing runtime SQLite journal")
    parser.add_argument("--resolve", type=Path, metavar="TICKET.json", help="record one decision")
    args = parser.parse_args()
    try:
        if args.resolve:
            result = apply_ticket(args.db, Ticket.model_validate_json(args.resolve.read_bytes()))
        else:
            result = queue(args.db)
    except (
        OSError,
        sqlite3.Error,
        IntegrityError,
        ValidationError,
        KeyError,
        json.JSONDecodeError,
    ):
        # Avoid printing submitted receipt data or a Pydantic input dump.
        parser.error("check the journal, ticket fields and current review generation")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
