# LingPaw（灵爪）v4.0 通用零样本具身智能体、四层伙伴记忆与右下角桌宠实施方案（`v4.0-final`）

- **文档版本**：`v4.0-final`（2026-12-24 · 已闭环 Claude Code `max` 独立源码交叉复审 **6 P0 / 11 P1 / 9 P2**，见 [`../memory/handoffs/2026-12-24-v4.0-claude-review-and-final.md`](../memory/handoffs/2026-12-24-v4.0-claude-review-and-final.md)）
- **权威依据**：Owner 4 轮 `/grill-me` 架构拍板 + [`ADR-013 (Proposed)`](../adr/DECISIONS.md)（`Supersedes ADR-012; Amends ADR-007, ADR-010 clause 4, ADR-011 clause 1 & 4`）
- **核心原则**：**零游戏专属规则 / 零硬编码像素模板 / 解放模型原生推理智力 / 四层可沉淀伙伴记忆 / 纯按键严格急停（`Ctrl+F12`）/ 桌宠右下角不遮挡**
- **静态隔离门禁（扩展至全通用内核与传输层，严格区分 `exit 1` 零命中 vs `exit 2` 路径缺失）**：
  ```pwsh
  $targets = @(
    "packages/brain/lingpaw/core",
    "packages/brain/lingpaw/cartridges/windows_desktop",
    "packages/brain/lingpaw/drivers/mumu_ipc.py",
    "packages/brain/lingpaw/drivers/mumu_probe.py",
    "packages/brain/lingpaw/drivers/mumu_transport.py"
  )
  foreach ($p in $targets) { if (-not (Test-Path $p)) { throw "Missing gate target: $p" } }
  rg -i "doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯" @targets
  # 必须返回 exit code 1（0 命中）；exit 0（命中）或 exit 2（报错）均判失败
  ```

---

## 0. 背景、Owner 裁决与 Claude Code 复审闭环

### 0.1 源码级根因诊断（为什么此前通用 Agent 表现“发傻”）
前期在 `v3.3` 真机联调中观察到的非合理决策与体验摩擦，根因在于 5 项工程束缚而非通用路线不可行：

1. **走偏的规则堆砌（`ADR-012`）**：未提交的 `cartridges/doudizhu/`（`vision.py` 硬编码 `1400×855` 像素模板 + `solver.py` 882 行死规则求解器）把应靠局势权衡的博弈写死为硬规则，偏离 LingPaw 通用具身 AI 伙伴定位。
2. **弱思考档 + 输出截断 + 滞后双脑割裂**：`live_runner.py:1541,1825` 默认 `reasoning_effort="auto"`、`max_tokens=2000`；而本机实测（[`phase2-v3-dual-brain-desktop-loop-plan.md`](phase2-v3-dual-brain-desktop-loop-plan.md) §1.2）证实 `auto/kimi-k3.2-flash` 在 `effort="low"` 会产生非法推理，而在 `effort="medium"`（8.85s, 1527 tok）与 `effort="high"`（13.96s, 2627 tok）可主动读顶部 HUD 计数器并做多步规划；`max_tokens=2000` 截断中/高思考链，`AsyncStrategicAdvisor` 滞后 1–2 步制造前后脑分裂。
3. **上下文失忆与工具极窄**：`live_runner.py:2092-2104` 截断 `summary=105` / `thought=140` 字符，`ledger.py:224-225` 截断 `220/360` 字符；工具箱仅有 4 个窄原语，缺少局部放大、全套键鼠/悬停/Unicode 输入、分层记忆、联网检索与隔离浏览器。
4. **动鼠标误中断与裸词 `购买` 误硬停**：`core_runtime.py:138-153`、`physical_lease.py:80-107` 与 `pointer_fallback.py:133-141` 在 `manual` 模式下每次点击仍强切 `strict`（+ `0.30s` 尾窗），导致动鼠标 `> 6px` 即硬停；`live_runner.py:72` 裸词 `购买` 误停游戏内虚拟金币按钮。
5. **桌宠居中遮挡游戏**：`apps/desktop-stage/src/main.js:18-32,289` 未指定启动 `x/y`，`640×108` 置顶条默认弹在屏幕正中央。

### 0.2 Owner 拍板锁定约束总表

| 维度 | 锁定裁决 |
| :--- | :--- |
| **架构定位** | 纯通用零样本多模态智能体；删除未提交的 `cartridges/doudizhu/` 并废止 `ADR-012`；抽离 `MuMuIpcDriver`/`mumu_probe` 为纯通用安卓模拟器传输层；冻结既有 `cartridges/jcc_s19/` 待通用 Agent 跑通金铲铲后再清理 |
| **锁定模型与思考边界** | 锁定 **`auto/kimi-k3.2-flash`**（默认多模态主脑）与 **`auto/deepseek-v4.1-flash`**（可切换主力/整理）；思考档位支持 `none`/`low`/`medium`/`high`（默认 **`medium`**），**硬禁用 `max`**；`max_tokens=4096` |
| **大脑拓扑** | 退役滞后 `AsyncStrategicAdvisor`，收敛为 **单统一强推理多模态主脑 + 双层工具环**（内环只读/认知工具 + 外环环境动作），保留零成本本地 `VisualIdleGate` 与长 KV 前缀缓存 |
| **记忆系统** | 原生轻量本地四层伙伴记忆（零 Docker、100% MIT，参考 Hermes / OpenClaw / TencentDB-Agent-Memory），默认落盘 **`~/.lingpaw/memory/`**；L0 工作记忆+压缩前 Flush / L1 日志+SQLite FTS5 `trigram` / L2 `MEMORY.md`+`wiki/`+`skills/` / L3 `SOUL.md`（严格只读）+`USER.md`；抽象 `MemoryBackend` 预留外接 TencentDB-Agent-Memory Proxy |
| **联网与浏览器** | 模型按需自主决定；优先复用本机已配 **`magpie mcp search`**（`web_search` / `web_fetch`，实测可用）+ 可选 `AnySearch` HTTP 兜底；支持按需拉起每会话独立临时无登录态 profile 的隔离 Edge/Chrome 窗 |
| **中断与安全** | **彻底取消鼠标移动自动中断**；专属全局急停热键 **`Ctrl+F12`**（占用时告警回退 `Ctrl+Alt+Pause`，双失败则 fail-closed 拒放行物理输入）+ 桌宠 **STOP** 钮 `<50ms` 硬停（含取消在途 LLM/子进程/浏览器与释放触点）；原生窗口批末智能光标礼让；支付硬停收窄至真实资金/隐私/提权红线 |
| **桌宠形态与验收** | 默认锚定主屏工作区**右下角**、折叠为紧凑萌宠（`~148×164`），点击向**左上方**展开并接入 Brain `/v2/control`；**Phase A.0（<=6 次网关实测探针）→ Phase A（核心智力/记忆/急停/纯传输层）→ Phase B（右下角桌宠合体）**；终验用同一套零改动代码跑通 `>= 2` 个不同场景 |

### 0.3 Claude Code `max` 独立交叉复审（6 P0 / 11 P1 / 9 P2）全量闭环追踪表

| 编号 | 问题摘要 | `v4.0-final` 落位章节与强制契约 |
| :--- | :--- | :--- |
| **P0-1** | `ws_server` 双 `NativeInputGuard`/双 `StopSignal` 致 `Ctrl+F12` 无法停 v3；`ws_server.main()` 未挂 `v3_bundle` | §2.5、§3.2：v3 单一 `StopSignal` + 单一 `NativeInputGuard` 共享注入，`ws_server.main()` 改走 `create_v3_app(..., manage_runtime_lifecycle=True)` |
| **P0-2** | `45s` LLM 超时撞 `35s` 看门狗/`30s` `httpx`/`2.5s` WS 接收阻塞 | §2.2.1、§3.2：`httpx` 与单请求显式 `agent_llm_timeout_s=45s`；CLI 看门狗 `>=60s` + 在途进度喂狗；WS `user_text_command` 仅 `create_task` 立即返回绝不 `await` |
| **P0-3** | 内环 `role:"tool"` 与账本严格交替/非文本图片冲突、`tool_choice` 不收敛 | §2.2.2、§2.2.3、§5.0：账本纯文本交替不变；内环消息仅临时追加；`role:"tool"` 一律纯文本 JSON，`zoom_inspect` 图放紧随临时 `user` 块（含 text-only 降级）；达上限强制外环工具收敛；Phase A.0 探针先验 |
| **P0-4** | 隔离浏览器动态标题撞冻结 `TaskScopeGrant`、Edge/Chrome 进程复用 PID 失效、`ScreenTransport` 缺 `bind_target`、JobObject 生命周期冲突 | §2.1.2、§2.4：`TaskScopeGrantManager` 维护会话级 `_aux_windows[(hwnd, pid)]` 并校验隔离 `--user-data-dir` 命令行；每会话临时隔离目录 + `KILL_ON_JOB_CLOSE` 统一清理；`ScreenTransport.bind_target(window_id)` 切换时清空帧环与 `geometry_token` |
| **P0-5** | `<50ms` 急停无法取消在途 LLM HTTP、搜索子进程、浏览器 Job 与 `release_all()` | §2.5、§3.2：`UnifiedGeneralAgent` / `MagpieMcpSearchClient` / 隔离浏览器 / `ScreenTransport.release_all()` 全量挂载 `stop_signal` 回调，`call_soon_threadsafe` 立即取消在途 `Task` 与终止 JobObject |
| **P0-6** | 真钱正则漏拦 `立即购买`/`收银台`/`6元`、否定句缺覆盖、`DesktopSafetyGuard` 缺接入致安全回归 | §2.5：保留 `立即购买\|确认购买\|去购买\|收银台\|支付中心\|订单支付\|付款码\|免密支付\|自动续费\|\d+(?:\.\d+)?\s*元` 等真实资金 CTA（不匹配裸词 `购买`），扩展 `_NEGATED_PAYMENT_MENTION_PATTERN`，统一接入 `DesktopSafetyGuard.evaluate()` 硬停分支 |
| **P1-1 ~ P1-11 & P2-1 ~ P2-9** | 租约 fail-closed、`compact_strict` & 字面 `image_url` 转义、Windows `SOUL.MD ` 尾随空格/ADS/symlink 与 FTS5 引号转义、`Win32JobObject` 抽至 `core/runtime/win32_job.py` & `2MiB` limit、`TransportFrame` 含完整 `WindowGeometry` & `zoom_inspect` 全局刻度、`mumu_probe` 迁移、WS 单任务槽、完整单测清单、`AliasChoices`、`ADR-013` Amends 声明、Electron `no-drag`/`grantTaskScope`/多屏 `workArea`/拖拽回退与首步光标漂移 | 全部细化落入对应 §2.1–§5.2 规范与变更矩阵 |

---

## 1. 总体系统架构（v4.0-final）

```mermaid
flowchart TB
  subgraph STAGE["Phase B · 右下角紧凑桌宠舞台 (apps/desktop-stage)"]
    PET["pet-stage (~148x164 折叠 / 左上展开)\n当前屏 workArea 右下角锚定 · stage-prefs.json 原子持久化\nsetContentProtection(true) · no-drag 点击区 + 独立拖拽柄 · 飘浮气泡 · 一键 STOP"]
    OVL["overlay-l2 (透明点击穿透涂鸦层)"]
  end

  subgraph CORE["Phase A · 统一强推理通用大脑 (packages/brain/lingpaw/core)"]
    WS["BrainApp (/v2/control 2.5s 心跳 + /v2/audio)\n单一 StopSignal + 单一 NativeInputGuard · V3RuntimeBundle 单任务槽 (idle/running/cancelling)"]
    LOOP["UnifiedGeneralAgent\n(auto/kimi-k3.2-flash | auto/deepseek-v4.1-flash)\nreasoning_effort=medium (硬禁 max/auto) · max_tokens=4096 · timeout=45s\n外环: 观测 -> 决策 -> 限流执行验证 -> 账本\n内环 (<=4轮/60s): 临时消息 + 纯文本 tool + 临时 user zoom图"]
    GATE["VisualIdleGate (64x36 双通道纯内存) + LetterboxCanvas (1280 无留白 0..1000)\n+ 最近 2~3 帧环 (switch_window 自动清空)"]
    MEM["LayeredMemoryManager (~/.lingpaw/memory/)\nL0 会话上下文 + 压缩前自动 Flush + compact_strict\nL1 logs/YYYY-MM-DD.md + SQLite FTS5 trigram (短语转义 + WAL + LIKE 兜底)\nL2 MEMORY.md (启动冻结) + wiki/*.md + skills/*/SKILL.md\nL3 SOUL.md (normcase+symlink 严格只读) + USER.md (脱敏防注入)\n[Pluggable MemoryBackend 预留 TencentDB Proxy]"]
    WEB["WebResearchToolbox (共享 core/runtime/win32_job.py)\n通道1: magpie mcp search (2MiB limit + Lock + stderr=DEVNULL) / 可选 AnySearch\n通道2: 会话临时隔离 Profile Edge/Chrome (aux (hwnd,pid) + 命令行校验 + KILL_ON_JOB_CLOSE)"]
    SAFE["CoreSafetyRuntime (v4 纯按键急停)\nNativeInputGuard: 全局 Ctrl+F12 (回退 Ctrl+Alt+Pause; 双失败 fail-closed) <50ms\nPhysicalInputLease: 会话/授权/窗口围栏 (默认 escalate_to_strict=False, 零鼠标移动中断)\nRealMoneyHardStop (DesktopSafetyGuard + Agent 统一) + UAC 硬停 + 原子 APM 限流"]
  end

  subgraph TRANS["统一 I/O 传输层 (ScreenTransport 协议 · 零游戏词)"]
    WIN["WindowsDesktopTransport\nDPI V2 PrintWindow + Win32SendInput (全套键鼠/三段拖拽急停回退/悬停/UTF-16 Unicode)\n+ 智能光标礼让 (含首步前漂移检测) + bind_target(hwnd)"]
    MUMU["MuMuEmulatorTransport\nMuMuIpcDriver + mumu_probe helpers (11.8ms 抓帧 / 0.19ms 急停)\nUnity 三段稳健拖拽 · 全程零宿主机鼠标移动"]
  end

  PET <-->|"/v2/control (非阻塞调度) & /v2/audio"| WS
  WS --> LOOP
  LOOP <--> GATE
  LOOP <--> MEM
  LOOP <--> WEB
  LOOP --> SAFE
  SAFE --> WIN
  SAFE --> MUMU
```

---

## 2. Phase A 子系统详细工程规格

### 2.1 清理 `doudizhu/`、共享 `Win32JobObject` 与统一 `ScreenTransport` 传输层

#### 2.1.1 清理、迁移与零依赖环
- **删除未提交文件**：移除 `packages/brain/lingpaw/cartridges/doudizhu/{models,solver,templates_data,vision}.py`。
- **冻结 `cartridges/jcc_s19/`**：暂停新增任何业务规则代码；保留既有回归兼容直至通用 Agent 跑通金铲铲后再清理。
- **完整迁出 `MuMuIpcDriver` 与纯探针辅助函数（闭环 `P1-6`）**：
  - 将 `discover_mumu_ipc_dll`、`rgba_to_bgr_flipped` 等零游戏词基础函数迁至 **`packages/brain/lingpaw/drivers/mumu_probe.py`**，将 `MuMuIpcDriver` 迁至 **`packages/brain/lingpaw/drivers/mumu_ipc.py`**（仅导入 `lingpaw.drivers.mumu_probe` 与 `lingpaw.safety`，100% 零 `jcc_s19` 依赖）；
  - 在 `packages/brain/lingpaw/cartridges/jcc_s19/{mumu_ipc,mumu_probe}.py` 保留 `sys.modules[__name__] = _impl` 再导出垫片并保持 `__all__` 符号同一，确保 `tests/test_v3_cartridge_isolation.py:214-240` 与 `test_mumu_ipc.py`/`test_mumu_probe.py` 全绿。
- **抽离共享 `Win32JobObject`（闭环 `P1-4`）**：
  - 将 `packages/brain/lingpaw/cartridges/acp_coding/job_object.py` 迁至 **`packages/brain/lingpaw/core/runtime/win32_job.py`**（保留 `acp_coding/job_object.py` 兼容再导出），供 `core/tools/web_research.py`、`cartridges/windows_desktop/browser_tool.py`、`uia_subprocess.py` 与 `acp_coding` 共享，严守 `core/` 零反向依赖 `cartridges/`。

#### 2.1.2 通用传输协议（`packages/brain/lingpaw/core/runtime/transport.py`，闭环 `P0-4`、`P1-5`）
```python
@dataclass(frozen=True, slots=True)
class TransportFrame:
    frame_bgr: NDArray[np.uint8] | None   # 采集失败时为 None，附带 error
    geometry: WindowGeometry              # 完整包含 hwnd/title/class_name/client_rect/window_rect/dpi/per_monitor_v2/is_elevated/is_secure_desktop
    epoch_id: int
    epoch_invalidated: bool
    captured_at_mono: float
    occluded: bool = False
    capture_path: str = ""
    error: str = ""

class ScreenTransport(Protocol):
    transport_kind: Literal["windows_desktop", "mumu_emulator"]
    def bind_target(self, window_id: int) -> None: ...
    def current_target_id(self) -> int: ...
    def capture(self, *, encode_jpeg: bool = False) -> TransportFrame: ...
    def is_norm_point_occluded(self, nx: int, ny: int, client_rect: tuple[int, int, int, int]) -> bool: ...
    def click(self, nx: int, ny: int, *, button: Literal["left", "right"] = "left",
              clicks: int = 1, hold_ms: int = 70) -> ToolResult: ...
    def drag(self, nx1: int, ny1: int, nx2: int, ny2: int, *,
             hold_ms: int = 130, move_ms: int = 380, release_ms: int = 100) -> ToolResult: ...
    def hover(self, nx: int, ny: int, *, duration_ms: int = 400) -> ToolResult: ...
    def scroll(self, nx: int, ny: int, delta: int) -> ToolResult: ...
    def press_key(self, key: str) -> ToolResult: ...
    def hotkey(self, keys: Sequence[str]) -> ToolResult: ...
    def type_text(self, text: str) -> ToolResult: ...
    def release_all(self) -> None: ...
```
- **统一错误语义与原子限流（闭环 `P1-5`）**：
  - 无论 Windows 还是 MuMu，抓帧失败一律返回 `TransportFrame(frame_bgr=None, error=...)`（`MuMuEmulatorTransport` 捕获 `DriverIoError` 转换），禁止抛未处理异常中断循环；
  - 全部正常写动作（`click`/`drag`/`scroll`/`press_key`/`hotkey`/`type_text`）均经过共享原子滚动窗限流器（`<= 3` 正常写动作 / `1000ms` 滚动窗，相邻最小间隔 `>= 340ms`，对齐 `AGENTS.md` §3 安全基线；`release_all()` 幂等且永不限流）。
- **`WindowsDesktopTransport`（`cartridges/windows_desktop/transport.py`，闭环 `P1-11`）**：
  - 封装 `DesktopWindowCapturer` + `capture_lock` + `LetterboxCanvas.norm_to_client_physical_xy`（统一 `round(n*(W-1)/1000)`）；
  - 升级 `Win32SendInputDriver`（`pointer_fallback.py`）：
    - 补齐 `right_click`、`double_click`、`hover`（全段 `stop_event` 可中断等待）、三段插值 `drag`（`hold_ms` → 12 步插值 `move_ms` → `release_ms` → `LEFTUP`；若中途 `stop_event` 触发，**直接同步 `SetCursorPos(start_x, start_y)` 后 `LEFTUP`**，绕过 `_interruptible_sleep` 确保落回起点防误放/误丢）、`press_key` / `hotkey`（追踪全部已按下键，异常/急停在 `finally` 逆序抬起）与 `type_text`（`SendInput` `KEYEVENTF_UNICODE` 按 UTF-16 code unit 编码，完整支持中文及非 BMP 代理对）；
    - `manual` 模式移除 `on_synthetic_cursor_move -> strict_guard.update_cursor_anchor` 耦合；
    - **智能光标礼让（含首步前漂移检测）**：批开始前记录 `saved_pos = GetCursorPos()` 与 `expected_pos = saved_pos`；每次合成移位**之前**及批末恢复**之前**均检查 `hypot(GetCursorPos() - expected_pos) > 8 px`，一旦为真置 `user_moved = True`；仅当 `not user_moved and not stop_signal.is_stopped` 时在批末静默归位 `SetCursorPos(saved_pos)`，用户动过鼠标绝不抢回。
- **`MuMuEmulatorTransport`（`drivers/mumu_transport.py`，闭环 `P2-6`）**：
  - 封装 `MuMuIpcDriver` + `IdempotentTouchGuard`（1-based 触点，`round(n*(W-1)/1000)`，`70ms` 点击、`130/380/100ms` 三段拖拽，全程零宿主机鼠标移动，`release_all()` 注册 `stop_signal` 回调并在 `finally` 调用 `IdempotentTouchGuard.release_all_active()`）；
  - `right_click` / `hotkey` / 无副作用 `hover` 等触屏不支持的原语诚实返回 `ToolResult(ok=False, code="unsupported_on_touch_transport")`，避免在 Android 误触发长按系统菜单。

---

### 2.2 统一强推理主脑、双层工具环与视觉增强

#### 2.2.1 集中配置、模型锁定与超时统一（闭环 `P0-2`、`P1-9`）
- **`packages/brain/lingpaw/config.py` & `.env.example`**：
  - `ALLOWED_AGENT_MODELS: Final[tuple[str, ...]] = ("auto/kimi-k3.2-flash", "auto/deepseek-v4.1-flash")`（默认 `"auto/kimi-k3.2-flash"`；通过 `validation_alias=AliasChoices("AGENT_MODEL", "DESKTOP_ACTOR_MODEL")` 向下兼容；支持显式 `allow_custom_agent_model: bool = False` 保留未来扩展，默认锁定两款主力并校验非空）；
  - `agent_reasoning_effort: Literal["none", "low", "medium", "high"] = "medium"`——**Pydantic 字段级与 CLI `choices` 双重硬禁 `"max"` 与 `"auto"`**；
  - `agent_max_tokens: int = Field(default=4096, ge=512, le=16384)`；
  - `agent_llm_timeout_s: float = Field(default=45.0, gt=0)`；`agent_inner_loop_budget_s: float = Field(default=60.0, gt=0)`；
  - `agent_visual_history_frames: int = Field(default=3, ge=1, le=4)`；
  - `agent_memory_dir: Path = Field(default_factory=lambda: Path.home() / ".lingpaw" / "memory", validation_alias=AliasChoices("LINGPAW_MEMORY_DIR", "AGENT_MEMORY_DIR"))`；
  - `search_mcp_command: str = ""`（空时自动按 `shutil.which("magpie")` → `F:\ProGramApp\Magpie\magpie.exe` 发现，并传 `["mcp", "search"]`）；
  - `any_search_base_url: str = ""` / `any_search_api_key: SecretStr | None = None`（强制纳入 `secret_values()` 全局脱敏列表）；
  - `escape_hotkey: str = "Ctrl+F12"`；
  - 原 `desktop_advisor_model` / `desktop_advisor_effort` 标记 deprecated 注释保留字段避免破坏旧 `.env` 解析。
- **退役滞后副脑**：`UnifiedGeneralAgent` 与 `live_runner.py` 主循环彻底移除 `AsyncStrategicAdvisor` / `TacticalBlackboard` 异步调用；保留零成本 `VisualIdleGate` 与 `LetterboxCanvas`（`1280_unpadded` 默默认 `0..1000` 标尺）；`core/orchestrator/dual_brain.py` 仅保留至 Phase A 测试迁移完成。
- **超时与心跳彻底对齐（闭环 `P0-2`）**：
  - `httpx.AsyncClient(timeout=settings.agent_llm_timeout_s)` 且每次 `client.post(..., timeout=settings.agent_llm_timeout_s)`；
  - CLI 独立运行 `CoreSafetyRuntime(heartbeat_timeout_s=max(60.0, settings.agent_llm_timeout_s + 15.0))`，且心跳监督协程将“有界在途 LLM/工具 await”计入 `bounded_wait_deadline` 续期，杜绝 35s 误停；
  - 每次响应检查 `choices[0].get("finish_reason") == "length"`：若被截断则丢弃不完整 `tool_calls`，记录 `truncated_output` 回执并安全收口或重试一次（不解析半截 JSON）。

#### 2.2.2 双层工具环与网关兼容协议（`core/orchestrator/general_agent.py`，闭环 `P0-3`、`P1-5`）
每次外层视觉观测步（`Step t`）执行 **有界内环推理（`max_inner_tool_rounds = 4`、`agent_inner_loop_budget_s = 60.0s`）**：

1. **严格消息角色契约（闭环 `P0-3`）**：
   - `PrefixLockedLedger.messages` 始终维持**纯文本严格交替**（`system, user, assistant, user, ...`，零 `role:"tool"`、零 `image_url`）；
   - 每步先调用 `base_messages = ledger.build_request_messages(recent_frames_b64=..., current_prompt=...)` 获取一次性快照，在内环中仅向该临时列表 `ephemeral_messages` 追加：
     - 模型返回的 `{"role": "assistant", "content": ..., "tool_calls": [...]}`；
     - 每个工具调用对应的 `{"role": "tool", "tool_call_id": ..., "content": "<纯 JSON 字符串>"}`（**`role:"tool"` 永远只放纯文本字符串，绝不放 `image_url` 数组！**）；
     - 若该轮包含 `zoom_inspect` 成功结果，在所有 `role:"tool"` 之后紧跟一条临时 `{"role": "user", "content": [{"type": "text", "text": "Zoomed HD crop [x1,y1,x2,y2] with global 0..1000 coordinate ticks:"}, {"type": "image_url", ...}]}`（若网关返回 400 或配置禁用视觉追帧，自动降级为纯文本裁剪提示）。
   - **强制内环收敛**：前 `1..3` 轮暴露全部 14 个工具；当达到第 `4` 轮或剩余预算 `<= 15s` 时，下一请求仅传入**外环终结工具子集**（`act`, `dismiss_modal`, `wait_screen`, `open_browser`, `switch_window`, `finish`）并配合 `tool_choice="required"`，保证 100% 有限步收敛；
   - **内环结论落账**：步骤结束时，将本步所有内环关键摘要（搜索结论、记忆命中、放大观测结果）压缩并入当步 `env_receipt`（上限 `1500` 字符）写入账本，同时将重要发现记入 L1 日志。

2. **完整通用工具箱（内环直调，不走 PTC `4096` 字节代理限制；外环动作保留批内 `abort_writes` 熔断）**：

| 工具名 | 参数与契约 | 所属环 |
| :--- | :--- | :--- |
| `zoom_inspect` | `(x1, y1, x2, y2, reason)`：严格校验 `0 <= x1 < x2 <= 1000`、`x2-x1 >= 40`、`y2-y1 >= 40`；**严格从本步展示给模型的原始无损帧裁剪**（绝不重抓帧防错位），放大至最长边 `768px`，并在裁剪图边缘直接绘制**全局 `0..1000` 绝对坐标刻度**（模型无需心算换算即可直读全局坐标） | 内环 |
| `memory_search` | `(query, scope="all\|logs\|wiki\|skills", limit=6)`：FTS5 `trigram` 短语转义 + 1–2 字 `LIKE` 兜底 | 内环 |
| `memory_read` | `(path, offset=0, max_chars=4000)`：路径白名单安全读，支持长日志分页 | 内环 |
| `memory_write` | `(target, mode="append\|replace", content)`：写 `USER.md`/`MEMORY.md`/`wiki/<slug>.md`/`logs/today`（**硬拒 `SOUL.md`**，脱敏+防注入清洗） | 内环 |
| `skill_save` / `skill_load` | 校验 slug（`^[a-z0-9][a-z0-9_-]{0,47}$`）读写 `skills/<slug>/SKILL.md` | 内环 |
| `web_search` | `(query, count=6, recency_days?)`：经 `MagpieMcpSearchClient`（或 `AnySearch` 兜底）检索并经防注入清洗包裹 `<untrusted_web_evidence>`（`<=4000` 字符） | 内环 |
| `web_fetch` | `(url, max_chars=4000, offset=0)`：经 `MagpieMcpSearchClient` 抓取网页 Markdown 正文并做防注入清洗 | 内环 |
| `open_browser` | `(url_or_query)`：拉起/复用本会话临时隔离 Edge/Chrome 窗，附着 `(hwnd, pid)` 白名单并切换目标 | 外环切换 |
| `switch_window` | `(target="primary\|browser")`：调用 `transport.bind_target(hwnd)` 并清空最近帧环与 `geometry_token` | 外环切换 |
| `act` | `steps[1..6]`：`click` / `double_click` / `right_click` / `click_if_unchanged` / `drag` / `hover` / `scroll` / `press_key` / `hotkey` / `type_text` / `wait_ms`；带批内 `abort_writes` 熔断、防重复无效批与 5 类双段写后客观差分 | 外环执行 |
| `dismiss_modal` / `wait_screen` / `finish` | `dismiss_modal` 维持单击上限；`wait_screen` 触发零成本 `VisualIdleGate`；`finish` 触发会话末记忆整理并干净退场 | 外环控制 |

#### 2.2.3 提示词去规则化与 `PrefixLockedLedger` 升级（闭环 `P1-2`、`P2-5`）
- **去规则化通用系统提示词（命名为 `_GENERAL_AGENT_SYSTEM_PROMPT`）**：彻底移除所有变相游戏死规则，仅保留通用多帧观察、`zoom_inspect` 主动核实、按需记忆/联网学习、多步批处理与安全红线原则。
- **`PrefixLockedLedger`（`core/orchestrator/ledger.py`）升级**：
  - 冻结 `messages[0]`（System Prompt）+ `messages[1]`（会话启动冻结记忆快照：`SOUL.md` + `USER.md` + `MEMORY.md` + 匹配应用 `wiki` 目录 + 受限 `<=20` 条 `skills` 名称清单）；
  - 放宽 `append_turn()` 上限为 `assistant_summary <= 1200` 字符、`env_receipt <= 1500` 字符；在 strict `append_turn()` 内对网页/文档中合法出现的字面 `"image_url"` / `"data:image/"` 做安全转义（如 `[redacted-image-ref]`）而非抛 `ValueError` 崩溃（保留 legacy `append_receipt` 原有 `ValueError` 以兼容既有单测）；
  - `build_request_messages()` 支持 `recent_frames_b64: Sequence[tuple[str, str]]`（默认最近 2–3 帧，全部仅挂在末尾临时 `user` 消息）；
  - 新增 **`compact_strict(summary: str, keep_recent: int = 10) -> bool`**：将 `1..cut` 轮次合并为单条结构化 `[CompactedTurns 1..cut]` 锚定摘要，保留最近 `keep_recent` 轮完整交替对，**同步重算 `self._text_tokens`** 并与 `_zero_cache_degraded` 互斥；
  - **OpenClaw 式压缩前自动 Flush**：估算总 prompt token 时计入固定开销（system + 冻结快照 + tools + 3 帧估算）+ `_text_tokens`；超过软阈值（默认 `24,000` tok 或 `>= 28` 轮）时注入 1 轮有界 Flush 提醒让模型沉淀记忆，**无论模型是否调用 `memory_write` 均确定性执行 `compact_strict`**，绝不陷入反复触发死循环。

---

### 2.3 四层本地伙伴记忆系统（`packages/brain/lingpaw/core/memory/`，闭环 `P1-3`、`P2-3`、`P2-4`）

#### 2.3.1 目录布局与软上限契约（默认 `~/.lingpaw/memory/`）
```text
~/.lingpaw/memory/
├── SOUL.md                  # L3：桌宠人格与安全底线（严格只读；首次启动自动生成默认白盒模板）
├── USER.md                  # L3：主人画像与偏好（软上限 2,500 字符；超限返回明确错误提示模型精简重写）
├── MEMORY.md                # L2：精选长期记忆（软上限 4,000 字符；会话启动冻结注入保 KV 缓存）
├── wiki/<slug>.md           # L2：模型自维护应用/游戏知识页（单页软上限 12,000 字符）
├── skills/<slug>/SKILL.md   # L2：可复用操作流程卡（启动仅列名称，<=20 条/总名 <=600 字符，按需加载）
├── logs/YYYY-MM-DD.md       # L1：追加式每日与对局情景日志（读取支持 offset/max_chars）
└── index.sqlite             # L1：SQLite FTS5 (tokenize='trigram') 派生索引（WAL + busy_timeout=5000）
```

#### 2.3.2 安全、路径守卫与中文 FTS5 索引（闭环 `P1-3`）
- **Windows 强路径守卫（`core/memory/sanitizer.py`）**：
  - 逐组件拒绝 `..`、任何含 `:`（阻断 ADS 如 `SOUL.md::$DATA`）、尾随空格或尾随 `.`（阻断 `SOUL.MD ` 绕过覆盖 `SOUL.md`！）、Windows 保留设备名（`CON`/`PRN`/`AUX`/`NUL`/`COM1-9`/`LPT1-9`）；
  - 逐级目录检查 `is_symlink()` 并拒绝任何符号链接；
  - 目标白名单仅允许精确匹配：`USER.md`、`MEMORY.md`、`wiki/<valid_slug>.md`、`skills/<valid_slug>/SKILL.md`、`logs/YYYY-MM-DD.md`；再用 `os.path.normcase(os.path.normpath(...))` 与 `SOUL.md` 规范路径比对，命中即硬返 `ToolResult(ok=False, code="soul_readonly")`；
  - 全部写入均经 `redact_text(..., secrets)` 脱敏 + 通用 Prompt Injection 指令剥离，并采用同目录临时文件 `os.replace` 原子写盘。
- **SQLite FTS5 `trigram` 索引（`core/memory/index.py`）**：
  - `docs_meta(id INTEGER PRIMARY KEY, doc_path TEXT UNIQUE, layer TEXT, mtime_ns INTEGER, size_bytes INTEGER, title TEXT, body TEXT)` 与 `docs_fts USING fts5(title, body, content='docs_meta', content_rowid='id', tokenize='trigram')`（按 `rowid` O(1) 增删改）；
  - 开启 `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;` 并以线程写锁串行化写操作；
  - **FTS5 查询安全转义**：去除控制字符后，长度 `>= 3` 的查询切词后每个词元以双引号包裹（内部 `"` 翻倍为 `""`），避免 `-`/`*`/`OR`/`NOT`/`NEAR` 触发 `OperationalError`；查询长度 `1–2` 字符或捕获 `OperationalError` 时自动降级参数化 `LIKE`（转义 `%`/`_`/`\`）；
  - 启动时增量扫描 Markdown：跳过 symlink，同步新增/修改/已删除文件；若 `index.sqlite` 损坏则记录告警并从 Markdown 零损重建。
- **可插拔接口（`core/memory/backend.py`）**：定义 `MemoryBackend` 协议，默认 `LocalLayeredMemoryBackend`，预留外部 `TencentDB-Agent-Memory` Proxy 适配位。

---

### 2.4 自主联网检索与隔离浏览器通道（闭环 `P0-4`、`P1-4`）

1. **后台静默通道（`core/tools/web_research.py`）**：
   - **`MagpieMcpSearchClient`**：
     - 复用共享 `core/runtime/win32_job.py` 的 `Win32JobObject`（`KILL_ON_JOB_CLOSE`）拉起 `magpie mcp search`（`.exe` 直启、`.cmd`/`.bat` 经 `cmd.exe /c` 包装）；
     - `asyncio.create_subprocess_exec(..., limit=2 * 1024 * 1024, stderr=asyncio.subprocess.DEVNULL)` 防 >64KiB 页面 `LimitOverrunError` 与 stderr 管道写满死锁；
     - 以 `asyncio.Lock` 串行化单进程 JSON-RPC `id` 读写，握手校验 `initialize` `protocolVersion`；单次调用硬超时 `15.0s`，**超时立刻强杀 JobObject 并至多自动重建 1 次**防迟到响应污染流；挂载 `stop_signal` 回调实现 `<50ms` 强杀回收；
   - **`AnySearchHttpClient`（可选兜底）**：按 `.env` 中 `ANY_SEARCH_API_KEY` + `ANY_SEARCH_BASE_URL` 启用（自动继承代理）；全部联网结果经 `UntrustedWebSanitizer` 清洗、脱敏、截断 `<=4000` 字符并包裹 `<untrusted_web_evidence source="...">`。
2. **前台隔离真实浏览器通道（`cartridges/windows_desktop/browser_tool.py`，闭环 `P0-4`）**：
   - 仅当会话授权 `allow_research_browser=True` 且模型显式调用 `open_browser(url_or_query)` 时启动；
   - **每会话专属临时隔离目录**：创建 `~/.lingpaw/browser-profiles/session-<grant_short_id>/`，以 `msedge.exe`/`chrome.exe --user-data-dir=<session_dir> --no-first-run --no-default-browser-check --new-window <url>` 启动并绑定 `Win32JobObject`（`KILL_ON_JOB_CLOSE`）；会话结束或急停时**一律终止 JobObject 并清理临时目录**（彻底根除 Edge/Chrome 复用已有进程导致 PID 失效的问题，且 100% 保证零个人 Cookie/登录态）；
   - **动态辅助窗口授权模型**：保持 `TaskScopeGrant` 冻结不变；在 `TaskScopeGrantManager` 维护会话级 `_aux_windows: dict[str, set[tuple[int, int]]]`（`grant_id -> {(hwnd, pid)}`，停机/吊销/换代自动清空）；仅当枚举到的顶层窗口同时满足 `GetWindowThreadProcessId(hwnd) == pid` **且**该进程命令行包含当前会话隔离目录 `--user-data-dir=<session_dir>` 时才允许登记；
   - 扩展 `grant_manager.validate(grant_id, *, window_title=None, hwnd=None, pid=None, workspace_path=None)`、`DesktopSafetyGuard.evaluate`、`CoreSafetyRuntime.physical_input`、`v3_bootstrap.acquire_physical_lease` 与 `_check_live_window`：主目标走精确标题白名单，辅助隔离浏览器走 `(hwnd, pid)` 白名单（免疫导航标题变化！）；
   - `switch_window("browser" | "primary")` 调用 `transport.bind_target(hwnd)` 并清空视觉帧环与 `geometry_token`。

---

### 2.5 纯按键严格急停（`Ctrl+F12`）、单一守卫与真钱硬停（闭环 `P0-1`、`P0-5`、`P0-6`、`P1-1`）

| 模块 | v4.0-final 精确改造契约 |
| :--- | :--- |
| **`safety/native_input_guard.py`** | 主热键改为 **`Ctrl+F12`**（`MOD_CONTROL \| MOD_NOREPEAT, VK_F12`），可配置；占用时告警并回退 **`Ctrl+Alt+Pause`**；`manual` 绝不注册鼠标位移 `WM_INPUT` 监听，仅由独立消息泵监听 `WM_HOTKEY`（`<50ms` 无锁置位 `StopSignal`） |
| **`core/safety/physical_lease.py`** | `PhysicalInputLeaseManager` 新增 `escalate_to_strict: bool = False`（**默认 `False`**）：`manual` 下保留单主互斥、会话代数围栏与停机即刻失效，**不切 `strict` 鼠标接管，不启无意义的 `0.30s` 尾窗 Timer**；显式 `takeover_mode="strict"` 或 `escalate_to_strict=True` 时完整保留原有 `strict` 行为与单测覆盖 |
| **`core/runtime/core_runtime.py`** | 仅在 `takeover_mode == "strict"` 或 `escalate_to_strict=True` 时创建/启动第二个 `strict_guard` 线程；`authorize()` 与 `physical_input()` 在 `manual` 默认下强校验 **`self.input_guard.is_running and self.input_guard.active_escape_hotkey is not None`**（双热键全失败则 fail-closed 拒放行物理输入，除非显式传 `allow_stop_button_only=True`）；`physical_input()` 支持传 `hwnd`/`pid` 校验隔离浏览器辅助白名单；同步更新 `v3_bootstrap.acquire_physical_lease` 与 `ws_server.has_active_core_or_task_session` |
| **`server/ws_server.py`（闭环 `P0-1`）** | `create_v3_app()` 创建兼容 v1 `BrainRuntime` 时强制共享 `stop_signal=core_runtime.stop_signal` 且不启动第二个重复 `NativeInputGuard`（全进程唯一热键守卫直连 `core_runtime.stop_signal`）；`ws_server.main()` 改用 `create_v3_app(..., manage_runtime_lifecycle=True)` 启动完整 v3 生命周期 |
| **`<50ms` 全链路取消（闭环 `P0-5`）** | `UnifiedGeneralAgent`、`MagpieMcpSearchClient`、`IsolatedBrowserController`、`ScreenTransport.release_all()` 均挂载 `core_runtime.stop_signal` 回调；任何来源触发 `StopSignal`（`Ctrl+F12` / STOP 钮 / WS 断连 / 心跳超时 / 真钱或 UAC 硬停）均在 `<50ms` 内 via `call_soon_threadsafe` 取消在途 LLM HTTP task、强杀搜索/浏览器 JobObject 并释放所有按键与触点 |
| **统一真钱支付硬停（闭环 `P0-6`）** | 在 `cartridges/windows_desktop/safety_rules.py` 定义唯一权威 `REAL_MONEY_PAYMENT_HARD_STOP_PATTERN`：`微信支付\|支付宝\|扫码支付\|扫一扫付款\|确认付款\|立即支付\|确认支付\|去支付\|立即购买\|确认购买\|去购买\|收银台\|支付中心\|订单支付\|付款码\|免密支付\|自动续费\|付款密码\|支付密码\|银行卡\|实付\|应付金额\|提交订单\|确认订单\|人民币充值\|点券充值\|钻石充值\|\d+(?:\.\d{1,2})?\s*元\|(?:¥\|￥)\s*\d+(?:\.\d{1,2})?\|\b(?:checkout\|place\s+order\|pay\s+now\|credit\s+card\|alipay\|wechat\s+pay)\b`（**不匹配裸词 `购买`，零游戏词放行“购买经验”等虚拟币按钮，同时严拦真钱 CTA**）；同步扩展 `NEGATED_PAYMENT_MENTION_PATTERN` 覆盖全部新短语；在 `DesktopSafetyGuard.evaluate()`（UAC 之后）与 `UnifiedGeneralAgent` 统一接入为 **`hard_stop=True`**，再将 `SENSITIVE_LABEL_PATTERN` 聚焦于不可逆桌面操作（发消息/删文件/清空/卸载/格式化/转账/密码框 `ConfirmGate`） |

---

## 3. Phase B：右下角紧凑折叠桌宠与 `/v2/control` 端到端联动（闭环 `P1-7`、`P1-10`、`P2-7`、`P2-8`）

### 3.1 右下角锚定、向左上展开与交互修补（`apps/desktop-stage/`）
- **窗口尺寸与右下角锚定（`src/main.js`）**：
  - 导出保留旧常量兼容名并新增：`COMPACT_WIDTH = 148`, `COMPACT_HEIGHT = 164`（默认启动形态）、`EXPANDED_WIDTH = 540`, `EXPANDED_HEIGHT = 236`、`CONFIRM_HEIGHT = 340`、`BOTTOM_RIGHT_MARGIN = 16`；
  - 默认初始位置：若无有效持久化记录，取 `screen.getPrimaryDisplay().workArea` 计算 `x = area.x + area.width - width - 16`、`y = area.y + area.height - height - 16`（避开任务栏、绝不居中挡游戏）；
  - **右下角钉住向左上展开（多屏安全）**：`syncSize()` 始终基于 **`screen.getDisplayMatching(bounds).workArea`**（单测/无匹配时回退主屏）保持 `(anchorRight, anchorBottom)` 不变，同时适配宽高双向变化并夹紧至 `workArea` 内，确认卡弹出时保证 **STOP** 按钮始终在视口内可见；
  - **位置持久化（`~/.lingpaw/stage-prefs.json`）**：拖拽结束后经临时文件原子替换写入 `{ anchorRightOffset, anchorBottomOffset, displayBounds }`；启动读取时做 Schema 校验与当前所有显示器边界核对，文件损坏、权限失败或外接屏拔出时静默回退主屏右下角；
  - 保留 `setContentProtection(true)`（仅 `pet` 与 `overlay` 两窗，保持 `stage-security.test.js` 断言）、`sandbox: true`、`contextIsolation: true`、`nodeIntegration: false`。
- **渲染层与 IPC 补齐（`renderer.html` / `renderer.js` / `preload.js` / `brain-client-v2.js`）**：
  - `renderer.html`：紧凑态萌宠点击/展开区与微型 STOP 钮显式加 **`-webkit-app-region: no-drag`**，保留顶部独立小拖拽柄（防止点击展开被拖拽吞掉）；同步重构 CSS 适配 `148×164` 紧凑萌宠 + 上方飘浮思考/学习短气泡与 `540×236` 展开态；
  - `preload.js` & `main.js`：补齐 `setStageExpanded(bool)` 与通用 `grantTaskScope({ policy, label, allowed_windows })` / 带 `match_label` 参数的 `grantSingleMatch(label)` IPC；
  - `renderer.js` & `brain-client-v2.js`：默认热键兜底文本改为 **`Ctrl+F12`**；清除 `"jcc_standard"` 硬编码默认值，改用通用 `"session_authorized"` / 窗口授权入口。

### 3.2 Brain `/v2/control` 非阻塞托管与单任务槽（`server/ws_server.py` & `core/runtime/v3_bootstrap.py`，闭环 `P0-1`、`P0-2`、`P1-7`）
- **保持 `protocol/lingpaw-protocol.v2.json` 零破坏**：`heartbeat_timeout_ms` 保持 `2500` 不变，`state_update.thought_pill` 严格截断 `<=80` 字符、`active_batch <= 64`、`escape_hotkey <= 32`、`task_progress.summary <= 512`。
- **单任务状态机与非阻塞调度**：
  - `V3RuntimeBundle` 持有单一 `GeneralAgentRunner` 槽位（状态 `idle | running | cancelling`）：收到 `user_text_command` 时**绝不 `await` 整个任务**，若已有任务运行返回明确 `agent_busy` 提示（防止并发争用 grant 与物理键鼠），否则 `asyncio.create_task` 立刻返回，保证 `/v2/control` 接收循环在 `<5ms` 内继续响应 1s 心跳与 `<50ms` STOP；
  - `GeneralAgentRunner` 通过回调实时向 `_V2ControlHub` 推送 `broadcast_state(thought_pill=...)`、`broadcast_task_progress(...)` 与 `broadcast_action_event(...)`；
  - 若 WS 托管期间命中密码框或高危不可逆桌面操作（非真钱硬停类），直接复用 `CoreSafetyRuntime.confirm_gate` 弹出桌宠确认卡（仅 `ui_click`/`physical_key` 可放行，严禁语音放行）。

---

## 4. 完整变更文件与受影响单测矩阵（闭环 `P1-8`、`P2-1`）

### 4.1 Phase A.0（前置小样本网关实测探针，0 物理点击）
- 新增 `packages/brain/lingpaw/probes/v4_gateway_probe.py`（硬上限 `<= 6` 次调用，仅实测 `auto/kimi-k3.2-flash` 与 `auto/deepseek-v4.1-flash` 对 3 帧图 + 14 tools + `reasoning_effort="medium"` + `max_tokens=4096` + 纯文本 `role:"tool"` + 紧随临时 `user` `zoom_inspect` 图的 200 OK 与 `finish_reason != "length"` 实证，报告脱敏落盘 `captures/v4_probe/gateway_probe.json`）。

### 4.2 Phase A（核心智力、工具环、四层记忆、`Ctrl+F12`、纯传输层）
- **删除**：`packages/brain/lingpaw/cartridges/doudizhu/{models,solver,templates_data,vision}.py`
- **新增**：
  - `packages/brain/lingpaw/core/runtime/win32_job.py`（共享 `Win32JobObject`）
  - `packages/brain/lingpaw/core/runtime/transport.py`（`ScreenTransport` / `TransportFrame`）
  - `packages/brain/lingpaw/drivers/mumu_transport.py`（`MuMuEmulatorTransport`）
  - `packages/brain/lingpaw/cartridges/windows_desktop/transport.py`（`WindowsDesktopTransport` + 智能光标礼让）
  - `packages/brain/lingpaw/cartridges/windows_desktop/browser_tool.py`（会话临时隔离 Edge/Chrome 窗 + PID/命令行绑定）
  - `packages/brain/lingpaw/core/memory/{__init__,backend,index,local_store,sanitizer}.py`
  - `packages/brain/lingpaw/core/tools/{__init__,web_research}.py`（`MagpieMcpSearchClient` + `AnySearchHttpClient` + `UntrustedWebSanitizer`）
  - `packages/brain/lingpaw/core/orchestrator/general_agent.py`（`UnifiedGeneralAgent` + 双层工具环 + `zoom_inspect` + Pre-Compaction Flush）
  - 新增单测：`packages/brain/tests/test_v4_{layered_memory,general_agent,transport_and_hotkey,web_and_browser}.py`
- **修改**：
  - `packages/brain/lingpaw/drivers/{mumu_ipc,mumu_probe}.py`（成为权威实现）与 `cartridges/jcc_s19/{mumu_ipc,mumu_probe}.py`（兼容垫片）
  - `packages/brain/lingpaw/cartridges/acp_coding/job_object.py`（兼容再导出 `core/runtime/win32_job.py`）
  - `packages/brain/lingpaw/config.py` & `.env.example`
  - `packages/brain/lingpaw/safety/native_input_guard.py`（`Ctrl+F12`）
  - `packages/brain/lingpaw/core/safety/{__init__,physical_lease,grants}.py`、`core/runtime/core_runtime.py`
  - `packages/brain/lingpaw/core/orchestrator/{__init__,ledger}.py`
  - `packages/brain/lingpaw/cartridges/windows_desktop/{pointer_fallback,safety_rules,live_runner}.py`（`live_runner.py` 保留必要兼容符号再导出防大面积断链，主流程切至 `UnifiedGeneralAgent`）
- **显式同步更新的既有 Python 单测**：
  - `packages/brain/tests/test_v2_safety_physics.py`（`Ctrl+F12`）
  - `packages/brain/tests/test_native_input_guard.py`（回归确认）
  - `packages/brain/tests/test_v3_protocol_and_grants.py`、`test_v3_integration_e2e.py`、`test_v3_windows_desktop.py`、`test_v3_server_e2e.py`（适配默认 `escalate_to_strict=False`、辅助窗口白名单与真钱硬停，保留显式 `strict` 覆盖用例）
  - `packages/brain/tests/test_v3_dual_brain_loop.py`、`test_v3_hot_frame_and_ledger.py`、`test_v3_cartridge_isolation.py`（适配新真钱正反测试、`compact_strict`、`mumu_ipc`/`mumu_probe` 身份校验及废弃副脑迁移）

### 4.3 Phase B（右下角紧凑桌宠与 `/v2/control` 端到端联动）
- **修改**：
  - `packages/brain/lingpaw/core/runtime/v3_bootstrap.py` & `packages/brain/lingpaw/server/ws_server.py`（单一 `StopSignal`/`NativeInputGuard`、单任务槽非阻塞调度、`main()` 切 v3、气泡/进度流桥接）
  - `apps/desktop-stage/src/{main,preload,renderer,brain-client-v2}.js` & `apps/desktop-stage/src/renderer.html`
- **测试更新与新增**：
  - `apps/desktop-stage/test/{stage-security,brain-client,brain-client-v2,cross-process-v2}.test.js` 及新增右下角锚定/向左上展开/位置持久化单测

---

## 5. 分阶段量化退出门禁与真通用性验收标准

### 5.0 Phase A.0 网关兼容性前置门禁（开写 `general_agent.py` 前实测）
- `uv run python -m lingpaw.probes.v4_gateway_probe`（`<= 6` 次真实调用，0 OS 注入）：验证 `auto/kimi-k3.2-flash`（及 `auto/deepseek-v4.1-flash`）在 3 帧 + 14 tools + `reasoning_effort="medium"` + `max_tokens=4096` + 纯文本 `role:"tool"` + 临时 `user` `zoom_inspect` 图下 **HTTP 200、有效 `tool_calls`、`finish_reason != "length"`**。

### 5.1 全仓离线门禁（Phase A 与 Phase B 均须 100% 通过）
```pwsh
cd F:\ProGram\LingPaw\packages\brain
uv run pytest -q
uv run pytest -q
uv run ruff check .
uv run mypy --strict lingpaw

cd F:\ProGram\LingPaw
$targets = @(
  "packages/brain/lingpaw/core",
  "packages/brain/lingpaw/cartridges/windows_desktop",
  "packages/brain/lingpaw/drivers/mumu_ipc.py",
  "packages/brain/lingpaw/drivers/mumu_probe.py",
  "packages/brain/lingpaw/drivers/mumu_transport.py"
)
foreach ($p in $targets) { if (-not (Test-Path $p)) { throw "Missing gate target: $p" } }
rg -i "doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯" @targets
# 必须 exit 1 (0 hits)

cd F:\ProGram\LingPaw\apps\desktop-stage
pnpm test

git -C F:\ProGram\LingPaw diff --check
```

### 5.2 Phase A + B 真机“跨场景零改动”终验矩阵（`ADR-013` 转 `Accepted` 前置）
使用**完全同一套零改动代码与系统提示词**，实测 `>= 2` 个不同真实场景：

| 验收维度 | 量化通过标准 |
| :--- | :--- |
| **场景 1（原生桌面实时博弈，如腾讯斗地主）** | 零规则/零像素模板下通过 `1280` 标尺 + 2–3 帧对照 + `zoom_inspect` 全局刻度自主判断局势、阵营关系与拆牌权衡；局内/局末自动沉淀经验至 `~/.lingpaw/memory/wiki/` 与 `logs/` |
| **场景 2（跨载体/未见场景：MuMu 金铲铲或桌面多步任务）** | 零改动代码切换至 `MuMuEmulatorTransport`（或未见桌面任务）：“购买经验”等虚拟币按钮 **0 误硬停**，真实资金页（`立即购买`/`确认付款`/`¥`/`收银台`）**100% 硬停**；遇陌生机制自主调用 `magpie mcp search`（或会话临时隔离浏览器）查攻略并写入 `wiki/`；MuMu 全程不动宿主机鼠标 |
| **持续学习与记忆安全验证** | `~/.lingpaw/memory/SOUL.md` 100% 未被篡改（防尾随空格/ADS/symlink）；`USER.md`/`MEMORY.md`/`wiki/`/`logs/` 含脱敏沉淀内容；新开会话重启后 `memory_search` 与启动冻结快照可准确召回上局知识 |
| **零鼠标误中断 + `Ctrl+F12` `<50ms` 全链路急停** | 运行中（含物理点击/拖拽瞬间）任意移动宿主机鼠标 **0 误中断**；原生窗口批内未动鼠标自动归位、用户移动鼠标绝不抢回；WS 托管与 CLI 模式下按下 **`Ctrl+F12`** 或点桌宠 **STOP** 均在 **`< 50 ms`** 内取消在途 LLM/搜索/浏览器并释放全部按键与触点（残留 `= 0`） |
| **右下角紧凑桌宠** | 启动自动落位主屏右下角任务栏上方（`~148×164`），**0 遮挡游戏主操作区**；点击萌宠向左上展开不越界且拖拽柄可用；重启保持自定义位置；`setContentProtection(true)` 防自截屏实证通过 |
