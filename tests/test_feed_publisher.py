#!/usr/bin/env python3
"""Unit and end-to-end tests for onekvm-feed validation, planning, and unified publishing."""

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
        "sstate_mirrors": "https://ca-2.servarica.sstate.onekvm.org/0.2.0-preview",
        "hashserve_upstream": "wss://ca-2.servarica.sstate.onekvm.org/_hashserv",
    }
    prev = feeds_dir / "0.y.z/0.2.z/0.2.0/preview"
    stab = feeds_dir / "0.y.z/0.2.z/0.2.0/stable"
    for d, ch in ((prev, "preview"), (stab, "stable")):
        (d / "packages").mkdir(parents=True, exist_ok=True)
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

    def test_packages_and_extensions_validation_and_stable_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            feeds = Path(td) / "feeds"
            prev, stab = write_sample_feeds(feeds)

            UPD.write_package_set(
                prev,
                pkg_id="kernel",
                scope="machine",
                recipes=["kernel-devsrc", "linux-libc-headers", "onekvm-feed-metadata"],
                build_kernel=True,
                include_runtime_deps=False,
            )
            UPD.write_package_set(
                prev,
                pkg_id="cli-tools",
                scope="arch",
                recipes=["packagegroup-onekvm-cli-tools"],
                include_runtime_deps=True,
            )
            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="main",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            errs, pcount, ecount = VAL.validate_channel_dir(prev, feeds)
            self.assertEqual(errs, [])
            self.assertEqual((pcount, ecount), (2, 1))

            # Floating 'main' cannot be promoted to stable
            with self.assertRaises(ValueError):
                UPD.promote(prev, stab, ["tailscale"])

            # Pinning a version tag allows promoting both package sets and extensions
            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="v1.106.4",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            promoted = UPD.promote(prev, stab, ["tailscale"], ["kernel"])
            self.assertEqual(promoted, ["packages/kernel", "tailscale"])
            errs, pcount, ecount = VAL.validate_channel_dir(stab, feeds)
            self.assertEqual(errs, [])
            self.assertEqual((pcount, ecount), (1, 1))

            # Invalid: build_kernel on scope=arch
            (prev / "packages/bad.json").write_text(
                json.dumps({"scope": "arch", "build_kernel": True, "recipes": ["htop"]}),
                encoding="utf-8",
            )
            errs, _, _ = VAL.validate_channel_dir(prev, feeds)
            self.assertTrue(any("build_kernel" in e for e in errs))

    def test_plan_groups_linux_packages_and_git_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_root = Path(td)
            feeds = repo_root / "feeds"
            prev, _ = write_sample_feeds(feeds)

            UPD.write_package_set(
                prev,
                pkg_id="kernel",
                scope="machine",
                recipes=["kernel-devsrc", "linux-libc-headers"],
                build_kernel=True,
                include_runtime_deps=False,
            )
            UPD.write_package_set(
                prev,
                pkg_id="cli-tools",
                scope="arch",
                recipes=["packagegroup-onekvm-cli-tools"],
                include_runtime_deps=True,
            )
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

            # Only arch-scoped Linux package changed -> ONLY 4 runners (no duplicate nanokvm-go!)
            plan_arch = PLAN.build_plan(
                repo_root=repo_root,
                event="push",
                changed_paths=["feeds/0.y.z/0.2.z/0.2.0/preview/packages/cli-tools.json"],
            )
            self.assertTrue(plan_arch["has_pkg_builds"])
            self.assertFalse(plan_arch["has_git_builds"])
            self.assertEqual(len(plan_arch["pkg_build_jobs"]), 4)

            # Machine-scoped kernel + arch-scoped cli-tools -> grouped into 5 machine jobs
            plan_both = PLAN.build_plan(
                repo_root=repo_root,
                event="push",
                changed_paths=[
                    "feeds/0.y.z/0.2.z/0.2.0/preview/packages/kernel.json",
                    "feeds/0.y.z/0.2.z/0.2.0/preview/packages/cli-tools.json",
                ],
            )
            self.assertEqual(len(plan_both["pkg_build_jobs"]), 5)
            pro_job = [j for j in plan_both["pkg_build_jobs"] if j["machine"] == "onekvm-nanokvm-pro"][0]
            go_job = [j for j in plan_both["pkg_build_jobs"] if j["machine"] == "onekvm-nanokvm-go"][0]
            self.assertEqual([p["pkg_id"] for p in pro_job["package_sets"]], ["cli-tools", "kernel"])
            self.assertEqual([p["pkg_id"] for p in go_job["package_sets"]], ["kernel"])

            # workflow_dispatch selecting ONLY packages=kernel skips extensions
            plan_disp = PLAN.build_plan(
                repo_root=repo_root,
                event="workflow_dispatch",
                system_version="0.2.0",
                channel="preview",
                packages_filter="kernel",
                extensions_filter="",
            )
            self.assertEqual(plan_disp["channels"][0]["packages"], ["kernel"])
            self.assertEqual(plan_disp["channels"][0]["extensions"], [])
            self.assertEqual(len(plan_disp["pkg_build_jobs"]), 5)
            self.assertEqual(plan_disp["git_build_jobs"], [])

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

    def test_unified_packages_and_extensions_publish_and_p256_signing(self) -> None:
        indexer = shutil.which("opkg-make-index")
        if not indexer:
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

            # 1) Linux package set (kernel + headers + metadata)
            UPD.write_package_set(
                prev,
                pkg_id="kernel",
                scope="machine",
                recipes=["kernel-devsrc", "linux-libc-headers", "onekvm-feed-metadata"],
                build_kernel=True,
                include_runtime_deps=False,
            )
            pkg_builds = root / "pkg-builds"
            pro_art = pkg_builds / "pkg-ipks-0.2.0-preview-onekvm-nanokvm-pro/0.2.0-preview/onekvm-nanokvm-pro"
            make_dummy_ipk(
                pro_art / "packages/all/onekvm-feed-metadata_1.0-r2_all.ipk",
                "onekvm-feed-metadata",
                "1.0-r2",
                "all",
            )
            make_dummy_ipk(
                pro_art / "packages/aarch64_cortex-a53/main/linux-libc-headers-dev_6.18-r0_aarch64_cortex-a53.ipk",
                "linux-libc-headers-dev",
                "6.18-r0",
                "aarch64_cortex-a53",
            )
            make_dummy_ipk(
                pro_art / "targets/nanokvm-pro/kernel-module-tun_6.18-r0_onekvm_nanokvm_pro.ipk",
                "kernel-module-tun",
                "6.18-r0",
                "onekvm_nanokvm_pro",
            )

            # 2) Git extension (tailscale)
            UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="v1.106.4",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            ts_path = prev / "extensions/tailscale.json"
            ts_data = json.loads(ts_path.read_text(encoding="utf-8"))
            ts_data["arches"] = ["aarch64_cortex-a53"]
            ts_path.write_text(json.dumps(ts_data, indent=2) + "\n", encoding="utf-8")

            git_builds = root / "git-builds"
            ext_art = git_builds / "git-ipks-0.2.0-preview-onekvm-nanokvm-pro/0.2.0-preview/tailscale/aarch64_cortex-a53"
            make_dummy_ipk(
                ext_art / "onekvm-extension-tailscale_1.106.4-r12_aarch64_cortex-a53.ipk",
                "onekvm-extension-tailscale",
                "1.106.4-r12",
                "aarch64_cortex-a53",
            )
            make_dummy_ipk(
                ext_art / "tailscale_1.106.4-r0.onekvm1_aarch64_cortex-a53.ipk",
                "tailscale",
                "1.106.4-r0.onekvm1",
                "aarch64_cortex-a53",
            )

            dest = root / "published"
            subtrees = PUB.publish_channel(
                channel_dir=prev,
                only_packages={"kernel"},
                only_extensions={"tailscale"},
                only_subtrees=None,
                cache_dir=root / "cache",
                indexer=Path(indexer),
                gpg_home=gpg_home,
                signing_fpr=fpr,
                distro_dir=None,
                local_baseline_root=None,
                local_releases_dir=None,
                pkg_builds_dir=pkg_builds,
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
                    "targets/nanokvm-pro",
                ],
            )
            main_idx = (dest / "preview/0.2.0/packages/aarch64_cortex-a53/main/Packages").read_text(encoding="utf-8")
            self.assertIn("Package: linux-libc-headers-dev", main_idx)
            self.assertIn("Package: tailscale", main_idx)
            target_idx = (dest / "preview/0.2.0/targets/nanokvm-pro/Packages").read_text(encoding="utf-8")
            self.assertIn("Package: kernel-module-tun", target_idx)
            for sub in subtrees:
                d = dest / "preview/0.2.0" / sub
                subprocess.run(
                    ["gpg", "--batch", "--homedir", str(gpg_home), "--verify", str(d / "Packages.asc"), str(d / "Packages")],
                    check=True,
                    capture_output=True,
                )


if __name__ == "__main__":
    unittest.main()
