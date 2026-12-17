# 一手技术调研与实测核验纪要（Ecosystem Research）

> 记录 2026-12-17 对 `saadkamal/opensky` 源码、关联开源生态、MuMu 12 IPC 导出符号、金铲铲数据源及本机环境的核验结果。各里程碑实机探针与评测输出统一归档至同级目录 [`reports/`](reports/)。

---

## 1. `saadkamal/opensky`（v0.8.0）源码级剖析

- **仓库**：`https://github.com/saadkamal/opensky`（MIT License，3,228+ Stars，持续高频维护至 2026-12-17）
- **真实技术栈**：**Electron 45 + 纯 CommonJS JavaScript**（无 TypeScript 编译步骤），测试使用 Node 内置 `node:test`，原生键鼠调用采用 `koffi` FFI（免 C++ 编译）。
- **核心可复用设计与机制**：
  1. **归一化坐标网格（0–1000）**：`app/commands.js` 定义统一的 `desktop` function tool，每次最多 1–8 步动作，位置均用 `0..1000` 归一化，与分辨率/DPI 解耦。
  2. **12 类模型后端与自定义网关**：`app/providers.js`、`app/chat-completions.js`、`app/deepseek.js` 原生支持 OpenAI 兼容网关、DeepSeek（默认 `deepseek-flash`，主动设置 `thinking: { type: "disabled" }` 降延迟）、Gemini Live（`gemini-4-live`）、OpenRouter、Ollama（默认 `qwen3-vl:2b-instruct`）等。
  3. **硬件级防误操作与接管熔断**：`app/headless/runner.js` 与 `app/input-guard.js` 在每一步输入前后校验取消信号（`AbortSignal`）、前台窗口句柄一致性与 `movedDuringAction`（注：`input-guard.js` 在 Windows 默认 `standard=10px`，LingPaw 在 M0–M4 主动收紧为 `6px` 并升级为 Python 独立原生输入监听线程直达无锁急停）。
  4. **极速 Overlay 覆盖层**：`app/overlay.js` 支持 `label` / `box` / `line` / `numbers`，文本提交到渲染中位延迟 ~7.7ms。
- **源码中发现的关键缺口（LingPaw 重点补齐）**：
  1. **缺少原生 `drag`（拖拽）动作**：`app/native.js` Windows 驱动仅封装了 `SetCursorPos`、`mouse_event`（left/right click、wheel）与 `SendInput`（keyboard），`app/commands.js` 无 `drag`。自走棋上阵、换位、穿装备、卖棋子高度依赖可中断分段拖拽与幂等触点释放。
  2. **未启用 `setContentProtection(true)`**：`app/main.js` 通过临时隐藏栏避让截屏；LingPaw 常驻控制条与桌宠舞台统一显式开启 `setContentProtection(true)`。
  3. **Windows UIA 控件树对游戏模拟器无效**：模拟器内游戏画面为单一渲染画布，UIA 无法枚举棋子或商店槽位，必须走视觉感知 + 确定性语义槽位映射。
  4. **Windows Headless 截屏较慢**：`app/headless/capture.js` 通过拉起 `powershell.exe` 调 GDI `CopyFromScreen` 截屏，开销过高，不适合游戏高频门控。

---

## 2. 关联开源项目核验表

| 项目 | 仓库 | 许可证 | Stars（2026-12） | 核心能力与 LingPaw 定位 |
| :--- | :--- | :--- | ---: | :--- |
| **Freefall** | `walidboulanouar/freefall` | **MIT** | 20,884 | Python Brain + 强 JSON Schema 本地 WS 协议（`freefall-protocol.v1.json`）、`ChangeGate`、Six Clocks 动作级埋点与 DeepSeek `NORM1000` 参考来源（其精美 GUI 仅限 macOS Swift，Windows 仅 CLI Preview） |
| **Opensky** | `saadkamal/opensky` | **MIT** | 3,228 | Electron Windows 透明悬浮窗、Overlay 覆盖层、安全接管与多模型网关参考底座 |
| **Project AIRI** | `moeru-ai/airi` | **MIT** | 52,400 | 桌宠架构先例：从 Tauri 迁回 Electron 的跨平台透明窗口实战佐证 |
| **scrcpy** | `Genymobile/scrcpy` | **Apache-2.0** | 158,331 | 安卓设备低延迟投屏与 `sdk`（InputManager）绝对坐标后台触控兜底协议 |
| **MaaFramework** | `MaaXYZ/MaaFramework` | **LGPL-3.0** | 5,374 | 内置轻量 OCR、模板匹配，以及 **`MuMuPlayerExtras` IPC 调用参考**（严守 MIT 防火墙，不静态链接打包 LGPL 代码） |
| **Sherpa-ONNX** | `k2-fsa/sherpa-onnx` | **Apache-2.0** | 16,669 | 离线轻量唤醒词（~3.3MB）与本地语音识别（Phase 2 语音陪伴） |
| **Kokoro-82M** | `hexgrad/kokoro` | **Apache-2.0** | 10,850 | 纯 CPU 实时 TTS（Phase 2 低资源语音输出） |
| **CosyVoice** | `QwenAudio/CosyVoice` | **Apache-2.0** | 24,772 | 低延迟高自然度中文流式 TTS（Phase 2 进阶语音输出） |
| **OmniParser** | `microsoft/OmniParser` | **CC-BY-4.0**（非 MIT） | 25,686 | 通用图标检测；**不纳入核心依赖**（协议与重模型开销均不适合自走棋 MVP） |
| **tft-oracle** | `gregario/tft-oracle` | **MIT** | 1 | 国际服英文 TFT MCP Server（最后更新 2026-05）；仅参考 Schema 设计，**不可直接用于国服《金铲铲之战》** |

---

## 3. 关键工程事实核验与前置纠偏

1. **MuMu 模拟器 12 端口、保活避坑与 `external_renderer_ipc.dll` 真实符号**：
   - **默认 ADB 端口**：`7555` 为旧版 MuMu 6 端口；**MuMu 12** 0 号实例默认端口为 **`127.0.0.1:16384`**（多开依次 `+32`：`16416`、`16448`）。
   - **黑屏避坑**：开启“应用后台保活运行”会导致虚拟 Display ID 变化从而出现后台抓帧黑屏，自动化接入时必须关闭。
   - **IPC 导出符号与图像方向（核对自 `MaaFramework` `MuMuPlayerExtras.cpp/.h`）**：
     - DLL 路径优先查找 `<MuMuInstallDir>/nx_main/sdk/external_renderer_ipc.dll`，其次 `<MuMuInstallDir>/shell/sdk/external_renderer_ipc.dll`；
     - 抓帧调用 `nemu_capture_display` 返回 **`0` 表示成功**，输出缓冲区为 **`RGBA` 且上下垂直颠倒**，需转换为 `BGR` 并执行垂直翻转；
     - **2026-12-17 本机 `D:\MuMu`（Android 15.0 / `nx_main`）只读实测证实**：
       - DLL 命中 `D:\MuMu\nx_main\sdk\external_renderer_ipc.dll`（x64），PE 导出表共 11 个符号（`nemu_connect`、`nemu_disconnect`、`nemu_get_display_id`、`nemu_capture_display`、`nemu_input_event_finger_touch_down`、`nemu_input_event_finger_touch_up`、`nemu_input_event_touch_down`、`nemu_input_event_touch_up`、`nemu_input_event_key_down`、`nemu_input_event_key_up`、`nemu_input_text`），确认无独立 `touch_move`；
       - 在 `1920×1080`（16:9，DPI 280，Vulkan 60 FPS）下 25 帧只读抓帧耗时 **min `4.41 ms` / P50 `5.11 ms` / P95 `6.62 ms` / max `9.41 ms`**；与 `adb screencap` 参考帧数学校验 `flipped_RGB` 误差仅 **`0.23`**（`raw_RGB` 为 `40.05`），实锤为 `RGBA + 垂直翻转`。
2. **Opensky 源码为 CommonJS JavaScript 且无原生 `drag`**：复用思路时无需强绑 TS 编译链，且必须在模拟器驱动与桌面驱动层独立设计分段可中断拖拽。
3. **`OmniParser` 许可证（`CC-BY-4.0` / 下游权重常涉 AGPL）不兼容核心 MIT 打包**：《金铲铲之战》采用固定 `1920×1080`（16:9 归一化）ROI 槽位 + `RapidOCR` + 模板匹配，延迟与精度均优于通用图标检测器。
4. **国服《金铲铲之战》赛季知识源须与国际服 TFT 严格区分并做版本隔离**：
   - 国服多赛季并行且存在专属机制/译名微调，所有规则数据必须携带 `(game, region, season, patch, mode, source, updated_at)` 元数据头；
   - 规则真相表优先核验腾讯官方专区静态 JSON（`game.gtimg.cn/images/lol/act/tftzlkauto/json/...`），参考 `CommunityDragon` 简体中文资源时须做国服一致性比对，且外部攻略表（`comp_guides`）严禁覆盖规则真相表（`rules_catalog`）。
5. **MVP 阶段无需自研 Rust `napi-rs` 截屏插件**：模拟器侧后台抓帧天然绕开 Windows WGC 亮黄框问题，同时不占用宿主机鼠标。

---

## 4. OpenSky 实测模型成本与本地速度基准参考

数据来源：`saadkamal/opensky` 官方 `docs/costs.md` 与 `README.md`（2026-12-15 核验价目）：

| 模型 / 通道 | 输入价（$/1M） | 输出价（$/1M） | 常规 1 小时（30 指令） | 说明 |
| :--- | ---: | ---: | ---: | :--- |
| **DeepSeek V4.1 Flash（闲时）** | $0.15（缓存命中 $0.003） | $0.60 | **$0.02** | 原生支持图片（单图封顶 1024 tokens）+ 工具调用；峰值时段价格翻倍（工作日 UTC 01–04 / 06–10） |
| **Gemini 4 Live（Google AI Studio）** | $0.75 文 / $1.00 图 / $3.00 音 | $4.50 文 / $12 音 | $0.63（10 分共享） / **$3.08（60 分全开）** | 持续推流账单高且云端限 1 FPS，不适合全时挂机 |
| **Gemini 4 Neon（OpenRouter）** | $3.00 | $15.00 | $0.55 | 高精度兜底可用 |
| **Ollama `qwen3-vl:2b-instruct`** | $0 | $0 | **$0** | OpenSky 7 按钮定位实测中位 **1.14s**，命中率 **7/7**（4B 为 2.33s，7/7；Gemma 3 4B 仅 1/7） |

---

## 5. 本机硬件与开发环境画像（2026-12-17 实测）

- **OS**：Windows 10/11（PowerShell 7 `pwsh`）
- **GPU**：NVIDIA GeForce RTX 4060 Laptop GPU（**8 GB VRAM**，驱动 566.26）——足以本地流畅运行 `RapidOCR`、`qwen3-vl:2b/4b`（4-bit）、`Sherpa-ONNX`、`Kokoro-82M`
- **RAM**：32 GB
- **已就绪工具与模拟器**：`node`、`npm`、`pnpm`、`uv`、`ffmpeg`、`docker`、`colab`、`gh`、`git`；**MuMu 模拟器 12（`D:\MuMu`，Android 15.0 / `1920×1080` / ADB `127.0.0.1:16384`）及《金铲铲之战》（`com.tencent.jkchess`）已安装并完成只读抓帧预检**
- **进入 M0-A 前待确认项**：确认关闭 MuMu “应用后台保活运行”、完成《金铲铲之战》首次热更新与测试账号登录、备齐本机 `.env` 网关凭证
