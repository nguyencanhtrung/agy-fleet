# Commands

| Command | Description |
|---|---|
| `init` | Check prerequisites, build `agy-base`, create state dirs, write `compose.yaml` |
| `build [--no-cache]` | Rebuild `agy-base` image |
| `up [slot]` / `down [slot]` | Start or stop all (or one) slot containers |
| `login <slot>` / `logout <slot>` | Run `agy login --no-browser` or `agy logout` in slot |
| `assign <slot> <worktree> [--force] [--allow-primary]` | Mount host linked worktree (`:rw`, `.git` pointer `:ro`, common `.git` `:ro`) and install declared toolchain |
| `assign <slot> --repo <r> [--branch <b>]` | Clone/checkout repo in standalone `/work` volume |
| `unassign <slot> [--expect-worktree <wt>]` | Remove worktree/repo mount from slot |
| `verify <slot> --worktree <wt> [--json]` | Verify slot target, live mount allowlist, and no Git host credentials (fail-closed) |
| `run <slot> [--headless --brief <f>] [--conversation <id> \| --continue-last] [--round <name>] [--overwrite] [--timeout <s>] [--skip-verify] [-- <agy-args...>]` | Execute `agy` in slot (verified by default; `--skip-verify` for interactive only) |
| `round <slot> --worktree <wt> --issue <id> --brief <f> --reports <dir> [--fresh] [--timeout <s>] [--override-stop] [-- <agy-args...>]` | Run one orchestrated coder round (verify, usage, snapshot, headless run, result, idle check, diff); `--override-stop` runs one round past a STOP |
| `round <slot> --worktree <wt> --issue <id> --reports <dir> --mark-reviewed <round>` | Mark a passed round reviewed without running `review` |
| `review --issue <id> --worktree <wt> --reports <dir> --context <file> [--final] [--timeout <s>]` | Run independent reviewer on newest unreviewed passed round (or `--final` full diff), record verdict/usage, and advance `prev_tree` |
| `release <slot> --expect-worktree <wt>` | Run `sync-llmtop` then `unassign --expect-worktree`, stopping at the first failure |
| `shell <slot>` | Open interactive bash in slot `working_dir` |
| `status [--json]` | Show container state, login status, target, and `llmyard` mount |
| `usage [slot]` | Run `agy usage` for one or all slots |
| `sync-llmtop [--no-scan]` | Sync slot transcripts to host `agy` dir and run `llmtop scan` |
| `rm <slot> [--purge] [--yes]` | Remove container (and volumes/state with `--purge`) |
| `doctor` | Verify runtime, binaries, state dir permissions (`0700`), and worktrees |
