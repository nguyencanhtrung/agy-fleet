"""CLI entrypoint for agy-fleet."""

from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import __version__
from .compose import (
    compose_project_name,
    container_name,
    fleet_state_dir,
    generate_compose,
    service_name,
)
from .config import (
    FleetConfig,
    atomic_write_text,
    expand_path,
    fleet_lock,
    load_config,
    resolve_llmyard_package,
    resolve_worktree_git_dir,
    save_slot_assignment,
)
from .sync import sync_llmtop_transcripts

REPO_ROOT = Path(__file__).resolve().parent.parent


def _compose_file(cfg: FleetConfig) -> Path:
    return fleet_state_dir(cfg) / "compose.yaml"


def _compose_project(cfg: FleetConfig) -> str:
    return compose_project_name(cfg.config_path)


def _docker_base(cfg: FleetConfig) -> list[str]:
    return ["docker", "--context", cfg.defaults.docker_context]


def _compose_base(cfg: FleetConfig) -> list[str]:
    return [
        *_docker_base(cfg),
        "compose",
        "-p",
        _compose_project(cfg),
        "-f",
        str(_compose_file(cfg)),
    ]


def _run(
    cmd: list[str],
    *,
    capture: bool = False,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, object] = {
        "text": True,
        "capture_output": capture,
        "check": check,
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    return subprocess.run(cmd, **kwargs)  # type: ignore[arg-type]


def _ensure_slot_dirs(cfg: FleetConfig, slots: list[str] | None = None) -> None:
    state_dir = fleet_state_dir(cfg)
    if state_dir.is_symlink():
        raise ValueError(f"Symlinked state directory is not allowed: {state_dir}")
    slots_parent = state_dir / "slots"
    if slots_parent.is_symlink():
        raise ValueError(f"Symlinked slots directory is not allowed: {slots_parent}")

    target_slots = slots if slots is not None else list(cfg.slots.keys())
    for slot in target_slots:
        slot_root = slots_parent / slot
        if slot_root.is_symlink():
            raise ValueError(f"Symlinked slot directory is not allowed: {slot_root}")
        for sub in ("antigravity-cli", "inbox", "outbox"):
            d = slot_root / sub
            if d.is_symlink():
                raise ValueError(f"Symlinked slot directory is not allowed: {d}")
            d.mkdir(parents=True, exist_ok=True)
            if d.is_symlink() or not d.is_dir():
                raise ValueError(f"Invalid slot directory: {d}")
            os.chmod(d, 0o700)


def _write_compose(cfg: FleetConfig) -> Path:
    compose_path = _compose_file(cfg)
    atomic_write_text(compose_path, generate_compose(cfg))
    return compose_path


def _inspect_container_state(cfg: FleetConfig, slot: str) -> str:
    cname = container_name(cfg.config_path, slot)
    proc = _run(
        [*_docker_base(cfg), "inspect", "--format", "{{.State.Running}}", cname],
        capture=True,
        check=False,
    )
    if proc.returncode == 0:
        val = proc.stdout.strip().lower()
        if val == "true":
            return "running"
        if val == "false":
            return "stopped"
        return "unknown"
    err = (proc.stderr or proc.stdout).lower()
    if (
        ("no such container" in err or "no such object" in err)
        and "docker.sock" not in err
        and "cannot connect" not in err
    ):
        return "absent"
    return "unknown"


def _rollback_slot_change(
    cfg: FleetConfig,
    slot: str,
    old_toml: str,
    old_compose: str | None,
    prior_state: str,
    runtime_touched: bool,
) -> None:
    atomic_write_text(cfg.config_path, old_toml)
    compose_path = _compose_file(cfg)
    if old_compose is not None:
        atomic_write_text(compose_path, old_compose)
    elif compose_path.is_file():
        compose_path.unlink()

    if not runtime_touched:
        return

    svc = service_name(slot)
    cname = container_name(cfg.config_path, slot)
    if prior_state == "running" and old_compose is not None:
        proc = _run(
            [*_compose_base(cfg), "up", "-d", "--force-recreate", svc],
            capture=True,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            print(f"Rollback failed to restore running container {cname}: {err}", file=sys.stderr)
    elif prior_state == "stopped" and old_compose is not None:
        proc = _run(
            [*_compose_base(cfg), "up", "--no-start", "--force-recreate", svc],
            capture=True,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            print(f"Rollback failed to restore stopped container {cname}: {err}", file=sys.stderr)
    elif prior_state == "absent":
        proc = _run(
            [*_docker_base(cfg), "rm", "-f", cname],
            capture=True,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            if "no such container" not in err.lower():
                print(f"Rollback failed to remove container {cname}: {err}", file=sys.stderr)


def _resolve_slots_arg(cfg: FleetConfig, slot: str | None) -> list[str]:
    if slot is None:
        return list(cfg.slots.keys())
    if slot not in cfg.slots:
        raise SystemExit(f"Unknown slot: {slot!r}")
    return [slot]


def _build_image(cfg: FleetConfig, no_cache: bool = False) -> None:
    image_dir = REPO_ROOT / "image"
    dockerfile = image_dir / "Dockerfile"
    if not dockerfile.is_file():
        raise SystemExit(f"Dockerfile not found: {dockerfile}")

    cmd = [
        *_docker_base(cfg),
        "build",
        "-f",
        str(dockerfile),
        "-t",
        cfg.defaults.image,
        "--build-arg",
        f"UID={os.getuid()}",
        "--build-arg",
        f"GID={os.getgid()}",
    ]
    if no_cache:
        cmd.append("--no-cache")
    cmd.append(str(image_dir))
    _run(cmd)


_MAX_VERSION_FILE_BYTES = 256
_MAX_PACKAGE_JSON_BYTES = 65536
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_LTS_NAMED_RE = re.compile(r"^lts/([A-Za-z0-9][A-Za-z0-9._-]*)$")


def _read_regular_text(path: Path, max_bytes: int) -> str | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        print(f"Warning: unable to stat {path.name}", file=sys.stderr)
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        print(f"Warning: ignoring non-regular or symlinked {path.name}", file=sys.stderr)
        return None
    if st.st_size > max_bytes:
        print(f"Warning: ignoring oversized {path.name}", file=sys.stderr)
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        print(f"Warning: unable to open {path.name}", file=sys.stderr)
        return None
    try:
        fst = os.fstat(fd)
    except OSError:
        os.close(fd)
        print(f"Warning: unable to stat {path.name}", file=sys.stderr)
        return None
    if not stat.S_ISREG(fst.st_mode):
        print(f"Warning: ignoring non-regular {path.name}", file=sys.stderr)
        os.close(fd)
        return None
    if fst.st_size > max_bytes:
        print(f"Warning: ignoring oversized {path.name}", file=sys.stderr)
        os.close(fd)
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            raw = f.read(max_bytes + 1)
    except OSError:
        print(f"Warning: unable to read {path.name}", file=sys.stderr)
        return None
    if len(raw) > max_bytes:
        print(f"Warning: ignoring oversized {path.name}", file=sys.stderr)
        return None
    return raw.decode("utf-8", errors="replace")


def _read_version_file(
    path: Path, *, strip_v: bool = False, allow_lts: bool = False
) -> str | None:
    text = _read_regular_text(path, _MAX_VERSION_FILE_BYTES)
    if text is None:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if allow_lts:
            if line in {"lts/*", "lts"}:
                return "lts"
            if _LTS_NAMED_RE.match(line):
                return line
        if strip_v and re.match(r"^v\d", line):
            line = line[1:]
        if not _VERSION_RE.match(line):
            print(f"Warning: ignoring invalid version in {path.name}", file=sys.stderr)
            return None
        return line
    return None


def _read_package_json_node(path: Path) -> str | None:
    text = _read_regular_text(path, _MAX_PACKAGE_JSON_BYTES)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    engines = data.get("engines")
    if not isinstance(engines, dict):
        return None
    raw_node = engines.get("node")
    if not isinstance(raw_node, str):
        return None
    raw = raw_node.strip()
    m_exact = re.fullmatch(r"v?(\d+(?:\.\d+(?:\.\d+)?)?)", raw)
    if m_exact:
        ver = m_exact.group(1)
        return ver if _VERSION_RE.match(ver) else None

    lower_bounds: list[tuple[int, int, int]] = []
    for clause in raw.split("||"):
        for m in re.finditer(r"(<=|<|>=|>|\^|~|=)?\s*v?(\d+(?:\.\d+(?:\.\d+)?)?)", clause):
            op = m.group(1) or ""
            if op in {"<", "<="}:
                continue
            parts = [int(p) for p in m.group(2).split(".")]
            while len(parts) < 3:
                parts.append(0)
            lower_bounds.append((parts[0], parts[1], parts[2]))

    if not lower_bounds:
        print("Warning: ignoring invalid engines.node in package.json", file=sys.stderr)
        return None
    best = max(lower_bounds)
    return str(best[0])


def detect_worktree_toolchain(worktree: Path) -> list[str] | None:
    """Detect declared toolchain in worktree and return mise command to install it."""
    if any(
        (worktree / name).is_file()
        for name in ("mise.toml", ".mise.toml", ".tool-versions")
    ):
        return ["mise", "install"]

    tools: list[str] = []
    node_ver = (
        _read_version_file(worktree / ".nvmrc", strip_v=True, allow_lts=True)
        or _read_version_file(worktree / ".node-version", strip_v=True, allow_lts=True)
        or _read_package_json_node(worktree / "package.json")
    )
    if node_ver:
        tools.append(f"node@{node_ver}")

    py_ver = _read_version_file(worktree / ".python-version")
    if py_ver:
        tools.append(f"python@{py_ver}")

    if tools:
        return ["mise", "use", "-g", *tools]
    return None


def _install_worktree_toolchain(cfg: FleetConfig, slot: str, worktree: Path) -> None:
    cmd = detect_worktree_toolchain(worktree)
    if not cmd:
        return
    svc = service_name(slot)
    try:
        proc = _run(
            [
                *_compose_base(cfg),
                "exec",
                "-T",
                "-e",
                f"MISE_TRUSTED_CONFIG_PATHS={worktree}",
                svc,
                *cmd,
            ],
            capture=True,
            check=False,
        )
    except Exception as exc:
        print(
            f"Warning: toolchain install failed for slot {slot!r}: {exc}",
            file=sys.stderr,
        )
        return
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        print(
            f"Warning: toolchain install failed for slot {slot!r}: {err}",
            file=sys.stderr,
        )


def _install_llmyard_node(cfg: FleetConfig, slot: str) -> None:
    if resolve_llmyard_package(cfg.defaults.llmyard_package) is None:
        return
    svc = service_name(slot)
    node_spec = f"node@{cfg.defaults.llmyard_node}"
    try:
        proc = _run(
            [*_compose_base(cfg), "exec", "-T", svc, "mise", "install", node_spec],
            capture=True,
            check=False,
        )
    except Exception as exc:
        print(
            f"Warning: llmyard node install ({node_spec}) failed for slot {slot!r}: {exc}",
            file=sys.stderr,
        )
        return
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        print(
            f"Warning: llmyard node install ({node_spec}) failed for slot {slot!r}: {err}",
            file=sys.stderr,
        )


def _configure_safe_directory(cfg: FleetConfig, slot: str, worktree: Path) -> None:
    try:
        common_git = resolve_worktree_git_dir(worktree)
    except ValueError as exc:
        print(
            f"Warning: unable to configure safe.directory for slot {slot!r}: {exc}",
            file=sys.stderr,
        )
        return
    main_repo = common_git.parent if common_git.name == ".git" else common_git
    svc = service_name(slot)
    try:
        proc = _run(
            [
                *_compose_base(cfg),
                "exec",
                "-T",
                svc,
                "git",
                "config",
                "--global",
                "--replace-all",
                "safe.directory",
                str(main_repo),
            ],
            capture=True,
            check=False,
        )
    except Exception as exc:
        print(
            f"Warning: failed to configure safe.directory for slot {slot!r}: {exc}",
            file=sys.stderr,
        )
        return
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        print(
            f"Warning: failed to configure safe.directory for slot {slot!r}: {err}",
            file=sys.stderr,
        )


def _sync_standalone_repo(cfg: FleetConfig, slot_name: str) -> None:
    slot = cfg.slots[slot_name]
    if not slot.repo:
        return
    repo_url = cfg.repos[slot.repo].url
    svc = service_name(slot_name)
    q_url = shlex.quote(repo_url)
    q_branch = shlex.quote(slot.branch) if slot.branch else ""

    branch_block = ""
    if slot.branch:
        branch_block = (
            f"if git -C /work show-ref --verify --quiet refs/heads/{q_branch}; then "
            f"git -C /work checkout {q_branch}; "
            f"elif git -C /work show-ref --verify --quiet refs/remotes/origin/{q_branch}; then "
            f"git -C /work checkout -b {q_branch} --track origin/{q_branch}; "
            f"else git -C /work checkout -b {q_branch}; fi; "
        )

    script = (
        "set -euo pipefail; "
        "if [ ! -d /work/.git ]; then "
        f"git clone {q_url} /work; "
        "else "
        "cur_url=$(git -C /work remote get-url origin || true); "
        f"if [ \"$cur_url\" != {q_url} ]; then "
        f"echo \"Repo mismatch in /work: expected {repo_url}, got $cur_url\" >&2; exit 1; "
        "fi; "
        "git -C /work fetch --prune origin; "
        "fi; "
        f"{branch_block}"
        "git -C /work rev-parse --is-inside-work-tree >/dev/null"
    )
    _run([*_compose_base(cfg), "exec", "-T", svc, "bash", "-lc", script])


def _cmd_init(args: argparse.Namespace, cfg: FleetConfig) -> int:
    if sys.version_info < (3, 11):
        raise SystemExit("Python >= 3.11 is required.")

    _run([*_docker_base(cfg), "info"], capture=True)
    _run([*_docker_base(cfg), "compose", "version"], capture=True)

    agy_bin = expand_path(cfg.defaults.agy_binary)
    if not agy_bin.is_file():
        print(f"Warning: agy binary not found at {agy_bin}", file=sys.stderr)

    with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
        cfg = load_config(cfg.config_path)
        _ensure_slot_dirs(cfg)
        _build_image(cfg)
        compose_path = _write_compose(cfg)
    print(f"Initialized agy-fleet. Compose written to {compose_path}")
    return 0


def _cmd_build(args: argparse.Namespace, cfg: FleetConfig) -> int:
    _build_image(cfg, no_cache=args.no_cache)
    return 0


def _cmd_up(args: argparse.Namespace, cfg: FleetConfig) -> int:
    with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
        cfg = load_config(cfg.config_path)
        slots = _resolve_slots_arg(cfg, args.slot)
        _ensure_slot_dirs(cfg, slots)
        _write_compose(cfg)
        cmd = [*_compose_base(cfg), "up", "-d"]
        if args.slot:
            cmd.append(service_name(args.slot))
        _run(cmd)
        for s in slots:
            if cfg.slots[s].repo and not cfg.slots[s].worktree:
                _sync_standalone_repo(cfg, s)
            if cfg.slots[s].worktree:
                _configure_safe_directory(cfg, s, expand_path(cfg.slots[s].worktree).resolve())
            _install_llmyard_node(cfg, s)
    return 0


def _cmd_down(args: argparse.Namespace, cfg: FleetConfig) -> int:
    with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
        cfg = load_config(cfg.config_path)
        _resolve_slots_arg(cfg, args.slot)
        if not _compose_file(cfg).is_file():
            _write_compose(cfg)
        cmd = [*_compose_base(cfg), "stop"]
        if args.slot:
            cmd.append(service_name(args.slot))
        _run(cmd)
    return 0


def _cmd_login(args: argparse.Namespace, cfg: FleetConfig) -> int:
    _resolve_slots_arg(cfg, args.slot)
    svc = service_name(args.slot)
    _run([*_compose_base(cfg), "exec", "-it", svc, "agy", "login", "--no-browser"])
    return 0


def _cmd_logout(args: argparse.Namespace, cfg: FleetConfig) -> int:
    _resolve_slots_arg(cfg, args.slot)
    svc = service_name(args.slot)
    _run([*_compose_base(cfg), "exec", "-it", svc, "agy", "logout"])
    return 0


def _cmd_assign(args: argparse.Namespace, cfg: FleetConfig) -> int:
    if args.worktree and args.repo:
        raise SystemExit("Pass either <worktree> OR --repo/--branch, not both.")
    if not args.worktree and not args.repo:
        raise SystemExit("Provide <worktree> or --repo <name>.")

    with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
        cfg = load_config(cfg.config_path)
        _resolve_slots_arg(cfg, args.slot)
        current_slot = cfg.slots[args.slot]
        if (current_slot.worktree or current_slot.repo) and not getattr(args, "force", False):
            raise SystemExit(
                f"Slot {args.slot!r} is already assigned; unassign first or pass --force."
            )

        old_toml = cfg.config_path.read_text(encoding="utf-8")
        compose_path = _compose_file(cfg)
        old_compose = (
            compose_path.read_text(encoding="utf-8") if compose_path.is_file() else None
        )
        prior_state = _inspect_container_state(cfg, args.slot)
        if prior_state == "unknown":
            raise SystemExit(
                f"Cannot determine container state for slot {args.slot!r}; aborting."
            )
        if prior_state in {"running", "stopped"} and old_compose is None:
            raise SystemExit(
                f"Container for slot {args.slot!r} exists ({prior_state}) without prior compose.yaml; run 'rm' or 'up' first."
            )

        if args.worktree:
            wt = expand_path(args.worktree)
            try:
                resolve_worktree_git_dir(wt)
                if not getattr(args, "allow_primary", False) and not (wt / ".git").is_file():
                    raise ValueError(
                        f"Primary checkout is not allowed without --allow-primary: {wt}"
                    )
                wt_resolved = wt.resolve()
            except ValueError as exc:
                raise SystemExit(f"Invalid worktree: {exc}") from exc

            for other_name, other_slot in cfg.slots.items():
                if other_name == args.slot or not other_slot.worktree:
                    continue
                other_wt = expand_path(other_slot.worktree)
                other_cmp = other_wt.resolve() if other_wt.exists() else other_wt
                if other_cmp == wt_resolved:
                    raise SystemExit(
                        f"Worktree {wt_resolved} is already assigned to slot {other_name!r}."
                    )

            save_slot_assignment(cfg.config_path, args.slot, worktree=str(wt_resolved))
        else:
            if args.repo not in cfg.repos:
                raise SystemExit(f"Unknown repo {args.repo!r} in {cfg.config_path}")
            save_slot_assignment(
                cfg.config_path,
                args.slot,
                worktree=None,
                repo=args.repo,
                branch=args.branch,
            )

        runtime_touched = False
        try:
            new_cfg = load_config(cfg.config_path)
            _ensure_slot_dirs(new_cfg, [args.slot])
            _write_compose(new_cfg)
            svc = service_name(args.slot)
            runtime_touched = True
            _run([*_compose_base(new_cfg), "up", "-d", "--force-recreate", svc])

            if args.repo:
                _sync_standalone_repo(new_cfg, args.slot)
        except Exception:
            _rollback_slot_change(
                cfg, args.slot, old_toml, old_compose, prior_state, runtime_touched
            )
            raise

        if args.worktree:
            _configure_safe_directory(new_cfg, args.slot, wt_resolved)
            _install_worktree_toolchain(new_cfg, args.slot, wt_resolved)
        _install_llmyard_node(new_cfg, args.slot)

    print(f"Assigned slot {args.slot!r}.")
    return 0


def _cmd_unassign(args: argparse.Namespace, cfg: FleetConfig) -> int:
    with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
        cfg = load_config(cfg.config_path)
        _resolve_slots_arg(cfg, args.slot)
        expect_wt = getattr(args, "expect_worktree", None)
        if expect_wt:
            expected_resolved = expand_path(expect_wt).resolve()
            cur_wt = cfg.slots[args.slot].worktree
            if not cur_wt:
                raise SystemExit(
                    f"Slot {args.slot!r} has no worktree assigned (expected {expected_resolved})."
                )
            cur_resolved = expand_path(cur_wt).resolve()
            if cur_resolved != expected_resolved:
                raise SystemExit(
                    f"Slot {args.slot!r} worktree mismatch: expected {expected_resolved}, got {cur_resolved}."
                )

        old_toml = cfg.config_path.read_text(encoding="utf-8")
        compose_path = _compose_file(cfg)
        old_compose = (
            compose_path.read_text(encoding="utf-8") if compose_path.is_file() else None
        )
        prior_state = _inspect_container_state(cfg, args.slot)
        if prior_state == "unknown":
            raise SystemExit(
                f"Cannot determine container state for slot {args.slot!r}; aborting."
            )
        if prior_state in {"running", "stopped"} and old_compose is None:
            raise SystemExit(
                f"Container for slot {args.slot!r} exists ({prior_state}) without prior compose.yaml; run 'rm' or 'up' first."
            )

        save_slot_assignment(cfg.config_path, args.slot, worktree=None, repo=None, branch=None)
        runtime_touched = False
        try:
            new_cfg = load_config(cfg.config_path)
            _ensure_slot_dirs(new_cfg, [args.slot])
            _write_compose(new_cfg)
            svc = service_name(args.slot)
            runtime_touched = True
            _run([*_compose_base(new_cfg), "up", "-d", "--force-recreate", svc])
        except Exception:
            _rollback_slot_change(
                cfg, args.slot, old_toml, old_compose, prior_state, runtime_touched
            )
            raise
    print(f"Unassigned slot {args.slot!r}.")
    return 0


def _validate_round_name(name: str) -> str:
    if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", name):
        raise ValueError(
            f"Invalid round name {name!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$"
        )
    if name == "conversation":
        raise ValueError("Round name 'conversation' is reserved.")
    return name


def _validate_conversation_id(cid: str) -> str:
    if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$", cid):
        raise ValueError(
            f"Invalid conversation id {cid!r}: must match ^[A-Za-z0-9][A-Za-z0-9-]{{0,127}}$"
        )
    return cid


def _assert_no_symlink_components(base: Path, target: Path) -> None:
    """Raise ValueError if base or any path component down to target is a symlink."""
    if base.is_symlink():
        raise ValueError(f"Symlinked base directory is not allowed: {base}")
    try:
        rel = target.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path {target} escapes base {base}") from exc

    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlinked path is not allowed: {cur}")


def _safe_lstat_check(path: Path, *, expect_dir: bool | None = None) -> None:
    """Refuse symlinks or unexpected file types at path if it already exists."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlinked path: {path}")
    if expect_dir is True and not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Expected directory at {path}")
    if expect_dir is False and not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Expected regular file at {path}")


def _safe_mkdir_nofollow(base: Path, target_dir: Path, *, overwrite: bool = False) -> int:
    """Create target_dir if absent (or reuse if overwrite=True) and return an O_DIRECTORY|O_NOFOLLOW fd."""
    _assert_no_symlink_components(base, target_dir.parent)
    _safe_lstat_check(target_dir, expect_dir=True)
    try:
        os.mkdir(target_dir, 0o700)
    except FileExistsError:
        if not overwrite:
            raise ValueError(
                f"Round directory already exists: {target_dir} (pass --overwrite to reuse)"
            )
        _safe_lstat_check(target_dir, expect_dir=True)
    return os.open(target_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _write_file_at_dir_fd(dir_fd: int, filename: str, text: str | bytes) -> None:
    """Atomically write filename inside dir_fd using O_EXCL|O_NOFOLLOW temp file + renameat."""
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing symlinked file: {filename}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file: {filename}")

    tmp_name = f".{filename}-{secrets.token_hex(8)}.tmp"
    fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        if isinstance(text, bytes):
            with os.fdopen(fd, "wb") as f:
                f.write(text)
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except Exception:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _safe_atomic_write_text(base: Path, target_path: Path, text: str) -> None:
    """Atomically write text to target_path after verifying no symlink components."""
    _assert_no_symlink_components(base, target_path)
    _safe_lstat_check(target_path, expect_dir=False)
    parent_fd = os.open(target_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _write_file_at_dir_fd(parent_fd, target_path.name, text)
    finally:
        os.close(parent_fd)


def _safe_read_text_nofollow(base: Path, target_path: Path, *, max_bytes: int = 4096) -> str:
    """Read a regular file without following symlinks or blocking on FIFOs."""
    _assert_no_symlink_components(base, target_path)
    fd = os.open(target_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file at {target_path}")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            return f.read(max_bytes)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _stop_container_agy(
    cfg: FleetConfig,
    svc: str,
    proc: subprocess.Popen[str] | None = None,
) -> None:
    """Stop agy inside the target slot container and end the host exec client."""
    base = _compose_base(cfg)
    try:
        term_proc = _run(
            [*base, "exec", "-T", svc, "pkill", "-TERM", "-x", "agy"],
            capture=True,
            check=False,
        )
        if term_proc.returncode == 0:
            time.sleep(0.2)
            _run(
                [*base, "exec", "-T", svc, "pkill", "-KILL", "-x", "agy"],
                capture=True,
                check=False,
            )
    except OSError:
        pass

    if proc is not None:
        try:
            proc.kill()
        except OSError:
            pass
        close_fn = getattr(proc.stdout, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except (OSError, TypeError, subprocess.TimeoutExpired):
            try:
                proc.wait()
            except OSError:
                pass


def _extract_conversation_id(event_obj: dict[str, object]) -> str | None:
    """Extract conversation_id from a stream-json event object."""
    cid = event_obj.get("conversation_id")
    if isinstance(cid, str) and cid.strip():
        return cid.strip()
    event_name = event_obj.get("event")
    if isinstance(event_name, str):
        nested = event_obj.get(event_name)
        if isinstance(nested, dict):
            nested_cid = nested.get("conversation_id")
            if isinstance(nested_cid, str) and nested_cid.strip():
                return nested_cid.strip()
    return None


def _verify_slot_before_run(
    cfg: FleetConfig,
    slot: str,
    expected_worktree: str | None = None,
) -> bool:
    """Run the same checks as `agy-fleet verify` for the slot's assigned worktree."""
    assigned_wt = cfg.slots[slot].worktree
    if not assigned_wt:
        print(
            f"Refusing to start run: slot {slot!r} has no worktree assigned.",
            file=sys.stderr,
        )
        return False
    if expected_worktree is not None:
        if Path(assigned_wt).resolve() != Path(expected_worktree).resolve():
            print(
                f"Refusing to start run: slot {slot!r} worktree {assigned_wt!r} does not match {expected_worktree!r}.",
                file=sys.stderr,
            )
            return False
    verify_rc = _cmd_verify(
        argparse.Namespace(slot=slot, worktree=expected_worktree or assigned_wt, json=False),
        cfg,
    )
    if verify_rc != 0:
        print(
            f"Refusing to start run: verification failed for slot {slot!r}.",
            file=sys.stderr,
        )
        return False
    return True


def _run_headless(args: argparse.Namespace, cfg: FleetConfig, agy_args: list[str]) -> int:
    if not args.brief:
        print("Error: --brief <file> is required with --headless.", file=sys.stderr)
        return 1
    if args.conversation and args.continue_last:
        print(
            "Error: --conversation and --continue-last are mutually exclusive.",
            file=sys.stderr,
        )
        return 1

    if args.timeout is not None and args.timeout <= 0:
        print("Error: --timeout must be a positive number of seconds.", file=sys.stderr)
        return 1

    brief_path = expand_path(args.brief)
    if not brief_path.is_file():
        print(f"Error: brief file not found: {brief_path}", file=sys.stderr)
        return 1
    try:
        brief_text = brief_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"Error: unable to read brief file {brief_path}: {exc}", file=sys.stderr)
        return 1
    if not brief_text.strip():
        print(f"Error: brief file is empty: {brief_path}", file=sys.stderr)
        return 1

    try:
        round_name = (
            _validate_round_name(args.round)
            if args.round
            else datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        )
        conversation_id: str | None = (
            _validate_conversation_id(args.conversation.strip())
            if args.conversation
            else None
        )
        _ensure_slot_dirs(cfg, [args.slot])
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    state_dir = fleet_state_dir(cfg)
    slot_dir = state_dir / "slots" / args.slot
    inbox_dir = slot_dir / "inbox"
    outbox_dir = slot_dir / "outbox"

    if args.continue_last:
        conv_path = outbox_dir / "conversation"
        try:
            last_conv = _safe_read_text_nofollow(state_dir, conv_path).strip()
            conversation_id = _validate_conversation_id(last_conv)
        except FileNotFoundError:
            print(
                f"Error: no previous conversation found at {conv_path} for --continue-last.",
                file=sys.stderr,
            )
            return 1
        except (OSError, ValueError) as exc:
            print(f"Error: unable to read {conv_path}: {exc}", file=sys.stderr)
            return 1

    safe_brief_name = re.sub(r"[^A-Za-z0-9._-]", "_", brief_path.name) or "brief.md"
    inbox_brief_path = inbox_dir / f"{round_name}-{safe_brief_name}"
    round_dir = outbox_dir / round_name
    stream_path = round_dir / "stream.jsonl"

    try:
        round_dir_fd = _safe_mkdir_nofollow(
            state_dir,
            round_dir,
            overwrite=bool(args.overwrite),
        )
    except (OSError, ValueError) as exc:
        print(f"Error: unsafe outbox round directory {round_dir}: {exc}", file=sys.stderr)
        return 1

    try:
        try:
            _safe_lstat_check(stream_path, expect_dir=False)
            stream_flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            stream_flags |= os.O_TRUNC if args.overwrite else os.O_EXCL
            stream_fd = os.open(
                stream_path.name,
                stream_flags,
                0o600,
                dir_fd=round_dir_fd,
            )
            try:
                if not stat.S_ISREG(os.fstat(stream_fd).st_mode):
                    raise ValueError(f"Expected regular file at {stream_path}")
            except Exception:
                os.close(stream_fd)
                raise
        except (OSError, ValueError) as exc:
            print(f"Error: unsafe outbox stream file {stream_path}: {exc}", file=sys.stderr)
            return 1

        try:
            _safe_atomic_write_text(state_dir, inbox_brief_path, brief_text)
        except (OSError, ValueError) as exc:
            os.close(stream_fd)
            print(f"Error: failed to stage brief in inbox: {exc}", file=sys.stderr)
            return 1

        svc = service_name(args.slot)
        cmd = [
            *_compose_base(cfg),
            "exec",
            "-T",
            svc,
            "agy",
            "-p",
            brief_text,
            "--output-format",
            "stream-json",
        ]
        if conversation_id:
            cmd.append(f"--conversation={conversation_id}")
        cmd.extend(agy_args)

        started_at = datetime.now(timezone.utc).isoformat()
        final_result_event: dict[str, object] | None = None
        status_override: str | None = None
        exit_code = 1
        stream_error: str | None = None
        proc: subprocess.Popen[str] | None = None
        timer: threading.Timer | None = None
        timed_out = False

        try:
            with os.fdopen(stream_fd, "w", encoding="utf-8") as stream_f:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                if args.timeout is not None:
                    def _on_timeout() -> None:
                        nonlocal timed_out
                        timed_out = True
                        _stop_container_agy(cfg, svc, proc=proc)

                    timer = threading.Timer(args.timeout, _on_timeout)
                    timer.daemon = True
                    timer.start()

                assert proc.stdout is not None
                for line in proc.stdout:
                    stream_f.write(line)
                    stream_f.flush()
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event_obj = json.loads(stripped)
                    except ValueError:
                        continue
                    if isinstance(event_obj, dict):
                        found_cid = _extract_conversation_id(event_obj)
                        if found_cid:
                            conversation_id = _validate_conversation_id(found_cid)
                        if event_obj.get("event") == "result" and isinstance(
                            event_obj.get("result"), dict
                        ):
                            final_result_event = event_obj["result"]
                try:
                    raw_rc = proc.wait(timeout=2 if timed_out else None)
                except TypeError:
                    raw_rc = proc.wait()
                exit_code = 128 + (-raw_rc) if raw_rc < 0 else raw_rc
                if timed_out:
                    status_override = "TIMEOUT"
                    if exit_code == 0:
                        exit_code = 124
        except KeyboardInterrupt:
            status_override = "INTERRUPTED"
            exit_code = 130
            _stop_container_agy(cfg, svc, proc=proc)
        except (OSError, ValueError) as exc:
            if timed_out:
                status_override = "TIMEOUT"
                exit_code = 124
            else:
                stream_error = str(exc)
                status_override = "ERROR"
                exit_code = 1
                print(f"Error: headless run failed: {exc}", file=sys.stderr)
                if proc is not None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait()
                    except OSError:
                        pass
        finally:
            if timer is not None:
                timer.cancel()

        finished_at = datetime.now(timezone.utc).isoformat()
        status = status_override or (
            str(final_result_event.get("status")) if final_result_event and final_result_event.get("status") else None
        )
        response_text = final_result_event.get("response") if final_result_event else None
        result_payload = {
            "slot": args.slot,
            "round": round_name,
            "conversation_id": conversation_id,
            "exit_code": exit_code,
            "started_at": started_at,
            "finished_at": finished_at,
            "status": status,
            "response": response_text,
            "result": final_result_event,
        }
        try:
            _write_file_at_dir_fd(
                round_dir_fd,
                "result.json",
                json.dumps(result_payload, indent=2) + "\n",
            )
            if conversation_id and stream_error is None:
                _safe_atomic_write_text(
                    state_dir,
                    outbox_dir / "conversation",
                    f"{conversation_id}\n",
                )
        except (OSError, ValueError) as exc:
            print(f"Error: failed to write outbox result: {exc}", file=sys.stderr)
            return 1

        print(
            f"Headless round {round_name!r} for slot {args.slot!r}: "
            f"exit={exit_code} status={status or '-'} conversation={conversation_id or '-'} "
            f"outbox={round_dir}"
        )
        return exit_code
    finally:
        os.close(round_dir_fd)


def _cmd_run(args: argparse.Namespace, cfg: FleetConfig) -> int:
    if args.headless and args.skip_verify:
        print(
            "Error: --skip-verify cannot be combined with --headless.",
            file=sys.stderr,
        )
        return 1

    if not args.headless and (
        args.brief
        or args.round
        or args.continue_last
        or args.conversation
        or args.overwrite
        or args.timeout is not None
    ):
        print(
            "Error: --brief, --round, --conversation, --continue-last, --overwrite, and --timeout require --headless.",
            file=sys.stderr,
        )
        return 1

    _resolve_slots_arg(cfg, args.slot)

    if not args.skip_verify and not _verify_slot_before_run(cfg, args.slot):
        return 1

    agy_args = list(args.agy_args)
    if agy_args and agy_args[0] == "--":
        agy_args = agy_args[1:]

    if args.headless:
        return _run_headless(args, cfg, agy_args)

    svc = service_name(args.slot)
    cmd = [*_compose_base(cfg), "exec"]
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        cmd.append("-T")
    cmd.extend([svc, "agy", *agy_args])
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


def _validate_issue_id(issue_id: str) -> str:
    if not re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", issue_id):
        raise ValueError(
            f"Invalid issue id {issue_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$"
        )
    return issue_id


def _assert_path_outside_forbidden(cfg: FleetConfig, target: Path, label: str) -> None:
    target_resolved = target.resolve()

    state_resolved = fleet_state_dir(cfg).resolve()
    if target_resolved.is_relative_to(state_resolved):
        raise ValueError(
            f"{label} {target} must be outside fleet state dir {state_resolved}."
        )

    for slot_cfg in cfg.slots.values():
        if not slot_cfg.worktree:
            continue
        wt_path = Path(slot_cfg.worktree)
        wt_resolved = wt_path.resolve()
        if target_resolved.is_relative_to(wt_resolved):
            raise ValueError(
                f"{label} {target} must be outside slot worktree {wt_resolved}."
            )
        try:
            common_git = resolve_worktree_git_dir(wt_path).resolve()
        except (OSError, ValueError):
            common_git = None
        if common_git is not None:
            if target_resolved.is_relative_to(common_git):
                raise ValueError(
                    f"{label} {target} must be outside common git dir {common_git}."
                )
            if common_git.name == ".git":
                main_checkout = common_git.parent.resolve()
                if target_resolved.is_relative_to(main_checkout):
                    raise ValueError(
                        f"{label} {target} must be outside main checkout {main_checkout}."
                    )


def _validate_reports_dir(cfg: FleetConfig, slot: str, raw_reports: str, issue_id: str) -> Path:
    reports_dir = expand_path(raw_reports)
    _safe_lstat_check(reports_dir, expect_dir=True)
    _assert_path_outside_forbidden(cfg, reports_dir, "Reports directory")
    _assert_path_outside_forbidden(cfg, reports_dir / issue_id, "Issue reports directory")

    if not reports_dir.exists():
        reports_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    _safe_lstat_check(reports_dir, expect_dir=True)
    return reports_dir


@contextlib.contextmanager
def _acquire_issue_lock(reports_dir: Path, issue_dir: Path):
    issue_dir_fd = _safe_mkdir_nofollow(reports_dir, issue_dir, overwrite=True)
    os.close(issue_dir_fd)
    lock_path = issue_dir / ".lock"
    _assert_no_symlink_components(reports_dir, lock_path)
    _safe_lstat_check(lock_path, expect_dir=False)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ValueError(f"Expected regular lock file at {lock_path}")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                raise ValueError(
                    f"Issue lock is already held by another round or --mark-reviewed: {lock_path}"
                ) from exc
            raise
        try:
            yield
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(lock_fd)


def _load_issue_state(
    reports_dir: Path,
    issue_dir: Path,
    issue_id: str,
    slot: str,
    *,
    require_exists: bool = False,
) -> dict[str, object]:
    state_path = issue_dir / "state.json"
    _assert_no_symlink_components(reports_dir, state_path)
    _safe_lstat_check(state_path, expect_dir=False)
    try:
        raw = _safe_read_text_nofollow(reports_dir, state_path, max_bytes=4 * 1024 * 1024)
    except FileNotFoundError:
        if require_exists:
            raise ValueError(f"Missing state file: {state_path}")
        return {
            "issue": issue_id,
            "slot": slot,
            "worktree": None,
            "base_tree": None,
            "prev_tree": None,
            "last_round_number": 0,
            "rounds": [],
        }
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid state file format at {state_path}")
    return data


def _reconcile_leftover_round_dirs(
    reports_dir: Path,
    issue_dir: Path,
    issue_id: str,
    state: dict[str, object],
) -> None:
    rounds = state.get("rounds")
    if not isinstance(rounds, list):
        rounds = []
        state["rounds"] = rounds
    recorded = {r.get("round") for r in rounds if isinstance(r, dict)}
    pattern = re.compile(rf"^{re.escape(issue_id)}-r([1-9][0-9]*)([a-z]?)$")
    added = False
    leftovers: list[tuple[int, int, str]] = []
    for entry in issue_dir.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        m = pattern.fullmatch(entry.name)
        if not m or entry.name in recorded:
            continue
        num = int(m.group(1))
        suffix = m.group(2)
        attempt = 1 if not suffix else (ord(suffix) - ord("a") + 1)
        leftovers.append((num, attempt, entry.name))

    for num, attempt, name in sorted(leftovers):
        rounds.append(
            {
                "round": name,
                "number": num,
                "attempt": attempt,
                "status": "failed",
                "failed_step": "aborted",
                "new_tree": None,
                "conversation_id": None,
            }
        )
        added = True

    if added:
        _safe_atomic_write_text(
            reports_dir,
            issue_dir / "state.json",
            json.dumps(state, indent=2) + "\n",
        )


def _next_round_name(issue_id: str, state: dict[str, object]) -> tuple[str, int, int]:
    last_num = int(state.get("last_round_number") or 0)
    rounds = state.get("rounds")
    if not isinstance(rounds, list):
        rounds = []
    next_num = last_num + 1
    if rounds and isinstance(rounds[-1], dict) and rounds[-1].get("status") != "passed":
        attempts = sum(
            1 for r in rounds if isinstance(r, dict) and r.get("number") == next_num
        ) + 1
    else:
        attempts = 1
    if attempts > 26:
        raise ValueError(f"Too many retry attempts ({attempts}) for round {next_num}")
    suffix = "" if attempts == 1 else chr(ord("a") + attempts - 1)
    return _validate_round_name(f"{issue_id}-r{next_num}{suffix}"), next_num, attempts


def _capture_slot_usage(cfg: FleetConfig, slot: str) -> str:
    svc = service_name(slot)
    try:
        proc = _run(
            [*_compose_base(cfg), "exec", "-T", svc, "agy", "usage"],
            capture=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        return "unavailable"
    if proc.returncode != 0:
        return "unavailable"
    return proc.stdout if proc.stdout else "unavailable"


def _snapshot_worktree_tree(worktree: Path) -> str:
    with tempfile.TemporaryDirectory() as tmp_idx_dir:
        tmp_index = Path(tmp_idx_dir) / "index"
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(tmp_index)
        for git_args in (["read-tree", "HEAD"], ["add", "-A"], ["write-tree"]):
            proc = subprocess.run(
                ["git", *git_args],
                cwd=worktree,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).strip() or f"git {git_args[0]} failed"
                raise ValueError(err)
        tree_id = proc.stdout.strip()
        if not re.fullmatch(r"^[0-9a-f]{40,64}$", tree_id):
            raise ValueError(f"Unexpected git write-tree output: {tree_id!r}")
        return tree_id


def _parse_docker_top_cmds(stdout: str) -> list[str]:
    lines = [line for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return []
    ncols = len(lines[0].split())
    if ncols < 1:
        return []
    cmds: list[str] = []
    for line in lines[1:]:
        parts = line.split(None, ncols - 1)
        if len(parts) >= ncols:
            cmds.append(parts[ncols - 1].strip())
    return cmds


def _is_idle_cmds(cmds: list[str]) -> bool:
    if len(cmds) != 1:
        return False
    tokens = cmds[0].split()
    return bool(tokens) and Path(tokens[0]).name == "sleep" and tokens[1:] == ["infinity"]


def _check_and_cleanup_idle(cfg: FleetConfig, slot: str) -> tuple[bool, str]:
    cname = container_name(cfg.config_path, slot)
    svc = service_name(slot)

    def _top() -> tuple[bool, list[str], str]:
        try:
            proc = _run([*_docker_base(cfg), "top", cname], capture=True, check=False)
        except OSError as exc:
            return False, [], str(exc)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip() or f"docker top exited {proc.returncode}"
            return False, [], err
        cmds = _parse_docker_top_cmds(proc.stdout)
        return _is_idle_cmds(cmds), cmds, ""

    idle, cmds, err = _top()
    if err:
        return False, err
    if idle:
        return True, "idle"

    leftovers: list[str] = []
    for cmd_str in cmds:
        tokens = cmd_str.split()
        if not tokens:
            continue
        exe = Path(tokens[0]).name
        if exe != "sleep" and exe not in leftovers:
            leftovers.append(exe)

    for name in leftovers:
        try:
            _run(
                [*_compose_base(cfg), "exec", "-T", svc, "pkill", "-u", "dev", "-x", "--", re.escape(name)],
                capture=True,
                check=False,
            )
        except OSError:
            pass

    idle, cmds, err = _top()
    if err:
        return False, err
    actions = f"killed leftovers: {', '.join(leftovers)}" if leftovers else "no pkillable leftovers"
    if idle:
        return True, actions

    try:
        restart_proc = _run(
            [*_compose_base(cfg), "restart", svc],
            capture=True,
            check=False,
        )
    except OSError as exc:
        return False, f"{actions}; restart failed: {exc}"
    if restart_proc.returncode != 0:
        rerr = (restart_proc.stderr or restart_proc.stdout).strip() or f"exit {restart_proc.returncode}"
        return False, f"{actions}; restart failed: {rerr}"

    idle, cmds, err = _top()
    if err:
        return False, f"{actions}; restarted {svc}; {err}"
    if idle:
        return True, f"{actions}; restarted {svc}"
    return False, f"{actions}; restarted {svc}; still not idle ({len(cmds)} procs)"


def _validate_round_summary_for_review(
    reports_dir: Path,
    issue_dir: Path,
    state: dict[str, object],
    target_round: str,
) -> str:
    """Validate target_round summary.json and state entry, returning its new_tree."""
    summary_path = issue_dir / target_round / "summary.json"
    raw_summary = _safe_read_text_nofollow(
        reports_dir,
        summary_path,
        max_bytes=4 * 1024 * 1024,
    )
    summary = json.loads(raw_summary)

    if (
        not isinstance(summary, dict)
        or summary.get("round") != target_round
        or summary.get("passed") is not True
        or summary.get("failed_step") is not None
    ):
        raise ValueError(
            f"round {target_round!r} did not pass all steps or round mismatch"
        )
    steps = summary.get("steps")
    if (
        not isinstance(steps, list)
        or not steps
        or not all(isinstance(s, dict) and s.get("passed") is True for s in steps)
    ):
        raise ValueError(f"summary steps incomplete for {target_round!r}")
    trees = summary.get("trees")
    new_tree = trees.get("new") if isinstance(trees, dict) else None
    if not isinstance(new_tree, str) or not re.fullmatch(r"^[0-9a-f]{40,64}$", new_tree):
        raise ValueError(f"missing valid new tree id for {target_round!r}")

    rounds = state.get("rounds")
    if not isinstance(rounds, list):
        raise ValueError(f"invalid state rounds for {target_round!r}")
    target_idx: int | None = None
    for idx, r in enumerate(rounds):
        if isinstance(r, dict) and r.get("round") == target_round and r.get("status") == "passed":
            target_idx = idx
            break
    if target_idx is None:
        raise ValueError(f"passed round {target_round!r} not found in state.json")

    cur_prev = state.get("prev_tree")
    if isinstance(cur_prev, str) and cur_prev != state.get("base_tree"):
        prev_idx: int | None = None
        for idx, r in enumerate(rounds):
            if isinstance(r, dict) and r.get("status") == "passed" and r.get("new_tree") == cur_prev:
                prev_idx = idx
        if prev_idx is not None and target_idx < prev_idx:
            raise ValueError(f"target round {target_round!r} is older than current prev_tree")

    return new_tree


def _mark_round_reviewed_in_state(
    reports_dir: Path,
    issue_dir: Path,
    state: dict[str, object],
    target_round: str,
) -> str:
    """Validate target_round summary, advance prev_tree, and atomically persist state.json."""
    new_tree = _validate_round_summary_for_review(
        reports_dir, issue_dir, state, target_round
    )
    state["prev_tree"] = new_tree
    _safe_atomic_write_text(
        reports_dir,
        issue_dir / "state.json",
        json.dumps(state, indent=2) + "\n",
    )
    return new_tree


def _cmd_round_mark_reviewed(
    args: argparse.Namespace,
    cfg: FleetConfig,
    reports_dir: Path,
    issue_id: str,
    expected_wt: str,
) -> int:
    if args.brief or args.fresh or getattr(args, "override_stop", False) or args.agy_args:
        print(
            "Round mark-reviewed failed: step=setup (--mark-reviewed cannot be combined with --brief, --fresh, --override-stop, or agy args)",
            file=sys.stderr,
        )
        return 1
    try:
        target_round = _validate_round_name(args.mark_reviewed)
        issue_dir = reports_dir / issue_id
        with _acquire_issue_lock(reports_dir, issue_dir):
            state = _load_issue_state(
                reports_dir,
                issue_dir,
                issue_id,
                args.slot,
                require_exists=True,
            )
            assigned_wt = cfg.slots[args.slot].worktree
            if not assigned_wt or str(Path(assigned_wt).resolve()) != expected_wt:
                print(
                    f"Round mark-reviewed failed: step=verify (slot {args.slot!r} worktree {assigned_wt!r} != {expected_wt!r})",
                    file=sys.stderr,
                )
                return 1
            state_wt = state.get("worktree")
            if state_wt is not None and state_wt != expected_wt:
                print(
                    f"Round mark-reviewed failed: step=verify (issue worktree {state_wt!r} != {expected_wt!r})",
                    file=sys.stderr,
                )
                return 1

            new_tree = _mark_round_reviewed_in_state(
                reports_dir, issue_dir, state, target_round
            )
    except (OSError, ValueError) as exc:
        print(f"Round mark-reviewed failed: step=setup ({exc})", file=sys.stderr)
        return 1

    print(f"Marked round {target_round!r} reviewed for issue {issue_id!r} (prev={new_tree}).")
    return 0


def _safe_validate_conv_id(raw_cid: object) -> tuple[str | None, bool]:
    if not isinstance(raw_cid, str) or not raw_cid.strip():
        return None, False
    try:
        return _validate_conversation_id(raw_cid.strip()), False
    except ValueError:
        return None, True


@contextlib.contextmanager
def _sigterm_as_keyboard_interrupt(*, include_sighup: bool = False):
    """Temporarily translate SIGTERM (and optionally SIGHUP) to KeyboardInterrupt on the main thread."""
    is_main_thread = threading.current_thread() is threading.main_thread()
    prev_handlers: list[tuple[int, object]] = []
    if is_main_thread:
        def _on_signal(_signum: int, _frame: object) -> None:
            raise KeyboardInterrupt()

        sigs = [signal.SIGTERM]
        if include_sighup and hasattr(signal, "SIGHUP"):
            sigs.append(signal.SIGHUP)
        for sig in sigs:
            if signal.getsignal(sig) is signal.SIG_IGN:
                continue
            prev = signal.signal(sig, _on_signal)
            if prev is not None:
                prev_handlers.append((sig, prev))
    try:
        yield
    finally:
        for sig, prev in reversed(prev_handlers):
            if prev is not None:
                signal.signal(sig, prev)


def _has_two_consecutive_failed_rounds(rounds: object) -> bool:
    """Return True if the last two non-interrupted rounds both failed in the same sequence."""
    if not isinstance(rounds, list):
        return False
    non_interrupted = [
        r for r in rounds if isinstance(r, dict) and not r.get("interrupted")
    ]
    if len(non_interrupted) < 2:
        return False
    r_prev, r_last = non_interrupted[-2], non_interrupted[-1]
    return (
        r_prev.get("status") == "failed"
        and r_last.get("status") == "failed"
        and r_prev.get("number") == r_last.get("number")
    )


def _cmd_round(args: argparse.Namespace, cfg: FleetConfig) -> int:
    def _setup_fail(msg: str) -> int:
        print(f"Round setup failed: step=setup ({msg})", file=sys.stderr)
        return 1

    _resolve_slots_arg(cfg, args.slot)
    try:
        issue_id = _validate_issue_id(args.issue)
        expected_wt = str(expand_path(args.worktree).resolve())
        reports_dir = _validate_reports_dir(cfg, args.slot, args.reports, issue_id)
    except (OSError, ValueError) as exc:
        return _setup_fail(str(exc))

    if args.mark_reviewed is not None:
        return _cmd_round_mark_reviewed(args, cfg, reports_dir, issue_id, expected_wt)

    if not args.brief:
        return _setup_fail("--brief <file> is required")
    if args.timeout is not None and args.timeout <= 0:
        return _setup_fail("--timeout must be a positive number of seconds")

    issue_dir = reports_dir / issue_id
    try:
        with _acquire_issue_lock(reports_dir, issue_dir), _sigterm_as_keyboard_interrupt():
            state = _load_issue_state(reports_dir, issue_dir, issue_id, args.slot)
            _reconcile_leftover_round_dirs(reports_dir, issue_dir, issue_id, state)
            rounds_before = state.get("rounds")
            if isinstance(rounds_before, list):
                for r in reversed(rounds_before):
                    if isinstance(r, dict) and r.get("status") == "passed":
                        r_name = r.get("round")
                        if r.get("new_tree") != state.get("prev_tree"):
                            raise ValueError(
                                f"round {r_name} passed but is not marked reviewed; "
                                "run agy-fleet review or --mark-reviewed"
                            )
                        break
            if not getattr(args, "override_stop", False):
                stop_reason = _compute_review_stop_reason(rounds_before)
                if stop_reason:
                    print(f"STOP: {stop_reason}")
                    return 3
                if _has_two_consecutive_failed_rounds(rounds_before):
                    print("STOP: 2 consecutive failed rounds")
                    return 3
            round_name, round_num, attempt = _next_round_name(issue_id, state)
            round_dir = issue_dir / round_name
            round_dir_fd = _safe_mkdir_nofollow(reports_dir, round_dir, overwrite=False)

            steps_log: list[dict[str, object]] = []
            summary: dict[str, object] = {
                "issue": issue_id,
                "slot": args.slot,
                "round": round_name,
                "passed": False,
                "failed_step": None,
                "steps": steps_log,
                "trees": {
                    "base": state.get("base_tree"),
                    "prev": state.get("prev_tree"),
                    "new": None,
                },
                "usage_before": None,
                "usage_after": None,
                "conversation_id": None,
            }
            if getattr(args, "override_stop", False):
                summary["override_stop"] = True

            def _persist_round(
                failed_step: str | None,
                *,
                passed: bool,
                new_tree: str | None = None,
                conv_id: str | None = None,
                interrupted: bool = False,
            ) -> dict[str, object]:
                fresh_state = _load_issue_state(reports_dir, issue_dir, issue_id, args.slot)
                if fresh_state.get("worktree") is None and state.get("worktree") is not None:
                    fresh_state["worktree"] = state.get("worktree")
                if fresh_state.get("base_tree") is None and state.get("base_tree") is not None:
                    fresh_state["base_tree"] = state.get("base_tree")
                if fresh_state.get("prev_tree") is None and state.get("prev_tree") is not None:
                    fresh_state["prev_tree"] = state.get("prev_tree")

                summary["passed"] = passed
                summary["failed_step"] = failed_step
                summary["trees"] = {
                    "base": fresh_state.get("base_tree"),
                    "prev": fresh_state.get("prev_tree"),
                    "new": new_tree,
                }
                if conv_id:
                    summary["conversation_id"] = conv_id
                _write_file_at_dir_fd(round_dir_fd, "summary.json", json.dumps(summary, indent=2) + "\n")

                rounds_list = fresh_state.get("rounds")
                if not isinstance(rounds_list, list):
                    rounds_list = []
                    fresh_state["rounds"] = rounds_list
                round_entry: dict[str, object] = {
                    "round": round_name,
                    "number": round_num,
                    "attempt": attempt,
                    "status": "passed" if passed else "failed",
                    "failed_step": failed_step,
                    "new_tree": new_tree,
                    "conversation_id": conv_id,
                }
                if interrupted:
                    round_entry["interrupted"] = True
                rounds_list.append(round_entry)
                if passed:
                    fresh_state["last_round_number"] = round_num
                _safe_atomic_write_text(
                    reports_dir,
                    issue_dir / "state.json",
                    json.dumps(fresh_state, indent=2) + "\n",
                )
                return fresh_state

            headless_launched = False

            def _run_post_headless_cleanup() -> None:
                if summary.get("usage_after") is None:
                    try:
                        u_after = _capture_slot_usage(cfg, args.slot)
                        summary["usage_after"] = u_after
                        _write_file_at_dir_fd(round_dir_fd, "usage-after.txt", u_after)
                        steps_log.append(
                            {
                                "name": "usage_after",
                                "passed": True,
                                "detail": "unavailable" if u_after == "unavailable" else "ok",
                            }
                        )
                    except (KeyboardInterrupt, Exception) as exc:
                        steps_log.append(
                            {
                                "name": "usage_after",
                                "passed": False,
                                "detail": type(exc).__name__,
                            }
                        )
                if not any(s.get("name") == "idle_check" for s in steps_log):
                    try:
                        idle_ok, idle_detail = _check_and_cleanup_idle(cfg, args.slot)
                        steps_log.append(
                            {
                                "name": "idle_check",
                                "passed": idle_ok,
                                "detail": idle_detail,
                            }
                        )
                    except (KeyboardInterrupt, Exception) as exc:
                        steps_log.append(
                            {
                                "name": "idle_check",
                                "passed": False,
                                "detail": type(exc).__name__,
                            }
                        )

            def _fail(
                step_name: str,
                detail: str,
                *,
                exit_code: int = 1,
                conv_id: str | None = None,
            ) -> int:
                steps_log.append({"name": step_name, "passed": False, "detail": detail})
                if headless_launched:
                    _run_post_headless_cleanup()
                persisted_rounds: object = None
                try:
                    persisted_state = _persist_round(
                        step_name,
                        passed=False,
                        conv_id=conv_id,
                        interrupted=(exit_code == 130),
                    )
                    persisted_rounds = persisted_state.get("rounds")
                except (OSError, ValueError) as exc:
                    print(f"Error: failed to persist round summary: {exc}", file=sys.stderr)
                print(f"Round {round_name!r} failed: step={step_name} ({detail})", file=sys.stderr)
                if exit_code != 130 and _has_two_consecutive_failed_rounds(persisted_rounds):
                    print("STOP: 2 consecutive failed rounds")
                    return 3
                return exit_code if exit_code != 0 else 1

            current_step = "verify"
            conv_id: str | None = None
            try:
                # 1. verify
                current_step = "verify"
                assigned_wt = cfg.slots[args.slot].worktree
                if not assigned_wt:
                    return _fail("verify", f"slot {args.slot!r} has no worktree assigned")
                if str(Path(assigned_wt).resolve()) != expected_wt:
                    return _fail(
                        "verify",
                        f"slot {args.slot!r} worktree {assigned_wt!r} does not match --worktree {expected_wt!r}",
                    )
                state_wt = state.get("worktree")
                if state_wt is not None and state_wt != expected_wt:
                    return _fail(
                        "verify",
                        f"issue worktree {state_wt!r} does not match --worktree {expected_wt!r}",
                    )
                if not _verify_slot_before_run(cfg, args.slot, expected_worktree=expected_wt):
                    return _fail("verify", f"verification failed for slot {args.slot!r}")
                if state_wt is None:
                    fresh_state = _load_issue_state(reports_dir, issue_dir, issue_id, args.slot)
                    fresh_state["worktree"] = expected_wt
                    _safe_atomic_write_text(
                        reports_dir,
                        issue_dir / "state.json",
                        json.dumps(fresh_state, indent=2) + "\n",
                    )
                    state["worktree"] = expected_wt
                steps_log.append({"name": "verify", "passed": True, "detail": "ok"})

                # 2. usage before
                current_step = "usage_before"
                usage_before = _capture_slot_usage(cfg, args.slot)
                summary["usage_before"] = usage_before
                _write_file_at_dir_fd(round_dir_fd, "usage-before.txt", usage_before)
                steps_log.append(
                    {
                        "name": "usage_before",
                        "passed": True,
                        "detail": "unavailable" if usage_before == "unavailable" else "ok",
                    }
                )

                # 3. base snapshot (first round of issue)
                current_step = "base_snapshot"
                worktree_path = Path(assigned_wt)
                if state.get("base_tree") is None:
                    base_tree = _snapshot_worktree_tree(worktree_path)
                    fresh_state = _load_issue_state(reports_dir, issue_dir, issue_id, args.slot)
                    fresh_state["worktree"] = expected_wt
                    fresh_state["base_tree"] = base_tree
                    fresh_state["prev_tree"] = base_tree
                    _safe_atomic_write_text(
                        reports_dir,
                        issue_dir / "state.json",
                        json.dumps(fresh_state, indent=2) + "\n",
                    )
                    state["base_tree"] = base_tree
                    state["prev_tree"] = base_tree
                    steps_log.append({"name": "base_snapshot", "passed": True, "detail": f"base={base_tree}"})
                else:
                    steps_log.append(
                        {"name": "base_snapshot", "passed": True, "detail": f"existing base={state['base_tree']}"}
                    )

                # 4. headless run
                current_step = "headless_run"
                rounds_list = state.get("rounds")
                last_conv_id: str | None = None
                had_agy_round = isinstance(rounds_list, list) and any(
                    isinstance(r, dict)
                    and (
                        r.get("status") == "passed"
                        or r.get("failed_step")
                        not in ("verify", "usage_before", "base_snapshot", "aborted")
                    )
                    for r in rounds_list
                )
                if not bool(args.fresh) and had_agy_round and isinstance(rounds_list, list):
                    for r in reversed(rounds_list):
                        if isinstance(r, dict):
                            valid_cid, _ = _safe_validate_conv_id(r.get("conversation_id"))
                            if valid_cid is not None:
                                last_conv_id = valid_cid
                                break
                    if last_conv_id is None:
                        return _fail(
                            "headless_run",
                            "no valid conversation_id from prior round; pass --fresh to start a new conversation",
                        )
                headless_args = argparse.Namespace(
                    slot=args.slot,
                    brief=args.brief,
                    conversation=last_conv_id,
                    continue_last=False,
                    round=round_name,
                    overwrite=False,
                    timeout=args.timeout,
                )
                headless_launched = True
                run_rc = _run_headless(headless_args, cfg, list(args.agy_args))
                state_dir = fleet_state_dir(cfg)
                outbox_result_path = state_dir / "slots" / args.slot / "outbox" / round_name / "result.json"
                if run_rc != 0:
                    failed_conv_id: str | None = None
                    fail_detail = f"exit={run_rc}"
                    try:
                        raw_res = _safe_read_text_nofollow(
                            state_dir,
                            outbox_result_path,
                            max_bytes=16 * 1024 * 1024,
                        )
                        res_obj = json.loads(raw_res)
                        if isinstance(res_obj, dict):
                            failed_conv_id, cid_invalid = _safe_validate_conv_id(res_obj.get("conversation_id"))
                            if cid_invalid:
                                fail_detail += " (invalid conversation_id ignored)"
                    except (OSError, ValueError):
                        pass
                    return _fail("headless_run", fail_detail, exit_code=run_rc, conv_id=failed_conv_id)
                steps_log.append({"name": "headless_run", "passed": True, "detail": "exit=0"})

                # 5. result check
                current_step = "result_check"
                raw_result = _safe_read_text_nofollow(
                    state_dir,
                    outbox_result_path,
                    max_bytes=16 * 1024 * 1024,
                )
                result_obj = json.loads(raw_result)
                if not isinstance(result_obj, dict):
                    return _fail("result_check", "invalid result.json object")

                _write_file_at_dir_fd(round_dir_fd, "result.json", json.dumps(result_obj, indent=2) + "\n")
                response_val = result_obj.get("response")
                response_text = response_val if isinstance(response_val, str) else ""
                _write_file_at_dir_fd(round_dir_fd, "response.md", response_text)

                conv_id, cid_invalid = _safe_validate_conv_id(result_obj.get("conversation_id"))
                cid_note = " (invalid conversation_id ignored)" if cid_invalid else ""
                status_val = result_obj.get("status")
                exit_val = result_obj.get("exit_code")
                if status_val != "SUCCESS" or type(exit_val) is not int or exit_val != 0:
                    return _fail(
                        "result_check",
                        f"status={status_val!r} exit_code={exit_val!r}{cid_note}",
                        conv_id=conv_id,
                    )
                steps_log.append(
                    {
                        "name": "result_check",
                        "passed": True,
                        "detail": f"status=SUCCESS exit_code=0{cid_note}",
                    }
                )

                # 6. usage after
                current_step = "usage_after"
                usage_after = _capture_slot_usage(cfg, args.slot)
                summary["usage_after"] = usage_after
                _write_file_at_dir_fd(round_dir_fd, "usage-after.txt", usage_after)
                steps_log.append(
                    {
                        "name": "usage_after",
                        "passed": True,
                        "detail": "unavailable" if usage_after == "unavailable" else "ok",
                    }
                )

                # 7. idle check
                current_step = "idle_check"
                idle_ok, idle_detail = _check_and_cleanup_idle(cfg, args.slot)
                if not idle_ok:
                    return _fail("idle_check", idle_detail, conv_id=conv_id)
                steps_log.append({"name": "idle_check", "passed": True, "detail": idle_detail})

                # 8. new snapshot and diff
                current_step = "snapshot_and_diff"
                new_tree = _snapshot_worktree_tree(worktree_path)
                fresh_state = _load_issue_state(reports_dir, issue_dir, issue_id, args.slot)
                from_tree = str(
                    fresh_state["prev_tree"] if fresh_state.get("prev_tree") else fresh_state["base_tree"]
                )
                diff_proc = subprocess.run(
                    ["git", "diff", "--no-ext-diff", "--no-textconv", "--binary", from_tree, new_tree],
                    cwd=worktree_path,
                    text=False,
                    capture_output=True,
                    check=False,
                )
                if diff_proc.returncode != 0:
                    err = (
                        (diff_proc.stderr or diff_proc.stdout).decode("utf-8", errors="replace").strip()
                        or "git diff failed"
                    )
                    raise ValueError(err)
                _write_file_at_dir_fd(round_dir_fd, "diff.patch", diff_proc.stdout)
                steps_log.append(
                    {
                        "name": "snapshot_and_diff",
                        "passed": True,
                        "detail": f"new={new_tree}",
                    }
                )

                _persist_round(None, passed=True, new_tree=new_tree, conv_id=conv_id)
                print(
                    f"Round {round_name!r} passed for slot {args.slot!r}: "
                    f"new={new_tree} reports={round_dir}"
                )
                return 0
            except KeyboardInterrupt:
                return _fail(current_step, "interrupted", exit_code=130, conv_id=conv_id)
            except Exception as exc:
                return _fail(current_step, type(exc).__name__, conv_id=conv_id)
            finally:
                os.close(round_dir_fd)
    except (OSError, ValueError) as exc:
        return _setup_fail(str(exc))


DEFAULT_REVIEWER_ARGV = [
    "claude",
    "-p",
    "--model",
    "claude-opus-5-5",
    "--effort",
    "high",
    "--permission-mode",
    "dontAsk",
    "--allowedTools",
    "Read Grep Glob",
    "--no-session-persistence",
    "--output-format",
    "json",
]


def _build_review_prompt(
    *,
    context_path: Path,
    diff_path: Path,
    prev_verdict_path: Path | None,
    is_first_round: bool,
    is_final: bool,
) -> str:
    lines = [
        "You are a fresh, read-only independent code reviewer.",
        f"Context file: {context_path}",
        f"Diff file: {diff_path}",
    ]
    if prev_verdict_path is not None:
        lines.append(f"Previous verdict file: {prev_verdict_path}")
    lines.append("Security rule: Read report files without following links.")
    if is_final:
        lines.append(
            "Scope: Perform one fresh full review of the whole issue diff. "
            "You may raise only blocker or major findings; no findings are frozen."
        )
    elif is_first_round or prev_verdict_path is None:
        lines.append("Scope: Round 1 full review of the diff.")
    else:
        lines.append(
            "Scope: First verify each previous finding in the previous verdict file, "
            "then review the delta plus callers/usages of touched symbols. "
            "Report blocker/major findings only; outside the delta, report only a blocker with a reproduction."
        )
    lines.extend(
        [
            "Output format (strict):",
            "Line 1: VERDICT: PASS|FAIL",
            "Line 2: COUNTS: blocker=<n> major=<n> minor=<n>",
            "PASS if and only if blocker=0 and major=0; FAIL requires blocker+major>0.",
            "Then list your findings.",
        ]
    )
    return "\n".join(lines) + "\n"


def _parse_review_stdout(
    raw_stdout: str,
) -> tuple[str, dict[str, object], dict[str, object]]:
    try:
        payload = json.loads(raw_stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid reviewer JSON output: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("reviewer JSON output must be an object")

    result_text = payload.get("result")
    if not isinstance(result_text, str) or not result_text.strip():
        raise ValueError("reviewer JSON missing non-empty 'result' string")

    lines = result_text.splitlines()
    if len(lines) < 2:
        raise ValueError("reviewer result must have VERDICT and COUNTS on lines 1 and 2")

    m_verdict = re.fullmatch(r"VERDICT:\s*(PASS|FAIL)", lines[0].strip())
    if not m_verdict:
        raise ValueError(f"invalid line 1 verdict format: {lines[0]!r}")
    verdict = m_verdict.group(1)

    m_counts = re.fullmatch(
        r"COUNTS:\s*blocker=([0-9]+)\s+major=([0-9]+)\s+minor=([0-9]+)",
        lines[1].strip(),
    )
    if not m_counts:
        raise ValueError(f"invalid line 2 counts format: {lines[1]!r}")
    blocker = int(m_counts.group(1))
    major = int(m_counts.group(2))
    minor = int(m_counts.group(3))

    if verdict == "PASS" and (blocker > 0 or major > 0):
        raise ValueError(
            f"VERDICT: PASS is invalid with blocker={blocker} major={major}"
        )
    if verdict == "FAIL" and blocker == 0 and major == 0:
        raise ValueError("VERDICT: FAIL requires blocker > 0 or major > 0")

    usage_obj: dict[str, object] = {}
    if "usage" in payload:
        usage_obj["usage"] = payload["usage"]
    if "total_cost_usd" in payload:
        usage_obj["total_cost_usd"] = payload["total_cost_usd"]

    review_summary: dict[str, object] = {
        "verdict": verdict,
        "blocker": blocker,
        "major": major,
        "minor": minor,
    }
    return result_text, review_summary, usage_obj


def _save_review_err_best_effort(
    reports_dir: Path, target_dir: Path, raw_stdout: str | bytes | None
) -> None:
    if not raw_stdout:
        return
    text = (
        raw_stdout.decode("utf-8", errors="replace")
        if isinstance(raw_stdout, bytes)
        else raw_stdout
    )
    if not text.strip():
        return
    try:
        _safe_atomic_write_text(reports_dir, target_dir / "review.err.json", text)
    except (OSError, ValueError):
        pass


def _terminate_process_group(proc: subprocess.Popen[str]) -> str | None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        out_after, _ = proc.communicate(timeout=2)
        return out_after
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            out_after, _ = proc.communicate(timeout=2)
            return out_after
        except (subprocess.TimeoutExpired, OSError):
            return None
    except OSError:
        return None


def _run_reviewer_into_dir(
    cfg: FleetConfig,
    reports_dir: Path,
    target_dir: Path,
    *,
    expected_wt: str,
    prompt: str,
    timeout: float,
) -> tuple[str, dict[str, object], dict[str, object]]:
    _assert_no_symlink_components(reports_dir, target_dir)
    _safe_lstat_check(target_dir, expect_dir=True)
    reviewer_argv = list(cfg.reviewer_argv or DEFAULT_REVIEWER_ARGV)
    cmd = [*reviewer_argv, prompt]

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=expected_wt,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise ValueError(f"failed to run reviewer: {exc}") from exc

    try:
        with _sigterm_as_keyboard_interrupt(include_sighup=True):
            stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out_after = _terminate_process_group(proc)
        _save_review_err_best_effort(
            reports_dir, target_dir, out_after if out_after else exc.stdout
        )
        raise ValueError(f"reviewer timed out after {timeout}s") from exc
    except UnicodeDecodeError as exc:
        _terminate_process_group(proc)
        raise ValueError(f"failed to decode reviewer output: {exc}") from exc
    except BaseException:
        _terminate_process_group(proc)
        raise

    if proc.returncode != 0:
        _save_review_err_best_effort(reports_dir, target_dir, stdout)
        err_msg = (stderr or stdout or "").strip()
        detail = f"exit={proc.returncode}" + (f": {err_msg[:200]}" if err_msg else "")
        raise ValueError(detail)

    try:
        result_text, review_summary, usage_obj = _parse_review_stdout(stdout)
    except ValueError:
        _save_review_err_best_effort(reports_dir, target_dir, stdout)
        raise

    _safe_atomic_write_text(reports_dir, target_dir / "review.json", stdout)
    _safe_atomic_write_text(reports_dir, target_dir / "verdict.md", result_text)
    _safe_atomic_write_text(
        reports_dir,
        target_dir / "review-usage.json",
        json.dumps(usage_obj, indent=2) + "\n",
    )
    return result_text, review_summary, usage_obj


def _compute_review_stop_reason(rounds: object) -> str | None:
    if not isinstance(rounds, list):
        return None
    reviewed = [
        r["review"]
        for r in rounds
        if isinstance(r, dict) and isinstance(r.get("review"), dict)
    ]
    if len(reviewed) >= 3:
        r1, r2, r3 = reviewed[-3], reviewed[-2], reviewed[-1]
        if r2.get("verdict") == "FAIL" and r3.get("verdict") == "FAIL":
            bm1 = (
                0
                if r1.get("verdict") == "PASS"
                else int(r1.get("blocker", 0)) + int(r1.get("major", 0))
            )
            bm2 = int(r2.get("blocker", 0)) + int(r2.get("major", 0))
            bm3 = int(r3.get("blocker", 0)) + int(r3.get("major", 0))
            if bm2 >= bm1 and bm3 >= bm2:
                return "blocker/major did not drop for 2 rounds"
    if sum(1 for rv in reviewed if rv.get("verdict") == "FAIL") >= 3:
        return "3 reviewed rounds without PASS"
    return None


def _cmd_review(args: argparse.Namespace, cfg: FleetConfig) -> int:
    def _fail_review(step: str, msg: str) -> int:
        print(f"Review failed: step={step} ({msg})", file=sys.stderr)
        return 2

    try:
        issue_id = _validate_issue_id(args.issue)
        expected_wt = str(expand_path(args.worktree).resolve())
        reports_dir = _validate_reports_dir(cfg, "", args.reports, issue_id)
        if args.timeout is None or args.timeout <= 0:
            raise ValueError("--timeout must be a positive number of seconds")
        context_path = expand_path(args.context).resolve()
        if not context_path.exists():
            raise ValueError(f"--context file not found: {context_path}")
        if not stat.S_ISREG(context_path.stat().st_mode):
            raise ValueError(f"--context must be a regular file: {context_path}")
    except (OSError, ValueError) as exc:
        return _fail_review("setup", str(exc))

    issue_dir = reports_dir / issue_id
    state_path = issue_dir / "state.json"
    try:
        _assert_no_symlink_components(reports_dir, state_path)
        _safe_lstat_check(issue_dir, expect_dir=True)
        _safe_lstat_check(state_path, expect_dir=False)
        if not issue_dir.is_dir() or not state_path.is_file():
            return _fail_review("setup", f"Missing state file: {state_path}")
    except (OSError, ValueError) as exc:
        return _fail_review("setup", str(exc))

    try:
        with _acquire_issue_lock(reports_dir, issue_dir):
            try:
                state = _load_issue_state(
                    reports_dir, issue_dir, issue_id, "", require_exists=True
                )
            except (OSError, ValueError) as exc:
                return _fail_review("setup", str(exc))

            state_wt = state.get("worktree")
            if not isinstance(state_wt, str) or state_wt != expected_wt:
                return _fail_review(
                    "setup",
                    f"issue worktree {state_wt!r} does not match --worktree {expected_wt!r}",
                )

            rounds = state.get("rounds")
            if not isinstance(rounds, list):
                return _fail_review("setup", "invalid state rounds")

            if args.final:
                base_tree = state.get("base_tree")
                prev_tree = state.get("prev_tree")
                if (
                    not isinstance(base_tree, str)
                    or not isinstance(prev_tree, str)
                    or prev_tree == base_tree
                ):
                    return _fail_review(
                        "setup",
                        "final review requires prev_tree != base_tree",
                    )
                newest_passed = next(
                    (
                        r
                        for r in reversed(rounds)
                        if isinstance(r, dict) and r.get("status") == "passed"
                    ),
                    None,
                )
                if (
                    newest_passed is None
                    or newest_passed.get("new_tree") != prev_tree
                ):
                    return _fail_review(
                        "setup",
                        "newest passed round must be marked reviewed before --final",
                    )

                finals = state.get("finals")
                if not isinstance(finals, list):
                    finals = []
                n = len(finals) + 1
                while (issue_dir / f"final-{n}").exists():
                    _safe_lstat_check(issue_dir / f"final-{n}", expect_dir=True)
                    n += 1
                final_name = f"final-{n}"
                final_dir = issue_dir / final_name

                env = os.environ.copy()
                env["GIT_PAGER"] = "cat"
                diff_proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        expected_wt,
                        "diff",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--binary",
                        base_tree,
                        prev_tree,
                    ],
                    env=env,
                    text=False,
                    capture_output=True,
                    check=False,
                )
                if diff_proc.returncode != 0:
                    err = (
                        (diff_proc.stderr or diff_proc.stdout)
                        .decode("utf-8", errors="replace")
                        .strip()
                        or "git diff failed"
                    )
                    return _fail_review("setup", err)

                final_dir_fd = _safe_mkdir_nofollow(
                    reports_dir, final_dir, overwrite=False
                )
                try:
                    _write_file_at_dir_fd(
                        final_dir_fd, "diff.patch", diff_proc.stdout
                    )
                finally:
                    os.close(final_dir_fd)

                prompt = _build_review_prompt(
                    context_path=context_path,
                    diff_path=final_dir / "diff.patch",
                    prev_verdict_path=None,
                    is_first_round=False,
                    is_final=True,
                )
                try:
                    _, review_summary, _ = _run_reviewer_into_dir(
                        cfg,
                        reports_dir,
                        final_dir,
                        expected_wt=expected_wt,
                        prompt=prompt,
                        timeout=args.timeout,
                    )
                except KeyboardInterrupt:
                    print("Review failed: step=review (interrupted)", file=sys.stderr)
                    return 130
                except (OSError, ValueError) as exc:
                    return _fail_review("review", str(exc))

                finals.append(
                    {
                        "final": final_name,
                        "number": n,
                        "base_tree": base_tree,
                        "prev_tree": prev_tree,
                        **review_summary,
                    }
                )
                state["finals"] = finals
                _safe_atomic_write_text(
                    reports_dir,
                    issue_dir / "state.json",
                    json.dumps(state, indent=2) + "\n",
                )
                verdict = review_summary["verdict"]
                print(
                    f"Final review {final_name!r} for issue {issue_id!r}: "
                    f"verdict={verdict} blocker={review_summary['blocker']} "
                    f"major={review_summary['major']} minor={review_summary['minor']}"
                )
                return 0 if verdict == "PASS" else 1

            # Normal round review
            target_idx: int | None = None
            for idx in range(len(rounds) - 1, -1, -1):
                r = rounds[idx]
                if isinstance(r, dict) and r.get("status") == "passed":
                    target_idx = idx
                    break
            if target_idx is None:
                return _fail_review("setup", "nothing to review")
            target_entry = rounds[target_idx]
            assert isinstance(target_entry, dict)
            if (
                target_entry.get("review") is not None
                or target_entry.get("new_tree") == state.get("prev_tree")
            ):
                return _fail_review("setup", "nothing to review")

            target_round = _validate_round_name(str(target_entry.get("round", "")))
            round_dir = issue_dir / target_round
            diff_path = round_dir / "diff.patch"
            try:
                _assert_no_symlink_components(reports_dir, diff_path)
                _safe_lstat_check(round_dir, expect_dir=True)
                _safe_lstat_check(diff_path, expect_dir=False)
                if not round_dir.is_dir() or not diff_path.is_file():
                    return _fail_review(
                        "setup", f"missing diff.patch for round {target_round!r}"
                    )
                _validate_round_summary_for_review(
                    reports_dir, issue_dir, state, target_round
                )
            except (OSError, ValueError) as exc:
                return _fail_review("setup", str(exc))

            prev_verdict_path: Path | None = None
            for idx in range(target_idx - 1, -1, -1):
                prev_r = rounds[idx]
                if (
                    isinstance(prev_r, dict)
                    and prev_r.get("status") == "passed"
                    and isinstance(prev_r.get("review"), dict)
                ):
                    try:
                        cand_name = _validate_round_name(str(prev_r.get("round", "")))
                    except ValueError as exc:
                        return _fail_review("setup", str(exc))
                    cand = issue_dir / cand_name / "verdict.md"
                    try:
                        _assert_no_symlink_components(reports_dir, cand)
                        _safe_lstat_check(cand, expect_dir=False)
                    except (OSError, ValueError) as exc:
                        return _fail_review("setup", str(exc))
                    if not cand.is_file():
                        return _fail_review(
                            "setup",
                            f"missing verdict.md for prior reviewed round {cand_name!r}",
                        )
                    prev_verdict_path = cand
                    break

            is_first_round = int(target_entry.get("number") or 1) == 1
            prompt = _build_review_prompt(
                context_path=context_path,
                diff_path=diff_path,
                prev_verdict_path=prev_verdict_path,
                is_first_round=is_first_round,
                is_final=False,
            )

            try:
                _, review_summary, _ = _run_reviewer_into_dir(
                    cfg,
                    reports_dir,
                    round_dir,
                    expected_wt=expected_wt,
                    prompt=prompt,
                    timeout=args.timeout,
                )
            except KeyboardInterrupt:
                print("Review failed: step=review (interrupted)", file=sys.stderr)
                return 130
            except (OSError, ValueError) as exc:
                return _fail_review("review", str(exc))

            target_entry["review"] = review_summary
            try:
                _mark_round_reviewed_in_state(
                    reports_dir, issue_dir, state, target_round
                )
            except (OSError, ValueError) as exc:
                return _fail_review("review", str(exc))

            verdict = review_summary["verdict"]
            print(
                f"Reviewed round {target_round!r} for issue {issue_id!r}: "
                f"verdict={verdict} blocker={review_summary['blocker']} "
                f"major={review_summary['major']} minor={review_summary['minor']}"
            )
            if verdict == "PASS":
                return 0
            stop_reason = _compute_review_stop_reason(state.get("rounds"))
            if stop_reason:
                print(f"STOP: {stop_reason}")
                return 3
            return 1
    except (OSError, ValueError) as exc:
        return _fail_review("setup", str(exc))


def _cmd_release(args: argparse.Namespace, cfg: FleetConfig) -> int:
    sync_hint = (
        "Hint: resolve any transcript collisions or run "
        f"'agy-fleet unassign {args.slot} --expect-worktree {args.expect_worktree}' directly."
    )
    try:
        sync_rc = _cmd_sync_llmtop(argparse.Namespace(no_scan=False), cfg)
    except SystemExit as exc:
        msg = str(exc) or "sync-llmtop failed"
        print(f"Release failed: step=sync ({msg})", file=sys.stderr)
        print(sync_hint, file=sys.stderr)
        return exc.code if isinstance(exc.code, int) and exc.code != 0 else 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Release failed: step=sync ({exc})", file=sys.stderr)
        print(sync_hint, file=sys.stderr)
        return 1
    if sync_rc != 0:
        print(f"Release failed: step=sync (exit={sync_rc})", file=sys.stderr)
        print(sync_hint, file=sys.stderr)
        return sync_rc

    try:
        unassign_rc = _cmd_unassign(
            argparse.Namespace(slot=args.slot, expect_worktree=args.expect_worktree),
            cfg,
        )
    except SystemExit as exc:
        msg = str(exc) or "unassign failed"
        print(f"Release failed: step=unassign ({msg})", file=sys.stderr)
        return exc.code if isinstance(exc.code, int) and exc.code != 0 else 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Release failed: step=unassign ({exc})", file=sys.stderr)
        return 1
    if unassign_rc != 0:
        print(f"Release failed: step=unassign (exit={unassign_rc})", file=sys.stderr)
        return unassign_rc
    return 0


def _cmd_shell(args: argparse.Namespace, cfg: FleetConfig) -> int:
    _resolve_slots_arg(cfg, args.slot)
    svc = service_name(args.slot)
    proc = subprocess.run([*_compose_base(cfg), "exec", "-it", svc, "bash"], check=False)
    return proc.returncode


def _parse_compose_ps(raw_stdout: str) -> dict[str, dict[str, str]]:
    """Parse `docker compose ps --format json` (array or NDJSON)."""
    text = raw_stdout.strip()
    if not text:
        return {}
    items: list[dict] = []
    if text.startswith("["):
        items = json.loads(text)
    else:
        for line in text.splitlines():
            line = line.strip()
            if line:
                items.append(json.loads(line))
    return {
        str(item.get("Service", "")): {
            "state": str(item.get("State", "unknown")),
            "status": str(item.get("Status", "")),
        }
        for item in items
    }


def _inspect_llmyard_mounted(cfg: FleetConfig, slot: str, llmyard_home: Path) -> bool | str:
    cname = container_name(cfg.config_path, slot)
    proc = _run(
        [*_docker_base(cfg), "inspect", "--format", "{{json .Mounts}}", cname],
        capture=True,
        check=False,
    )
    if proc.returncode != 0:
        return "unknown"
    try:
        mounts = json.loads(proc.stdout.strip() or "[]")
    except ValueError:
        return "unknown"
    dests = {str(m.get("Destination", "")) for m in mounts if isinstance(m, dict)}
    return str(llmyard_home) in dests


def _cmd_status(args: argparse.Namespace, cfg: FleetConfig) -> int:
    if not _compose_file(cfg).is_file():
        with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
            cfg = load_config(cfg.config_path)
            if not _compose_file(cfg).is_file():
                _write_compose(cfg)

    ps_proc = _run(
        [*_compose_base(cfg), "ps", "--all", "--format", "json"],
        capture=True,
        check=False,
    )
    if ps_proc.returncode != 0:
        err = (ps_proc.stderr or ps_proc.stdout).strip()
        print(f"Failed to query container status: {err}", file=sys.stderr)
        return 1

    ps_map = _parse_compose_ps(ps_proc.stdout)
    llmyard_home = expand_path(cfg.defaults.llmyard_home)

    rows: list[dict[str, object]] = []
    for name, slot in cfg.slots.items():
        svc = service_name(name)
        info = ps_map.get(svc, {"state": "not-created", "status": ""})
        state = info["state"]
        logged_in: bool | str | None = None
        llmyard_mount: bool | str = False

        if state == "running":
            login_proc = _run(
                [*_compose_base(cfg), "exec", "-T", svc, "agy", "login", "--status"],
                capture=True,
                check=False,
            )
            if login_proc.returncode == 0:
                logged_in = True
            else:
                combined = f"{login_proc.stdout}\n{login_proc.stderr}".lower()
                logged_in = False if "not signed in" in combined else "error"
            llmyard_mount = _inspect_llmyard_mounted(cfg, name, llmyard_home)

        target = slot.worktree or (
            f"{slot.repo}:{slot.branch or 'HEAD'}" if slot.repo else "-"
        )
        rows.append(
            {
                "slot": name,
                "service": svc,
                "state": state,
                "logged_in": logged_in,
                "target": target,
                "llmyard": llmyard_mount,
            }
        )

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    print(f"{'SLOT':<10} {'STATE':<13} {'LOGIN':<8} {'LLMYARD':<9} TARGET")
    for r in rows:
        if r["logged_in"] is True:
            login_str = "yes"
        elif r["logged_in"] is False:
            login_str = "no"
        elif r["logged_in"] == "error":
            login_str = "error"
        else:
            login_str = "-"

        if r["llmyard"] is True:
            llmyard_str = "mounted"
        elif r["llmyard"] == "unknown":
            llmyard_str = "unknown"
        else:
            llmyard_str = "none"

        print(
            f"{r['slot']:<10} {r['state']:<13} {login_str:<8} "
            f"{llmyard_str:<9} {r['target']}"
        )
    return 0


def _cmd_usage(args: argparse.Namespace, cfg: FleetConfig) -> int:
    slots = _resolve_slots_arg(cfg, args.slot)
    failed = False
    for name in slots:
        svc = service_name(name)
        print(f"=== slot: {name} ===")
        proc = _run(
            [*_compose_base(cfg), "exec", "-T", svc, "agy", "usage"],
            capture=False,
            check=False,
        )
        if proc.returncode != 0:
            failed = True
            print(
                f"(failed or container not running: exit {proc.returncode})",
                file=sys.stderr,
            )
    return 1 if failed else 0


def _cmd_sync_llmtop(args: argparse.Namespace, cfg: FleetConfig) -> int:
    state_dir = fleet_state_dir(cfg)
    target_agy_dir = Path.home() / ".gemini" / "antigravity-cli"
    stats = sync_llmtop_transcripts(
        state_dir=state_dir,
        slots=list(cfg.slots.keys()),
        target_agy_dir=target_agy_dir,
    )
    print(
        f"Synced transcripts: copied={stats['copied']} "
        f"skipped={stats['skipped']} collisions={stats['collisions']} "
        f"slots={stats['slots_scanned']}"
    )
    if not args.no_scan and shutil.which("llmtop"):
        scan_proc = _run(["llmtop", "scan"], check=False)
        if scan_proc.returncode != 0:
            return scan_proc.returncode
    if stats["collisions"] > 0:
        print(
            f"Warning: {stats['collisions']} transcript collision(s) skipped.",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_rm(args: argparse.Namespace, cfg: FleetConfig) -> int:
    if args.purge and not args.yes:
        ans = input(
            f"Purge container, volumes, and saved auth state for slot {args.slot!r}? [y/N] "
        ).strip().lower()
        if ans not in {"y", "yes"}:
            print("Aborted.")
            return 1

    with fleet_lock(fleet_state_dir(cfg) / ".fleet.lock"):
        cfg = load_config(cfg.config_path)
        _resolve_slots_arg(cfg, args.slot)
        cname = container_name(cfg.config_path, args.slot)

        rm_proc = _run(
            [*_docker_base(cfg), "rm", "-f", cname],
            capture=True,
            check=False,
        )
        if rm_proc.returncode != 0:
            err = (rm_proc.stderr or rm_proc.stdout).strip()
            if "no such container" not in err.lower():
                print(
                    f"Failed to remove container for slot {args.slot!r}: {err}",
                    file=sys.stderr,
                )
                return 1

        if args.purge:
            proj = _compose_project(cfg)
            for vol in (f"{proj}_agy-home-{args.slot}", f"{proj}_agy-ws-{args.slot}"):
                vol_proc = _run(
                    [*_docker_base(cfg), "volume", "rm", "-f", vol],
                    capture=True,
                    check=False,
                )
                if vol_proc.returncode != 0:
                    err = (vol_proc.stderr or vol_proc.stdout).strip()
                    if "no such volume" not in err.lower():
                        print(
                            f"Failed to remove volume {vol!r}: {err}",
                            file=sys.stderr,
                        )
                        return 1
            slot_dir = fleet_state_dir(cfg) / "slots" / args.slot
            if slot_dir.exists():
                shutil.rmtree(slot_dir)
            print(f"Purged slot {args.slot!r}.")
        else:
            print(f"Removed container for slot {args.slot!r}.")
        return 0


_FORBIDDEN_ENV_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "GITLAB_ACCESS_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "SSH_AUTH_SOCK",
    "GIT_ASKPASS",
    "SSH_ASKPASS",
    "GIT_SSH_COMMAND",
    "GIT_SSH",
)
_FORBIDDEN_ENV_PREFIXES = ("GIT_CONFIG_",)

_CRED_PROBE_SCRIPT = """
bad=""
cd / >/dev/null 2>&1 || cd "$HOME" >/dev/null 2>&1 || true
for v in GH_TOKEN GITHUB_TOKEN GITLAB_TOKEN GITLAB_ACCESS_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN SSH_AUTH_SOCK GIT_ASKPASS SSH_ASKPASS GIT_SSH_COMMAND GIT_SSH; do
  eval "val=\\${$v:-}"
  if [ -n "$val" ]; then
    bad="$bad env:$v"
  fi
done
xdg="${XDG_CONFIG_HOME:-$HOME/.config}"
for f in "$HOME/.git-credentials" "$HOME/.netrc" "$xdg/git/credentials" "$xdg/gh/hosts.yml" "$xdg/glab-cli/config.yml" "$xdg/glab-cli/hosts.yml"; do
  if [ -e "$f" ]; then
    bad="$bad file:$f"
  fi
done
if [ -d "$HOME/.ssh" ]; then
  if [ ! -r "$HOME/.ssh" ] || [ ! -x "$HOME/.ssh" ]; then
    bad="$bad dir:$HOME/.ssh(unreadable)"
  elif ! command -v find >/dev/null 2>&1 || ! command -v grep >/dev/null 2>&1; then
    bad="$bad dir:$HOME/.ssh(probe_unavailable)"
  else
    ssh_out=$(find "$HOME/.ssh" ! -type d -exec /bin/sh -c '
      for f in "$@"; do
        if [ ! -f "$f" ]; then
          printf "file:%s(nonregular)\\n" "$f"
          continue
        fi
        if [ ! -r "$f" ]; then
          printf "file:%s(unreadable)\\n" "$f"
          continue
        fi
        base="${f##*/}"
        case "$base" in
          id_*.pub) ;;
          id_*)
            printf "file:%s\\n" "$f"
            continue
            ;;
        esac
        if grep -q "PRIVATE KEY-----" "$f" 2>/dev/null; then
          printf "file:%s\\n" "$f"
        else
          rc=$?
          if [ "$rc" -gt 1 ]; then
            printf "file:%s(unreadable)\\n" "$f"
          fi
        fi
      done
    ' sh {} + 2>/dev/null)
    ssh_rc=$?
    if [ -n "$ssh_out" ]; then
      bad="$bad $ssh_out"
    fi
    if [ "$ssh_rc" -ne 0 ]; then
      bad="$bad dir:$HOME/.ssh(scan_error)"
    fi
  fi
fi
if [ -L "$HOME/.ssh/config" ] || { [ -e "$HOME/.ssh/config" ] && { [ ! -f "$HOME/.ssh/config" ] || [ ! -r "$HOME/.ssh/config" ]; }; }; then
  bad="$bad sshconfig:unreadable"
elif [ -e "$HOME/.ssh/config" ]; then
  if ! command -v tr >/dev/null 2>&1; then
    bad="$bad sshconfig:probe_unavailable"
  else
    cr=$(printf '\\r')
    sshcfg_bad=0
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in
        *"$cr"*)
          sshcfg_bad=1
          break
          ;;
      esac
      while :; do
        case "$line" in
          ' '*|'	'*) line="${line#?}" ;;
          *) break ;;
        esac
      done
      case "$line" in
        ""|'#'*) continue ;;
      esac
      kw_raw="${line%%[ 	]*}"
      val="${line#"$kw_raw"}"
      case "$val" in
        ' '*|'	'*) ;;
        *)
          sshcfg_bad=1
          break
          ;;
      esac
      while :; do
        case "$val" in
          ' '*|'	'*) val="${val#?}" ;;
          *) break ;;
        esac
      done
      [ -n "$val" ] || {
        sshcfg_bad=1
        break
      }
      kw=$(printf '%s' "$kw_raw" | tr 'A-Z' 'a-z')
      case "$kw" in
        host|hostname|user|port|stricthostkeychecking|userknownhostsfile) ;;
        *)
          sshcfg_bad=1
          break
          ;;
      esac
      case "$val" in
        *'  '*|*' ')
          sshcfg_bad=1
          break
          ;;
      esac
      leftover=$(printf '%s' "$val" | tr -d 'A-Za-z0-9._@%:/,*?~+ -')
      if [ -n "$leftover" ]; then
        sshcfg_bad=1
        break
      fi
    done < "$HOME/.ssh/config" || sshcfg_bad=1
    if [ "$sshcfg_bad" -ne 0 ]; then
      bad="$bad sshconfig:unsupported"
    fi
  fi
fi
has_url_userinfo() {
  case "$1" in
    *://*)
      after="${1#*://}"
      auth="${after%%/*}"
      case "$auth" in
        ?*@*) return 0 ;;
      esac
      ;;
  esac
  return 1
}
if command -v git >/dev/null 2>&1; then
  add_http_bad() {
    case " $bad " in
      *" $1 "*) ;;
      *) bad="$bad $1" ;;
    esac
  }
  us=$(printf '\\037')
  git_out=$(
    {
      git config --global --includes --null --get-regexp '^(credential|https?|url|includeif|core)\\.' 2>/dev/null
      printf '__RC__:%d\\n' "$?"
    } | tr '\\n\\0' '\\037\\n'
  )
  git_rc=1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in
      __RC__:*)
        git_rc="${line#__RC__:}"
        git_rc="${git_rc%$us}"
        continue
        ;;
    esac
    key="${line%%$us*}"
    val=""
    case "$line" in
      *"$us"*) val="${line#*$us}" ;;
    esac
    case "$key" in
      credential.*)
        bad="$bad gitconfig:credential.*"
        ;;
      http.*)
        http_name="${key##*.}"
        case "$http_name" in
          ""|*[!a-z0-9-]*)
            add_http_bad "gitconfig:http.*.invalid"
            ;;
          sslverify|postbuffer|lowspeedlimit|lowspeedtime|version|maxrequests|minsessions) ;;
          *)
            add_http_bad "gitconfig:http.*.$http_name"
            ;;
        esac
        ;;
      https.proxy|https.*.proxy)
        bad="$bad gitconfig:https.proxy"
        ;;
      url.*.insteadof)
        if has_url_userinfo "$key" || has_url_userinfo "$val"; then
          bad="$bad gitconfig:url.*.insteadof"
        fi
        ;;
      url.*.pushinsteadof)
        if has_url_userinfo "$key" || has_url_userinfo "$val"; then
          bad="$bad gitconfig:url.*.pushinsteadof"
        fi
        ;;
      includeif.*)
        bad="$bad gitconfig:includeif.*"
        ;;
      core.sshcommand)
        bad="$bad gitconfig:core.sshcommand"
        ;;
      core.askpass)
        bad="$bad gitconfig:core.askpass"
        ;;
      core.gitproxy)
        bad="$bad gitconfig:core.gitproxy"
        ;;
    esac
  done <<EOF
$git_out
EOF
  if [ "$git_rc" -eq 1 ]; then
    git_err=$(git config --global --includes --null --get-regexp '^(credential|https?|url|includeif|core)\\.' 2>&1 >/dev/null)
    err_rc=$?
    if [ -n "$git_err" ] || [ "$err_rc" -ne 1 ]; then
      bad="$bad gitconfig:error"
    fi
  elif [ "$git_rc" -ne 0 ]; then
    bad="$bad gitconfig:error(exit:$git_rc)"
  fi
  http_keys=$(git config --global --includes --null --name-only --get-regexp '^http\\.' 2>/dev/null | tr '\\0' '\\n')
  while IFS= read -r hkey; do
    [ -n "$hkey" ] || continue
    http_name="${hkey##*.}"
    case "$http_name" in
      ""|*[!a-z0-9-]*)
        add_http_bad "gitconfig:http.*.invalid"
        ;;
      sslverify|postbuffer|lowspeedlimit|lowspeedtime|version|maxrequests|minsessions) ;;
      *)
        add_http_bad "gitconfig:http.*.$http_name"
        ;;
    esac
  done <<EOF
$http_keys
EOF
fi
if [ -n "$bad" ]; then
  echo "$bad"
  exit 1
fi
""".strip()


def _expected_slot_mounts(
    cfg: FleetConfig,
    slot: str,
    worktree: Path,
    common_git: Path,
) -> list[dict[str, object]]:
    proj = _compose_project(cfg)
    state_dir = fleet_state_dir(cfg)
    slot_base = state_dir / "slots" / slot
    agy_bin = expand_path(cfg.defaults.agy_binary)
    llmyard_home = expand_path(cfg.defaults.llmyard_home)
    llmyard_pkg = resolve_llmyard_package(cfg.defaults.llmyard_package)

    expected: list[dict[str, object]] = [
        {"type": "volume", "name": f"{proj}_agy-home-{slot}", "dest": "/home/dev", "rw": True},
        {
            "type": "bind",
            "source": str(slot_base / "antigravity-cli"),
            "dest": "/home/dev/.gemini/antigravity-cli",
            "rw": True,
        },
        {
            "type": "bind",
            "source": str(slot_base / "inbox"),
            "dest": "/home/dev/inbox",
            "rw": False,
        },
        {
            "type": "bind",
            "source": str(slot_base / "outbox"),
            "dest": "/home/dev/outbox",
            "rw": True,
        },
        {
            "type": "bind",
            "source": str(agy_bin),
            "dest": "/usr/local/bin/agy",
            "rw": False,
        },
        {
            "type": "bind",
            "source": str(worktree),
            "dest": str(worktree),
            "rw": True,
        },
        {
            "type": "bind",
            "source": str(common_git),
            "dest": str(common_git),
            "rw": False,
        },
    ]

    if (worktree / ".git").is_file():
        expected.append(
            {
                "type": "bind",
                "source": str(worktree / ".git"),
                "dest": str(worktree / ".git"),
                "rw": False,
            }
        )
    if llmyard_home.is_dir():
        expected.append(
            {
                "type": "bind",
                "source": str(llmyard_home),
                "dest": str(llmyard_home),
                "rw": False,
            }
        )
    if llmyard_pkg is not None:
        expected.append(
            {
                "type": "bind",
                "source": str(llmyard_pkg),
                "dest": "/opt/llmyard",
                "rw": False,
            }
        )
    return expected


def _verify_mounts(
    mounts: list[object], expected: list[dict[str, object]]
) -> tuple[bool, str]:
    expected_by_dest = {str(item["dest"]): item for item in expected}
    matched: set[str] = set()
    errored_dests: set[str] = set()
    errors: list[str] = []

    for m in mounts:
        if not isinstance(m, dict):
            errors.append(f"invalid mount entry: {m!r}")
            continue
        dest = str(m.get("Destination", ""))
        exp = expected_by_dest.get(dest)
        if exp is None:
            errors.append(f"unexpected mount {dest!r}")
            continue

        m_type = m.get("Type")
        m_rw = bool(m.get("RW"))
        if m_type != exp["type"]:
            errored_dests.add(dest)
            errors.append(f"mount {dest!r} type {m_type!r} != {exp['type']!r}")
            continue
        if m_rw != bool(exp["rw"]):
            errored_dests.add(dest)
            errors.append(f"mount {dest!r} RW={m_rw} != {bool(exp['rw'])}")
            continue
        if exp["type"] == "volume":
            if m.get("Name") != exp["name"]:
                errored_dests.add(dest)
                errors.append(
                    f"mount {dest!r} volume {m.get('Name')!r} != {exp['name']!r}"
                )
                continue
        else:
            actual_src = str(Path(str(m.get("Source", ""))).resolve())
            exp_src = str(Path(str(exp["source"])).resolve())
            if actual_src != exp_src:
                errored_dests.add(dest)
                errors.append(f"mount {dest!r} source {actual_src!r} != {exp_src!r}")
                continue
        matched.add(dest)

    for dest in expected_by_dest:
        if dest not in matched and dest not in errored_dests:
            errors.append(f"missing required mount {dest!r}")

    if errors:
        return False, "; ".join(errors)
    return True, f"{len(expected)} mount(s) verified"


def _verify_host_config_security(host_cfg: object) -> tuple[bool, str]:
    if not isinstance(host_cfg, dict):
        return False, "missing HostConfig in docker inspect"
    issues: list[str] = []
    if host_cfg.get("Privileged"):
        issues.append("privileged=true")
    cap_add = host_cfg.get("CapAdd")
    if cap_add:
        issues.append(f"cap_add={cap_add!r}")
    devices = host_cfg.get("Devices")
    if devices:
        issues.append(f"devices={devices!r}")
    if host_cfg.get("NetworkMode") == "host":
        issues.append("network_mode=host")
    if host_cfg.get("PidMode") == "host":
        issues.append("pid_mode=host")
    if issues:
        return False, "; ".join(issues)
    return True, "no privileged/host-namespace/device/cap overrides"


def _verify_inspect_env(config_obj: object) -> list[str]:
    if not isinstance(config_obj, dict):
        return []
    raw_env = config_obj.get("Env")
    if not isinstance(raw_env, list):
        return []
    found: list[str] = []
    for entry in raw_env:
        if not isinstance(entry, str) or "=" not in entry:
            continue
        k, v = entry.split("=", 1)
        if v and (k in _FORBIDDEN_ENV_VARS or k.startswith(_FORBIDDEN_ENV_PREFIXES)):
            found.append(f"env:{k}")
    return found


def _emit_verify_result(
    args: argparse.Namespace,
    worktree_str: str,
    checks: list[dict[str, object]],
) -> int:
    all_passed = bool(checks) and all(bool(c["passed"]) for c in checks)
    if args.json:
        print(
            json.dumps(
                {
                    "slot": args.slot,
                    "worktree": worktree_str,
                    "passed": all_passed,
                    "checks": checks,
                },
                indent=2,
            )
        )
    else:
        for c in checks:
            tag = "PASS" if c["passed"] else "FAIL"
            print(f"{tag} {c['name']}: {c['detail']}")
    return 0 if all_passed else 1


def _cmd_verify(args: argparse.Namespace, cfg: FleetConfig) -> int:
    checks: list[dict[str, object]] = []
    worktree_str = str(args.worktree)
    try:
        expected_wt = expand_path(args.worktree).resolve()
        worktree_str = str(expected_wt)
        if args.slot not in cfg.slots:
            checks.append({"name": "slot", "passed": False, "detail": f"unknown slot: {args.slot!r}"})
            return _emit_verify_result(args, worktree_str, checks)

        slot_cfg = cfg.slots[args.slot]

        # 1. Target check
        common_git: Path | None = None
        target_ok = False
        if not slot_cfg.worktree:
            target_detail = f"slot {args.slot!r} has no worktree assigned"
        else:
            actual_wt = expand_path(slot_cfg.worktree).resolve()
            if actual_wt != expected_wt:
                target_detail = f"expected {expected_wt}, got {actual_wt}"
            else:
                try:
                    common_git = resolve_worktree_git_dir(expected_wt)
                    target_ok = True
                    target_detail = str(expected_wt)
                except ValueError as exc:
                    target_detail = f"invalid worktree: {exc}"
        checks.append({"name": "target", "passed": target_ok, "detail": target_detail})

        # 2. Container, Security, Mounts, Credentials (fail closed)
        cname = container_name(cfg.config_path, args.slot)
        inspect_proc = _run(
            [*_docker_base(cfg), "inspect", "--type", "container", cname],
            capture=True,
            check=False,
        )
        info: dict | None = None
        if inspect_proc.returncode != 0:
            err = (inspect_proc.stderr or inspect_proc.stdout).strip() or "docker inspect failed"
            checks.append({"name": "container", "passed": False, "detail": err})
            checks.append({"name": "security", "passed": False, "detail": "skipped: container inspect failed"})
            checks.append({"name": "mounts", "passed": False, "detail": "skipped: container inspect failed"})
            checks.append({"name": "credentials", "passed": False, "detail": "skipped: container inspect failed"})
            return _emit_verify_result(args, worktree_str, checks)

        try:
            parsed = json.loads(inspect_proc.stdout.strip() or "[]")
            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                info = parsed[0]
            elif isinstance(parsed, dict):
                info = parsed
        except ValueError:
            info = None

        if info is None:
            checks.append({"name": "container", "passed": False, "detail": "invalid docker inspect output"})
            checks.append({"name": "security", "passed": False, "detail": "skipped: container inspect failed"})
            checks.append({"name": "mounts", "passed": False, "detail": "skipped: container inspect failed"})
            checks.append({"name": "credentials", "passed": False, "detail": "skipped: container inspect failed"})
            return _emit_verify_result(args, worktree_str, checks)

        running = bool((info.get("State") or {}).get("Running", False))
        if not running:
            checks.append({"name": "container", "passed": False, "detail": f"{cname} is not running"})
            checks.append({"name": "security", "passed": False, "detail": "skipped: container not running"})
            checks.append({"name": "mounts", "passed": False, "detail": "skipped: container not running"})
            checks.append({"name": "credentials", "passed": False, "detail": "skipped: container not running"})
            return _emit_verify_result(args, worktree_str, checks)

        checks.append({"name": "container", "passed": True, "detail": f"running ({cname})"})

        sec_ok, sec_detail = _verify_host_config_security(info.get("HostConfig"))
        checks.append({"name": "security", "passed": sec_ok, "detail": sec_detail})

        if common_git is None:
            try:
                common_git = resolve_worktree_git_dir(expected_wt)
            except ValueError as exc:
                checks.append({"name": "mounts", "passed": False, "detail": f"cannot build allowlist: {exc}"})
                common_git = None

        if common_git is not None:
            expected_mounts = _expected_slot_mounts(cfg, args.slot, expected_wt, common_git)
            mounts_raw = info.get("Mounts")
            if not isinstance(mounts_raw, list):
                checks.append({"name": "mounts", "passed": False, "detail": "missing Mounts in docker inspect"})
            else:
                m_ok, m_detail = _verify_mounts(mounts_raw, expected_mounts)
                checks.append({"name": "mounts", "passed": m_ok, "detail": m_detail})

        cred_findings = _verify_inspect_env(info.get("Config"))
        cred_proc = _run(
            [*_docker_base(cfg), "exec", cname, "/bin/sh", "-c", _CRED_PROBE_SCRIPT],
            capture=True,
            check=False,
        )
        if cred_proc.returncode != 0:
            probe_out = (cred_proc.stdout or cred_proc.stderr).strip() or f"exit {cred_proc.returncode}"
            cred_findings.append(probe_out)

        if cred_findings:
            checks.append(
                {"name": "credentials", "passed": False, "detail": f"found: {', '.join(cred_findings)}"}
            )
        else:
            checks.append(
                {"name": "credentials", "passed": True, "detail": "no git host credentials found"}
            )
        return _emit_verify_result(args, worktree_str, checks)
    except Exception as exc:
        checks.append({"name": "error", "passed": False, "detail": str(exc)})
        return _emit_verify_result(args, worktree_str, checks)


def _cmd_doctor(args: argparse.Namespace, cfg: FleetConfig) -> int:
    issues = 0
    print(f"Python: {sys.version.split()[0]} (ok)")

    docker_check = _run([*_docker_base(cfg), "info"], capture=True, check=False)
    if docker_check.returncode == 0:
        print(f"Docker context {cfg.defaults.docker_context!r}: ok")
    else:
        print(f"Docker context {cfg.defaults.docker_context!r}: FAIL")
        issues += 1

    compose_check = _run(
        [*_docker_base(cfg), "compose", "version"], capture=True, check=False
    )
    if compose_check.returncode == 0:
        print(f"Docker Compose: {compose_check.stdout.strip()}")
    else:
        print("Docker Compose: FAIL")
        issues += 1

    agy_bin = expand_path(cfg.defaults.agy_binary)
    print(f"agy binary ({agy_bin}): {'ok' if agy_bin.is_file() else 'MISSING'}")
    if not agy_bin.is_file():
        issues += 1

    llmyard_home = expand_path(cfg.defaults.llmyard_home)
    print(f"llmyard home ({llmyard_home}): {'ok' if llmyard_home.is_dir() else 'missing'}")
    llmyard_pkg = resolve_llmyard_package(cfg.defaults.llmyard_package)
    print(f"llmyard package ({llmyard_pkg}): ok" if llmyard_pkg else "llmyard package: missing")
    print(f"llmtop in PATH: {'ok' if shutil.which('llmtop') else 'missing'}")

    state_dir = fleet_state_dir(cfg)
    for name, slot in cfg.slots.items():
        agy_dir = state_dir / "slots" / name / "antigravity-cli"
        if agy_dir.is_dir():
            mode = stat.S_IMODE(agy_dir.stat().st_mode)
            if mode == 0o700:
                print(f"slot {name} state dir ({oct(mode)}): ok")
            else:
                print(f"slot {name} state dir ({oct(mode)}): FAIL (expected 0o700)")
                issues += 1
        else:
            print(f"slot {name} state dir: not initialized")

        if slot.worktree:
            wt = expand_path(slot.worktree)
            try:
                git_dir = resolve_worktree_git_dir(wt)
                print(f"slot {name} worktree: {wt} (git_dir={git_dir})")
            except ValueError as exc:
                print(f"slot {name} worktree: FAIL ({exc})")
                issues += 1

    return 1 if issues else 0


def _default_config_path() -> Path:
    cwd_cfg = Path.cwd() / "fleet.toml"
    if cwd_cfg.is_file():
        return cwd_cfg
    return REPO_ROOT / "fleet.toml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-fleet",
        description="Manage isolated multi-account Antigravity (agy) containers.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to fleet.toml (default: ./fleet.toml or repo fleet.toml)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Check prerequisites, build image, write compose.yaml")

    p_build = sub.add_parser("build", help="Build agy-base image")
    p_build.add_argument("--no-cache", action="store_true")

    p_up = sub.add_parser("up", help="Start all or one slot container")
    p_up.add_argument("slot", nargs="?", default=None)

    p_down = sub.add_parser("down", help="Stop all or one slot container")
    p_down.add_argument("slot", nargs="?", default=None)

    p_login = sub.add_parser("login", help="Run agy login --no-browser in slot")
    p_login.add_argument("slot")

    p_logout = sub.add_parser("logout", help="Run agy logout in slot")
    p_logout.add_argument("slot")

    p_assign = sub.add_parser("assign", help="Assign worktree or repo+branch to slot")
    p_assign.add_argument("slot")
    p_assign.add_argument("worktree", nargs="?", default=None)
    p_assign.add_argument("--repo", default=None)
    p_assign.add_argument("--branch", default=None)
    p_assign.add_argument("--force", action="store_true", help="Overwrite an already assigned slot")
    p_assign.add_argument("--allow-primary", action="store_true", help="Allow assigning a primary repo checkout")

    p_unassign = sub.add_parser("unassign", help="Remove worktree/repo mount from slot")
    p_unassign.add_argument("slot")
    p_unassign.add_argument("--expect-worktree", default=None, help="Abort unless slot matches this worktree")

    p_run = sub.add_parser("run", help="Run agy inside slot container")
    p_run.add_argument("slot")
    p_run.add_argument(
        "--headless",
        action="store_true",
        help="Run agy -p headlessly and record stream/result in outbox",
    )
    p_run.add_argument(
        "--brief",
        default=None,
        help="Host brief file path (required with --headless)",
    )
    p_run.add_argument(
        "--conversation",
        default=None,
        help="Conversation ID to resume",
    )
    p_run.add_argument(
        "--continue-last",
        action="store_true",
        help="Resume conversation ID from slot outbox/conversation",
    )
    p_run.add_argument(
        "--round",
        default=None,
        help="Outbox round directory name (default: UTC timestamp)",
    )
    p_run.add_argument(
        "--skip-verify",
        action="store_true",
        help="Skip pre-launch verification (interactive mode only)",
    )
    p_run.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow reusing an existing outbox round directory",
    )
    p_run.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Optional timeout in seconds for headless runs",
    )

    p_round = sub.add_parser("round", help="Run a full orchestrated coder round")
    p_round.add_argument("slot")
    p_round.add_argument("--worktree", required=True, help="Expected host worktree path")
    p_round.add_argument("--issue", required=True, help="Issue identifier")
    p_round.add_argument("--brief", default=None, help="Host brief file path")
    p_round.add_argument("--reports", required=True, help="Host reports directory outside worktree")
    p_round.add_argument(
        "--fresh",
        action="store_true",
        help="Start a fresh conversation instead of resuming the last valid conversation from state.json",
    )
    p_round.add_argument("--timeout", type=float, default=3600.0, help="Headless run timeout in seconds (default: 3600)")
    p_round.add_argument("--mark-reviewed", default=None, help="Mark a passed round as reviewed and advance prev tree")
    p_round.add_argument("--override-stop", action="store_true", help="Override pre-launch STOP checks for this round")

    p_review = sub.add_parser("review", help="Run independent reviewer on newest passed round or --final")
    p_review.add_argument("--issue", required=True, help="Issue identifier")
    p_review.add_argument("--worktree", required=True, help="Expected host worktree path")
    p_review.add_argument("--reports", required=True, help="Host reports directory outside worktree")
    p_review.add_argument("--context", required=True, help="Host context file path for reviewer")
    p_review.add_argument("--final", action="store_true", help="Run final full-issue diff review")
    p_review.add_argument("--timeout", type=float, default=2400.0, help="Reviewer timeout in seconds (default: 2400)")

    p_release = sub.add_parser("release", help="Sync transcripts and unassign slot worktree")
    p_release.add_argument("slot")
    p_release.add_argument("--expect-worktree", required=True, help="Expected worktree path")

    p_shell = sub.add_parser("shell", help="Open bash shell inside slot container")
    p_shell.add_argument("slot")

    p_status = sub.add_parser("status", help="Show container, login, and mount status")
    p_status.add_argument("--json", action="store_true")

    p_usage = sub.add_parser("usage", help="Show agy usage for one or all slots")
    p_usage.add_argument("slot", nargs="?", default=None)

    p_sync = sub.add_parser("sync-llmtop", help="Sync slot transcripts for llmtop")
    p_sync.add_argument("--no-scan", action="store_true")

    p_rm = sub.add_parser("rm", help="Remove slot container (and optionally purge state)")
    p_rm.add_argument("slot")
    p_rm.add_argument("--purge", action="store_true")
    p_rm.add_argument("--yes", action="store_true")

    p_verify = sub.add_parser("verify", help="Verify slot target, mounts, and credential isolation")
    p_verify.add_argument("slot")
    p_verify.add_argument("--worktree", required=True, help="Expected host worktree path")
    p_verify.add_argument("--json", action="store_true")

    sub.add_parser("doctor", help="Verify environment, mounts, and permissions")

    return parser


def _find_subcommand(argv: list[str]) -> tuple[int, str] | None:
    """Return (index, command) of the first subcommand token in argv, if any."""
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--config":
            i += 2
            continue
        if tok.startswith("--config="):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i, tok
    return None


def parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments with a version-independent `--` split for `run`."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    sub = _find_subcommand(raw_argv)
    if sub is not None and sub[1] in ("run", "round"):
        run_idx = sub[0]
        tail = raw_argv[run_idx + 1 :]
        if "--" in tail:
            sep = tail.index("--")
            before_sep = raw_argv[: run_idx + 1] + tail[:sep]
            after_sep = tail[sep + 1 :]
            args = parser.parse_args(before_sep)
            args.agy_args = after_sep
            return args
        if sub[1] == "round":
            args = parser.parse_args(raw_argv)
            args.agy_args = []
            return args
        args, unknown = parser.parse_known_args(raw_argv)
        args.agy_args = unknown
        return args
    return parser.parse_args(raw_argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_cli_args(argv)

    cfg_path = (args.config or _default_config_path()).expanduser().resolve()
    cfg = load_config(cfg_path)

    handlers = {
        "init": _cmd_init,
        "build": _cmd_build,
        "up": _cmd_up,
        "down": _cmd_down,
        "login": _cmd_login,
        "logout": _cmd_logout,
        "assign": _cmd_assign,
        "unassign": _cmd_unassign,
        "run": _cmd_run,
        "round": _cmd_round,
        "review": _cmd_review,
        "release": _cmd_release,
        "shell": _cmd_shell,
        "status": _cmd_status,
        "usage": _cmd_usage,
        "sync-llmtop": _cmd_sync_llmtop,
        "rm": _cmd_rm,
        "verify": _cmd_verify,
        "doctor": _cmd_doctor,
    }
    return handlers[args.command](args, cfg)
