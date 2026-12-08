#!/usr/bin/env python3
"""Stage, verify, sign (ECDSA P-256), and publish separated CPU-arch and target feeds."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEBUG_IPK_RE = re.compile(r"\.debug[0-9]{4}")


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
                raise ValueError(
                    f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}"
                )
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


INDEX_FILES = ("Packages", "Packages.gz", "Packages.asc")


def rsync_subtree(src: Path, dest: str, extra: list[str]) -> None:
    subprocess.run(["rsync", "-a", "--delete", *extra, f"{src}/", f"{dest}/"], check=True)
    # rsync's quick check compares size and whole-second mtime. Back-to-back publishes of
    # the same subtree can produce a same-size signature in the same second, so always
    # resend the small index files to keep Packages and Packages.asc in step.
    indexes = [str(src / name) for name in INDEX_FILES if (src / name).is_file()]
    if indexes:
        subprocess.run(["rsync", "-a", "--ignore-times", *extra, *indexes, f"{dest}/"], check=True)


def resolve_product_for_machine(targets: dict[str, str], target_key: str) -> str:
    if target_key in targets:
        return target_key
    for product, machine in targets.items():
        if machine == target_key:
            return product
    raise ValueError(f"unknown target {target_key!r}")


def route_ipk_subtree(scope: str, target_key: str, filename: str, targets: dict[str, str]) -> str:
    if scope == "all":
        return "packages/all"
    if scope == "arch":
        if filename.endswith("_all.ipk"):
            return "packages/all"
        if filename.startswith("onekvm-extension-"):
            return f"packages/{target_key}/extensions"
        return f"packages/{target_key}/main"
    if scope == "machine":
        product = resolve_product_for_machine(targets, target_key)
        return f"targets/{product}"
    raise ValueError(f"unsupported scope {scope!r}")


def _artifact_roots(root: Path, slug: str) -> list[Path]:
    """Find channel directories in single and multiple artifact downloads."""
    return [path for path in [root / slug, *sorted(root.glob(f"*/{slug}"))] if path.is_dir()]


def load_channel(
    channel_dir: Path,
    *,
    only_packages: set[str] | None,
    only_extensions: set[str] | None,
) -> tuple[dict, dict[str, dict], dict[str, dict]]:
    feed = json.loads((channel_dir / "feed.json").read_text(encoding="utf-8"))

    pkg_dir = channel_dir / "packages"
    packages: dict[str, dict] = {}
    if pkg_dir.is_dir():
        for pkg_file in sorted(pkg_dir.glob("*.json")):
            pkg_id = pkg_file.stem
            if only_packages is not None and pkg_id not in only_packages:
                continue
            packages[pkg_id] = json.loads(pkg_file.read_text(encoding="utf-8"))
    if only_packages is not None:
        missing = sorted(only_packages - set(packages.keys()))
        if missing:
            raise FileNotFoundError(
                f"requested package set(s) not found under {pkg_dir}: {', '.join(missing)}"
            )

    ext_dir = channel_dir / "extensions"
    extensions: dict[str, dict] = {}
    if ext_dir.is_dir():
        for ext_file in sorted(ext_dir.glob("*.json")):
            ext_id = ext_file.stem
            if only_extensions is not None and ext_id not in only_extensions:
                continue
            extensions[ext_id] = json.loads(ext_file.read_text(encoding="utf-8"))
    if only_extensions is not None:
        missing = sorted(only_extensions - set(extensions.keys()))
        if missing:
            raise FileNotFoundError(
                f"requested extension(s) not found under {ext_dir}: {', '.join(missing)}"
            )
    return feed, packages, extensions


def collect_items(
    *,
    feed: dict,
    packages: dict[str, dict],
    extensions: dict[str, dict],
    only_subtrees: set[str] | None,
    pkg_builds_dir: Path | None,
    git_builds_dir: Path | None,
    distro_dir: Path | None = None,
) -> dict[str, list[dict]]:
    """Map relative subtree -> list of item descriptors (kind='local'|'release')."""
    targets: dict[str, str] = feed["targets"]
    arches: dict[str, str] = feed["arches"]
    slug = f"{feed['system_version']}-{feed['channel']}"
    by_subtree: dict[str, list[dict]] = {}
    seen_per_subtree: dict[str, set[str]] = {}

    def add_item(subtree: str, item: dict) -> None:
        if only_subtrees is not None and subtree not in only_subtrees:
            return
        seen = seen_per_subtree.setdefault(subtree, set())
        if item["name"] in seen:
            return
        seen.add(item["name"])
        by_subtree.setdefault(subtree, []).append(item)

    # 1) Collect Linux/OE package builds from --pkg-builds-dir
    if packages:
        if pkg_builds_dir is None:
            raise ValueError("package sets selected, but --pkg-builds-dir was not provided")
        policy = None
        if distro_dir is not None:
            policy_path = distro_dir / "scripts/feed_policy.py"
            if policy_path.is_file():
                policy = runpy.run_path(str(policy_path))
        # Support either <pkg_builds_dir>/<slug>/<machine>/{packages,targets}/...
        # or downloaded artifact dirs <pkg_builds_dir>/pkg-ipks-*/<slug>/<machine>/{packages,targets}/...
        machine_roots: list[Path] = []
        for art_slug in _artifact_roots(pkg_builds_dir, slug):
            machine_roots.extend(p for p in sorted(art_slug.iterdir()) if p.is_dir())

        collected_pkg_count = 0
        for mroot in machine_roots:
            for ipk in sorted(mroot.rglob("*.ipk")):
                package = ipk.name.partition("_")[0]
                if policy is not None and (
                    policy["system_image_only"](package) or policy["withdrawn_from_feed"](package)
                ):
                    continue
                if DEBUG_IPK_RE.search(ipk.name):
                    raise ValueError(f"refusing debug-suffixed IPK from package build: {ipk.name}")
                rel_subtree = ipk.parent.relative_to(mroot).as_posix()
                add_item(rel_subtree, {"kind": "local", "path": ipk, "name": ipk.name})
                collected_pkg_count += 1
        if collected_pkg_count == 0:
            raise FileNotFoundError(
                f"no publishable IPKs found for package sets {sorted(packages.keys())} under {pkg_builds_dir}"
            )

    git_roots = _artifact_roots(git_builds_dir, slug) if git_builds_dir is not None else []
    # 2) Collect extension IPKs (both source='release' and source='git')
    for ext_id, ext in sorted(extensions.items()):
        source = ext["source"]
        scope = ext["scope"]
        if source == "release":
            repo = ext["repository"]
            tag = ext["tag"]
            for target_key, items in ext["assets"].items():
                for item in items:
                    name = item["name"]
                    sha = item["sha256"]
                    if DEBUG_IPK_RE.search(name):
                        raise ValueError(f"refusing debug-suffixed IPK in release feed: {name}")
                    subtree = route_ipk_subtree(scope, target_key, name, targets)
                    add_item(
                        subtree,
                        {"kind": "release", "repo": repo, "tag": tag, "name": name, "sha256": sha},
                    )
        elif source == "git":
            if git_builds_dir is None:
                raise ValueError(
                    f"extension {ext_id!r} uses source='git', but --git-builds-dir was not provided"
                )
            if scope == "arch":
                expected_targets = list(ext.get("arches") or arches.keys())
            elif scope == "all":
                expected_targets = ["all"]
            elif scope == "machine":
                raw_targets = ext.get("targets") or list(targets.keys())
                expected_targets = [resolve_product_for_machine(targets, t) for t in raw_targets]
            else:
                raise ValueError(f"unsupported scope {scope!r}")

            for target_key in expected_targets:
                subpath = Path(ext_id) / target_key
                # The flat local layout predates channel-qualified artifacts.
                ipks = [
                    ipk
                    for root in [*git_roots, git_builds_dir]
                    for ipk in sorted((root / subpath).glob("*.ipk"))
                ]
                if not ipks:
                    raise FileNotFoundError(
                        f"no built IPKs found for git extension {ext_id!r} target {target_key!r} under {git_builds_dir}"
                    )
                for ipk in ipks:
                    if DEBUG_IPK_RE.search(ipk.name):
                        raise ValueError(f"refusing debug-suffixed IPK from git build: {ipk.name}")
                    subtree = route_ipk_subtree(scope, target_key, ipk.name, targets)
                    add_item(subtree, {"kind": "local", "path": ipk, "name": ipk.name})
        else:
            raise ValueError(f"unsupported source {source!r} for extension {ext_id!r}")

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


def publish_channel(
    *,
    channel_dir: Path,
    only_packages: set[str] | None,
    only_extensions: set[str] | None,
    only_subtrees: set[str] | None,
    cache_dir: Path,
    indexer: Path,
    gpg_home: Path,
    signing_fpr: str,
    distro_dir: Path | None,
    local_baseline_root: Path | None,
    local_releases_dir: Path | None,
    pkg_builds_dir: Path | None,
    git_builds_dir: Path | None,
    dest: str | None,
    dry_run: bool,
) -> list[str]:
    feed, packages, extensions = load_channel(
        channel_dir,
        only_packages=only_packages,
        only_extensions=only_extensions,
    )
    system_version = feed["system_version"]
    channel = feed["channel"]
    origin = feed["origin"]
    prefix = "preview/" if channel == "preview" else ""
    rel_version = f"{prefix}{system_version}"

    by_subtree = collect_items(
        feed=feed,
        packages=packages,
        extensions=extensions,
        only_subtrees=only_subtrees,
        pkg_builds_dir=pkg_builds_dir,
        git_builds_dir=git_builds_dir,
        distro_dir=distro_dir,
    )
    if not by_subtree:
        print("No matching subtrees to publish.")
        return []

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
            for item in items:
                name = item["name"]
                if item["kind"] == "local":
                    shutil.copy2(item["path"], sub_dir / name)
                elif local_releases_dir is not None:
                    src = local_releases_dir / item["repo"] / item["tag"] / name
                    if not src.is_file():
                        raise FileNotFoundError(f"missing local release asset {src}")
                    actual = sha256_file(src)
                    if actual != item["sha256"]:
                        raise ValueError(
                            f"SHA-256 mismatch for {src}: expected {item['sha256']}, got {actual}"
                        )
                    shutil.copy2(src, sub_dir / name)
                else:
                    cached = cache_dir / "releases" / item["repo"] / item["tag"] / name
                    url = f"https://github.com/{item['repo']}/releases/download/{item['tag']}/{name}"
                    download_verified(url, cached, item["sha256"])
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
            with pkg_index.open("rb") as src, (sub_dir / "Packages.gz").open("wb") as raw_gz:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw_gz, mtime=0) as gz:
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
                    rsync_subtree(
                        staged_dir / subtree,
                        remote_dest,
                        ["--mkpath", "--chmod=Du=rwx,Dg=rx,Do=rx,Fu=rw,Fg=r,Fo=r"],
                    )
                    print(f"[{rel_version}/{subtree}] published -> {remote_dest}/")
                else:
                    local_dest = Path(dest) / rel_version / subtree
                    local_dest.mkdir(parents=True, exist_ok=True)
                    rsync_subtree(staged_dir / subtree, str(local_dest), [])
                    print(f"[{rel_version}/{subtree}] published -> {local_dest}/")

    return subtrees_to_publish


def _parse_optional_set(raw: str | None) -> set[str] | None:
    if raw is None:
        return None
    if raw == "__NONE__":
        return set()
    items = {s.strip() for s in raw.split(",") if s.strip()}
    return items if items else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--channel-dir",
        type=Path,
        required=True,
        help="Path to feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>",
    )
    parser.add_argument(
        "--packages",
        default=None,
        help="Optional comma-separated package set IDs (or __NONE__ to skip packages)",
    )
    parser.add_argument(
        "--extensions",
        default=None,
        help="Optional comma-separated extension IDs (or __NONE__ to skip extensions)",
    )
    parser.add_argument(
        "--subtrees",
        default="",
        help="Optional comma-separated subtree filter (e.g. packages/aarch64_cortex-a53/main)",
    )
    parser.add_argument("--gpg-home", type=Path, required=True)
    parser.add_argument("--gpg-key-id", default=None)
    parser.add_argument("--indexer", type=Path, default=None, help="Path to opkg-make-index")
    parser.add_argument("--distro-dir", type=Path, default=None, help="Path to onekvm-distro checkout")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "onekvm-feed-cache",
    )
    parser.add_argument("--local-baseline-root", type=Path, default=None)
    parser.add_argument("--local-releases-dir", type=Path, default=None)
    parser.add_argument("--pkg-builds-dir", type=Path, default=None)
    parser.add_argument("--git-builds-dir", type=Path, default=None)
    parser.add_argument("--dest", default=None, help="Publish destination (dir or rsync target)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    indexer = args.indexer
    if indexer is None:
        found = shutil.which("opkg-make-index")
        if not found:
            raise FileNotFoundError("opkg-make-index not found in PATH; pass --indexer")
        indexer = Path(found)

    signing_fpr = resolve_p256_signing_key(args.gpg_home, args.gpg_key_id)
    only_pkgs = _parse_optional_set(args.packages)
    only_exts = _parse_optional_set(args.extensions)
    only_subtrees = {s.strip() for s in args.subtrees.split(",") if s.strip()} if args.subtrees.strip() else None

    publish_channel(
        channel_dir=args.channel_dir,
        only_packages=only_pkgs,
        only_extensions=only_exts,
        only_subtrees=only_subtrees,
        cache_dir=args.cache_dir,
        indexer=indexer,
        gpg_home=args.gpg_home,
        signing_fpr=signing_fpr,
        distro_dir=args.distro_dir,
        local_baseline_root=args.local_baseline_root,
        local_releases_dir=args.local_releases_dir,
        pkg_builds_dir=args.pkg_builds_dir,
        git_builds_dir=args.git_builds_dir,
        dest=args.dest,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
