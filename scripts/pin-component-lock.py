#!/usr/bin/env python3
"""Pin checked-out extension repositories in kas/components-extensions.lock to clean /sources/<repo> commits."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SAFE_KEY_RE = re.compile(r"^[a-z0-9-]+$")
SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SAFE_LAYER_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SAFE_RECIPE_RE = re.compile(r"^[A-Za-z0-9+_.-]+$")


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def pin_lock_text(
    text: str,
    *,
    key: str,
    repo_name: str,
    commit: str,
    recipes: list[str],
    layer: str = "oe-recipes",
    additional_targets: list[str] | None = None,
) -> str:
    if not SAFE_KEY_RE.fullmatch(key):
        raise ValueError(f"invalid component key: {key!r}")
    if not SAFE_REPO_RE.fullmatch(repo_name):
        raise ValueError(f"invalid repository name: {repo_name!r}")
    if not SHA40_RE.fullmatch(commit):
        raise ValueError(f"commit must be a 40-char lowercase hex SHA, got {commit!r}")
    if not SAFE_LAYER_RE.fullmatch(layer):
        raise ValueError(f"invalid layer path: {layer!r}")

    clean_recipes = _dedupe(recipes)
    clean_extra = _dedupe(additional_targets or [])
    if not clean_recipes:
        raise ValueError("at least one recipe is required")
    for r in clean_recipes + clean_extra:
        if not SAFE_RECIPE_RE.fullmatch(r):
            raise ValueError(f"invalid recipe name: {r!r}")

    url = f"file:///sources/{repo_name}"
    lines = text.splitlines()
    out_lines: list[str] = []
    matched = False

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(line)
            continue
        cols = line.split("|")
        if len(cols) >= 6 and (cols[0] == key or cols[1] == repo_name):
            matched = True
            existing_key = cols[0]
            existing_layer = cols[4] or layer
            existing_primary = _dedupe(cols[5].split(","))
            existing_extra = _dedupe(cols[7].split(",")) if len(cols) >= 8 else []
            primary_set = set(existing_primary)
            merged_extra = _dedupe(
                existing_extra
                + [r for r in clean_recipes if r not in primary_set]
                + [r for r in clean_extra if r not in primary_set]
            )
            fields = [
                existing_key,
                repo_name,
                url,
                commit,
                existing_layer,
                ",".join(existing_primary),
                "",
            ]
            if merged_extra:
                fields.append(",".join(merged_extra))
            elif len(cols) >= 9:
                fields.append("")
            if len(cols) >= 9:
                fields.extend(cols[8:])
            out_lines.append("|".join(fields).rstrip("|"))
        else:
            out_lines.append(line)

    if not matched:
        primary = [r for r in clean_recipes if r.startswith("onekvm-extension-")]
        if not primary:
            primary = [clean_recipes[0]]
        primary_set = set(primary)
        extra = _dedupe([r for r in clean_recipes if r not in primary_set] + clean_extra)
        fields = [
            key,
            repo_name,
            url,
            commit,
            layer,
            ",".join(primary),
        ]
        if extra:
            fields.extend(["", ",".join(extra)])
        out_lines.append("|".join(fields))

    return "\n".join(out_lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lock-file", type=Path, required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--repo-name", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--recipes", required=True)
    parser.add_argument("--layer", default="oe-recipes")
    parser.add_argument("--additional-targets", default="")
    args = parser.parse_args()

    recipes = [t for t in re.split(r"[\s,]+", args.recipes.strip()) if t]
    extra = [t for t in re.split(r"[\s,]+", args.additional_targets.strip()) if t]
    original = args.lock_file.read_text(encoding="utf-8") if args.lock_file.is_file() else ""
    updated = pin_lock_text(
        original,
        key=args.key,
        repo_name=args.repo_name,
        commit=args.commit.lower(),
        recipes=recipes,
        layer=args.layer,
        additional_targets=extra,
    )
    args.lock_file.write_text(updated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
