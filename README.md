# OneKVM Package Feed Publisher

GitOps control plane for the official OneKVM package feeds published at `https://pkg.onekvm.org`.

## Directory Layout

Each system version `<x>.<y>.<z>` and release channel (`preview` or `stable`) has its own directory with one base `feed.json` and **one JSON file per extension**:

```text
feeds/
  0.y.z/
    0.2.z/
      0.2.0/
        preview/
          feed.json                # Distro pin, CPU architectures, target machines, sstate cache
          extensions/
            tailscale.json         # One extension per file (zero merge conflicts)
            netbird.json
        stable/
          feed.json
          extensions/
            ...
```

## Published Feed Layout (`https://pkg.onekvm.org`)

- Preview channel: `https://pkg.onekvm.org/preview/<x>.<y>.<z>/`
- Stable channel: `https://pkg.onekvm.org/<x>.<y>.<z>/`

Under each `<channel>/<version>` prefix:

- `packages/all/` — architecture-independent packages (`*_all.ipk`, `onekvm-feed-metadata`)
- `packages/<arch>/main/` — shared CPU-arch runtime packages, `linux-libc-headers`, and companion binaries (`tailscale`, `ddns-go`, etc.)
- `packages/<arch>/extensions/` — CPU-arch `onekvm-extension-*` packages
- `targets/<product>/` — machine-specific packages (kernel modules, `kernel-devsrc`, machine-scoped extensions)

## Dual-Source Extension Manifests

Each file under `extensions/<ext_id>.json` supports two source modes:

### 1. `source: "git"` — Build from source/tag directly in `onekvm-feed`

Best for official extensions and effortless rebuilds when upgrading `<x>.<y>.<z>` (e.g. `0.2.0` → `0.3.0`):

```json
{
  "source": "git",
  "repository": "onekvm/onekvm-extension-tailscale",
  "ref": "v1.106.4",
  "scope": "arch",
  "recipes": [
    "onekvm-extension-tailscale",
    "tailscale"
  ]
}
```

- `recipes` is optional and defaults to `["onekvm-extension-<ext_id>"]`.
- `stable` requires a tag or 40-character commit SHA (floating branches like `main` are rejected).
- Changed `source: "git"` extensions are grouped by build machine (at most 4 parallel runners for CPU-arch builds) and built cleanly via pinned `kas/components-extensions.lock` (no `.debug` PR suffix).

### 2. `source: "release"` — Pull prebuilt `.ipk` from GitHub Releases

Best for external/third-party extensions or fast zero-build publishing from an existing GitHub Release:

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
# Add or update a git-source extension
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview --git \
  --extension tailscale \
  --repo onekvm/onekvm-extension-tailscale \
  --ref v1.106.4 \
  --scope arch \
  --recipe onekvm-extension-tailscale --recipe tailscale

# Add or update a release-source extension from GitHub Release
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview \
  --repo onekvm/onekvm-extension-tailscale --tag v1.106.4

# Promote one or all extensions from preview to stable
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel stable \
  --promote-from preview --extension tailscale

# Validate all feeds
python3 scripts/validate-manifests.py
```

## Workflows & Secrets

Both `publish.yml` (extensions) and `publish-base.yml` (5-machine kernel modules, `kernel-devsrc`, `linux-libc-headers`, and `onekvm-feed-metadata`) share the single-writer `pkg-feed-publish` concurrency queue and the `feed-publish` environment:

| Secret | Scope | Purpose |
| :--- | :--- | :--- |
| `ONEKVM_SIGNING_PRIVATE_KEY` (or `ONEKVM_FEED_SIGNING_PRIVATE_KEY`) | Org or `feed-publish` | ECDSA P-256 OpenPGP feed signing key |
| `ONEKVM_SIGNING_PRIVATE_KEY_PASSPHRASE` (optional) | Org or `feed-publish` | Passphrase if key is encrypted |
| `ONEKVM_PKG_SYNC_SSH_KEY` | `feed-publish` | `pkg-sync` write-only rsync SSH private key |
| `ONEKVM_PKG_SYNC_HOST` | `feed-publish` | Origin host (`38.9.99.26`) |
| `ONEKVM_PKG_SYNC_PORT` | `feed-publish` | Origin SSH port (`9999`) |
