#!/usr/bin/env python3
"""Unit and end-to-end tests for onekvm-feed validation, planning, and unified publishing."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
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

    def test_plan_splits_package_sets_by_machine(self) -> None:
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

            # Machine-scoped kernel + arch-scoped cli-tools -> one runner per package set and machine
            plan_both = PLAN.build_plan(
                repo_root=repo_root,
                event="push",
                changed_paths=[
                    "feeds/0.y.z/0.2.z/0.2.0/preview/packages/kernel.json",
                    "feeds/0.y.z/0.2.z/0.2.0/preview/packages/cli-tools.json",
                    "feeds/0.y.z/0.2.z/0.2.0/preview/extensions/netbird.json",
                ],
                only="packages",
            )
            jobs = plan_both["pkg_build_jobs"]
            self.assertEqual(len(jobs), 9)
            self.assertEqual(len({job["job_id"] for job in jobs}), 9)
            for job in jobs:
                self.assertEqual(len(job["package_sets"]), 1)
                pkg_id = job["package_sets"][0]["pkg_id"]
                self.assertEqual(job["job_id"], f"0.2.0-preview-{job['machine']}-{pkg_id}")
            self.assertEqual(plan_both["channels"][0]["extensions"], [])
            self.assertEqual(plan_both["git_build_jobs"], [])

            # The same push seen by the extensions workflow ignores package-set changes.
            plan_ext = PLAN.build_plan(
                repo_root=repo_root,
                event="push",
                changed_paths=[
                    "feeds/0.y.z/0.2.z/0.2.0/preview/packages/kernel.json",
                    "feeds/0.y.z/0.2.z/0.2.0/preview/extensions/netbird.json",
                ],
                only="extensions",
            )
            self.assertEqual(plan_ext["pkg_build_jobs"], [])
            self.assertEqual(plan_ext["channels"][0]["packages"], [])
            self.assertEqual(plan_ext["channels"][0]["extensions"], ["netbird"])
            self.assertEqual(len(plan_ext["git_build_jobs"]), 4)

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

    def test_plan_cli_isolates_packages_and_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_root = Path(td)
            prev, _ = write_sample_feeds(repo_root / "feeds")
            UPD.write_package_set(prev, pkg_id="cli-tools", scope="arch", recipes=["htop"])
            UPD.write_git_extension(
                prev, ext_id="tailscale", repo="onekvm/onekvm-extension-tailscale", ref="v1.106.4", scope="arch"
            )
            for only in ("packages", "extensions"):
                with self.subTest(only=only):
                    result = subprocess.run(
                        [
                            sys.executable, str(ROOT / "scripts/plan-publish.py"),
                            "--repo-root", td, "--event", "workflow_dispatch",
                            "--system-version", "0.2.0", "--channel", "preview",
                            "--packages", "ALL", "--extensions", "ALL", "--only", only,
                            "--github-output", "",
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    plan = json.loads(result.stdout)
                    channel = plan["channels"][0]
                    self.assertEqual(channel["packages"], ["cli-tools"] if only == "packages" else [])
                    self.assertEqual(channel["extensions"], ["tailscale"] if only == "extensions" else [])
                    self.assertEqual(len(plan["pkg_build_jobs"]), 4 if only == "packages" else 0)
                    self.assertEqual(len(plan["git_build_jobs"]), 4 if only == "extensions" else 0)

    def test_plan_balances_shards_per_architecture(self) -> None:
        cases = (
            (35, None, [12, 12, 11]),
            (37, None, [10, 9, 9, 9]),
            (22, 7, [6, 6, 5, 5]),
            (35, 7, [7, 7, 7, 7, 7]),
            (22, 0, [22]),
        )
        for count, limit, sizes in cases:
            with self.subTest(count=count, limit=limit), tempfile.TemporaryDirectory() as td:
                repo_root = Path(td)
                prev, _ = write_sample_feeds(repo_root / "feeds")
                ext_ids = [f"extra-{idx:02d}" for idx in range(count)]
                for ext_id in ext_ids:
                    UPD.write_git_extension(
                        prev,
                        ext_id=ext_id,
                        repo=f"onekvm/onekvm-extension-{ext_id}",
                        ref="v1.0.0",
                        scope="arch",
                    )
                arches = json.loads((prev / "feed.json").read_text(encoding="utf-8"))["arches"]
                shard_args = [] if limit is None else ["--max-per-shard", str(limit)]
                result = subprocess.run(
                    [
                        sys.executable, str(ROOT / "scripts/plan-publish.py"),
                        "--repo-root", td, "--event", "workflow_dispatch",
                        "--system-version", "0.2.0", "--channel", "preview",
                        "--extensions", "ALL", "--only", "extensions",
                        *shard_args, "--github-output", "",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                plan = json.loads(result.stdout)
                self.assertEqual(plan["pkg_build_jobs"], [])
                self.assertEqual(len(plan["git_build_jobs"]), len(arches) * len(sizes))
                for arch, machine in arches.items():
                    jobs = [j for j in plan["git_build_jobs"] if j["machine"] == machine]
                    self.assertEqual([len(j["extensions"]) for j in jobs], sizes)
                    expected_ids = [f"0.2.0-preview-{machine}"]
                    if len(sizes) > 1:
                        expected_ids = [f"0.2.0-preview-{machine}-s{i}" for i in range(1, len(sizes) + 1)]
                    self.assertEqual([j["job_id"] for j in jobs], expected_ids)
                    self.assertEqual(
                        [(ext["ext_id"], ext["target_id"]) for j in jobs for ext in j["extensions"]],
                        [(ext_id, arch) for ext_id in ext_ids],
                    )

    def test_plan_rejects_negative_shard_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            write_sample_feeds(Path(td) / "feeds")
            result = subprocess.run(
                [
                    sys.executable, str(ROOT / "scripts/plan-publish.py"),
                    "--repo-root", td, "--event", "workflow_dispatch",
                    "--system-version", "0.2.0", "--channel", "preview",
                    "--only", "extensions", "--max-per-shard", "-1", "--github-output", "",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("--max-per-shard", result.stderr)

    def test_package_build_filter_leaves_explicit_extensions_for_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prev, _ = write_sample_feeds(root / "feeds")
            feed = json.loads((prev / "feed.json").read_text(encoding="utf-8"))
            distro = root / "distro"
            policy = distro / "scripts/feed_policy.py"
            policy.parent.mkdir(parents=True)
            policy.write_text(
                'def system_image_only(name):\n'
                '    return name == "kernel"\n'
                '\n'
                'def withdrawn_from_feed(name):\n'
                '    return name == "onekvm-extension-cloud"\n',
                encoding="utf-8",
            )

            pkg_builds = root / "pkg-builds"
            artifact = pkg_builds / "0.2.0-preview/onekvm-nanokvm"
            target = artifact / "targets/nanokvm"
            shared = artifact / "packages/all"
            target.mkdir(parents=True)
            shared.mkdir(parents=True)
            (target / "kernel_6.18-r0_onekvm_nanokvm.ipk").touch()
            withdrawn = "onekvm-extension-cloud_1.0-r0_all.ipk"
            (shared / withdrawn).touch()
            allowed = shared / "onekvm-feed-metadata_1.0-r0_all.ipk"
            allowed.touch()

            args = dict(
                feed=feed,
                packages={"kernel": {}},
                extensions={"cloud": {
                    "source": "release", "scope": "all", "repository": "onekvm/cloud", "tag": "v1.0",
                    "assets": {"all": [{"name": withdrawn, "sha256": "0" * 64}]},
                }},
                only_subtrees=None,
                pkg_builds_dir=pkg_builds,
                git_builds_dir=None,
                distro_dir=distro,
            )
            by_subtree = PUB.collect_items(**args)
            self.assertEqual(set(by_subtree), {"packages/all"})
            self.assertEqual(
                [(item["name"], item["kind"]) for item in by_subtree["packages/all"]],
                [(allowed.name, "local"), (withdrawn, "release")],
            )
            allowed.unlink()
            with self.assertRaisesRegex(FileNotFoundError, "no publishable IPKs"):
                PUB.collect_items(**args)

    def test_split_publish_merges_artifacts_and_signs_indexes(self) -> None:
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

            # 1) Linux package set (kernel + headers + metadata)
            UPD.write_package_set(
                prev,
                pkg_id="kernel",
                scope="machine",
                recipes=["kernel-devsrc", "linux-libc-headers", "onekvm-feed-metadata"],
                build_kernel=True,
                include_runtime_deps=False,
            )
            UPD.write_package_set(prev, pkg_id="cli-tools", scope="arch", recipes=["htop"])
            slug = "0.2.0-preview"
            machine = "onekvm-nanokvm-pro"
            arch = "aarch64_cortex-a53"
            pkg_builds = root / "pkg-builds"
            pro_art = pkg_builds / f"pkg-ipks-{slug}-{machine}-kernel" / slug / machine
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
            target_packages = {"kernel-devsrc", "kernel-module-foo", "kernel-modules", "linux-libc-headers"}
            for name in sorted(target_packages):
                make_dummy_ipk(
                    pro_art / f"targets/nanokvm-pro/{name}_6.18-r0_onekvm_nanokvm_pro.ipk",
                    name,
                    "6.18-r0",
                    "onekvm_nanokvm_pro",
                )

            # A workspace checkout can exercise the same transition check as publishing CI.
            distro = ROOT.parent / "onekvm-distro"
            policy_args = []
            if (distro / "scripts/check-feed-transition.py").is_file() and (distro / "scripts/feed_policy.py").is_file():
                policy_args = ["--distro-dir", str(distro)]
                excluded = (
                    "kernel", "kernel-image-6.18.67-onekvm", "kernel-vmlinux",
                    "base-files", "systemd-conf", "onekvm-persistence", "ffmpeg",
                )
                for name in excluded:
                    make_dummy_ipk(
                        pro_art / f"targets/nanokvm-pro/{name}_6.18-r0_onekvm_nanokvm_pro.ipk",
                        name,
                        "6.18-r0",
                        "onekvm_nanokvm_pro",
                    )

            cli_art = pkg_builds / f"pkg-ipks-{slug}-{machine}-cli-tools" / slug / machine
            make_dummy_ipk(
                cli_art / f"packages/{arch}/main/htop_3.4.0-r0_{arch}.ipk",
                "htop",
                "3.4.0-r0",
                arch,
            )
            # Every package-set runner may also emit shared allarch packages; keep one copy.
            make_dummy_ipk(
                cli_art / "packages/all/onekvm-feed-metadata_1.0-r2_all.ipk",
                "onekvm-feed-metadata",
                "1.0-r2",
                "all",
            )

            # 2) Git extension (tailscale)
            ts_path = UPD.write_git_extension(
                prev,
                ext_id="tailscale",
                repo="onekvm/onekvm-extension-tailscale",
                ref="v1.106.4",
                scope="arch",
                recipes=["onekvm-extension-tailscale", "tailscale"],
            )
            nb_path = UPD.write_git_extension(
                prev,
                ext_id="netbird",
                repo="onekvm/onekvm-extension-netbird",
                ref="v1.0.0",
                scope="arch",
            )
            for manifest in (ts_path, nb_path):
                data = json.loads(manifest.read_text(encoding="utf-8"))
                data["arches"] = [arch]
                manifest.write_text(json.dumps(data), encoding="utf-8")

            git_builds = root / "git-builds"
            ext_art = git_builds / f"git-ipks-{slug}-{machine}-s1" / slug / "tailscale" / arch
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
            ext_art_2 = git_builds / f"git-ipks-{slug}-{machine}-s2" / slug / "netbird" / arch
            make_dummy_ipk(
                ext_art_2 / f"onekvm-extension-netbird_1.0-r0_{arch}.ipk",
                "onekvm-extension-netbird",
                "1.0-r0",
                arch,
            )

            dest = root / "published"
            publish = [
                sys.executable, str(ROOT / "scripts/publish-feed.py"),
                "--channel-dir", str(prev), "--cache-dir", str(root / "cache"),
                "--indexer", indexer, "--gpg-home", str(gpg_home),
                "--local-baseline-root", str(dest), "--dest", str(dest),
                *policy_args,
            ]
            for args in (
                ["--packages", "kernel,cli-tools", "--extensions", "__NONE__", "--pkg-builds-dir", str(pkg_builds)],
                ["--packages", "__NONE__", "--extensions", "tailscale,netbird", "--git-builds-dir", str(git_builds)],
            ):
                result = subprocess.run([*publish, *args], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            expected_packages = {
                f"packages/{arch}/extensions": {"onekvm-extension-tailscale", "onekvm-extension-netbird"},
                f"packages/{arch}/main": {"linux-libc-headers-dev", "htop", "tailscale"},
                "packages/all": {"onekvm-feed-metadata"},
                "targets/nanokvm-pro": target_packages,
            }
            for subtree, expected in expected_packages.items():
                d = dest / "preview/0.2.0" / subtree
                stanzas = PUB.parse_packages_stanzas((d / "Packages").read_text(encoding="utf-8"))
                self.assertEqual({stanza["Package"] for stanza in stanzas}, expected)
                for stanza in stanzas:
                    self.assertEqual(PUB.sha256_file(d / stanza["Filename"]), stanza["SHA256sum"])
            for path in (dest / "preview/0.2.0").rglob("Packages"):
                verify = subprocess.run(
                    ["gpg", "--batch", "--homedir", str(gpg_home), "--verify", str(path.with_name("Packages.asc")), str(path)],
                    capture_output=True,
                )
                self.assertEqual(verify.returncode, 0, f"{path}: {verify.stderr.decode()}")


if __name__ == "__main__":
    unittest.main()
