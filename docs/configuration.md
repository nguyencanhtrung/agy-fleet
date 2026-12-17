# Configuration (`fleet.toml`)

Copy `fleet.example.toml` to `fleet.toml`. When `--config` is omitted, `agy-fleet` checks `./fleet.toml` first, then falls back to the `agy-fleet` repo's `fleet.toml`. The defaults work out of the box for Orchestrator mode (`[repos.*]` and `git_identity` are only needed in Standalone mode).

## `[defaults]`

| Key | Default | Meaning |
|---|---|---|
| `docker_context` | `"default"` | Docker context (`"kiri"` for Kiri) |
| `image` | `"agy-base:latest"` | Slot image (per-repo override: `[repos.<name>] image`) |
| `agy_binary` | `"~/.local/bin/agy"` | Host `agy` binary, mounted read-only |
| `llmyard_home` | `"~/.llmyard"` | Mounted read-only when present |
| `llmyard_package` | auto from `PATH` | Host `llmyard` package mounted at `/opt/llmyard` |
| `llmyard_node` | `"24"` | Node version installed per slot for `llmyard` |
| `state_dir` | `"~/.agy-fleet"` | Host state root |
| `cpus`, `memory` | `2`, `"4g"` | Per-slot limits |
| `network_subnet` | unset | Pinned fleet network, see below |

- **`llmyard` Read-Only:** Set `llmyard_package` (or keep `llmyard` on host `PATH`) and optional `llmyard_node` (default `"24"`) in `[defaults]`. `assign`/`up` installs `node@<llmyard_node>` per slot; `/usr/local/bin/llmyard` runs `mise exec node@<pinned> -- node /opt/llmyard/<bin>` (`LLMYARD_HOME` and `state/` stay `:ro`).
- **Fleet Network Subnet:** Optional `network_subnet` in `[defaults]` (an IPv4 CIDR of `/29` or wider inside `10.0.0.0/8`, `172.16.0.0/12` or `192.168.0.0/16`, e.g. `"10.200.1.0/24"`) pins the fleet's Docker network to that subnet, so Docker cannot pick a range that overlaps the host LAN. Each fleet on the same Docker host needs its own non-overlapping subnet. Unset keeps Docker's automatic choice. To apply it to an existing fleet, run `agy-fleet down` then `up`: Docker Compose sees the changed network config and recreates the network; if it keeps the old subnet, remove the `<project>_default` network first.

## `[repos.<name>]`

| Key | Meaning |
|---|---|
| `url` | Git URL cloned by `assign --repo` (Standalone mode) |
| `image` | Optional image for slots using this repo |

## `[slots.<name>]`

Slot names match `[a-z0-9][a-z0-9_-]*`. `assign`/`unassign` write `worktree`, `repo` and `branch`.

| Key | Meaning |
|---|---|
| `worktree` | Host worktree bound to the slot (Orchestrator mode) |
| `repo`, `branch` | Repo from `[repos.*]` and branch cloned into `/work` (Standalone mode) |
| `git_identity` | `"Name <email>"` used as Git author and committer inside the slot |

## `[reviewer]`

`argv = [...]` replaces the default reviewer command of `agy-fleet review` (see [orchestrated rounds](orchestrated-rounds.md)).

## Standalone Mode (VPS)

Define `[repos.<name>]` and `git_identity` in `fleet.toml`, ensure container Git credentials are available, then run:

```bash
agy-fleet assign a1 --repo my-app --branch feat/issue-1
agy-fleet shell a1
```
