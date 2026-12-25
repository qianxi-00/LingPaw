# LingPaw（灵爪）Alma 高并行双机异构协作协议

> **适用范围**：本机 `LAPTOP-89IOJKD1`（`F:\ProGram\LingPaw`）与远程工作机 `winbox`（`C:\Users\15146\Job Coding\LingPaw`）在 **Alma Herdr（`Legion` + `Lead` + `agy /swarm`）** 下的全部开发、方案设计、异构复审、验收与发版活动。
> **生效日期**：2026-12-25（自 Orca 正式迁入 Alma）

---

## 1. 架构总览与核心铁律

1. **Herdr 为绝对研发主战场**：使用 `灵爪高并行军团`（阵型 `pincer`、`worktrees: true`）配合 `alma lead spawn` 动态并发池与 `agy` 原生 `/swarm` 实现高并行研发；Alma 左侧另挂 1 个独立轻量娱乐 Bot **`游侠搭子`**（`@youxia-fun`，`omp` `Helium + xhigh`，不绑仓库）。
2. **所有审查（方案 + 代码）强制异构交叉复审**：严禁单模型自写自审。
3. **双速非阻塞审查（绝不被慢审查拖垮主线）**：
   - **快轨同步门禁**：方案由 `mouchen`（`agy Carbon`）起草 → `jiancha`（`agy Carbon`）对抗复审 + **`kimi`（`claude kimi high`）同步异构复核**；代码修改后由 **`kimi`（`claude kimi high`）实时审本机 Diff** + 全仓自动化门禁通过即同步放行。
   - **慢轨后台静默深审**：远程 `winbox codex`（`group/xingchi-loop` + `ultra`，≤5 并发）在后台静默异步执行深度切片审计（既审高危方案也审代码），把实锤缺陷沉淀为 GitHub Issues（`codex-audit` + `p0`/`p1`/`p2`），**不阻塞日常开发主线**；仅当发现实锤 `p0` 安全/数据损坏漏洞时立即插队告警，以及 `dev → test → prod` 发版前要求 `codex-audit` + `p0` Issue 清零。
4. **严格保护零干扰边界**：
   - **严禁触碰** `winbox` 上 `dsh-paper-workbench` 的 Orca Bot 与定时任务；
   - **严禁修改** `~/.omp/agent/config.yml` 全局默认配置（保留用户手动 `hydrogen` 用法），LingPaw 内所有 `omp` 调起必须显式传 `--model google-ai-ultra/gemini-helium --effort xhigh`；
   - **严禁泄露密钥**，公开仓库 `qianxi-00/LingPaw` 的 Issue/PR/日志须彻底脱敏并遵守 `core/` 与 `cartridges/windows_desktop/` **零游戏词红线**。

---

## 2. 9 人军团常驻编制与动态并发配额

### 2.1 常驻军团编制（`灵爪高并行军团` · `pincer`）

| # | Callsign | 中文名 | Role | Harness & 模型 | 思考档位锁定方式 | 默认落点 | 负责域 | 核心职责 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `zongguan` | 总管 | `cmd` | `agy · gemini-4-carbon-high` | 模型 ID 内置 `high` | `local` | `.` | 统筹大局、拆解并行波次、守并发红线、合并代码、跑终审门禁、收割 `codex-audit` Issues（不亲自大段编码） |
| 2 | `mouchen` | 谋臣 | `sco` | `agy · gemini-4-carbon-high` | 模型 ID 内置 `high` | `local` | `docs` | 只读侦察代码库与 `STATUS.md`/`DECISIONS.md`，起草架构与实施方案，划定无冲突文件边界与接口契约 |
| 3 | `jiancha` | 监察 | `rev` | `agy · gemini-4-carbon-high` | 模型 ID 内置 `high` | `local` | `docs` | 方案内部对抗复审（挑刺安全红线、竞态边界、测试盲区、过度设计），与 `mouchen`、`kimi`、`codex` 协同定稿 |
| 4 | `codex` | 断案 | `rev` | `codex · group/xingchi-loop` | `winbox` 默认 `ultra` + Lead `--effort ultra` | `winbox` | `packages/brain` | **只读全栈深度异构总审**（高危方案深审 + 代码/架构/并发/安全切片深审），默认后台静默执行并提 GitHub Issue |
| 5 | `zhizao` | 智造 | `eng` | `agy · gemini-4-neon-xhigh` | 模型 ID 内置 `xhigh` | `local` | `packages/brain` | `packages/brain` 核心运行时、安全底线、视觉/编排与复杂重构主力编码（复杂任务可内部开 `/swarm`） |
| 6 | `wutai` | 舞台 | `eng` | `agy · gemini-helium-xhigh` | 模型 ID 内置 `xhigh`（重活可切 `neon-xhigh`） | `local` | `apps/desktop-stage` | Electron 双窗桌宠舞台、`protocol/`、回归测试与中等模块并行施工（独立 worktree 与 `zhizao` 并行） |
| 7 | `kimi` | 玄鉴 | `rev` | `claude · auto/kimi-k3.2-flash` | **强制 Lead `--effort high`** | `local`（忙时溢 `winbox`） | `packages/brain` | **快轨同步异构双审（方案复核 + 修改后代码复审）**：同步复核方案文档、零 `push` 延迟审查本地实时 Diff |
| 8 | `dpsk` | 勤务 | `eng` | `claude · auto/deepseek-v4.1-flash` | 双机默认 `max` + Lead `--effort max` | `local` + `winbox` | `docs/memory` | 轻量杂活：文档与 `STATUS.md` 同步、日志/夹具整理、Issue 汇总、远程 `winbox` git/worktree 清理 |
| 9 | `youxia` | 游侠 | `eng` | `omp · google-ai-ultra/gemini-helium` | **强制 Lead `--effort xhigh`** | `local` | `packages/brain` | 本机高思考机动外援（疑难 Bug 第二视角排查、独立复现探针）；与 Alma 娱乐 Bot 共享 `omp ≤ 2` 硬顶 |

### 2.2 动态并发池硬顶与硬件守卫

| 子代理池 | Harness / 模型 / 思考档位 | 硬并发上限 | 算力落点 | 强制守卫 |
| :--- | :--- | :---: | :--- | :--- |
| 远程深审池 (`codex`) | `codex` · `group/xingchi-loop` · `ultra` | **≤ 5** | 仅 `winbox` | 派发前必查 `alma legion bases --json`；`winbox` 空闲内存 `< 2.5 GB` 时限流至 **≤ 2** 防 OOM；严格只读 |
| 快轨异构复审池 (`kimi`) | `claude` · `auto/kimi-k3.2-flash` · **`high`** | **≤ 3** | 本机优先，溢出 `winbox` | **禁止裸跑 `legion spawn`**（会继承全局 `max`），必须走 `alma lead spawn --effort high` |
| 全能杂务池 (`dpsk`) | `claude` · `auto/deepseek-v4.1-flash` · `max` | **≤ 3** | 本机 + `winbox`（合计 ≤ 3） | 仅接杂活、文档、日志与远程 git 维护，不改核心安全/架构代码 |
| 本地 `agy` 池 | `agy` · `Carbon High` / `Neon XHigh` / `Helium XHigh` | **不限** | 本机（支持原生 `/swarm`） | 主控/双军师锁 `gemini-4-carbon-high`；编码按难度动态选 `neon-xhigh` / `helium-xhigh` |
| 本地 `omp` 池 (`youxia`) | `omp` · `google-ai-ultra/gemini-helium` · **`xhigh`** | **≤ 2（全局共享）** | 仅本机 | **严禁切其他模型或低于 `xhigh`**；Alma 侧 `游侠搭子` 活跃占用 1 槽时，军团最多再开 1 槽；必须走 `alma lead spawn --effort xhigh` |

---

## 3. 双速非阻塞异构审查 SOP

### 3.1 方案设计阶段（双军师 + `kimi` 同步异构快审 + 高危叠 `codex`）
1. `mouchen`（`agy Carbon`）读取 `docs/memory/STATUS.md`、`docs/adr/DECISIONS.md` 与相关源码，起草方案与互斥文件边界。
2. `jiancha`（`agy Carbon`）做内部对抗审查，同时 **`kimi`（`claude kimi high`）并行执行异构方案复核**（查架构盲区、接口契约、测试门禁与安全底线）→ 常规迭代达成异构一致即可立项开写。
3. 若涉及**核心安全运行时（`core/safety` / `core_runtime` / `physical_lease`）、跨进程协议（`protocol/`）或大架构重构**：将方案分支推送远端并异步派发 `winbox codex (ultra)` 深审；等待期间主线可并行写探针或离线测试夹具（绝不干等），待 `codex` 回传阻塞意见后定稿。

### 3.2 编码实施与快轨同步放行（Worktree 并行 + `kimi` 零延迟审 Diff）
1. `zhizao` 与 `wutai` 按互斥文件边界在独立 git worktree 并行施工（复杂模块可在 `zhizao` 内部再起 `agy /swarm`）。
2. 代码改动汇合后，立即在本机同步派发 **1–3 路 `kimi`（`claude --model auto/kimi-k3.2-flash --effort high`）** 按文件切片复审实时 Diff（零 `git push` 延迟），同步跑通全仓自动化门禁：
   - `packages/brain`: `uv run --no-sync pytest -q`（连续双跑）、`uv run --no-sync ruff check .`、`uv run --no-sync mypy --strict lingpaw`
   - `apps/desktop-stage`: `pnpm test`
   - 零游戏词扫描：`rg -i "doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯" packages/brain/lingpaw/core packages/brain/lingpaw/cartridges/windows_desktop`（必须 0 命中 / exit 1）
   - `git diff --check`（exit 0）
3. `kimi` 复审 `PASS` 且门禁全绿 → 立即推进下一波次或合入 `dev`，**主流程不等待 `codex`**。

### 3.3 慢轨后台静默深审与 GitHub Issues 闭环（`winbox codex ultra`）
1. `zongguan` 推送评审分支/提交到 `origin` 后，按模块切片在后台异步派发 **1–5 路 `winbox codex`**（`--computer winbox --workspace LingPaw --agent codex --model group/xingchi-loop --effort ultra`），**主线继续干下一项任务**。
2. 每个 `codex` 切片只读 `git fetch` 并检出指定 SHA（只读、严禁修改仓库提交），对**已复现/实锤的缺陷**直接按如下规范创建或更新 GitHub Issue（`gh issue create --repo qianxi-00/LingPaw`）：
   - **必打标签**：`codex-audit` + 严重度（`p0` / `p1` / `p2`）
   - **标题格式**：`[codex-audit][P0|P1|P2] <模块>: <一句话根因>`
   - **正文必填项**：目标精确 SHA、涉及文件路径与行号、可复现步骤或离线对照测试结论、影响边界与建议修法；**严格脱敏，禁止包含任何密钥/令牌/私有环境值，禁止在 `core`/`windows_desktop` 语境引入游戏专属词**。
   - **去重规则**：建 Issue 前先 `gh issue list --repo qianxi-00/LingPaw --label codex-audit --state open` 查重，同根因直接追加评论不重复建单。
3. **闭环与放行门槛**：
   - `p0` 实锤缺陷：`codex` 建单同时通过 Lead 回复触发告警，`zongguan` 优先插队安排修复；
   - `p1`/`p2` 缺陷：`zongguan` 在下一波次规划时统一拉取 `codex-audit` Open Issues 批量认领并修完关闭；
   - **发版硬门禁**：`dev → test → prod` 晋升前，`gh issue list --repo qianxi-00/LingPaw --label codex-audit --label p0 --state open` 必须为空。

---

## 4. Windows PowerShell 7 派发命令速查（`zongguan` 必守）

> [!CAUTION]
> **Windows 两项硬坑规避**：
> 1. **UTF-8 管道防乱码**：在 `pwsh` 中通过管道向 `alma lead spawn --file -` 传中文任务单前，**必须先执行** `$OutputEncoding = [Text.UTF8Encoding]::new($false)`，否则中文会变成 `?`。
> 2. **禁止点击运行中 `agy` 窗格内权限切换按钮**：Alma `0.4.3048` 在 Windows 上切换运行中 `agy` 权限模式会发 `^C^C` 退出且无法自动重启；全局 `herdrSkipPermissions = true` 已开启，新建窗格默认完全授权，无需手动切换。

```powershell
# Alma CLI 统一别名（未在 PATH 时）
$ALMA = 'F:\ProGramApp\Alma\alma-server\resources\cli\alma'
$OutputEncoding = [Text.UTF8Encoding]::new($false)

# 0) 派发远程任务前先核验 winbox 负载与空闲内存
node $ALMA legion bases --json

# 1) 本机同步快审：kimi（强制 --effort high，≤3 并发）
@'
任务：只读复审 feat/v42-p0-fixes 当前工作区改动（方案/代码）...
'@ | node $ALMA lead spawn --agent claude --workspace LingPaw --model auto/kimi-k3.2-flash --effort high "Kimi 快审: <主题>" --file -

# 2) 远程后台静默深审：winbox codex（group/xingchi-loop + ultra，≤5 并发）
@'
任务：后台只读切片审计 origin/feat/v42-p0-fixes @ <SHA>（严禁改动仓库），实锤问题去重后提 GitHub Issue（标签 codex-audit + p0/p1/p2）...
'@ | node $ALMA lead spawn --agent codex --computer winbox --workspace LingPaw --model group/xingchi-loop --effort ultra "Codex 深审: <切片>" --file -

# 3) 轻量杂活：dpsk（本机或 --computer winbox，双机合计 ≤3 并发）
@'
任务：同步整理 docs/memory/STATUS.md 与测试日志摘要...
'@ | node $ALMA lead spawn --agent claude --workspace LingPaw --model auto/deepseek-v4.1-flash --effort max "DPSK 杂务: <主题>" --file -

# 4) 本机高思考机动外援：youxia omp（严锁 Helium + xhigh，与娱乐 Bot 共享 ≤2 并发）
@'
任务：独立第二视角复现并定位 <问题>...
'@ | node $ALMA lead spawn --agent omp --workspace LingPaw --model google-ai-ultra/gemini-helium --effort xhigh "游侠外援: <主题>" --file -
```
