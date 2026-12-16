"""Unit and lifecycle tests for agy_fleet."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agy_fleet import cli
from agy_fleet.compose import (
    compose_project_name,
    container_name,
    fleet_state_dir,
    generate_compose,
)
from agy_fleet.config import (
    load_config,
    resolve_worktree_git_dir,
    save_slot_assignment,
)
from agy_fleet.sync import sync_llmtop_transcripts


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


class TestConfigAndWorktree(unittest.TestCase):
    def test_resolve_worktree_git_dir_real_git_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "main-repo"
            wt = root / "worktrees" / "feat-1"
            _init_git_repo(repo)
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/1", str(wt)],
                cwd=repo,
                check=True,
            )

            resolved = resolve_worktree_git_dir(wt)
            self.assertEqual(resolved, (repo / ".git").resolve())

    def test_resolve_worktree_git_dir_rejects_forged_and_symlinked_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "real-repo"
            _init_git_repo(repo)

            # 1. Fabricated admin dir outside <common>/worktrees/
            fake_admin = root / "evil-admin"
            fake_admin.mkdir()
            forged_wt = root / "forged-wt"
            forged_wt.mkdir()
            (forged_wt / ".git").write_text(f"gitdir: {fake_admin}\n", encoding="utf-8")
            (fake_admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (fake_admin / "gitdir").write_text(str(forged_wt / ".git"), encoding="utf-8")
            (fake_admin / "commondir").write_text(str(repo / ".git"), encoding="utf-8")

            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(forged_wt)

            # 2. Symlinked .git directory
            sym_wt = root / "sym-wt"
            sym_wt.mkdir()
            (sym_wt / ".git").symlink_to(repo / ".git")
            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(sym_wt)

            # 3. Symlinked commondir inside valid-looking admin dir
            sym_common_wt = root / "sym-common-wt"
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/sym-common", str(sym_common_wt)],
                cwd=repo,
                check=True,
            )
            admin_dir = repo / ".git" / "worktrees" / "sym-common-wt"
            (admin_dir / "commondir").unlink()
            (admin_dir / "commondir").symlink_to(repo / ".git" / "HEAD")
            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(sym_common_wt)

            # 4. Symlinked common HEAD or objects
            repo_bad_head = root / "repo-bad-head"
            _init_git_repo(repo_bad_head)
            wt_bad_head = root / "wt-bad-head"
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/bad-head", str(wt_bad_head)],
                cwd=repo_bad_head,
                check=True,
            )
            real_head = (repo_bad_head / ".git" / "HEAD").read_text(encoding="utf-8")
            outside_head = root / "outside-HEAD"
            outside_head.write_text(real_head, encoding="utf-8")
            (repo_bad_head / ".git" / "HEAD").unlink()
            (repo_bad_head / ".git" / "HEAD").symlink_to(outside_head)
            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(wt_bad_head)

            # 5. Symlinked worktree root and symlinked common objects
            repo_sym_wt = root / "repo-sym-wt"
            _init_git_repo(repo_sym_wt)
            wt_real = root / "wt-real"
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/real", str(wt_real)],
                cwd=repo_sym_wt,
                check=True,
            )
            wt_sym = root / "wt-sym"
            wt_sym.symlink_to(wt_real)
            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(wt_sym)

            repo_bad_obj = root / "repo-bad-obj"
            _init_git_repo(repo_bad_obj)
            wt_bad_obj = root / "wt-bad-obj"
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/bad-obj", str(wt_bad_obj)],
                cwd=repo_bad_obj,
                check=True,
            )
            outside_obj = root / "outside-obj"
            outside_obj.mkdir()
            (repo_bad_obj / ".git" / "objects").rename(root / "moved-obj")
            (repo_bad_obj / ".git" / "objects").symlink_to(outside_obj)
            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(wt_bad_obj)

            # 6. Missing directory
            with self.assertRaises(ValueError):
                resolve_worktree_git_dir(root / "missing-dir")

    def test_save_slot_assignment_header_only_and_no_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            wt_target = str(root / "wt-1")

            # Header-only file without trailing newline
            cfg_path.write_text(
                '[defaults]\nimage = "agy-base:latest"\n\n[slots.a1]',
                encoding="utf-8",
            )
            save_slot_assignment(cfg_path, "a1", worktree=wt_target)
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.slots["a1"].worktree, wt_target)

            # Unassign then re-assign when last line has no trailing newline
            save_slot_assignment(cfg_path, "a1", worktree=None)
            cfg2 = load_config(cfg_path)
            self.assertIsNone(cfg2.slots["a1"].worktree)

            # Quoted TOML keys (`"worktree" = "..."`) must also be removed cleanly on unassign
            cfg_path.write_text(
                f'[defaults]\nimage = "agy-base:latest"\n\n[slots.a1]\n"worktree" = "{wt_target}"\n',
                encoding="utf-8",
            )
            save_slot_assignment(cfg_path, "a1", worktree=None)
            cfg3 = load_config(cfg_path)
            self.assertIsNone(cfg3.slots["a1"].worktree)


class TestComposeGeneration(unittest.TestCase):
    @unittest.skipUnless(shutil.which("docker"), "docker CLI required")
    def test_generate_compose_normalized_per_service_and_fleet_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            wt = root / "wt-a1"
            _init_git_repo(repo)
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/x", str(wt)],
                cwd=repo,
                check=True,
            )

            llmyard_dir = root / "llmyard"
            (llmyard_dir / "state").mkdir(parents=True)
            state_dir = root / "fleet-state"
            agy_bin = root / "agy"
            agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f"""
[defaults]
image = "agy-base:latest"
agy_binary = "{agy_bin}"
llmyard_home = "{llmyard_dir}"
state_dir = "{state_dir}"

[repos.app]
url = "git@github.com:org/app.git"

[slots.a1]
worktree = "{wt}"
git_identity = "agy-a1 <a1@example.com>"

[slots.a2]
repo = "app"
branch = "main"
""".lstrip(),
                encoding="utf-8",
            )

            cfg = load_config(cfg_path)
            yaml_text = generate_compose(cfg)
            proj = compose_project_name(cfg_path)
            f_state = fleet_state_dir(cfg)
            proc = subprocess.run(
                ["docker", "compose", "-p", proj, "-f", "-", "config", "--format", "json"],
                input=yaml_text,
                text=True,
                capture_output=True,
                check=True,
            )
            parsed = json.loads(proc.stdout)
            services = parsed["services"]

            s1 = services["agy-slot-a1"]
            self.assertEqual(s1["container_name"], f"{proj}-agy-slot-a1")
            self.assertEqual(s1["working_dir"], str(wt.resolve()))
            self.assertEqual(s1["environment"]["GIT_OPTIONAL_LOCKS"], "0")
            s1_mounts = {
                (m["source"], m["target"], m.get("read_only", False))
                for m in s1["volumes"]
            }
            self.assertIn((str(wt.resolve()), str(wt.resolve()), False), s1_mounts)
            self.assertIn(
                (str(wt.resolve() / ".git"), str(wt.resolve() / ".git"), True),
                s1_mounts,
            )
            self.assertIn(
                (str((repo / ".git").resolve()), str((repo / ".git").resolve()), True),
                s1_mounts,
            )
            self.assertIn((str(llmyard_dir), str(llmyard_dir), True), s1_mounts)
            self.assertFalse(
                [
                    m
                    for m in s1_mounts
                    if (m[0] == str(llmyard_dir) or m[0].startswith(f"{llmyard_dir}/"))
                    and not m[2]
                ],
                "llmyard_home must have no read-write mount",
            )
            self.assertIn(
                (
                    str(f_state / "slots" / "a1" / "antigravity-cli"),
                    "/home/dev/.gemini/antigravity-cli",
                    False,
                ),
                s1_mounts,
            )

            s2 = services["agy-slot-a2"]
            self.assertEqual(s2["container_name"], f"{proj}-agy-slot-a2")
            self.assertEqual(s2["working_dir"], "/work")
            s2_mounts = {(m["source"], m["target"]) for m in s2["volumes"]}
            self.assertIn(("agy-ws-a2", "/work"), s2_mounts)
            self.assertNotIn((str(wt.resolve()), str(wt.resolve())), s2_mounts)

            # Separate config path produces distinct fleet state dir & project name
            cfg_other_path = root / "other-fleet.toml"
            cfg_other_path.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
            cfg_other = load_config(cfg_other_path)
            self.assertNotEqual(compose_project_name(cfg_path), compose_project_name(cfg_other_path))
            self.assertNotEqual(fleet_state_dir(cfg), fleet_state_dir(cfg_other))

            # Symlinked worktree root must be rejected by generate_compose
            wt_link = root / "wt-link"
            wt_link.symlink_to(wt)
            cfg.slots["a1"].worktree = str(wt_link)
            with self.assertRaises(ValueError):
                generate_compose(cfg)


class TestLlmtopSync(unittest.TestCase):
    def test_sync_blocks_src_dst_dangling_symlinks_and_cross_slot_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "fleet-state"
            target_dir = root / "host-agy"

            uuid_ok = "11111111-2222-3333-4444-555555555555"
            slot1_agy = state_dir / "slots" / "a1" / "antigravity-cli"
            log_dir = slot1_agy / "brain" / uuid_ok / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "transcript.jsonl").write_text('{"ok":true}\n', encoding="utf-8")
            (slot1_agy / "antigravity-oauth-token").write_text("secret", encoding="utf-8")
            (slot1_agy / "conversation_summaries.db").write_text("db", encoding="utf-8")

            # Intermediate source symlink (`logs` is a symlink)
            uuid_src_sym = "22222222-2222-3333-4444-555555555555"
            outside_dir = root / "outside-logs"
            outside_dir.mkdir()
            (outside_dir / "transcript.jsonl").write_text('{"leak":true}\n', encoding="utf-8")
            src_sys = slot1_agy / "brain" / uuid_src_sym / ".system_generated"
            src_sys.mkdir(parents=True)
            (src_sys / "logs").symlink_to(outside_dir)

            # Destination intermediate symlink (`logs` points outside target_dir)
            uuid_dst_sym = "44444444-2222-3333-4444-555555555555"
            src_dst_sym = slot1_agy / "brain" / uuid_dst_sym / ".system_generated" / "logs"
            src_dst_sym.mkdir(parents=True)
            (src_dst_sym / "transcript.jsonl").write_text('{"a1":true}\n', encoding="utf-8")
            dst_sys = target_dir / "brain" / uuid_dst_sym / ".system_generated"
            dst_sys.mkdir(parents=True)
            evil_dst_dir = root / "evil-dst"
            evil_dst_dir.mkdir()
            (dst_sys / "logs").symlink_to(evil_dst_dir)

            # Dangling destination file symlink
            uuid_dangling = "55555555-2222-3333-4444-555555555555"
            src_dang = slot1_agy / "brain" / uuid_dangling / ".system_generated" / "logs"
            src_dang.mkdir(parents=True)
            (src_dang / "transcript.jsonl").write_text('{"a1":true}\n', encoding="utf-8")
            dst_dang_dir = target_dir / "brain" / uuid_dangling / ".system_generated" / "logs"
            dst_dang_dir.mkdir(parents=True)
            (dst_dang_dir / "transcript.jsonl").symlink_to(root / "nonexistent-target.jsonl")

            # Cross-slot UUID collision (a1 owns uuid_ok, a2 also has uuid_ok)
            slot2_logs = (
                state_dir / "slots" / "a2" / "antigravity-cli" / "brain" / uuid_ok / ".system_generated" / "logs"
            )
            slot2_logs.mkdir(parents=True)
            (slot2_logs / "transcript.jsonl").write_text('{"a2":true}\n', encoding="utf-8")

            res = sync_llmtop_transcripts(state_dir, ["a1", "a2"], target_dir)
            self.assertEqual(res["copied"], 1)
            self.assertEqual(res["collisions"], 3)

            dst_ok = target_dir / "brain" / uuid_ok / ".system_generated" / "logs" / "transcript.jsonl"
            self.assertEqual(dst_ok.read_text(encoding="utf-8"), '{"ok":true}\n')
            self.assertFalse((target_dir / "brain" / uuid_src_sym).exists())
            self.assertFalse((evil_dst_dir / "transcript.jsonl").exists())
            self.assertFalse((root / "nonexistent-target.jsonl").exists())
            self.assertFalse((target_dir / "antigravity-oauth-token").exists())
            self.assertFalse((target_dir / "conversation_summaries.db").exists())

    def test_sync_rejects_symlinked_and_dangling_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "fleet-state"
            state_dir.mkdir(parents=True)
            target_dir = root / "host-agy"

            outside = root / "outside-manifest.json"
            outside.write_text("ORIGINAL\n", encoding="utf-8")
            (state_dir / "llmtop-synced.json").symlink_to(outside)

            with self.assertRaises(ValueError):
                sync_llmtop_transcripts(state_dir, ["a1"], target_dir)
            self.assertEqual(outside.read_text(encoding="utf-8"), "ORIGINAL\n")

            (state_dir / "llmtop-synced.json").unlink()
            dangling = root / "dangling-manifest.json"
            (state_dir / "llmtop-synced.json").symlink_to(dangling)
            with self.assertRaises(ValueError):
                sync_llmtop_transcripts(state_dir, ["a1"], target_dir)
            self.assertFalse(dangling.exists())

    def test_sync_skips_symlinked_antigravity_cli_dir_and_handles_atomic_manifest_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "fleet-state"
            target_dir = root / "host-agy"

            # Symlink at slots/a1/antigravity-cli pointing outside state_dir
            outside_agy = root / "outside-agy"
            uuid = "66666666-2222-3333-4444-555555555555"
            (outside_agy / "brain" / uuid / ".system_generated" / "logs").mkdir(parents=True)
            (
                outside_agy / "brain" / uuid / ".system_generated" / "logs" / "transcript.jsonl"
            ).write_text('{"leak":true}\n', encoding="utf-8")
            slot_parent = state_dir / "slots" / "a1"
            slot_parent.mkdir(parents=True)
            (slot_parent / "antigravity-cli").symlink_to(outside_agy)

            res = sync_llmtop_transcripts(state_dir, ["a1"], target_dir)
            self.assertEqual(res["copied"], 0)
            self.assertEqual(res["slots_scanned"], 0)
            self.assertFalse((target_dir / "brain" / uuid).exists())

            # Atomic manifest replacement failure preserves existing manifest and cleans temp files
            manifest_path = state_dir / "llmtop-synced.json"
            manifest_path.write_text('{"existing": "a1"}', encoding="utf-8")
            real_replace = os.replace

            def fail_manifest_replace(src, dst):
                if Path(dst) == manifest_path:
                    raise OSError("disk full")
                return real_replace(src, dst)

            with patch("agy_fleet.sync.os.replace", side_effect=fail_manifest_replace):
                from agy_fleet.sync import _save_manifest

                with self.assertRaises(OSError):
                    _save_manifest(manifest_path, {"existing": "a1", "new": "a1"})

            self.assertEqual(manifest_path.read_text(encoding="utf-8"), '{"existing": "a1"}')
            self.assertEqual(list(state_dir.glob(".manifest-*.tmp")), [])

    def test_sync_retry_succeeds_after_manifest_failure_with_real_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "fleet-state"
            target_dir = root / "host-agy"

            uuid = "77777777-2222-3333-4444-555555555555"
            src = (
                state_dir
                / "slots"
                / "a1"
                / "antigravity-cli"
                / "brain"
                / uuid
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            src.parent.mkdir(parents=True)
            src.write_text('{"turn":1}\n', encoding="utf-8")

            manifest_path = state_dir / "llmtop-synced.json"
            real_replace = os.replace

            def fail_once(src_p, dst_p):
                if Path(dst_p) == manifest_path:
                    raise OSError("transient error")
                return real_replace(src_p, dst_p)

            with patch("agy_fleet.sync.os.replace", side_effect=fail_once):
                with self.assertRaises(OSError):
                    sync_llmtop_transcripts(state_dir, ["a1"], target_dir)

            dst = target_dir / "brain" / uuid / ".system_generated" / "logs" / "transcript.jsonl"
            self.assertFalse(dst.exists())

            # Retry succeeds and records ownership without false collision
            res = sync_llmtop_transcripts(state_dir, ["a1"], target_dir)
            self.assertEqual(res["copied"], 1)
            self.assertEqual(res["collisions"], 0)
            self.assertEqual(dst.read_text(encoding="utf-8"), '{"turn":1}\n')


class TestCliLifecycle(unittest.TestCase):
    def test_rm_without_compose_still_removes_container_and_preserves_state_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            slot_dir = fleet_state_dir(cfg) / "slots" / "a1" / "antigravity-cli"
            slot_dir.mkdir(parents=True)
            token_file = slot_dir / "antigravity-oauth-token"
            token_file.write_text("tok", encoding="utf-8")

            cname = container_name(cfg_path, "a1")
            calls: list[list[str]] = []

            def fake_run_fail(cmd, *, capture=False, check=True):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "daemon down")

            args = SimpleNamespace(slot="a1", purge=True, yes=True)
            with patch.object(cli, "_run", side_effect=fake_run_fail):
                rc = cli._cmd_rm(args, cfg)

            self.assertEqual(rc, 1)
            self.assertEqual(calls[0], ["docker", "--context", "default", "rm", "-f", cname])
            self.assertTrue(token_file.is_file())

    def test_rm_without_compose_succeeds_and_purges_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            slot_dir = fleet_state_dir(cfg) / "slots" / "a1" / "antigravity-cli"
            slot_dir.mkdir(parents=True)
            (slot_dir / "antigravity-oauth-token").write_text("tok", encoding="utf-8")

            cname = container_name(cfg_path, "a1")
            calls: list[list[str]] = []

            def fake_run_ok(cmd, *, capture=False, check=True):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            args = SimpleNamespace(slot="a1", purge=True, yes=True)
            with patch.object(cli, "_run", side_effect=fake_run_ok):
                rc = cli._cmd_rm(args, cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(calls[0], ["docker", "--context", "default", "rm", "-f", cname])
            self.assertFalse((fleet_state_dir(cfg) / "slots" / "a1").exists())

    def test_rm_purge_preserves_state_when_volume_removal_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            slot_dir = fleet_state_dir(cfg) / "slots" / "a1" / "antigravity-cli"
            slot_dir.mkdir(parents=True)
            token_file = slot_dir / "antigravity-oauth-token"
            token_file.write_text("tok", encoding="utf-8")

            def fake_run_vol_fail(cmd, *, capture=False, check=True):
                if "volume" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "volume in use")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            args = SimpleNamespace(slot="a1", purge=True, yes=True)
            with patch.object(cli, "_run", side_effect=fake_run_vol_fail):
                rc = cli._cmd_rm(args, cfg)

            self.assertEqual(rc, 1)
            self.assertTrue(token_file.is_file())

    def test_status_returns_nonzero_when_docker_ps_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            args = SimpleNamespace(json=True)
            with patch.object(
                cli,
                "_run",
                return_value=subprocess.CompletedProcess(["docker"], 1, "", "cannot connect"),
            ):
                rc = cli._cmd_status(args, cfg)
            self.assertEqual(rc, 1)

    def test_assign_rolls_back_for_absent_running_and_stopped_states_plus_unassign(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            initial_toml = (
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n'
                '[repos.app1]\nurl = "git@github.com:org/app1.git"\n\n'
                '[repos.app2]\nurl = "git@github.com:org/app2.git"\n\n'
                '[slots.a1]\nrepo = "app1"\nbranch = "main"\n'
            )
            cfg_path.write_text(initial_toml, encoding="utf-8")
            cfg = load_config(cfg_path)
            compose_path = cli._compose_file(cfg)
            cname = container_name(cfg_path, "a1")
            args = SimpleNamespace(slot="a1", worktree=None, repo="app2", branch="feat", force=True, allow_primary=False)

            # Case 1: absent container, partial up --force-recreate failure -> removes compose.yaml and rm -f container
            calls_absent: list[list[str]] = []

            def fake_absent(cmd, *, capture=False, check=True):
                calls_absent.append(cmd)
                if "inspect" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object")
                if "up" in cmd:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(cli, "_run", side_effect=fake_absent):
                with self.assertRaises(subprocess.CalledProcessError):
                    cli._cmd_assign(args, cfg)

            self.assertEqual(cfg_path.read_text(encoding="utf-8"), initial_toml)
            self.assertFalse(compose_path.exists())
            self.assertIn(["docker", "--context", "default", "rm", "-f", cname], calls_absent)

            # Case 2: stopped prior container, sync fails -> restores compose and recreates with --no-start
            compose_path.parent.mkdir(parents=True, exist_ok=True)
            old_compose_text = "services:\n  agy-slot-a1:\n    image: old\n"
            compose_path.write_text(old_compose_text, encoding="utf-8")
            calls_stopped: list[list[str]] = []

            def fake_stopped(cmd, *, capture=False, check=True):
                calls_stopped.append(cmd)
                if "inspect" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "false\n", "")
                if "exec" in cmd:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(cli, "_run", side_effect=fake_stopped):
                with self.assertRaises(subprocess.CalledProcessError):
                    cli._cmd_assign(args, cfg)

            self.assertEqual(cfg_path.read_text(encoding="utf-8"), initial_toml)
            self.assertEqual(compose_path.read_text(encoding="utf-8"), old_compose_text)
            self.assertTrue(
                any("--no-start" in c and "--force-recreate" in c for c in calls_stopped)
            )

            # Case 3: running prior container, unassign fails on up -> restores compose and runs up -d --force-recreate
            calls_unassign: list[list[str]] = []
            up_count = 0

            def fake_unassign_fail(cmd, *, capture=False, check=True):
                nonlocal up_count
                calls_unassign.append(cmd)
                if "inspect" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "true\n", "")
                if "up" in cmd:
                    up_count += 1
                    if up_count == 1:
                        raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(cli, "_run", side_effect=fake_unassign_fail):
                with self.assertRaises(subprocess.CalledProcessError):
                    cli._cmd_unassign(SimpleNamespace(slot="a1"), cfg)

            self.assertEqual(cfg_path.read_text(encoding="utf-8"), initial_toml)
            self.assertEqual(compose_path.read_text(encoding="utf-8"), old_compose_text)
            self.assertEqual(up_count, 2)
            rollback_up = [c for c in calls_unassign if "up" in c][-1]
            self.assertIn("-d", rollback_up)
            self.assertIn("--force-recreate", rollback_up)
            self.assertIn("agy-slot-a1", rollback_up)

    def test_assign_aborts_on_unknown_state_or_missing_compose_and_skips_docker_on_pre_runtime_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            initial_toml = (
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n'
                '[repos.app1]\nurl = "git@github.com:org/app1.git"\n\n'
                '[repos.app2]\nurl = "git@github.com:org/app2.git"\n\n'
                '[slots.a1]\nrepo = "app1"\nbranch = "main"\n'
            )
            cfg_path.write_text(initial_toml, encoding="utf-8")
            cfg = load_config(cfg_path)
            args = SimpleNamespace(slot="a1", worktree=None, repo="app2", branch="feat", force=True, allow_primary=False)

            # 1. Docker socket error containing "No such file or directory" -> "unknown" -> abort
            with patch.object(
                cli,
                "_run",
                return_value=subprocess.CompletedProcess(
                    ["docker"],
                    1,
                    "",
                    "unix:///var/run/docker.sock: No such file or directory",
                ),
            ):
                with self.assertRaises(SystemExit):
                    cli._cmd_assign(args, cfg)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), initial_toml)

            # 2. Existing running container without compose.yaml -> abort without touching container
            calls_no_compose: list[list[str]] = []

            def fake_running_no_compose(cmd, *, capture=False, check=True):
                calls_no_compose.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "true\n", "")

            with patch.object(cli, "_run", side_effect=fake_running_no_compose):
                with self.assertRaises(SystemExit):
                    cli._cmd_assign(args, cfg)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), initial_toml)
            self.assertEqual(len(calls_no_compose), 1)

            # 3. Pre-runtime failure (_write_compose fails) -> restores TOML without calling up or rm
            calls_pre_err: list[list[str]] = []

            def fake_absent(cmd, *, capture=False, check=True):
                calls_pre_err.append(cmd)
                if "inspect" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "Error: No such container")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                patch.object(cli, "_run", side_effect=fake_absent),
                patch.object(cli, "_write_compose", side_effect=OSError("disk full")),
            ):
                with self.assertRaises(OSError):
                    cli._cmd_assign(args, cfg)

            self.assertEqual(cfg_path.read_text(encoding="utf-8"), initial_toml)
            self.assertFalse(any("up" in c or "rm" in c for c in calls_pre_err))

    def test_assign_guards_occupied_slot_duplicate_worktree_primary_repo_and_expect_worktree(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            wt1 = root / "wt1"
            wt2 = root / "wt2"
            _init_git_repo(repo)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/1", str(wt1)], cwd=repo, check=True)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/2", str(wt2)], cwd=repo, check=True)

            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n'
                f'[slots.a1]\nworktree = "{wt1.resolve()}"\n\n'
                '[slots.a2]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)

            # 1. Occupied slot rejected without --force
            with self.assertRaises(SystemExit):
                cli._cmd_assign(
                    SimpleNamespace(slot="a1", worktree=str(wt2), repo=None, branch=None, force=False, allow_primary=False),
                    cfg,
                )

            # 2. Duplicate worktree across slots rejected
            with patch.object(
                cli,
                "_run",
                return_value=subprocess.CompletedProcess(["docker"], 1, "", "Error: No such container"),
            ):
                with self.assertRaises(SystemExit):
                    cli._cmd_assign(
                        SimpleNamespace(slot="a2", worktree=str(wt1), repo=None, branch=None, force=False, allow_primary=False),
                        cfg,
                    )

            # 3. Primary repo checkout rejected without --allow-primary
            with patch.object(
                cli,
                "_run",
                return_value=subprocess.CompletedProcess(["docker"], 1, "", "Error: No such container"),
            ):
                with self.assertRaises(SystemExit):
                    cli._cmd_assign(
                        SimpleNamespace(slot="a2", worktree=str(repo), repo=None, branch=None, force=False, allow_primary=False),
                        cfg,
                    )

            # 4. unassign --expect-worktree rejects mismatch and succeeds on match
            with self.assertRaises(SystemExit):
                cli._cmd_unassign(SimpleNamespace(slot="a1", expect_worktree=str(wt2)), cfg)

            with patch.object(
                cli,
                "_run",
                return_value=subprocess.CompletedProcess(["docker"], 1, "", "Error: No such container"),
            ):
                rc = cli._cmd_unassign(SimpleNamespace(slot="a1", expect_worktree=str(wt1)), cfg)
            self.assertEqual(rc, 0)
            self.assertIsNone(load_config(cfg_path).slots["a1"].worktree)

    def test_sync_llmtop_returns_nonzero_on_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            with (
                patch.object(
                    cli,
                    "sync_llmtop_transcripts",
                    return_value={"copied": 0, "skipped": 0, "collisions": 1, "slots_scanned": 1},
                ),
                patch.object(cli.shutil, "which", return_value=None),
            ):
                rc = cli._cmd_sync_llmtop(SimpleNamespace(no_scan=True), cfg)
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
