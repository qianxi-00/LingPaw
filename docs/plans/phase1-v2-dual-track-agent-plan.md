# LingPaw Phase 1 v2 改造实施方案：双轨异步 + 批处理 Agent 架构（v2.0 · 交叉评审定稿版）

> **版本状态**：`v2.0 · 交叉评审定稿版（待最终确认开工）`（2026-12-18，闭环全部外部审查 `R-V2-01 ~ R-V2-12`，吸收视频关键帧纠偏、源码级 P0 冲突修复与 4 项工程边界加固）。
> **适用范围**：基于已完成并合入 `dev`（`4db4341`）的 M0-A / M0-B / M0-C / M1 安全与驱动底座，重构 M3/M4A 感知、批处理执行、真实核验、双轨大脑与悬浮控制条，在 **Windows 10/11 + MuMu 模拟器 12** 上稳定、流畅、聪明地独立完成《金铲铲之战》（S19「棱彩音乐盛典」· 标准匹配）完整对局。
> **关联实证**：[`docs/research/reports/m4a-postmortem-and-video-analysis.md`](../research/reports/m4a-postmortem-and-video-analysis.md)（M4A 实机日志审计 + OpenAI Skydive 吃鸡视频逐帧拆解 + 四大开源项目源码对标）。

---

## 0. 交叉评审闭环追踪表（Draft v1.0 → v2.0 / R-V2-01 ~ R-V2-12）

| 编号 | 优先级 | 评审发现的问题 / 画面实锤 / 代码冲突 | v2.0 锁定落地方案 | 对应章节 |
| :--- | :---: | :--- | :--- | :--- |
| **R-V2-01** | **P0** | 左上装备背包 `(0.026, 0.130)` 是跨回合常驻开关抽屉（Toggle Drawer），穿装前无脑先点会反手关掉抽屉误抓下方羁绊词条 | 增加 `satchel_open` 布尔状态；仅在 `satchel_open == false` 时单发 `tap(satchel)`（强制批尾 Barrier Op）展开并重观测；`satchel_open == false` 时硬拦截所有 `equip_item` 拖拽 | §2.2、§4.1 |
| **R-V2-02** | **P0** | 锻造器存在 5 选 1 布局（视频 `23:15`），选定区在卡面上半部 `y≈0.33–0.43`，而原默认 `y=0.52` 会反复误点「查看详情」按钮 | `AUGMENT_OR_ANVIL` 阶段放行带安全夹紧框的 `tap(x, y, purpose="choice")`，硬限定于中央模态框卡面上半区 `y ∈ [0.25, 0.46]`，彻底兼容 3/4/5 选 1 并零误触详情按钮 | §2.1、§4.1 |
| **R-V2-03** | **P0** | S19 默认青色棋盘空闲时完全无六角网格线（仅拖拽时亮起），且 3D 棋子头顶血条高出底座 `60–90 px` 易误抓后排 | `grid_overlay.py` 做无黑边等比缩放（`1920×1092 → 1280×728`）+ 四边 `0..1000` 刻度 + 叠加半透明校准 `4×7` 底座圆点与 `B0..B8` 备战席底座点；提示词明确“点底座圆点/下半身，严禁点头顶血条” | §4.2 |
| **R-V2-04** | **P0** | **源码冲突 P0-1**：整批 1 次 `observe` 与原单步 `gold_delta == -cost` 核验直接冲突；裸 `64×64` `roi_mae` 在 S19 频闪舞台上会重演假阳性 | 升级为 `BatchLedgerVerifier`：步间采集 12ms 局部 ROI（商店卡槽费用框色彩饱和度与边缘骤降检测抗光效）；批尾 1 次 VLM 对齐累计期望 `ΣΔgold`（排除跨回合发钱跳变 `after.round != before.round`）并逐条归因；彻底删除无条件兜底 `VERIFIED` | §4.3 |
| **R-V2-05** | **P0** | **源码冲突 P0-2**：`action_executor.py:270-272` 在派发前记时间戳，`610–760 ms` 长拖拽抬手后等待为 `0.0 s`，瞬时连击会被 60FPS Unity 吞输入；原 `ttl_s=2.5–3.0 s` 不够覆盖 5 步批次 | 新增 `_last_touch_up_at` 与可配 `min_post_release_gap_s`（默认 `0.0` 保 M0-B 单测零破坏，v2 实机注入 `0.13 s`）；`wait_ms` 用 `stop_signal.event.wait()` 实现且不占 `3次/1000ms` 触控配额；批次 TTL 改为 `min(8.0, max(2.5, t_rem - 1.0))` | §4.1 |
| **R-V2-06** | **P0** | **源码冲突 P0-3**：`action_executor.py:245-267` 批内第 2..N 步若不调 VLM 会命中旧快照 `stale_target` 被拦截 | 批内第 2..N 步改用基于 12ms 实时 IPC 帧的轻量 `LocalPreDispatchCheck`：校验停机/授权未失效 + 顶部 `hud_top` 未切战斗 & 中央 `modal_center` 未突发全屏弹窗，异常即排空剩余步骤重回 `observe` | §2.1 |
| **R-V2-07** | **P0** | **源码冲突 P0-4**：`observer.py:938` 每次请求新建/销毁 `httpx.AsyncClient`；双轨打同一 Magpie 网关易发生队头阻塞 | 全局复用持久 `httpx.AsyncClient` 连接池；Slow Strategist 仅允许在进入 `COMBAT` 的前 `5 s` 启动（硬超时 `14 s`），一旦离开 `COMBAT` 立刻 `task.cancel()` 让路前台快轨 | §2.3 |
| **R-V2-08** | **P1** | 买牌触发自动合星会清空/移动备战席槽位，若与 `drag(bench:i)` 混在同批必然抓空或抓错 | 形式化 3 条硬拆批边界：① 可同批连发；② 强制批尾 Barrier Ops；③ **买牌批与上阵/穿装批严格分离** | §2.2 |
| **R-V2-09** | **P1** | 后台慢思考轨自建异步 vs 接 Codex/Claude Code CLI vs 暴露 MCP 的选型收敛 | v2.0 坚定采用 `DirectMagpieStrategist`（~120 行 Python + `search_guide`）落地，保留 2 方法 `StrategistBackend` 抽象；Codex/Claude Code 适配与本地 MCP Server 留至 Step 3 首局跑通后作为 v2.1 扩展 | §3 |
| **R-V2-10** | **P1** | 法球压在棋子脚下直接点击会弹出英雄属性面板；选秀圆环移动导致旧坐标扑空 | 法球采用“越过法球 `30–40` 归一化单位空地”点击令小小英雄穿球而过；选秀采用内圈切线 `+35°` 提前量点击（先简后繁 YAGNI，Step 2/实战按效果决定是否加弧线拖拽） | §4.1 |
| **R-V2-11** | **P1** | `manual` 模式下若 Electron 卡死或被游戏遮挡，缺不干扰日常鼠键的兜底急停逃生舱 | 在 Brain 独立 Win32 消息泵线程通过 `RegisterHotKey` 注册全局逃生热键 **`Ctrl + Shift + F12`**（若被其他软件占用则自动回退 `Ctrl + Alt + Pause` 并告警），零干扰日常鼠标/打字，按下 `< 1 ms` 直达 `StopSignal` | §5 |
| **R-V2-12** | **P1** | 压回 ~200 tokens 时若删光商店/装备列表会破坏核验与消耗品拦截；且 M0-A 实测 DeepSeek 前缀缓存仅在 `prompt_tokens >= 1,024` 激活 | 保留紧凑字符串数组黄金子集（~180–230 tok，含 `satchel_open`、`shop`、展开态 `items`、弹窗态 `choices`）；将精简 S19 规则速查表固定放入整局零改动的静态 `messages[0]`（`1,100–1,300 tok` 跨过 1,024 缓存线）+ 全程 30 回合只增不删追加摘要（共 ~1,050 tok，零滑窗驱逐） | §2.1、§2.4 |

---

## 1. 背景摘要与已对齐核心原则

M0-A ～ M1 底座经实机验证全部达标（MuMu 12 IPC 抓帧 `11.8 ms`、`100% rc=0`、M0-C 急停 P50 `0.19 ms` 零残留、Python/Electron 双向 HMAC WS 与 `setContentProtection(true)` 全通），但 M4A 初版实机暴露了 6 大软件硬伤（5 分钟 47 次调用仅 9 次有效、拖拽 `0 / 13` 失败、假阳性 `VERIFIED` 占 30.8%、`UncertainTracker` 锁死 3/4 备战回合、FIFO 毁 KV 缓存、宿主机鼠标频繁误停）。同时，原视频拆解证实 OpenAI Skydive 同样跑在安卓模拟器（BlueStacks Air）上，其流畅与聪明源于 **“想得对（开局查攻略 + 长线记忆）+ 一波连发动作（~343 ms/步）+ 稳健拖拽物理”**。

结合 `/grill-me`（Q1–Q6）与外部交叉评审，v2 锁定以下 6 项顶层原则：
1. **双轨异步 + `1–6` 步批处理（`observe` + `act(plan)`）**，吸收 `Mars-CRM-Agent/OpenSkydive` 与 `Opensky v0.9.1` 精华；
2. **混合视觉定位**：无黑边等比 `1280×728` + `0..1000` 标尺 + 半透明 `4×7` 棋盘/`B0..B8` 底座圆点 + 高频按钮快捷动作；
3. **同模型低成本双档**：默认 `FAST_MODEL=auto/deepseek-v4.1-flash`（`reasoning_effort="none"`）+ `DEEP_MODEL=auto/deepseek-v4.1-flash`（`reasoning_effort="low"`），`.env` 随时可一键把 `DEEP_MODEL` 切旗舰（如 `xingchiapi/gpt-6.3-astra` / `auto/agnes-3.0-pro`）；
4. **后台静默查攻略**：战斗空窗与开局挂载只读 `search_guide(query)` + 防注入清洗，零切窗口；
5. **测试期显式按钮停机 + 无干扰逃生热键（ADR-007 升级）**：默认 `--takeover-mode manual`（Electron 红色停止钮 + `Ctrl+Shift+F12` 全局逃生热键 + 心跳看门狗），完整保留 `--takeover-mode strict`；
6. **Electron 实时思考胶囊 + 先 2 分钟手脚物理冒烟再开完整首局**。

---

## 2. 系统总体架构（双轨异步 + 批处理执行器）

```mermaid
flowchart TB
  subgraph STAGE["Electron 悬浮控制条 (apps/desktop-stage, setContentProtection=true)"]
    UI["单局授权钮 | 显式红色停止钮 | 单行实时思考&批处理胶囊 | 高危确认框"]
  end

  subgraph BRAIN["Python Brain (packages/brain)"]
    POOL["全局持久 httpx.AsyncClient 连接池"]
    HOTKEY["Win32 消息泵线程\nmanual: RegisterHotKey(Ctrl+Shift+F12)\nstrict: WM_INPUT 全局键鼠接管"]

    subgraph FAST["前台快执行轨 (Fast Actor · 备战/选秀/海克斯)"]
      GRID["grid_overlay.py\n1280x728 无黑边 + 0..1000 边尺 + 4x7/B0..B8 底座圆点"]
      OBS["紧凑观测+批规划 (~1.5s, ~180-230 tok)\n静态 1200-tok S19 System Prompt (首轮即吃 80%+ KV 缓存)"]
      SPLIT["3 条硬拆批校验器 (Barrier Ops / 买牌与上阵分离 / satchel_open 门控)"]
      EXEC["SingleConsumerActionExecutor\n>=340ms 起始 | >=130ms 抬手离屏间隙 | 12ms LocalPreDispatchCheck"]
      LEDGER["BatchLedgerVerifier\n步间商店槽饱和度/边缘检测 + 批尾 1 次 VLM 累计 ΣΔgold 归因"]
    end

    subgraph SLOW["后台慢思考轨 (Slow Strategist · 仅 COMBAT 前 5s 启动, 硬超时 14s)"]
      STRAT["StrategistBackend (v2.0: DirectMagpieStrategist)\n离开 COMBAT 立刻 task.cancel() 让路前台"]
      SEARCH["只读 search_guide(query) + CompGuideSanitizer"]
    end

    MEM["Append-Only MatchPlaybookMemory\n整局 30 回合只增不删 (~1050 tok), 零 FIFO 驱逐"]
  end

  MUMU["MuMu 12 (1920x1080 / 1092)\nMuMuIpcDriver 12ms 抓帧 + Unity 物理触控"]

  UI <-->|"ws://127.0.0.1:8765 (HMAC + 2.5s 心跳)"| BRAIN
  HOTKEY -->|"无锁 <1ms 直达 StopSignal"| EXEC
  MUMU --> GRID --> OBS
  OBS <--> POOL
  STRAT <--> POOL
  MEM -->|"只读稳定前缀"| OBS
  OBS --> SPLIT --> EXEC --> MUMU
  EXEC --> LEDGER --> MEM
  MEM -->|"COMBAT 前 5s 异步触发"| STRAT
  STRAT <--> SEARCH
  STRAT -->|"原子刷新 strategy_brief"| MEM
```

### 2.1 前台紧凑黄金 Schema（`~180–230` completion tokens，恢复 `~1.5 s` 响应）

解决 M4A 的 `981` token 输出膨胀，同时绝不丢失账本核验与消耗品安全拦截所需的关键信息（`R-V2-12`）：

```json
{
  "phase": "pvp_prep",
  "conf": 0.94,
  "round": "3-2",
  "t_rem": 24,
  "gold": 52,
  "hp": 84,
  "lvl": 6,
  "board_cnt": 6,
  "satchel_open": false,
  "shop_open": true,
  "sensitive": false,
  "shop": ["俄洛伊:1", "", "巴德:2", "璐璐:3", ""],
  "items": [],
  "choices": [],
  "pill": "3-2 稳50利息，先买巴德和璐璐",
  "note_delta": "",
  "steps": [
    {"op": "slot_tap", "target": "shop_2"},
    {"op": "slot_tap", "target": "shop_3"}
  ]
}
```

- **条件字段裁剪**：`combat` / `loading` / `queue_searching` 阶段下 `shop`、`items`、`choices`、`steps` 均返回空数组 `[]`（单帧输出 `< 80` tokens）；`items` 仅在 `satchel_open == true` 时输出（如 `["反曲之弓", "装备重铸器"]`，供本地确定性拦截消耗品与窃贼手套）；`choices` 仅在 `augment_or_anvil` / `encounter_or_portal` 时输出。
- **动作原语（`steps`，每批 `1–6` 步）**：
  1. `slot_tap`: `target ∈ {buy_xp, refresh_shop, shop_0..4, start_match, accept_queue, end_return_lobby, toggle_shop, satchel}` + `repeat: 1..6`（如 `buy_xp` `repeat: 4` 在 `~1.4 s` 内连点完成）。
  2. `tap`: `x, y ∈ [0, 1000]`，`hold_ms` 默认 `70`，`purpose ∈ {orb, choice, inspect, carousel, popup}`：
     - `purpose="choice"`（`AUGMENT_OR_ANVIL` / `ENCOUNTER_OR_PORTAL`）：硬夹紧至 **`x ∈ [80, 920], y ∈ [250, 460]`**（覆盖 3/4/5 选 1 卡面上半点击区，物理规避 `y≈500–530` 的「查看详情」按钮，`R-V2-02`）；
     - `purpose="orb"`：硬夹紧至 `x ∈ [160, 840], y ∈ [240, 720]`，且支持越球 `+30..40` 归一化单位偏移（`R-V2-10`）；
     - `purpose="inspect"`：硬夹紧至 `x ∈ [20, 880], y ∈ [180, 940]`（物理排除右上设置/投降/商城角）。
  3. `drag`: `x1, y1, x2, y2 ∈ [0, 1000]`，`pickup_hold_ms=130`，`duration_ms=380`，`drop_hover_ms=100`（`purpose="equip_item"` 默认 `250 ms` 兼容合成预览），`purpose ∈ {move_unit, equip_item, sell_unit}`。
  4. `wait_ms`: `ms ∈ [200, 2500]`（在执行器内走 `stop_signal.event.wait()` 可毫秒急停，**不占 `3次/1000ms` 触控配额**）。
- **批内第 2..N 步轻量预检 `LocalPreDispatchCheck`（`R-V2-06`）**：
  - 批内第 1 步沿用完整前置检查；第 2..N 步派发前不再依赖陈旧 VLM 快照 `matches_target()`，改为基于 **12 ms 实时 IPC 帧**执行纯本地检查：① `stop_signal` 与 `SingleMatchGrant` 未失效；② 批次 TTL 未过期；③ 顶部 `hud_top` 未发生切入战斗的剧烈突变且 `modal_center` 未突然弹出全屏海克斯/选秀模态框（一旦检测到强切立即排空当前批次剩余步骤，立刻重回 `observe`）。

### 2.2 形式化 3 条批处理拆批边界（`R-V2-01` & `R-V2-08`）

批处理翻译器 `BatchPlanner` 在入队前强制执行以下 3 条硬规则（超界步骤自动截断留待下一观测周期，零报错零盲拖）：
1. **允许同批连发**：`buy_xp (repeat 1..6)`、同屏不同卡槽的 `buy_shop_slot(i != j)`（金铲铲买卡后其余卡槽不顺移）、不依赖合星结果的独立棋盘站位微调、`tap(orb) + wait_ms(1600)` 连捡多球、或已展开抽屉（`satchel_open == true`）下对不同散件的穿装拖拽。
2. **强制批尾（Barrier Ops）**：`refresh_shop`、`tap(satchel)`（切换装备包开关）、`choice` 选牌、以及任何阶段切换按钮（`start_match` / `accept_queue` / `end_return_lobby` / `confirm_reconnect`）——执行完立即结束当前批次并触发 `observe`，其后附带的任何步骤自动丢弃。
3. **买牌批与上阵/穿装批分离 + `satchel_open` 门控**：
   - 只要本批包含任意 `buy_shop_slot`，自动截断后续所有 `move_unit` / `equip_item`（防止买第 3 张触发自动合星清空备战席槽位导致拖拽抓空/抓错）；
   - 只要当前观测 `satchel_open == false`，硬拦截所有 `equip_item`（要求模型先单发 `slot_tap("satchel")` 展开抽屉、下一帧确认 `satchel_open == true` 且读到合法非消耗品 `items` 后再发穿装批）。

### 2.3 后台慢思考轨防队头阻塞调度（`R-V2-07`）

- **全局持久连接池**：`BrainApp` / `MatchOrchestrator` 持有共享 `httpx.AsyncClient(limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))`，彻底消除每帧新建销毁 TLS/TCP 连接的开销。
- **严格战斗前窗准入 + 离开即取消**：
  - `SlowStrategist` 仅在进入 `COMBAT` 后的 **前 `5.0 s`** 内（或 1-2 开局首次进入局内时）允许异步触发，单次硬超时 **`14.0 s`**；
  - 一旦主循环观测到 `phase` 离开 `COMBAT`（切入 `PVE_PREP` / `PVP_PREP` / `AUGMENT_OR_ANVIL` / `CAROUSEL`），若后台慢思考协程仍在运行，**立即 `task.cancel()` 释放 Magpie 并发通道**，确保绝不队头阻塞前台快执行轨。

### 2.4 KV 前缀缓存保活（目标整局 `>= 75%–85%`，`R-V2-12`）

利用 M0-A 压测实证规律（Magpie 后端 DeepSeek 仅在 `prompt_tokens >= 1,024` 时激活前缀缓存，激活后命中率 `83.9%–88.4%`）：
- **`messages[0]`（整局零改动静态 System Prompt，长度控制在 `1,150–1,300` tokens）**：
  - 内置精简 S19「棱彩音乐盛典」规则速查表（8 散件合成表 + 消耗品/窃贼手套黑名单 + 4 套核心阵容与解锁机制要点 + `0..1000` 坐标系与动作批次协议），**首轮即跨过 `1,024` 阈值激活缓存**，同时解决 Flash 模型对新赛季配方的遗忘问题；
- **`messages[1..K]`（只增不删的回合冻结摘要块）**：
  - 每回合切换或后台慢思考更新 `strategy_brief` 时，向列表尾部追加 1 条约 `35` tokens 的纯文本冻结摘要（整局 30 回合总计仅 ~1,050 tokens，**全程不做 FIFO 滑窗删除**，彻底杜绝改写 `messages[1]` 导致的缓存雪崩！）；
- **`messages[-1]`（当前帧 `user` 消息）**：
  - 唯一携带当前 `1280×728` 标尺图 + 上一批 `BatchLedgerVerifier` 真实回执，历史轮次零图片残留。

---

## 3. 后台慢思考轨技术路线对比与可插拔设计（`R-V2-09`）

针对“后台慢思考轨是否接入 Claude Code / Codex CLI 或暴露本地 MCP Server”的三方案量化对比：

| 维度 | 方案 A：内置 `DirectMagpieStrategist`（**v2.0 默认落地**） | 方案 B：子进程挂载 `codex app-server` / `claude -p --resume`（v2.1 可插拔） | 方案 C：暴露本地 MCP `lingpaw_observe` + `lingpaw_act`（v2.1 可选出口） |
| :--- | :--- | :--- | :--- |
| **与 Q3 低成本同模型契合度** | **100% 匹配**：复用 `.env` 的 `DEEP_MODEL`（默认 `auto/deepseek-v4.1-flash` `reasoning_effort="low"`），随时可切 `gpt-6.3-astra` / `agnes-3.0-pro` | 需独立 CLI 鉴权与上万 tokens 软件工程提示词，成本约高 10× | 取决于外置 Agent 所选模型 |
| **耗时与战斗空窗适配** | `2–6 s`（稳塞入 25s 战斗窗，随时可 `cancel()`） | `8–25 s`（易与 14s 超时和备战期撞车） | 配合 `act(plan)` 批处理后每意图 1 次往返 |
| **查攻略与长线记忆** | 约 120 行异步回路 + 只读 `search_guide` + `CompGuideSanitizer` 防注入清洗（已覆盖视频 01:15 开局查攻略场景） | 原生自动压缩与多步检索（须强制禁用 shell/文件写工具） | 外部 Agent 原生全工具链，安全边界隔离在 MCP 层 |

**工程裁决**：定义极简 2 方法抽象协议 `StrategistBackend`（`async def analyze_combat(snapshot) -> StrategyBrief`、`async def close() -> None`）。**v2.0 坚定先交付 `DirectMagpieStrategist`（方案 A）跑通稳定吃鸡**；Step 3 达标后再按需零重构接入 `CliAgentStrategist`（方案 B）与本地 MCP 封装（方案 C）。

---

## 4. 手脚物理层、标尺定位与零假阳性批次核验

### 4.1 Unity 触控物理参数与执行器加固（`R-V2-01`、`R-V2-02`、`R-V2-05`、`R-V2-10`）

在 `packages/brain/lingpaw/safety/action_executor.py` 与 `models.py` 升级：
- **点击 `TAP`**：`hold_ms = 70`（跨越 4 帧 60Hz，告别 `15 ms` 亚帧丢输入）；
- **拖拽 `DRAG`**：支持显式三段物理参数——`pickup_hold_ms = 130`（起手按住让 Unity 3D 射线完成抓取）→ `18` 步平滑插值滑行 `duration_ms = 380` → `drop_hover_ms = 100`（`equip_item` 为 `250 ms` 兼容合成预览）→ `touch_up`（每步间隔均走 `stop_signal.event.wait()`，保持 `< 1 ms` 急停中断与 `finally` 幂等释放）；
- **抬手离屏间隙（`R-V2-05`）**：记录 `_last_touch_up_at`，新增可配构造参数 `min_post_release_gap_s: float = 0.0`（默认 `0.0` 保证 M0-B 既有 101 个单测零破坏；v2 实机注入 `0.13 s`，在 `_compute_rate_slot_wait` 中同时满足起始间隔 `>= 340 ms`、滚动窗 `<= 3次/1000ms` 且距上次 `touch_up >= 130 ms`）；
- **批次等待与 TTL**：`wait_ms` 原语走 `stop_signal.event.wait(timeout=ms/1000)`，**不计入触控限流配额**；批次 TTL 统一按 `batch_ttl_s = min(8.0, max(2.5, t_rem - 1.0))` 计算；
- **法球与选秀几何策略（`R-V2-10`）**：
  - `collect_orb`：提示词与坐标翻译器引导朝“越过法球 `30–40` 归一化单位的相邻空地”点击，避开法球脚下棋子碰撞盒（防误弹英雄面板），后接 `wait_ms(1600)`；
  - `carousel_move`：采用内圈切线 `+35°` 旋转提前量点击（先简后繁 YAGNI，Step 2/实战观察命中率后再决定是否增加弧线跟随）。

### 4.2 无黑边比例缩放 + `0..1000` 标尺与底座圆点叠加（`R-V2-03`）

新建 `packages/brain/lingpaw/perception/grid_overlay.py`（纯内存绘制在发送给 VLM 的 JPEG 副本上，不污染原始帧）：
- 严格等比缩放（`1920×1092 → 1280×728`，`1920×1080 → 1280×720`，**零黑边 Letterbox**），确保 `(nx/1000 * W, ny/1000 * H)` 线性零畸变；
- 四边绘制 `0, 100, ..., 1000` 清晰刻度与低透明度参考网格（alpha `0.16`）；
- 在备战期画面叠加已校准的 **4×7 棋盘六角底座半透明小圆点（标 `R0C0..R3C6` 轻角标或微点）与 `B0..B8` 备战席底座点**，彻底解决 S19 平滑青色地板无网格线与 3D 头顶血条视差误抓问题。

### 4.3 零假阳性 `BatchLedgerVerifier`（`R-V2-04`）

彻底重构 `packages/brain/lingpaw/agent/verifier.py`，**删除一切无条件 `return VerifyStatus.VERIFIED` 兜底分支**（未知动作默认 `UNCERTAIN`）：

| 校验层级 | 核验对象 | 确定性证据（抗 S19 舞台频闪光效） |
| :--- | :--- | :--- |
| **步间（12ms 本地 IPC，零 VLM）** | `buy_shop_slot(i)` 槽位清空 | 检测卡槽底部彩色费用框的 **HSV 饱和度均值与边缘密度骤降**（抗频闪光效极稳，不依赖裸像素 MAE） |
| **步间（12ms 本地 IPC，零 VLM）** | 阶段突变熔断（`LocalPreDispatchCheck`） | 监测顶部 `hud_top` 与中央 `modal_center` 强切特征，突变立即中止批次剩余步骤 |
| **批尾（1 次 VLM 账本对齐）** | 批次经济动作（`buy_xp` / `buy_shop_slot` / `refresh_shop` / `sell_unit`） | 当 `after.round == before.round` 时，核对 `after.gold - before.gold` 与整批期望累计 `ΣΔgold`（结合步间商店槽清空记录与等级/备战席增量逐条归因）；跨回合发钱跳变时不误判 `REJECTED` |
| **批尾（1 次 VLM 状态对比）** | `move_unit` / `equip_item` / `collect_orb` / `carousel_move` / `inspect_point` | 统一由批尾结构化观测对比真实状态变化（场上人口/站位变化、装备数减少、阶段切换、面板弹出），**禁止单用 64×64 裸 `roi_mae` 盖章 `VERIFIED`** |

同步修复 **`UncertainTracker`**：单次批次核验最多记 1 次 `UNCERTAIN`；仅阻止盲目重发**同一笔扣费动作（同 `op + target`）**，**绝不锁死整回合其他操作**；仅当连续 `3` 个不同批次全部 `UNCERTAIN` 时触发校准暂停。

---

## 5. 安全边界与分模式停机策略（待更新 ADR-007）

完整保留既有不可妥协底线：单消费者 `<= 3 次/1000 ms`（`>= 340 ms` 起始间隔 + `>= 130 ms` 抬手离屏间隙）、`IdempotentTouchGuard` 无条件幂等释放、支付/点券/商城外购/分解 `HARD_STOPPED`、未知持久弹窗 `PAUSED_UNKNOWN` 零自由点击、以及单局授权 `EndScreen -> Idle` 自动吊销。

新增 `--takeover-mode manual|strict`（将写入 `docs/adr/DECISIONS.md` 更新 **ADR-007**）：
- **`manual`（测试期默认）**：
  - 关闭宿主机全局鼠标位移（`>6px`）与普通按键拦截，允许用户在模拟器外正常办公、移动鼠标与聊天；
  - 保留 **4 重硬急停源**：① Electron 悬浮条红色 **「停止 STOP」** 按钮；② Python Brain 独立 Win32 消息泵线程 `RegisterHotKey` 全局逃生热键 **`Ctrl + Shift + F12`**（若被占用自动回退 **`Ctrl + Alt + Pause`** 并记录告警，`< 1 ms` 无锁直达 `StopSignal`，`R-V2-11`）；③ WS 断连 / `2.5 s` 心跳超时看门狗；④ 终端 `Ctrl+C` 与支付敏感界面 `HARD_STOPPED`。
- **`strict`**：完整启用 M0-B 验绿的 Win32 `WM_INPUT` 全局单次 `Esc` / 任意物理按键 / `>6px` 鼠标位移急停。

---

## 6. Electron 悬浮控制条升级（`apps/desktop-stage/`）

在已有 M1 极简 CommonJS 悬浮条（`setContentProtection(true)` + 沙箱 preload）上增量升级：
- `protocol/lingpaw-protocol.v1.json` 在 `state_update` 新增可选字段 `thought_pill: string | null`（<=80 字）与 `active_batch: string | null`（如 `"2/4 buy_xp"`），保持 `additionalProperties: false` 与向后兼容；
- 悬浮条 UI 扩为紧凑双行暗色胶囊条（`640×104`）：上行显示连接状态、阶段徽章、当前停机模式徽章（`MANUAL [Ctrl+Shift+F12]` / `STRICT`）、**「授权一局」**按钮、醒目红色 **「停止 STOP」** 按钮；下行单行实时滚动展示 `thought_pill` 与 `active_batch`。

---

## 7. 分阶段实施路线图、文件清单与量化退出门禁

| 阶段 | 核心交付与改造范围 | 量化退出门禁 |
| :--- | :--- | :--- |
| **Step 0 · 定稿与基线切换** | 用户确认本 `v2.0` 计划 → 更新 `DECISIONS.md`（ADR-007 分模式停机 + ADR-009 双轨批处理 Agent）与 `STATUS.md` → 从干净 `dev`（`4db4341`）拉出新分支 **`feat/v2-dual-track-batch-agent`** | `git status` 干净，ADR 与蓝图口径 100% 一致 |
| **Step 1 · v2 离线实现与门禁** | • `packages/brain/lingpaw/safety/`: `models.py` / `action_executor.py`（三段拖拽物理、`70ms` 点击、`min_post_release_gap_s`、`wait_ms`、`LocalPreDispatchCheck`）、`native_input_guard.py`（`RegisterHotKey` `Ctrl+Shift+F12` 逃生热键 + `manual/strict` 模式）<br>• `packages/brain/lingpaw/perception/`: `grid_overlay.py`（`1280×728` 无黑边标尺 + `4×7`/`B0..B8` 底座圆点）、`models.py`、`observer.py`（~200-tok 黄金子集、`1,200-tok` 静态 S19 System Prompt、只增不删 `MatchPlaybookMemory`、持久 `httpx.AsyncClient` 连接池）<br>• `packages/brain/lingpaw/agent/`: `batch_runner.py`（3 条硬拆批边界 + `satchel_open` 门控）、`verifier.py`（零假阳性 `BatchLedgerVerifier` + 单动作 `UncertainTracker`）、`strategist.py` & `guide_search.py`（`StrategistBackend` + `DirectMagpieStrategist` + `COMBAT` 前 5s 准入/离战 `cancel()`）、`match_loop.py`<br>• `protocol/lingpaw-protocol.v1.json` + `apps/desktop-stage/`: 实时思考胶囊 + `manual` 停机按钮联调 | `packages/brain`: `uv run pytest -q`（连续 2 次 100% 通过，覆盖全部 R-V2-01~12 回归单测）、`uv run ruff check .` 0 错、`uv run mypy lingpaw` 0 错；`apps/desktop-stage`: `pnpm test` 100% 通过 |
| **Step 2 · 2 分钟上机手脚物理冒烟** | `lingpaw/drivers/m4_mechanics_smoke.py`（挂载完整安全执行器与 `manual` 按钮/热键停机），在真实对局前 2 分钟逐项实证 5 项基本功：<br>1. `buy_xp` `repeat=4` 批处理连发（`< 2.0 s`，4/4 真实账本核验）；<br>2. 拖拽备战席棋子上阵（校验 `130/380/100 ms` 物理抓取与底座圆点落格）；<br>3. `satchel_open` 检测 → 单发展开装备包 → 重观测 → 悬停 `250 ms` 穿装；<br>4. 越球 `+35` 偏移点击捡法球 + `1600 ms` 行走拾取；<br>5. 3/4/5 选 1 弹窗卡面上半区点击零误触「查看详情」。 | 5 项物理动作**肉眼画面 + 账本核验 100% 生效**，假 `VERIFIED = 0`，固化实测拖拽时序参数并输出 `m4a-mechanics-smoke-report.md` |
| **Step 3 · M4A 正式首局端到端闭环** | 启动 Brain WS + Electron 悬浮控制条，用户点击「授权一局」，全程无人干预打完一整把 S19「棱彩音乐盛典 · 标准匹配」至 `EndScreen` 返回大厅并自动吊销授权归回 `Idle` | 1/1 完赛自动归回 `Idle`；假 `VERIFIED = 0`；残留触点 `= 0`；真实有效动作率 `>= 80%`；KV 前缀缓存命中率 `>= 65%`；披露真实单局网关账单并归档 `m4a-v2-first-match-report.md` 后合入 `dev` |
