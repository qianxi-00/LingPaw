# LingPaw Phase 1 · M0-A 纯只读环境与网关探针实测报告

- **报告日期**：2026-12-17
- **代码分支**：`feat/m0a-readonly-probe`（自 `dev` 检出）
- **目标游戏 / 赛季 / 模式**：国服《金铲铲之战》（`com.tencent.jkchess/.ApolloZGame`）**「棱彩音乐盛典」（2026-12-03 开启 / S19 Prismatic Tour）— 匹配 · 标准匹配**
- **合规与安全声明**：
  - 本阶段严格遵守 [`phase1-mvp-plan.md`](../../plans/phase1-mvp-plan.md) §2 与 §6.1 的 **M0-A 零输入写入红线**：全仓 `packages/brain/lingpaw/` 仅通过 `ctypes.CDLL` 绑定 4 个只读 IPC 符号（`nemu_connect`、`nemu_disconnect`、`nemu_get_display_id`、`nemu_capture_display`），**零触控/按键写入绑定或调用**；ADB 仅执行只读 `exec-out screencap -p` / `wm size`。
  - 本报告已完全脱敏，不含任何 API Key、Token、鉴权请求头或本地 `.env` 原始密钥；原始截图与 JSON 探针产出均保留于 `.gitignore` 忽略的 `captures/m0a/` 目录。

---

## 1. MuMu 模拟器 12 IPC DLL 与只读抓帧探针

### 1.1 DLL 自动发现与纯 Python PE 导出表校验

按 `settings.mumu_ipc_dll_path` → `<mumu_install_dir>/nx_main/sdk/external_renderer_ipc.dll` → `<mumu_install_dir>/shell/sdk/external_renderer_ipc.dll` 顺序自动发现并静态解析 PE 导出表（不加载执行 DLL）：

- **命中路径**：`D:\MuMu\nx_main\sdk\external_renderer_ipc.dll`（`x64`）
- **导出符号数**：`11` 个
  - 4 个只读符号全部就绪（`all_readonly_present = true`）：`nemu_connect`、`nemu_disconnect`、`nemu_get_display_id`、`nemu_capture_display`
  - 其余 7 个输入导出符号（仅静态读取 PE 符号表核验，**M0-A 未在 `ctypes` 中绑定或调用**）：`nemu_input_event_finger_touch_down`、`nemu_input_event_finger_touch_up`、`nemu_input_event_key_down`、`nemu_input_event_key_up`、`nemu_input_event_touch_down`、`nemu_input_event_touch_up`、`nemu_input_text`
  - **关键确认**：`has_standalone_touch_move = false`（与 `MaaFramework` `MuMuPlayerExtras` 源码核验一致，后续 M0-C 拖拽轨迹点需复用 `nemu_input_event_finger_touch_down`）。

### 1.2 200 帧只读抓帧基准对比（桌面静态基线 vs 局内实机 Vulkan 渲染）

对比两次 200 帧只读采样（`instance_index = 0`、`display_id = 0`，单帧包含 `nemu_capture_display` 与 `RGBA -> BGR + cv2.flip(0)` 转换）：

| 测试场景 | 实测分辨率 | 有效帧 / 空白帧 | 阶段指标 | Min (ms) | **P50 (ms)** | **P95 (ms)** | **P99 (ms)** | Max (ms) | Mean (ms) |
| :--- | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **MuMu 桌面静态基线**（初始探针） | `1920×1080` | `200 / 0`（0 尺寸失配） | `ipc_ms` | 4.3910 | **5.4587** | **6.2512** | 7.6054 | 8.2711 | — |
| | | | `convert_flip_ms` | 3.0240 | **3.5362** | **4.1994** | 4.4922 | 10.6346 | — |
| | | | `total_ms` | 7.5393 | **9.0184** | **10.1649** | 11.1382 | 18.9057 | — |
| **《金铲铲之战》实机大厅**（`captures/m0a/mumu_probe_result.json`） | `1920×1092` | `200 / 0`（200 尺寸失配*） | `ipc_ms` | 5.5762 | **6.4443** | **8.2693** | 9.5772 | 10.8479 | 6.6766 |
| | | | `convert_flip_ms` | 4.3725 | **5.1911** | **6.2933** | 7.0865 | 14.0391 | 5.3877 |
| | | | `total_ms` | 10.5389 | **11.8038** | **14.2388** | 16.2279 | 24.8870 | 12.0643 |

> \* 注：实机大厅下 200 帧均为 `1920×1092`，与预期基线 `1920×1080` 存在 `+12 px` 高度偏差（详见 §1.4 实测发现）。即便在 3D Vulkan 动态渲染场景下，端到端抓帧+转码翻转 P50 为 `11.80 ms`、P95 为 `14.24 ms`，完全满足高频观测与临门 `<= 150 ms` 新鲜度补抓预算。

### 1.3 ADB `screencap` 方向与通道顺序交叉验证

通过 `D:\MuMu\nx_main\adb.exe -s 127.0.0.1:16384 exec-out screencap -p` 抓参考图计算 4 种像素变换 MAE：

| 对比场景 | IPC Shape | ADB Shape | `flipped_rgb` MAE（目标） | `raw_rgb` MAE | `flipped_bgr` MAE | `raw_bgr` MAE | 结论 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| MuMu 桌面静态基线 | `(1080, 1920, 4)` | `(1080, 1920, 3)` | **0.0466** | 43.1059 | 36.4222 | 62.0873 | `verified_rgba_vertical_flip = true` |
| 《金铲铲之战》实机大厅 | `(1092, 1920, 4)` | `(1092, 1920, 3)` | **2.9936**（3D 动态大厅帧间差异） | 50.5972 | 38.3490 | 61.9426 | `verified_rgba_vertical_flip = true` |

结论：实证确认 `nemu_capture_display` 输出为**上下颠倒的 `RGBA` 缓冲区**，`RGBA -> BGR` + `cv2.flip(frame, 0)` 数学正确无误。

### 1.4 关键实机发现（M2 ROI 标定前须前置处理）

1. **窗口动态分辨率漂移**：在《金铲铲之战》运行后，`adb shell wm size` / `wm density` 由桌面阶段的 `1080×1920 / DPI 280` 漂移为 **`1092×1920 / DPI 273`**（高度多出 `+12 px`，比例略偏离标准 16:9），系 MuMu 窗口缩放随动分辨率所致。
   - **后续动作**：在 **M2 开展归一化 ROI 标定前**，须在 MuMu 设置中锁定固定自定义分辨率 **`1920×1080`（DPI 280）** 并关闭随窗口动态调分辨率，同时确认关闭“应用后台保活运行”。
2. **键鼠映射透明提示层（HUD Overlay）排查**：M2 ROI 标定与 OCR 评测前，须检查并关闭 MuMu 默认键位提示悬浮层（或透明度归零），避免遮挡商店卡名、金币或技能图标区域。

---

## 2. 场景采样工具与样本覆盖状态

- **CLI 工具已就绪**（`packages/brain/lingpaw/drivers/mumu_probe.py`）：
  - 支持单帧采样（`uv run python -m lingpaw.drivers.mumu_probe sample --scene <name> [--tag ...]`）与交互循环采样（`sample-loop`），输出 PNG + JSON 元数据至被 `.gitignore` 忽略的 `captures/m0a/`；
  - 已内置 10 类推荐场景预设：`lobby`、`shop_open`、`shop_closed`、`augment_choice`、`anvil_choice`、`item_bench_components`、`item_bench_consumables`、`prep_board`、`combat`、`end_screen`。
- **已落盘实机样本（gitignored `captures/m0a/`）**：
  - 真实游戏大厅样本：`20261217T115220_584481Z_lobby_prism_music_standard_match.png`（`1920×1092`，3 通道 BGR，`is_blank = false`，`sha256 = 8dcb199d6f16945424dcf80f5782a0ccf84d470387c132abbe105a61a9eba6f2`），并已作为真实多模态输入用于 §3.1 网关 `image_url` 兼容性验证；
  - 另有桌面冒烟采样 `lobby`（`m0a_smoke`）验证通过。
- **其余 9 类局内场景说明（用户决策记录）**：
  - 用户明确在 M0-A 阶段**暂不手动开局采集**其余 9 类局内截图（商店展开/收起、海克斯/锻造器、装备散件/消耗品、备战/战斗/结算），倾向在后续进入实际对局联调时顺带采集真实局内样本，并结合 VLM 零样本识别与联网赛季攻略检索动态补齐。

---

## 3. 本地 Magpie 网关探针实测（`deepseek-v4.1-flash`）

- **探测端点**：`http://127.0.0.1:3425/v1/chat/completions`（本地 Magpie OpenAI 兼容网关）
- **配置模型**：`FAST_MODEL = auto/deepseek-v4.1-flash`、`DEEP_MODEL = auto/deepseek-v4.1-flash`
- **备用视觉模型现状**：`.env` 中 `VISION_FALLBACK_BASE_URL` / `VISION_FALLBACK_API_KEY` / `VISION_FALLBACK_MODEL` 暂未配置；用户已确认本机 Magpie 侧另有 2 个可用本地视觉模型（`Qwen3 VL 8B Instruct`、`qwen3-vl-4b-instruct`），后续 M2/M3 需要离线低成本视觉兜底时可直接接入验证。

### 3.1 20 次四能力兼容性摸底（`captures/m0a/gateway_compat.json`）

| 能力项 | 调用数 | HTTP 200 | `TurnDirective` 严校验通过 | Min (ms) | **P50 (ms)** | P95 (ms) | Max (ms) | Mean (ms) | 平均 Prompt / Comp / Cached Tokens | 备注 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `text_json`（默认思考开） | 5 | `5/5` (100%) | `5/5` (100%) | 9,466.31 | **11,982.81** | 16,287.52 | 17,074.09 | 12,398.91 | `256.0 / 2,702.0 / 0.0` | 默认开启推理链，输出较长 |
| `image_url`（真实 `1920×1092` 大厅 PNG，1.17 MB） | 5 | `5/5` (100%) | `5/5` (100%) | 5,147.05 | **8,724.81** | 10,906.48 | 11,007.75 | 8,672.13 | `1,156.0 / 1,569.6 / 1,022.0` | 多模态图片透传可用；图片约 ~900 tokens，**前缀缓存命中 88.4%** |
| `tool_calls`（原生函数调用） | 5 | `5/5` (100%) | `3/5` (60%) | 3,464.06 | **5,922.84** | 8,724.28 | 9,198.21 | 5,875.63 | `1,220.0 / 1,344.6 / 1,024.0` | 2 次失败均为 `pet_comment:string_too_long`；**前缀缓存命中 83.9%** |
| `thinking_toggle` · `thinking: {"type": "disabled"}` | 2 | `2/2` (100%) | `2/2` (100%) | 8,805.05 | **9,292.79** | 9,731.76 | 9,780.54 | 9,292.79 | `256.0 / 1,987.5 / 0.0` | `reasoning_content` 仍输出 **`2/2`**（网关忽略此参数） |
| `thinking_toggle` · **`reasoning_effort: "none"`** | 2 | `2/2` (100%) | `2/2` (100%) | 1,659.23 | **2,185.33** | 2,658.82 | 2,711.43 | 2,185.33 | `231.0 / 192.0 / 0.0` | `reasoning_content` 输出 **`0/2`**（成功关思考） |
| `thinking_toggle` · `thinking: {"type": "enabled"}` | 1 | `1/1` (100%) | `1/1` (100%) | 18,937.76 | **18,937.76** | 18,937.76 | 18,937.76 | 18,937.76 | `256.0 / 4,382.0 / 0.0` | `reasoning_content` 输出 `1/1` |

#### 关键实机发现（Magpie 网关关闭思考参数差异）

- DeepSeek 原生参数 `thinking: {"type": "disabled"}` 虽然返回 `HTTP 200`，但**被 Magpie 网关静默忽略**，`reasoning_content` 依然输出（`2/2`，平均 `9,292.79 ms`，平均 `1,987.5` completion tokens）；
- OpenAI 标准参数 **`reasoning_effort: "none"`** 可彻底关闭思考链（`0/2` `reasoning_content`，平均 `192.0` completion tokens，compat 平均 `2,185.33 ms`，**较开思考快 ~8.7×、输出 token 省 ~10×**）；
- 兼容性探针自动推荐运行时组合：`structured_mode = "json_mode"`、`thinking_disabled = true`、`thinking_disable_param = "reasoning_effort"`，`image_url` 与 `tool_calls` 均已证实可用。

### 3.2 120 次串行流式延迟压力分布（`captures/m0a/gateway_stress.json`）

测试配置：`count = 120`、`concurrency = 1`、`stream = true`、`stream_options_used = true`（`stream_options_fallback_triggered = false`）、`mode = json_mode`、`thinking_disabled = true`、`thinking_param = "reasoning_effort"`。

| 指标 | 实测值 |
| :--- | :--- |
| **HTTP 成功率** | **`120 / 120`（100.0%）**（零网络/超时/5xx 失败，零 JSON 解析失败） |
| **严格 Pydantic Schema 通过率** | **`96 / 120`（80.0%）** |
| **失败归因明细** | `failure_breakdown: {"schema_validation_error": 24}`；`sample_errors` 记录的 10/10 抽样失败项全部为 **`pet_comment:string_too_long`**（超过 `TurnDirective` 的 `max_length = 120` 字符约束，JSON 语法与战术字段均合法） |
| **TTFT（ms）** | Min `647.32` \| **P50 `802.02`** \| **P95 `990.29`** \| **P99 `1,254.59`** \| Max `1,871.85` \| Mean `820.71` |
| **完整结构化输出耗时（ms）** | Min `1,271.52` \| **P50 `1,571.94`** \| **P95 `1,837.74`** \| **P99 `2,273.89`** \| Max `3,888.24` \| Mean `1,584.25` |
| **Token 消耗统计（120/120 样本）** | `prompt_tokens` 总计 `27,720`（均值 `231.0`）；`completion_tokens` 总计 `23,564`（均值 `196.37`）；`cached_tokens` 总计 `0`（均值 `0.0`） |

#### 延迟与缓存分析

1. **延迟完全达标**：在 `reasoning_effort: "none"` + 流式 `json_mode` 下，完整 `TurnDirective` 生成耗时 **P50 `1.57 s`、P95 `1.84 s`、P99 `2.27 s`、Max `3.89 s`**，全部落入 [`phase1-mvp-plan.md`](../../plans/phase1-mvp-plan.md) §3.4 A 预设目标（P50 `1.2–2.0 s`、初步高分位 `< 3.5 s`）以及 §3.4 B 单次 `4.0 s` 硬超时预算内。
2. **KV 前缀缓存规律**：压测单次 prompt 仅 `231` tokens，低于网关前缀缓存起效阈值，因此 `cached_tokens = 0`；而在 `compat` 中 prompt `>= 1,024` tokens 时（`image_url` `1,156` tokens / `tool_calls` `1,220` tokens），已实测命中 **`83.9%–88.4%`** 前缀缓存，说明 M3 正式对局携带稳定系统提示词与赛季规则上下文后可显著降低输入成本。
3. **Schema 80% 原因与收敛方案**：24 次严格校验失败并非结构崩坏，而是模型生成了较长的 `pet_comment`（`> 120` 字符）。M3 提示词层须显式限制 `pet_comment <= 40 字`（并在解析层按需对纯陪伴文本做安全截断而非整条丢弃战术意图），目标将严格通过率提升至 `>= 99%`。

---

## 4. 离线质量门禁与 M0-A 退出检查清单

### 4.1 离线自动化门禁（`packages/brain`）

- `uv run pytest -q`：**27 passed**（覆盖 `config` & 脱敏、`TurnDirective` Schema、MuMu 静态 PE/抓帧/采样、网关兼容/流式压测/脱敏）
- `uv run ruff check .`：**All checks passed**
- `uv run mypy lingpaw`：**Success: no issues found in 9 source files**（`strict = true`）

### 4.2 对照 `phase1-mvp-plan.md` §3.4 & §6.1 退出门禁核对

| M0-A 退出门禁项 | 状态 | 实测证据 |
| :--- | :---: | :--- |
| 全程零触控/按键写入（严格只读） | **通过** | `MuMuReadOnlyClient` 仅绑定 4 个只读 IPC 符号，零写函数引用 |
| MuMu 12 DLL 发现与 PE 导出校验 | **通过** | `D:\MuMu\nx_main\sdk\external_renderer_ipc.dll`（x64，11 导出，4/4 只读，无独立 `touch_move`） |
| 200 帧只读抓帧 + `RGBA->BGR` 翻转计时与 ADB 交叉核验 | **通过** | 桌面 P50 `9.02 ms` / 局内 Vulkan P50 `11.80 ms`（P95 `14.24 ms`）；ADB `flipped_rgb` 校验通过 |
| 场景采样 CLI 与实机样本验证 | **部分（按用户决策延后其余 9 场景）** | CLI 10 预设就绪并已采集真实「棱彩音乐盛典」大厅样本；其余 9 类局内样本留待开局后联调采集 |
| 网关 20 次能力摸底 + 100–200 次延迟压力分布与 `TurnDirective` 输出 | **通过** | 20 次 compat + 120 次 serial SSE stress 全部完成；`reasoning_effort: "none"` 下 P50 `1.57 s` / P95 `1.84 s` / P99 `2.27 s` |
| 密钥脱敏与零泄漏审计 | **通过** | `.env.example` 仅占位符，`SecretStr` + 全局 `SecretRedactingFilter`，报告与 JSON 零密钥残留 |

### 4.3 带入下一里程碑（M0-B / M2 / M3）的具体待办

1. **M0-B（立即进入）**：实现五单元线程骨架、Python 独立原生输入监听线程（`WM_INPUT` `hDevice != 0` + 累计位移 `> 6px` / 单次 `Esc` / 物理按键）、无锁 `StopSignal`、单消费者原子滚动窗限流器（`<= 3次/1000ms`，`>= 340ms`）与幂等 `IdempotentTouchGuard`（Mock 驱动离线并发压测）。
2. **M2 前置环境锁定**：将 MuMu 12 锁定为固定 `1920×1080`（DPI 280）、关闭动态分辨率与键位提示 HUD，关闭“应用后台保活”，并在开局时顺带补齐 9 类局内场景截图。
3. **M3 规划器适配**：调用 Magpie 网关快档模型时默认携带 **`reasoning_effort: "none"`**（而非 `thinking: {"type": "disabled"}`）；在提示词中约束 `pet_comment` 不超过 40 字并对纯展示文案做防超长截断；按需评估本机 Magpie `Qwen3 VL 8B Instruct` / `qwen3-vl-4b-instruct` 作为视觉兜底。
