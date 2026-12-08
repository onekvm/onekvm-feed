# onekvm-feed

English | [简体中文](README.zh-CN.md)

Declarative GitOps package feed publisher for `https://pkg.onekvm.org`.

## Layout (`x.y.z`)

Feed manifests are organized by system version hierarchy (`<x>.y.z/<x>.<y>.z/<x>.<y>.<z>`) and release channel:

```text
feeds/
└── 0.y.z/
    └── 0.2.z/
        └── 0.2.0/
            ├── preview.json   # publishes to https://pkg.onekvm.org/preview/<product>/0.2.0/
            └── stable.json    # publishes to https://pkg.onekvm.org/<product>/0.2.0/
```

No `.ipk` binaries are stored in Git. Each manifest records the exact extension GitHub Release tag, build scope (`arch`, `all`, or `machine`), and SHA-256 checksums for every `.ipk` asset.

## Publishing workflow

1. Extension repositories tag `v*` and publish 4-architecture `.ipk` / `.ipks` assets plus `release-manifest.json` via `onekvm-actions`'s `publish-extension-release.yml`.
2. Update the target manifest:
   ```sh
   python3 scripts/update-manifest.py \
     --system-version 0.2.0 --channel preview \
     --repo onekvm/onekvm-extension-tailscale --tag v1.106.4
   ```
3. Open a PR (`validate.yml` verifies schema, checksums, and unit tests).
4. Merging into `main` runs `publish.yml` under a single global `concurrency` queue (`pkg-feed-publish`):
   - Hydrates the current live baseline over HTTPS (`https://pkg.onekvm.org/...`) so base OS/kernel packages are preserved and write-only `rrsync` servers are supported.
   - Maps CPU architectures to products (`aarch64_cortex-a53` → `nanokvm-pro` & `nanokvm-go`, etc.).
   - Re-indexes with `opkg-make-index --checksum sha256`, enriches icons/sizes, checks monotonic transitions against the live baseline, signs `Packages.asc` with ECDSA P-256 (`OneKVM Release Feed`), and syncs to `pkg.onekvm.org`.
5. Promote from `preview` to `stable`:
   ```sh
   python3 scripts/update-manifest.py \
     --system-version 0.2.0 --channel stable \
     --promote-from preview --extension tailscale
   ```

## Required secrets (`feed-publish` environment)

| Secret | Purpose |
| --- | --- |
| `ONEKVM_FEED_SIGNING_PRIVATE_KEY` | ASCII-armored ECDSA P-256 `OneKVM Release Feed` OpenPGP private key |
| `ONEKVM_FEED_SIGNING_PASSPHRASE` | Optional key passphrase (empty if unprotected) |
| `ONEKVM_PKG_SYNC_SSH_KEY` | Private SSH key for `pkg-sync` (`rrsync`) |
| `ONEKVM_PKG_SYNC_HOST` | Origin host/IP for `pkg.onekvm.org` |
| `ONEKVM_PKG_SYNC_PORT` | SSH port (default `9999`) |
