"""Rename exactly the current local Claude Code session via Anthropic's Agent SDK, or report its fork number."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import unicodedata

UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# A copied transcript names the session its rows came from in one of these fields.
MARKERS = (b'"forkedFrom"', b'"requestSessionId"')
MAX_LINEAGE = 64
MESSAGE_TYPES = {"user", "assistant"}
PREVIEW_CHARS = 200
# Fork number, category and date decorations in front of a topic.
TOPIC_PREFIX = re.compile(r"^(?:#\d+(?:\.\d+)*\s+|\[[^\]]+\]\s+|\d{8}[-\s]+)")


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


def _session_id():
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not UUID.fullmatch(sid):
        raise ValueError("Trusted current CLAUDE_CODE_SESSION_ID (UUID) is required")
    return sid


def _projects_dir():
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return Path(config) / "projects"


def _find_session_file(session_id):
    matches = sorted(_projects_dir().glob(f"*/{session_id}.jsonl"))
    if not matches:
        raise ValueError("No exact local Claude Code session found")
    if len(matches) > 1:
        raise ValueError("More than one local transcript claims this Claude Code session id")
    return matches[0]


def _entries(path):
    with path.open(encoding="utf8", errors="replace") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                yield entry


def _has_marker(path):
    """Cheap byte scan so ordinary transcripts are never JSON-parsed."""
    with path.open("rb") as handle:
        tail = b""
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                return False
            window = tail + chunk
            if any(marker in window for marker in MARKERS):
                return True
            tail = window[-32:]


def _scan(path, own):
    """Copy markers in one transcript: (origin session ids, marker name, title, is_sidechain)."""
    origins, signal, custom, auto, sidechain, first = set(), None, None, None, False, True
    for entry in _entries(path):
        if first:
            sidechain = bool(entry.get("isSidechain"))
            first = False
        forked = entry.get("forkedFrom")
        if isinstance(forked, dict) and isinstance(forked.get("sessionId"), str) and forked["sessionId"] != own:
            origins.add(forked["sessionId"])
            signal = signal or "forkedFrom"
        request = entry.get("requestSessionId")
        if isinstance(request, str) and request != own:
            origins.add(request)
            signal = signal or "requestSessionId"
        if isinstance(entry.get("customTitle"), str) and entry["customTitle"].strip():
            custom = entry["customTitle"]
        if isinstance(entry.get("aiTitle"), str) and entry["aiTitle"].strip():
            auto = entry["aiTitle"]
    return origins, signal, custom or auto, sidechain


def _parent(origins):
    """The immediate parent among the origin ids: the deepest one, whose own origins include the rest.

    A fork of a fork keeps the markers of every session its copied rows were produced in, so the
    parent is the origin that is not itself an origin of the other origins.
    """
    if len(origins) == 1:
        return next(iter(origins))
    ambiguous = "Fork lineage is ambiguous in this Claude Code store; refusing to guess a fork number"
    deepest = []
    for candidate in sorted(origins):
        try:
            candidate_origins = _scan(_find_session_file(candidate), candidate)[0]
        except ValueError:
            raise ValueError(ambiguous) from None
        if origins - {candidate} <= candidate_origins:
            deepest.append(candidate)
    if len(deepest) != 1:
        raise ValueError(ambiguous)
    return deepest[0]


def _created(path):
    stat = path.stat()
    return getattr(stat, "st_birthtime", None) or stat.st_mtime


def _all_forks():
    """{parent session id: [(created, session id)]} for every forked transcript in the store.

    A fork resumed from another working directory is written into that directory's project folder,
    so siblings are collected store-wide instead of from the parent's folder alone.
    """
    forks = {}
    for path in sorted(_projects_dir().glob("*/*.jsonl")):
        own = path.stem
        if not UUID.fullmatch(own) or not _has_marker(path):
            continue
        origins = _scan(path, own)[0]
        if origins:
            forks.setdefault(_parent(origins), []).append((_created(path), own))
    return forks


def _text(entry):
    """One bounded line of a message row, for recognizing where the fork's own work starts."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [block.get("text", "") for block in content
                 if isinstance(block, dict) and isinstance(block.get("text"), str)]
    else:
        parts = []
    return " ".join(" ".join(parts).split())[:PREVIEW_CHARS]


def _copied_from(entry, own):
    """The session a copied row came from, or None when the row carries no copy marker."""
    forked = entry.get("forkedFrom")
    if isinstance(forked, dict) and isinstance(forked.get("sessionId"), str) and forked["sessionId"] != own:
        return forked["sessionId"]
    request = entry.get("requestSessionId")
    if isinstance(request, str) and request != own:
        return request
    return None


def own_work(own, chain):
    """What this fork added after the copied prefix; None when the store cannot tell.

    A fork copies its ancestors' rows with their original `uuid`s, so a row is inherited when its
    uuid exists in an ancestor transcript or when it carries a copy marker naming another session.
    Copied user rows carry no marker, which is why the uuid match is the primary signal.
    """
    inherited_uuids = set()
    for ancestor in chain[1:]:
        try:
            path = _find_session_file(ancestor)
        except ValueError:
            return None
        for entry in _entries(path):
            uuid = entry.get("uuid")
            if isinstance(uuid, str):
                inherited_uuids.add(uuid)
    inherited = own_messages = 0
    first_own = last_own_user = None
    for entry in _entries(_find_session_file(own)):
        if entry.get("type") not in MESSAGE_TYPES:
            continue
        uuid = entry.get("uuid")
        copied = _copied_from(entry, own) is not None
        if not isinstance(uuid, str) and not copied:
            # Neither signal: this row cannot be told apart from the copied prefix.
            return None
        if copied or (isinstance(uuid, str) and uuid in inherited_uuids):
            inherited += 1
            continue
        own_messages += 1
        row = {"id": uuid, "role": entry.get("type"), "preview": _text(entry)}
        if first_own is None:
            first_own = row
        if entry.get("type") == "user":
            last_own_user = row
    return {
        "inheritedMessages": inherited,
        "ownMessages": own_messages,
        "firstOwnMessage": first_own,
        "lastOwnUserMessage": last_own_user,
    }


def fork_info():
    """Fork facts for the current session, read from its transcript only. `path` is the fork number."""
    own = _session_id()
    origins, signal, title, sidechain = _scan(_find_session_file(own), own)
    if sidechain or not origins:
        return {"fork": False, "title": title}
    chain, seen, current = [own], {own}, origins
    while current:
        if len(chain) > MAX_LINEAGE:
            raise ValueError("Claude Code fork lineage is too deep to resolve safely")
        parent = _parent(current)
        if parent in seen:
            raise ValueError("Claude Code fork lineage contains a cycle; refusing to guess a fork number")
        seen.add(parent)
        chain.append(parent)
        current = _scan(_find_session_file(parent), parent)[0]
    forks_by_parent = _all_forks()
    segments = []
    for level in range(len(chain) - 1):
        child, parent = chain[level], chain[level + 1]
        siblings = sorted(forks_by_parent.get(parent, []))
        ids = [session for _, session in siblings]
        if child not in ids:
            raise ValueError("Fork lineage is inconsistent in this Claude Code store: "
                             f"{child} is not among the forks of {parent}")
        segments.append(ids.index(child) + 1)
    return {
        "fork": True,
        "path": ".".join(str(part) for part in reversed(segments)),
        "parentSessionId": chain[1],
        "rootSessionId": chain[-1],
        "title": title,
        "signal": signal,
        # What the fork is a branch of, so its own topic can be told apart from it.
        "parentTitle": _scan(_find_session_file(chain[1]), chain[1])[2],
        "rootTitle": _scan(_find_session_file(chain[-1]), chain[-1])[2],
        # Where the copied prefix ends and the fork's own work begins; None when undecidable.
        "ownWork": own_work(own, chain),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--title", help="Apply a title verbatim, then verify the current session")
    mode.add_argument("--fork-info", action="store_true",
                      help="Report whether the current session is a fork and its fork number, without writing")
    parser.add_argument("--generated-title", action="store_true",
                        help="With --title: refuse a generated fork title that restates its parent or root title")
    args = parser.parse_args()
    try:
        sid = _session_id()
    except ValueError as exc:
        parser.error(str(exc))
    if args.fork_info:
        try:
            print(json.dumps(fork_info(), ensure_ascii=False))
            return 0
        except (OSError, ValueError) as exc:
            print(f"session-name: {exc}", file=sys.stderr)
            return 1
    title = args.title
    if not title or title != title.strip() or any(
        unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in title
    ):
        parser.error("Title must be a nonempty single line without leading/trailing whitespace or control characters")
    if args.generated_title:
        # Fail closed: an unresolvable lineage means the ancestors cannot be compared at all.
        try:
            info = fork_info()
        except (OSError, ValueError) as exc:
            print(f"session-name: {exc}", file=sys.stderr)
            return 1
        restated = restates_ancestor(title, [info.get("parentTitle"), info.get("rootTitle")]) if info["fork"] else None
        if restated:
            print(f'session-name: Generated fork title restates its ancestor title "{restated}"; write a topic '
                  "that names this fork's own branch, or apply an explicit title without --generated-title",
                  file=sys.stderr)
            return 1
    try:
        from claude_agent_sdk import get_session_info, rename_session
    except ImportError:
        print("session-name: Claude Agent SDK with get_session_info and rename_session is required", file=sys.stderr)
        return 1
    try:
        before = get_session_info(sid)
        if before is None or before.session_id != sid:
            raise ValueError("No exact local Claude Code session found")
        status = "unchanged"
        if before.custom_title != title:
            rename_session(sid, title)
            after = get_session_info(sid)
            if after is None or after.session_id != sid or after.custom_title != title:
                raise ValueError("Rename requested, but the same session did not read back with the exact title")
            status = "renamed"
    except (OSError, ValueError) as exc:
        print(f"session-name: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": status, "sessionId": sid, "title": title}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
