# Changelog

## v0.0.4

- Add `--generated-title` to the Hermes, Claude Code, and Codex adapters: when a *generated* title is applied to a fork, the adapter resolves the fork's ancestors first and refuses, before any write, a title whose topic merely restates the parent or root topic (equal, or one containing the other, after fork number, category and date decorations are stripped). An explicit user-supplied title is still applied verbatim, without the flag.
- Number Codex forks that `thread/list` never returns: the adapter falls back to `threads.attached_thread_parent_id` in the newest `state_<n>.sqlite` under `CODEX_HOME`, opened read-only through `node:sqlite`, and keeps only candidates that `thread/read` confirms with the same `forkedFromId` (`numbering: "state-db"`). `path: null` with `numbering: "unlisted"` is reported only when neither source can number the fork.
- Name a fork from its own branch instead of the history it inherited, on every host that can be read. Hermes, Claude Code, and Codex now report `parentTitle`, `rootTitle`, and `ownWork` (`inheritedMessages`, `ownMessages`, `firstOwnMessage`, `lastOwnUserMessage`), so a fork, a fork of a fork, and their parent no longer end up with the same topic.
- Hermes recognizes the copied prefix two ways, read-only: a row at or before the fork's own `model_config._fork_after_row_id`, or a row whose `message_uid` also exists in an ancestor session (a fork of a fork copies the whole chain). Only active rows count, and previews are one bounded line.
- Claude Code recognizes the copied prefix by the source `uuid`s a CLI `--fork-session` fork preserves, plus the `forkedFrom` / `requestSessionId` markers — copied user rows carry no marker there, while an Agent SDK `fork_session()` fork remaps every uuid and marks every copied row. Siblings are collected store-wide, because a fork resumed from another working directory is written into that directory's project folder and was previously unnumberable.
- Codex reads the fork and its ancestors with `includeTurns: true` and counts an item as inherited when its id (or its turn's id) also exists in an ancestor thread. A fork thread that `thread/list` does not return now reports `"path": null, "numbering": "unlisted"` instead of failing, so the fork can still be named from its own work while the number is asked for.
- `ownWork` is `null` — never a guess — when the copied prefix cannot be recognized (no usable store, an unreadable ancestor, or a row with neither signal). With `null`, `ownMessages: 0`, or no `ownWork` at all (OpenClaw, DSH, WorkBuddy), the skill asks the user for the topic instead of falling back to the parent or root title.

## v0.0.3

- Mark forked sessions in the title with a fork number: `#1 [type] topic` for the first fork of a session, `#2` for the second, `#1.1` for a fork of the first fork, `#1.1.1` for the next level. The category and topic still describe what the fork itself does.
- Detect forks on Hermes with `hermes.py --fork-info`, a read-only query that reports whether the current session is a fork and its number. It follows compression and `/reset` continuations, ignores delegate subagents, and fails instead of guessing when the lineage is inconsistent.
- Detect forks on Claude Code with `claude-code.py --fork-info`, which reads only the session transcript. It recognizes the Agent SDK's `forkedFrom.sessionId` and the CLI's `requestSessionId` on copied assistant rows, takes the deepest origin as the parent of a fork of a fork, and needs no SDK.
- Detect forks on Codex with `codex.mjs --fork-info`, which uses the documented `forkedFromId` from `thread/read` and pages `thread/list` to number the forks. Spawned subagent threads are not forks, and ephemeral forks cannot be numbered.
- Detect forks on OpenClaw through the session row's `forkSource` and `forkedFromParent`, verified on a disposable loopback gateway (2026.12.18). DSH records `parentSessionId` on its session rows and WorkBuddy can fork tasks, but neither exposes the lineage to the skill, so it asks for the number there.
- Format fork titles with `title.mjs format --fork='1.2'` and configure the layout with `forkTemplate` (default `#{fork} [{type}] {topic}`). `{fork}` is rejected in `template`, so a normal title never carries a fork number.

## v0.0.2

- Use the `--topic=value` form so topics starting with a dash format correctly.
- Prepare generated titles for Hermes without touching a session. Normalize whitespace only for generated titles; explicit titles are still preserved verbatim or rejected before a write.
- Choose among enabled categories using their effective descriptions, including redefined built-ins.

## v0.0.1 — Initial release

- Name the current Agent session by its main topic. The default format is `[type] topic`, with nine built-in categories including `bugfix`, `feat`, `discuss`, and `learn`.
- Add, replace, or disable categories using the skill-local `references/config.json`. Customize the title template, including opting back into `YYYYMMDD-topic`.
- Apply the chosen title through the host's supported interface and verify the exact session and title. Offer one or two unapplied alternatives. Suggestion-only requests never write; explicit titles bypass generation.
- Install the shared MIT-licensed skill via `npx skills` for Hermes Agent, OpenClaw, Claude Code, and Codex. Only `skills/session-name/` is installed; repository tests and release docs are excluded. Host prerequisites and behavior are documented in [host adapters](skills/session-name/references/hosts.md).
- Verified isolated installation for all four hosts and rename/read-back with Hermes, Claude Code's SDK, and Codex. OpenClaw label persistence was verified at the Gateway level; in-chat tool access depends on the host's permissions and was not tested end to end.
- Documented DeepSeek Harness skill discovery and optional current-session rename tool integration. Added a WorkBuddy desktop ZIP export with title suggestions and a manual rename fallback.
