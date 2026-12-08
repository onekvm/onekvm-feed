#!/usr/bin/env python3
"""Create, update, or promote manifests under feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>/{packages,extensions}/."""

from __future__ import annotations

import argparse
import importlib.util as _iu
import json
import sys
import urllib.request
from pathlib import Path

_VAL_SPEC = _iu.spec_from_file_location(
    "validate_manifests", Path(__file__).resolve().parent / "validate-manifests.py"
)
assert _VAL_SPEC and _VAL_SPEC.loader
_VAL = _iu.module_from_spec(_VAL_SPEC)
_VAL_SPEC.loader.exec_module(_VAL)


def channel_dir(feeds_dir: Path, system_version: str, channel: str) -> Path:
    parts = system_version.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"system_version must be x.y.z, got {system_version!r}")
    if channel not in ("preview", "stable"):
        raise ValueError(f"channel must be preview or stable, got {channel!r}")
    x, y, z = parts
    return feeds_dir / f"{x}.y.z" / f"{x}.{y}.z" / f"{x}.{y}.{z}" / channel


def load_release_manifest(from_file: Path | None, repo: str | None, tag: str | None) -> dict:
    if from_file is not None:
        return json.loads(from_file.read_text(encoding="utf-8"))
    if not repo or not tag:
        raise ValueError("provide either --from-file or both --repo and --tag")
    url = f"https://github.com/{repo}/releases/download/{tag}/release-manifest.json"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def write_package_set(
    chan_dir: Path,
    *,
    pkg_id: str,
    scope: str,
    recipes: list[str],
    build_kernel: bool = False,
    include_runtime_deps: bool = True,
    description: str | None = None,
) -> Path:
    entry: dict = {}
    if description:
        entry["description"] = description
    entry["scope"] = scope
    if build_kernel:
        entry["build_kernel"] = True
    if recipes:
        entry["recipes"] = recipes
    entry["include_runtime_deps"] = include_runtime_deps
    pkg_dir = chan_dir / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    out = pkg_dir / f"{pkg_id}.json"
    out.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return out


def write_release_extension(chan_dir: Path, rel_manifest: dict) -> Path:
    ext_id = rel_manifest["extension_id"]
    entry: dict = {
        "source": "release",
        "repository": rel_manifest["repository"],
        "tag": rel_manifest["tag"],
        "scope": rel_manifest["scope"],
        "assets": rel_manifest["assets"],
    }
    if rel_manifest.get("commit"):
        entry["commit"] = rel_manifest["commit"]
    ext_dir = chan_dir / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    out = ext_dir / f"{ext_id}.json"
    out.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return out


def write_git_extension(
    chan_dir: Path,
    *,
    ext_id: str,
    repo: str,
    ref: str,
    scope: str,
    recipes: list[str] | None = None,
    packages: list[str] | None = None,
    layer: str | None = None,
) -> Path:
    channel = chan_dir.name
    if channel == "stable" and not _VAL.is_pinned_stable_ref(ref):
        raise ValueError(f"stable channel requires a tag or 40-char commit SHA, got {ref!r}")
    entry: dict = {
        "source": "git",
        "repository": repo,
        "ref": ref,
        "scope": scope,
    }
    if recipes:
        entry["recipes"] = recipes
    if packages:
        entry["packages"] = packages
    if layer and layer != "oe-recipes":
        entry["layer"] = layer
    ext_dir = chan_dir / "extensions"
    ext_dir.mkdir(parents=True, exist_ok=True)
    out = ext_dir / f"{ext_id}.json"
    out.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    return out


def promote(
    src_chan: Path,
    dst_chan: Path,
    extension_ids: list[str] | None,
    package_ids: list[str] | None = None,
) -> list[str]:
    promoted: list[str] = []

    if package_ids is not None:
        src_pkg_dir = src_chan / "packages"
        dst_pkg_dir = dst_chan / "packages"
        avail_pkgs = {p.stem: p for p in sorted(src_pkg_dir.glob("*.json"))} if src_pkg_dir.is_dir() else {}
        dst_pkg_dir.mkdir(parents=True, exist_ok=True)
        for pkg_id in package_ids:
            if pkg_id not in avail_pkgs:
                raise KeyError(f"package set {pkg_id!r} not found in {src_pkg_dir}")
            payload = json.loads(avail_pkgs[pkg_id].read_text(encoding="utf-8"))
            (dst_pkg_dir / f"{pkg_id}.json").write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
            promoted.append(f"packages/{pkg_id}")

    if extension_ids is not None or package_ids is None:
        src_ext_dir = src_chan / "extensions"
        dst_ext_dir = dst_chan / "extensions"
        if not src_ext_dir.is_dir():
            if extension_ids:
                raise FileNotFoundError(f"no extensions directory under {src_chan}")
            return promoted
        available = {p.stem: p for p in sorted(src_ext_dir.glob("*.json"))}
        targets = extension_ids if extension_ids else sorted(available.keys())
        dst_ext_dir.mkdir(parents=True, exist_ok=True)
        for ext_id in targets:
            if ext_id not in available:
                raise KeyError(f"extension {ext_id!r} not found in {src_ext_dir}")
            payload = json.loads(available[ext_id].read_text(encoding="utf-8"))
            if dst_chan.name == "stable" and payload.get("source") == "git":
                ref = payload.get("ref", "")
                if not _VAL.is_pinned_stable_ref(ref):
                    raise ValueError(
                        f"cannot promote {ext_id!r} to stable with floating ref {ref!r}; pin a tag or 40-char commit SHA first"
                    )
            (dst_ext_dir / f"{ext_id}.json").write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
            promoted.append(ext_id)
    return promoted


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--feeds-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "feeds",
    )
    parser.add_argument("--system-version", required=True, help="e.g. 0.2.0")
    parser.add_argument("--channel", required=True, choices=("preview", "stable"))

    # Linux package set inputs
    parser.add_argument("--package-set", help="Write a Linux/OE package set under packages/<id>.json")
    parser.add_argument("--build-kernel", action="store_true", help="Also run 'make build kernel' (scope=machine)")
    parser.add_argument("--no-runtime-deps", action="store_true", help="Set include_runtime_deps=false")
    parser.add_argument("--description", default=None)

    # Release-mode inputs
    parser.add_argument("--from-file", type=Path, help="Local release-manifest.json path (source=release)")
    parser.add_argument("--repo", help="Extension GitHub repo (<owner>/<repo>)")
    parser.add_argument("--tag", help="Extension GitHub Release tag (source=release)")

    # Git-mode inputs
    parser.add_argument("--git", action="store_true", help="Write a source=git extension manifest")
    parser.add_argument("--ref", help="Git tag, branch (preview only), or 40-char commit SHA (source=git)")
    parser.add_argument("--scope", choices=("arch", "all", "machine"), default="arch")
    parser.add_argument("--recipe", action="append", dest="recipes", help="BitBake recipe PN (repeatable)")
    parser.add_argument("--package", action="append", dest="packages", help="Collected IPK name override (repeatable)")
    parser.add_argument("--layer", default=None, help="OE layer path inside repo (default: oe-recipes)")

    # Promotion inputs
    parser.add_argument(
        "--promote-from",
        choices=("preview", "stable"),
        help="Promote manifests from another channel of the same system_version",
    )
    parser.add_argument(
        "--promote-package-set",
        action="append",
        dest="promote_packages",
        help="Package set ID to promote (repeatable)",
    )
    parser.add_argument(
        "--extension",
        action="append",
        dest="extensions",
        help="Extension ID (for --git or --promote-from; repeatable for promote)",
    )
    args = parser.parse_args()

    dst_chan = channel_dir(args.feeds_dir, args.system_version, args.channel)
    if not (dst_chan / "feed.json").is_file():
        print(f"error: feed.json not found under {dst_chan}", file=sys.stderr)
        return 1

    if args.promote_from:
        src_chan = channel_dir(args.feeds_dir, args.system_version, args.promote_from)
        promoted = promote(src_chan, dst_chan, args.extensions, args.promote_packages)
        print(f"Promoted {promoted} -> {dst_chan}")
        return 0

    if args.package_set:
        if not args.recipes and not args.build_kernel:
            print("error: --package-set requires at least one --recipe or --build-kernel", file=sys.stderr)
            return 2
        out = write_package_set(
            dst_chan,
            pkg_id=args.package_set,
            scope=args.scope,
            recipes=args.recipes or [],
            build_kernel=args.build_kernel,
            include_runtime_deps=not args.no_runtime_deps,
            description=args.description,
        )
        print(f"Wrote Linux package set manifest: {out}")
        return 0

    if args.git:
        if not args.extensions or len(args.extensions) != 1 or not args.repo or not args.ref:
            print("error: --git requires exactly one --extension, --repo, and --ref", file=sys.stderr)
            return 2
        out = write_git_extension(
            dst_chan,
            ext_id=args.extensions[0],
            repo=args.repo,
            ref=args.ref,
            scope=args.scope,
            recipes=args.recipes,
            packages=args.packages,
            layer=args.layer,
        )
        print(f"Wrote git extension manifest: {out}")
        return 0

    rel = load_release_manifest(args.from_file, args.repo, args.tag)
    out = write_release_extension(dst_chan, rel)
    print(f"Wrote release extension manifest: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
