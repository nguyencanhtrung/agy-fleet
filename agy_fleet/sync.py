"""Incremental transcript synchronization for llmtop."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from .config import fleet_lock


def _has_symlink_component(base: Path, target: Path) -> bool:
    """Return True if base or any component from base down to target is a symlink."""
    if base.is_symlink():
        return True
    try:
        rel = target.relative_to(base)
    except ValueError:
        return True

    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _is_safe_regular_file(base: Path, target: Path) -> bool:
    """Verify no intermediate path component is a symlink and target stays inside base."""
    if _has_symlink_component(base, target):
        return False
    if not target.is_file():
        return False
    return target.resolve().is_relative_to(base.resolve())


def _load_manifest(path: Path) -> dict[str, str]:
    if path.is_symlink():
        raise ValueError(f"Manifest path cannot be a symlink: {path}")
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError):
        pass
    return {}


def _save_manifest(path: Path, manifest: dict[str, str]) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"Refusing to write symlinked manifest: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"Refusing to write symlinked manifest: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out_f:
            out_f.write(json.dumps(manifest, indent=2, sort_keys=True))
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _safe_copy_transcript(src: Path, dst: Path, target_root: Path) -> None:
    if _has_symlink_component(target_root, dst):
        raise ValueError(f"Refusing to write through symlinked destination: {dst}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    if _has_symlink_component(target_root, dst):
        raise ValueError(f"Refusing to write through symlinked destination: {dst}")

    if not dst.parent.resolve().is_relative_to(target_root.resolve()):
        raise ValueError(f"Destination escapes target root: {dst}")

    fd, tmp_name = tempfile.mkstemp(prefix=".transcript-", suffix=".tmp", dir=dst.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_f, src.open("rb") as in_f:
            shutil.copyfileobj(in_f, out_f)
        shutil.copystat(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def sync_llmtop_transcripts(
    state_dir: Path,
    slots: list[str],
    target_agy_dir: Path,
) -> dict[str, int]:
    """Copy brain/<uuid>/.system_generated/logs/transcript.jsonl into real directories.

    llmtop enumerates brain/ with readdirSync({ withFileTypes: true }) and skips
    symlinks (e.isDirectory()), so files must be copied into real directories.
    Rejects symlink traversal on both source and destination, and refuses to
    overwrite host or cross-slot transcripts.
    Never copies oauth tokens or conversation_summaries.db.
    """
    copied = 0
    skipped = 0
    collisions = 0
    slots_scanned = 0

    if target_agy_dir.is_symlink():
        raise ValueError(f"Target directory cannot be a symlink: {target_agy_dir}")
    if state_dir.is_symlink():
        raise ValueError(f"State directory cannot be a symlink: {state_dir}")

    manifest_path = state_dir / "llmtop-synced.json"
    if manifest_path.is_symlink():
        raise ValueError(f"Manifest path cannot be a symlink: {manifest_path}")

    with fleet_lock(state_dir / ".fleet.lock"):
        manifest = _load_manifest(manifest_path)

        for slot in slots:
            brain_root = state_dir / "slots" / slot / "antigravity-cli" / "brain"
            if _has_symlink_component(state_dir, brain_root) or not brain_root.is_dir():
                continue
            slots_scanned += 1
            for entry in brain_root.iterdir():
                if not entry.is_dir() or entry.is_symlink():
                    continue
                src = entry / ".system_generated" / "logs" / "transcript.jsonl"
                if not _is_safe_regular_file(state_dir, src):
                    continue

                uuid = entry.name
                dst = (
                    target_agy_dir
                    / "brain"
                    / uuid
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl"
                )
                if _has_symlink_component(target_agy_dir, dst):
                    collisions += 1
                    continue

                if dst.is_file():
                    owner = manifest.get(uuid)
                    if owner != slot:
                        collisions += 1
                        continue
                    s_stat = src.stat()
                    d_stat = dst.stat()
                    if (
                        s_stat.st_size == d_stat.st_size
                        and s_stat.st_mtime_ns <= d_stat.st_mtime_ns
                    ):
                        skipped += 1
                        continue

                if manifest.get(uuid) != slot:
                    manifest[uuid] = slot
                    _save_manifest(manifest_path, manifest)

                _safe_copy_transcript(src, dst, target_agy_dir)
                copied += 1

    return {
        "copied": copied,
        "skipped": skipped,
        "collisions": collisions,
        "slots_scanned": slots_scanned,
    }
