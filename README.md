# agy-fleet

Isolated multi-account container runner for Antigravity CLI (`agy`): one container and one signed-in account per slot, each working on one host git worktree, built for orchestrators (Herdr, `llmyard`) and usage tracking with `llmtop`.

## Features

- **One slot, one account:** each slot is its own container, home volume and private state dir; sign in once per slot with `agy login --no-browser`. See [architecture](docs/architecture.md).
- **Orchestrator (worktree) mode:** a slot mounts one host worktree read-write and its Git metadata read-only, with no host Git or SSH credentials. A standalone clone mode is available for a VPS ([configuration](docs/configuration.md#standalone-mode-vps)).
- **Fail-closed checks:** `verify` (run before launch by default) checks the slot target, the live mounts and that no Git host credentials are inside. Known limits (e.g. nested `.git` dirs inside a worktree): [security](docs/security.md).
- **Toolchain per slot:** the tools a worktree declares (`mise.toml`, `.nvmrc`, `package.json` `engines.node`, ...) are installed into that slot on `assign` ([architecture](docs/architecture.md)).
- **Headless and orchestrated rounds:** `round` runs one coder round and keeps its result, usage and diff on the host; `review` runs an independent reviewer and signals when to stop; `release` syncs and frees the slot. See [headless rounds](docs/headless-rounds.md) and [orchestrated rounds](docs/orchestrated-rounds.md).
- **Integrations:** `llmyard` is available read-only in every slot; `sync-llmtop` copies slot transcripts so `llmtop` counts them ([architecture](docs/architecture.md)).
- **Pinned network:** optional `network_subnet` keeps the fleet's Docker network off your LAN ([configuration](docs/configuration.md)).

> **TOS note:** uses unmodified official `agy` binaries with manual per-slot sign-in. Keep accounts out of a shared Google One Family Group to keep separate quota pools.

## Requirements

- Python >= 3.11 (stdlib only)
- Docker Engine + Compose v2 (or a Kiri context)
- Official `agy` binary on the host (default `~/.local/bin/agy`)

## Quickstart

```bash
git clone git@github.com:nguyencanhtrung/agy-fleet.git
cd agy-fleet
cp fleet.example.toml fleet.toml
ln -s "$(pwd)/agy-fleet" ~/.local/bin/agy-fleet   # optional: expose on PATH

agy-fleet init
agy-fleet up
agy-fleet login a1   # open the URL in Account #1's browser profile
agy-fleet login a2   # open the URL in Account #2's browser profile
agy-fleet status
```

## Daily workflow

```bash
git worktree add ~/worktrees/my-repo/feat-issue-8 -b feat/issue-8
agy-fleet assign a1 ~/worktrees/my-repo/feat-issue-8
agy-fleet verify a1 --worktree ~/worktrees/my-repo/feat-issue-8

# interactive (each slot has its own account and its own worktree)
agy-fleet run a1 -- --model gemini-4-hydrogen-medium --mode accept-edits

# or orchestrated: coder round, then independent review (repeat until PASS)
agy-fleet round a1 --worktree ~/worktrees/my-repo/feat-issue-8 --issue 8 --brief ~/reports/8/brief-r1.md --reports ~/reports -- --model gemini-4-hydrogen-medium --dangerously-skip-permissions
agy-fleet review --issue 8 --worktree ~/worktrees/my-repo/feat-issue-8 --reports ~/reports --context ~/reports/8/context.md
# after PASS: final full-issue diff review
agy-fleet review --final --issue 8 --worktree ~/worktrees/my-repo/feat-issue-8 --reports ~/reports --context ~/reports/8/context.md

# quota; done: sync transcripts, free the slot, then remove the worktree
agy-fleet usage
agy-fleet release a1 --expect-worktree ~/worktrees/my-repo/feat-issue-8 \
  && git worktree remove ~/worktrees/my-repo/feat-issue-8
```

## Commands

| Command | Does |
|---|---|
| `init`, `build` | Set up (prerequisites, image, state dirs, `compose.yaml`); rebuild the `agy-base` image |
| `up`, `down` | Start or stop slot containers |
| `login`, `logout` | Sign a slot in or out |
| `assign`, `unassign` | Bind a worktree (or standalone repo) to a slot, or remove it |
| `verify` | Check a slot before launch |
| `run`, `shell` | Run `agy` (interactive or headless) or a shell in a slot |
| `round`, `review`, `release` | Orchestrated coder round, independent review, finish |
| `status`, `usage` | Slot state and login; `agy` quota |
| `sync-llmtop` | Copy slot transcripts for `llmtop` |
| `rm`, `doctor` | Remove a slot's container (`--purge`: also its volumes and state); check the host setup |

Flags: [docs/commands.md](docs/commands.md). Exit codes: [headless rounds](docs/headless-rounds.md), [orchestrated rounds](docs/orchestrated-rounds.md), [verify](docs/security.md).

## Documentation

- [Architecture](docs/architecture.md): slots, modes, toolchain, integrations
- [Configuration](docs/configuration.md): `fleet.toml` keys, network subnet, standalone mode
- [Commands](docs/commands.md): full command reference
- [Headless rounds](docs/headless-rounds.md): `run --headless`, outbox files
- [Orchestrated rounds](docs/orchestrated-rounds.md): `round`, `review`, `release`, report layout, stop rules, exit codes, agent integration
- [Security](docs/security.md): `verify` checks and known limits
