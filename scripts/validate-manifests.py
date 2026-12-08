#!/usr/bin/env python3
"""Validate feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>/{feed.json,packages/*.json,extensions/*.json}."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
IPK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+._-]*\.ipk$")
VER_LEAF_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")
ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SAFE_LAYER_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SAFE_RECIPE_RE = re.compile(r"^[A-Za-z0-9+_.-]+$")
STABLE_DISALLOWED_REFS = {"main", "master", "develop", "dev", "HEAD"}


def is_pinned_stable_ref(ref: str) -> bool:
    if SHA40_RE.fullmatch(ref):
        return True
    if ref in STABLE_DISALLOWED_REFS:
        return False
    return bool(re.search(r"[0-9]", ref)) and not ref.startswith("refs/heads/")


def validate_package_file(
    path: Path,
    *,
    known_arches: set[str],
    known_products: set[str],
    known_machines: set[str],
    rel_label: str,
) -> list[str]:
    errors: list[str] = []
    pkg_id = path.stem
    if not ITEM_ID_RE.fullmatch(pkg_id):
        errors.append(f"{rel_label}: package set filename stem {pkg_id!r} must match [a-z0-9][a-z0-9-]*")
        return errors

    try:
        pkg = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{rel_label}: invalid JSON: {exc}"]

    if not isinstance(pkg, dict):
        return [f"{rel_label}: root must be a JSON object"]

    if "id" in pkg and pkg["id"] != pkg_id:
        errors.append(f"{rel_label}: 'id' field {pkg['id']!r} != filename stem {pkg_id!r}")

    scope = pkg.get("scope", "")
    if scope not in ("arch", "all", "machine"):
        errors.append(f"{rel_label}: invalid scope {scope!r} (expected arch, all, or machine)")
        return errors

    build_kernel = pkg.get("build_kernel", False)
    if not isinstance(build_kernel, bool):
        errors.append(f"{rel_label}: 'build_kernel' must be a boolean")
    elif build_kernel and scope != "machine":
        errors.append(f"{rel_label}: 'build_kernel: true' requires scope='machine'")

    include_deps = pkg.get("include_runtime_deps", True)
    if not isinstance(include_deps, bool):
        errors.append(f"{rel_label}: 'include_runtime_deps' must be a boolean")

    recipes = pkg.get("recipes", [])
    if not isinstance(recipes, list) or not all(
        isinstance(r, str) and SAFE_RECIPE_RE.fullmatch(r) for r in recipes
    ):
        errors.append(f"{rel_label}: 'recipes' must be a list of valid BitBake recipe PNs")
    elif not recipes and not build_kernel:
        errors.append(f"{rel_label}: must specify at least one recipe or build_kernel=true")

    if "arches" in pkg:
        if scope != "arch":
            errors.append(f"{rel_label}: 'arches' override is only valid when scope='arch'")
        else:
            arches = pkg["arches"]
            if not isinstance(arches, list) or not arches or not all(
                isinstance(a, str) and a in known_arches for a in arches
            ):
                errors.append(f"{rel_label}: 'arches' must be a non-empty subset of feed arches")

    if "targets" in pkg:
        if scope != "machine":
            errors.append(f"{rel_label}: 'targets' override is only valid when scope='machine'")
        else:
            targets = pkg["targets"]
            if not isinstance(targets, list) or not targets or not all(
                isinstance(t, str) and (t in known_products or t in known_machines)
                for t in targets
            ):
                errors.append(f"{rel_label}: 'targets' must be a non-empty subset of feed targets")

    return errors


def validate_extension_file(
    path: Path,
    *,
    channel: str,
    known_arches: set[str],
    known_products: set[str],
    known_machines: set[str],
    rel_label: str,
) -> list[str]:
    errors: list[str] = []
    ext_id = path.stem
    if not ITEM_ID_RE.fullmatch(ext_id):
        errors.append(f"{rel_label}: extension filename stem {ext_id!r} must match [a-z0-9][a-z0-9-]*")
        return errors

    try:
        ext = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{rel_label}: invalid JSON: {exc}"]

    if not isinstance(ext, dict):
        return [f"{rel_label}: root must be a JSON object"]

    if "id" in ext and ext["id"] != ext_id:
        errors.append(f"{rel_label}: 'id' field {ext['id']!r} != filename stem {ext_id!r}")

    source = ext.get("source")
    if source not in ("git", "release"):
        errors.append(f"{rel_label}: 'source' must be 'git' or 'release', got {source!r}")
        return errors

    repo = ext.get("repository", "")
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        errors.append(f"{rel_label}: invalid repository {repo!r}")

    scope = ext.get("scope", "")
    if scope not in ("arch", "all", "machine"):
        errors.append(f"{rel_label}: invalid scope {scope!r} (expected arch, all, or machine)")
        return errors

    if source == "git":
        ref = ext.get("ref", "")
        if not isinstance(ref, str) or not ref.strip() or not SAFE_REF_RE.fullmatch(ref):
            errors.append(f"{rel_label}: invalid git ref {ref!r}")
        elif channel == "stable" and not is_pinned_stable_ref(ref):
            errors.append(
                f"{rel_label}: stable channel requires a tag or 40-char commit SHA, got {ref!r}"
            )

        if "recipes" in ext:
            recipes = ext["recipes"]
            if (
                not isinstance(recipes, list)
                or not recipes
                or not all(isinstance(r, str) and SAFE_RECIPE_RE.fullmatch(r) for r in recipes)
            ):
                errors.append(f"{rel_label}: 'recipes' must be a non-empty list of recipe PNs")

        if "packages" in ext:
            pkgs = ext["packages"]
            if (
                not isinstance(pkgs, list)
                or not pkgs
                or not all(isinstance(p, str) and SAFE_RECIPE_RE.fullmatch(p) for p in pkgs)
            ):
                errors.append(f"{rel_label}: 'packages' must be a non-empty list of package names")

        if "additional_targets" in ext:
            extra = ext["additional_targets"]
            if not isinstance(extra, list) or not all(
                isinstance(t, str) and SAFE_RECIPE_RE.fullmatch(t) for t in extra
            ):
                errors.append(f"{rel_label}: 'additional_targets' must be a list of recipe PNs")

        if "layer" in ext:
            layer = ext["layer"]
            if not isinstance(layer, str) or not SAFE_LAYER_RE.fullmatch(layer):
                errors.append(f"{rel_label}: invalid layer {layer!r}")

        if "repository_name" in ext:
            rname = ext["repository_name"]
            if not isinstance(rname, str) or not SAFE_NAME_RE.fullmatch(rname):
                errors.append(f"{rel_label}: invalid repository_name {rname!r}")

        if "arches" in ext:
            if scope != "arch":
                errors.append(f"{rel_label}: 'arches' override is only valid when scope='arch'")
            else:
                arches = ext["arches"]
                if not isinstance(arches, list) or not arches or not all(
                    isinstance(a, str) and a in known_arches for a in arches
                ):
                    errors.append(f"{rel_label}: 'arches' must be a non-empty subset of feed arches")

        if "targets" in ext:
            if scope != "machine":
                errors.append(f"{rel_label}: 'targets' override is only valid when scope='machine'")
            else:
                targets = ext["targets"]
                if not isinstance(targets, list) or not targets or not all(
                    isinstance(t, str) and (t in known_products or t in known_machines)
                    for t in targets
                ):
                    errors.append(f"{rel_label}: 'targets' must be a non-empty subset of feed targets")

        if "assets" in ext:
            errors.append(f"{rel_label}: 'assets' is not allowed when source='git'")

    else:  # source == "release"
        tag = ext.get("tag", "")
        if not isinstance(tag, str) or not tag.strip() or not SAFE_REF_RE.fullmatch(tag):
            errors.append(f"{rel_label}: invalid release tag {tag!r}")
        if "commit" in ext:
            commit = ext["commit"]
            if not isinstance(commit, str) or not SHA40_RE.fullmatch(commit):
                errors.append(f"{rel_label}: 'commit' must be a 40-char lowercase hex SHA")

        assets = ext.get("assets")
        if not isinstance(assets, dict) or not assets:
            errors.append(f"{rel_label}: 'assets' must be a non-empty object for source='release'")
            return errors

        for target, items in assets.items():
            if scope == "arch" and target not in known_arches:
                errors.append(f"{rel_label}: unknown arch {target!r}")
            elif scope == "all" and target != "all":
                errors.append(f"{rel_label}: scope='all' requires target 'all', got {target!r}")
            elif scope == "machine" and target not in known_products and target not in known_machines:
                errors.append(f"{rel_label}: unknown target {target!r}")
            if not isinstance(items, list) or not items:
                errors.append(f"{rel_label}: target {target!r} must list at least one asset")
                continue
            for item in items:
                if not isinstance(item, dict):
                    errors.append(f"{rel_label}: asset must be an object")
                    continue
                name = item.get("name", "")
                sha = item.get("sha256", "")
                if not isinstance(name, str) or not IPK_NAME_RE.fullmatch(name):
                    errors.append(f"{rel_label}: invalid ipk filename {name!r}")
                if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha):
                    errors.append(f"{rel_label}: invalid sha256 for {name!r}")

    return errors


def validate_channel_dir(channel_dir: Path, feeds_root: Path) -> tuple[list[str], int, int]:
    errors: list[str] = []
    try:
        rel = channel_dir.relative_to(feeds_root)
    except ValueError:
        return [f"{channel_dir}: must be located under {feeds_root}"], 0, 0

    parts = rel.parts
    if len(parts) != 4:
        return [
            f"{rel}: channel directory must follow feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>"
        ], 0, 0

    m = VER_LEAF_RE.fullmatch(parts[2])
    if not m:
        return [f"{rel}: version directory {parts[2]!r} must match <x>.<y>.<z>"], 0, 0
    x, y, z = m.groups()
    if parts[0] != f"{x}.y.z" or parts[1] != f"{x}.{y}.z":
        return [f"{rel}: parent directories must be {x}.y.z/{x}.{y}.z/{x}.{y}.{z}"], 0, 0

    expected_ver = f"{x}.{y}.{z}"
    expected_channel = parts[3]
    if expected_channel not in ("preview", "stable"):
        return [f"{rel}: channel directory must be 'preview' or 'stable'"], 0, 0

    feed_file = channel_dir / "feed.json"
    try:
        data = json.loads(feed_file.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{rel}/feed.json: invalid JSON: {exc}"], 0, 0

    if not isinstance(data, dict):
        return [f"{rel}/feed.json: root must be a JSON object"], 0, 0

    if data.get("schema_version") != 2:
        errors.append(f"{rel}/feed.json: schema_version must be 2")
    if data.get("system_version") != expected_ver:
        errors.append(
            f"{rel}/feed.json: system_version {data.get('system_version')!r} != path version {expected_ver!r}"
        )
    if data.get("channel") != expected_channel:
        errors.append(
            f"{rel}/feed.json: channel {data.get('channel')!r} != directory {expected_channel!r}"
        )
    origin = data.get("origin", "")
    if not isinstance(origin, str) or not origin.startswith("https://"):
        errors.append(f"{rel}/feed.json: origin must be an https:// URL")
    distro_repo = data.get("distro_repo", "")
    if not isinstance(distro_repo, str) or not REPO_RE.fullmatch(distro_repo):
        errors.append(f"{rel}/feed.json: invalid distro_repo {distro_repo!r}")
    distro_ref = data.get("distro_ref", "")
    if not isinstance(distro_ref, str) or not distro_ref.strip() or not SAFE_REF_RE.fullmatch(distro_ref):
        errors.append(f"{rel}/feed.json: invalid distro_ref {distro_ref!r}")

    arches = data.get("arches")
    if not isinstance(arches, dict) or not arches or not all(
        isinstance(k, str) and SAFE_NAME_RE.fullmatch(k) and isinstance(v, str) and SAFE_NAME_RE.fullmatch(v)
        for k, v in arches.items()
    ):
        errors.append(f"{rel}/feed.json: arches must be a non-empty object mapping arch -> build machine")
        return errors, 0, 0
    known_arches = set(arches.keys())

    all_machine = data.get("all_arch_machine", "onekvm-qemux86-64")
    if not isinstance(all_machine, str) or not SAFE_NAME_RE.fullmatch(all_machine):
        errors.append(f"{rel}/feed.json: invalid all_arch_machine {all_machine!r}")

    targets = data.get("targets")
    if not isinstance(targets, dict) or not targets or not all(
        isinstance(k, str) and SAFE_NAME_RE.fullmatch(k) and isinstance(v, str) and SAFE_NAME_RE.fullmatch(v)
        for k, v in targets.items()
    ):
        errors.append(f"{rel}/feed.json: targets must be a non-empty object mapping product -> machine")
        return errors, 0, 0
    known_products = set(targets.keys())
    known_machines = set(targets.values())

    pkg_dir = channel_dir / "packages"
    pkg_count = 0
    if pkg_dir.is_dir():
        for pkg_file in sorted(pkg_dir.glob("*.json")):
            pkg_count += 1
            errors.extend(
                validate_package_file(
                    pkg_file,
                    known_arches=known_arches,
                    known_products=known_products,
                    known_machines=known_machines,
                    rel_label=f"{rel}/packages/{pkg_file.name}",
                )
            )

    ext_dir = channel_dir / "extensions"
    ext_count = 0
    if ext_dir.is_dir():
        for ext_file in sorted(ext_dir.glob("*.json")):
            ext_count += 1
            errors.extend(
                validate_extension_file(
                    ext_file,
                    channel=expected_channel,
                    known_arches=known_arches,
                    known_products=known_products,
                    known_machines=known_machines,
                    rel_label=f"{rel}/extensions/{ext_file.name}",
                )
            )

    return errors, pkg_count, ext_count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--feeds-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "feeds",
    )
    args = parser.parse_args()

    feed_files = sorted(args.feeds_dir.rglob("feed.json"))
    if not feed_files:
        print(f"error: no feed.json files found under {args.feeds_dir}", file=sys.stderr)
        return 1

    all_errors: list[str] = []
    valid_json_paths: set[Path] = set()
    total_pkgs = 0
    total_exts = 0

    for feed_file in feed_files:
        channel_dir = feed_file.parent
        valid_json_paths.add(feed_file.resolve())
        for sub in ("packages", "extensions"):
            sub_dir = channel_dir / sub
            if sub_dir.is_dir():
                for jf in sub_dir.glob("*.json"):
                    valid_json_paths.add(jf.resolve())
        errs, pcount, ecount = validate_channel_dir(channel_dir, args.feeds_dir)
        all_errors.extend(errs)
        total_pkgs += pcount
        total_exts += ecount

    for json_file in sorted(args.feeds_dir.rglob("*.json")):
        if json_file.resolve() not in valid_json_paths:
            rel = json_file.relative_to(args.feeds_dir)
            all_errors.append(
                f"{rel}: unexpected JSON file; expected <x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>/{{feed.json,packages/<id>.json,extensions/<id>.json}}"
            )

    if all_errors:
        for err in all_errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(
        f"OK: validated {len(feed_files)} feed channel(s), "
        f"{total_pkgs} package set(s), and {total_exts} extension manifest(s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
