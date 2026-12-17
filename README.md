# agy-fleet

Isolated multi-account container runner for Antigravity CLI (`agy`), designed for **Orchestrator / Herdr**, **`llmyard`**, and **`llmtop`**.

## Architecture

- **1 Slot = 1 Isolated Container & State:** Each slot has its own Docker volume (`agy-fleet-<hash>_agy-home-<slot>`) and private (`0700`) host dirs under `~/.agy-fleet/<fleet-id>/slots/<slot>/`: `antigravity-cli` (manual `agy login --no-browser`), `inbox` (mounted `:ro` at `/home/dev/inbox`), and `outbox` (mounted `:rw` at `/home/dev/outbox`). No OAuth token extraction or rotation.
- **Orchestrator Mode (default):** Mounts exactly one host git worktree (`:rw`), its `.git` pointer file (`:ro`), and the common `.git` dir (`:ro`, `GIT_OPTIONAL_LOCKS=0`). Agents edit code directly without modifying local Git metadata or pushing (no host SSH keys/credentials mounted).
- **Standalone Mode (VPS):** Uses a per-slot `/work` volume and clones via `--repo` / `--branch` (requires repo SSH/Git credentials).
- **Toolchain & Per-Slot `mise`:** The `agy-base` image includes `make` and `build-essential`, plus `mise` installing into each slot's own home volume (`/home/dev/.local/share/mise` inside `agy-home-<slot>`, superseding shared caching so one slot cannot plant shims for another). On `assign`, `MISE_TRUSTED_CONFIG_PATHS` is set to the worktree and declared tools (`mise.toml`, `.mise.toml`, `.tool-versions`, `.nvmrc`, `.node-version`, `package.json` `engines.node`, `.python-version`) are installed and exposed on `PATH` via `/home/dev/.local/share/mise/shims` for `run`/`shell`.
- **Integrations:** Mounts `~/.llmyard` read-only, including `~/.llmyard/state` (only the host orchestrator writes state). Also mounts the validated host `llmyard` package (`package.json` `name == "llmyard"` and existing `bin` entry) read-only at `/opt/llmyard` (configured via `llmyard_package` or auto-detected from `llmyard` on `PATH`), installs `llmyard_node` (default `"24"`) on `assign`/`up`, and exposes `/usr/local/bin/llmyard` using `mise exec node@<pinned>`. `sync-llmtop` incrementally copies `transcript.jsonl` to `~/.gemini/antigravity-cli/brain/` (never tokens or DBs) and runs `llmtop scan` if available. Supports Docker Engine and Kiri (`docker_context = "kiri"`).

> **TOS Note:** Uses unmodified official `agy` binaries with manual per-slot sign-in. Keep accounts out of a shared Google One Family Group to maintain separate quota pools.

## Requirements

- Python >= 3.11 (stdlib only)
- Docker Engine + Compose v2 (or Kiri context)
- Official `agy` binary on host (default `~/.local/bin/agy`)

## Quickstart

```bash
git clone git@github.com:nguyencanhtrung/agy-fleet.git
cd agy-fleet
cp fleet.example.toml fleet.toml
ln -s "$(pwd)/agy-fleet" ~/.local/bin/agy-fleet   # optional: expose on PATH

agy-fleet init
agy-fleet up
agy-fleet login a1   # open URL in Account #1 browser profile
agy-fleet login a2   # open URL in Account #2 browser profile
agy-fleet status
agy-fleet usage
```

The defaults in `fleet.example.toml` work out of the box for Orchestrator mode (`[repos.*]` and `git_identity` are only needed in Standalone mode).

## Daily Orchestrator / Herdr Workflow

```bash
# 1. Create host worktrees and assign each to a slot
git worktree add ~/worktrees/my-repo/feat-issue-1 -b feat/issue-1
git worktree add ~/worktrees/my-repo/feat-issue-2 -b feat/issue-2
agy-fleet assign a1 ~/worktrees/my-repo/feat-issue-1
agy-fleet assign a2 ~/worktrees/my-repo/feat-issue-2

# 2. Verify slot target, live mounts, and credential isolation before launch
agy-fleet verify a1 --worktree ~/worktrees/my-repo/feat-issue-1

# 3. Run Coder / Reviewer in parallel Herdr panes (or headless with -p)
agy-fleet run a1 -- --model gemini-4-hydrogen-medium --mode accept-edits
agy-fleet run a2 -- --model gemini-4-hydrogen-medium --mode plan

# 3. Check quota and sync transcripts to llmtop
agy-fleet usage
agy-fleet sync-llmtop

# 4. Detach worktree before removing it after merge
agy-fleet unassign a1 --expect-worktree ~/worktrees/my-repo/feat-issue-1 && git worktree remove ~/worktrees/my-repo/feat-issue-1
```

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

3. *(Optional)* Wrap the command table below and the snippet above into a shared skill (e.g. `~/.agents/skills/agy-fleet/SKILL.md`) for reuse across repositories.

## Standalone Mode (VPS)

Define `[repos.<name>]` and `git_identity` in `fleet.toml`, ensure container Git credentials are available, then run:

```bash
agy-fleet assign a1 --repo my-app --branch feat/issue-1
agy-fleet shell a1
```

## Commands

| Command | Description |
|---|---|
| `init` | Check prerequisites, build `agy-base`, create state dirs, write `compose.yaml` |
| `build [--no-cache]` | Rebuild `agy-base` image |
| `up [slot]` / `down [slot]` | Start or stop all (or one) slot containers |
| `login <slot>` / `logout <slot>` | Run `agy login --no-browser` or `agy logout` in slot |
| `assign <slot> <worktree> [--force]` | Mount host linked worktree (`:rw`, `.git` pointer `:ro`, common `.git` `:ro`) and install declared toolchain |
| `assign <slot> --repo <r> [--branch <b>]` | Clone/checkout repo in standalone `/work` volume |
| `unassign <slot> [--expect-worktree <wt>]` | Remove worktree/repo mount from slot |
| `verify <slot> --worktree <wt> [--json]` | Verify slot target, live mount allowlist, and no Git host credentials (fail-closed) |
| `run <slot> [--headless --brief <f>] [--conversation <id> \| --continue-last] [--round <name>] [--overwrite] [--timeout <s>] [--skip-verify] [-- <agy-args...>]` | Execute `agy` in slot (verified by default; `--skip-verify` for interactive only) |
| `round <slot> --worktree <wt> --issue <id> --brief <f> --reports <dir> [--fresh] [--timeout <s>] [-- <agy-args...>]` | Run one orchestrated coder round (verify, usage, snapshot, headless run, result, idle check, diff); use `--mark-reviewed <round>` after review |
| `review --issue <id> --worktree <wt> --reports <dir> --context <file> [--final] [--timeout <s>]` | Run independent reviewer on newest unreviewed passed round (or `--final` full diff), record verdict/usage, and advance `prev_tree` |
| `release <slot> --expect-worktree <wt>` | Run `sync-llmtop` then `unassign --expect-worktree`, stopping at the first failure |
| `shell <slot>` | Open interactive bash in slot `working_dir` |
| `status [--json]` | Show container state, login status, target, and `llmyard` mount |
| `usage [slot]` | Run `agy usage` for one or all slots |
| `sync-llmtop [--no-scan]` | Sync slot transcripts to host `agy` dir and run `llmtop scan` |
| `rm <slot> [--purge] [--yes]` | Remove container (and volumes/state with `--purge`) |
| `doctor` | Verify runtime, binaries, state dir permissions (`0700`), and worktrees |

## Headless rounds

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

## Orchestrated rounds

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
- **Reviewer (`review` & `[reviewer] argv`):** Runs on the host with `cwd=<worktree>`, closed stdin, and `--timeout` (default `2400`s). Default argv is `claude -p --model claude-opus-5-5 --effort high --permission-mode dontAsk --allowedTools "Read Grep Glob" --no-session-persistence --output-format json`; override only via `[reviewer] argv = [...]` in `fleet.toml`. The prompt passes only paths and rules (`--context` regular file, round `diff.patch`, prior `verdict.md` if any, "read report files without following links", round-1 full vs. later-round delta+verify scope, and strict output format: `Line 1: VERDICT: PASS|FAIL`, `Line 2: COUNTS: blocker=<n> major=<n> minor=<n>`, `"PASS if and only if blocker=0 and major=0; FAIL requires blocker+major>0."`). On success, writes `review.json`, `verdict.md`, and `review-usage.json` atomically without following links, records `rounds[i].review`, and advances `prev_tree`. `review --final` diffs `base_tree..prev_tree` before creating `<reports>/<id>/final-<n>/` (refusing unless `prev_tree != base_tree` and the newest passed round is reviewed); on reviewer failure, `<reports>/<id>/final-<n>/` is kept with `diff.patch` and `review.err.json` (if stdout was produced); on success, it appends to `state["finals"]` without advancing `prev_tree` or counting toward stop rules.
- **Report layout, stop signals & exit codes:** Writes `<reports>/<id>/state.json` (`worktree`, `base_tree`, `prev_tree`, `last_round_number`, `rounds`, `finals`) and `<reports>/<id>/<round>/{summary.json,usage-before.txt,usage-after.txt,result.json,response.md,diff.patch,review.json,verdict.md,review-usage.json}` atomically with no-follow checks under `<reports>/<id>/.lock`. `--reports` and `<reports>/<id>` are refused under `state_dir`, any slot worktree, common `.git` dir, or main checkout.
  - `round` exit codes: `0` = passed round; `1` (or `run` code) = failed round (`step=<name>`, `prev_tree` unchanged) or `step=setup` error; `3` = any `STOP` (`3 reviewed rounds without PASS`, `blocker/major did not drop for 2 rounds`, or `2 consecutive failed rounds`), before launch or after a failure.
  - `review` exit codes: `0` = `PASS` (never prints `STOP`); `1` = `FAIL` (continue); `2` = tool/setup/format error (`step=setup|review`, state unchanged, raw stdout saved to `review.err.json` when available); `3` = `FAIL` + stop signal (`STOP: 3 reviewed rounds without PASS` or `STOP: blocker/major did not drop for 2 rounds`, where the latter requires the last two reviewed rounds to be `FAIL` with `b+m(r_last) >= b+m(r_prev) >= b+m(r_before)` and a `PASS` `r_before` counting as `0`; not used with `--final`); `130` = interrupted (`SIGINT`/`SIGTERM`/`SIGHUP`, reviewer process group terminated).
  - `release` exit codes: `0` = synced and unassigned; non-zero with `Release failed: step=sync|unassign (...)` on first failure (and a hint on `step=sync` to resolve collisions or run `agy-fleet unassign` directly).

## Slot Readiness Details

- **Inbox / Outbox:** `assign` and `up` create `inbox/` and `outbox/` (`0700`) under `~/.agy-fleet/<fleet-id>/slots/<slot>/`, mounted at `/home/dev/inbox` (`:ro`) for host briefs and `/home/dev/outbox` (`:rw`) for agent reports. Because `outbox` is coder-writable, host readers must use no-follow reads (`O_NOFOLLOW` / reject symlinks) to avoid following container-created symlinks.
- **Pre-launch Verification (`verify`):** Checks (1) slot target matches `--worktree`, (2) container is running (`docker inspect --type container`), (3) `HostConfig` has no `privileged`, `cap_add`, `devices`, or host `network`/`pid` overrides, (4) every live mount matches the config-derived allowlist with exact `:ro`/`:rw` flags, and (5) host-inspected `Config.Env` plus `/bin/sh` container probe find no Git/SSH credentials (without printing secret values): env vars `GH_TOKEN`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `GITLAB_ACCESS_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`, `SSH_AUTH_SOCK`, `GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_SSH_COMMAND`, `GIT_SSH`, or any `GIT_CONFIG_*`; files `~/.git-credentials`, `~/.netrc`, `$XDG_CONFIG_HOME/git/credentials`, `$XDG_CONFIG_HOME/gh/hosts.yml`, `$XDG_CONFIG_HOME/glab-cli/config.yml`, `$XDG_CONFIG_HOME/glab-cli/hosts.yml`, or `~/.ssh` private keys (scanned recursively; any non-directory entry containing `PRIVATE KEY-----`, `id_*` without `.pub`, non-regular entries (sockets, FIFOs, devices, dangling symlinks), or unreadable `~/.ssh` files/dirs; `known_hosts`, `config`, and `*.pub` alone are allowed); `~/.ssh/config` (strict allowlist, fail closed: must be a readable non-symlink regular file if present, with every line empty/whitespace-only, a `#` comment, or `<keyword> <value>` where keyword is in `{Host, HostName, User, Port, StrictHostKeyChecking, UserKnownHostsFile}` case-insensitively and value uses only `[A-Za-z0-9._@%:/,*?~+-]` with single spaces — no quotes, `=`, backslashes, tabs in values, or CR; any other directive including `Include` is refused as `sshconfig:unsupported`, so reset the slot home or remove `~/.ssh/config`); and global git config (`git config --global --includes --null --get-regexp '^(credential|https?|url|includeif|core)\.'`, skipped if `git` is missing, fail-closed on errors/stderr) entries for `credential.*`, any `http.*` / `http.<url>.*` key outside `{sslverify, postbuffer, lowspeedlimit, lowspeedtime, version, maxrequests, minsessions}` (e.g. `extraheader`, `sslkey`, `cookiefile`, `proxy`), `https.proxy`, `url.*.insteadof` / `pushinsteadof` containing URL userinfo (`scheme://user[:pass]@`), `includeif.*`, `core.sshcommand`, `core.askpass`, or `core.gitproxy`. Known credential limits: `/etc/gitconfig` (system-level git config), `/etc/ssh/ssh_config` and `/etc/ssh/ssh_config.d`, repo-level git config/remotes, proxy env vars (`HTTPS_PROXY`, `ALL_PROXY`, `http_proxy`, etc.) with userinfo, global `remote.*.url` with userinfo and `remote.*.proxy`, and env-less SSH defaults outside `~/.ssh` (covered by `~/.ssh/config` only; `ssh` resolves `~` from passwd home rather than `$HOME`) are not probed. Exits `0` only if all checks pass (always emits JSON on failure when `--json` is set).
- **Toolchain Auto-Install:** On `assign <slot> <worktree>`, `agy-fleet` sets `MISE_TRUSTED_CONFIG_PATHS=<worktree>` and detects `mise.toml` / `.mise.toml` / `.tool-versions` (runs `mise install`), or `.nvmrc` / `.node-version` / `package.json` `engines.node` / `.python-version` (validated regular files only, `<=256B`, runs `mise use -g` without modifying the worktree). Install failures warn without rolling back the assignment.
- **`llmyard` Read-Only:** Set `llmyard_package` (or keep `llmyard` on host `PATH`) and optional `llmyard_node` (default `"24"`) in `[defaults]`. `assign`/`up` installs `node@<llmyard_node>` per slot; `/usr/local/bin/llmyard` runs `mise exec node@<pinned> -- node /opt/llmyard/<bin>` (`LLMYARD_HOME` and `state/` stay `:ro`).
- **Fleet Network Subnet:** Optional `network_subnet` in `[defaults]` (an IPv4 CIDR of `/29` or wider inside `10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`, e.g. `"10.200.1.0/24"`) pins the fleet's Docker network to that subnet, so Docker cannot pick a range that overlaps the host LAN. Each fleet on the same Docker host needs its own non-overlapping subnet. Unset keeps Docker's automatic choice. To apply it to an existing fleet, run `agy-fleet down` then `up`: Docker Compose sees the changed network config and recreates the network (verified on Compose 5.1; if your Compose keeps the old subnet, remove the `<project>_default` network first).

## Security & Known Limits

- **Nested `.git` directories:** Read-only mounts protect the root `.git` pointer and common `.git` dir, not a nested `subdir/.git` created inside the `:rw` worktree. Inspect or remove nested `.git` dirs (`find . -mindepth 2 -name .git`) before running host `git` inside subdirectories.
- **`git worktree repair`:** If the host replaces `<worktree>/.git` while a container is running, re-run `agy-fleet assign <slot> <worktree> --force` to refresh the file bind mount.
- **Fleet namespacing:** Volumes, containers, and state dirs are prefixed by `agy-fleet-<hash>` per `fleet.toml` path so separate fleets never collide.
