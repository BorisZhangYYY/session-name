"""Rename exactly the current Hermes session via the host CLI, or report its fork number; SQLite is read-only."""

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import unicodedata


def read_title(db, session_id, new_title):
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(
            "SELECT id, title FROM sessions WHERE id = ? OR title = ?",
            (session_id, new_title),
        ).fetchall()
    current = next((row for row in rows if row[0] == session_id), None)
    if current is None:
        raise ValueError("No exact session in this Hermes profile; refusing to resolve by name or prefix")
    if any(row[0] != session_id for row in rows):
        raise ValueError("Another session already has this title; choose a different title")
    return current[1]


def prepare_title(title, *, generated=False):
    invisible = r"[\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ufffc\ufff9-\ufffb]"
    normalized = " ".join(title.split())
    if (not normalized or (not generated and title != normalized) or re.search(invisible, title)
            or any(unicodedata.category(char) in {"Cc", "Cs"} for char in title)):
        raise ValueError("Hermes cannot preserve this title's whitespace or invisible characters")
    return normalized


def trusted_session():
    sid = os.environ.get("HERMES_SESSION_ID", "")
    home = os.environ.get("HERMES_HOME")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sid) or not home or not Path(home).is_absolute():
        raise ValueError("Trusted current HERMES_SESSION_ID and absolute HERMES_HOME are required")
    return sid, (Path(home) / "state.db").resolve()


def rename(title):
    sid, db = trusted_session()
    # Reject an explicit title the host would modify; never rewrite it here.
    prepare_title(title)
    before = read_title(db, sid, title)
    if before == title:
        return "unchanged", sid
    # Some older Hermes releases did not enforce the dedicated Bot Chat name.
    if before == "Bot Chat" or title == "Bot Chat":
        raise ValueError("Refusing to change a reserved Bot Chat title")
    result = subprocess.run(
        ["hermes", "sessions", "rename", "--", sid, title],
        capture_output=True, text=True, timeout=30, check=False,
    )
    if result.returncode:
        raise ValueError("Hermes did not confirm the rename: " + (result.stderr or result.stdout).strip())
    if read_title(db, sid, title) != title:
        raise ValueError("Rename requested, but the same session did not read back with the exact title")
    return "renamed", sid


FORK_MARKER = "_branched_from"
DELEGATE_MARKER = "_delegate_from"
MAX_LINEAGE_STEPS = 256
LINEAGE_COLUMNS = "id, parent_session_id, model_config, started_at, title"


def _edge(row):
    """How a row hangs off its parent: 'fork', 'delegate', 'continuation' or 'root'.

    A marker counts only when it names this row's own parent, because compression copies
    model_config onto every continuation; a copied marker must not turn a continuation into a fork.
    """
    parent = row["parent_session_id"]
    if not parent:
        return "root"
    try:
        config = json.loads(row["model_config"] or "{}")
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    if config.get(FORK_MARKER) == parent:
        return "fork"
    if config.get(DELEGATE_MARKER) == parent:
        return "delegate"
    return "continuation"


def _row(connection, session_id):
    return connection.execute(
        f"SELECT {LINEAGE_COLUMNS} FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()


def _fork_ordinal(connection, child_id, anchor_id):
    """1-based position of `child_id` among the forks anchored at `anchor_id`, oldest first.

    The anchor's own forks and the forks of its continuations (compression, /reset) form one
    group, so a fork taken from a compressed fork still numbers under the original fork.
    """
    siblings = []
    seen = {anchor_id}
    pending = [anchor_id]
    while pending:
        rows = connection.execute(
            f"SELECT {LINEAGE_COLUMNS} FROM sessions WHERE parent_session_id = ?", (pending.pop(),)
        ).fetchall()
        for row in rows:
            edge = _edge(row)
            if edge == "fork":
                siblings.append(row)
            elif edge == "continuation" and row["id"] not in seen:
                seen.add(row["id"])
                pending.append(row["id"])
    order = sorted(siblings, key=lambda row: (row["started_at"] or 0.0, row["id"]))
    ids = [row["id"] for row in order]
    if child_id not in ids:
        raise ValueError("Fork lineage is inconsistent in this Hermes profile; refusing to guess a fork number")
    return ids.index(child_id) + 1


def fork_info(connection, session_id):
    """Fork facts for the current session, read-only. `path` is the dotted fork number."""
    row = _row(connection, session_id)
    if row is None:
        raise ValueError("No exact session in this Hermes profile; refusing to resolve by name or prefix")
    if _edge(row) != "fork":
        return {"fork": False, "title": row["title"]}
    segments = []
    root_id = row["parent_session_id"]
    current = row
    seen_forks = {session_id}
    for _ in range(MAX_LINEAGE_STEPS):
        anchor = _row(connection, current["parent_session_id"])
        walked = {current["id"]}
        if anchor is not None:
            walked.add(anchor["id"])
        while anchor is not None and _edge(anchor) == "continuation":
            parent = _row(connection, anchor["parent_session_id"])
            if parent is None or parent["id"] in walked:
                break
            walked.add(parent["id"])
            anchor = parent
        root_id = anchor["id"] if anchor is not None else current["parent_session_id"]
        segments.append(_fork_ordinal(connection, current["id"], root_id))
        if anchor is None or _edge(anchor) != "fork" or anchor["id"] in seen_forks:
            break
        seen_forks.add(anchor["id"])
        current = anchor
    return {
        "fork": True,
        "path": ".".join(str(part) for part in reversed(segments)),
        "parentSessionId": row["parent_session_id"],
        "rootSessionId": root_id,
        "title": row["title"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--title", help="Apply a title verbatim, then verify the current session")
    mode.add_argument("--prepare-generated-title", help="Preview Hermes-compatible spacing without accessing a session")
    mode.add_argument("--fork-info", action="store_true",
                      help="Report whether the current session is a fork and its fork number, without writing")
    args = parser.parse_args()
    try:
        if args.prepare_generated_title is not None:
            print(prepare_title(args.prepare_generated_title, generated=True))
            return 0
        if args.fork_info:
            sid, db = trusted_session()
            with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                info = fork_info(connection, sid)
            print(json.dumps(info, ensure_ascii=False))
            return 0
        status, sid = rename(args.title)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"session-name: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": status, "sessionId": sid, "title": args.title}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
