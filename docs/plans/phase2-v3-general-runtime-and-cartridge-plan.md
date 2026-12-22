# LingPaw（灵爪）v3.1 完整实施与架构收敛方案（外部复核闭环修订版）

> **文档状态**：`v3.1-revised · 外部复核闭环版（待终审确认启动 Wave 0.5 探针）`（2026-12-22）
> **替代草稿**：吸收 [`docs/memory/handoffs/2026-12-22-v3-plan-review.md`](../memory/handoffs/2026-12-22-v3-plan-review.md) 全部 5 项 P0 阻塞项、5 项重要工程问题与 5 项开放问题建议，并落实项目 Owner 对北极星转向的正式拍板。
> **关联基线文档**：[`docs/specs/VISION_AND_PRD.md`](../specs/VISION_AND_PRD.md)、[`docs/adr/DECISIONS.md`](../adr/DECISIONS.md)（`ADR-001 ~ ADR-010`）、[`docs/plans/phase1-v2-dual-track-agent-plan.md`](phase1-v2-dual-track-agent-plan.md)、[`docs/research/reports/m0a-probe-report.md`](../research/reports/m0a-probe-report.md)。

---

## 0. 外部复核闭环追踪表（v3.0 Draft → v3.1-revised / R-V3-01 ~ R-V3-15）

| 编号 | 级别 | 外部审查指出的问题 / 实测漏洞 | v3.1-revised 锁定修正方案 | 对应章节 |
| :--- | :---: | :--- | :--- | :--- |
| **R-V3-01** | **P0** | 产品北极星切换未正式决策：不能以“暂无实机条件”顺手把《金铲铲》宣告封板并偷偷改变 `ADR-002` 目标 | 项目 Owner 于 2026-12-22 **正式拍板修订 `ADR-002` 并起草 `ADR-010`**：LingPaw 主航道明确回归「通用桌面具身伙伴」，`jcc_s19` 正式降级为可插拔游戏卡带（仅声明 Step 1.6 离线静态验绿入 `dev`，绝不虚称 M4A 实机通过，待具备真机条件再补跑 Step 2/3） | §1、§7 |
| **R-V3-02** | **P0** | `manual` 默认模式与物理指针回退冲突；允许 `source="voice"` 单独放行高危动作存在伪造/注入风险 | ① 后台无焦点 UIA 可走 `manual`，但**任何物理指针/键盘注入必须自动获取短期 `PhysicalInputLease`**（期间动态启用 `strict` 鼠标 `>6px`/物理键接管，人一动鼠标即停机让权）；② **彻底禁止语音单独放行高危确认**：`confirm_decision.source` 仅限 `"ui_click" \| "physical_key"`，配一次性 `confirm_id` + `expires_at_mono` + 原子消费锁 | §2、§4.2、§4.3 |
| **R-V3-03** | **P0** | Python 同进程 MTA 线程无法通过 `asyncio.wait_for(0.25)` 硬取消卡死的 COM `FindAll` | 改为**独立轻量 UIA 辅助子进程（`lingpaw-uia-worker`）**（MTA COM + Win32 Job Object），`250ms` 软超时即返回降级并写 `30s` 缓存；单次超 `600ms` 或连续 2 次超时由宿主 `TerminateProcess` 强杀并拉起新进程 | §4.3 |
| **R-V3-04** | **P0** | 微软 `InvokePattern.Invoke()` 本身异步返回，180ms 无变化即自动补物理点击会导致发送/删除/提交重复副作用 | 显式划分 `effect_class = "idempotent_nav" \| "side_effect_mutating"`：**仅 `idempotent_nav`（聚焦/切标签/展开/计算器按键）允许最多 1 次带 `PhysicalInputLease` 的指针回退**；`side_effect_mutating` 写后无确定变化一律转 `VerifyStatus.UNCERTAIN` 交人工，**严禁自动重试或补点**；等待窗改按控件类型可配 | §4.3 |
| **R-V3-05** | **P0** | `qwen-audio-3.1-live` 官方为工作空间专属 WSS + JSON 事件 + **下行 24kHz PCM16**，并非双向 16kHz 裸 PCM 直通 | 语音适配器按百炼官方文档重构：支持 `DASHSCOPE_WORKSPACE_ID` + `session.update` + `session.input_audio.append` / `session.output_audio.delta` + 双向采样率适配（`/v2/audio` 二进制帧头显式携带 `sample_rate_hz`）；**前置 Wave 0.5 `qwen_live_probe` 实测通过后再合入编排层** | §3.1、§4.5、§5 |
| **R-V3-06** | **P1** | 纯 Python AST Tree-Walk 仍需补齐解析前置上限、工具返回值消毒、阻塞工具取消、fuel 单位与重试/致命错误分离 | ① `ast.parse` 前后强制校验 `<=8KB`、`<=300` 节点、深度 `<=8`；② `ctx.*` 返回值严格深拷贝消毒为有界 JSON 原语；③ PTC 跑独立线程且阻塞工具走可取消队列/可强杀子进程；④ `1 fuel = 1 语句步或工具调用`（初值 `120` 经 Wave 0.5 影子模式校准）+ 新增 `ctx.wait_until_control`/`wait_until_change`；⑤ 分离 `ToolResult(ok=False)` / `FatalPolicyError` / 不可捕获 `StopAbortedError` | §4.1 |
| **R-V3-07** | **P1** | `HotFrameRing` 容量 3 与 `12–15ms` 抓帧覆盖 `<=120ms` 数学矛盾，且持续抓帧违背 PRD L0 零截屏 | 严格按 `L0–L3` 分级采集：`L0` **0 FPS 休眠**、`L1/L2` `2–5 FPS`、`L3` `10–15 FPS` 脏区监听；`HotFrameRing(cap=3)` 存**最近 3 个稳定变化快照**（非 67 FPS 原始帧），带 `captured_at_mono`（超 `150ms` 现抓）与窗口矩形失效检测 | §4.1 |
| **R-V3-08** | **P1** | KV 缓存 `84%–88%` 和“0% 重建”取决于服务端实现，不应写成架构保证 | 保留 `messages[0]` 静态固化（`1,250–1,450` tok）与只增不删收据，但明确降级为**可观测 SLO（目标 `>= 75%`）**，接入 `cached_tokens / prompt_tokens` 监控与不达标时 Prompt 精简降级路径 | §4.1 |
| **R-V3-09** | **P1** | ACP 协议版本协商、CLI 兜底审批能力边界、Windows 子进程树清理与非 OS 沙箱声明不精确 | 固定 ACP `initialize` 协议版本与能力协商；诚实区分：**仅 ACP 适配器支持 `session/request_permission` 逐动作审批，CLI `stream-json` 兜底仅限只读/预授权分析任务**（显式禁传任何绕过审批/沙箱参数）；强制挂载 **Win32 Job Object（`KILL_ON_JOB_CLOSE`）**清理子进程树；不可逆权限审批超时默认 **auto-deny 暂停**；明确 `workspace_scoped` 仅为应用层校验而非 OS 沙箱 | §4.4 |
| **R-V3-10** | **P1** | `PrintWindow` vs 屏幕裁剪自遮挡、`setContentProtection(true)` 表现、多屏异构 DPI 与窗口移动坐标漂移未闭环 | 双端强制启用 **Per-Monitor DPI Awareness V2**；所有归一化坐标 `0..1000` 锁定目标窗口 **`ClientRect` 物理像素**，Electron 覆盖层按实时 `GetWindowRect` 映射到虚拟桌面；窗口移动/缩放立即令热帧 Epoch 失效；遮挡检测未通过则暂停不盲点；Wave 0.5 `uia_probe` 实机分路径验证 `PrintWindow` 与 GPU 黑屏裁剪回退 | §4.3、§5 |
| **R-V3-11** | **P1** | 默认 `pytest` 受宿主机真实鼠标移动干扰（独立目录重跑 `168 passed, 5 failed`），不具备完全可重复性 | **已落地修复**：新增 `packages/brain/tests/conftest.py` 在默认离线单测隔离真实 OS `WM_INPUT` 与真实光标漂移（生产代码零削弱），保留 `@pytest.mark.win32_live_input` 与 `LINGPAW_LIVE_WIN32_INPUT=1` 供显式硬件验证；默认 `uv run pytest -q` 连续双跑 100% Hermetic 全绿 | §1.2、§6.1 |
| **R-V3-12** | **P1** | `SpeculativePreDigestSlot` 语音半途抢跑过设计；不套壳 `qwen-audio-agent` Node 22+ 进程；MIT 防火墙合规 | 延续已锁定的三项裁决：语音半途抢跑 `Deferred` 至 v3.2；Python Brain 原生 `websockets` 直连（无 Node 22+ 外部 Gateway）；外部依赖走 `uv` 声明不 vendor、严禁权重入库并生成 `NOTICE` | §2、§4.5 |

---

## 1. 背景、北极星正式调整与基线状态

### 1.1 北极星正式变更（Owner 已于 2026-12-22 明确拍板）
Phase 1 后半段在 `packages/brain/lingpaw/{perception,agent}/` 沉淀了约 40% 的《金铲铲之战》S19 单赛季耦合代码。经 2026-12-22 外部复核指出“产品目标切换必须显式决策”后，项目 Owner 明确确认：**LingPaw 的本质不是针对某一款游戏做脚本，而是回归 [`VISION_AND_PRD.md`](../specs/VISION_AND_PRD.md) 的通用桌面具身 AI 伙伴**。

据此正式调整路线口径（同步记录于 `ADR-002` 修订说明与 `ADR-010` 草案）：
- **主航道**：Windows 通用桌面具身运行时（`core/` + `windows_desktop` + `acp_coding` + 全双工语音与 OpenPet/L2 双窗舞台）。
- **`jcc_s19` 定位**：从主航道退居为首个高动态 GUI 可插拔游戏卡带（`lingpaw/cartridges/jcc_s19/`）。如实记录其状态为 **“v2 Step 1.6 已通过全部离线静态校验与 Hermetic 回归单测并合入 `dev`；M4A Step 2/3 真机跑局暂缓，待具备模拟器实机环境时随时可复跑验证”**，绝不虚称 M4A 实机已验收通过。

### 1.2 Step 1.6 与测试隔离收口基线（已合入 `dev`）
- Step 1.6 8 文件（P0 爆英雄法球核验、P1 开包门禁/去双重法球偏移/4 选 1 避中缝/零扣费防假阳性/混合批次残差归因/纯坐标穿装吸附槽中心、P2 可中断买牌采帧延迟）已完成静态审查与测试收口；
- 新增 [`packages/brain/tests/conftest.py`](../../packages/brain/tests/conftest.py) 解决历史 M0-B `WM_INPUT` 单测受宿主机鼠标移动干扰的问题，使默认 `uv run pytest -q` 在人机交互桌面上亦可 100% 稳定复现（`173 passed × 2`、`ruff` 0 错、`mypy --strict` 38 文件 0 错、Electron `pnpm test` 13 passed）。

---

## 2. 总体架构拓扑与安全边界总览

### 2.1 四层解耦架构与音控物理双通道

```mermaid
flowchart TB
  subgraph FRONT["1. 前台具身交互层 (apps/desktop-stage · Per-Monitor DPI V2 双窗)"]
    PET["pet-stage 窗口 (setContentProtection=true)\nOpenPet Tier 1 (11-GIF/16向视线) | L0-L3 切换 | 思考胶囊 | 红色 STOP | 高危确认卡(仅 UI/物理键)"]
    L2["overlay-l2 窗口 (setContentProtection=true)\n全屏透明点击穿透 Canvas (<15ms ClientRect->虚拟桌面映射)"]
    AEC["WebRTC 音频管线 (AEC/NS/AGC)\n上行 16kHz PCM16 / 下行 24kHz PCM16 即时打断播放"]
  end

  subgraph SERVER["Brain Loopback 双通道服务 (127.0.0.1:8765)"]
    WS_CTL["/v2/control (JSON Schema v2 + 双向 HMAC + 2.5s 心跳)"]
    WS_AUD["/v2/audio (独立 HMAC 二进制帧，帧头含 sample_rate_hz，零阻塞控制面)"]
  end

  subgraph ORCH["2. 中枢双工编排层 (lingpaw/core/orchestrator & core/voice)"]
    VOICE["VoiceFrontendAdapter\nQwenAudioLiveAdapter (Workspace WSS + JSON 事件 + 24kHz 下行适配)"]
    FSM["DualDecoupledOrchestrator\n语音打断 != 任务取消 | 执行完成 != 立即播报 (400ms 合并 + 600ms 静音)"]
    ROUTER["ThreeWayMixedRouter\nPath A 窄工具 | Path B Tree-Walk PTC | Path C ACP 委派"]
    BUS["UnifiedEnvEventBus (SILENT / QUEUED_BUBBLE / URGENT_OVERLAY / HARD_PAUSE)"]
    LEDGER["PrefixLockedLedger\nmessages[0] 静态固化 + Append-Only 收据 + 驻尾瞬态帧 (缓存 SLO >=75%)"]
  end

  subgraph KERNEL["3. 视觉环与受限 PTC 内核 (lingpaw/core/vision_cache & ptc & safety)"]
    RING["L0-L3 分级抓帧 + HotFrameRing (cap=3 稳定变化快照 + ClientRect Epoch)"]
    UIA_P["独立 UIA 辅助子进程 (MTA COM + Win32 Job Object)\n250ms 软超时降级 / 600ms 硬强杀重启"]
    PTC["RestrictedPTCRunner (独立线程 · 零 exec/eval · AST 预检 + JSON 原语返回值消毒)"]
    PROXY["HostToolProxy (六项安全护栏穿透 + PhysicalInputLease + UI 专属高危确认)"]
    EXEC["SingleConsumerActionExecutor (<=3次/1000ms, >=340ms, min_post_release_gap_s)"]
    HOTKEY["Win32 原生消息泵 (manual: Ctrl+Shift+F12 | strict/物理指针租约: WM_INPUT)"]
  end

  subgraph CARTS["4. 可插拔环境卡带层 (lingpaw/cartridges)"]
    C_WIN["windows_desktop (主航道: UIA 优先 + 仅 idempotent_nav 单次指针回退)"]
    C_ACP["acp_coding (后台生产力: 版本协商 ACP + Job Object + 只读 CLI 兜底)"]
    C_JCC["jcc_s19 (可插拔游戏卡带: MuMu IPC + S19 标尺 + BatchLedgerVerifier)"]
  end

  PET <--> WS_CTL
  L2 <-- WS_CTL
  AEC <--> WS_AUD
  WS_CTL <--> FSM
  WS_AUD <--> VOICE
  VOICE <--> FSM
  HOTKEY -->|"<1ms 无锁直达 StopSignal"| EXEC
  HOTKEY -->|"硬停机通知"| PROXY

  BUS --> FSM
  FSM --> ROUTER
  LEDGER <-->|"持久 httpx 连接池"| ROUTER
  ROUTER -->|"Path B (支持 shadow_mode)"| PTC
  ROUTER -->|"Path C"| C_ACP

  RING --> LEDGER
  RING --> BUS
  UIA_P <-->|"stdio JSONL"| RING
  PTC --> PROXY --> EXEC
  PROXY -->|"高危挂起确认 (仅 UI/物理键放行)"| WS_CTL
  EXEC --> C_WIN
  EXEC --> C_JCC
  C_WIN --> RING
  C_JCC --> RING
  C_ACP --> BUS
```

### 2.2 不可妥协的安全与授权铁律（v3.1 升级版）

1. **物理指针租约（`PhysicalInputLease`，闭环 `R-V3-02`）**：
   - 后台无焦点 UIA 操作（不移动宿主机物理鼠标）允许在 `manual` 模式下流畅运行；
   - **只要触发任何物理指针/键盘注入**（`pointer_click`、`pointer_drag`、`pointer_scroll`、合成按键），`HostToolProxy` 必须在派发前自动向 `NativeInputGuard` 申请短期 **`PhysicalInputLease`**，在动作执行期间及结束后 `300ms` 尾窗内临时启用 `strict` 物理鼠标（`> 6px`）与物理键盘接管——用户一旦动鼠标或敲键，`< 1ms` 触发 `StopSignal` 立即让权。
2. **高危确认严禁语音单独放行（闭环 `R-V3-02`）**：
   - `confirm_decision.source` 协议枚举严格限定为 **`"ui_click" | "physical_key"`**（彻底移除 `"voice"`）；
   - 每次 `confirm_request` 生成一次性 UUID `confirm_id` 与单调时钟过期点 `expires_at_mono`（默认 `30s`），由原子锁保证最多消费一次，超时后任何迟到批准一律丢弃并返回 `expired`。
3. **非幂等操作零自动重试（闭环 `R-V3-04`）**：
   - 所有写入工具显式标注 `effect_class: Literal["idempotent_nav", "side_effect_mutating"]`；
   - 仅 `idempotent_nav` 允许在校验无变化后自动回退 **1 次** 物理指针点击（且必须持有 `PhysicalInputLease`）；`side_effect_mutating` 一旦状态不明即返回 `VerifyStatus.UNCERTAIN` 交由人工处理。
4. **单消费者限流与卡带独立授权**：
   - 全部写操作 100% 穿透 `SingleConsumerActionExecutor`（`<= 3 次/1000ms`、`>= 340ms`、`min_post_release_gap_s`）；
   - `jcc_s19` 严格保留 `SingleMatchGrant`（`EndScreen -> Idle` 单局自动吊销）；`windows_desktop` 采用 `TaskScopeGrant(kind="window_allowlist")`；`acp_coding` 采用 `TaskScopeGrant(kind="workspace_scoped")`（明确声明仅作应用层路径约束，非 OS 沙箱）。

---

## 3. 执行路线图：前置实测探针 → 窄竖切 → Agent Team 并行波次

> **核心策略**：不拼“拍脑袋大水漫灌”，而是复刻 M0-A 成功经验——先用极短时间跑完 **Wave 0.5 三个轻量实测探针**把外部协议与 Windows 底层事实锁死，再放开 AI Agent Team 按冻结契约全速并行交付，做到既快又零返工。

```mermaid
flowchart LR
  W0["Wave 0 (已完成)\nStep 1.6 + Hermetic 单测合入 dev\n+ v3.1 方案与 ADR-010 落盘复核"]
  W05A["Wave 0.5A 探针\nuia_probe\n独立子进程/PrintWindow/DPI/遮挡实测"]
  W05B["Wave 0.5B 探针\nqwen_live_probe\nWorkspace WSS/JSON 事件/24kHz 实测"]
  W05C["Wave 0.5C 探针\nptc_shadow_eval\nTree-Walk 影子模式校准 fuel 与语法率"]

  W1A["Wave 1A (核心与协议)\ncore/safety + core/runtime\n+ protocol v2 + PhysicalInputLease"]
  W1B["Wave 1B (视觉与沙盒)\ncore/vision_cache + core/ptc\n+ PrefixLockedLedger"]
  W1C["Wave 1C (卡带协议与 JCC 迁出)\ncartridges/base.py + cartridges/jcc_s19/\n(1 周期兼容垫片 + core 零 JCC 门禁)"]

  W2A["Wave 2A (并行 · 窄竖切先行)\ncartridges/windows_desktop/\nUIA 子进程 + 分级回退 + 高危确认"]
  W2B["Wave 2B (并行)\ncartridges/acp_coding/\n单主 ACP 适配器 + Job Object + native 审批"]
  W2C["Wave 2C (并行 · 依赖 0.5B 结论)\ncore/orchestrator/ + core/voice/\n双解耦状态机 + QwenAudioLiveAdapter"]

  W3A["Wave 3A (并行)\napps/desktop-stage/ v2\nOpenPet + L2 DPI 涂鸦 + 确认卡 + WebRTC"]
  W3B["Wave 3B (并行)\nBrain /v2/control + /v2/audio 集成\n+ 全量 E2E + Windows 桌面实测 + 清理垫片"]

  W0 --> W05A & W05B & W05C
  W05A & W05C --> W1A & W1B & W1C
  W1A & W1B & W1C --> W2A & W2B
  W05B & W1A & W1B --> W2C
  W2A & W2B & W2C --> W3A & W3B
```

---

## 4. 核心模块详细技术规范

### 4.1 `core/ptc/`、`core/vision_cache/` 与 `core/orchestrator/ledger.py`（Wave 1B）

#### 4.1.1 纯 Python AST Tree-Walk 沙盒（`RestrictedPTCRunner`，闭环 `R-V3-06`）
彻底禁止 `exec()` / `eval()` / `compile()`，执行链路分三阶段：
1. **解析前/后静态预检（`PTCStaticValidator`）**：
   - 源码大小 `<= 8,192 bytes`；
   - `ast.parse(source, mode="exec")` 后先单遍统计：AST 总节点数 `<= 300`、最大嵌套深度 `<= 8`、任何常量字符串/字节/列表/字典字面量长度 `<= 4,096`；
   - 白名单语句仅允许 `Module`、`Assign`（单变量或单层元组解包）、`AugAssign`、`If`、`For`（迭代对象仅限 `range(N)` 且运行时 `N <= 16`，或长度 `<= 16` 的 list/tuple）、`Break`、`Continue`、`Expr`；
   - 明确禁止 `Import/ImportFrom`、`FunctionDef/AsyncFunctionDef`、`ClassDef`、`Try/TryStar`、`With/AsyncWith`、`While`、`Raise`、`Delete`、`Global/Nonlocal`、`Lambda`、全部推导式、`Await/Yield`、`**` 幂运算、`<<` 左移、任何 `_` 开头标识符或属性访问；
   - `JoinedStr`/`FormattedValue` 仅允许裸变量 `ast.Name` 或 `ast.Constant` 且禁止 `format_spec` 含属性/下标引用。
2. **宿主工具返回值消毒器（`sanitize_tool_return`）**：
   - 所有 `ctx.*` 方法返回给脚本的值必须经递归深拷贝校验：仅放行 `None | bool | int(|x| <= 10^9) | float(isfinite) | str(<=4096) | list/tuple(<=256) | dict(<=128, str keys)`；
   - 任何宿主对象、函数、句柄、异常对象在边界直接拒绝并转 `FatalPolicyError`。
3. **三层异常模型、精确 Fuel 与独立工作线程**：
   - **三类结果**：
     - `ToolResult(ok: bool, data: Any = None, code: str = "", message: str = "", candidates: tuple[str, ...] = ())`：可恢复业务结果（例如目标控件暂未出现），脚本可通过 `if not r["ok"]:` 分支或配合宿主原语 `ctx.wait_until_control(...)` / `ctx.wait_until_change(...)` 自愈；
     - `FatalPolicyError`：越界、授权失效、高危确认被拒/超时、工具返回值违例 -> 立即中止脚本并生成 `<= 80 tok` 结构化收据；
     - `StopAbortedError(BaseException)`：急停触发 -> 不可捕获，毫秒级终止并释放全部租约与触点。
   - **Fuel 计费单位**：`1 fuel = 1 条已执行语句（_eval_stmt）或 1 次 ctx.* 工具调用`（初始预算 `max_statement_steps = 120`，待 Wave 0.5C `ptc_shadow_eval` 实测校准）；同时保留写调用上限 `<= 12`、只读探测上限 `<= 24`、总墙钟上限 `<= 8.0s`。
   - **阻塞工具可取消**：PTC 解释器运行在独立工作线程 `lingpaw-ptc-worker`；每次写动作走可被 `stop_signal` 中断的 `SingleConsumerActionExecutor`，每次 UIA 采样走可强杀的 `lingpaw-uia-worker` 子进程，防止单个阻塞调用绕过 `8.0s` 墙钟与 `< 50ms` 急停。
   - **影子模式（`shadow_mode: bool = False`）**：Wave 0.5C 与桌面新卡带初期开启 `shadow_mode=True`——完整执行静态预检与规划模拟，记录语法通过率、真实 fuel 分布与拟执行动作清单，零真实副作用。

#### 4.1.2 分级抓帧与 `HotFrameRing`（闭环 `R-V3-07`）
- **严格按 L0–L3 分级采集**：
  - `L0`（静默萌宠）：抓帧线程完全休眠（**`0 FPS`**，零截屏、零录音，满足 PRD CPU `< 1%`）；
  - `L1/L2`（观战嘴替 / 战术涂鸦）：低频事件门控（`2–5 FPS`，`200–500ms`）；
  - `L3`（授权托管）：`windows_desktop` 以 `10–15 FPS` 监测绑定窗口脏区，`jcc_s19` 按 MuMu IPC 按需/事件触发。
- **`HotFrameRing(capacity=3)` 精确语义**：
  - 仅保存最近 **3 个已通过 `80ms` 稳定去抖的变化快照**（而非高频原始帧），每条记录包含 `frame_epoch_id`、`captured_at_mono`、`window_hwnd`、`client_rect_phys`、`perceptual_hash`、`jpeg_b64`、`uia_snapshot`；
  - 消费方读取时校验：① `now - captured_at_mono <= max_freshness_ms`（默认 `150ms`）；② 目标窗口当前 `GetClientRect` / `ClientToScreen` 未移动或缩放。任一失效即现抓一帧刷新 Epoch。

#### 4.1.3 `PrefixLockedLedger` 与 KV 缓存 SLO（闭环 `R-V3-08`）
- `messages[0]`：固定通用 PTC 协议 + 3 张卡带精简工具签名（`1,250–1,450` tokens），会话期内不改写；切卡带仅向尾部追加 `[CartridgeSwitched: ...]`；
- `messages[1..N-1]`：Append-Only 纯文本结构化收据（零历史 `image_url`，超过 `12,000` tok 时空闲期整块 Checkpoint Compaction）；
- `messages[N]`：瞬态当前热帧图片 + 当前窗口控件摘要，调用完成后立即丢弃图片；
- **可观测 SLO（非协议保证）**：每轮落盘 `cached_tokens / prompt_tokens`；若连续 5 轮命中率 `< 40%`（例如服务端关闭缓存或网关策略变更），自动切换精简静态头部（`~450` tok）以控制成本。

---

### 4.2 协议 v2 与授权模型（Wave 1A，闭环 `R-V3-02` & `R-V3-10`）

- 保留 [`protocol/lingpaw-protocol.v1.json`](../../protocol/lingpaw-protocol.v1.json) 不动；新建 `protocol/lingpaw-protocol.v2.json`（Draft 2020-12，`version: "2.0"`，`additionalProperties: false`）：
  - **`/v2/control`**：双向 HMAC-SHA256 握手（`hello_ack` 下发短期 `audio_session_token`）、`2.5s` 心跳看门狗、`emergency_stop`、`resume_from_pause`、`set_embodiment_level`、`switch_cartridge`、`grant_task_scope` / `grant_single_match`、`confirm_request`（含 `confirm_id`, `expires_at_mono_ms`, `action_summary`, `risk_reason`, `roi_norm_box`）、`confirm_decision`（**`source` 仅允许 `"ui_click" | "physical_key"`**）、`overlay_draw` / `overlay_clear`、`task_progress`、`voice_control` / `voice_state`、`user_text_command`、`state_update`、`safety_alert`、`action_event`、`error`。
  - **`/v2/audio`**：首帧 `audio_hello` 校验 `audio_session_token` + HMAC；后续走紧凑二进制帧 `[1B type | 4B uint32 seq | 4B uint32 sample_rate_hz | 2B uint16 channels | payload]`：
    - `0x01 UPLINK_PCM`（默认 `16000Hz / 1ch / pcm_s16le`）
    - `0x02 DOWNLINK_PCM`（支持 **`24000Hz` / 1ch / pcm_s16le**，与百炼 `qwen-audio-live` 下行原声对齐，免多余二次重采样）
    - `0x03 FLUSH_PLAYBACK`（毫秒清空 Electron 播放缓冲实现打断）

---

### 4.3 `cartridges/windows_desktop/`（Wave 2A，闭环 `R-V3-02`、`R-V3-03`、`R-V3-04`、`R-V3-10`）

1. **独立可强杀 UIA 子进程（`uia_subprocess.py`）**：
   - 通过 `subprocess.Popen` 拉起 `python -m lingpaw.cartridges.windows_desktop.uia_worker_proc`，并立即通过 `AssignProcessToJobObject` 绑定带 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 Win32 Job Object；
   - 子进程内仅跑单线程 MTA COM（`CoInitializeEx(None, 0)`），查询强约束 `max_depth <= 4`、交互型 `ControlView` 上限 `40` 个；
   - 宿主读取响应采用双阈值：**`250ms` 软超时**（立即向调用方返回 `degraded_visual_only=True` 并对 `HWND` 缓存 `30s` 视觉降级）；若子进程在 **`600ms` 硬超时** 内仍未返回或连续 2 次超时，宿主立即 `TerminateProcess` 强杀并重建干净子进程。
2. **Per-Monitor DPI V2、遮挡检测与抓窗双路径（`capture.py`）**：
   - Brain 进程与 Electron 均强制启用 `DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2`；
   - 所有坐标以目标窗口 **`ClientRect` 物理像素** 为权威基准（模型使用 `0..1000` 归一化坐标）；Electron `overlay-l2` 根据当前 `ClientRect` 实时映射到虚拟桌面坐标；
   - 优先 `PrintWindow(hwnd, dc, PW_RENDERFULLCONTENT=2)`；若检测到全黑帧（DX/GPU 硬件加速窗）回退屏幕区域裁剪，并在执行前通过 Z-order / `WindowFromPoint` 校验目标区域未被其他无关窗口遮挡（被遮挡即中止并请求人工处理，绝不盲点）；`setContentProtection(true)` 在两种抓取路径下的实际表现由 **Wave 0.5A `uia_probe`** 实测固化。
3. **分级副作用模型与 `PhysicalInputLease`（`toolbox.py` + `safety_rules.py`）**：
   - `effect_class = "idempotent_nav"`：支持 `ctx.focus_window`、`ctx.uia_invoke`（限导航/切换/计算器键）、`ctx.scroll`、`ctx.wait_until_control`、`ctx.wait_until_change`。UIA 调用后按控件可配等待窗（默认 `180ms`）校验 `±24px` 像素 MAE 或 UIA 状态变化；若无变化最多自动回退 **1 次** 受控指针点击（**必须先获取 `PhysicalInputLease` 动态激活 `strict` 鼠标接管**），并对该窗口类缓存 `prefer_pointer=True`。
   - `effect_class = "side_effect_mutating"`：发送/删除/清空/提交/保存/支付/购买/卸载/格式化/修改配置等动作，以及 `IsPassword == True`、管理员/UAC 窗口。① 派发前 100% 触发 Preview-and-Commit 高危确认（**仅 UI 点击或物理键放行**）；② UIA 执行后若 `350ms` 内无明确成功信号，**严格返回 `VerifyStatus.UNCERTAIN` 交人工确认，严禁自动重试或物理补点**。

---

### 4.4 `cartridges/acp_coding/`（Wave 2B，闭环 `R-V3-09`）

1. **单主 ACP 适配器先行 + 协议版本协商（`acp_bridge.py`）**：
   - Wave 2B 先精做 **1 个经过实测验证的主力 ACP 适配器**（按本地可用性优先对接标准 ACP stdio JSON-RPC 2.0 适配器，在 `initialize` 显式协商 `protocolVersion` 与 `capabilities`）；
   - 后台子进程 100% 绑定 **Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）**，急停或 Brain 异常退出时操作系统级清理整棵子进程树，零僵尸进程。
2. **CLI `stream-json` 兜底诚实边界**：
   - 若某本地 CLI 无原生 ACP 接口，仅允许将其作为 **只读分析/检索任务兜底**（不谎称具备逐动作审批）；硬编码黑名单禁止向子进程拼接任何绕过审批或沙箱的参数（如 `--dangerously-skip-permissions`、`--dangerously-bypass-approvals-and-sandbox`）。
3. **权限审批与超时策略（`permission_gate.py`）**：
   - 监听 ACP `session/request_permission`，转发为 `/v2/control` 的 `confirm_request`（**仅限 UI 点击或物理键放行**）；
   - **超时策略**：不可逆/写操作/命令执行默认 `60s` 超时自动返回 **`deny` 并暂停该步**（绝不自动放行）；纯只读探测操作可配置保持等待直到人工响应或任务取消；
   - 文档与 UI 显式提示：`workspace_scoped` 为应用层路径策略与人工审批边界，**非 OS 文件系统沙箱**。

---

### 4.5 `core/orchestrator/` 与 `core/voice/`（Wave 2C，闭环 `R-V3-05` & `R-V3-12`）

1. **双解耦全双工状态机（`core/orchestrator/runtime.py`）**：
   - **语音打断 != 任务取消**：`on_user_speech_start` 仅发送 `0x03 FLUSH_PLAYBACK` + 停止播报；后台 PTC/ACP 继续运行；仅当满足 **VAD `>= 250ms` + 显式取消短语且排除否定词**，或硬件急停（`Ctrl+Shift+F12` / 红色 STOP / `PhysicalInputLease` 鼠标位移）时取消任务。
   - **执行完成 != 立即播报**：`DeliveryCollector` 缓存 `COMPLETED_PENDING_DELIVERY` 收据，`400ms` 合并窗口 + 用户静音 `>= 600ms` 后播报；播报中被打断仅重排播报队列，绝不重放底层副作用。
   - **职责切分**：语音模型只负责自然对话、闲聊与意图路由，**绝不直接拥有屏幕操作或高危放行权限**；屏幕动作与 ACP 委派统一交由 Brain 路由层经权限校验后执行，上下文仅以 `<= 80 tok` 结构化摘要同步。
2. **`QwenAudioLiveAdapter`（严格对齐百炼官方文档，前置 Wave 0.5B 探针验证）**：
   - 配置项：`DASHSCOPE_API_KEY`（`SecretStr`）、`DASHSCOPE_WORKSPACE_ID`、`QWEN_AUDIO_WSS_URL`、`QWEN_AUDIO_SESSION_MODEL`；
   - 协议适配层：握手发送 `session.update`（配置音频格式、VAD 与工具声明），将 `/v2/audio` 上行 `16kHz PCM16` 封装为 `session.input_audio.append`（base64 JSON），将下行 `session.output_audio.delta`（**`24kHz PCM16`**）解码并打上 `sample_rate_hz=24000` 帧头推给 `/v2/audio`；内置有界队列、背压丢弃旧静默帧与断线指数退避重连。

---

### 4.6 `apps/desktop-stage/` v2 双窗舞台与垫片清理（Wave 3）

- **双窗均开 `setContentProtection(true)` + `contextIsolation: true` + `sandbox: true` + Per-Monitor DPI V2**：
  - `pet-stage`：OpenPet Tier 1（`openpet.json` / 11-GIF / `16-Way Gaze`，经 `lingpaw-asset://` + `fs.realpath` 目录白名单加载）、L0–L3 切换器、醒目红色 **STOP** 按钮、单行思考胶囊、文字快捷输入框、麦克风开关与 **高危确认卡片（UI 点击 + 物理确认键，带倒计时）**；
  - `overlay-l2`：全屏透明点击穿透 Canvas，接收 `ClientRect`-映射坐标在 `< 15ms` 内绘制高亮框/箭头/标签；
  - `audio-bridge.js`：WebRTC `getUserMedia(echoCancellation/noiseSuppression/autoGainControl)` 采集 `16kHz` PCM16 发往 `/v2/audio`，AudioWorklet 原生支持按帧头 `sample_rate_hz`（如 `24kHz`）播放并在收到 `0x03 FLUSH_PLAYBACK` 后 `< 30ms` 清空缓冲。
- **兼容垫片生命周期（闭环 Reviewer §4 Q5）**：
  - Wave 1 保留 `lingpaw.agent.*` / `lingpaw.perception.*` 轻量 re-export 垫片一个完整周期以保持既有 173 项测试零破坏；
  - 在 Wave 3 全部集成验收通过且旧测试导入路径迁移完毕后，作为 Wave 3 退出门禁之一**正式删除兼容垫片**。

---

## 5. Wave 0.5 前置实测探针规格（开队并行前的硬门禁）

在启动 Wave 1/2 大规模并行开发前，先交付 3 个独立只读/无副作用探针并归档实测报告至 `docs/research/reports/v3-probes-report.md`：

| 探针 | 脚本路径 | 必须回答的实测问题 | 退出标准 |
| :--- | :--- | :--- | :--- |
| **0.5A · `uia_probe`** | `packages/brain/lingpaw/probes/uia_probe.py` | ① 独立 MTA 子进程扫计算器 / Edge / VS Code（`max_depth<=4, cap<=40`）的 P50/P95/Max 耗时；② `PrintWindow` 与 GPU 黑屏裁剪回退下 `setContentProtection(true)` 是隐藏还是变黑块；③ 多屏 150%/100% DPI 下 `ClientRect` 到虚拟桌面坐标误差 | 实测数据落盘；强杀卡死子进程耗时 `< 100ms` 且 Job Object 零孤儿进程 |
| **0.5B · `qwen_live_probe`** | `packages/brain/lingpaw/probes/qwen_live_probe.py` | ① 验证本机 `.env` 凭据连接百炼 `qwen-audio-3.1-live` Workspace WSS 与 `session.update` 握手；② 实测上行 16kHz / 下行 **24kHz PCM16** 事件收发、首字语音延迟与打断丢帧耗时 | 连续 10 轮问答与 3 次打断成功，实测延迟与采样率契约固化 |
| **0.5C · `ptc_shadow_eval`** | `packages/brain/lingpaw/probes/ptc_shadow_eval.py` | 用 20 条代表性桌面指令在 `shadow_mode=True` 下调用 `auto/deepseek-v4.1-flash` 生成 PTC 脚本，跑 AST Tree-Walk 预检与模拟执行（零真实副作用） | 语法合法率 `>= 90%`、实测 `fuel` P95 分布确定最终阈值、`ctx.wait_until_control` 收益量化 |

---

## 6. Agent Team 并行分工矩阵与全量验收门禁

### 6.1 零文件重叠并行分工表

| 波次 | Worker 角色 | 独占写入边界 | 退出门禁 |
| :--- | :--- | :--- | :--- |
| **Wave 0.5** | `probe-uia` / `probe-qwen` / `probe-ptc`（3 路并行） | `lingpaw/probes/{uia_probe,qwen_live_probe,ptc_shadow_eval}.py`, `docs/research/reports/v3-probes-report.md` | 3 份实测报告达标，锁定 UIA/语音/PTC 真实参数 |
| **Wave 1A** | `core-safety-proto` | `lingpaw/core/safety/*`, `lingpaw/core/runtime/*`, `protocol/lingpaw-protocol.v2.json`, `tests/test_v3_protocol_and_grants.py` | `PhysicalInputLease` + UI 专属高危确认 + v2 Schema 双端全绿 |
| **Wave 1B** | `core-vision-ptc` | `lingpaw/core/vision_cache/*`, `lingpaw/core/ptc/*`, `lingpaw/core/orchestrator/{events,ledger}.py`, `tests/test_v3_ptc_sandbox.py`, `tests/test_v3_hot_frame_and_ledger.py` | AST 预检/消毒/急停抢占/L0 零抓帧/缓存监控全绿 |
| **Wave 1C** | `cartridge-jcc-extract` | `lingpaw/cartridges/base.py`, `lingpaw/cartridges/jcc_s19/*`, 旧路径兼容垫片, `tests/test_v3_cartridge_isolation.py` | 既有 173 单测 Hermetic 全绿 + `rg` 扫描 `core/` 金铲铲词 `= 0` |
| **Wave 2A** | `cart-windows-desktop` | `lingpaw/cartridges/windows_desktop/*`, `tests/test_v3_windows_desktop.py` | UIA 子进程强杀重启、仅 `idempotent_nav` 单次回退、`side_effect_mutating` 禁重试、遮挡暂停全绿 |
| **Wave 2B** | `cart-acp-coding` | `lingpaw/cartridges/acp_coding/*`, `tests/test_v3_acp_coding.py` | ACP 版本协商、Job Object 清理、不可逆审批超时 auto-deny、只读 CLI 兜底全绿 |
| **Wave 2C** | `orch-voice-live` | `lingpaw/core/orchestrator/runtime.py`, `lingpaw/core/voice/*`, `tests/test_v3_orchestrator_voice.py` | 双解耦状态机、24kHz 帧头适配、VAD+取消词过滤、语音禁放行高危全绿 |
| **Wave 3A** | `electron-stage-v2` | `apps/desktop-stage/src/*`, `apps/desktop-stage/test/*` | `pnpm test` 含 v1+v2、24kHz AudioWorklet、DPI 涂鸦、`lingpaw-asset://` 越界拦截全绿 |
| **Wave 3B** | `server-e2e-audit` | `lingpaw/server/*`, `lingpaw/config.py`, `.env.example`, `tests/test_v3_server_e2e.py`, 删除旧兼容垫片 | Python↔Node 双通道实连 + 桌面实机验收报告 + MIT 合规扫描全绿 |

### 6.2 自动化门禁与 Windows 桌面实机验收

```pwsh
# 1. Hermetic Python 全量单测（连续双跑，边动鼠标也不应抖动）+ 静态类型与代码规范
cd F:\ProGram\LingPaw\packages\brain
uv run pytest -q
uv run pytest -q
uv run ruff check .
uv run mypy lingpaw

# 2. core/ 零金铲铲词汇硬门禁（必须返回 0 命中）
rg -i "jcc|hextech|satchel|carousel|金铲铲|海克斯" F:\ProGram\LingPaw\packages\brain\lingpaw\core

# 3. Electron Stage 契约与沙箱单测
cd F:\ProGram\LingPaw\apps\desktop-stage
pnpm test

# 4. Git 完整性检查
git -C F:\ProGram\LingPaw diff --check
```

**Windows 11 桌面实机验收清单（`docs/research/reports/v3-desktop-acceptance-report.md`）**：
1. **计算器 UIA + PTC 闭环**：文字/语音发起 `27 × 13`，读回 `351`，端到端耗时 `< 4.5s`；
2. **`PhysicalInputLease` 物理接管实测**：在触发指针回退动作期间故意移动宿主机鼠标 `> 6px`，验证 `< 50ms` 立即停机还权；
3. **高危动作 UI 专属确认拦截**：对含“发送/删除”按钮的测试窗触发动作，验证语音说“允许”**绝不放行**、超时自动拒绝、仅点击 Electron 确认卡方可执行；
4. **`PrintWindow` / GPU 黑屏回退 / 遮挡 / 多屏 DPI / 窗口移动** 五项实机矩阵全部录证；
5. **ACP 后台编码 + 语音打断 + Job Object 清理**：打断播报不断后台任务，急停后任务管理器确认无残留子进程。

---

## 7. 附录：同步至 `docs/adr/DECISIONS.md` 的 `ADR-002` 修订说明与 `ADR-010` 草案

- **`ADR-002` 修订说明（2026-12-22，Owner 已确认）**：维持 Windows-First；主航道由“单点打穿《金铲铲之战》完整对局”正式调整为“通用桌面具身伙伴（`windows_desktop` + `acp_coding` + 语音/OpenPet）优先”，《金铲铲之战》降级为可插拔游戏卡带（`jcc_s19`），待具备模拟器真机环境时再补跑 M4A Step 2/3。
- **`ADR-010（Proposed，待 v3.1 终审通过后转 Accepted）`**：锁定 `core/` 与 `cartridges/` 物理隔离、零 `exec()` 纯 Python AST Tree-Walk PTC（带预检/返回值消毒/影子模式校准）、独立可强杀 UIA 子进程（Win32 Job Object）、`PhysicalInputLease` + UI 专属高危确认 + 仅 `idempotent_nav` 允许单次指针回退、对齐官方 24kHz JSON 事件协议的 `QwenAudioLiveAdapter`（经 Wave 0.5 探针验证后合入）、以及 `protocol/lingpaw-protocol.v2.json` 音控物理双通道。
