"""CLI entrypoint for agy-fleet."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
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
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        text=True,
        capture_output=capture,
        check=check,
    )


def _ensure_slot_dirs(cfg: FleetConfig, slots: list[str] | None = None) -> None:
    state_dir = fleet_state_dir(cfg)
    target_slots = slots if slots is not None else list(cfg.slots.keys())
    for slot in target_slots:
        agy_dir = state_dir / "slots" / slot / "antigravity-cli"
        agy_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(agy_dir, 0o700)

    llmyard_home = expand_path(cfg.defaults.llmyard_home)
    if llmyard_home.is_dir():
        (llmyard_home / "state").mkdir(parents=True, exist_ok=True)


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


def _cmd_run(args: argparse.Namespace, cfg: FleetConfig) -> int:
    _resolve_slots_arg(cfg, args.slot)
    svc = service_name(args.slot)
    agy_args = list(args.agy_args)
    if agy_args and agy_args[0] == "--":
        agy_args = agy_args[1:]

    cmd = [*_compose_base(cfg), "exec"]
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        cmd.append("-T")
    cmd.extend([svc, "agy", *agy_args])
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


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
    p_run.add_argument("agy_args", nargs=argparse.REMAINDER)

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

    sub.add_parser("doctor", help="Verify environment, mounts, and permissions")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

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
        "shell": _cmd_shell,
        "status": _cmd_status,
        "usage": _cmd_usage,
        "sync-llmtop": _cmd_sync_llmtop,
        "rm": _cmd_rm,
        "doctor": _cmd_doctor,
    }
    return handlers[args.command](args, cfg)
