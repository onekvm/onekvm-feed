#!/usr/bin/env python3
"""Unit and end-to-end tests for onekvm-feed validation, planning, and dual-source publishing."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


VAL = load_module("validate_manifests", "scripts/validate-manifests.py")
UPD = load_module("update_manifest", "scripts/update-manifest.py")
PLAN = load_module("plan_publish", "scripts/plan-publish.py")
PIN = load_module("pin_component_lock", "scripts/pin-component-lock.py")
PUB = load_module("publish_feed", "scripts/publish-feed.py")


def make_dummy_ipk(path: Path, pkg: str, ver: str, arch: str, payload: bytes = b"dummy") -> str:
    """Create a minimal ar/tar .ipk file readable by opkg-make-index."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        (t / "debian-binary").write_text("2.0\n", encoding="utf-8")
        (t / "control").write_text(
            f"Package: {pkg}\nVersion: {ver}\nArchitecture: {arch}\nMaintainer: test\nDescription: test pkg\n",
            encoding="utf-8",
        )
        (t / "data.bin").write_bytes(payload)
        subprocess.run(["tar", "-czf", str(t / "control.tar.gz"), "-C", str(t), "control"], check=True)
        subprocess.run(["tar", "-czf", str(t / "data.tar.gz"), "-C", str(t), "data.bin"], check=True)
        subprocess.run(
            ["ar", "rc", str(path), str(t / "debian-binary"), str(t / "control.tar.gz"), str(t / "data.tar.gz")],
            check=True,
        )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_p256_gpg_home(gpg_home: Path) -> None:
    gpg_home.mkdir(parents=True, exist_ok=True)
    os.chmod(gpg_home, 0o700)
    batch = (
        "%echo Generating P-256 test key\n"
        "%no-protection\n"
        "Key-Type: ECDSA\n"
        "Key-Curve: nistp256\n"
        "Key-Usage: sign\n"
        "Name-Real: OneKVM Feed Test\n"
        "Name-Email: test@onekvm.org\n"
        "Expire-Date: 0\n"
        "%commit\n"
    )
    subprocess.run(
        ["gpg", "--batch", "--homedir", str(gpg_home), "--gen-key"],
        input=batch,
        text=True,
        check=True,
        capture_output=True,
    )


def write_sample_feeds(feeds_dir: Path) -> tuple[Path, Path]:
    base_feed = {
        "schema_version": 2,
        "system_version": "0.2.0",
        "origin": "https://pkg.onekvm.org",
        "distro_repo": "onekvm/onekvm-distro",
        "distro_ref": "ed431945a6d5bbd225f93c3f7aad040767a36ada",
        "arches": {
            "riscv64_c906": "onekvm-nanokvm",
            "aarch64_cortex-a53": "onekvm-nanokvm-pro",
            "arm_cortex-a7t2hf-neon-vfpv4": "onekvm-picokvm",
            "x86_64_generic-v3": "onekvm-qemux86-64",
        },
        "all_arch_machine": "onekvm-qemux86-64",
        "targets": {
            "nanokvm": "onekvm-nanokvm",
            "nanokvm-pro": "onekvm-nanokvm-pro",
            "nanokvm-go": "onekvm-nanokvm-go",
            "picokvm": "onekvm-picokvm",
            "qemux86-64": "onekvm-qemux86-64",
        },
        "sstate_mirrors": "https://ca-2.servarica.sstate.onekvm.org/0.2.0-preview/PATH;downloadfilename=PATH",
        "hashserve_upstream": "wss://ca-2.servarica.sstate.onekvm.org/_hashserv",
    }
    prev = feeds_dir / "0.y.z/0.2.z/0.2.0/preview"
    stab = feeds_dir / "0.y.z/0.2.z/0.2.0/stable"
    for d, ch in ((prev, "preview"), (stab, "stable")):
        (d / "extensions").mkdir(parents=True, exist_ok=True)
        (d / "feed.json").write_text(json.dumps({**base_feed, "channel": ch}, indent=2) + "\n", encoding="utf-8")
    return prev, stab


class FeedScriptsTests(unittest.TestCase):
    def test_repo_manifests_validate(self) -> None:
        res = subprocess.run(
            ["python3", str(ROOT / "scripts/validate-manifests.py")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_git_and_release_validation_and_stable_ref_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            feeds = Path(td) / "feeds"
            prev, stab = write_sample_feeds(feeds)

            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="main",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            errs, count = VAL.validate_channel_dir(prev, feeds)
            self.assertEqual(errs, [])
            self.assertEqual(count, 1)

            # Floating 'main' cannot be promoted to stable
            with self.assertRaises(ValueError):
                UPD.promote(prev, stab, ["tailscale"])

            # Pinning a version tag allows promotion to stable
            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="v1.106.4",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            promoted = UPD.promote(prev, stab, ["tailscale"])
            self.assertEqual(promoted, ["tailscale"])
            errs, count = VAL.validate_channel_dir(stab, feeds)
            self.assertEqual(errs, [])
            self.assertEqual(count, 1)

            # Stray JSON file under feeds/ is rejected by CLI validator
            (feeds / "0.y.z/0.2.z/0.2.0/preview.json").write_text("{}", encoding="utf-8")
            res = subprocess.run(
                ["python3", str(ROOT / "scripts/validate-manifests.py"), "--feeds-dir", str(feeds)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unexpected JSON file", res.stderr)

    def test_plan_groups_multiple_git_extensions_into_four_machine_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_root = Path(td)
            feeds = repo_root / "feeds"
            prev, _ = write_sample_feeds(feeds)

            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="v1.106.4",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            UPD.write_git_extension(
                prev,
                ext_id="netbird",
                repo="onekvm/onekvm-extension-netbird",
                ref="v1.0.0",
                scope="arch",
            )
            UPD.write_git_extension(
                prev,
                ext_id="api-docs",
                repo="onekvm/onekvm-extension-api-docs",
                ref="v1.0.1",
                scope="all",
            )
            UPD.write_release_extension(
                prev,
                {
                    "extension_id": "external-tool",
                    "repository": "thirdparty/onekvm-extension-tool",
                    "tag": "v0.1.0",
                    "scope": "all",
                    "assets": {"all": [{"name": "onekvm-extension-external-tool_0.1.0-r0_all.ipk", "sha256": "0" * 64}]},
                },
            )

            # Push changing all 4 extension files: 3 git extensions (2 arch + 1 all) -> ONLY 4 machine jobs!
            changed = [
                "feeds/0.y.z/0.2.z/0.2.0/preview/extensions/tailscale.json",
                "feeds/0.y.z/0.2.z/0.2.0/preview/extensions/netbird.json",
                "feeds/0.y.z/0.2.z/0.2.0/preview/extensions/api-docs.json",
                "feeds/0.y.z/0.2.z/0.2.0/preview/extensions/external-tool.json",
            ]
            plan = PLAN.build_plan(repo_root=repo_root, event="push", changed_paths=changed)
            self.assertTrue(plan["has_channels"])
            self.assertTrue(plan["has_git_builds"])
            self.assertEqual(len(plan["git_build_jobs"]), 4)
            x86_job = [j for j in plan["git_build_jobs"] if j["machine"] == "onekvm-qemux86-64"][0]
            self.assertEqual([e["ext_id"] for e in x86_job["extensions"]], ["api-docs", "netbird", "tailscale"])

            # Push changing ONLY source=release skips git builds completely
            plan_rel = PLAN.build_plan(
                repo_root=repo_root,
                event="push",
                changed_paths=["feeds/0.y.z/0.2.z/0.2.0/preview/extensions/external-tool.json"],
            )
            self.assertTrue(plan_rel["has_channels"])
            self.assertFalse(plan_rel["has_git_builds"])
            self.assertEqual(plan_rel["git_build_jobs"], [])

            # Push changing ONLY feed.json triggers nothing automatically
            plan_meta = PLAN.build_plan(
                repo_root=repo_root,
                event="push",
                changed_paths=["feeds/0.y.z/0.2.z/0.2.0/preview/feed.json"],
            )
            self.assertFalse(plan_meta["has_channels"])

            # workflow_dispatch with --extensions filter
            plan_disp = PLAN.build_plan(
                repo_root=repo_root,
                event="workflow_dispatch",
                system_version="0.2.0",
                channel="preview",
                extensions_filter="netbird",
            )
            self.assertEqual(plan_disp["channels"][0]["extensions"], ["netbird"])
            self.assertEqual(len(plan_disp["git_build_jobs"]), 4)

    def test_pin_component_lock(self) -> None:
        sha = "b" * 40
        sample = (
            "tailscale|onekvm-extension-tailscale|https://github.com/onekvm/onekvm-extension-tailscale.git|"
            + "1" * 40
            + "|oe-recipes|onekvm-extension-tailscale|release/old|tailscale,onekvm-tailscale-go-native\n"
        )
        out = PIN.pin_lock_text(
            sample,
            key="tailscale",
            repo_name="onekvm-extension-tailscale",
            commit=sha,
            recipes=["onekvm-extension-tailscale", "tailscale"],
        )
        self.assertIn(
            f"tailscale|onekvm-extension-tailscale|file:///sources/onekvm-extension-tailscale|{sha}|oe-recipes|onekvm-extension-tailscale||tailscale,onekvm-tailscale-go-native",
            out,
        )

    def test_dual_source_end_to_end_publish_and_p256_signing(self) -> None:
        indexer = shutil.which("opkg-make-index")
        if not indexer:
            # Try local opkg-utils clone or skip gracefully if absent
            candidate = Path("/tmp/opkg-utils/opkg-make-index")
            if candidate.is_file():
                indexer = str(candidate)
            else:
                self.skipTest("opkg-make-index not installed in test environment")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            feeds = root / "feeds"
            prev, _ = write_sample_feeds(feeds)
            gpg_home = root / "gpg"
            make_p256_gpg_home(gpg_home)
            fpr = PUB.resolve_p256_signing_key(gpg_home, None)

            # 1) Create a release-mode extension (allarch)
            rel_dir = root / "releases"
            rel_ipk_name = "onekvm-extension-api-docs_1.0.1-r0_all.ipk"
            rel_sha = make_dummy_ipk(
                rel_dir / "onekvm/onekvm-extension-api-docs/v1.0.1" / rel_ipk_name,
                "onekvm-extension-api-docs",
                "1.0.1-r0",
                "all",
            )
            UPD.write_release_extension(
                prev,
                {
                    "extension_id": "api-docs",
                    "repository": "onekvm/onekvm-extension-api-docs",
                    "tag": "v1.0.1",
                    "scope": "all",
                    "assets": {"all": [{"name": rel_ipk_name, "sha256": rel_sha}]},
                },
            )

            # 2) Create a git-mode extension (arch=aarch64_cortex-a53 subset) with main + extension IPKs
            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="v1.106.4",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            # Restrict arches to aarch64_cortex-a53 for this unit test
            ts_path = prev / "extensions/tailscale.json"
            ts_data = json.loads(ts_path.read_text(encoding="utf-8"))
            ts_data["arches"] = ["aarch64_cortex-a53"]
            ts_path.write_text(json.dumps(ts_data, indent=2) + "\n", encoding="utf-8")

            git_builds = root / "git-builds"
            art_dir = git_builds / "git-ipks-0.2.0-preview-onekvm-nanokvm-pro/0.2.0-preview/tailscale/aarch64_cortex-a53"
            make_dummy_ipk(
                art_dir / "onekvm-extension-tailscale_1.106.4-r12_aarch64_cortex-a53.ipk",
                "onekvm-extension-tailscale",
                "1.106.4-r12",
                "aarch64_cortex-a53",
            )
            make_dummy_ipk(
                art_dir / "tailscale_1.106.4-r0.onekvm1_aarch64_cortex-a53.ipk",
                "tailscale",
                "1.106.4-r0.onekvm1",
                "aarch64_cortex-a53",
            )

            # 3) Existing baseline kernel/runtime package that must survive hydration
            baseline_root = root / "baseline"
            base_main = baseline_root / "preview/0.2.0/packages/aarch64_cortex-a53/main"
            make_dummy_ipk(
                base_main / "linux-libc-headers-dev_6.18-r0_aarch64_cortex-a53.ipk",
                "linux-libc-headers-dev",
                "6.18-r0",
                "aarch64_cortex-a53",
            )
            subprocess.run(
                [indexer, "--checksum", "sha256", "-f", "-p", "Packages", "."],
                cwd=base_main,
                check=True,
                capture_output=True,
            )

            dest = root / "published"
            subtrees = PUB.publish_channel(
                channel_dir=prev,
                only_extensions=None,
                only_subtrees=None,
                cache_dir=root / "cache",
                indexer=Path(indexer),
                gpg_home=gpg_home,
                signing_fpr=fpr,
                distro_dir=None,
                local_baseline_root=baseline_root,
                local_releases_dir=rel_dir,
                git_builds_dir=git_builds,
                dest=str(dest),
                dry_run=False,
            )
            self.assertEqual(
                subtrees,
                [
                    "packages/aarch64_cortex-a53/extensions",
                    "packages/aarch64_cortex-a53/main",
                    "packages/all",
                ],
            )
            # Verify baseline survived alongside git-built tailscale
            main_index = (dest / "preview/0.2.0/packages/aarch64_cortex-a53/main/Packages").read_text(encoding="utf-8")
            self.assertIn("Package: linux-libc-headers-dev", main_index)
            self.assertIn("Package: tailscale", main_index)
            # Verify extension & allarch release landed and signatures verify
            for sub in subtrees:
                d = dest / "preview/0.2.0" / sub
                self.assertTrue((d / "Packages.gz").is_file())
                self.assertTrue((d / "Packages.asc").is_file())
                subprocess.run(
                    ["gpg", "--batch", "--homedir", str(gpg_home), "--verify", str(d / "Packages.asc"), str(d / "Packages")],
                    check=True,
                    capture_output=True,
                )

            # 4) Reject debug-suffixed IPKs cleanly
            make_dummy_ipk(
                art_dir / "tailscale_1.106.4-r0.debug20261208120000_aarch64_cortex-a53.ipk",
                "tailscale",
                "1.106.4-r0.debug20261208120000",
                "aarch64_cortex-a53",
            )
            with self.assertRaises(ValueError):
                PUB.publish_channel(
                    channel_dir=prev,
                    only_extensions={"tailscale"},
                    only_subtrees=None,
                    cache_dir=root / "cache",
                    indexer=Path(indexer),
                    gpg_home=gpg_home,
                    signing_fpr=fpr,
                    distro_dir=None,
                    local_baseline_root=baseline_root,
                    local_releases_dir=rel_dir,
                    git_builds_dir=git_builds,
                    dest=str(dest),
                    dry_run=True,
                )


if __name__ == "__main__":
    unittest.main()
