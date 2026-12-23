# LingPaw v3 Wave 0.5 前置实测探针报告（Empirical Probes Report）

- **日期**：2026-12-23
- **对应蓝图**：[`docs/plans/phase2-v3-general-runtime-and-cartridge-plan.md`](../../plans/phase2-v3-general-runtime-and-cartridge-plan.md)（`v3.1-revised` §5、Wave 0.5）
- **测得基线分支**：`dev`（合并 Wave 0.5A `a6164f0`、Wave 0.5B `c1c7347`、Wave 0.5C `b3afda1` + PTC 校准 `c00dd9c` 后）

---

## 1. 总览结论

| 探针 | 模块路径 | 实测模式 | 核心指标（实测值） | 门禁结论 |
| :--- | :--- | :--- | :--- | :--- |
| **Wave 0.5A** `uia_probe` | `packages/brain/lingpaw/probes/uia_probe.py` / `uia_worker_proc.py` | 本机 Windows 实机 `--live --iterations 5` + 100 项离线回归 | `ok=true`；10/10 运行时校验全绿；Calculator 扫描 **P50 `21.81 ms` / P95 `22.79 ms` / Max `22.94 ms`**；软超时实耗 `261.26 ms` vs 上报 `261.25 ms`；强杀 **`3.97 ms`（`< 100 ms`）**；重启 `168.83 ms`；`per_monitor_v2=true`；**孤儿进程 `0`** | **运行时全绿；全矩阵部分待补**（本机单屏且未开 Edge / VS Code / `WDA_EXCLUDEFROMCAPTURE` 保护窗，`gate_passed=false` 诚实标出未测宿主） |
| **Wave 0.5B** `qwen_live_probe` | `packages/brain/lingpaw/probes/qwen_live_probe.py` + `core/voice/qwen_live.py` | **阿里云北京真实云端 `--live`**（单 `DASHSCOPE_API_KEY`，`wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash`）+ `--mock` + 99 项协议/打断/脱敏单测 | **`ok=true`；11/11 全绿**；真实云端 **`10/10` 轮问答 + `3/3` 原生 `response.cancel` 打断（0 错误）**；首音延迟 **Min `709.6 ms` / P50 `828.6 ms` / P95 `1984.1 ms`**；上行 `16000 Hz`（1078 帧） / 下行 `24000 Hz -> 48000 Hz`（30 帧重采样校验）；本地队列清空 **P50 `0.009 ms` / Max `0.014 ms`（`< 5 ms`）**；Fun-ASR 输入转写 39 增量 / 输出 171 增量；零密钥回显 | **PASS（真实百炼云端门禁全通过）** |
| **Wave 0.5C** `ptc_shadow_eval` | `packages/brain/lingpaw/probes/ptc_shadow_eval.py` + `core/ptc/*` | 本机网关 `--live`（`auto/deepseek-v4.1-flash`，20 个 Windows 桌面任务）+ `--offline-mock` + 323 项沙箱单测 | 校准前 `syntax_pass_rate = 0.15`（3/20）；零安全妥协校准后 **`syntax_pass_rate = 1.00`（20/20）**、**`exec_pass_rate = 1.00`（20/20）**、**`shadow_side_effects = 0`**；Fuel P50 `14.0` / P95 `33.1` / Max `35`；写调用 Max `5`；延迟 P50 `1746.1 ms` / P95 `2614.2 ms` | **PASS（远超 `>= 90%` 语法通过率门禁）** |

---

## 2. Wave 0.5A：`uia_probe` 实机与压力复核明细

### 2.1 本机 `--live --iterations 5` 实测摘要

- **DPI 感知核验**：父进程与两代 Worker 子进程（PID `52824`、`49216`）均实测 `per_monitor_v2: true`（`AreDpiAwarenessContextsEqual(-4)` 实检，非 PMv2 时 fail-closed 拒返坐标并返回 `error="dpi_awareness_not_pmv2"`）。
- **Win32 Job Object 与零孤儿进程**：`created=true`、`assigned=true`、`kill_on_job_close=true`，初始启动 `159.485 ms`；经历软超时与强杀重启后累计派生的 4 个 PID（含 `uv` 跳板与实际解释器）退出后 `orphan_pids=[]`、`orphan_workers=0`。
- **Calculator（`ApplicationFrameWindow`）扫描基准**：5 次 live 扫描（0 缓存命中），7 个交互控件，**P50 `21.810 ms` / P95 `22.791 ms` / Max `22.943 ms`**。
- **挂起强杀与自愈**：
  - `soft_timeout`：外测 `261.264 ms` vs 上报 `261.245 ms`（切至 `time.perf_counter()` 后消除 Windows 15.625ms tick 粒度偏差）。
  - `hard_kill`：`kill_ms = 3.971 ms`（远低于 `100 ms` 门禁），`respawn_ms = 168.833 ms`，旧 PID `52824` 已死（`old_pid_alive=false`），新 PID `49216` 重启后首查 `ok=true`（`41.026 ms`）。
- **并发管道防阻塞压力回归**（离线回归 `test_v3_uia_probe.py`）：100/100 通过，覆盖首请求 `simulate_hang_ms=1400` + 30ms 后 65 并发查询场景（`DEFAULT_MAX_IN_FLIGHT=8` 立即过载拒返 `< 50 ms`，独立写入线程不持超时锁，不阻塞 250ms/600ms 双超时）。

### 2.2 诚实声明（尚未覆盖的宿主矩阵）

本机单屏环境且运行探针时未打开 Edge / VS Code / 带 `WDA_EXCLUDEFROMCAPTURE` 的窗口，探针如实报告 `gate_passed: false`：
- `calculator`: `tested`
- `edge`: `skipped_not_present`
- `vscode`: `skipped_not_present`
- `protected_overlay_dual_path`: `skipped_not_present`（已提供真实 `--protected-hwnd` 与自动发现实测入口）
- `multi_monitor_dpi`: `skipped_single_monitor`（已提供 `EnumDisplayMonitors` + `GetDpiForMonitor` + 探针窗映射实测入口）

待多屏环境与 Electron 双窗同时开启时，可直接运行：
```powershell
cd F:\ProGram\LingPaw\packages\brain
uv run python -m lingpaw.probes.uia_probe --live --iterations 15
```

---

## 3. Wave 0.5B：`qwen_live_probe` 真实百炼云端实测与协议发现（`a4a5300`）

- **关键实测发现（单 API Key 公共端点 vs 空间端点）**：
  - 百炼公共域名 `wss://dashscope.aliyuncs.com/api-ws/v1/live` 返回 `HTTP 404`（`/api-ws/v1/live` 仅限空间专属域名 `{WorkspaceId}.cn-beijing.maas.aliyuncs.com`）；
  - **官方公共实时端点 `wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash` 仅需单个 `DASHSCOPE_API_KEY`（无需 `DASHSCOPE_WORKSPACE_ID`）即可直连**，返回 `session.created`（`voice: "longanqian_v3.1"`、`fun-asr` + `server_vad`）；
  - 该端点遵循标准 OpenAI Realtime 线协议：`input_audio_buffer.append`（16kHz PCM16）、`conversation.item.create` + `response.create`（原生支持主动播报）、`response.audio.delta`（24kHz PCM16）、`conversation.item.input_audio_transcription.delta`（实测 Fun-ASR 使用累积 `text`+`stash` 字段）+ `.completed`，且 **`response.cancel` 原生生效**并直接返回 `response.done (status="cancelled")`；
  - `LingPawSettings`、`QwenAudioLiveAdapter` 与 `qwen_live_probe.py` 已默认走单 Key `/api-ws/v1/realtime` 方言，并在配置 `DASHSCOPE_WORKSPACE_ID` 或显式 `/live` URL 时自动切换向下兼容空间方言。
- **阿里云北京真实 `--live` 实测结果**（`uv run python -m lingpaw.probes.qwen_live_probe --live`，退出码 `0`，`ok: true`，11/11 检查项全绿）：
  - **10 轮完整对话 + 3 次中途打断**：`turns = 10/10`、`barge_ins = 3/3`（`late_frames_ignored = 2`、`errors = 0`、`tolerated_cancel_errors = 0`）；
  - **端到端首音延迟（`first_audio`）**：Min `709.601 ms` / **P50 `828.596 ms`** / P95 `1984.149 ms`；
  - **本地打断清空（`barge_in_flush`，先于网络 `response.cancel`）**：Min `0.006 ms` / **P50 `0.009 ms`** / Max `0.014 ms`（远低于 `< 5 ms` 门禁），`flushed_frames = 6`、`dropped_frames = 0`；
  - **双向音频与转写流**：上行 16kHz `1078` 帧（`685,464` 字节）、下行 24kHz `30` 帧（`495,360` 字节）并验证 `24kHz -> 48kHz` 重采样（`380,160 -> 760,320` 字节），收到 `39` 条 Fun-ASR 输入增量与 `171` 条输出转写增量，报告与日志零凭据泄漏。

---

## 4. Wave 0.5C：`ptc_shadow_eval` 实测与零安全妥协校准明细

### 4.1 校准前后真实模型对比（`auto/deepseek-v4.1-flash` @ `127.0.0.1:3425/v1`）

| 指标 | 首次 `--live`（校准前） | 校准后 `--live`（`c00dd9c`） | 门禁要求 |
| :--- | :---: | :---: | :---: |
| HTTP 200 成功率 | `20/20` (100%) | `20/20` (100%) | 100% |
| **语法通过率（`syntax_pass_rate`）** | `0.15` (3/20) | **`1.00` (20/20)** | `>= 0.90` |
| **沙箱执行通过率（`exec_pass_rate`）** | `0.05` (1/20) | **`1.00` (20/20)** | — |
| **Shadow OS 副作用次数** | `0` | **`0`** | `== 0` |
| Fuel P50 / P95 / Max | — | **`14.0` / `33.1` / `35`** | `<= 64` |
| 写调用 Max / 读调用 Max | — | **`5` / `3`** | `<= 8` / `<= 16` |
| 生成延迟 P50 / P95 | `2420 ms` / `3880 ms` | **`1746.1 ms` / `2614.2 ms`** | `< 4000 ms` |

### 4.2 校准内容与安全红线复核（已同步落地至 `core/ptc/*` 与 `probes/ptc_shadow_eval.py`）

- **零 `getattr`、零动态执行**：AST 扫描确认 `core/ptc/*` 存在 **0** 处 `eval`/`exec`/`compile`/`__import__`/`getattr`/`setattr`/`delattr`。
- **白名单纯只读值方法**：仅对精确 `type(target) is str` 放行 `.lower()`/`.upper()`/`.strip()`/`.startswith()`/`.endswith()`，对精确 `type(target) is dict` 放行 `.get(key[, default])`（返回值深拷贝）；所有变化后字符串均受 `max_string_len` 限制（拦截 `"ß".upper()` Unicode 膨胀炸弹）；禁用关键字参数与裸属性读取。
- **受限原语 `str()` 与安全 f-string**：`str(x)` 仅接受 `None|bool|int|float|str`；`FormattedValue` 强制 `conversion == -1` 且 `format_spec is None`（100% 拦截 `f"{'a':999999}"` 宽度炸弹与 `!r` 容器展开）。
- **分离深度预算**：控制流语句嵌套仍严格 `<= 8`，表达式 AST 深度放宽至 `<= 16`，总 AST 节点上限仍为 `300`。
- **写操作/容器变异仍完全封锁**：`d[k] = v`、`.pop()`、`.setdefault()`、`.update()`、`.format()`、`__class__` 全部静态与运行时双拦截。
