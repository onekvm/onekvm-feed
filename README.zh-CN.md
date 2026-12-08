# OneKVM 软件源发布仓库（`onekvm-feed`）

OneKVM 官方软件源（`https://pkg.onekvm.org`）的 GitOps 控制与发布仓库。

## 目录结构

每个系统版本 `<x>.<y>.<z>` 与渠道（`preview` / `stable`）独立成目录，包含一份基础 `feed.json` 以及**每个扩展一个独立 JSON 文件**：

```text
feeds/
  0.y.z/
    0.2.z/
      0.2.0/
        preview/
          feed.json                # 发行版固定提交、CPU 架构、机型列表与 sstate 缓存
          extensions/
            tailscale.json         # 一扩展一文件，PR 互不冲突
            netbird.json
        stable/
          feed.json
          extensions/
            ...
```

## 发布目录结构（`https://pkg.onekvm.org`）

- 预览渠道：`https://pkg.onekvm.org/preview/<x>.<y>.<z>/`
- 稳定渠道：`https://pkg.onekvm.org/<x>.<y>.<z>/`

各 `<渠道>/<版本>` 下按架构与机型分层：

- `packages/all/` — 架构无关包（`*_all.ipk`、`onekvm-feed-metadata`）
- `packages/<arch>/main/` — 通用 CPU 架构运行时包、`linux-libc-headers` 及扩展伴生二进制（如 `tailscale`、`ddns-go`）
- `packages/<arch>/extensions/` — 通用 CPU 架构的 `onekvm-extension-*` 扩展包
- `targets/<product>/` — 机型专属包（内核模块、`kernel-devsrc`、机型限定扩展）

## 双模式扩展声明（同一目录混用）

`extensions/<ext_id>.json` 支持两种来源模式：

### 1. `source: "git"` — 由 `onekvm-feed` 拉取源码 / tag 直接编译并发布

适合官方扩展，也方便系统升级（如 `0.2.0` → `0.3.0`）时批量重编：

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

- `recipes` 可选，省略时默认为 `["onekvm-extension-<ext_id>"]`。
- `stable` 渠道要求 `ref` 为 tag 或 40 位 commit SHA（禁止 `main` 等浮动分支）。
- 变更的 `source: "git"` 扩展会**按构建机型分组**（通用架构最多 4 个 runner 并行），通过临时固定 `kas/components-extensions.lock` 产出无 `.debug` 后缀的干净正式 IPK。

### 2. `source: "release"` — 拉取扩展仓库 GitHub Release 成品发布

适合外部/第三方扩展，或已发布 GitHub Release 的扩展零编译快速同步：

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
# 新增或更新 git 源码构建扩展
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview --git \
  --extension tailscale \
  --repo onekvm/onekvm-extension-tailscale \
  --ref v1.106.4 \
  --scope arch \
  --recipe onekvm-extension-tailscale --recipe tailscale

# 从扩展 GitHub Release 导入 release 模式扩展
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel preview \
  --repo onekvm/onekvm-extension-tailscale --tag v1.106.4

# 将指定扩展从 preview 晋升到 stable
python3 scripts/update-manifest.py \
  --system-version 0.2.0 --channel stable \
  --promote-from preview --extension tailscale

# 校验所有配置
python3 scripts/validate-manifests.py
```

## 工作流与密钥

`publish.yml`（扩展源发布）与 `publish-base.yml`（5 机型内核模块、`kernel-devsrc`、`linux-libc-headers`、`onekvm-feed-metadata`）共用 `pkg-feed-publish` 单写者并发队列与 `feed-publish` Environment：

| Secret | 作用域 | 用途 |
| :--- | :--- | :--- |
| `ONEKVM_SIGNING_PRIVATE_KEY`（或 `ONEKVM_FEED_SIGNING_PRIVATE_KEY`） | 组织级或 `feed-publish` | ECDSA P-256 OpenPGP 源签名私钥 |
| `ONEKVM_SIGNING_PRIVATE_KEY_PASSPHRASE`（可选） | 组织级或 `feed-publish` | 私钥口令 |
| `ONEKVM_PKG_SYNC_SSH_KEY` | `feed-publish` | `pkg-sync` 只写 rsync SSH 私钥 |
| `ONEKVM_PKG_SYNC_HOST` | `feed-publish` | 源站主机（`38.9.99.26`） |
| `ONEKVM_PKG_SYNC_PORT` | `feed-publish` | 源站 SSH 端口（`9999`） |
