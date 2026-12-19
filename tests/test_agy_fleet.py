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
    resolve_llmyard_package,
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


class TestNetworkSubnet(unittest.TestCase):
    def _cfg(self, root: Path, extra: str) -> Path:
        cfg_path = root / "fleet.toml"
        cfg_path.write_text(
            f'[defaults]\nstate_dir = "{root / "st"}"\nllmyard_home = "{root / "none"}"\n{extra}\n[slots.a1]\n',
            encoding="utf-8",
        )
        return cfg_path

    def test_subnet_pins_default_network_and_unset_omits_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("agy_fleet.config.shutil.which", return_value=None):
                pinned = generate_compose(load_config(self._cfg(root, 'network_subnet = "10.200.1.0/24"')))
                plain = generate_compose(load_config(self._cfg(root, "")))
            self.assertIn('networks:\n  default:\n    ipam:\n      config:\n        - subnet: "10.200.1.0/24"\n', pinned)
            self.assertNotIn("networks:", plain)
            with patch("agy_fleet.config.shutil.which", return_value=None):
                mask = generate_compose(load_config(self._cfg(root, 'network_subnet = "10.200.1.0/255.255.255.0"')))
            self.assertIn('- subnet: "10.200.1.0/24"', mask)
            if shutil.which("docker"):
                proc = subprocess.run(
                    ["docker", "compose", "-p", "t16", "-f", "-", "config", "--format", "json"],
                    input=pinned, text=True, capture_output=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                net = json.loads(proc.stdout)["networks"]["default"]
                self.assertEqual(net["ipam"]["config"][0]["subnet"], "10.200.1.0/24")

    def test_invalid_subnet_rejected_at_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ("10.200.1.5/24", "not-a-net", "10.200.1.1", "10.200.1.0/30", "fd00::/64", "", "0.0.0.0/0", "8.8.8.0/24", "127.0.0.0/8", "169.254.0.0/16"):
                with self.assertRaisesRegex(ValueError, "network_subnet"):
                    load_config(self._cfg(Path(tmp), f'network_subnet = "{bad}"'))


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
            with patch("agy_fleet.config.shutil.which", return_value=None):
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


class TestSlotReadiness(unittest.TestCase):
    def test_ensure_slot_dirs_creates_private_inbox_outbox_and_guards_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "fleet.toml"
            state_root = root / "state"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{state_root}"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            cli._ensure_slot_dirs(cfg, ["a1"])

            slot_base = fleet_state_dir(cfg) / "slots" / "a1"
            for sub in ("antigravity-cli", "inbox", "outbox"):
                d = slot_base / sub
                self.assertTrue(d.is_dir())
                self.assertEqual(d.stat().st_mode & 0o777, 0o700)

            # Symlinked inbox must be rejected
            outside = root / "outside"
            outside.mkdir()
            (slot_base / "inbox").rmdir()
            (slot_base / "inbox").symlink_to(outside)
            with self.assertRaises(ValueError):
                cli._ensure_slot_dirs(cfg, ["a1"])

    def test_compose_mounts_inbox_outbox_mise_cache_and_llmyard_package(self) -> None:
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
            llmyard_home = root / "llmyard-home"
            (llmyard_home / "state").mkdir(parents=True)
            llmyard_pkg = root / "llmyard-pkg"
            (llmyard_pkg / "dist").mkdir(parents=True)
            (llmyard_pkg / "package.json").write_text(
                '{"name":"llmyard","bin":"dist/cli.js"}\n', encoding="utf-8"
            )
            (llmyard_pkg / "dist" / "cli.js").write_text("// cli\n", encoding="utf-8")
            agy_bin = root / "agy"
            agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            # Note: compose tests inject llmyard_package="" or explicit path to avoid host PATH dependence.
            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n'
                f'agy_binary = "{agy_bin}"\n'
                f'llmyard_home = "{llmyard_home}"\n'
                f'llmyard_package = "{llmyard_pkg}"\n\n'
                f'[slots.a1]\nworktree = "{wt}"\n\n[slots.a2]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            with patch("agy_fleet.config.shutil.which", return_value=None):
                yaml_text = generate_compose(cfg)
            f_state = fleet_state_dir(cfg)
            self.assertIn(f'{f_state / "slots" / "a1" / "inbox"}:/home/dev/inbox:ro', yaml_text)
            self.assertIn(f'{f_state / "slots" / "a1" / "outbox"}:/home/dev/outbox:rw', yaml_text)
            # F1: no shared mise cache volume
            self.assertNotIn("agy-mise-cache", yaml_text)
            # F4: MISE_TRUSTED_CONFIG_PATHS set in slot env
            self.assertIn(f'MISE_TRUSTED_CONFIG_PATHS: "{wt.resolve()}"', yaml_text)
            # F5: LLMYARD_NODE pinned in slot env
            self.assertIn('LLMYARD_NODE: "24"', yaml_text)
            self.assertIn(f"{llmyard_pkg.resolve()}:/opt/llmyard:ro", yaml_text)
            self.assertIn(f"{llmyard_home}:{llmyard_home}:ro", yaml_text)

    def test_resolve_llmyard_package_autodiscovery_and_negative_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            (pkg / "dist").mkdir(parents=True)
            (pkg / "package.json").write_text(
                '{"name":"llmyard","bin":{"llmyard":"dist/cli.js"}}\n', encoding="utf-8"
            )
            cli_js = pkg / "dist" / "cli.js"
            cli_js.write_text("#!/usr/bin/env node\n", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (bin_dir / "llmyard").symlink_to(cli_js)

            with patch("agy_fleet.config.shutil.which", return_value=str(bin_dir / "llmyard")):
                self.assertEqual(resolve_llmyard_package(), pkg.resolve())
            with patch("agy_fleet.config.shutil.which", return_value=None):
                self.assertIsNone(resolve_llmyard_package())

            # F6 negative: wrapper script + unrelated ~/package.json -> must NOT mount
            home_like = root / "home"
            (home_like / ".local" / "bin").mkdir(parents=True)
            wrapper = home_like / ".local" / "bin" / "llmyard"
            wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
            (home_like / "package.json").write_text('{"name":"unrelated"}\n', encoding="utf-8")
            with patch("agy_fleet.config.shutil.which", return_value=str(wrapper)):
                self.assertIsNone(resolve_llmyard_package())

            # F6 negative: name == llmyard but missing bin entry file -> must NOT mount
            bad_pkg = root / "bad-pkg"
            bad_pkg.mkdir()
            (bad_pkg / "package.json").write_text(
                '{"name":"llmyard","bin":"dist/missing.js"}\n', encoding="utf-8"
            )
            self.assertIsNone(resolve_llmyard_package(str(bad_pkg)))

    def test_detect_worktree_toolchain_variants_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            wt_mise = root / "wt-mise"
            wt_mise.mkdir()
            (wt_mise / "mise.toml").write_text('[tools]\nnode = "20"\n', encoding="utf-8")
            self.assertEqual(cli.detect_worktree_toolchain(wt_mise), ["mise", "install"])

            wt_tv = root / "wt-tv"
            wt_tv.mkdir()
            (wt_tv / ".tool-versions").write_text("python 3.12\n", encoding="utf-8")
            self.assertEqual(cli.detect_worktree_toolchain(wt_tv), ["mise", "install"])

            wt_nvm = root / "wt-nvm"
            wt_nvm.mkdir()
            (wt_nvm / ".nvmrc").write_text("# comment\nv20.11.0\n", encoding="utf-8")
            (wt_nvm / ".python-version").write_text("3.12.1\n", encoding="utf-8")
            self.assertEqual(
                cli.detect_worktree_toolchain(wt_nvm),
                ["mise", "use", "-g", "node@20.11.0", "python@3.12.1"],
            )

            # lts/* explicit mapping
            wt_lts = root / "wt-lts"
            wt_lts.mkdir()
            (wt_lts / ".nvmrc").write_text("lts/*\n", encoding="utf-8")
            self.assertEqual(cli.detect_worktree_toolchain(wt_lts), ["mise", "use", "-g", "node@lts"])

            # engines.node table-driven range & exact version cases
            wt_pkg = root / "wt-pkg"
            wt_pkg.mkdir()
            cases = [
                ("24.3.1", ["mise", "use", "-g", "node@24.3.1"]),
                ("v24.3.1", ["mise", "use", "-g", "node@24.3.1"]),
                ("^22.18.0 || >=24.0.0", ["mise", "use", "-g", "node@24"]),
                (">=22.18 <23 || >=24", ["mise", "use", "-g", "node@24"]),
                (">=18 <22.18", ["mise", "use", "-g", "node@18"]),
                ("~20.11.0", ["mise", "use", "-g", "node@20"]),
                ("garbage_secret_val", None),
            ]
            for raw_expr, expected_cmd in cases:
                (wt_pkg / "package.json").write_text(
                    json.dumps({"engines": {"node": raw_expr}}), encoding="utf-8"
                )
                self.assertEqual(
                    cli.detect_worktree_toolchain(wt_pkg),
                    expected_cmd,
                    f"engines.node={raw_expr!r}",
                )

            # FIFO version file reaches post-open fstat check and is refused without blocking
            wt_fifo = root / "wt-fifo"
            wt_fifo.mkdir()
            fifo_path = wt_fifo / ".nvmrc"
            os.mkfifo(fifo_path)
            import stat as stat_mod
            real_lstat = os.lstat
            fake_reg = os.stat_result((stat_mod.S_IFREG | 0o644, 0, 0, 1, 0, 0, 10, 0, 0, 0))
            with patch("agy_fleet.cli.os.lstat", side_effect=lambda p: fake_reg if Path(p) == fifo_path else real_lstat(p)):
                self.assertIsNone(cli.detect_worktree_toolchain(wt_fifo))

            # F3: symlinked version file refused
            wt_sym = root / "wt-sym"
            wt_sym.mkdir()
            secret = root / "secret"
            secret.write_text("3.12.0\n", encoding="utf-8")
            (wt_sym / ".python-version").symlink_to(secret)
            self.assertIsNone(cli.detect_worktree_toolchain(wt_sym))

            # F3: oversize version file refused without echoing content
            wt_big = root / "wt-big"
            wt_big.mkdir()
            (wt_big / ".nvmrc").write_text("SECRET_TOKEN_" + ("x" * 300), encoding="utf-8")
            self.assertIsNone(cli.detect_worktree_toolchain(wt_big))

            # F3: invalid version content refused without echoing content
            wt_bad = root / "wt-bad"
            wt_bad.mkdir()
            (wt_bad / ".python-version").write_text("https://user:ghp_secret@github.com", encoding="utf-8")
            import io
            from contextlib import redirect_stderr
            buf = io.StringIO()
            with redirect_stderr(buf):
                res = cli.detect_worktree_toolchain(wt_bad)
            self.assertIsNone(res)
            self.assertNotIn("ghp_secret", buf.getvalue())

    def test_assign_and_up_install_trusted_toolchain_and_llmyard_node(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            wt = root / "wt-a1"
            _init_git_repo(repo)
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/tc", str(wt)],
                cwd=repo,
                check=True,
            )
            (wt / "mise.toml").write_text('[tools]\nnode = "20"\n', encoding="utf-8")
            llmyard_pkg = root / "llmyard-pkg"
            (llmyard_pkg / "dist").mkdir(parents=True)
            (llmyard_pkg / "package.json").write_text(
                '{"name":"llmyard","bin":"dist/cli.js"}\n', encoding="utf-8"
            )
            (llmyard_pkg / "dist" / "cli.js").write_text("// cli\n", encoding="utf-8")

            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n'
                f'llmyard_package = "{llmyard_pkg}"\nllmyard_node = "24"\n\n[slots.a1]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            calls: list[list[str]] = []

            def fake_run(cmd, *, capture=False, check=True):
                calls.append(cmd)
                if "inspect" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "Error: No such container")
                if "exec" in cmd and "mise" in cmd and "install" in cmd and "node@24" not in cmd:
                    return subprocess.CompletedProcess(cmd, 1, "", "network error")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            args = SimpleNamespace(
                slot="a1", worktree=str(wt), repo=None, branch=None, force=False, allow_primary=False
            )
            with patch.object(cli, "_run", side_effect=fake_run):
                rc = cli._cmd_assign(args, cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(load_config(cfg_path).slots["a1"].worktree, str(wt.resolve()))
            # F4: MISE_TRUSTED_CONFIG_PATHS passed to exec
            self.assertTrue(
                any(
                    "exec" in c and f"MISE_TRUSTED_CONFIG_PATHS={wt.resolve()}" in c and "mise" in c
                    for c in calls
                )
            )
            # F5: pinned llmyard node installed on assign and up
            self.assertTrue(any("exec" in c and "node@24" in c for c in calls))
            # L1: safe.directory configured for main repo toplevel on assign
            main_repo_str = str(repo.resolve())
            self.assertTrue(
                any(
                    "exec" in c
                    and "git" in c
                    and "safe.directory" in c
                    and main_repo_str in c
                    and "*" not in c
                    for c in calls
                )
            )

            up_calls: list[list[str]] = []
            with patch.object(cli, "_run", side_effect=lambda c, **kw: (up_calls.append(c), subprocess.CompletedProcess(c, 0, "", ""))[1]):
                rc_up = cli._cmd_up(SimpleNamespace(slot="a1"), cfg)
            self.assertEqual(rc_up, 0)
            self.assertTrue(any("exec" in c and "node@24" in c for c in up_calls))
            # L1: safe.directory configured on up when worktree is assigned
            self.assertTrue(
                any(
                    "exec" in c
                    and "git" in c
                    and "safe.directory" in c
                    and main_repo_str in c
                    and "*" not in c
                    for c in up_calls
                )
            )

    def test_verify_pass_and_all_failure_modes_r2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            wt = root / "wt-a1"
            wt_other = root / "wt-other"
            _init_git_repo(repo)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/v1", str(wt)], cwd=repo, check=True)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/v2", str(wt_other)], cwd=repo, check=True)

            llmyard_home = root / "llmyard-home"
            (llmyard_home / "state").mkdir(parents=True)
            llmyard_pkg = root / "llmyard-pkg"
            (llmyard_pkg / "dist").mkdir(parents=True)
            (llmyard_pkg / "package.json").write_text(
                '{"name":"llmyard","bin":"dist/cli.js"}\n', encoding="utf-8"
            )
            (llmyard_pkg / "dist" / "cli.js").write_text("// cli\n", encoding="utf-8")
            agy_bin = root / "agy"
            agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n'
                f'agy_binary = "{agy_bin}"\n'
                f'llmyard_home = "{llmyard_home}"\n'
                f'llmyard_package = "{llmyard_pkg}"\n\n'
                f'[slots.a1]\nworktree = "{wt.resolve()}"\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            proj = compose_project_name(cfg_path)
            slot_base = fleet_state_dir(cfg) / "slots" / "a1"
            common_git = (repo / ".git").resolve()

            good_mounts = [
                {"Type": "volume", "Name": f"{proj}_agy-home-a1", "Destination": "/home/dev", "RW": True},
                {"Type": "bind", "Source": str(slot_base / "antigravity-cli"), "Destination": "/home/dev/.gemini/antigravity-cli", "RW": True},
                {"Type": "bind", "Source": str(slot_base / "inbox"), "Destination": "/home/dev/inbox", "RW": False},
                {"Type": "bind", "Source": str(slot_base / "outbox"), "Destination": "/home/dev/outbox", "RW": True},
                {"Type": "bind", "Source": str(agy_bin), "Destination": "/usr/local/bin/agy", "RW": False},
                {"Type": "bind", "Source": str(wt.resolve()), "Destination": str(wt.resolve()), "RW": True},
                {"Type": "bind", "Source": str(wt.resolve() / ".git"), "Destination": str(wt.resolve() / ".git"), "RW": False},
                {"Type": "bind", "Source": str(common_git), "Destination": str(common_git), "RW": False},
                {"Type": "bind", "Source": str(llmyard_home), "Destination": str(llmyard_home), "RW": False},
                {"Type": "bind", "Source": str(llmyard_pkg), "Destination": "/opt/llmyard", "RW": False},
            ]

            def make_inspect(state_running=True, mounts=None, env=None, host_cfg=None, rc=0, stdout_override=None):
                if stdout_override is not None:
                    return subprocess.CompletedProcess(["docker"], rc, stdout_override, "err" if rc else "")
                payload = [{
                    "State": {"Running": state_running},
                    "Config": {"Env": env or ["GIT_OPTIONAL_LOCKS=0"]},
                    "HostConfig": host_cfg or {"Privileged": False, "CapAdd": None, "Devices": None, "NetworkMode": "bridge", "PidMode": ""},
                    "Mounts": good_mounts if mounts is None else mounts,
                }]
                return subprocess.CompletedProcess(["docker"], rc, json.dumps(payload), "")

            import io
            from contextlib import redirect_stdout

            def run_verify(inspect_proc, exec_proc=None, slot="a1", worktree=str(wt), as_json=True):
                exec_cmds: list[list[str]] = []
                def _fake(cmd, *, capture=False, check=True):
                    if "inspect" in cmd:
                        self.assertIn("--type", cmd)
                        self.assertIn("container", cmd)
                        return inspect_proc
                    if "exec" in cmd:
                        exec_cmds.append(cmd)
                        return exec_proc or subprocess.CompletedProcess(cmd, 0, "", "")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                buf = io.StringIO()
                with patch.object(cli, "_run", side_effect=_fake), redirect_stdout(buf):
                    rc = cli._cmd_verify(SimpleNamespace(slot=slot, worktree=worktree, json=as_json), cfg)
                data = json.loads(buf.getvalue()) if as_json else buf.getvalue()
                return rc, data, exec_cmds

            def failed_names(data):
                return {c["name"] for c in data["checks"] if not c["passed"]}

            # 1. Pass + /bin/sh absolute path check
            rc, data, exec_cmds = run_verify(make_inspect())
            self.assertEqual(rc, 0)
            self.assertTrue(data["passed"])
            self.assertIn("/bin/sh", exec_cmds[0])

            # 2. Target mismatch
            rc, data, _ = run_verify(make_inspect(), worktree=str(wt_other))
            self.assertEqual(rc, 1)
            self.assertIn("target", failed_names(data))

            # 3. Invalid inspect JSON
            rc, data, _ = run_verify(make_inspect(stdout_override="{bad json"))
            self.assertEqual(rc, 1)
            self.assertIn("container", failed_names(data))

            # 4. Wrong source, wrong type, wrong volume name
            bad_src = [{**m, "Source": "/tmp/evil"} if m["Destination"] == "/home/dev/inbox" else m for m in good_mounts]
            rc, data, _ = run_verify(make_inspect(mounts=bad_src))
            self.assertEqual(rc, 1)
            self.assertIn("mounts", failed_names(data))

            bad_type = [{**m, "Type": "bind", "Source": "/tmp/x"} if m["Destination"] == "/home/dev" else m for m in good_mounts]
            rc, data, _ = run_verify(make_inspect(mounts=bad_type))
            self.assertEqual(rc, 1)
            self.assertIn("mounts", failed_names(data))

            bad_vol = [{**m, "Name": "other_vol"} if m["Destination"] == "/home/dev" else m for m in good_mounts]
            rc, data, _ = run_verify(make_inspect(mounts=bad_vol))
            self.assertEqual(rc, 1)
            self.assertIn("mounts", failed_names(data))

            # 5. F2: inspect Config.Env has token while exec probe reports clean -> FAIL credentials
            rc, data, _ = run_verify(make_inspect(env=["GH_TOKEN=ghp_123"]), exec_proc=subprocess.CompletedProcess(["docker"], 0, "", ""))
            self.assertEqual(rc, 1)
            self.assertIn("credentials", failed_names(data))

            # 6. HostConfig privileged -> FAIL security
            rc, data, _ = run_verify(make_inspect(host_cfg={"Privileged": True}))
            self.assertEqual(rc, 1)
            self.assertIn("security", failed_names(data))

            # 7. Unknown slot with --json still emits JSON and returns 1
            rc, data, _ = run_verify(make_inspect(), slot="unknown-slot")
            self.assertEqual(rc, 1)
            self.assertFalse(data["passed"])

            # 8. Docker missing (FileNotFoundError) with --json emits JSON and returns 1
            buf = io.StringIO()
            with patch.object(cli, "_run", side_effect=FileNotFoundError("docker")), redirect_stdout(buf):
                rc = cli._cmd_verify(SimpleNamespace(slot="a1", worktree=str(wt), json=True), cfg)
            self.assertEqual(rc, 1)
            self.assertFalse(json.loads(buf.getvalue())["passed"])

            # 9. Container not running -> container
            rc, data, _ = run_verify(make_inspect(state_running=False))
            self.assertEqual(rc, 1)
            self.assertIn("container", failed_names(data))

            # 10. docker inspect exits non-zero -> container
            rc, data, _ = run_verify(make_inspect(rc=1, stdout_override=""))
            self.assertEqual(rc, 1)
            self.assertIn("container", failed_names(data))

            # 11. RW flag mismatch on common .git -> mounts
            rw_git = [{**m, "RW": True} if m["Destination"] == str(common_git) else m for m in good_mounts]
            rc, data, _ = run_verify(make_inspect(mounts=rw_git))
            self.assertEqual(rc, 1)
            self.assertIn("mounts", failed_names(data))

            # 12. Unexpected extra mount -> mounts
            extra_mounts = [*good_mounts, {"Type": "bind", "Source": "/x", "Destination": "/home/dev/.ssh", "RW": False}]
            rc, data, _ = run_verify(make_inspect(mounts=extra_mounts))
            self.assertEqual(rc, 1)
            self.assertIn("mounts", failed_names(data))

            # 13. Missing required mount (/home/dev/inbox) -> mounts
            missing_inbox = [m for m in good_mounts if m["Destination"] != "/home/dev/inbox"]
            rc, data, _ = run_verify(make_inspect(mounts=missing_inbox))
            self.assertEqual(rc, 1)
            self.assertIn("mounts", failed_names(data))

            # 14. Home credential file found by exec probe -> credentials
            rc, data, _ = run_verify(
                make_inspect(),
                exec_proc=subprocess.CompletedProcess(["docker"], 1, " file:/home/dev/.git-credentials", ""),
            )
            self.assertEqual(rc, 1)
            self.assertIn("credentials", failed_names(data))

    def test_verify_ssh_askpass_and_git_config_credential_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            wt = root / "wt-a1"
            _init_git_repo(repo)
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat/v-cred", str(wt)], cwd=repo, check=True)

            llmyard_home = root / "llmyard-home"
            (llmyard_home / "state").mkdir(parents=True)
            agy_bin = root / "agy"
            agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            cfg_path = root / "fleet.toml"
            cfg_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n'
                f'agy_binary = "{agy_bin}"\n'
                f'llmyard_home = "{llmyard_home}"\n\n'
                f'[slots.a1]\nworktree = "{wt.resolve()}"\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            proj = compose_project_name(cfg_path)
            slot_base = fleet_state_dir(cfg) / "slots" / "a1"
            common_git = (repo / ".git").resolve()

            good_mounts = [
                {"Type": "volume", "Name": f"{proj}_agy-home-a1", "Destination": "/home/dev", "RW": True},
                {"Type": "bind", "Source": str(slot_base / "antigravity-cli"), "Destination": "/home/dev/.gemini/antigravity-cli", "RW": True},
                {"Type": "bind", "Source": str(slot_base / "inbox"), "Destination": "/home/dev/inbox", "RW": False},
                {"Type": "bind", "Source": str(slot_base / "outbox"), "Destination": "/home/dev/outbox", "RW": True},
                {"Type": "bind", "Source": str(agy_bin), "Destination": "/usr/local/bin/agy", "RW": False},
                {"Type": "bind", "Source": str(wt.resolve()), "Destination": str(wt.resolve()), "RW": True},
                {"Type": "bind", "Source": str(wt.resolve() / ".git"), "Destination": str(wt.resolve() / ".git"), "RW": False},
                {"Type": "bind", "Source": str(common_git), "Destination": str(common_git), "RW": False},
                {"Type": "bind", "Source": str(llmyard_home), "Destination": str(llmyard_home), "RW": False},
            ]

            import io
            import shutil
            from contextlib import redirect_stdout

            git_bin = shutil.which("git")
            pinned_path = f"{Path(git_bin).parent}:/usr/bin:/bin" if git_bin else "/usr/bin:/bin"

            def run_verify_with_home(fake_home: Path, env_list=None, path_override=None, probe_cwd=None):
                inspect_payload = [{
                    "State": {"Running": True},
                    "Config": {"Env": env_list if env_list is not None else ["GIT_OPTIONAL_LOCKS=0"]},
                    "HostConfig": {"Privileged": False, "CapAdd": None, "Devices": None, "NetworkMode": "bridge", "PidMode": ""},
                    "Mounts": good_mounts,
                }]
                inspect_proc = subprocess.CompletedProcess(["docker"], 0, json.dumps(inspect_payload), "")

                def _fake(cmd, *, capture=False, check=True):
                    if "inspect" in cmd:
                        return inspect_proc
                    if "exec" in cmd:
                        self.assertIn("/bin/sh", cmd)
                        probe_env = {
                            "HOME": str(fake_home),
                            "XDG_CONFIG_HOME": str(fake_home / ".config"),
                            "PATH": path_override if path_override is not None else pinned_path,
                        }
                        return subprocess.run(
                            ["/bin/sh", "-c", cli._CRED_PROBE_SCRIPT],
                            env=probe_env,
                            cwd=str(probe_cwd) if probe_cwd is not None else None,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                buf = io.StringIO()
                with (
                    patch.object(cli, "resolve_llmyard_package", return_value=None),
                    patch.object(cli, "_run", side_effect=_fake),
                    redirect_stdout(buf),
                ):
                    rc = cli._cmd_verify(SimpleNamespace(slot="a1", worktree=str(wt), json=True), cfg)
                raw = buf.getvalue()
                return rc, json.loads(raw), raw

            def cred_check(data):
                return next(c for c in data["checks"] if c["name"] == "credentials")

            # A. Env var families from docker inspect .Config.Env
            env_cases = [
                ("SSH_AUTH_SOCK", "/tmp/secret-agent-99.sock", "secret-agent-99"),
                ("GIT_ASKPASS", "/tmp/secret-git-askpass.sh", "secret-git-askpass"),
                ("SSH_ASKPASS", "/tmp/secret-ssh-askpass.sh", "secret-ssh-askpass"),
                ("GIT_SSH_COMMAND", "ssh -i /tmp/secret_ssh_key_val", "secret_ssh_key_val"),
                ("GIT_SSH", "/tmp/secret-git-ssh.sh", "secret-git-ssh"),
                ("GIT_CONFIG_COUNT", "1", None),
                ("GIT_CONFIG_KEY_0", "credential.helper", None),
                ("GIT_CONFIG_VALUE_0", "secret-store-val", "secret-store-val"),
                ("GIT_CONFIG_PARAMETERS", "'credential.helper=secret-param-val'", "secret-param-val"),
                ("GIT_CONFIG_GLOBAL", "/tmp/secret-global-cfg", "secret-global-cfg"),
                ("GIT_CONFIG_SYSTEM", "/tmp/secret-system-cfg", "secret-system-cfg"),
            ]
            for var_name, var_val, secret in env_cases:
                with self.subTest(env=var_name):
                    clean_home = root / f"home-env-{var_name}"
                    clean_home.mkdir()
                    rc, data, raw = run_verify_with_home(clean_home, env_list=[f"{var_name}={var_val}"])
                    self.assertEqual(rc, 1)
                    chk = cred_check(data)
                    self.assertFalse(chk["passed"])
                    self.assertIn(f"env:{var_name}", chk["detail"])
                    if secret:
                        self.assertNotIn(secret, raw)

            # B. ~/.ssh home probe cases
            with self.subTest(ssh="pem_key"):
                h = root / "home-pem"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "deploy_key").write_text(
                    "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET_KEY_BODY_XYZ\n-----END OPENSSH PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("SECRET_KEY_BODY_XYZ", raw)

            with self.subTest(ssh="pkcs8_key"):
                h = root / "home-pkcs8"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "custom.pem").write_text(
                    "-----BEGIN PRIVATE KEY-----\nSECRET_PKCS8_BODY\n-----END PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("SECRET_PKCS8_BODY", raw)

            with self.subTest(ssh="non_first_line_pem_key"):
                h = root / "home-nonfirst"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "prefixed.key").write_text(
                    "\n# comment\n-----BEGIN RSA PRIVATE KEY-----\nSECRET_NONFIRST\n-----END RSA PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("SECRET_NONFIRST", raw)

            with self.subTest(ssh="id_without_pub"):
                h = root / "home-id"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "id_ed25519").write_text("RAW_ID_SECRET_MATERIAL\n", encoding="utf-8")
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("RAW_ID_SECRET_MATERIAL", raw)

            with self.subTest(ssh="subdirectory_key"):
                h = root / "home-subdir"
                (h / ".ssh" / "keys").mkdir(parents=True)
                (h / ".ssh" / "keys" / "gh").write_text(
                    "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET_SUBDIR_KEY\n-----END OPENSSH PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("SECRET_SUBDIR_KEY", raw)

            with self.subTest(ssh="symlinked_key"):
                h = root / "home-symlink"
                (h / ".ssh").mkdir(parents=True)
                target = root / "outside_key"
                target.write_text(
                    "-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET_SYMLINK_KEY\n-----END OPENSSH PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
                (h / ".ssh" / "linked_key").symlink_to(target)
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("SECRET_SYMLINK_KEY", raw)

            with self.subTest(ssh="symlink_to_fifo_no_hang"):
                h = root / "home-fifo"
                (h / ".ssh").mkdir(parents=True)
                fifo_path = root / "test_fifo"
                os.mkfifo(fifo_path)
                (h / ".ssh" / "fifo_link").symlink_to(fifo_path)
                rc, data, _ = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertIn("nonregular", cred_check(data)["detail"])

            with self.subTest(ssh="symlink_to_dev_null"):
                h = root / "home-devnull"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "null_link").symlink_to(Path("/dev/null"))
                rc, data, _ = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertIn("nonregular", cred_check(data)["detail"])

            with self.subTest(ssh="unix_socket_in_ssh"):
                import socket as _socket

                with tempfile.TemporaryDirectory(dir="/tmp", prefix="af_") as sock_tmp:
                    h = Path(sock_tmp)
                    (h / ".ssh").mkdir(parents=True)
                    sock_path = h / ".ssh" / "a.sock"
                    srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                    try:
                        srv.bind(str(sock_path))
                        rc, data, _ = run_verify_with_home(h)
                        self.assertEqual(rc, 1)
                        self.assertFalse(cred_check(data)["passed"])
                        self.assertIn("nonregular", cred_check(data)["detail"])
                    finally:
                        srv.close()

            with self.subTest(ssh="spaces_and_newlines_filename"):
                h = root / "home-weird-name"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "my key\nname").write_text(
                    "-----BEGIN PRIVATE KEY-----\nSECRET_WEIRD_NAME\n-----END PRIVATE KEY-----\n",
                    encoding="utf-8",
                )
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertNotIn("SECRET_WEIRD_NAME", raw)

            if hasattr(os, "geteuid") and os.geteuid() != 0:
                with self.subTest(ssh="unreadable_file"):
                    h = root / "home-unreadable-file"
                    (h / ".ssh").mkdir(parents=True)
                    key_f = h / ".ssh" / "locked_key"
                    key_f.write_text("anything\n", encoding="utf-8")
                    key_f.chmod(0o000)
                    try:
                        rc, data, _ = run_verify_with_home(h)
                        self.assertEqual(rc, 1)
                        self.assertFalse(cred_check(data)["passed"])
                    finally:
                        key_f.chmod(0o600)

                with self.subTest(ssh="unreadable_dir"):
                    h = root / "home-unreadable-dir"
                    ssh_d = h / ".ssh"
                    ssh_d.mkdir(parents=True)
                    (ssh_d / "known_hosts").write_text("github.com ssh-ed25519 AAAA\n", encoding="utf-8")
                    ssh_d.chmod(0o000)
                    try:
                        rc, data, _ = run_verify_with_home(h)
                        self.assertEqual(rc, 1)
                        self.assertFalse(cred_check(data)["passed"])
                    finally:
                        ssh_d.chmod(0o700)

            with self.subTest(ssh="known_hosts_config_pub_clean"):
                h = root / "home-ssh-clean"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "known_hosts").write_text("github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5\n", encoding="utf-8")
                (h / ".ssh" / "config").write_text("Host github.com\n  User git\n", encoding="utf-8")
                (h / ".ssh" / "id_ed25519.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5 dev@host\n", encoding="utf-8")
                rc, data, _ = run_verify_with_home(h)
                self.assertEqual(rc, 0)
                self.assertTrue(cred_check(data)["passed"])

            # B2. ~/.ssh/config strict allowlist probe cases
            with self.subTest(sshconfig="clean_allowlist"):
                h = root / "home-sshcfg-clean"
                (h / ".ssh").mkdir(parents=True)
                (h / ".ssh" / "config").write_text(
                    "# comment\n   # indented comment\n\n   \t\n"
                    "Host gh github.com\n"
                    "  HostName github.com\n"
                    "\tUser git\n"
                    "  Port 22\n"
                    "  StrictHostKeyChecking accept-new\n"
                    "  UserKnownHostsFile ~/.ssh/known_hosts /etc/ssh/ssh_known_hosts\n"
                    "hOsT *\n"
                    "  uSeR dev_user+1\n",
                    encoding="utf-8",
                )
                rc, data, _ = run_verify_with_home(h)
                self.assertEqual(rc, 0)
                self.assertTrue(cred_check(data)["passed"])

            with self.subTest(sshconfig="disallowed_lines"):
                bad_cases = [
                    ("identityfile", b"IdentityFile /tmp/SECRET_ID_PATH\n", b"SECRET_ID_PATH"),
                    ("identityfile2", b"IdentityFile2 /tmp/SECRET_ID2_PATH\n", b"SECRET_ID2_PATH"),
                    ("identityagent", b"IdentityAgent /tmp/SECRET_AGENT_SOCK\n", b"SECRET_AGENT_SOCK"),
                    ("controlpath", b"ControlPath /tmp/SECRET_CTRL_SOCK\n", b"SECRET_CTRL_SOCK"),
                    ("controlmaster", b"ControlMaster no\n", None),
                    ("proxycommand", b"ProxyCommand ssh -W %h:%p SECRET_BASTION\n", b"SECRET_BASTION"),
                    ("pkcs11", b"PKCS11Provider /tmp/SECRET_PKCS11.so\n", b"SECRET_PKCS11"),
                    ("quoted_kw", b'"Host" SECRET_QKW\n', b"SECRET_QKW"),
                    ("quoted_val", b'Host "SECRET_QVAL"\n', b"SECRET_QVAL"),
                    ("eq_kw", b"Host=SECRET_EQ_KW\n", b"SECRET_EQ_KW"),
                    ("eq_val", b"User = SECRET_EQ_VAL\n", b"SECRET_EQ_VAL"),
                    ("leading_eq", b"=Host SECRET_LEAD_EQ\n", b"SECRET_LEAD_EQ"),
                    ("trailing_cr", b"Host SECRET_TRAIL_CR\r\n", b"SECRET_TRAIL_CR"),
                    ("cr_in_val", b"Host a\rSECRET_CR_VAL\n", b"SECRET_CR_VAL"),
                    ("leading_cr", b"\rHost SECRET_LEAD_CR\n", b"SECRET_LEAD_CR"),
                    ("include_plain", b"Include conf.d/SECRET_INC.conf\n", b"SECRET_INC"),
                    ("include_quoted", b'"Include" conf.d/SECRET_QINC.conf\n', b"SECRET_QINC"),
                    ("include_eq", b"=Include conf.d/SECRET_EQINC.conf\n", b"SECRET_EQINC"),
                    ("backslash", b"Host SECRET\\ BS\n", b"SECRET"),
                    ("tab_in_val", b"Host a\tSECRET_TAB_VAL\n", b"SECRET_TAB_VAL"),
                    ("double_space_in_val", b"Host a  SECRET_DBL_SP\n", b"SECRET_DBL_SP"),
                    ("unknown_kw", b"ForwardAgent SECRET_FWD\n", b"SECRET_FWD"),
                    ("empty_val", b"Host   \n", None),
                ]
                for cname, content, secret in bad_cases:
                    h = root / f"home-sshcfg-bad-{cname}"
                    (h / ".ssh").mkdir(parents=True)
                    (h / ".ssh" / "config").write_bytes(content)
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1, cname)
                    self.assertFalse(cred_check(data)["passed"], cname)
                    self.assertIn("sshconfig:unsupported", cred_check(data)["detail"], cname)
                    if secret is not None:
                        self.assertNotIn(secret.decode("utf-8"), raw, cname)

            with self.subTest(sshconfig="symlinked_config"):
                h = root / "home-sshcfg-symlink"
                (h / ".ssh").mkdir(parents=True)
                target = root / "clean_outside_SECRET_cfg"
                target.write_text("Host github.com\n  User git\n", encoding="utf-8")
                (h / ".ssh" / "config").symlink_to(target)
                rc, data, raw = run_verify_with_home(h)
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])
                self.assertIn("sshconfig:unreadable", cred_check(data)["detail"])
                self.assertNotIn("SECRET_cfg", raw)

            if hasattr(os, "geteuid") and os.geteuid() != 0:
                with self.subTest(sshconfig="unreadable_config"):
                    h = root / "home-sshcfg-unreadable"
                    (h / ".ssh").mkdir(parents=True)
                    cfg_f = h / ".ssh" / "config"
                    cfg_f.write_text("Host github.com\n  User git\n", encoding="utf-8")
                    cfg_f.chmod(0o000)
                    try:
                        rc, data, _ = run_verify_with_home(h)
                        self.assertEqual(rc, 1)
                        self.assertFalse(cred_check(data)["passed"])
                        self.assertIn("sshconfig:unreadable", cred_check(data)["detail"])
                    finally:
                        cfg_f.chmod(0o600)

            # C. git config probe cases
            if git_bin:
                with self.subTest(gitconfig="credential_helper"):
                    h = root / "home-cred-helper"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[credential]\n\thelper = !/tmp/secret-helper-script\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:credential.*", cred_check(data)["detail"])
                    self.assertNotIn("secret-helper-script", raw)

                with self.subTest(gitconfig="credential_subsection_userinfo_and_space"):
                    h = root / "home-cred-sub-space"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[credential "https://u:SECRET_SUB_PASS q@example.com/"]\n\thelper = store\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:credential.*", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_SUB_PASS", raw)

                with self.subTest(gitconfig="multiline_value_spoof"):
                    h = root / "home-multiline"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[http]\n\tsslVerify = "true\\ncredential.helper=SECRET_MULTILINE"\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 0)
                    self.assertTrue(cred_check(data)["passed"])
                    self.assertNotIn("SECRET_MULTILINE", raw)

                with self.subTest(gitconfig="http_subsection_extraheader"):
                    h = root / "home-extraheader"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[http "https://u:SECRET_URL_PASS@github.com/"]\n\textraHeader = Authorization: Bearer SECRET_HDR_TOKEN\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:http.*.extraheader", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_HDR_TOKEN", raw)
                    self.assertNotIn("SECRET_URL_PASS", raw)

                with self.subTest(gitconfig="http_bare_extraheader"):
                    h = root / "home-bare-extraheader"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[http]\n\textraHeader = Authorization: Bearer SECRET_BARE_HDR\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:http.*.extraheader", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_BARE_HDR", raw)

                with self.subTest(gitconfig="insteadof_userinfo_in_subsection"):
                    h = root / "home-insteadof-bad"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[url "https://alice:SECRET_GIT_PASS@github.com/"]\n\tinsteadOf = https://github.com/\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("insteadof", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_GIT_PASS", raw)

                with self.subTest(gitconfig="insteadof_userinfo_in_value"):
                    h = root / "home-insteadof-val-bad"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[url "https://github.com/"]\n\tinsteadOf = https://alice:SECRET_VAL_PASS@github.com/\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("insteadof", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_VAL_PASS", raw)

                with self.subTest(gitconfig="pushinsteadof_userinfo"):
                    h = root / "home-pushinsteadof-bad"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[url "https://bob:SECRET_PUSH_PASS@gitlab.com/"]\n\tpushInsteadOf = https://gitlab.com/\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("pushinsteadof", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_PUSH_PASS", raw)

                with self.subTest(gitconfig="insteadof_clean"):
                    h = root / "home-insteadof-clean"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[url "https://github.com/"]\n\tinsteadOf = gh:\n',
                        encoding="utf-8",
                    )
                    rc, data, _ = run_verify_with_home(h)
                    self.assertEqual(rc, 0)
                    self.assertTrue(cred_check(data)["passed"])

                with self.subTest(gitconfig="sslverify_clean"):
                    h = root / "home-sslverify"
                    h.mkdir()
                    (h / ".gitconfig").write_text("[http]\n\tsslVerify = false\n", encoding="utf-8")
                    rc, data, _ = run_verify_with_home(h)
                    self.assertEqual(rc, 0)
                    self.assertTrue(cred_check(data)["passed"])

                with self.subTest(gitconfig="postbuffer_clean"):
                    h = root / "home-postbuffer"
                    h.mkdir()
                    (h / ".gitconfig").write_text("[http]\n\tpostBuffer = 524288000\n", encoding="utf-8")
                    rc, data, _ = run_verify_with_home(h)
                    self.assertEqual(rc, 0)
                    self.assertTrue(cred_check(data)["passed"])

                with self.subTest(gitconfig="http_sslkey"):
                    h = root / "home-http-sslkey"
                    h.mkdir()
                    (h / ".gitconfig").write_text("[http]\n\tsslKey = /tmp/SECRET_SSL_KEY.pem\n", encoding="utf-8")
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    detail = cred_check(data)["detail"]
                    self.assertIn("gitconfig:http.*.sslkey", detail)
                    self.assertEqual(detail.count("gitconfig:http.*.sslkey"), 1)
                    self.assertNotIn("SECRET_SSL_KEY", raw)

                with self.subTest(gitconfig="http_url_cookiefile"):
                    h = root / "home-http-cookiefile"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        '[http "https://u:SECRET_COOKIE_URL@github.com/"]\n\tcookieFile = /tmp/SECRET_COOKIES.txt\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:http.*.cookiefile", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_COOKIE_URL", raw)
                    self.assertNotIn("SECRET_COOKIES", raw)

                with self.subTest(gitconfig="http_proxy"):
                    h = root / "home-http-proxy"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[http]\n\tproxy = http://user:SECRET_HTTP_PROXY@proxy.internal:8080\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:http.*.proxy", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_HTTP_PROXY", raw)

                with self.subTest(gitconfig="https_proxy"):
                    h = root / "home-https-proxy"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[https]\n\tproxy = https://user:SECRET_HTTPS_PROXY@proxy.internal:8443\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:https.proxy", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_HTTPS_PROXY", raw)

                with self.subTest(gitconfig="core_gitproxy"):
                    h = root / "home-core-gitproxy"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[core]\n\tgitProxy = /tmp/SECRET_GITPROXY_CMD\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:core.gitproxy", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_GITPROXY_CMD", raw)

                with self.subTest(gitconfig="m1_0x1f_in_subsection"):
                    h = root / "home-http-0x1f"
                    h.mkdir()
                    (h / ".gitconfig").write_bytes(
                        b'[http "https://u:SECRET_1F\x1f"]\n\tsslKey = /tmp/SECRET_1F_KEY\n'
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:http.*.invalid", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_1F", raw)

                with self.subTest(gitconfig="m1_0x1f_sslverify_spoof"):
                    h = root / "home-http-0x1f-spoof"
                    h.mkdir()
                    (h / ".gitconfig").write_bytes(
                        b'[http "x.sslverify\x1fy"]\n\tsslKey = /tmp/SECRET_SPOOF_KEY\n'
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:http.*.sslkey", cred_check(data)["detail"])
                    self.assertNotIn("SECRET_SPOOF_KEY", raw)

                with self.subTest(gitconfig="include_path"):
                    h = root / "home-include"
                    h.mkdir()
                    inc_file = h / ".gitconfig.inc"
                    inc_file.write_text("[credential]\n\thelper = store-secret-via-include\n", encoding="utf-8")
                    (h / ".gitconfig").write_text(f"[include]\n\tpath = {inc_file}\n", encoding="utf-8")
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:credential.*", cred_check(data)["detail"])
                    self.assertNotIn("store-secret-via-include", raw)

                with self.subTest(gitconfig="includeIf_conditional"):
                    h = root / "home-includeif"
                    h.mkdir()
                    inc_file = h / ".c.inc"
                    inc_file.write_text("[credential]\n\thelper = store-secret-cond\n", encoding="utf-8")
                    (h / ".gitconfig").write_text(
                        f'[includeIf "hasconfig:remote.*.url:https://github.com/**"]\n\tpath = {inc_file}\n',
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:includeif.*", cred_check(data)["detail"])
                    self.assertNotIn("store-secret-cond", raw)

                with self.subTest(gitconfig="core_sshCommand"):
                    h = root / "home-core-sshcommand"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[core]\n\tsshCommand = ssh -i /tmp/secret_core_key\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:core.sshcommand", cred_check(data)["detail"])
                    self.assertNotIn("secret_core_key", raw)

                with self.subTest(gitconfig="core_askpass"):
                    h = root / "home-core-askpass"
                    h.mkdir()
                    (h / ".gitconfig").write_text(
                        "[core]\n\taskpass = /tmp/secret-askpass-helper\n",
                        encoding="utf-8",
                    )
                    rc, data, raw = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])
                    self.assertIn("gitconfig:core.askpass", cred_check(data)["detail"])
                    self.assertNotIn("secret-askpass-helper", raw)

                with self.subTest(gitconfig="malformed_fail_closed"):
                    h = root / "home-bad-gitconfig"
                    h.mkdir()
                    (h / ".gitconfig").write_text("[broken\n", encoding="utf-8")
                    rc, data, _ = run_verify_with_home(h)
                    self.assertEqual(rc, 1)
                    self.assertFalse(cred_check(data)["passed"])

            with self.subTest(gitconfig="git_missing_skips"):
                h = root / "home-nogit"
                h.mkdir()
                (h / ".gitconfig").write_text("[credential]\n\thelper = store\n", encoding="utf-8")
                empty_bin = root / "empty-bin"
                empty_bin.mkdir()
                rc, data, _ = run_verify_with_home(h, path_override=str(empty_bin))
                self.assertEqual(rc, 0)
                self.assertTrue(cred_check(data)["passed"])

            with self.subTest(gitconfig="git_rc1_with_stderr_fails_closed"):
                h = root / "home-shim-fail"
                h.mkdir()
                shim_bin = root / "shim-bin"
                shim_bin.mkdir()
                fake_git = shim_bin / "git"
                fake_git.write_text("#!/bin/sh\necho 'mise: git not installed' >&2\nexit 1\n", encoding="utf-8")
                fake_git.chmod(0o755)
                rc, data, _ = run_verify_with_home(h, path_override=f"{shim_bin}:/usr/bin:/bin")
                self.assertEqual(rc, 1)
                self.assertFalse(cred_check(data)["passed"])


class TestHeadlessRuns(unittest.TestCase):
    def _setup_verified_slot(self, root: Path):
        repo = root / "repo"
        wt = root / "wt-a1"
        _init_git_repo(repo)
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", "feat/h1", str(wt)],
            cwd=repo,
            check=True,
        )
        llmyard_home = root / "llmyard-home"
        (llmyard_home / "state").mkdir(parents=True)
        agy_bin = root / "agy"
        agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        cfg_path = root / "fleet.toml"
        cfg_path.write_text(
            f'[defaults]\nstate_dir = "{root / "state"}"\n'
            f'agy_binary = "{agy_bin}"\n'
            f'llmyard_home = "{llmyard_home}"\n\n'
            f'[slots.a1]\nworktree = "{wt.resolve()}"\n',
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        return cfg, wt

    def _synthetic_stream_lines(self, conv_id: str = "11111111-2222-3333-4444-555555555555") -> list[str]:
        return [
            json.dumps(
                {
                    "event": "init",
                    "conversation_id": conv_id,
                    "init": {
                        "cwd": "/work/wt-a1",
                        "tools": ["run_command", "view_file"],
                        "permission_mode": "auto",
                    },
                }
            )
            + "\n",
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conv_id,
                        "step_index": 0,
                        "state": "DONE",
                        "step_type": "user_input",
                    },
                }
            )
            + "\n",
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": "SUCCESS",
                        "response": "ok\n",
                        "duration_seconds": 1.25,
                        "num_turns": 1,
                        "usage": {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105},
                    },
                }
            )
            + "\n",
        ]

    def test_headless_run_argv_outbox_conversation_and_continue_last(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_text = "Fix $(whoami) and `uname -a` with 'quotes' and \"double\"\nline2\n"
            brief_file.write_text(brief_text, encoding="utf-8")

            conv_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            stream_lines = self._synthetic_stream_lines(conv_id)
            popen_calls: list[list[str]] = []

            class FakePopen:
                def __init__(self, cmd, **kwargs):
                    popen_calls.append(list(cmd))
                    self.stdout = iter(stream_lines)
                    self.returncode = 0

                def wait(self):
                    return self.returncode

            args1 = cli.parse_cli_args(
                [
                    "run",
                    "a1",
                    "--headless",
                    "--brief",
                    str(brief_file),
                    "--round",
                    "round-1",
                    "--",
                    "--model",
                    "gemini-4-hydrogen-medium",
                    "--dangerously-skip-permissions",
                ]
            )
            buf = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True) as mock_verify,
                patch.object(cli.subprocess, "Popen", side_effect=FakePopen),
                redirect_stdout(buf),
            ):
                rc1 = cli._cmd_run(args1, cfg)

            self.assertEqual(rc1, 0)
            mock_verify.assert_called_once_with(cfg, "a1")
            self.assertEqual(len(popen_calls), 1)
            cmd1 = popen_calls[0]
            self.assertIn("exec", cmd1)
            self.assertIn("-T", cmd1)
            self.assertNotIn("sh", cmd1)
            self.assertNotIn("-c", cmd1)
            agy_idx = cmd1.index("agy")
            self.assertEqual(
                cmd1[agy_idx:],
                [
                    "agy",
                    "-p",
                    brief_text,
                    "--output-format",
                    "stream-json",
                    "--model",
                    "gemini-4-hydrogen-medium",
                    "--dangerously-skip-permissions",
                ],
            )

            slot_dir = fleet_state_dir(cfg) / "slots" / "a1"
            self.assertEqual(
                (slot_dir / "inbox" / "round-1-brief.md").read_text(encoding="utf-8"),
                brief_text,
            )
            outbox_r1 = slot_dir / "outbox" / "round-1"
            self.assertEqual(
                (outbox_r1 / "stream.jsonl").read_text(encoding="utf-8"),
                "".join(stream_lines),
            )
            result1 = json.loads((outbox_r1 / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(result1["slot"], "a1")
            self.assertEqual(result1["round"], "round-1")
            self.assertEqual(result1["conversation_id"], conv_id)
            self.assertEqual(result1["exit_code"], 0)
            self.assertEqual(result1["status"], "SUCCESS")
            self.assertEqual(result1["response"], "ok\n")
            self.assertTrue(result1["started_at"])
            self.assertTrue(result1["finished_at"])
            self.assertEqual(
                (slot_dir / "outbox" / "conversation").read_text(encoding="utf-8").strip(),
                conv_id,
            )

            # Round 2: --continue-last reads outbox/conversation and passes --conversation
            brief2 = root / "brief2.md"
            brief2.write_text("Follow-up round\n", encoding="utf-8")
            args2 = cli.parse_cli_args(
                [
                    "run",
                    "a1",
                    "--headless",
                    "--brief",
                    str(brief2),
                    "--continue-last",
                    "--round",
                    "round-2",
                ]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=FakePopen),
                redirect_stdout(io.StringIO()),
            ):
                rc2 = cli._cmd_run(args2, cfg)
            self.assertEqual(rc2, 0)
            cmd2 = popen_calls[1]
            self.assertIn(f"--conversation={conv_id}", cmd2)

    def test_headless_exit_code_passthrough(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Run task\n", encoding="utf-8")
            stream_lines = self._synthetic_stream_lines()

            class FailingPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(stream_lines)
                    self.returncode = 42

                def wait(self):
                    return self.returncode

            args = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "r-fail"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=FailingPopen),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args, cfg)

            self.assertEqual(rc, 42)
            res = json.loads(
                (fleet_state_dir(cfg) / "slots" / "a1" / "outbox" / "r-fail" / "result.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(res["exit_code"], 42)

    def test_verify_gate_and_skip_verify_rules(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Task\n", encoding="utf-8")

            # 1. --skip-verify + --headless is rejected
            args_bad = cli.parse_cli_args(
                ["run", "a1", "--headless", "--skip-verify", "--brief", str(brief_file)]
            )
            err = io.StringIO()
            with (
                patch.object(cli, "_cmd_verify") as mock_verify,
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(err),
            ):
                rc = cli._cmd_run(args_bad, cfg)
            self.assertNotEqual(rc, 0)
            self.assertIn("--skip-verify", err.getvalue())
            mock_verify.assert_not_called()
            mock_popen.assert_not_called()

            # 2. Verify gate failure refuses headless run without launching Popen
            args_hl = cli.parse_cli_args(["run", "a1", "--headless", "--brief", str(brief_file)])
            err = io.StringIO()
            with (
                patch.object(cli, "_cmd_verify", return_value=1) as mock_verify,
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(err),
            ):
                rc = cli._cmd_run(args_hl, cfg)
            self.assertNotEqual(rc, 0)
            self.assertIn("verification failed", err.getvalue())
            mock_verify.assert_called_once()
            verify_ns = mock_verify.call_args[0][0]
            self.assertEqual(verify_ns.slot, "a1")
            self.assertEqual(Path(verify_ns.worktree).resolve(), Path(cfg.slots["a1"].worktree).resolve())
            self.assertFalse(verify_ns.json)
            mock_popen.assert_not_called()

            # 3. Interactive run refuses when verify fails, unless --skip-verify is passed
            args_int = cli.parse_cli_args(["run", "a1", "--", "--model", "m1"])
            with (
                patch.object(cli, "_cmd_verify", return_value=1),
                patch.object(cli.subprocess, "run") as mock_sub_run,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_int, cfg)
            self.assertNotEqual(rc, 0)
            mock_sub_run.assert_not_called()

            args_int_skip = cli.parse_cli_args(["run", "a1", "--skip-verify", "--", "--model", "m1"])
            with (
                patch.object(cli, "_cmd_verify") as mock_verify,
                patch.object(
                    cli.subprocess, "run", return_value=subprocess.CompletedProcess(["docker"], 0)
                ) as mock_sub_run,
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_int_skip, cfg)
            self.assertEqual(rc, 0)
            mock_verify.assert_not_called()
            mock_sub_run.assert_called_once()

    def test_headless_refuses_symlinked_outbox_paths_and_missing_continue_last(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Task\n", encoding="utf-8")
            cli._ensure_slot_dirs(cfg, ["a1"])
            outbox = fleet_state_dir(cfg) / "slots" / "a1" / "outbox"
            evil_dir = root / "evil"
            evil_dir.mkdir()
            evil_file = root / "evil.txt"
            evil_file.write_text("x", encoding="utf-8")

            # 1. --continue-last without outbox/conversation
            args_cl = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--continue-last"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_cl, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

            # 2. Symlinked outbox/conversation refused for --continue-last
            (outbox / "conversation").symlink_to(evil_file)
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_cl, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()
            (outbox / "conversation").unlink()

            # 3. Symlinked round dir refused
            (outbox / "sym-round").symlink_to(evil_dir)
            args_sym_dir = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "sym-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_sym_dir, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

            # 4. Symlinked stream.jsonl inside round dir refused
            rdir = outbox / "file-round"
            rdir.mkdir()
            (rdir / "stream.jsonl").symlink_to(evil_file)
            args_sym_file = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "file-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_sym_file, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

            # 5. Path-traversal round name refused
            args_bad_round = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "../escape"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_bad_round, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

            # 6. Symlinked result.json refused after stream and evil.txt untouched
            rdir2 = outbox / "res-sym-round"
            rdir2.mkdir()
            (rdir2 / "result.json").symlink_to(evil_file)
            stream_lines = self._synthetic_stream_lines()

            class OkPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(stream_lines)
                    self.returncode = 0

                def wait(self):
                    return 0

            args_res_sym = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "res-sym-round", "--overwrite"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=OkPopen),
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_res_sym, cfg)
            self.assertNotEqual(rc, 0)
            self.assertEqual(evil_file.read_text(encoding="utf-8"), "x")

    def test_run_argv_parsing_via_main_and_parse_cli_args(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            cfg_path = cfg.config_path
            brief_file = root / "brief.md"
            brief_file.write_text("Hello\n", encoding="utf-8")

            # 1. Interactive `run a1 -- --model m --dangerously-skip-permissions` via main()
            sub_calls: list[list[str]] = []

            def fake_sub_run(cmd, check=False):
                sub_calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0)

            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "run", side_effect=fake_sub_run),
            ):
                rc = cli.main(
                    [
                        "--config",
                        str(cfg_path),
                        "run",
                        "a1",
                        "--",
                        "--model",
                        "m",
                        "--dangerously-skip-permissions",
                    ]
                )
            self.assertEqual(rc, 0)
            agy_idx = sub_calls[0].index("agy")
            self.assertEqual(
                sub_calls[0][agy_idx:],
                ["agy", "--model", "m", "--dangerously-skip-permissions"],
            )

            # 2. Legacy `run a1 --model m` (no `--`) via main()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "run", side_effect=fake_sub_run),
            ):
                rc = cli.main(["--config", str(cfg_path), "run", "a1", "--model", "m"])
            self.assertEqual(rc, 0)
            agy_idx2 = sub_calls[1].index("agy")
            self.assertEqual(sub_calls[1][agy_idx2:], ["agy", "--model", "m"])

            # 3. Headless with options before `--` via main()
            stream_lines = self._synthetic_stream_lines()
            popen_calls: list[list[str]] = []

            class FakePopen:
                def __init__(self, cmd, **kwargs):
                    popen_calls.append(list(cmd))
                    self.stdout = iter(stream_lines)
                    self.returncode = 0

                def wait(self):
                    return 0

            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=FakePopen),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli.main(
                    [
                        "--config",
                        str(cfg_path),
                        "run",
                        "a1",
                        "--headless",
                        "--brief",
                        str(brief_file),
                        "--round",
                        "r-main",
                        "--",
                        "--model",
                        "m",
                    ]
                )
            self.assertEqual(rc, 0)
            p_agy_idx = popen_calls[0].index("agy")
            self.assertEqual(
                popen_calls[0][p_agy_idx:],
                ["agy", "-p", "Hello\n", "--output-format", "stream-json", "--model", "m"],
            )

            # 4. Run-option-looking flags after `--` (e.g. `-- --round x --headless`) go to agy verbatim
            args_shadow = cli.parse_cli_args(
                ["run", "a1", "--", "--round", "x", "--headless", "--brief", "y"]
            )
            self.assertFalse(args_shadow.headless)
            self.assertIsNone(args_shadow.round)
            self.assertIsNone(args_shadow.brief)
            self.assertEqual(
                args_shadow.agy_args,
                ["--round", "x", "--headless", "--brief", "y"],
            )

    def test_m1_round_dir_swap_race_writes_nothing_to_symlink_target(self) -> None:
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Task\n", encoding="utf-8")
            cli._ensure_slot_dirs(cfg, ["a1"])
            outbox = fleet_state_dir(cfg) / "slots" / "a1" / "outbox"
            other_dir = root / "other-slot-outbox"
            other_dir.mkdir()
            stream_lines = self._synthetic_stream_lines()

            class RacingPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(stream_lines)
                    self.returncode = 0

                def wait(self):
                    # Simulate coder swapping round dir to a symlink before result.json is written
                    rdir = outbox / "race-round"
                    moved = outbox / "race-round-moved"
                    rdir.rename(moved)
                    rdir.symlink_to(other_dir)
                    return 0

            args = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "race-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=RacingPopen),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args, cfg)

            self.assertEqual(rc, 0)
            self.assertEqual(list(other_dir.iterdir()), [])
            self.assertTrue((outbox / "race-round-moved" / "result.json").is_file())

    def test_m2_conversation_id_validation_and_dash_prefix_rejected(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Task\n", encoding="utf-8")
            cli._ensure_slot_dirs(cfg, ["a1"])
            outbox = fleet_state_dir(cfg) / "slots" / "a1" / "outbox"

            # 1. Dash-prefixed --conversation on CLI
            args_cli = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--conversation=--evil-flag"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_cli, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

            # 2. Dash-prefixed id in outbox/conversation via --continue-last
            (outbox / "conversation").write_text("--dangerously-skip-permissions\n", encoding="utf-8")
            args_cl = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--continue-last"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_cl, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()
            (outbox / "conversation").unlink()

            # 3. Dash-prefixed id in stream.jsonl fails closed before writing outbox/conversation
            bad_stream = self._synthetic_stream_lines("--evil-stream-id")

            class BadStreamPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(bad_stream)
                    self.returncode = 0

                def kill(self):
                    pass

                def wait(self):
                    return 0

            args_stream = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "bad-cid-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=BadStreamPopen),
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_stream, cfg)
            self.assertNotEqual(rc, 0)
            self.assertFalse((outbox / "conversation").exists())

    def test_m1_m2_m3_fifo_round_names_and_existing_round_dir(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Task\n", encoding="utf-8")
            cli._ensure_slot_dirs(cfg, ["a1"])
            outbox = fleet_state_dir(cfg) / "slots" / "a1" / "outbox"

            # m1: FIFO at outbox/conversation must not block and must fail
            os.mkfifo(outbox / "conversation")
            args_fifo_conv = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--continue-last"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_fifo_conv, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()
            (outbox / "conversation").unlink()

            # m1: FIFO at stream.jsonl with --overwrite must not block and must fail
            fifo_rdir = outbox / "fifo-round"
            fifo_rdir.mkdir()
            os.mkfifo(fifo_rdir / "stream.jsonl")
            args_fifo_stream = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "fifo-round", "--overwrite"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_fifo_stream, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

            # m2: trailing newline and reserved name "conversation" rejected
            for bad_name in ("r\n", "conversation"):
                args_bad_name = cli.parse_cli_args(
                    ["run", "a1", "--headless", "--brief", str(brief_file), "--round", bad_name]
                )
                with (
                    patch.object(cli, "_verify_slot_before_run", return_value=True),
                    patch.object(cli.subprocess, "Popen") as mock_popen,
                    redirect_stderr(io.StringIO()),
                ):
                    rc = cli._cmd_run(args_bad_name, cfg)
                self.assertNotEqual(rc, 0)
                mock_popen.assert_not_called()

            # m3: existing round dir refused without --overwrite
            existing_rdir = outbox / "existing-round"
            existing_rdir.mkdir()
            args_exist = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "existing-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_exist, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()

    def test_m4_timeout_exception_keyboard_interrupt_and_signal_exit(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("Task\n", encoding="utf-8")
            cli._ensure_slot_dirs(cfg, ["a1"])
            outbox = fleet_state_dir(cfg) / "slots" / "a1" / "outbox"

            # 1. Negative return code (-15 = SIGTERM) -> 128 + 15 = 143
            stream_lines = self._synthetic_stream_lines()

            class SignalPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(stream_lines)
                    self.returncode = -15

                def wait(self):
                    return -15

            args_sig = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "sig-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=SignalPopen),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_sig, cfg)
            self.assertEqual(rc, 143)

            # 2. Exception during stream -> kills + waits child, writes result.json with status ERROR
            killed = []
            waited = []

            class ErrorStream:
                def __iter__(self):
                    raise OSError("disk full")

            class ErrorPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = ErrorStream()
                    self.returncode = None

                def kill(self):
                    killed.append(True)

                def wait(self):
                    waited.append(True)
                    return -9

            args_err = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "err-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen", side_effect=ErrorPopen),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_err, cfg)
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(killed), 1)
            self.assertEqual(len(waited), 1)
            err_res = json.loads((outbox / "err-round" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(err_res["status"], "ERROR")

            # 3. KeyboardInterrupt -> kills + waits child, writes result.json with status INTERRUPTED
            killed.clear()
            waited.clear()

            class InterruptStream:
                def __iter__(self):
                    raise KeyboardInterrupt()

            class InterruptPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = InterruptStream()
                    self.returncode = None

                def kill(self):
                    killed.append(True)

                def wait(self):
                    waited.append(True)
                    return -2

            args_int = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "int-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", return_value=subprocess.CompletedProcess(["docker"], 1, "", "")),
                patch.object(cli.subprocess, "Popen", side_effect=InterruptPopen),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_int, cfg)
            self.assertEqual(rc, 130)
            self.assertEqual(len(killed), 1)
            self.assertEqual(len(waited), 1)
            int_res = json.loads((outbox / "int-round" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(int_res["status"], "INTERRUPTED")

            # 4. --timeout kills hanging child and writes result.json
            import time as _time

            killed.clear()
            waited.clear()

            class SlowPopen:
                def __init__(self, cmd, **kwargs):
                    self._killed = False
                    self.returncode = -9

                @property
                def stdout(self):
                    while not self._killed:
                        _time.sleep(0.01)
                    return iter([])

                def kill(self):
                    self._killed = True
                    killed.append(True)

                def wait(self):
                    waited.append(True)
                    return -9

            args_to = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "to-round", "--timeout", "0.05"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", return_value=subprocess.CompletedProcess(["docker"], 1, "", "")),
                patch.object(cli.subprocess, "Popen", side_effect=SlowPopen),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_to, cfg)
            self.assertEqual(rc, 137)
            self.assertEqual(len(killed), 1)
            to_res = json.loads((outbox / "to-round" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(to_res["status"], "TIMEOUT")

    def test_n1_timeout_and_interrupt_stop_container_agy_and_n2_brief_staging_order(self) -> None:
        import io
        import time as _time
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, _ = self._setup_verified_slot(root)
            brief_file = root / "brief.md"
            brief_file.write_text("New brief\n", encoding="utf-8")
            cli._ensure_slot_dirs(cfg, ["a1"])
            slot_dir = fleet_state_dir(cfg) / "slots" / "a1"
            inbox = slot_dir / "inbox"
            outbox = slot_dir / "outbox"

            # n2: existing round dir refused -> earlier staged brief in inbox is untouched
            (outbox / "dup-round").mkdir()
            staged = inbox / "dup-round-brief.md"
            staged.write_text("Earlier brief\n", encoding="utf-8")
            args_dup = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "dup-round"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli.subprocess, "Popen") as mock_popen,
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_run(args_dup, cfg)
            self.assertNotEqual(rc, 0)
            mock_popen.assert_not_called()
            self.assertEqual(staged.read_text(encoding="utf-8"), "Earlier brief\n")

            # n1: timeout stops container agy with pkill -TERM then pkill -KILL in order, closes stdout
            run_cmds: list[list[str]] = []
            closed = []

            def fake_run(cmd, *, capture=False, check=True):
                run_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            class HangingStdout:
                def __init__(self):
                    self._closed = False

                def __iter__(self):
                    while not self._closed:
                        _time.sleep(0.01)
                    return iter([])

                def close(self):
                    self._closed = True
                    closed.append(True)

            class HangingPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = HangingStdout()
                    self.returncode = -9

                def kill(self):
                    pass

                def wait(self, timeout=None):
                    return -9

            args_to = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "n1-to", "--timeout", "0.05"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=fake_run),
                patch.object(cli.subprocess, "Popen", side_effect=HangingPopen),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_to, cfg)
            self.assertEqual(rc, 137)
            self.assertTrue(closed)
            self.assertEqual(len(run_cmds), 2)
            self.assertEqual(run_cmds[0][-5:], ["agy-slot-a1", "pkill", "-TERM", "-x", "agy"])
            self.assertEqual(run_cmds[1][-5:], ["agy-slot-a1", "pkill", "-KILL", "-x", "agy"])
            n1_res = json.loads((outbox / "n1-to" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(n1_res["status"], "TIMEOUT")

            # n1: KeyboardInterrupt also stops container agy with pkill -TERM then pkill -KILL
            run_cmds.clear()

            class InterruptStdout:
                def __iter__(self):
                    raise KeyboardInterrupt()

                def close(self):
                    pass

            class InterruptPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = InterruptStdout()
                    self.returncode = -2

                def kill(self):
                    pass

                def wait(self, timeout=None):
                    return -2

            args_int = cli.parse_cli_args(
                ["run", "a1", "--headless", "--brief", str(brief_file), "--round", "n1-int"]
            )
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=fake_run),
                patch.object(cli.subprocess, "Popen", side_effect=InterruptPopen),
                redirect_stdout(io.StringIO()),
            ):
                rc = cli._cmd_run(args_int, cfg)
            self.assertEqual(rc, 130)
            self.assertEqual(len(run_cmds), 2)
            self.assertEqual(run_cmds[0][-5:], ["agy-slot-a1", "pkill", "-TERM", "-x", "agy"])
            self.assertEqual(run_cmds[1][-5:], ["agy-slot-a1", "pkill", "-KILL", "-x", "agy"])
            int_res = json.loads((outbox / "n1-int" / "result.json").read_text(encoding="utf-8"))
            self.assertEqual(int_res["status"], "INTERRUPTED")


class TestRoundCommand(unittest.TestCase):
    def _setup_slot(self, root: Path):
        repo = root / "repo"
        wt = root / "wt-a1"
        _init_git_repo(repo)
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", "feat/r8", str(wt)],
            cwd=repo,
            check=True,
        )
        llmyard_home = root / "llmyard-home"
        (llmyard_home / "state").mkdir(parents=True)
        agy_bin = root / "agy"
        agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        cfg_path = root / "fleet.toml"
        cfg_path.write_text(
            f'[defaults]\nstate_dir = "{root / "state"}"\n'
            f'agy_binary = "{agy_bin}"\n'
            f'llmyard_home = "{llmyard_home}"\n\n'
            f'[slots.a1]\nworktree = "{wt.resolve()}"\n',
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        return cfg, wt

    def _stream_lines(self, conv_id: str = "11111111-2222-3333-4444-555555555555", status: str = "SUCCESS", response: str = "done\n"):
        return [
            json.dumps({"event": "init", "conversation_id": conv_id}) + "\n",
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conv_id,
                        "status": status,
                        "response": response,
                    },
                }
            )
            + "\n",
        ]

    def test_round_success_path_r1_r2_r2b_continue_last_and_fresh(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Implement feature X\n", encoding="utf-8")

            recorded_runs: list[tuple[list[str], str]] = []
            round_behavior = {"mode": "edit_r1"}

            def fake_run(cmd, *, capture=False, check=True, timeout=None):
                if "usage" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="tokens: 100\n", stderr="")
                if "top" in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            real_popen = subprocess.Popen

            class FakeAgyPopen:
                def __init__(self, cmd, **kwargs):
                    recorded_runs.append((list(cmd), round_behavior["mode"]))
                    mode = round_behavior["mode"]
                    if mode == "edit_r1":
                        (wt / "coder_file.txt").write_text("v1\n", encoding="utf-8")
                        self.stdout = iter(self._lines("conv-1111", "SUCCESS", "r1 ok\n"))
                        self.returncode = 0
                    elif mode == "fail_r2":
                        self.stdout = iter(self._lines("conv-1111", "ERROR", "r2 boom\n"))
                        self.returncode = 1
                    elif mode == "edit_r2b":
                        (wt / "coder_file.txt").write_text("v2\n", encoding="utf-8")
                        self.stdout = iter(self._lines("conv-1111", "SUCCESS", "r2b ok\n"))
                        self.returncode = 0
                    elif mode == "edit_r3":
                        (wt / "coder_file2.txt").write_text("v3\n", encoding="utf-8")
                        self.stdout = iter(self._lines("conv-2222", "SUCCESS", "r3 ok\n"))
                        self.returncode = 0

                def _lines(self, cid, status, resp):
                    return [
                        json.dumps({"event": "init", "conversation_id": cid}) + "\n",
                        json.dumps({"event": "result", "result": {"conversation_id": cid, "status": status, "response": resp}}) + "\n",
                    ]

                def wait(self, timeout=None):
                    return self.returncode

            def fake_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return FakeAgyPopen(cmd, **kwargs)

            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=fake_run),
                patch.object(cli.subprocess, "Popen", side_effect=fake_popen),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                # Round 1
                args1 = cli.parse_cli_args([
                    "round", "a1", "--worktree", str(wt), "--issue", "iss8", "--brief", str(brief),
                    "--reports", str(reports), "--", "--model", "m1",
                ])
                rc1 = cli._cmd_round(args1, cfg)
                self.assertEqual(rc1, 0)
                self.assertFalse(any(a.startswith("--conversation=") for a in recorded_runs[-1][0]))
                self.assertIn("--model", recorded_runs[-1][0])

                state1 = json.loads((reports / "iss8" / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state1["last_round_number"], 1)
                self.assertEqual(state1["prev_tree"], state1["base_tree"])
                sum1 = json.loads((reports / "iss8" / "iss8-r1" / "summary.json").read_text(encoding="utf-8"))
                self.assertTrue(sum1["passed"])
                self.assertEqual(
                    [s["name"] for s in sum1["steps"]],
                    [
                        "verify", "usage_before", "base_snapshot", "headless_run",
                        "result_check", "usage_after", "idle_check", "snapshot_and_diff",
                    ],
                )
                self.assertEqual(sum1["trees"]["base"], state1["base_tree"])
                self.assertEqual(sum1["trees"]["prev"], state1["base_tree"])
                self.assertNotEqual(sum1["trees"]["new"], state1["base_tree"])
                self.assertEqual((reports / "iss8" / "iss8-r1" / "response.md").read_text(encoding="utf-8"), "r1 ok\n")
                self.assertTrue((reports / "iss8" / "iss8-r1" / "result.json").is_file())
                self.assertIn("coder_file.txt", (reports / "iss8" / "iss8-r1" / "diff.patch").read_text(encoding="utf-8"))
                self.assertEqual((reports / "iss8" / "iss8-r1" / "usage-before.txt").read_text(encoding="utf-8"), "tokens: 100\n")

                # Mark r1 reviewed -> moves prev_tree
                args_rev = cli.parse_cli_args([
                    "round", "a1", "--worktree", str(wt), "--issue", "iss8", "--reports", str(reports),
                    "--mark-reviewed", "iss8-r1",
                ])
                self.assertEqual(cli._cmd_round(args_rev, cfg), 0)
                state_rev = json.loads((reports / "iss8" / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state_rev["prev_tree"], sum1["trees"]["new"])

                # Round 2 fails -> does not consume N, does not move prev_tree
                round_behavior["mode"] = "fail_r2"
                args2 = cli.parse_cli_args([
                    "round", "a1", "--worktree", str(wt), "--issue", "iss8", "--brief", str(brief),
                    "--reports", str(reports),
                ])
                err2 = io.StringIO()
                with redirect_stderr(err2):
                    rc2 = cli._cmd_round(args2, cfg)
                self.assertNotEqual(rc2, 0)
                self.assertIn("step=headless_run", err2.getvalue().strip().splitlines()[-1])
                self.assertIn("--conversation=conv-1111", recorded_runs[-1][0])
                state2 = json.loads((reports / "iss8" / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(state2["last_round_number"], 1)
                self.assertEqual(state2["prev_tree"], sum1["trees"]["new"])

                # Retry as iss8-r2b -> continues conversation, diffs against r1 new_tree
                round_behavior["mode"] = "edit_r2b"
                args2b = cli.parse_cli_args([
                    "round", "a1", "--worktree", str(wt), "--issue", "iss8", "--brief", str(brief),
                    "--reports", str(reports),
                ])
                rc2b = cli._cmd_round(args2b, cfg)
                self.assertEqual(rc2b, 0)
                self.assertIn("--conversation=conv-1111", recorded_runs[-1][0])
                sum2b = json.loads((reports / "iss8" / "iss8-r2b" / "summary.json").read_text(encoding="utf-8"))
                self.assertTrue(sum2b["passed"])
                diff2b = (reports / "iss8" / "iss8-r2b" / "diff.patch").read_text(encoding="utf-8")
                self.assertIn("-v1", diff2b)
                self.assertIn("+v2", diff2b)

                # Mark r2b reviewed before starting r3
                args_rev2b = cli.parse_cli_args([
                    "round", "a1", "--worktree", str(wt), "--issue", "iss8", "--reports", str(reports),
                    "--mark-reviewed", "iss8-r2b",
                ])
                self.assertEqual(cli._cmd_round(args_rev2b, cfg), 0)

                # Round 3 with --fresh -> does NOT pass --conversation
                round_behavior["mode"] = "edit_r3"
                args3 = cli.parse_cli_args([
                    "round", "a1", "--worktree", str(wt), "--issue", "iss8", "--brief", str(brief),
                    "--reports", str(reports), "--fresh",
                ])
                rc3 = cli._cmd_round(args3, cfg)
                self.assertEqual(rc3, 0)
                self.assertFalse(any(a.startswith("--conversation=") for a in recorded_runs[-1][0]))
                self.assertTrue((reports / "iss8" / "iss8-r3" / "summary.json").is_file())

    def test_round_failure_paths_and_idle_cleanup(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Do work\n", encoding="utf-8")

            # 1. Verify failure stops at verify
            args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issf", "--brief", str(brief), "--reports", str(reports)])
            err = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli, "_run_headless") as mock_headless,
                redirect_stderr(err),
            ):
                rc = cli._cmd_round(args, cfg)
            self.assertNotEqual(rc, 0)
            self.assertIn("step=verify", err.getvalue().strip().splitlines()[-1])
            mock_headless.assert_not_called()

            # 2. Idle check: leftovers -> pkill -> re-check passes; usage fails -> unavailable
            top_calls = {"n": 0}
            run_cmds: list[list[str]] = []

            def fake_run_pkill(cmd, *, capture=False, check=True, timeout=None):
                run_cmds.append(list(cmd))
                if "usage" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no usage")
                if "top" in cmd:
                    top_calls["n"] += 1
                    if top_calls["n"] == 1:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\ndev 42 1 0 00:00 ? 00:00:01 /usr/bin/node server.js\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            real_popen = subprocess.Popen

            class OkAgyPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(TestRoundCommand._stream_lines(self))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def ok_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return OkAgyPopen(cmd, **kwargs)

            err2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=fake_run_pkill),
                patch.object(cli.subprocess, "Popen", side_effect=ok_popen),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err2),
            ):
                rc2 = cli._cmd_round(args, cfg)
            self.assertEqual(rc2, 0)
            self.assertTrue(any(c[-6:] == ["pkill", "-u", "dev", "-x", "--", "node"] for c in run_cmds))
            self.assertFalse(any("pkill" in c and c[-1] == "sleep" for c in run_cmds))
            self.assertEqual((reports / "issf" / "issf-r1b" / "usage-before.txt").read_text(encoding="utf-8"), "unavailable")
            self.assertEqual((reports / "issf" / "issf-r1b" / "usage-after.txt").read_text(encoding="utf-8"), "unavailable")
            sum_r1b = json.loads((reports / "issf" / "issf-r1b" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum_r1b["usage_after"], "unavailable")

            # 3. Idle check: pkill doesn't clear -> restart -> still not idle -> fails step=idle_check
            run_cmds2: list[list[str]] = []

            def fake_run_restart_fail(cmd, *, capture=False, check=True, timeout=None):
                run_cmds2.append(list(cmd))
                if "top" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\ndev 99 1 0 00:00 ? 00:00:01 rogue\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            err3 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=fake_run_restart_fail),
                patch.object(cli.subprocess, "Popen", side_effect=ok_popen),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err3),
            ):
                rc3 = cli._cmd_round(args, cfg)
            self.assertNotEqual(rc3, 0)
            self.assertIn("step=idle_check", err3.getvalue().strip().splitlines()[-1])
            self.assertTrue(any("restart" in c for c in run_cmds2))

    def test_round_mark_reviewed_and_path_guards(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            # Inside worktree refused
            args_wt = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issg", "--brief", str(brief), "--reports", str(wt / "rep")])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_wt, cfg), 0)

            # Inside slot outbox refused
            outbox = cli.fleet_state_dir(cfg) / "slots" / "a1" / "outbox"
            args_ob = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issg", "--brief", str(brief), "--reports", str(outbox / "rep")])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_ob, cfg), 0)

            # Symlinked reports dir refused
            real_rep = root / "real_rep"
            real_rep.mkdir()
            sym_rep = root / "sym_rep"
            sym_rep.symlink_to(real_rep)
            args_sym = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issg", "--brief", str(brief), "--reports", str(sym_rep)])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_sym, cfg), 0)

            # Mark reviewed refuses missing or failed round
            args_mr = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issg", "--reports", str(real_rep), "--mark-reviewed", "issg-r1"])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_mr, cfg), 0)

            # Inside slot inbox refused
            inbox = cli.fleet_state_dir(cfg) / "slots" / "a1" / "inbox"
            args_ib = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issg", "--brief", str(brief), "--reports", str(inbox / "rep")])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_ib, cfg), 0)

            # Symlinked issue dir and state.json refused
            issue_dir = real_rep / "iss_sym"
            target_dir = root / "target_dir"
            target_dir.mkdir()
            issue_dir.symlink_to(target_dir)
            args_sym_iss = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_sym", "--brief", str(brief), "--reports", str(real_rep)])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_sym_iss, cfg), 0)

            iss_state_sym = real_rep / "iss_st"
            iss_state_sym.mkdir()
            (iss_state_sym / "state.json").symlink_to(root / "nonexistent")
            args_sym_st = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_st", "--brief", str(brief), "--reports", str(real_rep)])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_sym_st, cfg), 0)

    def test_round_result_check_timeout_restart_pass_snapshot_err_and_no_wt_writes(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            real_popen = subprocess.Popen

            # 1. result_check fail (headless exits 0 but status == ERROR)
            class ErrStatusAgyPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(TestRoundCommand._stream_lines(self, status="ERROR", response="bad\n"))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def err_status_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return ErrStatusAgyPopen(cmd, **kwargs)

            def idle_run(cmd, *, capture=False, check=True, timeout=None):
                if "top" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "isse", "--brief", str(brief), "--reports", str(reports)])
            err1 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli.subprocess, "Popen", side_effect=err_status_popen),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err1),
            ):
                rc1 = cli._cmd_round(args, cfg)
            self.assertNotEqual(rc1, 0)
            self.assertIn("step=result_check", err1.getvalue().strip().splitlines()[-1])
            self.assertEqual((reports / "isse" / "isse-r1" / "response.md").read_text(encoding="utf-8"), "bad\n")

            # Mark reviewed refuses failed round isse-r1
            args_mr_fail = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "isse", "--reports", str(reports), "--mark-reviewed", "isse-r1"])
            with redirect_stderr(io.StringIO()):
                self.assertNotEqual(cli._cmd_round(args_mr_fail, cfg), 0)

            # 2. Timeout status in headless_run (2nd consecutive failed round -> exit 3)
            err2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli, "_run_headless", return_value=124),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err2),
            ):
                rc2 = cli._cmd_round(args, cfg)
            self.assertEqual(rc2, 3)
            self.assertIn("step=headless_run", err2.getvalue().strip().splitlines()[-1])

            # 3. Idle check: pkill doesn't clear -> restart succeeds -> pass, plus no worktree writes
            args_pass = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "isse", "--brief", str(brief), "--reports", str(reports), "--override-stop"])
            top_n = {"n": 0}

            def restart_passes_run(cmd, *, capture=False, check=True, timeout=None):
                if "top" in cmd:
                    top_n["n"] += 1
                    if top_n["n"] <= 2:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\ndev 55 1 0 00:00 ? 00:00:01 stuck\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            class OkAgyPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(TestRoundCommand._stream_lines(self))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def ok_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return OkAgyPopen(cmd, **kwargs)

            wt_before = sorted(p.relative_to(wt).as_posix() for p in wt.rglob("*"))
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=restart_passes_run),
                patch.object(cli.subprocess, "Popen", side_effect=ok_popen),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc3 = cli._cmd_round(args_pass, cfg)
            self.assertEqual(rc3, 0)
            wt_after = sorted(p.relative_to(wt).as_posix() for p in wt.rglob("*"))
            self.assertEqual(wt_before, wt_after)
            sum3 = json.loads((reports / "isse" / "isse-r1c" / "summary.json").read_text(encoding="utf-8"))
            idle_step = [s for s in sum3["steps"] if s["name"] == "idle_check"][0]
            self.assertIn("restarted", idle_step["detail"])

            # 4. Snapshot error on step 8
            err4 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli.subprocess, "Popen", side_effect=ok_popen),
                patch.object(cli, "_snapshot_worktree_tree", side_effect=ValueError("git write-tree boom")),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err4),
            ):
                rc4 = cli._cmd_round(args, cfg)
            self.assertNotEqual(rc4, 0)
            self.assertIn("step=snapshot_and_diff", err4.getvalue().strip().splitlines()[-1])

    def test_round_interrupt_sigterm_and_leftover_dir_recovery(self) -> None:
        import io
        import os
        import signal
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            # 1. KeyboardInterrupt during verify -> records step=verify interrupted, exit 130
            args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issint", "--brief", str(brief), "--reports", str(reports)])
            err1 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", side_effect=KeyboardInterrupt),
                redirect_stderr(err1),
            ):
                rc1 = cli._cmd_round(args, cfg)
            self.assertEqual(rc1, 130)
            self.assertIn("step=verify", err1.getvalue().strip().splitlines()[-1])
            sum1 = json.loads((reports / "issint" / "issint-r1" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum1["failed_step"], "verify")
            self.assertEqual(sum1["steps"][0]["detail"], "interrupted")

            # 2. SIGTERM during usage_before -> handled as KeyboardInterrupt, exit 130, summary written
            def raise_sigterm(cmd, *, capture=False, check=True, timeout=None):
                os.kill(os.getpid(), signal.SIGTERM)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            err2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=raise_sigterm),
                redirect_stderr(err2),
            ):
                rc2 = cli._cmd_round(args, cfg)
            self.assertEqual(rc2, 130)
            self.assertIn("step=usage_before", err2.getvalue().strip().splitlines()[-1])
            sum2 = json.loads((reports / "issint" / "issint-r1b" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum2["failed_step"], "usage_before")

            # 3. Uncaught Exception in step -> _fail(step, <type>) without leaking message
            args_ov = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issint", "--brief", str(brief), "--reports", str(reports), "--override-stop"])
            err3 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", side_effect=RuntimeError("SECRET_TOKEN_XYZ")),
                redirect_stderr(err3),
            ):
                rc3 = cli._cmd_round(args_ov, cfg)
            self.assertNotEqual(rc3, 0)
            self.assertIn("step=verify", err3.getvalue().strip().splitlines()[-1])
            self.assertNotIn("SECRET_TOKEN_XYZ", err3.getvalue())
            sum3 = json.loads((reports / "issint" / "issint-r1c" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum3["steps"][0]["detail"], "RuntimeError")

            # 4. Leftover round dir on disk without state entry -> recorded as aborted, next suffix used
            (reports / "issint" / "issint-r1d").mkdir()
            err4 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                redirect_stderr(err4),
            ):
                rc4 = cli._cmd_round(args_ov, cfg)
            self.assertNotEqual(rc4, 0)
            state4 = json.loads((reports / "issint" / "state.json").read_text(encoding="utf-8"))
            round_names = [r["round"] for r in state4["rounds"]]
            self.assertIn("issint-r1d", round_names)
            self.assertIn("issint-r1e", round_names)
            aborted_entry = [r for r in state4["rounds"] if r["round"] == "issint-r1d"][0]
            self.assertEqual(aborted_entry["status"], "failed")
            self.assertEqual(aborted_entry["failed_step"], "aborted")

    def test_round_issue_lock_refuses_concurrent_and_mark_reviewed(self) -> None:
        import fcntl
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            issue_dir = reports / "issf2"
            issue_dir.mkdir(parents=True)
            lock_path = issue_dir / ".lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issf2", "--brief", str(brief), "--reports", str(reports)])
                err1 = io.StringIO()
                with redirect_stderr(err1):
                    rc1 = cli._cmd_round(args, cfg)
                self.assertNotEqual(rc1, 0)
                self.assertIn("already held", err1.getvalue().lower())

                args_mr = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issf2", "--reports", str(reports), "--mark-reviewed", "issf2-r1"])
                err2 = io.StringIO()
                with redirect_stderr(err2):
                    rc2 = cli._cmd_round(args_mr, cfg)
                self.assertNotEqual(rc2, 0)
                self.assertIn("already held", err2.getvalue().lower())
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_round_m1_conversation_from_state_and_m8_unknown_opt_error(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            # M8: unknown option without -- is an error
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm1", "--brief", str(brief), "--reports", str(reports), "--continuelast"])
                self.assertEqual(ctx.exception.code, 2)

            # M1: poison slot's shared outbox/conversation; round 2 must use state's conversation_id, not outbox/conversation
            outbox_dir = cli.fleet_state_dir(cfg) / "slots" / "a1" / "outbox"
            outbox_dir.mkdir(parents=True, exist_ok=True)
            (outbox_dir / "conversation").write_text("poisoned-other-issue-conv\n", encoding="utf-8")

            real_popen = subprocess.Popen
            seen_cmds: list[list[str]] = []

            class ConvAgyPopen:
                def __init__(self, cmd, **kwargs):
                    seen_cmds.append(list(cmd))
                    self.stdout = iter(TestRoundCommand._stream_lines(self, conv_id="state-conv-999"))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def conv_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return ConvAgyPopen(cmd, **kwargs)

            def idle_run(cmd, *, capture=False, check=True, timeout=None):
                if "top" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm1", "--brief", str(brief), "--reports", str(reports)])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli.subprocess, "Popen", side_effect=conv_popen),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli._cmd_round(args, cfg), 0)
                # Round 1 must NOT use poisoned outbox/conversation
                self.assertFalse(any(a.startswith("--conversation=") for a in seen_cmds[-1]))
                # Overwrite outbox/conversation again before round 2
                (outbox_dir / "conversation").write_text("poisoned-again\n", encoding="utf-8")
                self.assertEqual(cli._cmd_round(args, cfg), 0)
                # Round 2 must use state-conv-999, NOT poisoned-again
                self.assertIn("--conversation=state-conv-999", seen_cmds[-1])
                self.assertNotIn("--conversation=poisoned-again", seen_cmds[-1])

    def test_round_m2_state_dir_common_git_main_checkout_and_error_text(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")
            state_dir = cli.fleet_state_dir(cfg)
            main_repo = root / "repo"

            forbidden = [
                (state_dir / "slots" / "a1" / "antigravity-cli" / "rep", "state"),
                (main_repo / ".git" / "rep", "git"),
                (main_repo / "rep", "checkout"),
            ]
            for path, _label in forbidden:
                args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm2", "--brief", str(brief), "--reports", str(path)])
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli._cmd_round(args, cfg)
                self.assertNotEqual(rc, 0)
                self.assertIn("outside", err.getvalue().lower())
                self.assertFalse(path.exists())

    def test_round_m3_m4_m5_m6_m7_details(self) -> None:
        import hashlib
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            # M7: base_snapshot fail on git error
            args_bs_err = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issbserr", "--brief", str(brief), "--reports", str(reports)])
            err_bs = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")),
                patch.object(cli, "_snapshot_worktree_tree", side_effect=ValueError("git read-tree boom")),
                redirect_stderr(err_bs),
            ):
                rc_bs = cli._cmd_round(args_bs_err, cfg)
            self.assertNotEqual(rc_bs, 0)
            self.assertIn("step=base_snapshot", err_bs.getvalue().strip().splitlines()[-1])

            # M3 (re.escape, --, no sleep), M4 (binary/non-utf8 diff), M5 (usage timeout), M7 (real index hash)
            real_popen = subprocess.Popen
            wt_git_index = root / "repo" / ".git" / "worktrees" / "wt-a1" / "index"
            self.assertTrue(wt_git_index.is_file())
            index_hash_before = hashlib.sha256(wt_git_index.read_bytes()).hexdigest()
            pkill_cmds: list[list[str]] = []
            top_n = {"n": 0}

            def m3_m5_run(cmd, *, capture=False, check=True, timeout=None):
                if "usage" in cmd:
                    raise subprocess.TimeoutExpired(cmd, timeout or 60)
                if "pkill" in cmd:
                    pkill_cmds.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if "top" in cmd:
                    top_n["n"] += 1
                    if top_n["n"] == 1:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\ndev 12 1 0 00:00 ? 00:00:00 -bash\ndev 13 1 0 00:00 ? 00:00:00 node.js\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            class NonUtf8EditAgyPopen:
                def __init__(self, cmd, **kwargs):
                    (wt / "bin.dat").write_bytes(b"\xff\xfe\x00\x01")
                    self.stdout = iter(TestRoundCommand._stream_lines(self, conv_id="conv-m3"))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def m4_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return NonUtf8EditAgyPopen(cmd, **kwargs)

            args = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm3", "--brief", str(brief), "--reports", str(reports)])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=m3_m5_run),
                patch.object(cli.subprocess, "Popen", side_effect=m4_popen),
                redirect_stdout(io.StringIO()),
            ):
                rc_r1 = cli._cmd_round(args, cfg)
            self.assertEqual(rc_r1, 0)
            self.assertTrue(wt_git_index.is_file())
            index_hash_after = hashlib.sha256(wt_git_index.read_bytes()).hexdigest()
            self.assertEqual(index_hash_before, index_hash_after)
            self.assertTrue(any(c[-6:] == ["pkill", "-u", "dev", "-x", "--", r"\-bash"] for c in pkill_cmds))
            self.assertTrue(any(c[-6:] == ["pkill", "-u", "dev", "-x", "--", r"node\.js"] for c in pkill_cmds))
            self.assertFalse(any("sleep" in c[-1] for c in pkill_cmds))
            self.assertEqual((reports / "issm3" / "issm3-r1" / "usage-before.txt").read_text(encoding="utf-8"), "unavailable")
            self.assertIn(b"GIT binary patch", (reports / "issm3" / "issm3-r1" / "diff.patch").read_bytes())

            # Mark issm3-r1 reviewed before starting round 2
            args_mr1_ok = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm3", "--reports", str(reports), "--mark-reviewed", "issm3-r1"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli._cmd_round(args_mr1_ok, cfg), 0)

            # M6: round 2 passes, mark-reviewed r2, then refuse moving prev backwards to r1
            class Edit2AgyPopen:
                def __init__(self, cmd, **kwargs):
                    (wt / "f2.txt").write_text("two\n", encoding="utf-8")
                    self.stdout = iter(TestRoundCommand._stream_lines(self, conv_id="conv-m3"))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def edit2_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return Edit2AgyPopen(cmd, **kwargs)

            top_n["n"] = 0
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=m3_m5_run),
                patch.object(cli.subprocess, "Popen", side_effect=edit2_popen),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli._cmd_round(args, cfg), 0)

            args_mr2 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm3", "--reports", str(reports), "--mark-reviewed", "issm3-r2"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli._cmd_round(args_mr2, cfg), 0)

            # Moving prev backwards to issm3-r1 must be refused
            args_mr1 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "issm3", "--reports", str(reports), "--mark-reviewed", "issm3-r1"])
            err_back = io.StringIO()
            with redirect_stderr(err_back):
                rc_back = cli._cmd_round(args_mr1, cfg)
            self.assertNotEqual(rc_back, 0)
            self.assertIn("older", err_back.getvalue().lower())

    def test_round_o1_invalid_conv_id_and_o4_issue_dir_guard(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            # O4: <reports>/<issue> resolving to worktree (reports=root, issue=wt-a1) must be refused
            args_o4 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "wt-a1", "--brief", str(brief), "--reports", str(root)])
            err_o4 = io.StringIO()
            with redirect_stderr(err_o4):
                rc_o4 = cli._cmd_round(args_o4, cfg)
            self.assertNotEqual(rc_o4, 0)
            self.assertIn("outside", err_o4.getvalue().lower())

            # O1: invalid conversation_id in result.json -> stored as null, recorded in step detail;
            # next round without --fresh fails with message mentioning --fresh; --fresh succeeds.
            reports = root / "reports"
            state_dir = cli.fleet_state_dir(cfg)

            def fake_headless_bad_cid(h_args, _cfg, _agy_args):
                outbox_round = state_dir / "slots" / h_args.slot / "outbox" / h_args.round
                outbox_round.mkdir(parents=True, exist_ok=True)
                (outbox_round / "result.json").write_text(
                    json.dumps({
                        "slot": h_args.slot,
                        "round": h_args.round,
                        "conversation_id": "-bad-cid",
                        "exit_code": 0,
                        "status": "SUCCESS",
                        "response": "ok\n",
                    }),
                    encoding="utf-8",
                )
                return 0

            def idle_run(cmd, *, capture=False, check=True, timeout=None):
                if "top" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            args_r1 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "isso1", "--brief", str(brief), "--reports", str(reports)])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli, "_run_headless", side_effect=fake_headless_bad_cid),
                redirect_stdout(io.StringIO()),
            ):
                rc1 = cli._cmd_round(args_r1, cfg)
            self.assertEqual(rc1, 0)
            state1 = json.loads((reports / "isso1" / "state.json").read_text(encoding="utf-8"))
            self.assertIsNone(state1["rounds"][0]["conversation_id"])
            sum1 = json.loads((reports / "isso1" / "isso1-r1" / "summary.json").read_text(encoding="utf-8"))
            rc_step = [s for s in sum1["steps"] if s["name"] == "result_check"][0]
            self.assertIn("invalid conversation_id", rc_step["detail"])

            # Round 2 without --fresh must fail and tell user to pass --fresh
            err_r2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                redirect_stderr(err_r2),
            ):
                rc2 = cli._cmd_round(args_r1, cfg)
            self.assertNotEqual(rc2, 0)
            self.assertIn("step=headless_run", err_r2.getvalue().strip().splitlines()[-1])
            self.assertIn("--fresh", err_r2.getvalue())

            # Round 2 retry with --fresh succeeds
            args_fresh = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "isso1", "--brief", str(brief), "--reports", str(reports), "--fresh"])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli, "_run_headless", side_effect=fake_headless_bad_cid),
                redirect_stdout(io.StringIO()),
            ):
                rc2_fresh = cli._cmd_round(args_fresh, cfg)
            self.assertEqual(rc2_fresh, 0)

    def test_round_r4_failed_headless_and_result_check_run_idle_cleanup(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")
            state_dir = cli.fleet_state_dir(cfg)

            run_cmds: list[list[str]] = []
            top_n = {"n": 0}

            def cleanup_run(cmd, *, capture=False, check=True, timeout=None):
                run_cmds.append(list(cmd))
                if "usage" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="tokens: 50\n", stderr="")
                if "top" in cmd:
                    top_n["n"] += 1
                    if top_n["n"] % 2 == 1:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\ndev 42 1 0 00:00 ? 00:00:01 rogue\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            # 1. Timeout in headless_run still runs usage_after + idle_check
            args = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "issr4a",
                "--brief", str(brief), "--reports", str(reports),
            ])
            err1 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=cleanup_run),
                patch.object(cli, "_run_headless", return_value=124),
                redirect_stderr(err1),
            ):
                rc1 = cli._cmd_round(args, cfg)
            self.assertEqual(rc1, 124)
            self.assertIn("step=headless_run", err1.getvalue().strip().splitlines()[-1])
            self.assertTrue(any(c[-6:] == ["pkill", "-u", "dev", "-x", "--", "rogue"] for c in run_cmds))
            sum1 = json.loads((reports / "issr4a" / "issr4a-r1" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum1["failed_step"], "headless_run")
            self.assertEqual(sum1["usage_after"], "tokens: 50\n")
            step_names1 = [s["name"] for s in sum1["steps"]]
            self.assertIn("usage_after", step_names1)
            self.assertIn("idle_check", step_names1)

            # 2. result_check failure still runs usage_after + idle_check
            run_cmds.clear()

            def fake_headless_err_status(h_args, _cfg, _agy_args):
                outbox_round = state_dir / "slots" / h_args.slot / "outbox" / h_args.round
                outbox_round.mkdir(parents=True, exist_ok=True)
                (outbox_round / "result.json").write_text(
                    json.dumps({
                        "slot": h_args.slot,
                        "round": h_args.round,
                        "conversation_id": "conv-r4",
                        "exit_code": 0,
                        "status": "ERROR",
                        "response": "err\n",
                    }),
                    encoding="utf-8",
                )
                return 0

            args_rc = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "issr4b",
                "--brief", str(brief), "--reports", str(reports),
            ])
            err2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=cleanup_run),
                patch.object(cli, "_run_headless", side_effect=fake_headless_err_status),
                redirect_stderr(err2),
            ):
                rc2 = cli._cmd_round(args_rc, cfg)
            self.assertNotEqual(rc2, 0)
            self.assertIn("step=result_check", err2.getvalue().strip().splitlines()[-1])
            self.assertTrue(any(c[-6:] == ["pkill", "-u", "dev", "-x", "--", "rogue"] for c in run_cmds))
            sum2 = json.loads((reports / "issr4b" / "issr4b-r1" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sum2["failed_step"], "result_check")
            self.assertEqual(sum2["usage_after"], "tokens: 50\n")
            self.assertIn("idle_check", [s["name"] for s in sum2["steps"]])

    def test_round_r4_worktree_mismatch_and_slot_reassignment_refused(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            wt_other = root / "wt-other"
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/other", str(wt_other)],
                cwd=root / "repo",
                check=True,
            )
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            real_popen = subprocess.Popen

            class OkAgyPopen:
                def __init__(self, cmd, **kwargs):
                    self.stdout = iter(TestRoundCommand._stream_lines(self, conv_id="conv-wt"))
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            def ok_popen(cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    return real_popen(cmd, **kwargs)
                return OkAgyPopen(cmd, **kwargs)

            def idle_run(cmd, *, capture=False, check=True, timeout=None):
                if "top" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout="UID PID PPID C STIME TTY TIME CMD\ndev 1 0 0 00:00 ? 00:00:00 sleep infinity\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")

            # Round 1 succeeds and records worktree in state.json
            args1 = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "isswt",
                "--brief", str(brief), "--reports", str(reports),
            ])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                patch.object(cli, "_run", side_effect=idle_run),
                patch.object(cli.subprocess, "Popen", side_effect=ok_popen),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli._cmd_round(args1, cfg), 0)
            st = json.loads((reports / "isswt" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["worktree"], str(wt.resolve()))

            # Mismatched --worktree on round 2 -> refused with step=verify
            args_bad_wt = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt_other), "--issue", "isswt",
                "--brief", str(brief), "--reports", str(reports),
            ])
            err_bad_wt = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                redirect_stderr(err_bad_wt),
            ):
                self.assertNotEqual(cli._cmd_round(args_bad_wt, cfg), 0)
            self.assertIn("step=verify", err_bad_wt.getvalue().strip().splitlines()[-1])

            # Mismatched --worktree on --mark-reviewed -> refused with step=verify
            args_mr_bad = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt_other), "--issue", "isswt",
                "--reports", str(reports), "--mark-reviewed", "isswt-r1",
            ])
            err_mr_bad = io.StringIO()
            with redirect_stderr(err_mr_bad):
                self.assertNotEqual(cli._cmd_round(args_mr_bad, cfg), 0)
            self.assertIn("step=verify", err_mr_bad.getvalue().strip().splitlines()[-1])

            # Slot reassigned between rounds -> refused with step=verify
            cfg.slots["a1"].worktree = str(wt_other.resolve())
            err_reassigned = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=True),
                redirect_stderr(err_reassigned),
            ):
                self.assertNotEqual(cli._cmd_round(args1, cfg), 0)
            self.assertIn("step=verify", err_reassigned.getvalue().strip().splitlines()[-1])

    def test_round_r4_setup_errors_print_step_setup(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_slot(root)
            brief = root / "brief.md"
            brief.write_text("Brief\n", encoding="utf-8")

            # Reports inside worktree -> step=setup, no round dir created
            args_bad_rep = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "issset",
                "--brief", str(brief), "--reports", str(wt / "rep"),
            ])
            err1 = io.StringIO()
            with redirect_stderr(err1):
                rc1 = cli._cmd_round(args_bad_rep, cfg)
            self.assertNotEqual(rc1, 0)
            self.assertIn("step=setup", err1.getvalue().strip().splitlines()[-1])
            self.assertFalse((wt / "rep").exists())

            # Missing --brief -> step=setup, no round dir created
            reports = root / "reports"
            args_no_brief = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "issset",
                "--reports", str(reports),
            ])
            err2 = io.StringIO()
            with redirect_stderr(err2):
                rc2 = cli._cmd_round(args_no_brief, cfg)
            self.assertNotEqual(rc2, 0)
            self.assertIn("step=setup", err2.getvalue().strip().splitlines()[-1])
            self.assertFalse((reports / "issset" / "issset-r1").exists())


class TestReviewAndReleaseCommands(unittest.TestCase):
    def _setup_issue_env(self, root: Path, *, reviewer_toml: str = ""):
        repo = root / "repo"
        wt = root / "wt-a1"
        _init_git_repo(repo)
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", "feat/r13", str(wt)],
            cwd=repo,
            check=True,
        )
        llmyard_home = root / "llmyard-home"
        (llmyard_home / "state").mkdir(parents=True)
        agy_bin = root / "agy"
        agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        cfg_path = root / "fleet.toml"
        cfg_path.write_text(
            f'[defaults]\nstate_dir = "{root / "state"}"\n'
            f'agy_binary = "{agy_bin}"\n'
            f'llmyard_home = "{llmyard_home}"\n\n'
            f'[slots.a1]\nworktree = "{wt.resolve()}"\n'
            + reviewer_toml,
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        return cfg, wt

    def _snapshot(self, wt: Path) -> str:
        return cli._snapshot_worktree_tree(wt)

    def _seed_round_state(
        self,
        reports: Path,
        issue_id: str,
        wt: Path,
        base_tree: str,
        prev_tree: str,
        rounds: list[dict],
        *,
        last_round_number: int = 1,
    ) -> Path:
        issue_dir = reports / issue_id
        issue_dir.mkdir(parents=True, exist_ok=True)
        state = {
            "issue": issue_id,
            "slot": "a1",
            "worktree": str(wt.resolve()),
            "base_tree": base_tree,
            "prev_tree": prev_tree,
            "last_round_number": last_round_number,
            "rounds": rounds,
        }
        (issue_dir / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        for r in rounds:
            if r.get("status") == "passed":
                rdir = issue_dir / r["round"]
                rdir.mkdir(parents=True, exist_ok=True)
                (rdir / "summary.json").write_text(
                    json.dumps(
                        {
                            "issue": issue_id,
                            "slot": "a1",
                            "round": r["round"],
                            "passed": True,
                            "failed_step": None,
                            "steps": [{"name": "verify", "passed": True, "detail": "ok"}],
                            "trees": {"base": base_tree, "prev": prev_tree, "new": r["new_tree"]},
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                if not (rdir / "diff.patch").exists():
                    (rdir / "diff.patch").write_text("diff --git a/x b/x\n", encoding="utf-8")
                if isinstance(r.get("review"), dict) and not (rdir / "verdict.md").exists():
                    rv = r["review"]
                    (rdir / "verdict.md").write_text(
                        f"VERDICT: {rv.get('verdict', 'PASS')}\n"
                        f"COUNTS: blocker={rv.get('blocker', 0)} major={rv.get('major', 0)} minor={rv.get('minor', 0)}\n",
                        encoding="utf-8",
                    )
        return issue_dir

    def _sentinel_run(self, seen_git: list[list[str]] | None = None):
        real_run = subprocess.run

        def _guard(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                if seen_git is not None:
                    seen_git.append(list(cmd))
                return real_run(cmd, **kwargs)
            self.fail(f"Unexpected subprocess.run call: {cmd!r}")

        return _guard

    def _mock_reviewer_popen(
        self,
        handler,
    ):
        real_popen = subprocess.Popen

        class _FakeProc:
            def __init__(self, cmd, **kwargs):
                if cmd and cmd[0] == "git":
                    raise AssertionError("git should not use Popen here")
                self.pid = 424242
                self.returncode = 0
                self._handler = handler
                self._cmd = list(cmd)
                self._kwargs = dict(kwargs)
                self._timed_out = False

            def communicate(self, input=None, timeout=None):
                res = self._handler(self._cmd, self._kwargs, timeout, self._timed_out)
                if isinstance(res, BaseException):
                    self._timed_out = True
                    raise res
                rc, out, err = res
                self.returncode = rc
                return out, err

        def _popen_guard(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                return real_popen(cmd, **kwargs)
            return _FakeProc(cmd, **kwargs)

        return _popen_guard

    def _sentinel_popen(self):
        real_popen = subprocess.Popen

        def _guard(cmd, **kwargs):
            if cmd and cmd[0] == "git":
                return real_popen(cmd, **kwargs)
            self.fail(f"Unexpected subprocess.Popen call: {cmd!r}")

        return _guard

    def test_ac1_round_blocks_unreviewed_passed_but_allows_zero_change_and_failed(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_issue_env(root)
            reports = root / "reports"
            brief = root / "brief.md"
            brief.write_text("Do work\n", encoding="utf-8")

            base_tree = self._snapshot(wt)
            (wt / "changed.txt").write_text("v1\n", encoding="utf-8")
            new_tree = self._snapshot(wt)

            # Unreviewed passed round with new_tree != prev_tree -> blocked with step=setup
            self._seed_round_state(
                reports,
                "iss13",
                wt,
                base_tree,
                base_tree,
                [
                    {
                        "round": "iss13-r1",
                        "number": 1,
                        "attempt": 1,
                        "status": "passed",
                        "failed_step": None,
                        "new_tree": new_tree,
                        "conversation_id": "conv-1",
                    }
                ],
                last_round_number=1,
            )
            args = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "iss13",
                "--brief", str(brief), "--reports", str(reports),
            ])
            err = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False) as mock_verify,
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(err),
            ):
                rc = cli._cmd_round(args, cfg)
            self.assertNotEqual(rc, 0)
            self.assertIn("step=setup", err.getvalue())
            self.assertIn("iss13-r1", err.getvalue())
            self.assertFalse((reports / "iss13" / "iss13-r2").exists())
            mock_verify.assert_not_called()

            # Zero-change passed round (new_tree == prev_tree) -> NOT blocked
            self._seed_round_state(
                reports,
                "iss13z",
                wt,
                base_tree,
                base_tree,
                [
                    {
                        "round": "iss13z-r1",
                        "number": 1,
                        "attempt": 1,
                        "status": "passed",
                        "failed_step": None,
                        "new_tree": base_tree,
                        "conversation_id": "conv-1",
                    }
                ],
                last_round_number=1,
            )
            args_z = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "iss13z",
                "--brief", str(brief), "--reports", str(reports),
            ])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()),
            ):
                cli._cmd_round(args_z, cfg)
            # Reached verify (not blocked at setup) and created iss13z-r2
            self.assertTrue((reports / "iss13z" / "iss13z-r2").exists())

            # Failed round after reviewed passed round -> NOT blocked
            self._seed_round_state(
                reports,
                "iss13f",
                wt,
                base_tree,
                new_tree,
                [
                    {
                        "round": "iss13f-r1",
                        "number": 1,
                        "attempt": 1,
                        "status": "passed",
                        "failed_step": None,
                        "new_tree": new_tree,
                        "conversation_id": "conv-1",
                    },
                    {
                        "round": "iss13f-r2",
                        "number": 2,
                        "attempt": 1,
                        "status": "failed",
                        "failed_step": "headless_run",
                        "new_tree": None,
                        "conversation_id": "conv-1",
                    },
                ],
                last_round_number=1,
            )
            args_f = cli.parse_cli_args([
                "round", "a1", "--worktree", str(wt), "--issue", "iss13f",
                "--brief", str(brief), "--reports", str(reports),
            ])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()),
            ):
                cli._cmd_round(args_f, cfg)
            self.assertTrue((reports / "iss13f" / "iss13f-r2b").exists())

    def test_ac2_ac3_review_success_and_custom_argv(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_issue_env(root)
            reports = root / "reports"
            ctx = root / "context.md"
            ctx.write_text("Issue 13 context\n", encoding="utf-8")

            base_tree = self._snapshot(wt)
            (wt / "f1.txt").write_text("hello\n", encoding="utf-8")
            r1_tree = self._snapshot(wt)

            issue_dir = self._seed_round_state(
                reports,
                "iss13",
                wt,
                base_tree,
                base_tree,
                [
                    {
                        "round": "iss13-r1",
                        "number": 1,
                        "attempt": 1,
                        "status": "passed",
                        "failed_step": None,
                        "new_tree": r1_tree,
                        "conversation_id": "conv-1",
                    }
                ],
                last_round_number=1,
            )

            seen_calls: list[tuple[list[str], dict]] = []

            def fake_reviewer_r1(cmd, kwargs, timeout, timed_out):
                seen_calls.append((list(cmd), dict(kwargs)))
                payload = {
                    "result": "VERDICT: FAIL\nCOUNTS: blocker=1 major=0 minor=2\n- B1: bug\n",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                    "total_cost_usd": 0.12,
                }
                return 0, json.dumps(payload), ""

            args1 = cli.parse_cli_args([
                "review", "--issue", "iss13", "--worktree", str(wt),
                "--reports", str(reports), "--context", str(ctx),
            ])
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(fake_reviewer_r1)),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc1 = cli._cmd_review(args1, cfg)
            self.assertEqual(rc1, 1)
            cmd1, kw1 = seen_calls[-1]
            self.assertEqual(cmd1[:-1], cli.DEFAULT_REVIEWER_ARGV)
            # The transcript must stay on disk for usage tools, in a new session.
            for flag in ("--no-session-persistence", "--continue", "--resume", "-c", "-r"):
                self.assertNotIn(flag, cmd1)
            self.assertEqual(Path(kw1["cwd"]).resolve(), wt.resolve())
            self.assertEqual(kw1["stdin"], subprocess.DEVNULL)
            self.assertTrue(kw1.get("start_new_session"))
            prompt1 = cmd1[-1]
            self.assertIn(str(ctx.resolve()), prompt1)
            self.assertIn(str(issue_dir / "iss13-r1" / "diff.patch"), prompt1)
            self.assertIn("read report files without following links", prompt1.lower())
            self.assertIn("Round 1 full review", prompt1)
            self.assertIn("VERDICT: PASS|FAIL", prompt1)
            self.assertIn("COUNTS: blocker=<n> major=<n> minor=<n>", prompt1)
            self.assertIn(
                "PASS if and only if blocker=0 and major=0; FAIL requires blocker+major>0",
                prompt1,
            )

            r1_dir = issue_dir / "iss13-r1"
            self.assertTrue((r1_dir / "review.json").is_file())
            self.assertTrue((r1_dir / "verdict.md").read_text(encoding="utf-8").startswith("VERDICT: FAIL"))
            usage1 = json.loads((r1_dir / "review-usage.json").read_text(encoding="utf-8"))
            self.assertEqual(usage1["total_cost_usd"], 0.12)
            self.assertEqual(usage1["usage"]["input_tokens"], 100)

            state1 = json.loads((issue_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state1["prev_tree"], r1_tree)
            self.assertEqual(
                state1["rounds"][0]["review"],
                {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 2},
            )

            # Running review again immediately -> nothing to review (step=setup, exit 2)
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_dup,
            ):
                rc_dup = cli._cmd_review(args1, cfg)
            self.assertEqual(rc_dup, 2)
            self.assertIn("step=setup", err_dup.getvalue())

            # Worktree mismatch refused (step=setup, exit 2)
            other_wt = root / "other-wt"
            other_wt.mkdir()
            args_bad_wt = cli.parse_cli_args([
                "review", "--issue", "iss13", "--worktree", str(other_wt),
                "--reports", str(reports), "--context", str(ctx),
            ])
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_wt,
            ):
                self.assertEqual(cli._cmd_review(args_bad_wt, cfg), 2)
            self.assertIn("step=setup", err_wt.getvalue())

            # Custom [reviewer] argv in fleet.toml + r2 includes previous verdict.md and delta scope
            cfg_custom_path = root / "fleet-custom.toml"
            cfg_custom_path.write_text(
                f'[defaults]\nstate_dir = "{root / "state"}"\n'
                f'[slots.a1]\nworktree = "{wt.resolve()}"\n'
                f'[reviewer]\nargv = ["my-reviewer", "--json"]\n',
                encoding="utf-8",
            )
            cfg_custom = load_config(cfg_custom_path)
            (wt / "f1.txt").write_text("fixed\n", encoding="utf-8")
            r2_tree = self._snapshot(wt)
            state1["rounds"].append({
                "round": "iss13-r2",
                "number": 2,
                "attempt": 1,
                "status": "passed",
                "failed_step": None,
                "new_tree": r2_tree,
                "conversation_id": "conv-1",
            })
            state1["last_round_number"] = 2
            (issue_dir / "state.json").write_text(json.dumps(state1, indent=2) + "\n", encoding="utf-8")
            r2_dir = issue_dir / "iss13-r2"
            r2_dir.mkdir()
            (r2_dir / "summary.json").write_text(
                json.dumps({
                    "issue": "iss13", "slot": "a1", "round": "iss13-r2",
                    "passed": True, "failed_step": None,
                    "steps": [{"name": "verify", "passed": True, "detail": "ok"}],
                    "trees": {"base": base_tree, "prev": r1_tree, "new": r2_tree},
                }),
                encoding="utf-8",
            )
            (r2_dir / "diff.patch").write_text("diff --git a/f1.txt b/f1.txt\n", encoding="utf-8")

            def fake_reviewer_r2(cmd, kwargs, timeout, timed_out):
                seen_calls.append((list(cmd), dict(kwargs)))
                return 0, json.dumps({"result": "VERDICT: PASS\nCOUNTS: blocker=0 major=0 minor=0\n"}), ""

            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(fake_reviewer_r2)),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc2 = cli._cmd_review(args1, cfg_custom)
            self.assertEqual(rc2, 0)
            cmd2, _ = seen_calls[-1]
            self.assertEqual(cmd2[:-1], ["my-reviewer", "--json"])
            self.assertIn(str(r1_dir / "verdict.md"), cmd2[-1])
            self.assertIn("delta", cmd2[-1].lower())
            self.assertIn("callers/usages", cmd2[-1].lower())

    def test_ac3_review_failure_modes_and_symlinks(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_issue_env(root)
            reports = root / "reports"
            ctx = root / "context.md"
            ctx.write_text("ctx\n", encoding="utf-8")

            base_tree = self._snapshot(wt)
            (wt / "f.txt").write_text("v1\n", encoding="utf-8")
            r1_tree = self._snapshot(wt)
            issue_dir = self._seed_round_state(
                reports, "issf", wt, base_tree, base_tree,
                [{
                    "round": "issf-r1", "number": 1, "attempt": 1,
                    "status": "passed", "failed_step": None, "new_tree": r1_tree,
                }],
            )
            args = cli.parse_cli_args([
                "review", "--issue", "issf", "--worktree", str(wt),
                "--reports", str(reports), "--context", str(ctx), "--timeout", "10",
            ])

            # 1. Non-zero exit
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (1, "err", "boom"))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())
            self.assertEqual(json.loads((issue_dir / "state.json").read_text())["prev_tree"], base_tree)

            # 2. Timeout -> kills process group (SIGTERM -> SIGKILL) and reports step=review
            killpg_calls: list[tuple[int, int]] = []

            def timeout_handler(cmd, kwargs, timeout, timed_out):
                if not timed_out:
                    raise subprocess.TimeoutExpired(cmd, timeout, output="partial")
                raise subprocess.TimeoutExpired(cmd, timeout)

            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(timeout_handler)),
                patch.object(cli.os, "killpg", side_effect=lambda pgid, sig: killpg_calls.append((pgid, sig))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())
            self.assertIn((424242, cli.signal.SIGTERM), killpg_calls)
            self.assertIn((424242, cli.signal.SIGKILL), killpg_calls)

            # Unknown issue -> fails step=setup without creating .lock dir/file (m7)
            args_unk = cli.parse_cli_args([
                "review", "--issue", "unknown_iss", "--worktree", str(wt),
                "--reports", str(reports), "--context", str(ctx),
            ])
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_unk,
            ):
                self.assertEqual(cli._cmd_review(args_unk, cfg), 2)
            self.assertIn("step=setup", err_unk.getvalue())
            self.assertFalse((reports / "unknown_iss").exists())

            # 2b. KeyboardInterrupt during communicate -> killpg SIGTERM then SIGKILL, exit 130, clean stderr, state unchanged (m5)
            killpg_int: list[tuple[int, int]] = []
            int_calls = {"n": 0}

            def interrupt_handler(cmd, kwargs, timeout, timed_out):
                int_calls["n"] += 1
                if int_calls["n"] == 1:
                    raise KeyboardInterrupt()
                raise subprocess.TimeoutExpired(cmd, timeout)

            err_int = io.StringIO()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(interrupt_handler)),
                patch.object(cli.os, "killpg", side_effect=lambda pgid, sig: killpg_int.append((pgid, sig))),
                redirect_stderr(err_int),
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 130)
            self.assertIn("Review failed: step=review (interrupted)", err_int.getvalue())
            self.assertIn((424242, cli.signal.SIGTERM), killpg_int)
            self.assertIn((424242, cli.signal.SIGKILL), killpg_int)
            self.assertEqual(json.loads((issue_dir / "state.json").read_text())["prev_tree"], base_tree)

            # 2c. SIGTERM/SIGHUP during communicate -> killpg SIGTERM/SIGKILL, handler restored, exit 130, state unchanged (m5)
            for sig_to_test in (cli.signal.SIGTERM, cli.signal.SIGHUP):
                killpg_sig: list[tuple[int, int]] = []
                sig_calls = {"n": 0}

                def sig_handler(cmd, kwargs, timeout, timed_out):
                    sig_calls["n"] += 1
                    if sig_calls["n"] == 1:
                        os.kill(os.getpid(), sig_to_test)
                    raise subprocess.TimeoutExpired(cmd, timeout)

                sentinel_sig = lambda _s, _f: None
                orig_sig = cli.signal.signal(sig_to_test, sentinel_sig)
                err_sig = io.StringIO()
                try:
                    with (
                        patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                        patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(sig_handler)),
                        patch.object(cli.os, "killpg", side_effect=lambda pgid, sig: killpg_sig.append((pgid, sig))),
                        redirect_stderr(err_sig),
                    ):
                        self.assertEqual(cli._cmd_review(args, cfg), 130)
                    self.assertIs(cli.signal.getsignal(sig_to_test), sentinel_sig)
                finally:
                    cli.signal.signal(sig_to_test, orig_sig)
                self.assertIn("Review failed: step=review (interrupted)", err_sig.getvalue())
                self.assertIn((424242, cli.signal.SIGTERM), killpg_sig)
                self.assertIn((424242, cli.signal.SIGKILL), killpg_sig)
                self.assertEqual(json.loads((issue_dir / "state.json").read_text())["prev_tree"], base_tree)

            # 3. Invalid JSON
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, "{not json", ""))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())

            # 4. Missing 'result'
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"usage": {}}), ""))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())

            # 5. Missing COUNTS
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: PASS\n"}), ""))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())

            # 6. PASS with blocker > 0
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: PASS\nCOUNTS: blocker=1 major=0 minor=0\n"}), ""))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())

            # 7. FAIL with blocker=0 and major=0 rejected (MINOR-5)
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: FAIL\nCOUNTS: blocker=0 major=0 minor=2\n"}), ""))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=review", err.getvalue())

            # 8. Invalid summary.json validated BEFORE spawning reviewer (MINOR-4)
            r1_dir = issue_dir / "issf-r1"
            orig_summary = (r1_dir / "summary.json").read_text(encoding="utf-8")
            (r1_dir / "summary.json").write_text(json.dumps({"round": "issf-r1", "passed": False}), encoding="utf-8")
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertIn("step=setup", err.getvalue())
            (r1_dir / "summary.json").write_text(orig_summary, encoding="utf-8")

            # 9. Symlinked verdict.md refused
            victim = root / "victim.txt"
            victim.write_text("keep\n", encoding="utf-8")
            (r1_dir / "verdict.md").symlink_to(victim)
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: PASS\nCOUNTS: blocker=0 major=0 minor=0\n"}), ""))),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")
            self.assertEqual(json.loads((issue_dir / "state.json").read_text())["prev_tree"], base_tree)

            # 10. Symlinked or missing previous verdict.md in r2 fails closed with step=setup (MINOR-3)
            (r1_dir / "verdict.md").unlink()
            (wt / "f.txt").write_text("v2\n", encoding="utf-8")
            r2_tree = self._snapshot(wt)
            iss_m3 = self._seed_round_state(
                reports, "issm3v", wt, base_tree, r1_tree,
                [
                    {"round": "issm3v-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": r1_tree, "review": {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 0}},
                    {"round": "issm3v-r2", "number": 2, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": r2_tree},
                ],
                last_round_number=2,
            )
            args_m3 = cli.parse_cli_args([
                "review", "--issue", "issm3v", "--worktree", str(wt),
                "--reports", str(reports), "--context", str(ctx),
            ])
            # Missing prior verdict.md -> step=setup, reviewer not called
            (iss_m3 / "issm3v-r1" / "verdict.md").unlink()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_m3,
            ):
                self.assertEqual(cli._cmd_review(args_m3, cfg), 2)
            self.assertIn("step=setup", err_m3.getvalue())
            # Symlinked prior verdict.md -> step=setup, reviewer not called
            (iss_m3 / "issm3v-r1" / "verdict.md").symlink_to(victim)
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_m3s,
            ):
                self.assertEqual(cli._cmd_review(args_m3, cfg), 2)
            self.assertIn("step=setup", err_m3s.getvalue())

            # 10b. Tampered round name in state.json -> step=setup "Invalid round name" even if reports/escape/verdict.md exists (m4)
            (reports / "escape").mkdir(exist_ok=True)
            (reports / "escape" / "verdict.md").write_text("VERDICT: PASS\nCOUNTS: blocker=0 major=0 minor=0\n", encoding="utf-8")
            st_m3 = json.loads((iss_m3 / "state.json").read_text())
            st_m3["rounds"][0]["round"] = "../escape"
            (iss_m3 / "state.json").write_text(json.dumps(st_m3, indent=2) + "\n", encoding="utf-8")
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_m4,
            ):
                self.assertEqual(cli._cmd_review(args_m3, cfg), 2)
            self.assertIn("step=setup", err_m4.getvalue())
            self.assertIn("Invalid round name", err_m4.getvalue())

            # 10c. _sigterm_as_keyboard_interrupt: SIG_IGN preserved and getsignal/signal returning None not restored
            orig_hup = cli.signal.signal(cli.signal.SIGHUP, cli.signal.SIG_IGN)
            try:
                with cli._sigterm_as_keyboard_interrupt(include_sighup=True):
                    self.assertIs(cli.signal.getsignal(cli.signal.SIGHUP), cli.signal.SIG_IGN)
                self.assertIs(cli.signal.getsignal(cli.signal.SIGHUP), cli.signal.SIG_IGN)
            finally:
                cli.signal.signal(cli.signal.SIGHUP, orig_hup)

            with (
                patch.object(cli.signal, "getsignal", return_value=None),
                patch.object(cli.signal, "signal", return_value=None) as mock_sig,
            ):
                with cli._sigterm_as_keyboard_interrupt(include_sighup=True):
                    pass
            # Installed twice (SIGTERM, SIGHUP), restored zero times because prev was None
            self.assertEqual(mock_sig.call_count, 2)

            # 11. Symlinked round dir refused
            shutil.rmtree(r1_dir)
            real_target = root / "real_target"
            real_target.mkdir()
            r1_dir.symlink_to(real_target)
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cli._cmd_review(args, cfg), 2)

    def test_ac4_stop_rules_review_and_round(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_issue_env(root)
            reports = root / "reports"
            ctx = root / "context.md"
            ctx.write_text("ctx\n", encoding="utf-8")

            base_tree = self._snapshot(wt)
            (wt / "a.txt").write_text("1\n", encoding="utf-8")
            t1 = self._snapshot(wt)
            (wt / "a.txt").write_text("2\n", encoding="utf-8")
            t2 = self._snapshot(wt)
            (wt / "a.txt").write_text("3\n", encoding="utf-8")
            t3 = self._snapshot(wt)

            # 1. 3 reviewed rounds without PASS -> STOP exit 3
            self._seed_round_state(
                reports, "iss_s1", wt, base_tree, t2,
                [
                    {"round": "iss_s1-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t1, "review": {"verdict": "FAIL", "blocker": 3, "major": 0, "minor": 0}},
                    {"round": "iss_s1-r2", "number": 2, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t2, "review": {"verdict": "FAIL", "blocker": 2, "major": 0, "minor": 0}},
                    {"round": "iss_s1-r3", "number": 3, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t3},
                ],
                last_round_number=3,
            )
            args1 = cli.parse_cli_args(["review", "--issue", "iss_s1", "--worktree", str(wt), "--reports", str(reports), "--context", str(ctx)])
            out1 = io.StringIO()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: FAIL\nCOUNTS: blocker=1 major=0 minor=0\n"}), ""))),
                redirect_stdout(out1),
                redirect_stderr(io.StringIO()),
            ):
                rc1 = cli._cmd_review(args1, cfg)
            self.assertEqual(rc1, 3)
            self.assertIn("STOP: 3 reviewed rounds without PASS", out1.getvalue())

            # 1b. round also stops with exit 3 on 3 reviewed FAILs without creating round dir (MAJOR-1)
            brief = root / "brief.md"
            brief.write_text("do\n", encoding="utf-8")
            args_r_s1 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_s1", "--brief", str(brief), "--reports", str(reports)])
            out_r_s1 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_r_s1),
                redirect_stderr(io.StringIO()),
            ):
                rc_r_s1 = cli._cmd_round(args_r_s1, cfg)
            self.assertEqual(rc_r_s1, 3)
            self.assertIn("STOP: 3 reviewed rounds without PASS", out_r_s1.getvalue())
            self.assertFalse((reports / "iss_s1" / "iss_s1-r4").exists())

            # 2. PASS never prints STOP even with 2 prior FAILs:
            self._seed_round_state(
                reports, "iss_sp", wt, base_tree, t2,
                [
                    {"round": "iss_sp-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t1, "review": {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 0}},
                    {"round": "iss_sp-r2", "number": 2, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t2, "review": {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 0}},
                    {"round": "iss_sp-r3", "number": 3, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t3},
                ],
                last_round_number=3,
            )
            args_p = cli.parse_cli_args(["review", "--issue", "iss_sp", "--worktree", str(wt), "--reports", str(reports), "--context", str(ctx)])
            out_p = io.StringIO()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: PASS\nCOUNTS: blocker=0 major=0 minor=1\n"}), ""))),
                redirect_stdout(out_p),
                redirect_stderr(io.StringIO()),
            ):
                rc_p = cli._cmd_review(args_p, cfg)
            self.assertEqual(rc_p, 0)
            self.assertNotIn("STOP:", out_p.getvalue())

            # 3. Non-dropping blocker+major on 3 consecutive FAILs ([FAIL(1), FAIL(1), FAIL(1)]) -> STOP exit 3
            self._seed_round_state(
                reports, "iss_s2", wt, base_tree, t2,
                [
                    {"round": "iss_s2-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t1, "review": {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 0}},
                    {"round": "iss_s2-r2", "number": 2, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t2, "review": {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 0}},
                    {"round": "iss_s2-r3", "number": 3, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t3},
                ],
                last_round_number=3,
            )
            args2 = cli.parse_cli_args(["review", "--issue", "iss_s2", "--worktree", str(wt), "--reports", str(reports), "--context", str(ctx)])
            out2 = io.StringIO()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: FAIL\nCOUNTS: blocker=1 major=0 minor=0\n"}), ""))),
                redirect_stdout(out2),
                redirect_stderr(io.StringIO()),
            ):
                rc2 = cli._cmd_review(args2, cfg)
            self.assertEqual(rc2, 3)
            self.assertIn("STOP: blocker/major did not drop for 2 rounds", out2.getvalue())

            # 3b. round also stops with exit 3 on non-dropping blocker+major without creating round dir (MAJOR-1)
            args_r_s2 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_s2", "--brief", str(brief), "--reports", str(reports)])
            out_r_s2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_r_s2),
                redirect_stderr(io.StringIO()),
            ):
                rc_r_s2 = cli._cmd_round(args_r_s2, cfg)
            self.assertEqual(rc_r_s2, 3)
            self.assertIn("STOP: blocker/major did not drop for 2 rounds", out_r_s2.getvalue())
            self.assertFalse((reports / "iss_s2" / "iss_s2-r4").exists())

            # 3c. End-to-end M2: [PASS, FAIL(1), FAIL(1)] -> STOP via _cmd_review; [PASS, PASS, PASS] -> no STOP
            self._seed_round_state(
                reports, "iss_pff", wt, base_tree, t2,
                [
                    {"round": "iss_pff-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t1, "review": {"verdict": "PASS", "blocker": 0, "major": 0, "minor": 0}},
                    {"round": "iss_pff-r2", "number": 2, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t2, "review": {"verdict": "FAIL", "blocker": 1, "major": 0, "minor": 0}},
                    {"round": "iss_pff-r3", "number": 3, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t3},
                ],
                last_round_number=3,
            )
            args_pff = cli.parse_cli_args(["review", "--issue", "iss_pff", "--worktree", str(wt), "--reports", str(reports), "--context", str(ctx)])
            out_pff = io.StringIO()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: FAIL\nCOUNTS: blocker=1 major=0 minor=0\n"}), ""))),
                redirect_stdout(out_pff),
                redirect_stderr(io.StringIO()),
            ):
                rc_pff = cli._cmd_review(args_pff, cfg)
            self.assertEqual(rc_pff, 3)
            self.assertIn("STOP: blocker/major did not drop for 2 rounds", out_pff.getvalue())

            self._seed_round_state(
                reports, "iss_ppp", wt, base_tree, t2,
                [
                    {"round": "iss_ppp-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t1, "review": {"verdict": "PASS", "blocker": 0, "major": 0, "minor": 0}},
                    {"round": "iss_ppp-r2", "number": 2, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t2, "review": {"verdict": "PASS", "blocker": 0, "major": 0, "minor": 0}},
                    {"round": "iss_ppp-r3", "number": 3, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t3},
                ],
                last_round_number=3,
            )
            args_ppp = cli.parse_cli_args(["review", "--issue", "iss_ppp", "--worktree", str(wt), "--reports", str(reports), "--context", str(ctx)])
            out_ppp = io.StringIO()
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: PASS\nCOUNTS: blocker=0 major=0 minor=0\n"}), ""))),
                redirect_stdout(out_ppp),
                redirect_stderr(io.StringIO()),
            ):
                rc_ppp = cli._cmd_review(args_ppp, cfg)
            self.assertEqual(rc_ppp, 0)
            self.assertNotIn("STOP:", out_ppp.getvalue())
            args_r_ppp = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_ppp", "--brief", str(brief), "--reports", str(reports)])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc_r_ppp = cli._cmd_round(args_r_ppp, cfg)
            self.assertEqual(rc_r_ppp, 1)

            # 4. Round: single failure after a pass -> returns 1 (not 3), no STOP
            self._seed_round_state(
                reports, "iss_rf1", wt, base_tree, t1,
                [
                    {"round": "iss_rf1-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": t1, "review": {"verdict": "PASS", "blocker": 0, "major": 0, "minor": 0}},
                ],
                last_round_number=1,
            )
            args_rf1 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_rf1", "--brief", str(brief), "--reports", str(reports)])
            out_rf1 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_rf1),
                redirect_stderr(io.StringIO()),
            ):
                rc_rf1 = cli._cmd_round(args_rf1, cfg)
            self.assertEqual(rc_rf1, 1)
            self.assertNotIn("STOP:", out_rf1.getvalue())

            # 5. Round: 2 consecutive failed rounds -> STOP exit 3
            self._seed_round_state(
                reports, "iss_rf", wt, base_tree, base_tree,
                [
                    {"round": "iss_rf-r1", "number": 1, "attempt": 1, "status": "failed", "failed_step": "verify", "new_tree": None},
                ],
                last_round_number=0,
            )
            args_rf = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_rf", "--brief", str(brief), "--reports", str(reports)])
            out_rf = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_rf),
                redirect_stderr(io.StringIO()),
            ):
                rc_rf = cli._cmd_round(args_rf, cfg)
            self.assertEqual(rc_rf, 3)
            self.assertIn("STOP: 2 consecutive failed rounds", out_rf.getvalue())

            # 5b. Re-running round after 2 consecutive failed rounds stops before launch (m2), unless --override-stop
            out_rf_pre = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False) as mock_v_pre,
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_rf_pre),
                redirect_stderr(io.StringIO()),
            ):
                rc_rf_pre = cli._cmd_round(args_rf, cfg)
            self.assertEqual(rc_rf_pre, 3)
            self.assertIn("STOP: 2 consecutive failed rounds", out_rf_pre.getvalue())
            self.assertFalse((reports / "iss_rf" / "iss_rf-r1c").exists())
            mock_v_pre.assert_not_called()

            args_rf_ov = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_rf", "--brief", str(brief), "--reports", str(reports), "--override-stop"])
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                cli._cmd_round(args_rf_ov, cfg)
            sum_ov = json.loads((reports / "iss_rf" / "iss_rf-r1c" / "summary.json").read_text())
            self.assertIs(sum_ov.get("override_stop"), True)

            # 5c. r1 failed + r1b interrupted (exit 130) -> NOT 2 consecutive failed rounds (no STOP)
            self._seed_round_state(
                reports, "iss_ri", wt, base_tree, base_tree,
                [
                    {"round": "iss_ri-r1", "number": 1, "attempt": 1, "status": "failed", "failed_step": "verify", "new_tree": None},
                ],
                last_round_number=0,
            )
            args_ri = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_ri", "--brief", str(brief), "--reports", str(reports)])
            out_ri1 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", side_effect=KeyboardInterrupt),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_ri1),
                redirect_stderr(io.StringIO()),
            ):
                rc_ri1 = cli._cmd_round(args_ri, cfg)
            self.assertEqual(rc_ri1, 130)
            self.assertNotIn("STOP:", out_ri1.getvalue())

            out_ri2 = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False) as mock_v_ri,
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_ri2),
                redirect_stderr(io.StringIO()),
            ):
                rc_ri2 = cli._cmd_round(args_ri, cfg)
            # r1 failed + r1b interrupted alone did NOT stop at pre-launch (verify ran, r1c created);
            # r1c failing then triggers STOP (r1 failed + r1c failed)
            mock_v_ri.assert_called_once()
            self.assertTrue((reports / "iss_ri" / "iss_ri-r1c").exists())
            self.assertEqual(rc_ri2, 3)
            self.assertIn("STOP: 2 consecutive failed rounds", out_ri2.getvalue())

            # 5d. r1 failed + r1b interrupted + r1c failed -> STOP (post-failure and pre-launch)
            self._seed_round_state(
                reports, "iss_ri2", wt, base_tree, base_tree,
                [
                    {"round": "iss_ri2-r1", "number": 1, "attempt": 1, "status": "failed", "failed_step": "verify", "new_tree": None},
                    {"round": "iss_ri2-r1b", "number": 1, "attempt": 2, "status": "failed", "failed_step": "verify", "new_tree": None, "interrupted": True},
                ],
                last_round_number=0,
            )
            args_ri2 = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_ri2", "--brief", str(brief), "--reports", str(reports)])
            out_ri2_post = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_ri2_post),
                redirect_stderr(io.StringIO()),
            ):
                rc_ri2_post = cli._cmd_round(args_ri2, cfg)
            self.assertEqual(rc_ri2_post, 3)
            self.assertIn("STOP: 2 consecutive failed rounds", out_ri2_post.getvalue())

            out_ri2_pre = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", return_value=False) as mock_v_ri2,
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_ri2_pre),
                redirect_stderr(io.StringIO()),
            ):
                rc_ri2_pre = cli._cmd_round(args_ri2, cfg)
            self.assertEqual(rc_ri2_pre, 3)
            self.assertIn("STOP: 2 consecutive failed rounds", out_ri2_pre.getvalue())
            mock_v_ri2.assert_not_called()

            # 5e. r1 failed + r1b failed + round --override-stop interrupted -> rc 130, no STOP
            args_ri2_ov = cli.parse_cli_args(["round", "a1", "--worktree", str(wt), "--issue", "iss_ri2", "--brief", str(brief), "--reports", str(reports), "--override-stop"])
            out_ri2_ov = io.StringIO()
            with (
                patch.object(cli, "_verify_slot_before_run", side_effect=KeyboardInterrupt),
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stdout(out_ri2_ov),
                redirect_stderr(io.StringIO()),
            ):
                rc_ri2_ov = cli._cmd_round(args_ri2_ov, cfg)
            self.assertEqual(rc_ri2_ov, 130)
            self.assertNotIn("STOP:", out_ri2_ov.getvalue())

    def test_ac5_review_final(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_issue_env(root)
            reports = root / "reports"
            ctx = root / "context.md"
            ctx.write_text("ctx\n", encoding="utf-8")

            base_tree = self._snapshot(wt)
            (wt / "hello.txt").write_text("world\n", encoding="utf-8")
            r1_tree = self._snapshot(wt)

            # 1. Unreviewed passed round -> refused (step=setup, exit 2)
            issue_dir = self._seed_round_state(
                reports, "issfin", wt, base_tree, base_tree,
                [{"round": "issfin-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": r1_tree}],
            )
            args_fin = cli.parse_cli_args([
                "review", "--final", "--issue", "issfin", "--worktree", str(wt),
                "--reports", str(reports), "--context", str(ctx),
            ])
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(cli._cmd_review(args_fin, cfg), 2)
            self.assertIn("step=setup", err.getvalue())

            # 2. prev_tree == base_tree -> refused (step=setup, exit 2)
            self._seed_round_state(
                reports, "issfin_z", wt, base_tree, base_tree,
                [{"round": "issfin_z-r1", "number": 1, "attempt": 1, "status": "passed", "failed_step": None, "new_tree": base_tree}],
            )
            args_fin_z = cli.parse_cli_args([
                "review", "--final", "--issue", "issfin_z", "--worktree", str(wt),
                "--reports", str(reports), "--context", str(ctx),
            ])
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_z,
            ):
                self.assertEqual(cli._cmd_review(args_fin_z, cfg), 2)
            self.assertIn("step=setup", err_z.getvalue())

            # Mark r1 reviewed -> now final runs and diffs base_tree..r1_tree
            state = json.loads((issue_dir / "state.json").read_text())
            state["prev_tree"] = r1_tree
            state["rounds"][0]["review"] = {"verdict": "PASS", "blocker": 0, "major": 0, "minor": 0}
            (issue_dir / "state.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

            # 2b. --final git diff failure -> step=setup, exit 2, no final-<n> dir created, state unchanged (m3)
            def fail_git_diff(cmd, **kwargs):
                if cmd and cmd[0] == "git" and "diff" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"diff boom")
                self.fail(f"Unexpected subprocess.run call: {cmd!r}")

            with (
                patch.object(cli.subprocess, "run", side_effect=fail_git_diff),
                patch.object(cli.subprocess, "Popen", side_effect=self._sentinel_popen()),
                redirect_stderr(io.StringIO()) as err_diff,
            ):
                self.assertEqual(cli._cmd_review(args_fin, cfg), 2)
            self.assertIn("step=setup", err_diff.getvalue())
            self.assertFalse((issue_dir / "final-1").exists())
            self.assertNotIn("finals", json.loads((issue_dir / "state.json").read_text()))

            # 3. --final reviewer tool error -> step=review, exit 2, state["finals"] unchanged
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (1, "err", "boom"))),
                redirect_stderr(io.StringIO()) as err_tool,
            ):
                self.assertEqual(cli._cmd_review(args_fin, cfg), 2)
            self.assertIn("step=review", err_tool.getvalue())
            self.assertNotIn("finals", json.loads((issue_dir / "state.json").read_text()))

            # 4. --final FAIL -> exit 1, prev_tree unchanged, not counted in stop rules
            seen_git: list[list[str]] = []
            seen_prompt: list[str] = []

            def fake_final_fail(cmd, kwargs, timeout, timed_out):
                seen_prompt.append(cmd[-1])
                return 0, json.dumps({"result": "VERDICT: FAIL\nCOUNTS: blocker=1 major=0 minor=0\n", "total_cost_usd": 0.5}), ""

            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run(seen_git)),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(fake_final_fail)),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc = cli._cmd_review(args_fin, cfg)
            self.assertEqual(rc, 1)
            self.assertIn(
                ["git", "-C", str(wt.resolve()), "diff", "--no-ext-diff", "--no-textconv", "--binary", base_tree, r1_tree],
                seen_git,
            )
            new_state = json.loads((issue_dir / "state.json").read_text())
            fin_name = new_state["finals"][0]["final"]
            fin_dir = issue_dir / fin_name
            self.assertTrue((fin_dir / "diff.patch").is_file())
            self.assertIn("+world", (fin_dir / "diff.patch").read_text(encoding="utf-8"))
            self.assertTrue((fin_dir / "review.json").is_file())
            self.assertTrue((fin_dir / "verdict.md").is_file())
            self.assertTrue((fin_dir / "review-usage.json").is_file())
            self.assertIn(str(fin_dir / "diff.patch"), seen_prompt[0])
            self.assertIn("no findings are frozen", seen_prompt[0].lower())
            self.assertIn(
                "PASS if and only if blocker=0 and major=0; FAIL requires blocker+major>0",
                seen_prompt[0],
            )
            self.assertEqual(new_state["prev_tree"], r1_tree)
            self.assertEqual(len(new_state["finals"]), 1)
            self.assertEqual(new_state["finals"][0]["verdict"], "FAIL")
            self.assertIsNone(cli._compute_review_stop_reason(new_state["rounds"]))

            # 5. --final PASS -> exit 0
            with (
                patch.object(cli.subprocess, "run", side_effect=self._sentinel_run()),
                patch.object(cli.subprocess, "Popen", side_effect=self._mock_reviewer_popen(lambda c, k, t, to: (0, json.dumps({"result": "VERDICT: PASS\nCOUNTS: blocker=0 major=0 minor=0\n"}), ""))),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                rc_fin_pass = cli._cmd_review(args_fin, cfg)
            self.assertEqual(rc_fin_pass, 0)
            pass_state = json.loads((issue_dir / "state.json").read_text())
            self.assertEqual(len(pass_state["finals"]), 2)
            self.assertEqual(pass_state["finals"][1]["verdict"], "PASS")

    def test_ac6_release_command_and_step_failures(self) -> None:
        import io
        from contextlib import redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, wt = self._setup_issue_env(root)
            args = cli.parse_cli_args(["release", "a1", "--expect-worktree", str(wt)])

            # 1. sync fails -> stops at step=sync, unassign not called
            err1 = io.StringIO()
            with (
                patch.object(cli, "_cmd_sync_llmtop", return_value=1),
                patch.object(cli, "_cmd_unassign") as mock_unassign,
                redirect_stderr(err1),
            ):
                rc1 = cli._cmd_release(args, cfg)
            self.assertNotEqual(rc1, 0)
            self.assertIn("Release failed: step=sync", err1.getvalue())
            self.assertIn("agy-fleet unassign a1 --expect-worktree", err1.getvalue())
            mock_unassign.assert_not_called()

            # 2. sync passes, unassign raises SystemExit -> step=unassign
            err2 = io.StringIO()
            with (
                patch.object(cli, "_cmd_sync_llmtop", return_value=0),
                patch.object(cli, "_cmd_unassign", side_effect=SystemExit("worktree mismatch")),
                redirect_stderr(err2),
            ):
                rc2 = cli._cmd_release(args, cfg)
            self.assertNotEqual(rc2, 0)
            self.assertIn("Release failed: step=unassign", err2.getvalue())

            # 3. Both succeed -> returns 0
            with (
                patch.object(cli, "_cmd_sync_llmtop", return_value=0),
                patch.object(cli, "_cmd_unassign", return_value=0) as mock_unassign_ok,
            ):
                rc3 = cli._cmd_release(args, cfg)
            self.assertEqual(rc3, 0)
            self.assertEqual(mock_unassign_ok.call_args[0][0].slot, "a1")
            self.assertEqual(mock_unassign_ok.call_args[0][0].expect_worktree, str(wt))


if __name__ == "__main__":
    unittest.main()
