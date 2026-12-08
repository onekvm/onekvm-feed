# OneKVM Package Feed Publisher

GitOps control plane for the official OneKVM package feeds published at `https://pkg.onekvm.org`.

## Directory Layout

Each system version `<x>.<y>.<z>` and release channel (`preview` or `stable`) has its own directory with one base `feed.json`, per-set Linux/OE package files under `packages/`, and per-extension files under `extensions/`:

```text
feeds/
  0.y.z/
    0.2.z/
      0.2.0/
        preview/
          feed.json                # Distro pin, CPU architectures, target machines, sstate cache
          packages/
            kernel.json            # Kernel modules, kernel-devsrc, linux-libc-headers, metadata
            cli-tools.json         # Optional CPU-arch Linux package groups / extra OE packages
          extensions/
            tailscale.json         # One extension per file (zero merge conflicts)
            netbird.json
        stable/
          feed.json
          packages/
          extensions/
```

## Published Feed Layout (`https://pkg.onekvm.org`)

- Preview channel: `https://pkg.onekvm.org/preview/<x>.<y>.<z>/`
- Stable channel: `https://pkg.onekvm.org/<x>.<y>.<z>/`

Under each `<channel>/<version>` prefix:

- `packages/all/` — architecture-independent packages (`*_all.ipk`, `onekvm-feed-metadata`)
- `packages/<arch>/main/` — shared CPU-arch Linux/OE packages, `linux-libc-headers`, and companion binaries (`tailscale`, `ddns-go`, etc.)
- `packages/<arch>/extensions/` — CPU-arch `onekvm-extension-*` packages
- `targets/<product>/` — machine-specific packages (kernel modules, `kernel-devsrc`, machine-scoped extensions/packagegroups)

## Linux / OE Package Manifests (`packages/<id>.json`)

### Kernel modules & headers (`scope: "machine"`)

```json
{
  "scope": "machine",
  "build_kernel": true,
  "recipes": ["kernel-devsrc", "linux-libc-headers", "onekvm-feed-metadata"],
  "include_runtime_deps": false
}
```

### Shared CPU-arch Linux tools (`scope: "arch"`, 4 runners — no duplicate arm64 builds)

```json
{
  "scope": "arch",
  "recipes": ["packagegroup-onekvm-cli-tools"],
  "include_runtime_deps": true
}
```

Available OE package groups in `onekvm-distro`: `packagegroup-onekvm-cli-tools`, `packagegroup-onekvm-network-diagnostics`, `packagegroup-onekvm-filesystem-tools`, `packagegroup-onekvm-buildessential` (`scope: "arch"`), plus `packagegroup-onekvm-devtools` and `packagegroup-onekvm-iscsi` (`scope: "machine"`). Any standalone OE / `meta-openembedded` recipe (e.g. `htop`, `python3`, `screen`) can also be listed directly in `recipes`.

## Dual-Source Extension Manifests (`extensions/<id>.json`)

### 1. `source: "git"` — Build directly from source/tag in `onekvm-feed`

```json
{
  "source": "git",
  "repository": "onekvm/onekvm-extension-tailscale",
  "ref": "v1.106.4",
  "scope": "arch",
  "recipes": ["onekvm-extension-tailscale", "tailscale"]
}
```

- `recipes` defaults to `["onekvm-extension-<id>"]`.
- `stable` requires a tag or 40-char commit SHA.
- The workflow checks out each repository at its manifest `ref` and passes it to the distro build via `ONEKVM_RELEASE_WORKTREES`. Use `layer` to override the default `oe-recipes` directory.
- Changed `source: "git"` extensions are split into balanced shards of at most `max_per_shard` entries per machine. The default `max_per_shard=12` gives a 35-extension feed three shards per CPU architecture. Set `max_per_shard` to `0` to disable sharding. Each shard produces clean release IPKs without `.debug` PR suffixes.

### 2. `source: "release"` — Pull prebuilt `.ipk` from GitHub Releases

```json
{
  "source": "release",
  "repository": "onekvm/onekvm-extension-tailscale",
  "tag": "v1.106.4",
  "scope": "arch",
  "assets": {
    "aarch64_cortex-a53": [
      { "name": "onekvm-extension-tailscale_1.106.4-r12_aarch64_cortex-a53.ipk", "sha256": "..." }
    ]
  }
}
```

## Helper Commands

```bash
# Add a CPU-arch Linux package set
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview \
  --package-set cli-tools --scope arch \
  --recipe packagegroup-onekvm-cli-tools

# Add or update a git-source extension
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview --git \
  --extension tailscale \
  --repo onekvm/onekvm-extension-tailscale \
  --ref v1.106.4 --scope arch \
  --recipe onekvm-extension-tailscale --recipe tailscale

# Import a release-source extension from GitHub Release
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview \
  --repo onekvm/onekvm-extension-tailscale --tag v1.106.4

# Promote from preview to stable
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel stable \
  --promote-from preview --promote-package-set kernel --extension tailscale

# Validate all feeds
python3 scripts/validate-manifests.py
```

## Workflow & Secrets

| Workflow | Trigger on `main` | Build jobs |
| :--- | :--- | :--- |
| `publish-packages.yml` | Changes under `feeds/**/packages/**` | One job per channel, machine, and package set |
| `publish-extensions.yml` | Changes under `feeds/**/extensions/**` | One job per git extension shard, controlled by `max_per_shard` |

Manual dispatch takes `system_version`, `channel`, `subtrees`, and `dry_run`. `packages` and `extensions` default to `ALL`, and `publish-extensions.yml` also takes `max_per_shard` (default `12`).

Build jobs from both workflows run in parallel without a lock. Only the `publish` job in each workflow holds the job-level `pkg-feed-publish` concurrency lock and the `feed-publish` environment, so indexing, signing, and rsync to `pkg.onekvm.org` run one at a time.

| Secret | Scope | Purpose |
| :--- | :--- | :--- |
| `ONEKVM_FEED_SIGNING_PRIVATE_KEY` (or org `ONEKVM_SIGNING_PRIVATE_KEY`) | Repo / Org | ECDSA P-256 OpenPGP feed signing key |
| `ONEKVM_FEED_SIGNING_PASSPHRASE` (optional) | Repo / Org | Passphrase if key is encrypted |
| `ONEKVM_PKG_SYNC_SSH_KEY` | Repo / `feed-publish` | `pkg-sync` write-only rsync SSH private key |
| `ONEKVM_PKG_SYNC_HOST` | Repo / `feed-publish` | Origin host (`38.9.99.26`) |
| `ONEKVM_PKG_SYNC_PORT` | Repo / `feed-publish` | Origin SSH port (`9999`) |
