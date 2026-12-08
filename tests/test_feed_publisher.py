"""End-to-end tests for onekvm-feed manifest validation, update, promotion, and publishing."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DISTRO = Path("/data/projects/onekvm/onekvm-distro")
INDEXER = DISTRO / ".oe/build/tmp/sysroots-components/x86_64/opkg-utils-native/usr/bin/opkg-make-index"


def make_ipk(directory: Path, pkg: str, version: str, arch: str, depends: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    control = (
        f"Package: {pkg}\n"
        f"Version: {version}\n"
        f"Architecture: {arch}\n"
        f"Maintainer: Test\n"
        f"Description: Test package\n"
    )
    if depends:
        control += f"Depends: {depends}\n"
    members = [("debian-binary", b"2.0\n")]
    for arc_name, files in [("control.tar.gz", {"control": control.encode()}), ("data.tar.gz", {})]:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for fname, data in files.items():
                ti = tarfile.TarInfo(fname)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        members.append((arc_name, buf.getvalue()))
    path = directory / f"{pkg}_{version}_{arch}.ipk"
    with path.open("wb") as out:
        out.write(b"!<arch>\n")
        for mname, data in members:
            out.write(f"{mname + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n".encode())
            out.write(data)
            if len(data) % 2:
                out.write(b"\n")
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ManifestValidationAndUpdateTests(unittest.TestCase):
    def test_checked_in_manifests_are_valid(self):
        res = subprocess.run(
            [sys.executable, str(ROOT / "scripts/validate-manifests.py")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_update_and_promote_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            feeds = root / "feeds/0.y.z/0.2.z/0.2.0"
            feeds.mkdir(parents=True)
            for ch in ("preview", "stable"):
                (feeds / f"{ch}.json").write_text(
                    (ROOT / f"feeds/0.y.z/0.2.z/0.2.0/{ch}.json").read_text(encoding="utf-8"),
                    encoding="utf-8",
                )
            rel_manifest = root / "release-manifest.json"
            rel_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "extension_id": "tailscale",
                        "repository": "onekvm/onekvm-extension-tailscale",
                        "tag": "v1.106.4",
                        "commit": "8b8c7beb38747b53dd4fc6ce55349d5d1858fb37",
                        "target_version": "0.2.0-preview",
                        "scope": "arch",
                        "assets": {
                            "aarch64_cortex-a53": [
                                {
                                    "name": "onekvm-extension-tailscale_1.106.4-r12_aarch64_cortex-a53.ipk",
                                    "sha256": "a" * 64,
                                }
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )

            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/update-manifest.py"),
                    "--feeds-dir",
                    str(root / "feeds"),
                    "--system-version",
                    "0.2.0",
                    "--channel",
                    "preview",
                    "--from-file",
                    str(rel_manifest),
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/update-manifest.py"),
                    "--feeds-dir",
                    str(root / "feeds"),
                    "--system-version",
                    "0.2.0",
                    "--channel",
                    "stable",
                    "--promote-from",
                    "preview",
                    "--extension",
                    "tailscale",
                ],
                check=True,
                capture_output=True,
            )
            val = subprocess.run(
                [sys.executable, str(ROOT / "scripts/validate-manifests.py"), "--feeds-dir", str(root / "feeds")],
                capture_output=True,
                text=True,
            )
            self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
            stable = json.loads((feeds / "stable.json").read_text())
            self.assertEqual(stable["extensions"]["tailscale"]["tag"], "v1.106.4")


@unittest.skipUnless(INDEXER.is_file() and DISTRO.is_dir(), "requires local opkg-make-index and onekvm-distro")
class PublishFeedEndToEndTests(unittest.TestCase):
    def test_publishes_separated_arch_all_and_target_feeds_with_p256(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gpg_home = root / "gpg"
            gpg_home.mkdir(mode=0o700)
            subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--homedir",
                    str(gpg_home),
                    "--pinentry-mode",
                    "loopback",
                    "--passphrase",
                    "",
                    "--quick-generate-key",
                    "OneKVM Release Feed <release@onekvm.org>",
                    "nistp256",
                    "sign",
                    "0",
                ],
                check=True,
                capture_output=True,
            )
            try:
                # 1. Seed a baseline feed under preview/0.2.0/{packages/all,packages/aarch64_cortex-a53/main}
                baseline = root / "baseline"
                all_base = baseline / "preview/0.2.0/packages/all"
                make_ipk(all_base, "onekvm-feed-metadata", "1.0-r0", "all")
                subprocess.run(
                    [str(INDEXER), "--checksum", "sha256", "-f", "-p", "Packages", "."],
                    cwd=all_base,
                    check=True,
                    capture_output=True,
                )
                a53_main = baseline / "preview/0.2.0/packages/aarch64_cortex-a53/main"
                make_ipk(a53_main, "iperf3", "3.21-r0", "aarch64_cortex-a53")
                subprocess.run(
                    [str(INDEXER), "--checksum", "sha256", "-f", "-p", "Packages", "."],
                    cwd=a53_main,
                    check=True,
                    capture_output=True,
                )

                # 2. Seed local releases: arch (Tailscale), all (demo-all), machine (nanokvm-oled)
                releases = root / "releases"
                ts_dir = releases / "onekvm/onekvm-extension-tailscale/v1.106.4"
                ts_ext = make_ipk(ts_dir, "onekvm-extension-tailscale", "1.106.4-r12", "aarch64_cortex-a53")
                ts_bin = make_ipk(ts_dir, "tailscale", "1.106.4-r0.onekvm1", "aarch64_cortex-a53")

                all_dir = releases / "onekvm/onekvm-extension-demo/v1.0.0"
                all_ext = make_ipk(all_dir, "onekvm-extension-demo", "1.0.0-r0", "all")

                oled_dir = releases / "onekvm/onekvm-extension-nanokvm-oled/v1.0.0"
                oled_ext = make_ipk(oled_dir, "onekvm-extension-nanokvm-oled", "1.0.0-r0", "onekvm_nanokvm")

                manifest = json.loads((ROOT / "feeds/0.y.z/0.2.z/0.2.0/preview.json").read_text())
                manifest["extensions"] = {
                    "tailscale": {
                        "repository": "onekvm/onekvm-extension-tailscale",
                        "tag": "v1.106.4",
                        "scope": "arch",
                        "assets": {
                            "aarch64_cortex-a53": [
                                {"name": ts_ext.name, "sha256": sha256(ts_ext)},
                                {"name": ts_bin.name, "sha256": sha256(ts_bin)},
                            ]
                        },
                    },
                    "demo": {
                        "repository": "onekvm/onekvm-extension-demo",
                        "tag": "v1.0.0",
                        "scope": "all",
                        "assets": {"all": [{"name": all_ext.name, "sha256": sha256(all_ext)}]},
                    },
                    "nanokvm-oled": {
                        "repository": "onekvm/onekvm-extension-nanokvm-oled",
                        "tag": "v1.0.0",
                        "scope": "machine",
                        "assets": {"nanokvm": [{"name": oled_ext.name, "sha256": sha256(oled_ext)}]},
                    },
                }
                mf_path = root / "preview.json"
                mf_path.write_text(json.dumps(manifest), encoding="utf-8")

                dest = root / "dest"
                res = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts/publish-feed.py"),
                        "--manifest",
                        str(mf_path),
                        "--gpg-home",
                        str(gpg_home),
                        "--indexer",
                        str(INDEXER),
                        "--distro-dir",
                        str(DISTRO),
                        "--local-baseline-root",
                        str(baseline),
                        "--local-releases-dir",
                        str(releases),
                        "--dest",
                        str(dest),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

                pub = dest / "preview/0.2.0"
                # packages/all retained onekvm-feed-metadata + added allarch demo extension
                all_idx = (pub / "packages/all/Packages").read_text()
                self.assertIn("Package: onekvm-feed-metadata\n", all_idx)
                self.assertIn("Package: onekvm-extension-demo\n", all_idx)
                # packages/aarch64_cortex-a53/main retained iperf3 + added tailscale
                main_idx = (pub / "packages/aarch64_cortex-a53/main/Packages").read_text()
                self.assertIn("Package: iperf3\n", main_idx)
                self.assertIn("Package: tailscale\n", main_idx)
                # packages/aarch64_cortex-a53/extensions has onekvm-extension-tailscale (single shared copy!)
                ext_idx = (pub / "packages/aarch64_cortex-a53/extensions/Packages").read_text()
                self.assertIn("Package: onekvm-extension-tailscale\n", ext_idx)
                # targets/nanokvm has board-specific oled extension
                tgt_idx = (pub / "targets/nanokvm/Packages").read_text()
                self.assertIn("Package: onekvm-extension-nanokvm-oled\n", tgt_idx)

                # Verify ECDSA P-256 signature on every published subtree
                for sub in (
                    "packages/all",
                    "packages/aarch64_cortex-a53/main",
                    "packages/aarch64_cortex-a53/extensions",
                    "targets/nanokvm",
                ):
                    idx = pub / sub / "Packages"
                    subprocess.run(
                        ["gpg", "--homedir", str(gpg_home), "--verify", str(idx) + ".asc", str(idx)],
                        check=True,
                        capture_output=True,
                    )
                    pkts = subprocess.run(
                        ["gpg", "--list-packets", str(idx) + ".asc"],
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout
                    self.assertIn(":signature packet: algo 19,", pkts)
                    self.assertIn("digest algo 8,", pkts)
            finally:
                subprocess.run(["gpgconf", "--homedir", str(gpg_home), "--kill", "all"], check=False)


if __name__ == "__main__":
    unittest.main()
