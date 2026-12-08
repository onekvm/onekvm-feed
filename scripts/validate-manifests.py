#!/usr/bin/env python3
"""Validate all feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/{preview,stable}.json manifests."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
IPK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+._-]*\.ipk$")
VER_LEAF_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")


def validate_manifest_file(path: Path, feeds_root: Path) -> list[str]:
    errors: list[str] = []
    try:
        rel = path.relative_to(feeds_root)
    except ValueError:
        return [f"{path}: must be located under {feeds_root}"]

    parts = rel.parts
    if len(parts) != 4:
        errors.append(
            f"{rel}: path must follow feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>.json"
        )
        return errors

    m = VER_LEAF_RE.fullmatch(parts[2])
    if not m:
        errors.append(
            f"{rel}: version directory {parts[2]!r} must match <x>.<y>.<z>"
        )
        return errors
    x, y, z = m.groups()
    if parts[0] != f"{x}.y.z" or parts[1] != f"{x}.{y}.z":
        errors.append(
            f"{rel}: parent directories must be {x}.y.z/{x}.{y}.z/{x}.{y}.{z}"
        )
        return errors

    expected_ver = f"{x}.{y}.{z}"
    expected_channel = path.stem
    if expected_channel not in ("preview", "stable") or path.suffix != ".json":
        errors.append(f"{rel}: filename must be preview.json or stable.json")
        return errors

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{rel}: invalid JSON: {exc}"]

    if not isinstance(data, dict):
        return [f"{rel}: root must be a JSON object"]

    if data.get("schema_version") != 1:
        errors.append(f"{rel}: schema_version must be 1")
    if data.get("system_version") != expected_ver:
        errors.append(
            f"{rel}: system_version {data.get('system_version')!r} != path version {expected_ver!r}"
        )
    if data.get("channel") != expected_channel:
        errors.append(
            f"{rel}: channel {data.get('channel')!r} != filename {expected_channel!r}"
        )
    origin = data.get("origin", "")
    if not isinstance(origin, str) or not origin.startswith("https://"):
        errors.append(f"{rel}: origin must be an https:// URL")
    distro_repo = data.get("distro_repo", "")
    if not isinstance(distro_repo, str) or not REPO_RE.fullmatch(distro_repo):
        errors.append(f"{rel}: invalid distro_repo {distro_repo!r}")
    distro_ref = data.get("distro_ref", "")
    if not isinstance(distro_ref, str) or not distro_ref.strip():
        errors.append(f"{rel}: distro_ref must be non-empty")

    products = data.get("products")
    if not isinstance(products, dict) or not products:
        errors.append(f"{rel}: products must be a non-empty object")
        return errors

    known_arches: set[str] = set()
    known_machines: set[str] = set()
    for prod, spec in products.items():
        if not isinstance(spec, dict):
            errors.append(f"{rel}: product {prod!r} must be an object")
            continue
        machine = spec.get("machine")
        arch = spec.get("arch")
        if not isinstance(machine, str) or not machine:
            errors.append(f"{rel}: product {prod!r} missing machine")
        else:
            known_machines.add(machine)
        if not isinstance(arch, str) or not arch:
            errors.append(f"{rel}: product {prod!r} missing arch")
        else:
            known_arches.add(arch)

    extensions = data.get("extensions")
    if not isinstance(extensions, dict):
        errors.append(f"{rel}: extensions must be an object")
        return errors

    for ext_id, ext in extensions.items():
        if not isinstance(ext, dict):
            errors.append(f"{rel}: extension {ext_id!r} must be an object")
            continue
        repo = ext.get("repository", "")
        if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
            errors.append(f"{rel}: extension {ext_id!r} invalid repository {repo!r}")
        tag = ext.get("tag", "")
        if not isinstance(tag, str) or not tag.strip():
            errors.append(f"{rel}: extension {ext_id!r} missing tag")
        scope = ext.get("scope", "")
        if scope not in ("arch", "all", "machine"):
            errors.append(f"{rel}: extension {ext_id!r} invalid scope {scope!r}")
            continue
        assets = ext.get("assets")
        if not isinstance(assets, dict) or not assets:
            errors.append(f"{rel}: extension {ext_id!r} assets must be a non-empty object")
            continue
        for target, items in assets.items():
            if scope == "arch" and target not in known_arches:
                errors.append(f"{rel}: extension {ext_id!r} unknown arch {target!r}")
            elif scope == "all" and target != "all":
                errors.append(f"{rel}: extension {ext_id!r} scope=all requires target 'all', got {target!r}")
            elif scope == "machine" and target not in known_machines and target not in products:
                errors.append(f"{rel}: extension {ext_id!r} unknown machine/product {target!r}")
            if not isinstance(items, list) or not items:
                errors.append(f"{rel}: extension {ext_id!r} target {target!r} must list at least one asset")
                continue
            for item in items:
                if not isinstance(item, dict):
                    errors.append(f"{rel}: extension {ext_id!r} asset must be an object")
                    continue
                name = item.get("name", "")
                sha = item.get("sha256", "")
                if not isinstance(name, str) or not IPK_NAME_RE.fullmatch(name):
                    errors.append(f"{rel}: extension {ext_id!r} invalid ipk filename {name!r}")
                if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
                    errors.append(f"{rel}: extension {ext_id!r} invalid sha256 for {name!r}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--feeds-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "feeds",
    )
    args = parser.parse_args()

    manifests = sorted(args.feeds_dir.rglob("*.json"))
    if not manifests:
        print(f"error: no manifests found under {args.feeds_dir}", file=sys.stderr)
        return 1

    all_errors: list[str] = []
    for mf in manifests:
        all_errors.extend(validate_manifest_file(mf, args.feeds_dir))

    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"OK: validated {len(manifests)} feed manifest(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
