# onekvm-feed

[English](README.md) | 简体中文

面向 `https://pkg.onekvm.org` 的声明式 GitOps 软件包源统一发布仓库。

## 目录结构（按 `<x>.y.z/<x>.<y>.z/<x>.<y>.<z>` 层级存放）

```text
feeds/
└── 0.y.z/
    └── 0.2.z/
        └── 0.2.0/
            ├── preview.json   # 发布到 https://pkg.onekvm.org/preview/0.2.0/{packages,targets}/...
            └── stable.json    # 发布到 https://pkg.onekvm.org/0.2.0/{packages,targets}/...
```

线上发布目录结构（通用 CPU 架构独立存放，Pro / Go 等同架构机型共享，不重复存储）：

```text
https://pkg.onekvm.org/<preview/>0.2.0/
├── packages/
│   ├── all/                                 # 架构无关包与扩展（含 onekvm-feed-metadata）
│   ├── aarch64_cortex-a53/{main,extensions} # NanoKVM Pro 与 NanoKVM Go 共用
│   ├── riscv64_c906/{main,extensions}       # NanoKVM / Cube
│   ├── arm_cortex-a7t2hf-neon-vfpv4/{main,extensions} # PicoKVM
│   └── x86_64_generic-v3/{main,extensions}  # QEMU x86-64
└── targets/<product>/                       # 机型/内核专属包与硬件扩展
```

仓库内**不存放 `.ipk` 二进制**，只记录各扩展的 GitHub Release tag、构建粒度（`arch` / `all` / `machine`）以及每个 `.ipk` 的 SHA-256 校验值。

## 统一发布流程

对 `https://pkg.onekvm.org` 的所有写入均**唯一**经由 `onekvm-feed` 完成，共享同一个全局串行队列（`concurrency: pkg-feed-publish`）和 `feed-publish` Environment 密钥：

### A. 基础源（内核模块、`kernel-devsrc` 内核头、`linux-libc-headers` 及可选基础包）

在 GitHub Actions 运行 **Build and Publish Base Feed (Kernel Modules & Headers)**（[publish-base.yml](.github/workflows/publish-base.yml)）：
- 自动读取 `feeds/<x>.y.z/<x>.<y>.z/<x>.<y>.<z>/<channel>.json` 中锁定的 `distro_repo` / `distro_ref`；
- 利用共享 sstate 镜像 5 机型并行构建内核模块、`kernel-devsrc`、`linux-libc-headers`、`onekvm-feed-metadata`（可选勾选 `include_feed_tools` 一并编 `packagegroup-onekvm-feed-tools`）；
- 汇总后用 `OneKVM Release Feed` P-256 签名并发布到 `packages/all`、`packages/<arch>/main` 与 `targets/<product>`。

### B. 独立扩展发布

1. 扩展仓库打 `v*` tag，通过 `onekvm-actions` 的 `publish-extension-release.yml` 自动汇总各架构 `.ipk` / `.ipks` 与 `release-manifest.json` 并发布 GitHub Release。
2. 更新对应版本与通道的清单：
   ```sh
   python3 scripts/update-manifest.py \
     --system-version 0.2.0 --channel preview \
     --repo onekvm/onekvm-extension-tailscale --tag v1.106.4
   ```
3. 提交 PR（`validate.yml` 自动校验清单格式、版本号路径一致性与单元测试）。
4. 合并到 `main` 后，`publish.yml` 在全局唯一串行队列（`concurrency: pkg-feed-publish`）中执行：
   - 通过公开 HTTPS 拉取线上现有基线（天然保留 distro 基础包/内核模块，并兼容只写 `rrsync` 服务器）；
   - 按 CPU 架构自动映射到 5 个产品目录（如 `aarch64_cortex-a53` 同时写入 `nanokvm-pro` 与 `nanokvm-go`）；
   - 重新生成 `Packages`（SHA-256）、补齐图标元数据、执行防降级/防误删检查、使用 `OneKVM Release Feed` ECDSA P-256 私钥签 `Packages.asc`，最后 `rsync --delete --mkpath` 推送到 `pkg.onekvm.org`。
5. 从 `preview` 晋升到 `stable`：
   ```sh
   python3 scripts/update-manifest.py \
     --system-version 0.2.0 --channel stable \
     --promote-from preview --extension tailscale
   ```

## `feed-publish` Environment 所需 Secrets

| Secret | 用途 |
| --- | --- |
| `ONEKVM_FEED_SIGNING_PRIVATE_KEY` | `OneKVM Release Feed` ECDSA P-256 OpenPGP 私钥（ASCII-armored） |
| `ONEKVM_FEED_SIGNING_PASSPHRASE` | 私钥口令（无口令可留空） |
| `ONEKVM_PKG_SYNC_SSH_KEY` | `pkg-sync`（`rrsync`）专用 SSH 私钥 |
| `ONEKVM_PKG_SYNC_HOST` | `pkg.onekvm.org` 源站地址/IP |
| `ONEKVM_PKG_SYNC_PORT` | SSH 端口（默认 `9999`） |
