# OneKVM 软件源发布仓库（`onekvm-feed`）

OneKVM 官方软件源（`https://pkg.onekvm.org`）的 GitOps 控制与发布仓库。

## 目录结构

每个系统版本 `<x>.<y>.<z>` 与渠道（`preview` / `stable`）独立成目录，包含一份基础 `feed.json`，以及平级的 `packages/`（Linux / OE 软件包）和 `extensions/`（OneKVM 扩展）：

```text
feeds/
  0.y.z/
    0.2.z/
      0.2.0/
        preview/
          feed.json                # 发行版固定提交、CPU 架构、机型列表与 sstate 缓存
          packages/
            kernel.json            # 5 机型内核模块、kernel-devsrc、linux-libc-headers、元数据
            cli-tools.json         # 可选：通用 CPU 架构 Linux 工具组或任意 OE 单包
          extensions/
            tailscale.json         # 一扩展一文件，PR 互不冲突
            netbird.json
        stable/
          feed.json
          packages/
          extensions/
```

## 发布目录结构（`https://pkg.onekvm.org`）

- 预览渠道：`https://pkg.onekvm.org/preview/<x>.<y>.<z>/`
- 稳定渠道：`https://pkg.onekvm.org/<x>.<y>.<z>/`

各 `<渠道>/<版本>` 下按架构与机型分层：

- `packages/all/` — 架构无关包（`*_all.ipk`、`onekvm-feed-metadata`）
- `packages/<arch>/main/` — 通用 CPU 架构 Linux/OE 软件包、`linux-libc-headers` 及扩展伴生二进制（如 `tailscale`、`ddns-go`）
- `packages/<arch>/extensions/` — 通用 CPU 架构的 `onekvm-extension-*` 扩展包
- `targets/<product>/` — 机型专属包（内核模块、`kernel-devsrc`、机型限定工具组/扩展）

## Linux / OE 软件包声明（`packages/<id>.json`）

### 内核模块与头文件（`scope: "machine"`，5 机型并行）

```json
{
  "scope": "machine",
  "build_kernel": true,
  "recipes": ["kernel-devsrc", "linux-libc-headers", "onekvm-feed-metadata"],
  "include_runtime_deps": false
}
```

### 通用 CPU 架构 Linux 软件包（`scope: "arch"`，4 架构并行，arm64 不重复编）

```json
{
  "scope": "arch",
  "recipes": ["packagegroup-onekvm-cli-tools"],
  "include_runtime_deps": true
}
```

`onekvm-distro` 已内置常用包组：`packagegroup-onekvm-cli-tools`、`packagegroup-onekvm-network-diagnostics`、`packagegroup-onekvm-filesystem-tools`、`packagegroup-onekvm-buildessential`（建议 `scope: "arch"`），以及 `packagegroup-onekvm-devtools`、`packagegroup-onekvm-iscsi`（建议 `scope: "machine"`）。也支持在 `recipes` 中直接填写任意 OE / `meta-openembedded` 单包名（如 `htop`、`python3`、`screen`），开启 `include_runtime_deps: true` 时会自动打出完整运行时依赖 `.ipk`。

## 双模式扩展声明（`extensions/<id>.json`）

### 1. `source: "git"` — 由 `onekvm-feed` 拉源码 / tag 直接编译发布

```json
{
  "source": "git",
  "repository": "onekvm/onekvm-extension-tailscale",
  "ref": "v1.106.4",
  "scope": "arch",
  "recipes": ["onekvm-extension-tailscale", "tailscale"]
}
```

- `recipes` 可选，默认 `["onekvm-extension-<id>"]`；`stable` 要求 `ref` 为 tag 或 40 位 SHA。
- 工作流按清单中的 `ref` 检出每个扩展仓库，再通过 `ONEKVM_RELEASE_WORKTREES` 交给发行版构建。`layer` 可指定其他目录，默认为 `oe-recipes`。
- 变更的 `source: "git"` 扩展按机型切分为每片最多 `max_per_shard` 个扩展的均衡分片。默认 `max_per_shard=12` 时，35 个扩展在每个 CPU 架构使用 3 个分片。设置为 `0` 可关闭分片。每个分片产出无 `.debug` 后缀的干净正式 IPK。

### 2. `source: "release"` — 拉取扩展 GitHub Release 成品发布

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

## 常用脚本命令

```bash
# 新增通用 CPU 架构 Linux 包组
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview \
  --package-set cli-tools --scope arch \
  --recipe packagegroup-onekvm-cli-tools

# 新增或更新 git 源码构建扩展
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview --git \
  --extension tailscale \
  --repo onekvm/onekvm-extension-tailscale \
  --ref v1.106.4 --scope arch \
  --recipe onekvm-extension-tailscale --recipe tailscale

# 从扩展 GitHub Release 导入 release 模式扩展
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview \
  --repo onekvm/onekvm-extension-tailscale --tag v1.106.4

# 从 preview 晋升到 stable
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel stable \
  --promote-from preview --promote-package-set kernel --extension tailscale

# 校验所有配置
python3 scripts/validate-manifests.py
```

## 工作流与密钥

| 工作流 | `main` 上的触发路径 | 构建任务 |
| :--- | :--- | :--- |
| `publish-packages.yml` | `feeds/**/packages/**` 下的变更 | 每个渠道、机型和软件包集组合一个任务 |
| `publish-extensions.yml` | `feeds/**/extensions/**` 下的变更 | 每个 Git 扩展分片一个任务，由 `max_per_shard` 控制 |

手动触发可填写 `system_version`、`channel`、`subtrees` 和 `dry_run`。`packages` 与 `extensions` 默认为 `ALL`，`publish-extensions.yml` 另有 `max_per_shard`（默认 `12`）。

两个工作流的构建任务不加锁、并行运行。只有各自的 `publish` 任务持有任务级 `pkg-feed-publish` 并发锁与 `feed-publish` 环境，向 `pkg.onekvm.org` 的索引、签名和 rsync 逐个执行。

| Secret | 作用域 | 用途 |
| :--- | :--- | :--- |
| `ONEKVM_FEED_SIGNING_PRIVATE_KEY`（或组织级 `ONEKVM_SIGNING_PRIVATE_KEY`） | 仓库 / 组织 | ECDSA P-256 OpenPGP 源签名私钥 |
| `ONEKVM_FEED_SIGNING_PASSPHRASE`（可选） | 仓库 / 组织 | 私钥口令 |
| `ONEKVM_PKG_SYNC_SSH_KEY` | 仓库 / `feed-publish` | `pkg-sync` 只写 rsync SSH 私钥 |
| `ONEKVM_PKG_SYNC_HOST` | 仓库 / `feed-publish` | 源站主机（`38.9.99.26`） |
| `ONEKVM_PKG_SYNC_PORT` | 仓库 / `feed-publish` | 源站 SSH 端口（`9999`） |
