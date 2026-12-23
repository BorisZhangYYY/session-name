# Changelog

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
