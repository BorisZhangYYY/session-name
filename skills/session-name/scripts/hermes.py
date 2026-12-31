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
FORK_AFTER_ROW = "_fork_after_row_id"
MAX_LINEAGE_STEPS = 256
LINEAGE_COLUMNS = "id, parent_session_id, model_config, started_at, title"
# Fork number, category and date decorations in front of a topic.
TOPIC_PREFIX = re.compile(r"^(?:#\d+(?:\.\d+)*\s+|\[[^\]]+\]\s+|\d{8}[-\s]+)")
# Every column the own-work probe reads; a store missing one cannot be classified safely.
MESSAGE_COLUMNS = {"id", "session_id", "role", "content", "message_uid", "active"}
PREVIEW_CHARS = 200


def topic_of(title):
    """The topic of a title: fork number, category and date decorations removed, casefolded."""
    text = " ".join((title or "").split()).casefold()
    while True:
        stripped = TOPIC_PREFIX.sub("", text, count=1).strip()
        if stripped == text:
            return text
        text = stripped


def restates_ancestor(title, ancestors):
    """The ancestor title a generated fork title merely restates, or None when it names its own branch."""
    topic = topic_of(title)
    if not topic:
        return None
    for ancestor in ancestors:
        other = topic_of(ancestor)
        if not other:
            continue
        if topic == other or topic in other or other in topic:
            return ancestor
    return None


def _config(row):
    try:
        config = json.loads(row["model_config"] or "{}")
    except (TypeError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _edge(row):
    """How a row hangs off its parent: 'fork', 'delegate', 'continuation' or 'root'.

    A marker counts only when it names this row's own parent, because compression copies
    model_config onto every continuation; a copied marker must not turn a continuation into a fork.
    """
    parent = row["parent_session_id"]
    if not parent:
        return "root"
    config = _config(row)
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


def _ancestor_ids(connection, session_id, first_parent):
    """(ancestor session ids, nearest first, whether the whole chain resolved).

    The chain is incomplete when a named parent has no row: rows copied from it can no longer be
    recognized, so the caller must not call the rest of the transcript the fork's own work.
    """
    ids, seen, current = [], {session_id}, first_parent
    for _ in range(MAX_LINEAGE_STEPS):
        if not current or current in seen:
            return ids, True
        seen.add(current)
        ids.append(current)
        parent = connection.execute(
            "SELECT parent_session_id FROM sessions WHERE id = ?", (current,)
        ).fetchone()
        if parent is None:
            return ids, False
        current = parent[0]
    return ids, False


def _preview(text):
    """One line, bounded: enough to recognize a message, never the whole transcript."""
    return " ".join((text or "").split())[:PREVIEW_CHARS]


def _message(connection, query, params):
    row = connection.execute(query, params).fetchone()
    if row is None:
        return None
    return {"id": row[0], "role": row[1], "preview": _preview(row[2])}


def own_work(connection, session_id, parent_id, config):
    """What this fork added after the copied prefix, read-only; None when the store cannot tell.

    A row is inherited when it sits at or before the fork's own `_fork_after_row_id`, or when its
    `message_uid` also exists in an ancestor session (a fork of a fork copies the whole chain).
    Everything else on an active row is the fork's own work. The answer is None — never a guess —
    when the store has no `messages` table, when the copied prefix cannot be recognized, or when an
    ancestor row is missing so rows copied from it would pass for new work.
    """
    try:
        columns = {row[0] for row in connection.execute("SELECT name FROM pragma_table_info('messages')")}
    except sqlite3.Error:
        return None
    if not MESSAGE_COLUMNS <= columns:
        return None
    boundary = config.get(FORK_AFTER_ROW)
    if isinstance(boundary, bool) or not isinstance(boundary, int):
        boundary = None
    if boundary is not None:
        # The marker is only this fork's boundary when it names one of this fork's own rows.
        owned = connection.execute(
            "SELECT 1 FROM messages WHERE id = ? AND session_id = ?", (boundary, session_id)
        ).fetchone()
        if owned is None:
            boundary = None
    ancestors, resolved = _ancestor_ids(connection, session_id, parent_id)
    active = "FROM messages m WHERE m.session_id = ? AND m.active = 1"
    if not ancestors or not resolved:
        # A missing ancestor row hides rows copied from it; they would pass for the fork's own work.
        return None
    if boundary is None:
        # Without the row marker, a copied row that carries no uid cannot be told from new work.
        unclassified = connection.execute(
            f"SELECT COUNT(*) {active} AND m.message_uid IS NULL", (session_id,)
        ).fetchone()[0]
        if unclassified:
            return None
    clauses, params = [], []
    if boundary is not None:
        clauses.append("m.id <= ?")
        params.append(boundary)
    if ancestors:
        placeholders = ",".join("?" * len(ancestors))
        clauses.append(
            "m.message_uid IS NOT NULL AND EXISTS (SELECT 1 FROM messages p "
            f"WHERE p.session_id IN ({placeholders}) AND p.message_uid = m.message_uid)"
        )
        params.extend(ancestors)
    inherited = " OR ".join(f"({clause})" for clause in clauses)
    total = connection.execute(f"SELECT COUNT(*) {active}", (session_id,)).fetchone()[0]
    copied = connection.execute(
        f"SELECT COUNT(*) {active} AND ({inherited})", (session_id, *params)
    ).fetchone()[0]
    own = f"{active} AND NOT ({inherited})"
    return {
        "inheritedMessages": copied,
        "ownMessages": total - copied,
        "firstOwnMessage": _message(
            connection, f"SELECT m.id, m.role, m.content {own} ORDER BY m.id LIMIT 1", (session_id, *params)
        ),
        "lastOwnUserMessage": _message(
            connection,
            f"SELECT m.id, m.role, m.content {own} AND m.role = 'user' ORDER BY m.id DESC LIMIT 1",
            (session_id, *params),
        ),
    }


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
    parent_row = _row(connection, row["parent_session_id"])
    root_row = _row(connection, root_id)
    return {
        "fork": True,
        "path": ".".join(str(part) for part in reversed(segments)),
        "parentSessionId": row["parent_session_id"],
        "rootSessionId": root_id,
        "title": row["title"],
        # What the fork is a branch of, so its own topic can be told apart from it.
        "parentTitle": parent_row["title"] if parent_row is not None else None,
        "rootTitle": root_row["title"] if root_row is not None else None,
        # Where the copied prefix ends and the fork's own work begins; None when undecidable.
        "ownWork": own_work(connection, session_id, row["parent_session_id"], _config(row)),
    }


def check_generated_fork_title(title):
    """Refuse a generated fork title that merely restates its parent or root title."""
    sid, db = trusted_session()
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        info = fork_info(connection, sid)
    if not info["fork"]:
        return
    restated = restates_ancestor(title, [info.get("parentTitle"), info.get("rootTitle")])
    if restated:
        raise ValueError(
            f'Generated fork title restates its ancestor title "{restated}"; write a topic that names '
            "this fork's own branch, or apply an explicit title without --generated-title"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--title", help="Apply a title verbatim, then verify the current session")
    mode.add_argument("--prepare-generated-title", help="Preview Hermes-compatible spacing without accessing a session")
    mode.add_argument("--fork-info", action="store_true",
                      help="Report whether the current session is a fork and its fork number, without writing")
    parser.add_argument("--generated-title", action="store_true",
                        help="With --title: refuse a generated fork title that restates its parent or root title")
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
        if args.generated_title:
            if args.title is None:
                raise ValueError("--generated-title requires --title")
            check_generated_fork_title(args.title)
        status, sid = rename(args.title)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"session-name: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": status, "sessionId": sid, "title": args.title}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
