#!/usr/bin/env python3
"""Plan feed publish channels and build jobs for Linux packages and git extensions."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


DEFAULT_MAX_PER_SHARD = 12


def channel_slug(system_version: str, channel: str) -> str:
    return f"{system_version}-{channel}"


def resolve_product_and_machine(targets: dict[str, str], key: str) -> tuple[str, str]:
    if key in targets:
        return key, targets[key]
    for prod, machine in targets.items():
        if machine == key:
            return prod, machine
    raise ValueError(f"unknown target {key!r}")


def resolve_arch_for_machine(feed: dict, machine: str) -> str:
    arches: dict[str, str] = feed["arches"]
    # Direct match on representative machine first
    for arch, rep_machine in arches.items():
        if rep_machine == machine:
            return arch
    # Fallback for sibling machines sharing an arch (e.g. onekvm-nanokvm-go -> aarch64_cortex-a53)
    FALLBACK_ARCH = {
        "onekvm-nanokvm": "riscv64_c906",
        "onekvm-nanokvm-pro": "aarch64_cortex-a53",
        "onekvm-nanokvm-go": "aarch64_cortex-a53",
        "onekvm-picokvm": "arm_cortex-a7t2hf-neon-vfpv4",
        "onekvm-qemux86-64": "x86_64_generic-v3",
    }
    if machine in FALLBACK_ARCH:
        return FALLBACK_ARCH[machine]
    raise ValueError(f"cannot determine CPU arch for machine {machine!r}")


def discover_changed_paths(repo_root: Path, feeds_rel: str = "feeds", before_sha: str = "") -> list[str]:
    base_ref = ""
    if before_sha and before_sha != "0" * 40:
        if (
            subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"{before_sha}^{{commit}}"],
                cwd=repo_root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        ):
            base_ref = before_sha
    if not base_ref:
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
            base_ref = "HEAD~1"
    if base_ref:
        out = subprocess.check_output(
            ["git", "diff", "--name-only", base_ref, "HEAD", "--", f"{feeds_rel}/"],
            cwd=repo_root,
            text=True,
        )
        return [line.strip() for line in out.splitlines() if line.strip()]
    feeds_path = repo_root / feeds_rel
    if not feeds_path.is_dir():
        return []
    found: list[str] = []
    for sub in ("packages", "extensions"):
        for p in sorted(feeds_path.rglob(f"{sub}/*.json")):
            found.append(str(p.relative_to(repo_root).as_posix()))
    return found


def _parse_filter(raw: str, available: set[str], kind: str, directory: Path) -> set[str]:
    token = raw.strip()
    if not token:
        return set()
    if token.upper() == "ALL":
        return set(available)
    wanted = {item.strip() for item in token.split(",") if item.strip()}
    missing = sorted(wanted - available)
    if missing:
        raise FileNotFoundError(f"{kind}(s) not found under {directory}: {', '.join(missing)}")
    return wanted


def _balanced_chunks(items: list[list[dict]], max_per_shard: int) -> list[list[list[dict]]]:
    """Keep each extension's targets together in a balanced shard."""
    if max_per_shard == 0 or len(items) <= max_per_shard:
        return [items]
    shard_count = (len(items) + max_per_shard - 1) // max_per_shard
    base, remainder = divmod(len(items), shard_count)
    chunks: list[list[list[dict]]] = []
    offset = 0
    for idx in range(shard_count):
        size = base + (1 if idx < remainder else 0)
        chunks.append(items[offset : offset + size])
        offset += size
    return chunks


def build_plan(
    *,
    repo_root: Path,
    feeds_rel: str = "feeds",
    event: str,
    system_version: str = "",
    channel: str = "",
    packages_filter: str = "",
    extensions_filter: str = "",
    before_sha: str = "",
    changed_paths: list[str] | None = None,
    only: str = "all",
    max_per_shard: int = DEFAULT_MAX_PER_SHARD,
) -> dict:
    if only not in ("all", "packages", "extensions"):
        raise ValueError(f"invalid --only value {only!r}")
    if max_per_shard < 0:
        raise ValueError("--max-per-shard must be zero or a positive integer")
    selected_pkgs_by_channel: dict[str, set[str]] = {}
    selected_exts_by_channel: dict[str, set[str]] = {}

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

        pkg_dir = chan_dir / "packages"
        ext_dir = chan_dir / "extensions"
        default_filter = "ALL" if only != "all" or not (packages_filter.strip() or extensions_filter.strip()) else ""
        if only != "extensions":
            avail_pkgs = {p.stem for p in pkg_dir.glob("*.json")}
            pkgs = _parse_filter(packages_filter.strip() or default_filter, avail_pkgs, "package set", pkg_dir)
            if pkgs:
                selected_pkgs_by_channel[chan_rel] = pkgs
        if only != "packages":
            avail_exts = {p.stem for p in ext_dir.glob("*.json")}
            exts = _parse_filter(extensions_filter.strip() or default_filter, avail_exts, "extension", ext_dir)
            if exts:
                selected_exts_by_channel[chan_rel] = exts
    else:
        paths = (
            changed_paths
            if changed_paths is not None
            else discover_changed_paths(repo_root, feeds_rel, before_sha=before_sha)
        )
        for rel in paths:
            p = repo_root / rel
            if not p.is_file() or p.suffix != ".json":
                continue
            if p.parent.name not in ("packages", "extensions"):
                continue
            chan_dir = p.parent.parent
            if not (chan_dir / "feed.json").is_file():
                continue
            chan_rel = chan_dir.relative_to(repo_root).as_posix()
            if p.parent.name == "packages" and only in ("all", "packages"):
                selected_pkgs_by_channel.setdefault(chan_rel, set()).add(p.stem)
            elif p.parent.name == "extensions" and only in ("all", "extensions"):
                selected_exts_by_channel.setdefault(chan_rel, set()).add(p.stem)

    all_channels = sorted(set(selected_pkgs_by_channel.keys()) | set(selected_exts_by_channel.keys()))
    channels: list[dict] = []
    pkg_jobs_by_key: dict[tuple[str, str, str], dict] = {}
    git_jobs_by_key: dict[tuple[str, str], dict] = {}

    for chan_rel in all_channels:
        pkg_ids = sorted(selected_pkgs_by_channel.get(chan_rel, set()))
        ext_ids = sorted(selected_exts_by_channel.get(chan_rel, set()))
        if not pkg_ids and not ext_ids:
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
                "packages": pkg_ids,
                "extensions": ext_ids,
            }
        )

        arches: dict[str, str] = feed["arches"]
        all_machine: str = feed.get("all_arch_machine", "onekvm-qemux86-64")
        targets: dict[str, str] = feed["targets"]

        # Plan one Linux/OE build per channel, machine, and package set.
        for pkg_id in pkg_ids:
            pkg = json.loads((chan_dir / "packages" / f"{pkg_id}.json").read_text(encoding="utf-8"))
            scope = pkg["scope"]
            build_kernel = bool(pkg.get("build_kernel", False))
            include_deps = bool(pkg.get("include_runtime_deps", True))
            recipes = list(pkg.get("recipes") or [])

            if scope == "arch":
                chosen_arches = pkg.get("arches") or list(arches.keys())
                pairs = [(a, arches[a], a) for a in chosen_arches]
            elif scope == "all":
                pairs = [("all", all_machine, resolve_arch_for_machine(feed, all_machine))]
            elif scope == "machine":
                chosen_targets = pkg.get("targets") or list(targets.keys())
                pairs = []
                for t in chosen_targets:
                    prod, machine = resolve_product_and_machine(targets, t)
                    pairs.append((prod, machine, resolve_arch_for_machine(feed, machine)))
            else:
                raise ValueError(f"unsupported scope {scope!r} for package set {pkg_id}")

            for target_id, machine, arch in pairs:
                key = (chan_rel, machine, pkg_id)
                if key not in pkg_jobs_by_key:
                    pkg_jobs_by_key[key] = {
                        "job_id": f"{slug}-{machine}-{pkg_id}",
                        "channel_dir": chan_rel,
                        "channel_slug": slug,
                        "system_version": sys_ver,
                        "channel": chan_name,
                        "distro_repo": feed["distro_repo"],
                        "distro_ref": feed["distro_ref"],
                        "sstate_mirrors": feed.get("sstate_mirrors", ""),
                        "hashserve_upstream": feed.get("hashserve_upstream", ""),
                        "machine": machine,
                        "arch": arch,
                        "package_sets": [],
                    }
                pkg_jobs_by_key[key]["package_sets"].append(
                    {
                        "pkg_id": pkg_id,
                        "scope": scope,
                        "target_id": target_id,
                        "build_kernel": build_kernel,
                        "include_runtime_deps": include_deps,
                        "recipes": recipes,
                    }
                )

        # 2) Plan source=git extension builds grouped by (channel_dir, machine)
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

    pkg_build_jobs = [pkg_jobs_by_key[k] for k in sorted(pkg_jobs_by_key.keys())]
    git_build_jobs: list[dict] = []
    for key in sorted(git_jobs_by_key.keys()):
        job = git_jobs_by_key[key]
        by_extension: dict[str, list[dict]] = {}
        for ext in job["extensions"]:
            by_extension.setdefault(ext["ext_id"], []).append(ext)
        chunks = _balanced_chunks(list(by_extension.values()), max_per_shard)
        for idx, chunk in enumerate(chunks, start=1):
            shard = dict(job)
            shard["extensions"] = [ext for group in chunk for ext in group]
            if len(chunks) > 1:
                shard["job_id"] = f"{job['job_id']}-s{idx}"
            git_build_jobs.append(shard)
    return {
        "channels": channels,
        "pkg_build_jobs": pkg_build_jobs,
        "git_build_jobs": git_build_jobs,
        "has_channels": bool(channels),
        "has_pkg_builds": bool(pkg_build_jobs),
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
    parser.add_argument("--packages", default="")
    parser.add_argument("--extensions", default="")
    parser.add_argument("--before", default="")
    parser.add_argument("--only", choices=("all", "packages", "extensions"), default="all")
    parser.add_argument(
        "--max-per-shard",
        type=int,
        default=DEFAULT_MAX_PER_SHARD,
        help="Maximum git extensions per machine shard (0 disables sharding)",
    )
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    args = parser.parse_args()
    if args.max_per_shard < 0:
        parser.error("--max-per-shard must be zero or a positive integer")

    plan = build_plan(
        repo_root=args.repo_root,
        feeds_rel=args.feeds_rel,
        event=args.event,
        system_version=args.system_version,
        channel=args.channel,
        packages_filter=args.packages,
        extensions_filter=args.extensions,
        before_sha=args.before,
        only=args.only,
        max_per_shard=args.max_per_shard,
    )

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"channels={json.dumps(plan['channels'], separators=(',', ':'))}\n")
            fh.write(f"pkg_build_jobs={json.dumps(plan['pkg_build_jobs'], separators=(',', ':'))}\n")
            fh.write(f"git_build_jobs={json.dumps(plan['git_build_jobs'], separators=(',', ':'))}\n")
            fh.write(f"has_channels={'true' if plan['has_channels'] else 'false'}\n")
            fh.write(f"has_pkg_builds={'true' if plan['has_pkg_builds'] else 'false'}\n")
            fh.write(f"has_git_builds={'true' if plan['has_git_builds'] else 'false'}\n")
            fh.write(f"distro_repo={plan['distro_repo']}\n")
            fh.write(f"distro_ref={plan['distro_ref']}\n")
    else:
        print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
