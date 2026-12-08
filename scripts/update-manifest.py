#!/usr/bin/env python3
"""Add, update, or promote an extension entry in feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/{preview,stable}.json."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path


def manifest_path(feeds_dir: Path, system_version: str, channel: str) -> Path:
    parts = system_version.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"system_version must be x.y.z, got {system_version!r}")
    if channel not in ("preview", "stable"):
        raise ValueError(f"channel must be preview or stable, got {channel!r}")
    x, y, z = parts
    return feeds_dir / f"{x}.y.z" / f"{x}.{y}.z" / f"{x}.{y}.{z}" / f"{channel}.json"


def load_release_manifest(from_file: Path | None, repo: str | None, tag: str | None) -> dict:
    if from_file is not None:
        return json.loads(from_file.read_text(encoding="utf-8"))
    if not repo or not tag:
        raise ValueError("provide either --from-file or both --repo and --tag")
    url = f"https://github.com/{repo}/releases/download/{tag}/release-manifest.json"
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def apply_release(feed_file: Path, rel_manifest: dict) -> str:
    data = json.loads(feed_file.read_text(encoding="utf-8"))
    ext_id = rel_manifest["extension_id"]
    entry = {
        "repository": rel_manifest["repository"],
        "tag": rel_manifest["tag"],
        "scope": rel_manifest["scope"],
        "assets": rel_manifest["assets"],
    }
    if rel_manifest.get("commit"):
        entry["commit"] = rel_manifest["commit"]
    extensions = data.setdefault("extensions", {})
    extensions[ext_id] = entry
    data["extensions"] = dict(sorted(extensions.items()))
    feed_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return ext_id


def promote(src_file: Path, dst_file: Path, extension_ids: list[str] | None) -> list[str]:
    src = json.loads(src_file.read_text(encoding="utf-8"))
    dst = json.loads(dst_file.read_text(encoding="utf-8"))
    src_exts = src.get("extensions", {})
    dst_exts = dst.setdefault("extensions", {})
    targets = extension_ids if extension_ids else sorted(src_exts.keys())
    promoted: list[str] = []
    for ext_id in targets:
        if ext_id not in src_exts:
            raise KeyError(f"extension {ext_id!r} not found in {src_file}")
        dst_exts[ext_id] = src_exts[ext_id]
        promoted.append(ext_id)
    dst["extensions"] = dict(sorted(dst_exts.items()))
    dst_file.write_text(json.dumps(dst, indent=2) + "\n", encoding="utf-8")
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
    parser.add_argument("--from-file", type=Path, help="Local release-manifest.json path")
    parser.add_argument("--repo", help="Extension GitHub repo (<owner>/<repo>)")
    parser.add_argument("--tag", help="Extension GitHub Release tag (e.g. v1.106.4)")
    parser.add_argument(
        "--promote-from",
        choices=("preview", "stable"),
        help="Promote entries from another channel of the same system_version",
    )
    parser.add_argument(
        "--extension",
        action="append",
        dest="extensions",
        help="Extension ID to promote (repeatable; defaults to all when omitted)",
    )
    args = parser.parse_args()

    dst_file = manifest_path(args.feeds_dir, args.system_version, args.channel)
    if not dst_file.is_file():
        print(f"error: manifest not found: {dst_file}", file=sys.stderr)
        return 1

    if args.promote_from:
        src_file = manifest_path(args.feeds_dir, args.system_version, args.promote_from)
        promoted = promote(src_file, dst_file, args.extensions)
        print(f"Promoted {promoted} -> {dst_file}")
        return 0

    rel = load_release_manifest(args.from_file, args.repo, args.tag)
    ext_id = apply_release(dst_file, rel)
    print(f"Updated {ext_id} ({rel['tag']}) in {dst_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
