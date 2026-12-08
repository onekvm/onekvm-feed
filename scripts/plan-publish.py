#!/usr/bin/env python3
"""Plan feed publish channels and grouped-by-machine git extension build jobs."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def channel_slug(system_version: str, channel: str) -> str:
    return f"{system_version}-{channel}"


def resolve_product_and_machine(targets: dict[str, str], key: str) -> tuple[str, str]:
    if key in targets:
        return key, targets[key]
    for prod, machine in targets.items():
        if machine == key:
            return prod, machine
    raise ValueError(f"unknown target {key!r}")


def discover_changed_paths(repo_root: Path, feeds_rel: str = "feeds") -> list[str]:
    has_parent = (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD~1"],
            cwd=repo_root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )
    if has_parent:
        out = subprocess.check_output(
            ["git", "diff", "--name-only", "HEAD~1", "HEAD", "--", f"{feeds_rel}/"],
            cwd=repo_root,
            text=True,
        )
        return [line.strip() for line in out.splitlines() if line.strip()]
    feeds_path = repo_root / feeds_rel
    if not feeds_path.is_dir():
        return []
    return [
        str(p.relative_to(repo_root).as_posix())
        for p in sorted(feeds_path.rglob("extensions/*.json"))
    ]


def build_plan(
    *,
    repo_root: Path,
    feeds_rel: str = "feeds",
    event: str,
    system_version: str = "",
    channel: str = "",
    extensions_filter: str = "",
    changed_paths: list[str] | None = None,
) -> dict:
    feeds_root = repo_root / feeds_rel
    selected_by_channel: dict[str, set[str]] = {}

    if event == "workflow_dispatch":
        parts = system_version.strip().split(".")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            raise ValueError(f"invalid system_version {system_version!r}")
        if channel not in ("preview", "stable"):
            raise ValueError(f"invalid channel {channel!r}")
        x, y, z = parts
        chan_rel = f"{feeds_rel}/{x}.y.z/{x}.{y}.z/{x}.{y}.{z}/{channel}"
        chan_dir = repo_root / chan_rel
        if not (chan_dir / "feed.json").is_file():
            raise FileNotFoundError(f"feed.json not found under {chan_dir}")
        ext_dir = chan_dir / "extensions"
        available = {p.stem for p in ext_dir.glob("*.json")} if ext_dir.is_dir() else set()
        if extensions_filter.strip():
            wanted = {e.strip() for e in extensions_filter.split(",") if e.strip()}
            missing = sorted(wanted - available)
            if missing:
                raise FileNotFoundError(f"extension(s) not found under {ext_dir}: {', '.join(missing)}")
            selected_by_channel[chan_rel] = wanted
        elif available:
            selected_by_channel[chan_rel] = available
    else:
        paths = changed_paths if changed_paths is not None else discover_changed_paths(repo_root, feeds_rel)
        for rel in paths:
            p = repo_root / rel
            if not p.is_file() or p.suffix != ".json":
                continue
            if p.parent.name != "extensions":
                continue
            chan_dir = p.parent.parent
            if not (chan_dir / "feed.json").is_file():
                continue
            chan_rel = chan_dir.relative_to(repo_root).as_posix()
            selected_by_channel.setdefault(chan_rel, set()).add(p.stem)

    channels: list[dict] = []
    # Group source=git builds by (channel_dir, machine) so N arch-scoped extensions run on <= 4 runners.
    git_jobs_by_key: dict[tuple[str, str], dict] = {}

    for chan_rel in sorted(selected_by_channel.keys()):
        ext_ids = sorted(selected_by_channel[chan_rel])
        if not ext_ids:
            continue
        chan_dir = repo_root / chan_rel
        feed = json.loads((chan_dir / "feed.json").read_text(encoding="utf-8"))
        sys_ver = feed["system_version"]
        chan_name = feed["channel"]
        slug = channel_slug(sys_ver, chan_name)

        channels.append(
            {
                "channel_dir": chan_rel,
                "channel_slug": slug,
                "system_version": sys_ver,
                "channel": chan_name,
                "distro_repo": feed["distro_repo"],
                "distro_ref": feed["distro_ref"],
                "extensions": ext_ids,
            }
        )

        arches: dict[str, str] = feed["arches"]
        all_machine: str = feed.get("all_arch_machine", "onekvm-qemux86-64")
        targets: dict[str, str] = feed["targets"]

        for ext_id in ext_ids:
            ext = json.loads((chan_dir / "extensions" / f"{ext_id}.json").read_text(encoding="utf-8"))
            if ext.get("source") != "git":
                continue
            repo = ext["repository"]
            repo_name = ext.get("repository_name") or repo.split("/", 1)[1]
            scope = ext["scope"]
            recipes = list(ext.get("recipes") or [f"onekvm-extension-{ext_id}"])
            packages = list(ext.get("packages") or recipes)
            additional_targets = list(ext.get("additional_targets") or [])
            layer = ext.get("layer") or "oe-recipes"

            if scope == "arch":
                chosen_arches = ext.get("arches") or list(arches.keys())
                pairs = [(a, arches[a]) for a in chosen_arches]
            elif scope == "all":
                pairs = [("all", all_machine)]
            elif scope == "machine":
                chosen_targets = ext.get("targets") or list(targets.keys())
                pairs = [resolve_product_and_machine(targets, t) for t in chosen_targets]
            else:
                raise ValueError(f"unsupported scope {scope!r} for {ext_id}")

            for target_id, machine in pairs:
                key = (chan_rel, machine)
                if key not in git_jobs_by_key:
                    git_jobs_by_key[key] = {
                        "job_id": f"{slug}-{machine}",
                        "channel_dir": chan_rel,
                        "channel_slug": slug,
                        "system_version": sys_ver,
                        "channel": chan_name,
                        "distro_repo": feed["distro_repo"],
                        "distro_ref": feed["distro_ref"],
                        "sstate_mirrors": feed.get("sstate_mirrors", ""),
                        "hashserve_upstream": feed.get("hashserve_upstream", ""),
                        "machine": machine,
                        "extensions": [],
                    }
                git_jobs_by_key[key]["extensions"].append(
                    {
                        "ext_id": ext_id,
                        "repository": repo,
                        "repo_name": repo_name,
                        "ref": ext["ref"],
                        "scope": scope,
                        "target_id": target_id,
                        "layer": layer,
                        "recipes": recipes,
                        "packages": packages,
                        "additional_targets": additional_targets,
                    }
                )

    git_build_jobs = [git_jobs_by_key[k] for k in sorted(git_jobs_by_key.keys())]
    return {
        "channels": channels,
        "git_build_jobs": git_build_jobs,
        "has_channels": bool(channels),
        "has_git_builds": bool(git_build_jobs),
        "distro_repo": channels[0]["distro_repo"] if channels else "",
        "distro_ref": channels[0]["distro_ref"] if channels else "",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--feeds-rel", default="feeds")
    parser.add_argument("--event", required=True, choices=("push", "workflow_dispatch"))
    parser.add_argument("--system-version", default="")
    parser.add_argument("--channel", default="")
    parser.add_argument("--extensions", default="")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    args = parser.parse_args()

    plan = build_plan(
        repo_root=args.repo_root,
        feeds_rel=args.feeds_rel,
        event=args.event,
        system_version=args.system_version,
        channel=args.channel,
        extensions_filter=args.extensions,
    )

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"channels={json.dumps(plan['channels'], separators=(',', ':'))}\n")
            fh.write(f"git_build_jobs={json.dumps(plan['git_build_jobs'], separators=(',', ':'))}\n")
            fh.write(f"has_channels={'true' if plan['has_channels'] else 'false'}\n")
            fh.write(f"has_git_builds={'true' if plan['has_git_builds'] else 'false'}\n")
            fh.write(f"distro_repo={plan['distro_repo']}\n")
            fh.write(f"distro_ref={plan['distro_ref']}\n")
    else:
        print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
