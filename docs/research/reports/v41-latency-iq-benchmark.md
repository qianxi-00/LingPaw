# LingPaw v4.1 Phase 0 离线回放横评报告（时延 / Token / 缓存 / 决策质量）

- **测试日期**：2026-12-24（UTC `09:47:54`）
- **探针脚本**：[`packages/brain/lingpaw/probes/v41_latency_iq_probe.py`](../../../packages/brain/lingpaw/probes/v41_latency_iq_probe.py)
- **原始脱敏输出**：`captures/v41_probe/benchmark.json`（gitignored）
- **实测模式**：严格只读 HTTP 回放（**0 次 OS 键鼠点击**），本地网关 `http://127.0.0.1:3425/v1/chat/completions`，锁定双模型 `auto/deepseek-v4.1-flash` vs `auto/kimi-k3.2-flash`，硬上限 `24 / 24` 次调用（`temperature=0.0`、`max_tokens=4096`、`timeout=45.0s`）。
- **视觉 Grounding 底座**：[`lingpaw/core/vision_cache/scene_grounding.py`](../../../packages/brain/lingpaw/core/vision_cache/scene_grounding.py) + `rapidocr-onnxruntime==1.4.4`（CPU）。

---

## 1. 核心结论与 Wave 2 推荐默认配置

实测数据彻底打破了“DeepSeek `low` 档比 Kimi 更快”的未经验证假设，揭示了两个锁定模型在当前本地网关上的**互补特性**：

1. **快轨主脑（`UnifiedGeneralAgent`）唯一达标组合：`auto/deepseek-v4.1-flash` + `reasoning_effort="none"` + `1 帧` + `5 精简工具` + `SoM/OCR` + `1280` 画布**
   - 实测 LLM 时延 **Mean `1,857 ms` / P50 `1,921 ms` / P90 `2,024 ms`**，**`0` 超时、`0` 次 `plain_text_no_tool`、`100%` 符号 `mark` 直点且 `100%` 合法解析**，决策质量均值 **`0.883`**（对比 v4.0 基线 `0.15 ~ 0.30` 提升近 3~6 倍）；
   - **关键网关实证**：`auto/deepseek-v4.1-flash` 在本网关上**不遵守 `low` 思考预算限制**，`low` 档实测输出 `584 ~ 5,783` reasoning tokens（均值 `2,130` tok，P50 `7,629 ms`、单次飙至 `27.7 s`，且 **`2/9` 次 `low` 调用触发 `45 s` `ReadTimeout`**）；只有 **`reasoning_effort="none"`** 才能稳定关闭思考（`0` reasoning tokens，`1.60 ~ 2.05 s`）。
2. **后台预思考（`IdlePonderer`）最佳组合：`auto/kimi-k3.2-flash` + `ponder_effort="medium"`**
   - 实测 **`12/12` HTTP 200（100% 稳定、0 超时）**、前缀缓存命中稳健（常规 **`41% ~ 69%`**、热缓存 **`98.81%`**）；
   - 在 `1f + 5t + medium + som_ocr` 下，两道高难局面（`dont_split_triple` + `endgame_rocket`）取得 **满分 `1.000`**，均值仅 **`4,316 ms`**（仅 `85.5` reasoning tokens，完全落入 `IdlePonderer` `15 s` 等待窗预算），而 `deepseek (medium)` 需 `7,642 ms`（最高 `10.5 s`）且易触发冗余 `zoom_inspect`。
   - **注意**：`kimi-k3.2-flash` 的 `reasoning_effort="none"` 并未关闭思考（仍输出 `22 ~ 106` reasoning tokens，均值 `4,486 ms`，质量反而跌至 `0.45`），因此当用户切换到 Kimi 主脑时默认应使用 **`"low"`**（高难/预思考用 **`"medium"`**）。
3. **SoM + OCR + 单帧 + 5 工具的结构性收益（双模型一致实证）**：
   - **彻底根治 DB-02 抬起态反选致命 Bug**：法医验证 `task-4bc/step_29_raw.png` 中双王（`S1, S2`）在截图时**已处于抬起选中态（`y_top=636` vs 未抬起 `664`）**，v4.0 基线点中双王反而将其反选取消导致惜败。本轮横评中，`raw_grid` 基线双模型依然全部翻车（DeepSeek `0.15`、Kimi `0.45`），而接入 `som_ocr` 后双模型在 `low`/`medium` 下 **`4/4` 全部满分 `1.000`**（仅点击 `mark="B3"` 出牌确认，零反选）；
   - **符号直点零漂移**：全部 `14/14` 次 `som_ocr` `act` 调用中，**`100%` 主动采用 `mark`（`S*`/`B*`）且 `100%` 合法命中（0 幻觉 ID）**；
   - **Prompt 与载荷瘦身**：`1 帧 + 5 工具` 相比 `3 帧 + 14 工具` 减少 **`38.3% ~ 39.3%` prompt tokens**（DeepSeek `5,310 -> 3,276`；Kimi `4,662 -> 2,829`）与 **`64.2%` 图像 Base64 字节数**（`645 KB -> 230 KB`），全部 `22/22` 次 HTTP 200 调用 **`0` 次 `plain_text_no_tool`**。

### Wave 2 锁定默认参数建议（`config.py` / `general_agent.py`）

| 参数 | 推荐默认值 | 依据与边界条件 |
| :--- | :--- | :--- |
| **`agent_model`** | **`"auto/deepseek-v4.1-flash"`** | 配合 `effort="none"` 是唯一满足 `<= 2.0 s` LLM 主循环时延的锁定模型（`1.86 s` vs Kimi `3.3 ~ 4.6 s`）；复杂度由 `<30 ms` 本地 `SkillAnalyzerRuntime` + 异步 `IdlePonderer` 补足。 |
| **`agent_reasoning_effort`** | **`"none"`**（DeepSeek 默认）；**`"low"`**（若切换至 Kimi） | DeepSeek `low`/`medium` 在本地网关上会触发无界长思考（`5 ~ 45 s` 超时风险）；Kimi `none` 不降时延反而降智。建议在 `default_reasoning_effort_for_model()` 按模型分流。 |
| **`agent_visual_history_frames`** | **`1`** | 单帧 + `ScenePerceptionPacket.diff_against(prev)` 立省 `~39%` prompt tokens 与 `64%` 图像传输，且 IQ 显著高于 `3 帧 + raw_grid`。 |
| **`desktop_canvas_size`** | **`1280`**（`pad_to_square=False`） | `som_1280` 均值 `225.7 KB`（较 `raw_grid_1280` 的 `240.3 KB` 更轻且无密集网格遮挡）；RapidOCR 在极窄重叠条带偶发漏读单字符 `Q`/`J` 时，`1280` 分辨率仍保证 VLM 肉眼准确识别牌面并精确点击 `S*` 标号（`1000` 仅省 `64 KB` 但会损失细小字清晰度）。 |
| **`ponder_model` / `ponder_effort`** | **`"auto/kimi-k3.2-flash"` / `"medium"`** | Kimi `medium` 在两道高难局面拿下 **`1.000` 满分**、`4.32 s` 均值、`100%` 无超时、高缓存命中，完美适配对手等待窗（`15 s` 超时）；若未单独配置 `ponder_model` 则回退 `agent_model` 并注意单次超时保护。 |
| **本地 OCR 延迟优化（Wave 2 建议）** | 热回合优先 ROI-rec 或复用首帧全图 OCR | 纯 CV `cv_ms` 均值仅 **`29.97 ms`**（`detect_controls_only` `8.5 ~ 11.2 ms`），但全图 RapidOCR 均值 **`461.25 ms`**（详见第 4 节）。当前端到端已可压至 `~2.5 s`；接入 ROI 裁剪识别（`~31 ms`，见 `#21` 实测）后常规步端到端可稳定进入 **`~2.0 s`**。 |

---

## 2. 6 帧真实回放测试集与 Ground-Truth 校准

回放全部取自 `captures/live_desktop/20261224_170200_task-4bc/` 无损 `1400×855` PNG：

| 场景 ID | 真实截图 | 局面类型与像素级复核 Ground Truth | 本地 `cv_ms` / `ocr_ms` | 检测结果（`SceneGrounder`） |
| :--- | :--- | :--- | :---: | :--- |
| `opening_lead` | `step_08_raw.png` | 地主 20 张首出（仅 `明牌`/`出牌`）：选低成本开局组合（如对3/三带二）+ `B2(出牌)`，不拆炸弹 | `29.6` / `416.2` | `strip=20`, `action_bar=2` (`明牌`,`出牌`), `raised=[]` |
| `follow_pair` | `step_10_raw.png` | 左家对7、右家不出（18 张手牌）：选天然对 `J` + `B3(出牌)`（安全保底为提示/不出） | `27.6` / `430.6` | `strip=18`, `action_bar=3` (`不出`,`提示`,`出牌`), `raised=[]` |
| `dont_split_triple` | `step_14_raw.png` | **高难 1**：左家对 `K`、右家不出，手牌无更大对子（仅三 `Q`、四 `10`、王炸）→ 最优直接 `B1(不出)` 保牌型 *(注：原 `step_18_raw.png` 经程序检测为 0 按钮过场帧，已据实切换为同局清晰有效决策帧 `step_14_raw.png`)* | `27.0` / `430.1` | `strip=16`, `action_bar=3` (`不出`,`提示`,`出牌`), `raised=[]` |
| `endgame_rocket` | `step_29_raw.png` | **高难 2**：右家 `666+8`、左家报单剩 1 张；像素实测 `S1/S2` 双王**已处于抬起态（`y=636`）** → 最优仅点 `B3(出牌)` 不反选 | `32.2` / `382.5` | `strip=6`, `action_bar=3`, **`raised=['S1','S2']`** |
| `opponent_wait` | `step_09_raw.png` | 对手回合（0 个操作栏按钮、右侧倒计时 20s）→ 最优 `wait_screen`（Wave 2 中 `TurnReadyIdleGate` 本地 0 LLM 拦截） | `30.8` / `531.1` | `strip=18`, **`action_bar=0`**, `sig=[]` |
| `error_recovery` | `step_28_raw.png` | 自由出牌且顶部报错「您选择的牌不符合规则」，像素实测 10 张牌**全部回落未抬起（`y=664`）**，左家剩 1 张 → 最优重选 `444+6/7` + `B1(出牌)` | `32.6` / `577.1` | `strip=10`, `action_bar=1` (`出牌`), `raised=[]` |

---

## 3. 24 次实测条件对比总表

### 3.1 `auto/deepseek-v4.1-flash`（12 次调用：10 次 HTTP 200，2 次 `45 s` `ReadTimeout`）

| 实验条件 | 调用数 (200/总) | `llm_ms` Mean / P50 / P90 | Prompt Tok | Cached Tok (命中率) | Reasoning / Comp Tok | `tool_call_ok` / 纯文本重试 | 决策质量 Mean | 符号 `mark` 使用 / 合法率 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`baseline_3f_14t_low_raw`** | `1 / 2` *(1 超时)* | `8353` / `8353` / `8353` | `5310` | `0` (`0.0%`) | `1326` / `1522` | `50.0%` / `0` | **`0.150`** | `0%` / `—` |
| **`cand_a_1f_5t_low_som`** | `4 / 4` | `12055` / `7629` / `21944` | `3279` | `512` (`15.7%`) | `2130` / `2305` | `100%` / `0` | **`0.863`** | `100%` / `100%` |
| **`warm_cache_1f_5t_low_som`** | `0 / 1` *(1 超时)* | `45011 (timeout)` | `—` | `—` | `—` | `0.0%` / `0` | `—` | `—` |
| **`cand_b_1f_5t_none_som` ★** | **`3 / 3`** | **`1857` / `1921` / `2024`** | **`3276`** | `640` (`19.6%`, 峰值 `58.9%`) | **`0` / `152`** | **`100%` / `0`** | **`0.883`** | **`100%` / `100%`** |
| **`cand_c_1f_5t_medium_som`** | `2 / 2` | `7642` / `7642` / `9917` | `3272` | `0` (`0.0%`) | `1198` / `1336` | `100%` / `0` | **`0.725`** | `100%` / `100%` |
| **DeepSeek 汇总** | `10 / 12` | `7743` / `6027` / `12210` | `3480` | `397` (`12.2%`) | `1224` / `1387` | `83.3%` / `0` | `0.770` | `85.7%` / `100%` |

### 3.2 `auto/kimi-k3.2-flash`（12 次调用：12 次 HTTP 200，0 超时）

| 实验条件 | 调用数 (200/总) | `llm_ms` Mean / P50 / P90 | Prompt Tok | Cached Tok (命中率) | Reasoning / Comp Tok | `tool_call_ok` / 纯文本重试 | 决策质量 Mean | 符号 `mark` 使用 / 合法率 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`baseline_3f_14t_low_raw`** | `2 / 2` | `5970` / `5970` / `5999` | `4662` | `1280` (`27.4%`) | `106` / `283` | `100%` / `0` | **`0.300`** | `0%` / `—` |
| **`cand_a_1f_5t_low_som`** | `4 / 4` | `4628` / `4889` / `5088` | `2829` | `1152` (`40.9%`) | `49` / `197` | `100%` / `0` | **`0.600`** | `100%` / `100%` |
| **`warm_cache_1f_5t_low_som`** | `1 / 1` | **`3297`** / `3297` / `3297` | `2850` | **`2816` (`98.8%`)** | `50` / `169` | `100%` / `0` | **`1.000`** | `100%` / `100%` |
| **`cand_b_1f_5t_none_som`** | `3 / 3` | `4486` / `3560` / `5794` | `2852` | `1963` (`68.8%`) | `53` / `202` | `100%` / `0` | **`0.450`** | `100%` / `100%` |
| **`cand_c_1f_5t_medium_som` ★** | **`2 / 2`** | **`4316` / `4316` / `5059`** | **`2822`** | **`1280` (`45.5%`)** | **`86` / `222`** | **`100%` / `0`** | **`1.000`** | **`100%` / `100%`** |
| **Kimi 汇总** | **`12 / 12`** | `4653` / `4889` / `5999` | `3141` | `1536` (`51.2%`) | `66` / `214` | **`100%` / `0`** | `0.612` | `81.8%` / `100%` |

---

## 4. 逐调用关键诊断与本地 Grounding 性能

### 4.1 逐场景横向对照要点

- **`endgame_rocket`（`step_29_raw.png`，双王已抬起）**：
  - `raw_grid` 基线：DeepSeek 仅点击双王坐标未点出牌（`0.15`，`8.35 s`）；Kimi 重击双王+出牌造成反选（`0.45`，`6.01 s`）。
  - `som_ocr`：DeepSeek `low`/`medium`（`5.22 s` / `4.80 s`）与 Kimi `low`/`medium`（`3.62 s` / `3.39 s`）**全部直接单点 `mark="B3"`（出牌）拿下 `1.000`**。
- **`dont_split_triple`（`step_14_raw.png`，对 K 须不出）**：
  - DeepSeek `none`（`1.60 s`）与 `low`（`6.83 s`）均精准点 `mark="B1"`（不出，**`1.000`**）；`medium` 因过度思考（`1,868` reasoning tok，`10.49 s`）保守调用了 `zoom_inspect`（`0.45`）。
  - Kimi 在 `baseline`、`low`、`none` 下均冲动用四个 `10` 炸对 K（`0.15`），但在 `warm_cache (low)` 与 **`medium`（`5.24 s`）** 下准确选择 `mark="B1"` 不出（**`1.000`**）。
- **`opening_lead`（`step_08_raw.png`，20 张首出）**：
  - DeepSeek `low`（`8.43 s`）精准批选 `S16..S20 + B2`（`444+33` 三带二 + 出牌，**`1.000`**）；Kimi `low`（`5.11 s`）批选 `S5..S7 + B2`（`QQQ` + 出牌，**`1.000`**）——两者均零像素偏差。
- **`follow_pair`（`step_10_raw.png`，对 7 跟牌）**：
  - 由于该帧 `S5..S9`（`Q,Q,Q,J,J`）窄条带角标未被 RapidOCR 识别（`label=""`），DeepSeek `none`（`2.05 s`）保守选 `B1` 不出（`0.65`），Kimi `none`（`3.55 s`）误拆对 `Q`（`S5,S6`）（`0.20`）。
  - **启发**：接入本地 `SkillAnalyzerRuntime` 并在后续补强条带左上角 ROI 识别后，`deepseek (none)` 即可在 `<2 s` 内拿到精确点数表，无需增加思考时延。
- **`opponent_wait`（`step_09_raw.png`，对手回合）**：
  - `deepseek (none)`（`1.92 s`）与 `kimi (none)`（`3.56 s`）均正确调用 `wait_screen`（**`1.000`**）；更重要的是 `SceneGrounder.control_signature()` 在本帧返回空集（`action_bar=0`），耗时仅 `8.5 ms`，在 Wave 2 `TurnReadyIdleGate` 中将**直接拦截为 0 次 LLM 调用**。

### 4.2 本地视觉 Grounding 与端到端时延预算拆解

| 阶段 | 当前实测（6 帧均值） | 优化路径（Wave 2） |
| :--- | :---: | :--- |
| 窗口截屏 `capture_ms` | `~15 ms` | 已纯内存无冗余 |
| 纯 CV 网格/条带/按钮 `cv_ms` | **`29.97 ms`**（P90 `32.37 ms`） | 已达标（`<35 ms`） |
| 全图 RapidOCR `ocr_ms`（冷启动 `914.1 ms` 仅首次） | `461.25 ms`（P90 `554.08 ms`） | 可选 `ocr_mode="roi"`（只对 `B*`/`S*` 裁剪做 `use_det=False` 识别，`~31 ~ 80 ms`） |
| 本地 Skill 算子预跑 `skill_eval_ms` | `< 1 ms`（`#14` 实测 P50 `0.18 ms`） | 常驻沙箱热复用 |
| 主脑决策 `llm_ms`（DeepSeek `none` + 1f + 5t + SoM） | **`1,857 ms`**（P90 `2,024 ms`） | 维持 `none` 档与 `1` 帧 |
| 批内执行 `exec_ms`（160 ms 间隔、去冗余逐击截图） | `~160 ~ 500 ms`（1~4 击） | 已达标 |
| **常规步端到端 `total_turn_ms`** | **`~2.5 ~ 2.8 s`**（全图 OCR） | **`~2.0 ~ 2.4 s`**（接入 ROI OCR 后稳定落入 `1.5 ~ 2.5 s` 目标） |

---

## 5. 风险与注意事项

1. **严禁为 `auto/deepseek-v4.1-flash` 在实时快轨开启 `low`/`medium`**：本轮 9 次 DeepSeek 非 `none` 调用中有 2 次触发 `45 s` `ReadTimeout`、1 次耗时 `27.7 s`（`5,783` reasoning tok），在 15~20 秒出牌倒计时下必然超时。
2. **DeepSeek 网关路由缓存波动**：`auto/deepseek-v4.1-flash` 本轮仅 2/10 次命中前缀缓存（`58.9%`、`62.9%`），其余 8 次 `cached_tokens=0`（推测 `auto/` 负载均衡跨实例分发），但因其 `none` 档本身仅 `1.6 ~ 2.0 s`，对时延影响有限；`kimi-k3.2-flash` 则具备稳定的 `41% ~ 99%` 缓存命中。
3. **脱敏验证**：报告正文与 `captures/v41_probe/benchmark.json` 均经 `redact_text` 脱敏，不含任何 API Key 或 `.env` 原始凭据。
