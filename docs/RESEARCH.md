# 一手技术调研与实测核验纪要（RESEARCH）

> 记录 2026-12-17 对 `saadkamal/opensky` 源码、关联开源生态、模拟器控制链路、金铲铲数据源及本机环境的实测核验结果。

---

## 1. `saadkamal/opensky`（v0.8.0）源码级剖析

- **仓库**：`https://github.com/saadkamal/opensky`（MIT License，3,228+ Stars，持续高频维护至 2026-12-17）
- **真实技术栈**：**Electron 45 + 纯 CommonJS JavaScript**（无 TypeScript 编译步骤），测试使用 Node 内置 `node:test`，原生键鼠调用采用 `koffi` FFI（免 C++ 编译）。
- **核心可复用设计与机制**：
  1. **归一化坐标网格（0–1000）**：`app/commands.js` 定义统一的 `desktop` function tool，每次最多 1–8 步动作，位置均用 `0..1000` 归一化，与分辨率/DPI 解耦。
  2. **12 类模型后端与自定义网关**：`app/providers.js`、`app/chat-completions.js`、`app/deepseek.js` 原生支持 OpenAI 兼容网关、DeepSeek（默认 `deepseek-flash`，主动设置 `thinking: { type: "disabled" }` 降延迟）、Gemini Live（`gemini-4-live`）、OpenRouter、Ollama（默认 `qwen3-vl:2b-instruct`）等。
  3. **硬件级防误操作与接管熔断**：`app/headless/runner.js` 与 `app/input-guard.js` 在每一步输入前后校验取消信号（`AbortSignal`）、前台窗口句柄一致性与 `movedDuringAction`（物理鼠标移动/键盘输入立即抛 `Paused · You took control`）。
  4. **极速 Overlay 覆盖层**：`app/overlay.js` 支持 `label` / `box` / `line` / `numbers`，文本提交到渲染中位延迟 ~7.7ms。
- **源码中发现的关键缺口（LingPaw 必须补齐）**：
  1. **缺少原生 `drag`（拖拽）动作**：`app/native.js` Windows 驱动仅封装了 `SetCursorPos`、`mouse_event`（left/right click、wheel）与 `SendInput`（keyboard），`app/commands.js` 的 `actions` 枚举无 `drag`。自走棋上阵、换位、给装备、卖棋子高度依赖拖拽。
  2. **未启用 `setContentProtection(true)`**：`app/main.js` 目前是通过 `overlay.hide()` / 临时隐藏栏避让截屏；LingPaw 的常驻桌宠必须显式开启 `setContentProtection(true)`。
  3. **Windows UIA 控件树对游戏模拟器无效**：`app/controls/windows.js` 通过 PowerShell 调用 .NET UI Automation 枚举原生控件，但安卓模拟器里的游戏画面为单一渲染画布，UIA 无法读出棋子/商店按钮，必须走视觉 + 语义槽位映射。
  4. **Windows Headless 截屏较慢**：`app/headless/capture.js` 在 Windows 下通过拉起 `powershell.exe` 调 GDI `CopyFromScreen` 截屏，单帧开销过高，不适合游戏高频门控。

---

## 2. 关联开源项目实测核验表

| 项目 | 仓库 | 许可证 | Stars（2026-12） | 核心能力与 LingPaw 定位 |
| :--- | :--- | :--- | ---: | :--- |
| **Opensky** | `saadkamal/opensky` | **MIT** | 3,228 | 桌面代理驱动、归一化动作协议、安全接管与多模型网关参考底座 |
| **Project AIRI** | `moeru-ai/airi` | **MIT** | 52,400 | 桌宠架构先例：从 Tauri 迁回 Electron 的实战佐证 |
| **scrcpy** | `Genymobile/scrcpy` | **Apache-2.0** | 158,331 | 安卓设备低延迟投屏与 `sdk`（InputManager）绝对坐标后台触控协议 |
| **MaaFramework** | `MaaXYZ/MaaFramework` | **LGPL-3.0** | 5,374 | 内置轻量 OCR、模板匹配，以及 **MuMu 12 `EmulatorExtras` 无损极速截图/触控增强**（若使用须通过动态库/独立进程边界遵守 LGPL-3.0） |
| **Sherpa-ONNX** | `k2-fsa/sherpa-onnx` | **Apache-2.0** | 16,669 | 离线轻量唤醒词（~3.3MB）与本地语音识别（P1 语音陪伴） |
| **Kokoro-82M** | `hexgrad/kokoro` | **Apache-2.0** | 10,850 | 纯 CPU 实时 TTS（P1 低资源语音输出） |
| **CosyVoice** | `QwenAudio/CosyVoice` | **Apache-2.0** | 24,772 | 低延迟高自然度中文流式 TTS（P1 进阶语音输出） |
| **OmniParser** | `microsoft/OmniParser` | **CC-BY-4.0**（非 MIT） | 25,686 | 通用图标检测；**不纳入核心依赖**（协议与重模型开销均不适合自走棋 MVP） |
| **tft-oracle** | `gregario/tft-oracle` | **MIT** | 1 | 国际服英文 TFT MCP Server（最后更新 2026-05）；仅参考其 MCP Schema 设计，**不可直接用于国服《金铲铲之战》** |

---

## 3. 对原 Deep Research 报告的 5 处关键工程纠偏

1. **MuMu 模拟器 12 默认 ADB 端口是 `16384` 而非 `7555`**：
   - `7555` 是旧版 MuMu 6 的端口；**MuMu 12** 0 号机默认端口为 **`127.0.0.1:16384`**（多开依次 +32：`16416`、`16448`），可通过 `MuMuManager.exe` 或模拟器右上角问题诊断查询。
   - **重要避坑**：MuMu 12 若开启“应用后台保活运行”会导致虚拟 Display ID 变化从而出现截屏黑屏，自动化接入时务必关闭该选项。
2. **Opensky 源码是 CommonJS JavaScript 而非 TypeScript，且没有内置 `drag`**：
   - 后续复用或借鉴 Opensky 时不要预设 TS 工程配置，且需自行补齐桌面 `drag` 原语。
3. **`OmniParser` 主协议为 `CC-BY-4.0`（且下游检测权重常涉 AGPL 争议），并非 MIT**：
   - 我们面向《金铲铲之战》采用**固定分辨率 ROI 槽位 + 轻量中文 OCR + 头像/图标模板匹配**，速度（<50ms）与准确率远优于通用屏幕解析器，彻底绕开此风险。
4. **`gregario/tft-oracle` 无法直接覆盖国服《金铲铲之战》**：
   - 《金铲铲之战》国服存在多赛季并行与本地化译名/平衡微调，应结合国服公开静态数据源构建本地赛季 JSON/SQLite 知识库：
     - **腾讯官方专区静态 JSON**（`game.gtimg.cn/images/lol/act/tftzlkauto/json/...`，含国服当季英雄、羁绊、装备与阵容数据）
     - **CommunityDragon 简体中文包**（`raw.communitydragon.org/latest/cdragon/tft/zh_cn.json` 与 `plugins/rcp-be-lol-game-data/global/zh_cn/v1/items.json`，规范字段与图标资源）
     - 必要时辅以官方/社区公开的当季阵容速查表作为初始策略锚点。
5. **MVP 阶段不必自研 Rust `napi-rs` 截屏插件**：
   - 本机未装 Rust 工具链，且 MVP 目标是 Windows 下的安卓模拟器《金铲铲之战》——通过模拟器侧 `MuMuExtras` / `scrcpy` 视频流 / ADB 截屏，完全绕开了 Windows WGC 亮黄框问题，还能实现**后台静默触控不抢鼠标**。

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

- **OS**：Windows（PowerShell 7 `pwsh`）
- **GPU**：NVIDIA GeForce RTX 4060 Laptop GPU（**8 GB VRAM**，驱动 566.26）——足以本地流畅运行 `qwen3-vl:2b/4b`（4-bit）、`RapidOCR`、`Sherpa-ONNX`、`Kokoro-82M`
- **RAM**：32 GB
- **已就绪工具**：`node`、`npm`、`pnpm`、`uv`、`ffmpeg`、`docker`、`colab`、`gh`、`git`
- **尚未就绪工具**：`adb`（安装 MuMu 12 后自带，或独立装 Android platform-tools）、`scrcpy`、安卓模拟器本体、`rustc`/`cargo`（MVP 暂不需要）
