# Orchestrated rounds

Use `agy-fleet round`, `agy-fleet review`, and `agy-fleet release` to run the full orchestrated coder → reviewer loop, leaving all review artifacts on the host outside the worktree:

```bash
# 1. Write the coder brief (outside the worktree) and run round 1
agy-fleet round a1 --worktree ~/worktrees/my-repo/feat-issue-8 --issue 8 --brief ~/reports/8/brief-r1.md --reports ~/reports -- --model gemini-4-hydrogen-medium --dangerously-skip-permissions

# 2. Run the independent reviewer on the newest unreviewed passed round
#    (writes review.json, verdict.md, review-usage.json; records verdict and advances prev_tree)
agy-fleet review --issue 8 --worktree ~/worktrees/my-repo/feat-issue-8 --reports ~/reports --context ~/reports/8/context.md

# 3. If FAIL (exit 1), write the next brief and run round 2 (exit 3 means STOP)
agy-fleet round a1 --worktree ~/worktrees/my-repo/feat-issue-8 --issue 8 --brief ~/reports/8/brief-r2.md --reports ~/reports -- --model gemini-4-hydrogen-medium --dangerously-skip-permissions

# 4. After round review PASS (exit 0), run the final full-issue diff review
agy-fleet review --final --issue 8 --worktree ~/worktrees/my-repo/feat-issue-8 --reports ~/reports --context ~/reports/8/context.md

# 5. Sync transcripts and unassign the slot when done
agy-fleet release a1 --expect-worktree ~/worktrees/my-repo/feat-issue-8
```

- **Round steps & unreviewed guard (fail-closed):** `round` refuses (`step=setup`) to launch if the newest passed round has `new_tree != prev_tree` (run `agy-fleet review` or `--mark-reviewed` first; zero-change and failed rounds do not block), and refuses (`STOP`, exit `3`) before launch if any STOP condition holds (unless `--override-stop` is passed, which records `"override_stop": true` in `summary.json`). Otherwise it runs in order: (1) `verify` against `--worktree` and the slot's assigned worktree (and records `worktree` in `state.json`, refusing any later round or `--mark-reviewed` if `--worktree` or the slot target differs), (2) `usage` before (`unavailable` on error without failing the round), (3) base tree snapshot via a temporary `GIT_INDEX_FILE` on the first round, (4) `run --headless` (`<id>-r<N>`, or `<id>-r<N>b`/`c`/... on retry after a failed round; passes `--conversation <last valid id from state.json>` unless `--fresh` or first round, failing with `step=headless_run` prompting `--fresh` when no prior valid ID exists; default `--timeout 3600`), (5) outbox `result.json` check (`status == "SUCCESS"` and `exit_code == 0`), (6) `usage` after, (7) `docker top` idle check (`sleep infinity` only; otherwise `pkill -u dev -x -- <name>` per non-`sleep` process, then `compose restart` as a last resort), and (8) new tree snapshot + `git diff --no-ext-diff --no-textconv --binary <from> <new>`. Whenever the headless run was launched (including timeout, interrupt, or `result_check` failure), `usage_after` and `idle_check` still run before returning so no background processes remain.
- **Reviewer (`review` & `[reviewer] argv`):** Runs on the host with `cwd=<worktree>`, closed stdin, and `--timeout` (default `2400`s). Default argv is `claude -p --model claude-opus-5-5 --effort high --permission-mode dontAsk --allowedTools "Read Grep Glob" --output-format json`; override only via `[reviewer] argv = [...]` in `fleet.toml`. Each review is a new session whose transcript stays on the host, so usage tools such as `llmtop` count it; adding `--no-session-persistence` (or `--ephemeral` for `codex exec`) to a custom argv hides the review from them. The prompt passes only paths and rules (`--context` regular file, round `diff.patch`, prior `verdict.md` if any, "read report files without following links", round-1 full vs. later-round delta+verify scope, and strict output format: `Line 1: VERDICT: PASS|FAIL`, `Line 2: COUNTS: blocker=<n> major=<n> minor=<n>`, `"PASS if and only if blocker=0 and major=0; FAIL requires blocker+major>0."`). On success, writes `review.json`, `verdict.md`, and `review-usage.json` atomically without following links, records `rounds[i].review`, and advances `prev_tree`. `review --final` diffs `base_tree..prev_tree` before creating `<reports>/<id>/final-<n>/` (refusing unless `prev_tree != base_tree` and the newest passed round is reviewed); on reviewer failure, `<reports>/<id>/final-<n>/` is kept with `diff.patch` and `review.err.json` (if stdout was produced); on success, it appends to `state["finals"]` without advancing `prev_tree` or counting toward stop rules.
- **Report layout, stop signals & exit codes:** Writes `<reports>/<id>/state.json` (`worktree`, `base_tree`, `prev_tree`, `last_round_number`, `rounds`, `finals`) and `<reports>/<id>/<round>/{summary.json,usage-before.txt,usage-after.txt,result.json,response.md,diff.patch,review.json,verdict.md,review-usage.json}` atomically with no-follow checks under `<reports>/<id>/.lock`. `--reports` and `<reports>/<id>` are refused under `state_dir`, any slot worktree, common `.git` dir, or main checkout.
  - `round` exit codes: `0` = passed round; `1` (or `run` code) = failed round (`step=<name>`, `prev_tree` unchanged) or `step=setup` error; `3` = any `STOP` (`3 reviewed rounds without PASS`, `blocker/major did not drop for 2 rounds`, or `2 consecutive failed rounds`), before launch or after a failure.
  - `review` exit codes: `0` = `PASS` (never prints `STOP`); `1` = `FAIL` (continue); `2` = tool/setup/format error (`step=setup|review`, state unchanged, raw stdout saved to `review.err.json` when available); `3` = `FAIL` + stop signal (`STOP: 3 reviewed rounds without PASS` or `STOP: blocker/major did not drop for 2 rounds`, where the latter requires the last two reviewed rounds to be `FAIL` with `b+m(r_last) >= b+m(r_prev) >= b+m(r_before)` and a `PASS` `r_before` counting as `0`; not used with `--final`); `130` = interrupted (`SIGINT`/`SIGTERM`/`SIGHUP`, reviewer process group terminated).
  - `release` exit codes: `0` = synced and unassigned; non-zero with `Release failed: step=sync|unassign (...)` on first failure (and a hint on `step=sync` to resolve collisions or run `agy-fleet unassign` directly).

## Integrating with Agents / Orchestrators

1. Put `agy-fleet` on `PATH` (`~/.local/bin/agy-fleet`). When `--config` is omitted, it checks `./fleet.toml` first, then falls back to the `agy-fleet` repo's `fleet.toml`.
2. Add this snippet to `CLAUDE.md`, `AGENTS.md`, or your `llmyard` orchestration rule:

```markdown
## Multi-Account Coder/Reviewer via `agy-fleet`
- Pick an available slot (`state == "running"`, `logged_in == true`, `target == "-"`) using `agy-fleet status --json`.
- Create a host git worktree and bind it to the slot: `agy-fleet assign <slot> <worktree-path>`.
- Launch agents via `agy-fleet run <slot> -- <agy-args...>` (`--mode accept-edits` for coder, `--mode plan` for reviewer).
- Record `agy-fleet usage <slot>` before/after each round, and run `agy-fleet sync-llmtop` when done.
- Always run `agy-fleet unassign <slot> --expect-worktree <worktree-path>` before `git worktree remove`.
```

3. *(Optional)* Wrap the [command table](commands.md) and the snippet above into a shared skill (e.g. `~/.agents/skills/agy-fleet/SKILL.md`) for reuse across repositories.
