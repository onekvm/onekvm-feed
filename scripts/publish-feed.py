#!/usr/bin/env python3
"""Stage, verify, sign (ECDSA P-256), and publish separated CPU-arch and target feeds."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_packages_stanzas(text: str) -> list[dict[str, str]]:
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last_key: str | None = None
    for raw in text.splitlines():
        if not raw.strip():
            if current:
                stanzas.append(current)
                current = {}
                last_key = None
            continue
        if raw[0].isspace() and last_key is not None:
            current[last_key] += "\n" + raw
        elif ":" in raw:
            key, val = raw.split(":", 1)
            last_key = key.strip()
            current[last_key] = val.strip()
    if current:
        stanzas.append(current)
    return stanzas


def download_verified(url: str, dest: Path, expected_sha256: str | None) -> None:
    if dest.is_file():
        if expected_sha256 is None or sha256_file(dest) == expected_sha256:
            return
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}")
    try:
        with urllib.request.urlopen(url, timeout=60) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out)
        if expected_sha256 is not None:
            actual = sha256_file(tmp)
            if actual != expected_sha256:
                raise ValueError(f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def resolve_p256_signing_key(gpg_home: Path, key_id: str | None) -> str:
    cmd = ["gpg", "--batch", "--homedir", str(gpg_home), "--with-colons", "--list-secret-keys"]
    if key_id:
        cmd.append(key_id)
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    fprs: list[str] = []
    want = False
    for line in out.splitlines():
        fields = line.split(":")
        if fields[0] == "sec":
            if len(fields) > 16 and fields[2] == "256" and fields[3] == "19" and fields[16] == "nistp256":
                want = True
            else:
                raise ValueError("OneKVM feeds require an ECDSA P-256 (nistp256) signing key")
        elif want and fields[0] == "fpr":
            fprs.append(fields[9])
            want = False
    if len(fprs) != 1:
        raise ValueError(f"expected exactly 1 ECDSA P-256 secret key in {gpg_home}, found {len(fprs)}")
    return fprs[0]


def sign_index(gpg_home: Path, signing_fpr: str, directory: Path) -> None:
    packages = directory / "Packages"
    sig = directory / "Packages.asc"
    subprocess.run(
        [
            "gpg",
            "--batch",
            "--yes",
            "--homedir",
            str(gpg_home),
            "--local-user",
            signing_fpr,
            "--digest-algo",
            "SHA256",
            "--armor",
            "--detach-sign",
            "--output",
            str(sig),
            str(packages),
        ],
        check=True,
    )


def resolve_product_for_machine(targets: dict[str, str], target_key: str) -> str:
    if target_key in targets:
        return target_key
    for product, machine in targets.items():
        if machine == target_key:
            return product
    raise ValueError(f"unknown target {target_key!r}")


def collect_extension_subtrees(manifest: dict, only_subtrees: set[str] | None) -> dict[str, list[tuple[str, str, str, str]]]:
    """Map relative subtree -> list of (repo, tag, filename, sha256)."""
    targets = manifest["targets"]
    by_subtree: dict[str, list[tuple[str, str, str, str]]] = {}

    for _ext_id, ext in manifest.get("extensions", {}).items():
        scope = ext["scope"]
        repo = ext["repository"]
        tag = ext["tag"]
        for target_key, items in ext["assets"].items():
            for item in items:
                name = item["name"]
                sha = item["sha256"]
                if scope == "all":
                    subtree = "packages/all"
                elif scope == "arch":
                    if name.endswith("_all.ipk"):
                        subtree = "packages/all"
                    elif name.startswith("onekvm-extension-"):
                        subtree = f"packages/{target_key}/extensions"
                    else:
                        subtree = f"packages/{target_key}/main"
                elif scope == "machine":
                    product = resolve_product_for_machine(targets, target_key)
                    subtree = f"targets/{product}"
                else:
                    raise ValueError(f"unsupported scope {scope!r}")

                if only_subtrees is not None and subtree not in only_subtrees:
                    continue
                by_subtree.setdefault(subtree, []).append((repo, tag, name, sha))

    return by_subtree


def hydrate_subtree(
    *,
    origin: str,
    rel_version: str,
    subtree: str,
    baseline_dir: Path,
    staged_dir: Path,
    cache_dir: Path,
    local_baseline_root: Path | None,
) -> None:
    sub_base = baseline_dir / subtree
    sub_staged = staged_dir / subtree
    text: str | None = None

    if local_baseline_root is not None:
        local_pkg = local_baseline_root / rel_version / subtree / "Packages"
        if local_pkg.is_file():
            text = local_pkg.read_text(encoding="utf-8")
            sub_base.mkdir(parents=True, exist_ok=True)
            (sub_base / "Packages").write_text(text, encoding="utf-8")
            sub_staged.mkdir(parents=True, exist_ok=True)
            for stanza in parse_packages_stanzas(text):
                fname = Path(stanza.get("Filename", "")).name
                if not fname:
                    continue
                src = local_pkg.parent / fname
                if src.is_file():
                    shutil.copy2(src, sub_staged / fname)
        return

    url = f"{origin.rstrip('/')}/{rel_version}/{subtree}/Packages"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return
        raise RuntimeError(f"HTTP {err.code} fetching baseline {url}") from err

    sub_base.mkdir(parents=True, exist_ok=True)
    (sub_base / "Packages").write_text(text, encoding="utf-8")
    sub_staged.mkdir(parents=True, exist_ok=True)
    for stanza in parse_packages_stanzas(text):
        fname = Path(stanza.get("Filename", "")).name
        if not fname:
            continue
        sha = stanza.get("SHA256sum")
        cached = cache_dir / "baseline" / rel_version / subtree / fname
        ipk_url = f"{origin.rstrip('/')}/{rel_version}/{subtree}/{fname}"
        download_verified(ipk_url, cached, sha)
        shutil.copy2(cached, sub_staged / fname)


def publish_manifest(
    *,
    manifest: dict,
    only_subtrees: set[str] | None,
    cache_dir: Path,
    indexer: Path,
    gpg_home: Path,
    signing_fpr: str,
    distro_dir: Path | None,
    local_baseline_root: Path | None,
    local_releases_dir: Path | None,
    dest: str | None,
    dry_run: bool,
) -> list[str]:
    system_version = manifest["system_version"]
    channel = manifest["channel"]
    origin = manifest["origin"]
    prefix = "preview/" if channel == "preview" else ""
    rel_version = f"{prefix}{system_version}"

    by_subtree = collect_extension_subtrees(manifest, only_subtrees)
    if not by_subtree:
        print("No matching extension subtrees to publish.")
        return []

    # When publishing an arch's extensions/, also hydrate its sibling main/
    # so enrich-extension-icons.py can compute companion Installed-Size.
    enrich_helpers: set[str] = set()
    for subtree in list(by_subtree.keys()):
        if subtree.startswith("packages/") and subtree.endswith("/extensions"):
            sibling_main = subtree[: -len("/extensions")] + "/main"
            if sibling_main not in by_subtree:
                enrich_helpers.add(sibling_main)

    subtrees_to_publish = sorted(by_subtree.keys())
    all_hydrated = sorted(set(subtrees_to_publish) | enrich_helpers)

    with tempfile.TemporaryDirectory(prefix="onekvm-feed-publish-") as tmp:
        root = Path(tmp)
        baseline_dir = root / "baseline"
        staged_dir = root / "staged"
        baseline_dir.mkdir(parents=True)
        staged_dir.mkdir(parents=True)

        for subtree in all_hydrated:
            hydrate_subtree(
                origin=origin,
                rel_version=rel_version,
                subtree=subtree,
                baseline_dir=baseline_dir,
                staged_dir=staged_dir,
                cache_dir=cache_dir,
                local_baseline_root=local_baseline_root,
            )

        for subtree, items in sorted(by_subtree.items()):
            sub_dir = staged_dir / subtree
            sub_dir.mkdir(parents=True, exist_ok=True)
            for repo, tag, name, sha in items:
                if local_releases_dir is not None:
                    src = local_releases_dir / repo / tag / name
                    if not src.is_file():
                        raise FileNotFoundError(f"missing local release asset {src}")
                    actual = sha256_file(src)
                    if actual != sha:
                        raise ValueError(f"SHA-256 mismatch for {src}: expected {sha}, got {actual}")
                    shutil.copy2(src, sub_dir / name)
                else:
                    cached = cache_dir / "releases" / repo / tag / name
                    url = f"https://github.com/{repo}/releases/download/{tag}/{name}"
                    download_verified(url, cached, sha)
                    shutil.copy2(cached, sub_dir / name)

        for subtree in all_hydrated:
            sub_dir = staged_dir / subtree
            if not sub_dir.is_dir():
                continue
            ipks = sorted(sub_dir.glob("*.ipk"))
            if ipks:
                subprocess.run(
                    [str(indexer), "--checksum", "sha256", "-f", "-p", "Packages", "."],
                    cwd=sub_dir,
                    check=True,
                    capture_output=True,
                )
                (sub_dir / "Packages.stamps").unlink(missing_ok=True)
            elif subtree in subtrees_to_publish:
                (sub_dir / "Packages").write_text("", encoding="utf-8")

        if distro_dir is not None:
            enrich = distro_dir / "scripts/enrich-extension-icons.py"
            if enrich.is_file():
                subprocess.run([sys.executable, str(enrich), str(staged_dir)], check=True)

        for subtree in subtrees_to_publish:
            sub_dir = staged_dir / subtree
            pkg_index = sub_dir / "Packages"
            with pkg_index.open("rb") as src, gzip.GzipFile(
                filename="", mode="wb", fileobj=(sub_dir / "Packages.gz").open("wb"), mtime=0
            ) as gz:
                shutil.copyfileobj(src, gz)
            sign_index(gpg_home, signing_fpr, sub_dir)

        if distro_dir is not None:
            transition = distro_dir / "scripts/check-feed-transition.py"
            if transition.is_file():
                subprocess.run(
                    [
                        sys.executable,
                        str(transition),
                        str(baseline_dir),
                        str(staged_dir),
                        "--opkg-lib",
                        str(indexer.parent),
                    ],
                    check=True,
                )

        for subtree in subtrees_to_publish:
            print(f"[{rel_version}/{subtree}] staged & signed (ECDSA P-256)")
            if dest and not dry_run:
                if "://" in dest or ":" in dest:
                    if dest.endswith(":") or dest.endswith(":/"):
                        remote_dest = f"{dest}{rel_version}/{subtree}"
                    else:
                        remote_dest = f"{dest.rstrip('/')}/{rel_version}/{subtree}"
                    subprocess.run(
                        [
                            "rsync",
                            "-a",
                            "--delete",
                            "--mkpath",
                            "--chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r",
                            f"{staged_dir / subtree}/",
                            f"{remote_dest}/",
                        ],
                        check=True,
                    )
                    print(f"[{rel_version}/{subtree}] published -> {remote_dest}/")
                else:
                    local_dest = Path(dest) / rel_version / subtree
                    local_dest.mkdir(parents=True, exist_ok=True)
                    subprocess.run(
                        ["rsync", "-a", "--delete", f"{staged_dir / subtree}/", f"{local_dest}/"],
                        check=True,
                    )
                    print(f"[{rel_version}/{subtree}] published -> {local_dest}/")

    return subtrees_to_publish


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument(
        "--subtrees",
        default="",
        help="Optional comma-separated subtree filter (e.g. packages/aarch64_cortex-a53/main)",
    )
    parser.add_argument("--gpg-home", type=Path, required=True)
    parser.add_argument("--gpg-key-id", default=None)
    parser.add_argument("--indexer", type=Path, default=None, help="Path to opkg-make-index")
    parser.add_argument("--distro-dir", type=Path, default=None, help="Path to onekvm-distro checkout")
    parser.add_argument("--cache-dir", type=Path, default=Path(tempfile.gettempdir()) / "onekvm-feed-cache")
    parser.add_argument("--local-baseline-root", type=Path, default=None)
    parser.add_argument("--local-releases-dir", type=Path, default=None)
    parser.add_argument("--dest", default=None, help="Publish destination (dir or rsync target)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    indexer = args.indexer
    if indexer is None:
        found = shutil.which("opkg-make-index")
        if not found:
            raise FileNotFoundError("opkg-make-index not found in PATH; pass --indexer")
        indexer = Path(found)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    signing_fpr = resolve_p256_signing_key(args.gpg_home, args.gpg_key_id)
    only = {s.strip() for s in args.subtrees.split(",") if s.strip()} if args.subtrees.strip() else None

    publish_manifest(
        manifest=manifest,
        only_subtrees=only,
        cache_dir=args.cache_dir,
        indexer=indexer,
        gpg_home=args.gpg_home,
        signing_fpr=signing_fpr,
        distro_dir=args.distro_dir,
        local_baseline_root=args.local_baseline_root,
        local_releases_dir=args.local_releases_dir,
        dest=args.dest,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
