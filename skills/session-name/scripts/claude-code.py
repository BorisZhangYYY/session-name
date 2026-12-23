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


def _dir_forks(directory):
    """{parent session id: [(created, session id)]} for every forked transcript in one project directory."""
    forks = {}
    for path in sorted(directory.glob("*.jsonl")):
        own = path.stem
        if not UUID.fullmatch(own) or not _has_marker(path):
            continue
        origins = _scan(path, own)[0]
        if origins:
            forks.setdefault(_parent(origins), []).append((_created(path), own))
    return forks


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
    forks_by_dir, segments = {}, []
    for level in range(len(chain) - 1):
        child, parent = chain[level], chain[level + 1]
        directory = _find_session_file(parent).parent
        if directory not in forks_by_dir:
            forks_by_dir[directory] = _dir_forks(directory)
        siblings = sorted(forks_by_dir[directory].get(parent, []))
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
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--title", help="Apply a title verbatim, then verify the current session")
    mode.add_argument("--fork-info", action="store_true",
                      help="Report whether the current session is a fork and its fork number, without writing")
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
