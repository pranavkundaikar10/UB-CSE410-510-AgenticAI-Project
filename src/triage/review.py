"""Human review gate: decision checks, the 24-hour expiry and the run-state checkpointer.

FULL and PARTIAL drafts pause at the graph's `review` node (a LangGraph interrupt). The
run state is saved to SQLite (`output/checkpoints.db`), keyed by run_id, so a person can
decide later in a new process with `triage review <run_id>`. Only an approved, unchanged
report is exported (see triage.tools.export). Edits are not supported: reject with a
reason and start a new investigation.

MINIMUM and REFUSED runs never pause; nothing they produce can be exported.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REVIEW_TTL = timedelta(hours=24)
REVIEWABLE_LEVELS = ("FULL", "PARTIAL")
# Statuses a run can have once it reached the review gate. The service level stays the
# draft's (draft_status), so an exported PARTIAL is still PARTIAL.
REVIEW_STATUSES = frozenset({"awaiting_review", "exported", "rejected", "review_expired",
                             "export_blocked"})
RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MAX_REVIEWER_CHARS = 80
MAX_REASON_CHARS = 500

# Our own classes that live in the run state. LangGraph only reloads registered classes
# from a checkpoint (unregistered ones will be blocked in a future version).
CHECKPOINT_TYPES = [("triage.schemas", name) for name in (
    "Evidence", "CitedEvidence", "DraftReport", "FinalReportAction", "ToolCallAction",
    "ApprovalRecord")]


class ReviewError(ValueError):
    """The review request cannot be applied (bad input, or nothing awaiting review)."""


def checkpoint_db(output_dir: Path) -> Path:
    return output_dir / "checkpoints.db"


@contextmanager
def checkpointer(db_path: Path) -> Iterator[Any]:
    """A SqliteSaver on db_path that reloads only our registered state classes."""
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.checkpoint.sqlite import SqliteSaver

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    try:
        yield SqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES))
    finally:
        conn.close()


def check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.match(run_id or ""):
        raise ReviewError(f"unknown run id {run_id!r}: expected the 32-character id printed by investigate")
    return run_id


def check_decision(decision: str, reviewer: str | None, reason: str | None = None,
                   decided_at: datetime | None = None) -> dict[str, Any]:
    """Normalise one human decision. A reviewer name is required; a reason for reject."""
    if decision not in ("approve", "reject"):
        raise ReviewError("decision must be approve or reject")
    reviewer = (reviewer or "").strip()
    if not reviewer:
        raise ReviewError("a reviewer name is required")
    if len(reviewer) > MAX_REVIEWER_CHARS:
        raise ReviewError(f"reviewer name is longer than {MAX_REVIEWER_CHARS} characters")
    reason = (reason or "").strip() or None
    if decision == "reject" and reason is None:
        raise ReviewError("a reason is required to reject a report")
    if reason is not None and len(reason) > MAX_REASON_CHARS:
        raise ReviewError(f"reason is longer than {MAX_REASON_CHARS} characters")
    when = decided_at or datetime.now(timezone.utc)
    if when.tzinfo is None:
        raise ReviewError("decided_at must include a time zone")
    return {"decision": decision, "reviewer": reviewer, "reason": reason,
            "decided_at": when.astimezone(timezone.utc).isoformat()}


def is_expired(paused_at: str, decided_at: str) -> bool:
    """Checked when a decision arrives: nothing runs while a review is paused."""
    return datetime.fromisoformat(decided_at) - datetime.fromisoformat(paused_at) > REVIEW_TTL
