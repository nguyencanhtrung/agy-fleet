"""Configuration loading, validation, worktree resolution, and TOML updates."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
import re
import shutil
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

SLOT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
RFC1918 = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")


@dataclass
class DefaultsConfig:
    docker_context: str = "default"
    image: str = "agy-base:latest"
    agy_binary: str = "~/.local/bin/agy"
    llmyard_home: str = "~/.llmyard"
    llmyard_package: str | None = None
    llmyard_node: str = "24"
    state_dir: str = "~/.agy-fleet"
    cpus: float = 2
    memory: str = "4g"
    network_subnet: str | None = None


@dataclass
class RepoConfig:
    name: str
    url: str
    image: str | None = None


@dataclass
class SlotConfig:
    name: str
    worktree: str | None = None
    repo: str | None = None
    branch: str | None = None
    git_identity: str | None = None


@dataclass
class FleetConfig:
    config_path: Path
    defaults: DefaultsConfig = field(default_factory=DefaultsConfig)
    repos: dict[str, RepoConfig] = field(default_factory=dict)
    slots: dict[str, SlotConfig] = field(default_factory=dict)
    reviewer_argv: list[str] | None = None


def expand_path(raw: str) -> Path:
    """Expand ~ and environment variables, returning an absolute Path."""
    expanded = os.path.expandvars(raw)
    p = Path(expanded).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return p


def _extract_llmyard_bin(pkg_dir: Path) -> str | None:
    """Validate package.json (name == 'llmyard') and return its existing bin relative path."""
    pkg_json = pkg_dir / "package.json"
    if pkg_dir.is_symlink() or not pkg_dir.is_dir():
        return None
    if pkg_json.is_symlink() or not pkg_json.is_file():
        return None
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("name") != "llmyard":
        return None

    bin_field = data.get("bin")
    bin_rel: str | None = None
    if isinstance(bin_field, str):
        bin_rel = bin_field
    elif isinstance(bin_field, dict):
        if isinstance(bin_field.get("llmyard"), str):
            bin_rel = bin_field["llmyard"]
        else:
            for v in bin_field.values():
                if isinstance(v, str):
                    bin_rel = v
                    break
    if not bin_rel:
        return None

    pkg_root = pkg_dir.resolve()
    target = (pkg_root / bin_rel).resolve()
    if not target.is_relative_to(pkg_root) or not target.is_file():
        return None
    return bin_rel


def resolve_llmyard_package(configured: str | None = None) -> Path | None:
    """Resolve and validate the host llmyard package root directory."""
    if configured:
        p = expand_path(configured)
        if _extract_llmyard_bin(p) is not None:
            return p.resolve()
        return None

    which_path = shutil.which("llmyard")
    if not which_path:
        return None
    real = Path(which_path).resolve()
    cur = real if real.is_dir() else real.parent
    for parent in (cur, *cur.parents):
        if (parent / "package.json").exists():
            if _extract_llmyard_bin(parent) is not None:
                return parent
            return None
    return None


def resolve_llmyard_bin(pkg_dir: Path) -> str | None:
    """Return the validated relative bin entrypoint for an llmyard package dir."""
    return _extract_llmyard_bin(pkg_dir)


def validate_slot_name(name: str) -> None:
    if not SLOT_NAME_RE.match(name):
        raise ValueError(
            f"Invalid slot name {name!r}: must match ^[a-z0-9][a-z0-9_-]*$"
        )


@contextmanager
def fleet_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory lock on lock_path for the duration of the block."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically to path using a same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def resolve_worktree_git_dir(worktree: Path) -> Path:
    """Resolve and strictly validate the common .git directory for a host git worktree (or repo).

    Raises ValueError if `worktree` is not a valid git worktree/repo or if `.git` /
    `commondir` metadata fails reciprocal validation.
    """
    if worktree.is_symlink():
        raise ValueError(f"Symlinked worktree path is not allowed: {worktree}")
    if not worktree.is_dir():
        raise ValueError(f"Worktree directory does not exist: {worktree}")

    dot_git = worktree / ".git"
    if dot_git.is_symlink():
        raise ValueError(f"Symlinked .git is not allowed: {dot_git}")
    if not dot_git.exists():
        raise ValueError(f"Not a git worktree or repository (missing .git): {worktree}")

    if dot_git.is_dir():
        resolved = dot_git.resolve()
        head = resolved / "HEAD"
        objects = resolved / "objects"
        if (
            head.is_symlink()
            or objects.is_symlink()
            or not (head.is_file() and objects.is_dir())
        ):
            raise ValueError(f"Invalid .git directory: {resolved}")
        return resolved

    if not dot_git.is_file():
        raise ValueError(f"Invalid .git entry (expected file or dir): {dot_git}")

    content = dot_git.read_text(encoding="utf-8").strip()
    if not content.startswith("gitdir:"):
        raise ValueError(f"Invalid .git pointer file (missing gitdir:): {dot_git}")

    raw_gitdir = content.split(":", 1)[1].strip()
    raw_gitdir_path = Path(raw_gitdir)
    if not raw_gitdir_path.is_absolute():
        raw_gitdir_path = worktree / raw_gitdir_path
    if raw_gitdir_path.is_symlink() or raw_gitdir_path.parent.is_symlink():
        raise ValueError(f"Symlinked worktree gitdir is not allowed: {raw_gitdir_path}")
    gitdir = raw_gitdir_path.resolve()
    if not gitdir.is_dir():
        raise ValueError(f"Worktree gitdir does not exist: {gitdir}")
    if (gitdir / "HEAD").is_symlink() or not (gitdir / "HEAD").is_file():
        raise ValueError(f"Worktree gitdir missing valid HEAD: {gitdir}")

    # Reciprocal check: a real git worktree admin dir contains a `gitdir` file
    # pointing back to `<worktree>/.git`.
    back_ptr = gitdir / "gitdir"
    if back_ptr.is_symlink() or not back_ptr.is_file():
        raise ValueError(f"Worktree gitdir missing reciprocal gitdir file: {gitdir}")
    back_raw = back_ptr.read_text(encoding="utf-8").strip()
    back_path = Path(back_raw)
    if not back_path.is_absolute():
        back_path = gitdir / back_path
    if back_path.resolve() != dot_git.resolve():
        raise ValueError(
            f"Reciprocal gitdir mismatch: {back_path.resolve()} != {dot_git.resolve()}"
        )

    commondir_file = gitdir / "commondir"
    if commondir_file.is_symlink():
        raise ValueError(f"Symlinked commondir is not allowed: {commondir_file}")
    if commondir_file.is_file():
        raw_common = commondir_file.read_text(encoding="utf-8").strip()
        raw_common_path = Path(raw_common)
        if not raw_common_path.is_absolute():
            raw_common_path = gitdir / raw_common_path
        if raw_common_path.is_symlink():
            raise ValueError(f"Symlinked common .git target is not allowed: {raw_common_path}")
        common = raw_common_path.resolve()
    elif (
        gitdir.parent.name == "worktrees"
        and not gitdir.parent.is_symlink()
        and gitdir.parent.parent.is_dir()
        and not gitdir.parent.parent.is_symlink()
    ):
        common = gitdir.parent.parent.resolve()
    else:
        raise ValueError(f"Worktree admin dir missing valid commondir: {gitdir}")

    c_head = common / "HEAD"
    c_objects = common / "objects"
    c_worktrees = common / "worktrees"
    if (
        c_head.is_symlink()
        or not c_head.is_file()
        or c_objects.is_symlink()
        or not c_objects.is_dir()
        or c_worktrees.is_symlink()
        or not c_worktrees.is_dir()
    ):
        raise ValueError(f"Invalid common .git directory: {common}")
    if raw_gitdir_path.parent.resolve() != c_worktrees.resolve():
        raise ValueError(
            f"Worktree admin dir {raw_gitdir_path} is not under {c_worktrees}"
        )
    if (c_worktrees / gitdir.name).is_symlink():
        raise ValueError(f"Symlinked worktree entry is not allowed: {c_worktrees / gitdir.name}")
    return common


def load_config(path: Path) -> FleetConfig:
    """Load and validate fleet.toml."""
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")

    with path.open("rb") as f:
        raw = tomllib.load(f)

    d_raw = raw.get("defaults", {})
    defaults = DefaultsConfig(
        docker_context=str(d_raw.get("docker_context", "default")),
        image=str(d_raw.get("image", "agy-base:latest")),
        agy_binary=str(d_raw.get("agy_binary", "~/.local/bin/agy")),
        llmyard_home=str(d_raw.get("llmyard_home", "~/.llmyard")),
        llmyard_package=(
            str(d_raw["llmyard_package"]) if d_raw.get("llmyard_package") else None
        ),
        llmyard_node=str(d_raw.get("llmyard_node", "24")),
        state_dir=str(d_raw.get("state_dir", "~/.agy-fleet")),
        cpus=d_raw.get("cpus", 2),
        memory=str(d_raw.get("memory", "4g")),
        network_subnet=(
            str(d_raw["network_subnet"]) if "network_subnet" in d_raw else None
        ),
    )
    if defaults.network_subnet is not None:
        # ponytail: RFC 1918 IPv4 CIDR, /29 or wider (gateway + a few slots); no IPv6, no slot-count math
        try:
            net = ipaddress.IPv4Network(defaults.network_subnet)
        except ValueError as exc:
            raise ValueError(f"Invalid [defaults] network_subnet: {exc}") from None
        if "/" not in defaults.network_subnet or net.prefixlen > 29 or not any(
            net.subnet_of(ipaddress.IPv4Network(r)) for r in RFC1918
        ):
            raise ValueError(
                "Invalid [defaults] network_subnet: use an RFC 1918 IPv4 CIDR of /29 or wider,"
                f" e.g. 10.200.1.0/24 (got {defaults.network_subnet!r})"
            )
        defaults.network_subnet = str(net)  # canonical a.b.c.d/nn for compose

    repos: dict[str, RepoConfig] = {}
    for name, r_raw in raw.get("repos", {}).items():
        repos[name] = RepoConfig(
            name=name,
            url=str(r_raw["url"]),
            image=str(r_raw["image"]) if r_raw.get("image") else None,
        )

    slots: dict[str, SlotConfig] = {}
    for name, s_raw in raw.get("slots", {}).items():
        validate_slot_name(name)
        repo_name = str(s_raw["repo"]) if s_raw.get("repo") else None
        if repo_name and repo_name not in repos:
            raise ValueError(
                f"Slot {name!r} references unknown repo {repo_name!r}"
            )
        slots[name] = SlotConfig(
            name=name,
            worktree=str(s_raw["worktree"]) if s_raw.get("worktree") else None,
            repo=repo_name,
            branch=str(s_raw["branch"]) if s_raw.get("branch") else None,
            git_identity=(
                str(s_raw["git_identity"]) if s_raw.get("git_identity") else None
            ),
        )

    reviewer_argv: list[str] | None = None
    if "reviewer" in raw:
        rev_raw = raw["reviewer"]
        if not isinstance(rev_raw, dict):
            raise ValueError("Invalid [reviewer] section in fleet.toml: must be a table")
        if "argv" in rev_raw:
            raw_argv = rev_raw["argv"]
            if (
                not isinstance(raw_argv, list)
                or not raw_argv
                or not all(isinstance(item, str) and item != "" for item in raw_argv)
            ):
                raise ValueError(
                    "Invalid [reviewer].argv in fleet.toml: must be a non-empty list of non-empty strings"
                )
            reviewer_argv = list(raw_argv)

    return FleetConfig(
        config_path=path,
        defaults=defaults,
        repos=repos,
        slots=slots,
        reviewer_argv=reviewer_argv,
    )


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def save_slot_assignment(
    config_path: Path,
    slot: str,
    worktree: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
) -> None:
    """Update [slots.<slot>] in fleet.toml, preserving comments and other sections."""
    validate_slot_name(slot)
    text = config_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)

    header_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    target_section = f"slots.{slot}"

    start_idx: int | None = None
    end_idx: int = len(lines)

    for idx, line in enumerate(lines):
        m = header_re.match(line)
        if not m:
            continue
        sec = m.group(1).strip()
        if start_idx is None:
            if sec == target_section:
                start_idx = idx
        else:
            end_idx = idx
            break

    updates: dict[str, str | None] = {
        "worktree": worktree,
        "repo": repo,
        "branch": branch,
    }
    key_re = re.compile(
        r"""^\s*(?:"(worktree|repo|branch)"|'(worktree|repo|branch)'|(worktree|repo|branch))\s*="""
    )

    if start_idx is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        if lines and lines[-1].strip() != "":
            lines.append("\n")
        lines.append(f"[{target_section}]\n")
        for k, v in updates.items():
            if v is not None:
                lines.append(f"{k} = {_toml_quote(v)}\n")
    else:
        if not lines[start_idx].endswith("\n"):
            lines[start_idx] += "\n"
        body = lines[start_idx + 1 : end_idx]
        new_body: list[str] = []
        seen: set[str] = set()
        for line in body:
            m = key_re.match(line)
            if m:
                k = m.group(1) or m.group(2) or m.group(3)
                seen.add(k)
                v = updates[k]
                if v is not None:
                    new_body.append(f"{k} = {_toml_quote(v)}\n")
            else:
                new_body.append(line)

        insert_pos = len(new_body)
        while insert_pos > 0 and new_body[insert_pos - 1].strip() == "":
            insert_pos -= 1

        extra = [
            f"{k} = {_toml_quote(v)}\n"
            for k, v in updates.items()
            if k not in seen and v is not None
        ]
        if extra and insert_pos > 0 and not new_body[insert_pos - 1].endswith("\n"):
            new_body[insert_pos - 1] += "\n"
        new_body = new_body[:insert_pos] + extra + new_body[insert_pos:]
        lines = lines[: start_idx + 1] + new_body + lines[end_idx:]

    new_text = "".join(lines)
    # Validate resulting TOML and semantic assignment before writing
    parsed = tomllib.loads(new_text)
    slot_tbl = parsed.get("slots", {}).get(slot, {})
    for k, expected in updates.items():
        if slot_tbl.get(k) != expected:
            raise ValueError(
                f"Semantic TOML update mismatch for slots.{slot}.{k}: "
                f"expected {expected!r}, got {slot_tbl.get(k)!r}"
            )
    atomic_write_text(config_path, new_text)
