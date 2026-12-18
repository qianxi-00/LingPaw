# LingPaw M4A 实机复盘与原视频/上游生态拆解报告

- **日期**：2026-12-18（复盘 2026-12-17 晚间实机运行）
- **复盘分支**：`feat/m4a-live-match`（未合入 `dev`；`dev` 保持在干净的 M2–M3 `4db4341`）
- **结论状态**：**M4A 首局实机验收未通过（FAILED / PAUSED）**，归档根因用于指导 v2 架构重构。
- **核心归因**：**约 95% 为我方软件架构与代码实现缺陷，约 5% 为 Windows + MuMu 模拟器触控参数适配**（MuMu 12 抓帧 `11.8 ms`、IPC 返回 `100% rc=0`、标定正确的 `buy_xp` 命中 `8/8`、急停 `<0.3 ms`；换原生客户端无法解决下面列出的软件缺陷）。

---

## 1. M4A 实机日志量化审计

审计对象（均位于 `.gitignore` 本地路径，已脱敏核对零密钥泄漏）：
- Match #1：`runs/match-20261217T134743Z-42524a.jsonl`（38 动作，362.2s，`1-1 → 2-3`）
- Match #2（最新一次接管跑满 5 分钟）：`runs/match-20261217T144007Z-3eec19.jsonl` + `.log`（18 动作，302.0s，`4-4 → 5-1`）

### 1.1 真实有效率与“虚假 `VERIFIED`”审计

`match_match-20261217T144007Z-3eec19_summary.json` 表面报告 `verified=13 / rejected=1 / uncertain=4`（含 3 次阻塞 `wait` tick 共记 7 次 uncertain），但逐行审计 `packages/brain/lingpaw/agent/verifier.py` 证实 **4/13（30.8%）为纯假阳性盖章，全两把拖拽类操作 `0 / 13` 全部失效**：

| 动作类型 | 实机表面统计（`3eec19`） | 实际画面效果 | 代码根因位置 |
| :--- | :--- | :--- | :--- |
| `carousel_move` | `2 / 2 verified` | **0 有效抢牌** | `verifier.py:158` 缺少分支处理，只要 `confidence >= 0.65` 无条件兜底 `return VERIFIED` |
| `collect_orb` | `1 / 1 verified` | **0 法球拾取** | `verifier.py:145-146` 只要 `after.phase in (PVE_PREP, PVP_PREP, COMBAT)` 即判 `VERIFIED`，不校验法球数量变化 |
| `inspect_point` | `1 / 1 verified` | 未核验面板打开 | `verifier.py:148-155` 非停机阶段即无条件判 `VERIFIED` |
| `move_unit` | `0 / 2`（两把 `0 / 11`） | **0 成功拖拽上阵** | 0ms 起手按住 + 216ms 急拖导致 Unity 3D 射线未抓起棋子；`verifier.py:259` 精确集合对比因 VLM 抖动一律落入 `UNCERTAIN` |
| `equip_item` | `0 / 2`（1 uncertain, 1 rejected） | **0 成功穿装** | 错按端游 TFT 左侧 10 格竖排装备栏建模；金铲铲手游 `(0.026, 0.130)` 是**折叠装备背包图标**，下方为空白边距 |
| `buy_xp` | `8 / 9 verified` | **8/8 真实生效** | 像素重标后纯按钮点击 100% 命中（仅 1 次因跨回合发钱 `+11 - 4 = +7` 判 `UNCERTAIN`） |
| `buy_shop_slot` | `1 / 1 verified` | **1/1 真实生效** | 像素重标后生效（`verifier.py:192` 未强制 `gold_delta == -cost` 需收紧） |

**净有效产出**：5 分钟烧掉 **47 次 VLM 请求**（`177,568` prompt tokens / `45,120` completion tokens），仅换来 **9 次真实游戏内效果**（8 次买经验 + 1 次买牌）——平均 **5.22 次模型调用、33.6 秒才产生 1 次真实有效操作**。

### 1.2 拖拽、法球与选秀失效的物理根因

1. **亚帧点击（15ms）**：`action_executor.py` 的 `tap_hold_s=0.015`（实测 `15.0–16.4 ms`），短于 60 FPS 单帧 `16.67 ms`，极易被 Unity 吞输入。
2. **零起手停顿拖拽（0ms hold / 216ms total）**：`finger_touch_down` 落在起点 18ms（1 帧）后即跳跃 40–80px，Unity 尚未完成棋子拾取判定手指已移开，落点亦无悬停缓冲。
3. **无标尺裸图定位**：发送给 VLM 的 960px 裸图无网格标尺，3D 棋子身体/血条高出脚下六角格 60–90px，导致 VLM 盲猜坐标偏移。
4. **手游 UI 模型错误**：
   - `profiles/jcc_16_9.json` 照搬端游云顶左侧 10 格竖排装备栏，而手游实机为左上折叠装备背包图标；
   - `board_area` 下限 `y >= 0.33` 裁掉了实机 `y ≈ 0.305` 的上方战利品法球；
   - 法球拾取行走需 `1.5–3.0s`，`0.35s` 等待远不足以落地。
5. **选秀 15 秒盲区**：`4-4` 选秀连续 3 帧被误判为 `combat`/`pvp_prep`/`encounter`，之后每 6 秒点一次 4 秒前的过时坐标无法拦截移动圆环。

### 1.3 架构吞吐与决策退化的 6 大根因

1. **单步瓶颈（丢弃 75% 计划）**：提示词让模型生成 `1–4` 个 `suggested_actions`，但 `rule_engine.decide()` 与 `match_loop.py` 仅取 `steps[0]` 并丢弃其余步骤，随后强制重新等待并做整帧 VLM 核验——4 连点 `buy_xp` 耗费 **`29.0s`**（本应 `~1.4s`）。
2. **`UncertainTracker` 连锁锁死整回合**：单次失败拖拽在同一 `step_once()` 内连续两次 `record(UNCERTAIN)`，下一 tick 经 `is_blocked()` 立刻升至 `3/3` 触发 `_aborted_batch_round_id`，直接瘫痪 **3 / 4 个备战回合**（`4-5`、`4-6` 瘫痪 44 秒、`5-1`）。
3. **输出 Token 膨胀 5×**：每帧（含 `combat`）输出均耗 **980.9 completion tokens**（对比 M0-A `196` tokens → `1.57s`），把单次观测拖慢至 **`5.5–6.0s`**。
4. **FIFO 滑窗破坏 KV 前缀缓存**：8 轮 FIFO 队列每次滚动改写 `messages[1]`，使缓存命中率从 M0-A 的 **84%–88%** 跌至 **`33.2%`**。
5. **`ChangeGate` 与 `reuse_after_obs` 失效**：`reusable_obs_max_age_s=1.5s < poll_interval(COMBAT)=2.0s`，且 `_MAX_STALENESS < 5.5s` LLM 耗时，导致 `ChangeGate` 跳过 **`0 / 47`** 次调用。
6. **零深度思考 + `planner_calls = 0`**：`TurnDirectivePlanner` 一次未触发；让 `reasoning_effort="none"` 的 Flash 模型单次硬扛 OCR + 空间坐标 + 阶段识别 + 经济运营，导致 `t_rem=57s`、金币跳变幻觉，以及 8 级 64 血握 `89–100` 金零刷牌。

---

## 2. 参考视频逐帧拆解（OpenAI Skydive 吃鸡一镜到底）

- **源文件**：`D:\系统组件\下载\share_c29355716c13e79281256d3b41e50109.mp4`（720×1380 抖音竖屏导出，`23:35`，BGM 无旁白；经多处倒计时与系统时钟核对确认播放倍速为 **`1.50×`**，对应真实对局 **`35.5 分钟`**）。
- **运行平台与客户端**：**macOS + BlueStacks Air `5.21.795.7549` 安卓模拟器**运行安卓《金铲铲之战》S19「棱彩音乐盛典」（**实锤原视频同样是模拟器，非原生 App**）。
- **核心产品与模型**：视频标题 `"Open Skydive实时操控 Mac金铲铲成功吃鸡一镜到底"`；开场桌面可见 ChatGPT macOS 应用，底栏显示 `GPT-6.3 Astra 轻度`（轻度思考）。
- **关键交互与性能实测（已换算为真实时间 `rt = vt × 1.5`）**：
  1. **虚拟双指针**：人类物理黑鼠标全程静止在左下角，Skydive 用独立虚拟指针操作 BlueStacks 与 Chrome，不抢占物理鼠标。
  2. **开局自主上网查 S19 攻略（`01:15–01:25`，约 `15s rt`）**：1-4 自述不熟新赛季后切到 Chrome 搜 `"金铲铲之战 棱彩音乐盛典 阵容 攻略 2026 羁绊"`，读完羁绊与过渡策略后切回游戏，后续 30+ 分钟始终记住该季机制（如 `51/85` 追踪解锁 5 费派克）。
  3. **多步批处理连发**：5-5 升 9 级时 **7 连点 `购买经验`**（`89→61` 金）仅用 **`2.40s rt`（均 `343 ms/次`，与 LingPaw 的 `340 ms` 安全限流几乎完全一致！）**。
  4. **思考停顿同样为 `3–6s rt`**：并非 60Hz 反射外挂；5-4 选秀同样超时并自述 `"我反应慢了，选秀超时被系统自动分配"`。其聪明与流畅来自于 **“想得对 + 一次发多步连发 + 拖拽物理稳健”**。
  5. **悬停预览穿装与高频局内探查**：6-1 合成装备时把散件拖到派克上方**悬停约 `3.0s rt`**，确认合成预览框后再松手；频繁点击棋子技能/羁绊面板核对属性而非盲猜。
  6. **极简伴随悬浮层**：顶部状态胶囊（单行实时计划如 `8人口 · 5摇滚3海之歌2舞者` / `目标7摇滚 · 存85解锁派克`）+ 流式思考气泡。

---

## 3. 上游四大开源项目一手源码对标（2026-12-18 核验）

| 项目（MIT） | 核心定位 | 对 LingPaw v2 最有价值的工程机制 |
| :--- | :--- | :--- |
| **`Mars-CRM-Agent/OpenSkydive`** | 跨平台后台 MCP 电脑操作 | **① 只有 `observe` + `act(plan)` 两个原子工具（一个意图一次模型调用）**：一次下发完整多步计划（点击/拖拽/等待），本地执行并做画面哈希/ROI 差分检查，整批结束只回传 1 帧；② 后台默认不抢宿主机鼠标；③ 可直接暴露给 Claude Code / Codex 等任意外置 Agent。 |
| **`saadkamal/opensky` (`v0.9.1`)** | 跨平台 L3 桌面 Agent | ① `desktop` 工具支持 **`steps: [1..8]`** `0..1000` 归一化批处理；② `v0.9.1`（2026-12-17）新增独立蓝色虚拟指针，**移动宿主机鼠标不再误触发急停**；③ `app/codex.js` 通过 `codex app-server --stdio`（禁用 shell/apps）将 Codex CLI 作为可插拔推理引擎接入。 |
| **`farzaa/clicky`** | L2 伴随教学光标助手 | ① `ElementLocationDetector.swift` 按屏幕比例匹配 `1366×768`（16:9）防拉伸提升坐标精度；② 极简流式气泡 + 光标指向伴随交互。 |
| **`walidboulanouar/freefall`** | Python Brain + 强 Schema 协议 | `ChangeGate`、Six Clocks 动作级埋点、严格 `additionalProperties: false` 本地 WS 契约（LingPaw M1 已吸收落地）。 |

---

## 4. 下一步输入

本报告全部实证直接输入至重构实施蓝图 [`docs/plans/phase1-v2-dual-track-agent-plan.md`](../../plans/phase1-v2-dual-track-agent-plan.md)，供外部 Agent 交叉评审并指导 v2 落地。
