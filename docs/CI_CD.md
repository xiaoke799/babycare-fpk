# CI / CD 流水线

这份文档说明育儿宝（`babycare-fpk`）的持续集成、发布构建和部署流程。
目标不是「有流水线」，而是四条硬约束：

1. **同一套门禁**：GitHub Actions、CNB、本地都调用 `scripts/ci/quality.py`，不存在某个平台少跑几步；
2. **结果可重复**：每条门禁独立数据沙箱；`fnpack` 版本与 SHA-256 固定；Action 固定到 40 位 commit SHA；
3. **发布件可信**：正式包只在 Linux 侧签名构建，缺证书直接失败；发布前逐文件与源码比对；
4. **部署可预检、可回滚**：默认 dry-run；校验包 SHA-256；安装前备份；安装后校验版本与健康接口。

---

## 一、流水线总览

| 触发 | 工作流 | 做什么 |
|---|---|---|
| 推 `master` / 任意 PR / 手动 | `.github/workflows/ci.yml` + `quality.yml` | 静态检查（Python AST、JS `node --check`、工作流 YAML 与 Action SHA 校验）→ 同类问题排查 → CI 工具自测（打包/验包/部署器边界）→ 全量 105+ 门禁（浏览器就绪，`--fail-on-skip`，SKIP 也判红）→ Linux 未签名包构建冒烟 + 包体验收 |
| 推送 `vX.Y.Z` tag / 手动指定 tag | `.github/workflows/release.yml` | tag 必须等于 `manifest.version` → 同一套质量门禁（检出 tag 对应提交）→ Linux 侧使用开发者证书签名构建 → 独立验收签名包 → 上传产物并创建 GitHub Release（附 `.sha256`、`build-info.json`） |
| 手动（需选 tag 与 dry-run） | `.github/workflows/deploy.yml` | 下载指定 Release 资产 → 校验 `.sha256` 并重新验收包体 → SSH 固定主机密钥连接 NAS → **默认只做 dry-run** → 选 `dry_run=false` 时备份数据、调用 `appcenter-cli install-fpk`、校验版本与 `/api/health` |
| 推 `master` / PR | `.cnb.yml` | 调用同一个 `scripts/ci/quality.py` 跑质量门禁（CNB 镜像无 Chromium，渲染门禁会显式 SKIP 并列出） |
| 每周 | `.github/dependabot.yml` | 分组更新 GitHub Actions、`app/backend` 与 `scripts/ci` 的 pip 依赖 |

### 为什么拆成这些工作流

- `ci.yml` 只读权限，PR 与主干都跑，并发组开启 `cancel-in-progress`：同一 PR 连续推提交不会堆积旧任务；
- `quality.yml` 是可复用工作流，`ci.yml` 和 `release.yml` 共用，发布时不会出现「tag 上跑的是另一套门禁」；
- `package-smoke` 在每次 PR/主干上真的调用 `fnpack` 构建并逐字节验收，打包脚本或载荷目录改动损坏会当场暴露，而不是等到发版；
- `release.yml` 用 `contents: write` 且只在 tag / 明确手动触发时运行，签名证书只在 runner 临时目录写入并在 `always()` 步骤清理；
- `deploy.yml` 使用 `workflow_dispatch` + `production` environment，可在仓库 Settings → Environments 给 `production` 配 required reviewers，真正部署需要人工批准；默认 `dry_run=true`，不会误触发生产变更。

---

## 二、本地复现

```bash
# 1) 全量静态检查 + 同类排查 + CI 工具自测 + 门禁（与 CI 同一个入口）
python scripts/ci/quality.py
python scripts/ci/selftest.py   # 只跑 CI 工具自测（stdlib unittest，无需浏览器）

# 2) 只跑全量门禁；每条约 300s 上限，慢门禁单独放宽
python app/backend/run_gates.py --jobs 4 --fail-on-skip \
  --report ci-artifacts/gates.txt \
  --report-json ci-artifacts/gates.json \
  --log-dir ci-artifacts/logs

# 3) 构建未签名冒烟包（Linux/mac 自动下载并校验 fnpack 1.3.4；Windows 请用 --fnpack 指定）
python scripts/ci/build_fpk.py --no-sign --download-fnpack --out-dir dist

# 4) 独立验收交付包（结构 / 签名清单 / 源码逐字节 / 版本）
python scripts/ci/verify_fpk.py dist/babycare-fpk.fpk --expect unsigned
python scripts/ci/verify_fpk.py dist/babycare-fpk.fpk --expect signed --expected-version 0.0.10

# 5) 生成 CI 所需依赖（本地没有时）
python -m pip install -r scripts/ci/requirements.txt
python -m pip install -r scripts/ci/requirements-deploy.txt
```

`run_gates.py` 的退出码与产物：

- `0` 通过（默认 SKIP 不失败；`--fail-on-skip` 时 SKIP 也返回 1）；
- `1` 有失败门禁 / 严格模式有 SKIP；`2` 没有匹配门禁；
- `--report` 文本汇总、`--report-json` 结构化结果（给脚本/CI 摘要用）、`--log-dir` 保存失败/超时/SKIP 门禁完整日志；
- 每条门禁独享 `BABYCARE_DATA_DIR` 临时沙箱，并行 `--jobs 4` 不会互相写同一个数据库/配置。

常用本地命令：

```bash
python app/backend/run_gates.py --list
python app/backend/run_gates.py --only llm_model_discovery,ai_worker_sync --jobs 2
python app/backend/verify_class_sweep.py
```

---

## 三、GitHub 配置清单

在仓库 **Settings → Secrets and variables → Actions** 配置：

### Variables（非敏感）

| 名称 | 说明 |
|---|---|
| `DEPLOY_HOST` | NAS 地址（GitHub 托管 runner 需能通过网络到达，见下方网络说明） |
| `DEPLOY_USER` | 部署用 SSH 用户名 |
| `DEPLOY_PORT` | SSH 端口，可选，默认 22 |

### Secrets（敏感）

| 名称 | 用途 |
|---|---|
| `FNPACK_CERT_KEY` | fnOS 开发者证书私钥 PEM 文本（`fnpack cert` 对应 `developer.key`） |
| `FNPACK_CERT_CRT` | fnOS 开发者证书 PEM 文本（`developer.crt`） |
| `DEPLOY_SSH_KEY` | 部署用 SSH 私钥（建议专用 ed25519 密钥，只授权部署账号） |
| `DEPLOY_KNOWN_HOSTS` | NAS 主机公钥，明文 known_hosts 行；在可信网络执行 `ssh-keyscan -p 端口 NAS地址` 获得 |
| `DEPLOY_SUDO_PASSWORD` | SSH 用户 sudo 密码；若 NAS 已配置 NOPASSWD sudo 可留空 |

> 不要把证书、私钥、密码写进仓库或工作流文件；脚本只通过环境变量/stdin 使用它们，错误日志不回显私钥或密码。

### 环境与分支保护

1. **Settings → Environments → New environment**：新建 `production`，建议开启 Required reviewers（部署审批）。
2. **Settings → Branches**：为 `master` 开启保护，要求以下检查通过：
   - `CI / 质量门禁`（以及其内部的静态检查/门禁 job）
   - 建议开启「Require branches to be up to date」与「Require conversation resolution」。
3. **Actions 权限**：默认只读；`release.yml` 仅在发布 job 申请 `contents: write` 用于创建 Release，符合最小权限。

### NAS 网络说明

GitHub 托管 runner 在公网，无法直接访问家庭内网 `192.168.1.13`。二选一：

- 用 Tailscale / WireGuard / 内网穿透让部署机可访问 NAS，并在 `DEPLOY_KNOWN_HOSTS` 固定主机密钥；
- 或把 `deploy.yml` 的 `runs-on` 改为局域网内的自托管 runner（建议打 `[self-hosted, linux, nas-deploy]` 标签），并在该 runner 上安装 Python 3.12。

不要把 NAS SSH 端口裸露到公网；部署脚本校验主机密钥指纹、默认 dry-run、同版本拒绝覆盖。

---

## 四、发布流程（发版 checklist）

1. 确认 `manifest` 的 `version`（以及由 manifest 派生的 `APP_VERSION`）已更新为 `X.Y.Z`；门禁 `verify_manifest_version.py` 会校验一致；
2. 在本地跑 `python scripts/ci/quality.py --fail-on-skip` 和一次未签名构建验收；
3. 提交并推送 `master`，确认 CI 全绿；
4. 打 tag 并推送：
   ```bash
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```
   也可以手动运行 `Release` 工作流并输入已存在的 tag；
5. `Release` 会自动：
   - 校验 tag 与 `manifest.version` 完全一致（不一致直接失败）；
   - 在该 tag 对应提交上重跑质量门禁（严格 `--fail-on-skip`）；
   - Linux 侧下载固定版本 fnpack（校验 SHA-256）并签名构建；
   - 独立验收签名包：`checksums.json` 逐文件匹配、证书指纹一致、`cmd/*` 有执行位、`app.tgz` 与源码逐字节一致、版本一致；
   - 发布 GitHub Release，附带 `babycare-fpk-X.Y.Z.fpk`、同字节 `babycare-fpk.fpk`、`.sha256`、`build-info.json`（含 commit、fnpack 版本、构建时间、包 SHA-256）。
6. 部署到 NAS：手动运行 `Deploy NAS` 工作流：
   - 第一次选择 `dry_run=true`，确认预检通过（SSH/主机密钥/sudo/版本/空间/上传 SHA-256 核对）；
   - 再运行一次选择 `dry_run=false`，通过 `production` 环境审批后执行正式部署；
   - 部署脚本拒绝同版本覆盖（appcenter-cli 不支持），必须先升版本；
   - 安装前会把 `/vol1/@appdata/babycare-fpk` 备份到 `/tmp/babycare-deploy-backups/babycare-fpk-before-X.Y.Z-<时间>.tgz`（最近 5 份）；
   - 安装后轮询版本与 `/vol1/@appcenter/babycare-fpk/app.sock` 的 `/api/health`，校验 `status=ok`、`database=connected`。

### 回滚

- 应用发布包：在 `Deploy NAS` 里选择上一个已发布的 tag；若当前版本高于目标版本，直接触发正式部署即可（建议先 dry-run）；若版本号相同但内容需要回退，应重新发一个新的 patch 版本，而不是强行覆盖同版本（appcenter-cli 会拒绝）。
- 数据回滚：部署失败时脚本会打印安装前备份路径；在 NAS 上停止应用后，用该 tgz 恢复 `/vol1/@appdata/babycare-fpk` 并修正属主为应用用户。

---

## 五、关键实现位置

| 文件 | 职责 |
|---|---|
| `scripts/ci/quality.py` | 跨平台质量入口：静态检查 + 同类排查 + 门禁 + 摘要 artifact |
| `scripts/ci/build_fpk.py` | 跨平台 stage 组装、fnpack 1.3.4 下载校验、Linux 签名构建、产物/校验和/build-info |
| `scripts/ci/verify_fpk.py` | 独立拆包验收：结构、签名清单、证书指纹、执行位、源码逐字节比对、版本 |
| `scripts/ci/selftest.py` | CI 工具自测：打包/验包/部署器/工作流校验的边界行为（stdlib unittest） |
| `scripts/ci/deploy_nas.py` | SSH 固定主机密钥部署：dry-run 预检、上传核对哈希、备份、官方 `appcenter-cli install-fpk`、健康检查 |
| `.github/workflows/quality.yml` | 可复用质量工作流（静态/同类排查 + 全量门禁） |
| `.github/workflows/ci.yml` | PR/主干 CI + 未签名包构建冒烟 |
| `.github/workflows/release.yml` | tag 发布：版本校验 → 门禁 → 签名构建 → 验收 → GitHub Release |
| `.github/workflows/deploy.yml` | 手动部署（默认 dry-run，production environment） |
| `app/backend/run_gates.py` | 门禁统一跑器：每条独立沙箱、JSON 报告、失败日志、`--fail-on-skip` |

---

## 六、为什么这样设计（踩坑记录）

- **签名包不能二加工**：fnpack 的 `checksums.json` 把每个文件（含 `app.tgz`、`cmd/*`）的 sha256 钉死；Windows fnpack 写的 `cmd/*` mode 恒为 `0666`，装真机会报 10237。所以正式包只能在 Linux 构建，构建后只能验收不能改字节，写回执行位也必须发生在构建前；
- **包体与源码逐字节比对**：只看文件名/大小会放过「包是旧的」事故；`verify_fpk.py` 会解开 `app.tgz` 与工作区 `backend/frontend/ui` 做全量集合与字节比对，同时检查 `cmd/wizard/config` 外层脚本；
- **门禁 SKIP 不能伪装成绿**：GitHub runner 上明确检查浏览器存在并要求 `--fail-on-skip`；CNB 无浏览器时允许 SKIP 但会列在摘要里，避免两种环境混为一个口径；
- **门禁并行隔离**：旧跑器用 runner 进程 PID 建沙箱，`--jobs 4` 时所有门禁共用一个数据目录；现在每条门禁独立 `mkdtemp`，结束后清理；
- **固定版本与校验和**：fnpack 1.3.4 Linux 二进制从官方地址下载并校验 SHA-256；所有第三方 Action 固定到 40 位 commit SHA，Dependabot 每周分组升级，避免上游变动导致流水线漂移；
- **部署默认无副作用**：`dry_run` 默认 `true`；正式部署需显式选择并经过 `production` 环境审批；主机密钥必须匹配 known_hosts；同版本拒绝安装；安装前后都有校验。