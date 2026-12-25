# LingPaw（灵爪）v3.3 通用桌面快慢双脑运行时实施方案（三方终审合并定稿版）

> **文档状态**：`v3.3-final · 三方终审合并定稿版（OWNER SIGNED OFF，已闭环 Claude Code max 独立复核 4 P0 / 8 P1 / 6 P2 + 历史 V3-01~04 / R-DB-01~05 / Q1~Q5 / Impl-01~03，放行进入 Stage 0 & Stage 1）`（2026-12-24）
> **复核演进链**：
> - 一轮外部复核（2026-12-23）：[`docs/memory/handoffs/2026-12-23-v3.2-dual-brain-plan-review.md`](../memory/handoffs/2026-12-23-v3.2-dual-brain-plan-review.md)（`V3-01~04`、`R-DB-01~05`、`Q1~Q5`）
> - 二轮编码防呆（2026-12-23）：`Impl-01~03`
> - 三轮独立源码交叉复核（2026-12-24 · Claude Code `max` `task_f1287ee6c813`）与 Owner 拍板：[`docs/memory/handoffs/2026-12-24-v3.2-claude-review-and-v3.3-final.md`](../memory/handoffs/2026-12-24-v3.2-claude-review-and-v3.3-final.md)（`4 P0 / 8 P1 / 6 P2` 全部闭环合并）
> **适用范围**：通用 Windows 桌面视觉-PTC 实时循环（`lingpaw/core/` + `lingpaw/cartridges/windows_desktop/`），服务于任意用户授权桌面应用、浏览器与回合制/交互式 GUI 场景，**严禁引入任何单一游戏/应用硬编码**。
> **关联权威文档**：[`AGENTS.md`](../../AGENTS.md)、[`docs/adr/DECISIONS.md`](../adr/DECISIONS.md)（`ADR-002` / `ADR-007` / `ADR-008` / `ADR-009` / **`ADR-010 (Proposed)`** 底座 / **`ADR-011 (Proposed)`**）、[`docs/plans/phase2-v3-general-runtime-and-cartridge-plan.md`](phase2-v3-general-runtime-and-cartridge-plan.md)、[`docs/memory/STATUS.md`](../memory/STATUS.md)。
> **底座状态声明**：`ADR-010` 当前仍为 `Proposed`（待多屏异构 DPI 实机补验后转 `Accepted`）；经 Owner 确认，本方案以 `ADR-010 (Proposed)` 为安全与分层底座推进 `v3.3-final`，并同步以 `Proposed` 登记 [`ADR-011`](../adr/DECISIONS.md)。

---

## 0. 历次复核闭环追踪总表（源码逐行核验 + Owner 拍板）

### 0.1 既有 V3 代码库隐患与三轮复核修订（`V3-01 ~ V3-04`）

| 编号 | 级别 | 源码实证位置 | `v3.3-final` 最终收口方案 | 实施时机 |
| :--- | :---: | :--- | :--- | :---: |
| **V3-01** | **P0（原 P1）** | [`ledger.py:117-168`](../../packages/brain/lingpaw/core/orchestrator/ledger.py)：原输出 `[system, assistant, ..., user]`；原 `v3.2` 仅加 `append_turn` 不改 `build_request_messages` 仍会撞出 `user/user` | **已由 P0-1 根治**：`append_turn(assistant_summary, env_receipt)` 成对追加 `(assistant, user)`，且 **`build_request_messages()`** 在严格交替模式下将末尾 `user(env_receipt)`（或首轮 `user(anchor)`）与当前帧/提示合并为**同一条末尾 `user` 消息**；`self.messages` 保持纯 `str` 无 `image_url`；交替模式禁用 `append_receipt`/`record_cartridge_switch`/`compact_if_idle` | **Stage 1 必做** |
| **V3-02** | **P1** | [`ledger.py:107-108, 185-187`](../../packages/brain/lingpaw/core/orchestrator/ledger.py)：`_low_hits >= 5` 动态置 `_compact=True` 改写 `messages[0]`；[`test_v3_hot_frame_and_ledger.py:341-349`](../../packages/brain/tests/test_v3_hot_frame_and_ledger.py) 断言默认行为 | `PrefixLockedLedger.__init__` 增 `auto_compact_header: bool = True`（旧调用默认兼容），`v3.3` 显式传 `auto_compact_header=False`，永久锁死 `messages[0]` 且照常记 usage | **Stage 1 必做** |
| **V3-03** | **P1** | [`qwen_live.py:128-142` vs `164-177`](../../packages/brain/lingpaw/core/voice/qwen_live.py)：`/api-ws/v1/realtime` 分支 `session.update` 漏发 `tools` | 保持独立并行微任务（不阻塞桌面双脑，不破坏 11/11 实机绿灯）；需同步扩展 [`qwen_live_probe.py`](../../packages/brain/lingpaw/probes/qwen_live_probe.py) 的 `_perform_handshake(tools=...)`（默认 `None` 兼容旧测）、`ServerEventKind`/`parse_server_event` 解析 `function_call`、独立工具诱导测试轮与 `function_call_output` 收尾 | **独立微任务** |
| **V3-04** | **P1（原 P2）** | [`live_runner.py:424, 430`](../../packages/brain/lingpaw/cartridges/windows_desktop/live_runner.py) 及 [`pointer_fallback.py:90, 97`](../../packages/brain/lingpaw/cartridges/windows_desktop/pointer_fallback.py) 存在不可中断 `time.sleep`（最坏 `25+55=80ms` 超 `<50ms` 预算） | 全部工具内等待统一改为 `stop_signal.event.wait()`（唤醒即 `raise StopAbortedError("stop_requested")`）；**补全 `Win32SendInputDriver(stop_event=...)`**：`_move_cursor` 与 `hold` 均改走 `_interruptible_sleep()`，急停 `<5ms` 执行 `LEFTUP` 释放触点 | **Stage 1 必做** |

### 0.2 一/二轮设计缺口与开放问题（`R-DB-01 ~ R-DB-05`、`Q1 ~ Q5`、`Impl-01 ~ Impl-03`）最终裁决

| 编号 | 终审状态 | `v3.3-final` 锁定写法 | 对应章节 |
| :--- | :---: | :--- | :---: |
| **R-DB-01** | **已闭环** | `system_prompt_override` **完整替换** `self._compact_header` 与 `self._full_header`（**绝不**拼接 `_SIGNATURES` 中的未注册工具名 `list_controls`/`uia_invoke`），提示词只声明 `pointer_click`/`wait_ms`/`roi_changed`/`wait_until_change` | §2.4.3 |
| **R-DB-02** | **已闭环** | 由 P0-2 & P0-3 合并根治：废弃模型侧 `pixel` 模式，统一 `0..1000` 内容区坐标；`batch_state` + `abort_writes` 批内熔断；越界/遮挡/几何漂移/标题漂移全部返 `ToolResult(ok=False, code=...)` 不抛异常 | §2.3、§2.5.4 |
| **R-DB-03** | **已闭环** | 由 P1-3 补全：量化阈值 + 5 类严格互斥客观命名分类（去掉业务因果猜测词）+ 光标/前击/末击 `3×3` 掩码 + `±24px` `last_click_roi_mae` | §2.5.3 |
| **R-DB-04** | **已闭环** | 由 P1-2/P1-3 补全：禁止 `screen_summary` 入长期账本；`last_action_effect` 由宿主覆写；`TacticalMemo` 按 `source_captured_at_mono` 计 TTL（默认 `20s`，`idle_window_entered` `high` 收紧 `12s`），过期**直接丢弃不注入** | §2.4.2、§2.4.3 |
| **R-DB-05** | **已闭环** | 由 P1-4/P1-6 补全：`ctx.wait_until_change(timeout_ms=1500, **extra)` 参数严格校验、`batch_safe_deadline = max_wall_time_s - 0.20` 防触发全局 `ptc_tool_timeout`、超时返 `ToolResult(ok=False, code="timeout")`、几何或标题漂移返 `code="window_moved"` 并置 `abort_writes=True` | §2.5.4 |
| **Q1** | **已闭环** | 参数化 `canvas_size=1000\|1280`（默认 `1000`），模型只见内容区 `0..1000` 标尺，等比留白防拉伸、死区零网格线、标签画在内容区内沿；System 2 吃无留白无网格高清原图 | §2.3 |
| **Q2** | **已闭环** | 由 P0-4 补全：fail-closed 严格布尔解析；`interaction_ready` 非 `True` 时仅放行 `dismiss_modal` 且双重硬锁 `max_write_calls=1` + 闭包单击上限 | §2.5.1、§2.5.2 |
| **Q3** | **已闭环** | 由 P1-1 补全：`64×36` 灰度+Laplacian 边缘双通道、跨步持久化 `20` 帧/`4.0s` 滑窗、静默 `10` 帧/`2.0s` 自动移出 mask 并同步局部基线、面积分级防抖（`>=3` 格 `2` 帧，`1~2` 孤立格 `6` 帧 = `1.2s`） | §2.2 |
| **Q4** | **已闭环** | 由 P1-2 补全：默认自适应（`idle_window_entered` `high` / 其余 `medium`）+ `--advisor-effort high` 覆写；单飞优先级 `recovery_needed(3) > idle/session_start(2) > cadence(1)`；`recovery_min_interval_s=2.5` 覆写 `min_interval_s=6.0` | §2.4.1、§2.4.2 |
| **Q5** | **已闭环** | 由 P2-1 补全：`extract_cached_tokens()` 严格区分 `None` 与 `0`；仅连续 `>=3` 次显式 `0` 才切确定性双层纯文本降级（`<=600 tok`） | §2.4.3 |
| **Impl-01~03** | **已合并** | 已升级为 P0-1（`append_turn` + `build_request_messages` 合并尾部 `user`）、P0-3（`batch_state` + `abort_writes` + `_do_roi_changed` 纯 `bool`）、P1-1（`64×36` 双通道 + `20` 帧滑窗 + 面积分级防抖 + mask 自动恢复） | §2.2~§2.5 |

### 0.3 三轮复核（Claude Code `max`）4 P0 / 8 P1 / 6 P2 全量闭环矩阵

| 编号 | 级别 | 复核指出的核心缺陷 | `v3.3-final` 合并落盘方案 |
| :--- | :---: | :--- | :--- |
| **P0-1** | **P0** | `append_turn` 与 `build_request_messages` 脱节导致每步 `user/user` 连撞、旧接口混入破坏交替、图片块污染 `self.messages` | `append_turn(assistant_summary, env_receipt)` 成对追加 `(assistant, user)`；`build_request_messages()` 替换末尾 `user` 合并回执与当前帧；`self.messages` 恒为纯 `str`；交替模式禁用旧变更方法（§2.4.3） |
| **P0-2** | **P0** | 画布像素 vs `0..1000` 标尺双域二义、`norm_to_physical_xy` 分母 `width` 越出客户区 `right`、刻度 `content_h+14` 出界、旧测试 `pixel` 模式断言冲突 | 永久废弃模型侧 `pixel` 模式，唯一暴露内容区 `0..1000` 标尺；内部统一 `round(n*(W-1)/1000)` 与 `compute_roi_mae` 0px 对齐且绝不越出 `right-1`/`bottom-1`；刻度画在内容区内沿；显式更新 `test_v3_windows_desktop.py` 1 个废弃 `pixel` 用例（§2.3、§4.1） |
| **P0-3** | **P0** | `ToolResult(ok=False)` 在 `RestrictedPTCRunner` 不停批且 dict truthiness 为 `True`；越界/遮挡/移动抛异常被吞成 `tool_error`；`ctx.sleep_ms(10)` 撞 `50ms` 下限 | 不改共享 `HostToolProxy`/`RestrictedPTCRunner` 异常模型；每批闭包 `batch_state` + `abort_writes` 熔断（越界/遮挡/移动/标题漂移返 `ToolResult(ok=False, code=...)` + 置 `abort_writes=True`，0 额外 OS 点击）；`actual_clicks` 仅在 `driver.click()` 成功后追加；`_do_roi_changed` 固定纯 `bool`；统一 `ctx.wait_ms(ms)`（§2.5.4） |
| **P0-4** | **P0** | `bool("false")==True` fail-open 陷阱；`dismiss_modal` 豁口无点击次数上限；支付正则漏扫 `thought`/标题；`last_action_effect` 易采信自报 | `parse_actor_plan` 严格 `type(v) is bool` fail-closed；非 `True` 仅放行 `dismiss_modal` 且硬锁 `max_write_calls=1` + 闭包单击上限；支付/购买正则同步扫 `screen_summary`、`thought`、`preselected_items` 与实时 `frame.geometry.title`；`last_action_effect` 由宿主按客观差分覆写（§2.5.2） |
| **P1-1** | **P1** | `32×18` 纯灰度稀释小按钮、`1.2s` 窗漏屏蔽 1Hz 秒表、`oscillating_mask` 只进不出、基线未锚定观测帧、几何变化原地重置盲等 | 纯内存状态机 `VisualIdleGate`（不持 `capturer`、不喂心跳）、`64×36` 灰度+Laplacian 边缘双通道、基线锚定 System 1 观测帧 + 进管 `0ms` 多格预检、`20` 帧/`4.0s` 跨步滑窗 + 静默 `10` 帧/`2.0s` 自动移出 mask 并同步局部基线、面积分级防抖（`>=3` 格 `2` 帧，`1~2` 孤立格 `6` 帧 = `1.2s`）、几何变化立即返 `geometry_changed`（§2.2） |
| **P1-2** | **P1** | 14s `high` Memo 绕过 `max_step_lag=4`、协程内抓图错位、pending 无优先级、跨线程 `cancel` 不安全、`httpx` 30s<35s 与关闭顺序报错、System 1 `max_tokens=1000` 截断崩溃 | 不可变 `TriggerSnapshot`（不持 `capturer`）；按 `source_captured_at_mono` 计 TTL（默认 `20s`，`idle_window_entered` `high` 收紧 `12s`），过期直接丢弃；单飞优先级 `3>2>1`、`recovery_min_interval_s=2.5` 覆写 `6.0`；`loop.call_soon_threadsafe` 取消；`timeout=35.0` 显式传参；关停顺序 `advisor.aclose() -> httpx -> core_runtime.stop()`；System 1 `max_tokens=2000` + `parse_json_reply` 容错（§2.4.2、§2.5.1） |
| **P1-3** | **P1** | 双段差分缺阈值、互斥顺序与光标/前击残留掩码，`±1` 格排除误伤单控件 toggle，点击计数先 append 后校验 | 量化阈值 + 5 类严格互斥客观分类（`no_click_executed` / `unchanged` / `change_only_before_last_click` / `major_change_after_last_click` / `local_change_only`）+ 光标/前击/末击 `3×3` 掩码 + `±24px` `last_click_roi_mae`；`physical_click_count` 与 `actual_clicks` 仅真实 `driver.click()` 成功后递增（§2.5.3） |
| **P1-4** | **P1** | `ctx.wait_until_change` 撞 `8s` `max_wall_time_s` 会触发 `host_proxy.py:149` 全局急停 `ptc_tool_timeout` 吊销授权；参数无校验；超时 `ok=True` 误导脚本 | 内设 `batch_safe_deadline = batch_start_mono + max_wall_time_s - 0.20` 绝不触发 `ptc_tool_timeout`；`**extra` + 严格 `int` 校验返 `invalid_arguments`；超时统一返 `ToolResult(ok=False, code="timeout", data={"changed": False, ...})`；几何/标题漂移返 `window_moved` 并置 `abort_writes=True`（§2.5.4） |
| **P1-5** | **P1** | 门控自动喂狗掩盖主循环卡死；`manual` 模式非租约期 `Esc`/`>6px` 不停机；驱动内 `time.sleep` 吃掉 `<50ms` 预算 | **Owner 拍板选项 A**：`--takeover-mode manual|strict` 默认 `manual`（与 `ADR-007` 一致）；心跳仅由主循环进度监督者喂狗、`heartbeat_timeout_s=35.0`；非租约期依赖 `Ctrl+Shift+F12`/`Ctrl+Alt+Pause` + 心跳 + 支付/UAC 硬停，租约期+`0.30s` 尾窗自动激活 `strict` `<50ms` 接管；`Win32SendInputDriver` 补 `stop_event` 可中断按压（§3、§4.2） |
| **P1-6** | **P1** | 多线程并发访问无锁 `DesktopWindowCapturer` 踩踏 `_epoch_id`/`_last_geometry`；每次采样白做整图 JPEG 编码 | 外层唯一 `capture_lock` 串行互斥（`locked_capture`/`locked_validate`）；`capture(encode_jpeg=False)` 跳过 JPEG 压缩供门控/轮询/差分使用；P95 `>40ms` 自适应放宽轮询间隔（§2.2、§2.5.4） |
| **P1-7** | **P1** | 浏览器动态标题变化绕过冻结 `matched.title` 白名单；无重复无效批防重放；副作用取舍未明示 | 逐次校验实时 `frame.geometry.title` 与 `hwnd`（漂移未授权即 `window_title_not_allowed` + `abort_writes=True`）；`physical_input(grant_id, current_title)` 传实时标题；新增 `blocked_duplicate_noop_batch` 防重放；§3 明示不接阻塞式 `ConfirmGate` 取舍（§2.5.2、§3） |
| **P1-8** | **P1** | `20261223_180219/step_*.jpg` 全带红点十字与 `#k(x,y)` 剧透且为 JPEG Q85；“零耗豆”名不副实；DB-05 `16/41`、`3.5-5.0s` 不实；`uv run` 缺目录 | Stage 0 明确标注为**有界小样本低成本校准**（非“零耗豆”），前置重采无红点干净 PNG + `raw_manifest.json`（且 `live_runner` 同步保留 `step_XX_raw.png`）；勘误 DB-05（`noop=14/41`、`wait_ms>0=13/41`、`llm_ms` `2825.5–5267.0ms` 中位 `3754.4ms`）；Stage 1 全部 `uv run` 门禁注明在 `packages/brain/` 执行（§1.1、§4.2） |
| **P2-1** | **P2** | `cached_tokens` 未区分 `None` vs `0`；`prompt_tokens>=1024` 被图片架空；双层预算对中文低估 | `extract_cached_tokens()` 兼容 `prompt_tokens_details.cached_tokens` 与 `prompt_cache_hit_tokens`；仅连续 `>=3` 次显式 `0` 触发确定性双层文本降级（`[EarlierFacts 1..cut]` 拼入 `messages[1]` `user`，`<=700` 字符 + 近 `10` 步交替对，总历史 `<=600` tok；建议远期摘要按 `<=20` 步低频刷新保护剩余前缀缓存）（§2.4.3） |
| **P2-2** | **P2** | `system_prompt_override` 与 `_SIGNATURES` 拼接歧义 | 明确完整替换不含 `_SIGNATURES`，提示词仅声明 4 个已注册工具（§2.4.3） |
| **P2-3** | **P2** | 新增配置项与 `--model`/`--advisor-effort`/`--reasoning-effort` 优先级及 `.env.example` 未写全 | 补齐优先级规则与 `DESKTOP_ACTOR_MODEL` / `DESKTOP_ADVISOR_MODEL` / `DESKTOP_ADVISOR_EFFORT` / `DESKTOP_CANVAS_SIZE` 注释示例，`--reasoning-effort` help 补 `high`（§4.1） |
| **P2-4** | **P2** | `configure_logging()` 不覆盖 `trace.jsonl` 与 `print()` 脱敏 | 写文件与 stdout JSON 序列化后统一显式调用 `redact_text(text, settings.secret_values())`（§3） |
| **P2-5** | **P2** | `V3-03` 微任务漏列 `qwen_live_probe.py` 4 处改动与既有测兼容策略 | 补齐 `V3-03` 改动清单，默认 `tools=None` 兼容现有测试（§0.1、§4.1） |
| **P2-6** | **P2** | `ADR-010` 仍为 `Proposed`、`ADR-011` 登记时机偏晚、漏列 `capture.py`/`pointer_fallback.py`/`test_v3_windows_desktop.py` | 本轮已同步以 `Proposed` 追加 `ADR-011`（注明基于 `ADR-010 (Proposed)` 推进），§4.1 补齐完整文件清单（§4.1） |

---

## 1. 问题起源与本地实测前置证据

### 1.1 初版 41 步真机法医级复盘与数据勘误（`20261223_180219`）

2026-12-23 在 Windows 11 真机环境对微信小程序《腾讯斗地主》（DPI 144 / 150%，`1401×855`，纯 Canvas/WebGL 无 UIA 子控件）运行初版 [`live_runner.py`](../../packages/brain/lingpaw/cartridges/windows_desktop/live_runner.py)（`auto/kimi-k3.2-flash` + `--coord-mode pixel` + `ctx.roi_changed`），以零应用硬编码完整走完 41 步对局并停于结算页（`ok=true`，`stop_reason="goal_completed"`，`4m16s`，57 次点击，0 PTC 异常）。

逐帧复核 `trace.jsonl` 与源码后定位出 5 项通用架构根因（**已于 `v3.3-final` 按源码与实测数据完成 `DB-03` 与 `DB-05` 勘误**）：

| 编号 | 级别 | 实测证据（`20261223_180219`） | 通用工程根因 |
| :--- | :---: | :--- | :--- |
| **DB-01** | **P0** | `step_15/20/23/27/29` 共 5 次在对手回合误点多选区，预选中 `大王+A♣`、`双王`、`10♠10♥8♦`、`9♠7♦` | 缺少严格 fail-closed 操作就绪硬门禁 + 空闲期盲轮询 VLM |
| **DB-02** | **P0** | `step_21/24/28/30` 共 4/4 次未识别已抬起项，再点目标反而反向取消、提交错误组合（如想出对 10 实际出单 `8♦`） | 缺少选态强制盘点 + 缺少带光标/前击掩码的双段写后实测差分回执 |
| **DB-03** | **P0** | `step_15/20/27/29` 共 4/41 步出现坐标量级错位；**勘误**：`trace.jsonl` 记录的 `y=949/718` 是 `_to_norm` 转换后的 `0..1000` 归一化值，对应真实物理落点实为 `py≈811/614`（`round(949*855/1000)=811`、`round(718*855/1000)=614`） | **根因勘误**：`--coord-mode pixel` 下 `live_runner.py:57` 的 `"bottom-right is (1000,1000)"` 未被 `.replace("0..1000", ...)` 替换，提示词同时向模型声明两套矛盾坐标域；`v3.3` 通过彻底废弃模型侧 `pixel` 模式根除 |
| **DB-04** | **P1** | `step_17` 漏看更优多步拆牌、`step_22/31` 校验报错后恐慌放弃、`step_25..41` 连续 16 步错认剩余元素 | 绕开 `PrefixLockedLedger` 仅留 8 条截断摘要 + 单快模型同时扛定位与深推演过载 |
| **DB-05** | **P1** | **勘误（精确统计 `trace.jsonl` 41 行）**：`ptc_status == "noop"` 共 **`14/41`** 步（含第 41 步结算页 `goal_completed=True, wait_ms=0`）；顶层 **`wait_ms > 0` 空等步为 `13/41`**（`[4,6,7,10,12,18,25,32,34,36,37,38,40]`）；这 13 步的 **`llm_ms` 实测范围 `2825.5–5267.0 ms`、中位数 `3754.4 ms`**（取代旧版误写的 `16/41` 与 `3.5–5.0s`） | 缺少本地低成本双通道视觉变化门控 + 未命中前缀缓存 |

### 1.2 `auto/kimi-k3.2-flash` 三档思考本地实测数据（2026-12-23）

在 `step_17.jpg`（13 张牌关键局点，`prompt_tokens=892`，单图 JPEG Q80）上对本机 Magpie 网关实测：

| 思考档位 | HTTP | 总耗时 | `reasoning_tokens` | `completion_tokens` | 实测质量观察 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`effort="high"`** | `200` | **`13,959 ms`** | `1,177`（`3,844` 字符） | `1,450` | 主动读左上角记牌器剩余 `2` 与 `A`，评估单张风险并给出完整多轮收官规划 |
| **`effort="medium"`** | `200` | **`8,846 ms`** | `649`（`2,096` 字符） | `878` | 直接发现 `7-8-9-10-J` 顺子拆牌路线，显著减少散牌手数 |
| `effort="low"` | `200` | `3,591 ms` | `105` | `263` | 较快，但产出非法牌型建议（“三带二带 7 和 8”），证明浅思考不能单独扛全局策略 |
| `effort="auto"`（41 步实测） | `200` | `2.6–5.8 s`（空等 13 步中位 `3.75 s`） | — | — | 适合前台视觉定位与执行，但不宜同步承载深度多步推演 |

**工程结论**：将 **`high`（~14s）与 `medium`（~8.8s）** 放入严格只读的**后台异步 System 2 轨道**，配合按源帧采样时刻计龄的 TTL（默认 `20s`，`idle_window_entered` `high` 收紧至 `12s`），以 **0 ms 主循环阻塞** 为前台 System 1 提供有界保鲜战术便签。

---

## 2. 总体架构设计：通用快慢双脑视觉-PTC 运行时

坚持 `ADR-010 (Proposed)` 与 `ADR-011 (Proposed)` 物理隔离铁律：**`core/` 与 `cartridges/windows_desktop/` 严禁出现任何特定游戏或业务专属词**（门禁：`rg -i "doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯" packages/brain/lingpaw/core packages/brain/lingpaw/cartridges/windows_desktop` 必须 **0 命中**）。

```mermaid
flowchart TB
  subgraph SENSING["1. 本地低成本感知与 64×36 双通道门控 (capture_lock 串行 · encode_jpeg=False)"]
    CAP["DesktopWindowCapturer\n(DPI V2 PrintWindow + 遮挡校验 + Epoch + encode_jpeg 开关)"]
    LOCK["capture_lock (threading.Lock)\nlocked_capture / locked_validate 唯一访问入口"]
    GATE["VisualIdleGate (纯内存状态机 · 不持 capturer · 不喂心跳)\n64×36 灰度+边缘双通道 · 20 帧/4.0s 持久化滑窗 · 静默 10 帧/2.0s 自动移出 mask\n基线锚定观测帧 + 0ms 多格预检 + 面积分级防抖 + geometry_changed 即醒"]
    CANVAS["LetterboxCanvas (canvas_size=1000|1280 · 唯一 0..1000 内容区坐标域)\n等比留白防拉伸 · 死区零网格线 · 标签画内容区内沿 · round(n*(W-1)/1000)"]
  end

  subgraph MEMORY["2. 严格交替前缀账本与黑板 (core/orchestrator)"]
    LEDGER["PrefixLockedLedger (P0-1 / V3-02 / R-DB-01 / P2-1)\nsystem_prompt_override (完整替换无 _SIGNATURES) + auto_compact_header=False\nappend_turn(assistant_summary, env_receipt) + build_request_messages 合并末尾 user\nextract_cached_tokens 区分 None vs 0 (连续 >=3 次显式 0 切双层 <=600 tok)"]
    BB["TacticalBlackboard (线程安全快照)\nTacticalMemo (source_captured_at_mono TTL 20s / idle high 12s · 过期丢弃)"]
  end

  subgraph DUAL["3. 快慢双脑异步协同"]
    SNAP["TriggerSnapshot (不可变)\n源帧 JPEG + 冻结 step + source_captured_at_mono + geometry_token + 只读账本快照"]
    S2["System 2 · AsyncStrategicAdvisor (严格只读 · max_in_flight=1)\n优先级 recovery(3) > idle/start(2) > cadence(1) · recovery_min_interval_s=2.5\n无网格高清原图 · call_soon_threadsafe 取消 · 显式 timeout=35.0"]
    S1["System 1 · FastVisualActor (max_tokens=2000 · parse_json_reply 容错)\n输入: 严格交替 Ledger + 新鲜 Memo + LetterboxCanvas (0..1000)"]
  end

  subgraph SAFETY["4. Fail-Closed 硬门禁、批内熔断与双段差分"]
    AGATE["Host Interaction-Ready Gate (type(v) is bool fail-closed)\n非 True 仅放行 dismiss_modal (max_write_calls=1 + 闭包单击上限)\n扩展支付/购买正则扫 summary/thought/preselected/实时标题 + 防重放"]
    PTC["RestrictedPTCRunner (共享沙箱零改动 · 闭包 batch_state + abort_writes)\npointer_click(越界/遮挡/漂移返 ToolResult+熔断) / roi_changed(纯 bool)\nwait_ms(0..2000 可中断) / wait_until_change(safe_deadline=wall-0.20)"]
    CORE["CoreSafetyRuntime (--takeover-mode manual|strict 默认 manual)\nheartbeat_timeout_s=35.0 (主循环进度监督) · 实时标题 allowlist · StopSignal\nWin32SendInputDriver(stop_event=...) 可中断按压 (<5ms LEFTUP)"]
    DELTA["DualStageDeltaResult (5 类互斥客观分类 · 光标/前击/末击 3×3 掩码)\n±24px last_click_roi_mae · 宿主客观覆写 last_action_effect"]
  end

  CAP --> LOCK
  LOCK --> GATE
  LOCK --> CANVAS
  GATE -->|"ui_changed_stable / max_wait_timeout / geometry_changed"| CANVAS
  CANVAS --> S1
  LEDGER -->|"只读 objective_history_text"| SNAP
  SNAP -.->|"TriggerSnapshot (不持 capturer)"| S2
  S2 -->|"异步写回 (0ms 阻塞 S1)"| BB
  BB -->|"新鲜注入 / 过期丢弃"| S1
  S1 --> AGATE --> PTC --> CORE
  CORE --> DELTA --> LEDGER
  DELTA -.->|"recovery_needed (prio 3)"| SNAP
```

---

### 2.2 子系统 A：`64×36` 双通道纯内存视觉门控（`VisualIdleGate`，闭环 `Q3`、`Impl-03`、`P1-1`、`P1-5`、`P1-6`）

- **落点**：[`packages/brain/lingpaw/core/vision_cache/idle_gate.py`](../../packages/brain/lingpaw/core/vision_cache/idle_gate.py)。
- **架构与算法设计**：
  1. **纯内存状态机（不持 `capturer`、不启线程、不喂心跳）**：
     - 仅暴露 `begin_wait(baseline_bgr, *, now_mono, geometry_token)` 与 `observe(frame_bgr, *, now_mono, geometry_token) -> IdleGateObservation`（`decision: Literal["continue", "ui_changed_stable", "max_wait_timeout", "geometry_changed"]`）；
     - 外部同步辅助函数 `run_idle_wait(...)` 由 `live_runner.py` 通过 `asyncio.to_thread` 在工作线程调用（严禁在 asyncio 主事件循环线程调用同步 `stop_signal.event.wait`）；抓帧统一走 `capture_lock` 包装且传 **`encode_jpeg=False`**，记录 `capture_ms_samples`，若实测 P95 `> 40 ms` 则自适应放宽轮询间隔至 `max(poll_interval_s, p95_s * 2)`。
  2. **基线锚定 System 1 观测帧 + 进管 `0 ms` 多格预检**：
     - `begin_wait` 的基线帧强制取 **System 1 本次判定 `interaction_ready=false` 所看的原始观测帧 `frame.frame_bgr`**；
     - 首次采样（`is_first_poll`）即对比观测基线：若推理窗口期（实测 `2.8–5.3 s`）内已发生 **`>= 3` 格（`multi_cell_min_count=3`）** 的非振荡阶跃，**`0 ms` 立即返回 `"ui_changed_stable"`**；若仅 `1~2` 孤立小格变化，则进入常规滑窗防抖，防 `1 Hz` 秒表在推理期间跳 1 次就误唤醒。
  3. **`64×36` 灰度 + Laplacian 边缘双通道（`thumb_signature`）**：
     - 将 BGR/灰度帧转 `uint8` 灰度，先缩放到 `(160, 90)` 计算绝对 `Laplacian` 边缘（复用 `hot_frame_ring.py` 思路），再分别 `INTER_AREA` 缩放到 `(64, 36)` 叠成 `(2, 36, 64)` `float32` 特征（单格仅约 `22×24 px`，避免小按钮/细边框被灰度均值稀释）。
  4. **跨步持久化 `20` 帧/`4.0 s` 滑窗 + 静默 `2.0 s` 自动移出 mask**：
     - 滑窗历史跨步绑定 `geometry_token = (hwnd, client_rect, window_rect)`（仅当 `geometry_token` 改变时清空历史；相同 `geometry_token` 跨回合持续保留）；
     - 某格在近 `history_window=20` 次采样（`200 ms` 间隔下约 `4.0 s`）内相邻步差 `>= osc_jump_threshold (8.0)` 满 **`osc_min_jumps=3` 次**即加入 `oscillating_mask`（完整覆盖 `1 Hz` 秒表与 `0.5 Hz`/更快周期源）；
     - 维护每格连续静止计数 `quiet_counts`：已入 `oscillating_mask` 的格若连续 **`osc_recovery_quiet_polls=10` 帧（`2.0 s`）** 无显著跳动（`< 8.0`），**自动移出 `oscillating_mask` 并将基线对应格同步为当前值**（消除陈旧 `base_diff` 残差，确保曾短暂动画屏蔽的真实按钮恢复可唤醒能力）。
  5. **面积分级阶跃稳定防抖 + 双边界护栏 + 几何漂移即醒**：
     - 非振荡格显著阶跃：`base_max >= 14.0`（`base_diff_threshold`）或强单格 `base_gray >= 24.0 | base_edge >= 12.0`；区域内全部格相对上一帧 `step_max <= 3.0`（`settle_diff_threshold`）计为静止帧；
     - `>= 3` 格变化连续 **`2` 帧**（`~200 ms`）静止即唤醒；`1~2` 孤立小格要求连续 **`6` 帧（`1.2 s`）** 静止才唤醒（确保 `1 Hz` 秒表冷启动第 `1.0 s` 跳字清零计数，**冷启动 0 误唤醒**）；
     - `min_wakeup_interval_ms = 500.0`（冷却期内命中则记 `pending_wakeup=True` 延后至冷却结束立即触发，不吞变化）、`max_idle_wait_s = 4.5` 超时返回 `"max_wait_timeout"`；
     - **几何变化立即唤醒**：`observe()` 检测到 `geometry_token` 不一致时立即返回 **`"geometry_changed"`**（严禁原地重置基线继续盲等）。

---

### 2.3 子系统 B：单一 `0..1000` 内容区等比留白画布（`LetterboxCanvas`，闭环 `P0-2`、`Q1`、`R-DB-02`）

- **落点**：[`packages/brain/lingpaw/cartridges/windows_desktop/coord_canvas.py`](../../packages/brain/lingpaw/cartridges/windows_desktop/coord_canvas.py)。
- **核心铁律（彻底废弃模型侧 `pixel` 模式）**：
  1. **唯一坐标域**：桌面会话永久固定**内容区 `0..1000` 归一化整数坐标**。模型在提示词中永远只看到“内容区左上角 `(0,0)`、右下角 `(1000,1000)`”，从不接触画布像素 `x_c` 或 `content_w/content_h`。`--coord-mode` 若为兼容旧 CLI 保留，内部一律按 `norm`/`letterbox` 单一路径执行，彻底删除 `_to_norm` 的 `pixel` 分支与 `.replace("0..1000", ...)` 矛盾拼接逻辑。
  2. **等比缩放与无留白默认锁定（Stage 0 实测拍板；保留 `pad_to_square=True` 兼容选项）**：
     - 设物理帧 `W × H`、`canvas_size in (1000, 1280)`：
       `content_w = min(canvas_size, max(1, round(W * canvas_size / max(W, H))))`
       `content_h = min(canvas_size, max(1, round(H * canvas_size / max(W, H))))`（**禁用 `int(W * scale)` 浮点截断**）。
     - **Stage 0 实测锁定（2026-12-24，`captures/v32_stage0/stage0_report.json`，32 次真实 Magpie `auto/kimi-k3.2-flash` 调用）**：由于 Kimi 原生视觉先验会将 `0..1000` 映射到含黑边整图造成系统性缩放偏移（`1000_letterbox` `px_mean=112.38 px`，`1280_letterbox` `px_mean=67.96 px`），而 **`1280_unpadded`（`DEFAULT_CANVAS_SIZE = 1280`、`pad_to_square = False`）** 实现 `l2_mean=0.98`、**`px_mean=1.06 px`（`p95=2.24 px`，精度提升 `>100×`）**、`small_text=100%`（8/8）、`mean_tok=1011.5`（比 `1280_letterbox` 省 `24.5%` token）。因此默认锁定 `desktop_canvas_size=1280`、`desktop_pad_to_square=False`（等比缩放至长边 `1280`，直接贴满内容区零黑边）；**仍保留 `pad_to_square=True` 兼容模式**：开启时粘贴至左上角 `[0:content_h, 0:content_w]`，右/下死区填充 `#181818`（BGR `(24, 24, 24)`）。
     - **死区零网格线**：对 `step in range(50, 1000, 50)`，竖线 `gx = round(step * max(0, content_w - 1) / 1000)`、横线 `gy = round(step * max(0, content_h - 1) / 1000)`，严格仅在 `canvas[0:content_h, 0:content_w]` 上叠加半透明网格（`addWeighted 0.28/0.72`）。
     - **刻度画在内容区内沿（防正方形/竖屏出界）**：强线（`step % 100 == 0`）顶部标签 `y = min(14, max(10, content_h - 2))`，若 `content_h >= 40` 则底部标签画在 `y = max(14, content_h - 6)`，左侧标签 `x = 4, y = max(14, min(content_h - 4, gy + 4))`，**严禁画在 `content_h + 14`**；死区足够宽/高时仅用浅灰 `(150, 150, 150)` 印 `OUTSIDE TARGET WINDOW - DO NOT CLICK`。
     - System 2 专用图通过 `encode_clean_highres_jpeg(frame_bgr, max_width=1408, quality=85)` 生成**无留白、无网格高清原图**。
  3. **唯一映射公式（与 `compute_roi_mae` 逐像素 `0 px` 对齐，绝不越出 `right-1`/`bottom-1`）**：
     - `validate_norm_xy(nx, ny) -> tuple[int, int] | None`：严格要求 `type(nx) is int and type(ny) is int`（拒绝 `bool`/`float`/`str`/`None`）且 `0 <= nx <= 1000 and 0 <= ny <= 1000`，非法直接返 `None`（绝不夹紧）。
     - `norm_to_frame_px(nx, ny, frame_w, frame_h)`：`round(nx * max(0, frame_w - 1) / 1000)`、`round(ny * max(0, frame_h - 1) / 1000)`（夹紧 `[0, frame_w - 1] × [0, frame_h - 1]`），与 `capture.py:524` `compute_roi_mae` 误差 **`0 px`**。
     - `norm_to_client_physical_xy(nx, ny, client_rect)`：`(left + round(nx * (width - 1) / 1000), top + round(ny * (height - 1) / 1000))`，严格落在 `[left, right - 1] × [top, bottom - 1]`。不修改共享 `capture.norm_to_physical_xy` 以免波及既有测试/调用方。
     - `annotate_clicks(frame.frame_bgr, actual_norm_clicks)` 直接在原图上接收 `0..1000` norm 坐标绘制。

---

### 2.4 子系统 C：异步只读慢思考与严格交替前缀账本（闭环 `P0-1`、`P1-2`、`P2-1/2`、`R-DB-01/04`、`Q4/Q5`）

#### 2.4.1 双脑分工与自适应思考档位（`Q4`）

| 角色 | 默认模型 | 思考档位策略 | 权限边界 |
| :--- | :--- | :--- | :--- |
| **System 2（`AsyncStrategicAdvisor`）** | `auto/kimi-k3.2-flash` | **自适应（默认）**：`idle_window_entered` → **`high`**（~14s，TTL 收紧 `12s`）；`session_start` / `recovery_needed` / `continuous_app_cadence`（`>=3` 步）→ **`medium`**（~8.8s，TTL `20s`）；支持 `--advisor-effort high\|medium\|off` 覆写 | **100% 严格只读**（严禁导入 `cartridges/` 或接收 `driver`/`grant`/`lease`/`core_runtime`/`capturer`） |
| **System 1（`FastVisualActor`）** | `auto/kimi-k3.2-flash` | `--reasoning-effort` 默认 `"auto"`（help 补全 `high`） | 读严格交替 `PrefixLockedLedger` + 新鲜 `TacticalMemo` + `LetterboxCanvas`，输出 12 字段 JSON 与 PTC |

#### 2.4.2 不可变快照、TTL 保鲜、优先级单飞与安全生命周期（闭环 `P1-2`）

- **落点**：[`packages/brain/lingpaw/core/orchestrator/dual_brain.py`](../../packages/brain/lingpaw/core/orchestrator/dual_brain.py)。
- **不可变 `TriggerSnapshot`（不持 `capturer`）**：在创建后台 Task **之前**由主循环同步冻结：`reason`、`based_on_step`、`source_captured_at_mono = frame.captured_at_mono`、`geometry_token`、`image_jpeg_b64`（无网格高清原图字节）、`goal`、`window_title`、`objective_history_text`（来自与 System 1 共享的 `PrefixLockedLedger` 只读快照）。
- **`TacticalMemo` 严格按源帧证据计龄 + 过期直接丢弃**：
  - 保留 `memo_id`、`based_on_step`、`source_captured_at_mono`、`geometry_token`、`created_at_mono`（仅作遥测）、`trigger_reason`、`effort_used`、`elapsed_ms`、`ttl_s`、`max_step_lag=4`、`global_assessment`（`<=200 chars`）、`primary_plan`（`<=250 chars`）、`contingencies`/`avoid_traps`（各 `<=3` 条，每条 `<=120 chars`，解析硬截断）、`confidence`。
  - **注入门槛**：仅当 `now_mono - source_captured_at_mono <= ttl_s` **且** `current_step - based_on_step <= max_step_lag (4)` **且** `current_geometry_token == memo.geometry_token` 时才注入 System 1；否则**直接丢弃不注入**（绝不挂着 `STALE` 文本污染前台判断）。
  - **TTL 分级**：默认 `default_ttl_s = 20.0`；`idle_window_entered`（尤其 `effort=="high"` 时）收紧为 **`idle_high_ttl_s = 12.0`**，拦截 `14s` 迟到旧图便签统治新画面。
- **单飞优先级合并与最小间隔统一**：
  - `TRIGGER_PRIORITIES = {"recovery_needed": 3, "idle_window_entered": 2, "session_start": 2, "continuous_app_cadence": 1}`；
  - `max_in_flight = 1`，在途期间新触发仅当 `new_prio >= pending_prio`（同优先级取最新快照）时才覆写 `_pending`，确保例行 `continuous_app_cadence` **绝不能覆盖** `recovery_needed`；
  - 最小间隔：`min_interval_s = 6.0` 适用于常规 3 类触发，`recovery_min_interval_s = 2.5` 显式覆写 `6.0`。
- **线程安全取消、共享 `httpx` 超时与关闭顺序**：
  - `start()` 捕获运行中 `asyncio.get_running_loop()` 并向 `stop_signal.register_callback(self._on_stop)` 注册回调，`_on_stop` 体内**只做** `self._loop.call_soon_threadsafe(self._cancel_in_flight)`；
  - 每次 `client.post(..., timeout=self._timeout_s)` **显式传入 `timeout=35.0`**（覆盖外部共享 client 默认 `30.0s`）；外部注入 `client` 时 `aclose()` 绝不关闭它，仅关闭自建 `_owned_client`；
  - `except asyncio.CancelledError: raise` 原样放行；捕获 `(httpx.HTTPError, TimeoutError, json.JSONDecodeError, ValueError, ...)` 记录 `redact_text` 脱敏错误并返回 `None`，后台 Task 永不冒出未捕获异常；
  - 会话 `finally` 严格按顺序回收：**`await advisor.aclose()` → 关闭外部 `httpx.AsyncClient` → `await core_runtime.stop()`**（`close` 为 `aclose` 别名）。

#### 2.4.3 `PrefixLockedLedger` 严格交替与双层文本降级（闭环 `P0-1`、`V3-02`、`R-DB-01/04`、`P2-1/2`）

对 [`packages/brain/lingpaw/core/orchestrator/ledger.py`](../../packages/brain/lingpaw/core/orchestrator/ledger.py) 做最小向后兼容扩展（默认参数下行为 100% 不变，确保既有 `test_v3_hot_frame_and_ledger.py` 与 `test_v3_integration_e2e.py` 零改动全绿）：
1. **构造扩展**：
   ```python
   def __init__(
       self,
       cartridge_signatures: Sequence[str] = _SIGNATURES,
       *,
       usage_path: Path | None = None,
       system_prompt_override: str | None = None,
       user_anchor: str | None = None,
       auto_compact_header: bool = True,
       zero_cache_fallback_after: int = 3,
       recent_turn_window: int = 10,
   ) -> None:
   ```
   - `system_prompt_override is not None`：校验非空无图片 URI 后**完整替换** `self._compact_header` 与 `self._full_header`（**绝不**拼接 `_SIGNATURES`），`_compact = False`；
   - `user_anchor is not None`：激活 `self._strict_alternating = True`，保存初始锚点（为 `None` 时保留旧 `[system, *assistant]` 模式）；
   - `auto_compact_header=False`：保留 usage 累计与落盘，但永不将 `_compact` 置 `True`。
2. **`append_turn(assistant_summary, env_receipt)` 与 `build_request_messages()` 严格交替闭环**：
   - `append_turn` 仅在 `strict_alternating` 模式下可调，硬截断 `assistant_summary[:90]` 与 `env_receipt[:320]`（通过 `_receipt()` 禁图检查），成对追加 `(assistant, user)`；交替模式下调用旧 `append_receipt`/`record_cartridge_switch`/`compact_if_idle` 一律 `raise RuntimeError(...)`；
   - `self.messages` 在交替模式下**永远是纯 `str` `content` 列表且不含 `image_url`**：`[system(header), user(anchor), assistant(a1), user(u1), ..., assistant(aN), user(uN)]`；
   - **`build_request_messages(current_frame_b64, current_prompt)`** 在交替模式下：若 `messages[-1]["role"] == "user"`（首轮为 `user(anchor)`，后续为 `user(env_receipt_N)`），将 **`messages[-1]` 替换为合并后的单条 `user` 消息**（文本为 `f"{messages[-1]['content']}\n\n{current_prompt}"` + 可选 `image_url` 块），**彻底消灭 `user/user` 连撞**，全程严格满足 `roles[0]=="system"`、`roles[1]=="user"`、`roles[-1]=="user"` 且任意相邻角色不同；`[HostNote]` 仅拼接在瞬态 `current_prompt`，不写入历史。
3. **`extract_cached_tokens` / `record_gateway_usage` 与零缓存降级（闭环 `P2-1`）**：
   - `extract_cached_tokens(usage)` 依次读取 `usage["prompt_tokens_details"]["cached_tokens"]` 与 `usage["prompt_cache_hit_tokens"]`，严格返回 `int >= 0` 或 `None`（绝不把缺失当作 `0`）；
   - `record_gateway_usage(usage)`：仅当 `cached_tokens` 非 `None` 时调用 `record_usage` 并维护 `_zero_cache_streak`（显式 `0` 时 `+1`，`> 0` 时清零）；`cached_tokens is None` 时只累加 `_prompt_tokens`、**绝不触发降级**；
   - 仅连续 `>= 3` 次显式 `0` 时置 `zero_cache_degraded = True`，当回合数 `> recent_turn_window (10)` 时以纯确定性模板汇总前 `1..cut` 步（`<= 700` 字符，含步数与分类/拦截/越界计数）拼入 `messages[1]` `user` 锚点后：`f"{anchor}\n[EarlierFacts 1..{cut}] {summary}"`，保留近 `10` 步严格交替对（总历史估算 `<= 600` tok；实机高步数下建议远期摘要按每 `20` 步低频刷新以保护剩余前缀缓存）；
   - 暴露 `objective_history_text(max_recent=12)` 供 System 2 只读快照复用（严禁含主观 `screen_summary`）。

---

### 2.5 子系统 D：Fail-Closed 门禁、批内熔断、5 类双段差分与 `wait_until_change`

#### 2.5.1 System 1 严格 JSON 协议与解析容错（闭环 `P1-2`）

- System 1 输出字段：`screen_summary`（不入长期账本）、`interaction_ready`（bool）、`action_kind`（`"interact" | "dismiss_modal" | "wait"`）、`preselected_items`、`last_action_effect`（**由宿主按客观差分覆写，不信模型自报**）、`sensitive_or_payment`（bool）、`goal_completed`（bool）、`wait_ms`、`thought`、`self_check`、`ptc`；
- `max_tokens` 从 `1000` 提升至 **`2000`**（为 12 字段 JSON + `reasoning_effort="auto"` 留余量）；`parse_json_reply` 与字段提取必须用 `try ... except (ValueError, TypeError, KeyError, json.JSONDecodeError)` 保护，解析失败不执行点击、记 `ptc_status="plan_parse_error"` 并写客观回执，**连续 `2` 次解析失败安全停机报 `planner_output_invalid`**；`wait_ms` 非法回退 `0`。

#### 2.5.2 Fail-Closed 门禁、`dismiss_modal` 单击上限与支付/防重放（闭环 `P0-4`、`P1-7`）

- **`parse_actor_plan` 严格类型校验**：
  - `interaction_ready`：仅 `type(plan.get("interaction_ready")) is bool` 时采信，缺失或字符串（如 `"false"`）/数字一律按 **`False`** fail-closed；
  - `sensitive_or_payment`、`goal_completed`：仅 `plan.get(...) is True` 判真；
  - `action_kind`：限定 `{"interact", "dismiss_modal", "wait"}`；非法或缺失且 `interaction_ready is False` 时强制视为 `"wait"`；`interaction_ready is True` 且 `ptc` 非空须 `action_kind == "interact"` 才放行。
- **收窄豁免与 `dismiss_modal` 双重单击上限**：
  - `interaction_ready is True`：放行 `max_write_calls=6`；
  - `interaction_ready` 非 `True`：仅当 `action_kind == "dismiss_modal"` 且未命中敏感/支付硬停时放行，并通过 **`PTCQuotaConfig(max_write_calls=1, max_wall_time_s=8.0)` + `_do_click` 闭包单击计数上限**双重硬锁（第 1 次有效 `driver.click()` 成功后即置 `abort_writes=True`，写前越界同样熔断）；其余一律拦截（`ptc_status="blocked_not_ready"`，0 次 OS 点击）；连续 `2` 步拦截在下一轮瞬态提示附 1 行 `[HostNote]` 防死锁提醒。
- **扩展支付/购买硬停扫描范围**：同时扫描 `screen_summary`、`thought`、`preselected_items` 与当前实时窗口标题 **`frame.geometry.title`**，正则扩展通用交易词（`立即购买|确认订单|提交订单|去支付|付款|购买|转账|充值|checkout|place order|pay now` 等），命中即触发紧急停机 `payment_or_sensitive_screen` 并留存现场帧。
- **确定性防重放（`blocked_duplicate_noop_batch`）**：当上轮差分为 `unchanged` 或 `change_only_before_last_click` 时记录 `last_noop_click_signature`；若下轮在相同 `geometry_token` 且画面未实质变化时模型产出完全相同的点击坐标序列，宿主拦截本批（`ptc_status="blocked_duplicate_noop_batch"`，0 次 OS 点击）并注入 `[HostNote]`。

#### 2.5.3 双段写后 `250ms` 差分核验（5 类互斥客观分类，闭环 `R-DB-03`、`P1-3`）

- 在 `idle_gate.py` 中复用 `thumb_signature(64×36)` 导出 `DualStageDeltaResult` 与 `compute_dual_stage_delta(...)`（`core/` 零反向依赖 `cartridges/`）：
  - `frame_before_batch`：整批执行前基线（推荐首击前新鲜抓取，若复用观测帧须记录 `batch_baseline_age_ms`）；
  - `frame_before_last_click`：第 `>= 2` 次**通过全部守卫即将调用 `driver.click()`** 前抓拍覆盖保存（`roi_changed` 跳过与越界/遮挡拒绝绝不计入 `physical_click_count`）；
  - **干扰排除掩码**：`final_click_delta` 统一排除 `cursor_before_batch_norm`、`prev_click_norm`、`last_click_norm` 各自的 **`3×3` 邻域**（消除光标迁移与末击光晕）；`batch_delta` 保留完整变化（仅当 `cursor_before_batch_norm` 非空时排除起始光标 `3×3`）；同时记录末击点 `±24 px` 局部 **`last_click_roi_mae`** 防止掩码误杀单控件 toggle。
  - **量化阈值与严格自上而下 5 类互斥分类**：阈值 `MAJOR_CELLS = 6`、`MAJOR_MAE = 3.0`、`LOCAL_CELLS = 1`、`FINAL_QUIET_CELLS = 2`、`FINAL_QUIET_MAE = 1.5`：
    1. `physical_click_count == 0` → **`no_click_executed`**（是否 `recovery_needed` 取决于 `last_tool_error`）；
    2. `batch.sig_cells < 1` 且 `batch.full_mae < 1.5` → **`unchanged`**（`recovery_needed = True`）；
    3. `batch.sig_cells >= 6` 或 `batch.full_mae >= 3.0`：
       - 若 `physical_click_count >= 2` 且 `final.sig_cells <= 2` 且 `final.full_mae < 1.5` 且 `last_click_roi_mae < 3.0` → **`change_only_before_last_click`**（客观命名，`recovery_needed = True`）；
       - 否则 → **`major_change_after_last_click`**（正常跃迁，`recovery_needed = False`）；
    4. 其余 → **`local_change_only`**（单控件微变，`recovery_needed = False`）。
  - 紧凑单行客观回执：`ready=<0/1>; act=<kind>; clicks=<actual_norm_clicks>; ptc=<status>; err=<code>; d=<delta_class>; b=(cells,mae); f=(cells,mae); oob=<n>`。

#### 2.5.4 沙箱批次熔断、`roi_changed` 纯布尔与 `ctx.wait_until_change`（闭环 `P0-3`、`P1-4`、`V3-04`）

- **零改动共享沙箱**：不修改 `HostToolProxy` / `RestrictedPTCRunner` / `ToolResult` 异常模型；每批 `_execute_step_ptc` 新建闭包 `batch_state`（含 `actual_clicks`、`physical_click_count`、`oob_rejects`、`roi_read_errors`、`last_tool_error`、`abort_writes`）：
  - **`abort_writes` 熔断开关**：`_do_click` 入口先查 `abort_writes`，为 `True` 立即返回 `ToolResult(ok=False, code="batch_aborted_after_tool_error")`（0 次 OS 点击）；任何越界、遮挡、几何 epoch 失效、实时标题未授权漂移或租约失败均**不抛 `RuntimeError`**，统一返回具体 `ToolResult(ok=False, code=...)` 并置 **`abort_writes = True`**；
  - `actual_clicks` 与 `physical_click_count` **严格在 `driver.click()` 成功返回后**追加/递增；遇 `StopSignal` 直接 `raise StopAbortedError("stop_requested")`；
  - 宿主按 `last_tool_error` 判定 `ptc_status`（绝不只看 `ptc_res.ok`）；
  - **`_do_roi_changed` 固定返回纯 `bool`**：越界记 `oob_rejects` + `last_tool_error="out_of_content_bounds"` 后返回 `False`（绝不返回 dict 触发 truthiness 反转）；抓帧失败递增 `roi_read_errors` 后返回 `False`；
  - **统一睡眠原语 `ctx.wait_ms(ms)`**：校验 `type(ms) is int`、夹紧 `0..2000`（兼容单测 `ctx.wait_ms(10)`），使用 `stop_signal.event.wait()` 可秒断；不引导模型调用下限 `50ms` 的 `ctx.sleep_ms`。
- **`ctx.wait_until_change(timeout_ms: int = 1500, **extra)`**：
  - 严格参数校验：`extra` 非空、`type(timeout_ms) is not int`（拒 `bool`/`float`/`str`）或不在 `100..2000` → 返 `ToolResult(ok=False, code="invalid_arguments", data={"changed": False})`（0 等待、不抛 `TypeError`）；
  - **8s 墙钟预算自律**：`batch_safe_deadline = batch_start_mono + max_wall_time_s - 0.20`（预留 `200ms` 余量，**绝不触发 `host_proxy.py:149` 全局急停 `ptc_tool_timeout` 吊销授权**）；
  - 每 `100ms` 用 `stop_signal.event.wait` 轮询（经 `capture_lock` 且 `encode_jpeg=False`），每轮核验 `validate_geometry_epoch` 与实时标题：漂移/最小化立即返 `ToolResult(ok=False, code="window_moved", ...)` 并置 `abort_writes = True`；
  - 检测到 `>= 2` 个非掩码 `64×36` 格通道差 `>= 14.0` 返 `ToolResult(ok=True, code="changed", data={"changed": True, "elapsed_ms": ...})`；超时或贴近 `batch_safe_deadline` 统一返 **`ToolResult(ok=False, code="timeout", data={"changed": False, "elapsed_ms": ...})`**（对齐 `ptc_shadow_eval.py:2280`）。

---

## 3. 安全、合规与接管模式（Owner 拍板选项 A · Zero Compromise）

| 护栏项 | `v3.3-final` 严格保证 |
| :--- | :--- |
| **接管模式默认值（选项 A · 与 `ADR-007` 一致）** | 新增 CLI `--takeover-mode manual\|strict`，**默认 `manual`**：<br>• **非点击期（VLM 推理 / `VisualIdleGate` 空等）**：全局逃生热键 **`Ctrl+Shift+F12`**（占用回退 `Ctrl+Alt+Pause`）+ **`heartbeat_timeout_s=35.0`**（仅由主循环进度监督者 `main_loop_progress_counter` 增长时喂狗，**严禁门控自动喂狗**）+ 支付/购买/UAC 硬停；<br>• **物理点击期（`PhysicalInputLease` + `0.30s` 尾窗 `tail_settle_s`）**：自动激活 `strict` 鼠标位移 `> 6px`、键盘与物理 `Esc` `< 50ms` 接管；<br>• 传入 **`--takeover-mode strict`** 时全程随时激活 `Esc`/键鼠 `> 6px` 接管 |
| **驱动可中断按压（`V3-04`）** | `Win32SendInputDriver(stop_event=core_runtime.stop_signal.event)`：`_move_cursor` 与 `hold` 均改用 `_interruptible_sleep`；急停触发后若尚未按下直接放弃点击，按压中 `< 5ms` 执行 `LEFTUP`（0 粘键、0 残留触点） |
| **实时窗口标题与 `hwnd` 白名单** | 每次守卫、`physical_input(grant_id, current_title)` 及轮询均核验最新 `frame.geometry.title` 与 `hwnd`（**严禁只校验启动冻结的 `matched.title`**）；跳转至未授权标题即返 `window_title_not_allowed` 并置 `abort_writes=True` |
| **System 2 权限隔离** | `AsyncStrategicAdvisor` 严禁导入 `cartridges/` 或接收 `driver`/`grant`/`lease`/`core_runtime`/`capturer`；`mypy --strict` 保证零越权引用 |
| **支付/购买/UAC 硬停与副作用取舍** | `is_elevated` / UAC 标题与扩展支付/购买正则（扫 `screen_summary`、`thought`、`preselected_items` 与实时标题）一律硬停交人；**显式取舍声明**：为避免无人值守桌面会话因阻塞弹窗挂起，普通 `pointer_click` 维持 `idempotent_nav` 不挂阻塞式 `ConfirmGate`，而全部支付/购买/转账/订单类敏感动作一律硬停交人兜底 |
| **脱敏、缓存产物与 MIT 防火墙** | logging 经 `configure_logging()` 全局脱敏；**`trace.jsonl`、Telemetry JSON 与 `print()` 输出在序列化后显式调用 `redact_text(text, settings.secret_values())`**；运行截图（含 `step_XX_raw.png`）仅存 gitignored `captures/`；不新增第三方依赖 |

---

## 4. 精确变更清单与三阶段量化验收门禁

### 4.1 精确变更文件清单（YAGNI 最小化）

| 文件路径 | 变更类型 | 职责与配置优先级 |
| :--- | :---: | :--- |
| `packages/brain/lingpaw/core/orchestrator/ledger.py` | **微扩（向后兼容）** | `P0-1/V3-02/R-DB-01/P2-1/P2-2`：`extract_cached_tokens`、`system_prompt_override`（无 `_SIGNATURES`）、`user_anchor`、`auto_compact_header`、`append_turn(assistant_summary, env_receipt)`、`build_request_messages` 合并末尾 `user`、`record_gateway_usage` 区分 `None` vs `0`、确定性双层文本降级、`objective_history_text` |
| `packages/brain/lingpaw/core/vision_cache/idle_gate.py` | **新增** | `Q3/Impl-03/P1-1/P1-3`：`thumb_signature(64×36)` 纯内存 `VisualIdleGate`（`20` 帧/`4.0s` 跨步滑窗、`10` 帧/`2.0s` mask 恢复、面积分级防抖、几何变化即醒）、`run_idle_wait` 与 5 类互斥 `DualStageDeltaResult`/`compute_dual_stage_delta` |
| `packages/brain/lingpaw/core/orchestrator/dual_brain.py` | **新增** | `R-DB-04/Q4/P1-2`：`TriggerSnapshot`、`TacticalMemo`（`source_captured_at_mono` TTL `20s`/`12s`、过期丢弃）、`TacticalBlackboard`、`AsyncStrategicAdvisor`（优先级 `3>2>1`、`recovery_min_interval_s=2.5`、`call_soon_threadsafe` 取消、显式 `timeout=35.0`、`aclose`） |
| `packages/brain/lingpaw/cartridges/windows_desktop/coord_canvas.py` | **新增** | `P0-2/Q1/R-DB-02`：单一 `0..1000` 内容区 `LetterboxCanvas`（Stage 0 实测锁定默认 `canvas_size=1280`、`pad_to_square=False`，保留 `pad_to_square=True` 留白模式且死区零网格线、内沿标签、`validate_norm_xy`、`norm_to_frame_px`、`norm_to_client_physical_xy`）与 `encode_clean_highres_jpeg` |
| `packages/brain/lingpaw/cartridges/windows_desktop/capture.py` | **微扩（向后兼容）** | `P1-6`：`DesktopWindowCapturer.capture(*, encode_jpeg: bool = True)`（`norm_to_physical_xy` 签名与行为不变） |
| `packages/brain/lingpaw/cartridges/windows_desktop/pointer_fallback.py` | **微扩（向后兼容）** | `V3-04/P1-5`：`Win32SendInputDriver(stop_event=None)` + `_interruptible_sleep`（急停 `<5ms` 释放左键） |
| `packages/brain/lingpaw/cartridges/windows_desktop/live_runner.py` | **升级** | 全链路总装：`capture_lock`、`batch_state`+`abort_writes`、`_do_roi_changed` 纯 `bool`、统一 `ctx.wait_ms`、`ctx.wait_until_change`（`safe_deadline=wall-0.20`）、`parse_actor_plan` fail-closed + `dismiss_modal` 单击上限、扩展支付正则与实时标题白名单、`blocked_duplicate_noop_batch`、`--takeover-mode manual\|strict`、`heartbeat_timeout_s=35.0`、主循环监督喂狗、System 1 `max_tokens=2000` + `parse_json_reply` 容错、**同步保留 `step_XX_raw.png`**、`redact_text` 脱敏、严格回收顺序 |
| `packages/brain/lingpaw/config.py` & `.env.example` | **微调** | `P2-3`：新增 `desktop_actor_model`（`--model` > `model_override` > `settings.desktop_actor_model`）、`desktop_advisor_model`、`desktop_advisor_effort`（`--advisor-effort` 优先，默认 `"adaptive"`）、`desktop_canvas_size`（默认 `1280`）、`desktop_pad_to_square`（默认 `False`）；`.env.example` 补齐 `DESKTOP_*` 大写注释示例 |
| `packages/brain/lingpaw/probes/v32_stage0_eval.py` | **新增** | Stage 0 有界小样本低成本校准探针（0 OS 鼠键注入，支持 `--capture-clean` 无损 PNG、`--generate-synthetic-clean`、`--offline-only`、`--max-vlm-calls`、`--cache-turns`、`redact_text` 落盘） |
| `packages/brain/tests/test_v3_windows_desktop.py` | **微调（1 个用例）** | **显式说明**：因废弃模型侧 `pixel` 模式，仅更新 `test_live_runner_roi_changed_ptc_handles_smart_auto_select` 为 `norm` 契约；其余既有测试零修改全绿（修正旧版“968 单测零修改”表述） |
| `packages/brain/tests/test_v3_dual_brain_loop.py` | **新增** | 100% Hermetic 离线单测覆盖全部 `P0-1~4`、`P1-1~8`、`P2-1~4` 与 `V3-01/02/04` 边界条件 |
| `packages/brain/lingpaw/core/voice/qwen_live.py`、`qwen_live_probe.py`、`tests/test_v3_orchestrator_voice.py`、`tests/test_v3_qwen_live_probe.py` | **独立并行微任务** | `V3-03`/`P2-5`：默认 `tools=None` 保持既有测兼容，实测通过后再补 `realtime` `tools` 与 `tool_intent` 断言（不阻塞桌面双脑） |
| `docs/adr/DECISIONS.md` | **已追加** | 已于本轮以 `Proposed` 追加 `ADR-011`（基于 `ADR-010 (Proposed)` 推进），待 Stage 2 通过后转 `Accepted` 并更新 `STATUS.md` |

### 4.2 三阶段执行与量化退出门禁

| 阶段 | 工作内容 | 量化验收门禁（全部硬过线） |
| :--- | :--- | :--- |
| **Stage 0 · 有界小样本低成本校准探针**（**已完成 · 2026-12-24**，32 次真实 VLM 调用 `200 OK`，0 物理点击） | ⓪ **干净无损 PNG**：采集 `clean_live/`（4 帧 `1400×855` 实时窗口无红点 PNG，离线往返 `0 px`，4 轮前缀缓存 `65.1%–70.0%`）与 `clean_synthetic/`（8 帧多宽高比精确真值 PNG）；① 三档对比 `1000_letterbox` / `1280_letterbox` / `1280_unpadded`；② 8 轮 `PrefixLockedLedger(auto_compact_header=False)` 实测 `cached_tokens` | ✅ **`1280_unpadded` 胜出锁定默认**（`desktop_canvas_size=1280`、`desktop_pad_to_square=False`）：`oob=0`、`l2_mean=0.98`、**`px_mean=1.06 px`（`p95=2.24 px`）**、`small_text=100%`（8/8）、`ready=87.5%`、`preselected=100%`、`p50=2781.3 ms`、`mean_tok=1011.5`（对比 `1280_letterbox` `67.96 px` / `1339.0 tok`，`1000_letterbox` `112.38 px` / `954.0 tok`）；✅ **Part B 结论 `prefix_cache_active`**：T2–T8 命中 **`58.8%–68.8%`**（`1536`→`1792` 随 256-tok 对齐扩展），`all_alternating_ok=True`、`all_prefix_unchanged=True`、`all_history_image_free=True`、`zero_cache_degraded=False` |
| **Stage 1 · 工程落地与全量离线门禁**（**已完成 · 2026-12-24**，`packages/brain/` 执行） | 完成 §4.1 全部桌面双脑改动（含 `capture.py`、`pointer_fallback.py`、`test_v3_windows_desktop.py` 1 用例适配、`test_v3_dual_brain_loop.py` 54 条单测） | ✅ 在 `F:\ProGram\LingPaw\packages\brain` 实测：<br>• `uv run pytest -q` 连续双跑：Run 1 **`1026 passed, 1 warning in 66.17s`** / Run 2 **`1026 passed, 1 warning in 63.54s`**（0 失败、0 抖动）<br>• `uv run ruff check .`：**`All checks passed!`**<br>• `uv run mypy --strict lingpaw`：**`Success: no issues found in 107 source files`**<br>• 扩展零游戏词扫描：**`RG_EXIT=1`（0 命中）**<br>• `apps/desktop-stage` `pnpm test`：**`75 passed, 0 failed in 3.59s`**<br>• `git diff --check`：**exit 0** |
| **Stage 2 · 真机对照验收与归档** | ① 通用视觉交互回合场景完整真机对局实测（`trace.jsonl` + `step_XX_raw.png` 存 gitignored 目录，报告归档 `docs/research/reports/v3.3-dual-brain-report.md`）；② 1 个非游戏通用桌面多步场景（如计算器 + 本地静态表单页，避开真实支付）验证通用性与动态标题/高危词护栏 | ① 非操作态非豁免批 OS 点击 `= 0`；② 坐标系串台/死区越界/客户区边缘外点击 `= 0`；③ 5 类双段差分准确识别 `change_only_before_last_click` 与 `unchanged`，单控件 toggle 误报 `recovery_needed <= 1`；④ **空闲无效 VLM 调用较精确基线下降 `>= 50%`**：初版 `20261223_180219/trace.jsonl` 实测基线为 `noop=14/41`、**`wait_ms>0=13/41`**（`llm_ms` `2825.5–5267.0ms`、中位 `3754.4ms`）；v3.3 统计 `idle_vlm_calls`（`gate_exit_reason` 唤醒后本步 `physical_click_count==0` 的调用数），按同等回合时长归一化较 `13` 次下降 `>= 50%`；⑤ System 2 对主循环阻塞 `= 0 ms`；⑥ **按选项 A `--takeover-mode manual` 口径**实测 `stop_source`（非租约期 `escape_hotkey` / `payment`；租约期+`0.30s` 尾窗 `physical_mouse_move` / `physical_key`）均满足 `stop_to_no_more_clicks_ms < 50`、残留触点 `= 0`；同时补充 `--takeover-mode strict` 全程随时接管实测 |
