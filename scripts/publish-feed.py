#!/usr/bin/env python3
"""Stage, verify, sign (ECDSA P-256), and publish OneKVM feeds from feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>.json."""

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

CHANNELS = ("main", "onekvm", "onekvm-extensions")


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


def channel_for_ipk(filename: str, machine: str) -> str:
    if filename.startswith("onekvm-extension-"):
        return "onekvm-extensions"
    machine_arch = machine.replace("-", "_")
    if filename.endswith(f"_{machine_arch}.ipk"):
        return "onekvm"
    return "main"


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


def sign_index(gpg_home: Path, signing_fpr: str, channel_dir: Path) -> None:
    packages = channel_dir / "Packages"
    sig = channel_dir / "Packages.asc"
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


def write_channel_metadata(
    staged: Path,
    *,
    origin: str,
    rel_path: str,
    product: str,
    system_version: str,
    machine: str,
    channel: str,
    present_channels: list[str],
    has_extensions: bool,
) -> None:
    base = f"{origin.rstrip('/')}/{rel_path}"
    lines = [
        f"# Example opkg feed for {product} {system_version}",
        "# Install as /etc/opkg/onekvm-feed.conf on devices that already run this system version.",
        "# Channels: main (tune + all), onekvm (machine), onekvm-extensions.",
        "# Marketplace custom sources use /etc/opkg/onekvm-ext-{name}.conf (one source per file).",
        "# Critical system components are updated only through signed sqfs system images.",
        "#",
        f"src onekvm-metadata {base}/main",
    ]
    for ch in present_channels:
        lines.append(f"src onekvm-{ch} {base}/{ch}")
    if has_extensions:
        lines.append(f"src onekvm-extensions {base}/onekvm-extensions")
    (staged / "feeds.conf.example").write_text("\n".join(lines) + "\n", encoding="utf-8")

    meta = {
        "format": "onekvm-feed-channel",
        "version": 1,
        "product": product,
        "system_version": system_version,
        "machine": machine,
        "release_channel": channel,
        "base_url": base,
        "channels": present_channels,
        "extensions_path": "onekvm-extensions" if has_extensions else None,
        "system_update": "sqfs",
        "notes": (
            "Optional runtime and development IPKs (no dbg/src/doc/ptest or critical system components). "
            "Public dirs are main/onekvm plus onekvm-extensions/. "
            "Critical components and system version changes require a signed sqfs system update."
        ),
    }
    (staged / "channel.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def hydrate_baseline(
    *,
    origin: str,
    rel_path: str,
    baseline_dir: Path,
    staged_dir: Path,
    cache_dir: Path,
    local_baseline_root: Path | None,
) -> None:
    for ch in CHANNELS:
        ch_base = baseline_dir / ch
        ch_staged = staged_dir / ch
        text: str | None = None

        if local_baseline_root is not None:
            local_pkg = local_baseline_root / rel_path / ch / "Packages"
            if local_pkg.is_file():
                text = local_pkg.read_text(encoding="utf-8")
                ch_base.mkdir(parents=True, exist_ok=True)
                (ch_base / "Packages").write_text(text, encoding="utf-8")
                ch_staged.mkdir(parents=True, exist_ok=True)
                for stanza in parse_packages_stanzas(text):
                    fname = Path(stanza.get("Filename", "")).name
                    if not fname:
                        continue
                    src = local_pkg.parent / fname
                    if src.is_file():
                        shutil.copy2(src, ch_staged / fname)
            continue

        url = f"{origin.rstrip('/')}/{rel_path}/{ch}/Packages"
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            if err.code == 404:
                continue
            raise RuntimeError(f"HTTP {err.code} fetching baseline {url}") from err

        ch_base.mkdir(parents=True, exist_ok=True)
        (ch_base / "Packages").write_text(text, encoding="utf-8")
        ch_staged.mkdir(parents=True, exist_ok=True)
        for stanza in parse_packages_stanzas(text):
            fname = Path(stanza.get("Filename", "")).name
            if not fname:
                continue
            sha = stanza.get("SHA256sum")
            cached = cache_dir / "baseline" / rel_path / ch / fname
            ipk_url = f"{origin.rstrip('/')}/{rel_path}/{ch}/{fname}"
            download_verified(ipk_url, cached, sha)
            shutil.copy2(cached, ch_staged / fname)


def overlay_extensions(
    *,
    manifest: dict,
    product: str,
    machine: str,
    arch: str,
    staged_dir: Path,
    cache_dir: Path,
    local_releases_dir: Path | None,
) -> int:
    count = 0
    for ext_id, ext in manifest.get("extensions", {}).items():
        scope = ext["scope"]
        repo = ext["repository"]
        tag = ext["tag"]
        assets = ext["assets"]

        selected_targets: list[str] = []
        if scope == "arch":
            if arch in assets:
                selected_targets.append(arch)
        elif scope == "all":
            if "all" in assets:
                selected_targets.append("all")
        elif scope == "machine":
            for candidate in (machine, product):
                if candidate in assets:
                    selected_targets.append(candidate)

        for target in selected_targets:
            for item in assets[target]:
                name = item["name"]
                sha = item["sha256"]
                ch = channel_for_ipk(name, machine)
                ch_dir = staged_dir / ch
                ch_dir.mkdir(parents=True, exist_ok=True)

                if local_releases_dir is not None:
                    src = local_releases_dir / repo / tag / name
                    if not src.is_file():
                        raise FileNotFoundError(f"missing local release asset {src}")
                    actual = sha256_file(src)
                    if actual != sha:
                        raise ValueError(
                            f"SHA-256 mismatch for {src}: expected {sha}, got {actual}"
                        )
                    shutil.copy2(src, ch_dir / name)
                else:
                    cached = cache_dir / "releases" / repo / tag / name
                    url = f"https://github.com/{repo}/releases/download/{tag}/{name}"
                    download_verified(url, cached, sha)
                    shutil.copy2(cached, ch_dir / name)
                count += 1
    return count


def build_product_feed(
    *,
    manifest: dict,
    product: str,
    work_root: Path,
    cache_dir: Path,
    indexer: Path,
    gpg_home: Path,
    signing_fpr: str,
    distro_dir: Path | None,
    local_baseline_root: Path | None,
    local_releases_dir: Path | None,
    dest: str | None,
    dry_run: bool,
) -> Path:
    spec = manifest["products"][product]
    machine = spec["machine"]
    arch = spec["arch"]
    system_version = manifest["system_version"]
    channel = manifest["channel"]
    origin = manifest["origin"]
    prefix = "preview/" if channel == "preview" else ""
    rel_path = f"{prefix}{product}/{system_version}"

    prod_root = work_root / product
    baseline_dir = prod_root / "baseline"
    staged_dir = prod_root / "staged"
    baseline_dir.mkdir(parents=True, exist_ok=True)
    staged_dir.mkdir(parents=True, exist_ok=True)

    hydrate_baseline(
        origin=origin,
        rel_path=rel_path,
        baseline_dir=baseline_dir,
        staged_dir=staged_dir,
        cache_dir=cache_dir,
        local_baseline_root=local_baseline_root,
    )
    ext_added = overlay_extensions(
        manifest=manifest,
        product=product,
        machine=machine,
        arch=arch,
        staged_dir=staged_dir,
        cache_dir=cache_dir,
        local_releases_dir=local_releases_dir,
    )

    present_main_channels: list[str] = []
    has_extensions = False
    for ch in CHANNELS:
        ch_dir = staged_dir / ch
        ipks = sorted(ch_dir.glob("*.ipk")) if ch_dir.is_dir() else []
        if not ipks:
            if ch_dir.is_dir():
                shutil.rmtree(ch_dir)
            continue
        subprocess.run(
            [str(indexer), "--checksum", "sha256", "-f", "-p", "Packages", "."],
            cwd=ch_dir,
            check=True,
            capture_output=True,
        )
        (ch_dir / "Packages.stamps").unlink(missing_ok=True)
        if ch == "onekvm-extensions":
            has_extensions = True
        else:
            present_main_channels.append(ch)

    if not present_main_channels and not has_extensions:
        print(f"[{product}] empty feed (no baseline and no matching extensions); skipping")
        return staged_dir

    if distro_dir is not None:
        enrich = distro_dir / "scripts/enrich-extension-icons.py"
        if enrich.is_file():
            subprocess.run([sys.executable, str(enrich), str(staged_dir)], check=True)

    for ch in CHANNELS:
        ch_dir = staged_dir / ch
        pkg_index = ch_dir / "Packages"
        if not pkg_index.is_file():
            continue
        with pkg_index.open("rb") as src, gzip.GzipFile(
            filename="", mode="wb", fileobj=(ch_dir / "Packages.gz").open("wb"), mtime=0
        ) as gz:
            shutil.copyfileobj(src, gz)
        sign_index(gpg_home, signing_fpr, ch_dir)

    write_channel_metadata(
        staged_dir,
        origin=origin,
        rel_path=rel_path,
        product=product,
        system_version=system_version,
        machine=machine,
        channel=channel,
        present_channels=sorted(present_main_channels),
        has_extensions=has_extensions,
    )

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

    print(
        f"[{product}] staged {rel_path}: channels={present_main_channels} "
        f"extensions={'yes' if has_extensions else 'no'} overlaid_ipks={ext_added}"
    )

    if dest and not dry_run:
        if "://" in dest or ":" in dest:
            if dest.endswith(":") or dest.endswith(":/"):
                remote_dest = f"{dest}{rel_path}"
            else:
                remote_dest = f"{dest.rstrip('/')}/{rel_path}"
            subprocess.run(
                [
                    "rsync",
                    "-a",
                    "--delete",
                    "--mkpath",
                    "--chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r",
                    f"{staged_dir}/",
                    f"{remote_dest}/",
                ],
                check=True,
            )
            print(f"[{product}] published -> {remote_dest}/")
        else:
            local_dest = Path(dest) / rel_path
            local_dest.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["rsync", "-a", "--delete", f"{staged_dir}/", f"{local_dest}/"],
                check=True,
            )
            print(f"[{product}] published -> {local_dest}/")

    return staged_dir


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--products", default="", help="Comma-separated product subset (default: all)")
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

    all_products = list(manifest["products"].keys())
    if args.products.strip():
        selected = [p.strip() for p in args.products.split(",") if p.strip()]
        unknown = [p for p in selected if p not in manifest["products"]]
        if unknown:
            raise ValueError(f"unknown products: {unknown}")
    else:
        selected = all_products

    with tempfile.TemporaryDirectory(prefix="onekvm-feed-publish-") as tmp:
        work_root = Path(tmp)
        for product in selected:
            build_product_feed(
                manifest=manifest,
                product=product,
                work_root=work_root,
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
