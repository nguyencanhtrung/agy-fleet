# Headless rounds

Use `--headless` to run non-interactive `agy -p` rounds with structured outbox logging and conversation continuity:

```bash
# 1. Assign a worktree and verify slot isolation
agy-fleet assign a1 ~/worktrees/my-repo/feat-issue-4
agy-fleet verify a1 --worktree ~/worktrees/my-repo/feat-issue-4

# 2. Run round 1 headlessly (stages brief into inbox, streams JSON to outbox)
agy-fleet run a1 --headless --brief ./brief-r1.md --round round-1 -- --model gemini-4-hydrogen-medium --dangerously-skip-permissions

# 3. Read the round result and conversation ID on the host
cat ~/.agy-fleet/<fleet-id>/slots/a1/outbox/round-1/result.json

# 4. Run follow-up round in the same conversation (or pass --conversation <id>)
agy-fleet run a1 --headless --brief ./brief-r2.md --continue-last --round round-2 -- --model gemini-4-hydrogen-medium --dangerously-skip-permissions
```

- **Pre-launch gate:** `run` executes the same checks as `verify` for the slot's assigned worktree before starting. `--skip-verify` is an explicit operator override for interactive use only (`--headless --skip-verify` is rejected); it is not gated on a TTY. Slots assigned with `assign --repo` have no worktree and cannot pass `verify` (interactive runs on them require `--skip-verify`, and headless runs are disallowed).
- **Outbox artifacts:** Each headless round writes `<outbox>/<round>/stream.jsonl` (created fresh unless `--overwrite` is passed), `<outbox>/<round>/result.json` (`conversation_id`, `exit_code`, `started_at`, `finished_at`, `status`, `response`, `result`), and updates `<outbox>/conversation` atomically with `O_NOFOLLOW` / `dir_fd` / `O_NONBLOCK` guards. Optional `--timeout <seconds>` stops both the host `docker compose exec` client and `agy` inside the target slot container (`pkill -TERM -x agy`, brief wait, then `pkill -KILL -x agy` if still present). `agy-fleet run` exits with `agy`'s exit code (negative signal codes map to `128 + signal`).
- **Brief & `--` notes:** Brief content is passed to `agy -p` as a single argv element (subject to OS `MAX_ARG_STRLEN` ~128 KiB and visible in host `ps`). Always place `--` before `agy` args: without `--`, `argparse` parses known `run` options (and abbreviations such as `--continue` or `-h`) before forwarding remaining args.
