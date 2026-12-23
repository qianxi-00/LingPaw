# LingPaw v3 通用运行时与桌面端集成验收报告

- **日期**：2026-12-23
- **对应蓝图**：[`docs/plans/phase2-v3-general-runtime-and-cartridge-plan.md`](../../plans/phase2-v3-general-runtime-and-cartridge-plan.md)（`v3.1-revised`）
- **验收分支**：`dev`（合并 Wave 0.5A/B/C、Wave 1A/B/C、Wave 2A/B/C、Wave 3A/B、PTC 校准与 Wave 3 总装后的完整集成基线）

---

## 1. 全量集成质量门禁实测（`dev` 连续双跑全绿）

| 检查项 | 执行命令 | 实测结果 | 结论 |
| :--- | :--- | :--- | :---: |
| **Python 全量单测（Run 1）** | `uv run pytest -q` | **`963 passed`, 1 warning in `59.45s`**（0 failed，warning 为既有 Starlette `httpx` 弃用提示） | **PASS** |
| **Python 全量单测（Run 2 连续）** | `uv run pytest -q` | **`963 passed`, 1 warning in `59.16s`**（0 failed，零抖动） | **PASS** |
| **Python 静态检查** | `uv run ruff check .` | **`All checks passed!`**（0 errors） | **PASS** |
| **Python 严格类型检查** | `uv run mypy lingpaw`（`--strict`） | **`Success: no issues found in 102 source files`**（0 errors） | **PASS** |
| **Electron 舞台 + 跨进程 E2E（Run 1）** | `pnpm test` | **`75 passed, 0 failed, 0 skipped`**（含 13 项原 v1 回归 + 真实 Python↔Node 跨进程 E2E） | **PASS** |
| **Electron 舞台 + 跨进程 E2E（Run 2 连续）** | `pnpm test` | **`75 passed, 0 failed, 0 skipped` in `2871.3 ms`**（跨进程 E2E `1551.85 ms`） | **PASS** |
| **`core/` 零游戏专属词隔离门禁** | `rg -i "jcc\|hextech\|satchel\|carousel\|金铲铲\|海克斯" packages/brain/lingpaw/core` | **0 matches（exit 1）** | **PASS** |
| **MIT 许可防火墙** | 核查 `pyproject.toml` / `uv.lock` / `package.json` | 仅新增 MIT `comtypes==1.5.0`；零非 MIT 源码/权重/私钥入库 | **PASS** |

---

## 2. 已完成并经独立只读复审批准的模块清单

全部 10 个核心实施/校准分支均经独立只读交叉审查（发现的 P0/P1 缺陷全部闭环复验 `APPROVE` 后才零冲突合入 `dev`）：

1. **Wave 0.5 前置探针**：`uia_probe`（`a6164f0`）、`qwen_live_probe`（`c1c7347`）、`ptc_shadow_eval` + 零安全妥协校准（`b3afda1` + `c00dd9c`，真实 LLM `--live` 20/20 = 100%）。详见 [`v3-probes-report.md`](v3-probes-report.md)。
2. **Wave 1A 核心安全与 v2 协议**（`d664c11`）：`TaskScopeGrantManager`（`single_match` / `window_allowlist` / `workspace_scoped`，显式 `os_sandbox_enforced=False`）、`PhysicalInputLeaseManager`（强制 `strict` 接管 + `>= 300 ms` 尾窗、禁止同句柄重入）、`ConfirmGate`（UI 点击 / 实体键独占，零语音审批）、`CoreSafetyRuntime`（同锁判代防旧回调撤防）及单一真源 `protocol/lingpaw-protocol.v2.json`（23 种消息 + `/v2/audio` 11 字节 `!BIIH`）。
3. **Wave 1B Tree-Walk PTC、分级缓存与事件/账本**（`19fa038`）：生产级纯 Python AST Tree-Walk `RestrictedPTCRunner` + `HostToolProxy`（零 `exec`/`eval`/`compile`/`getattr`，超时/急停在真执行器释放前绝不提前退租）、L0–L3 `HotFrameRing`、`UnifiedEnvEventBus`、`PrefixLockedLedger`。
4. **Wave 1C 卡带抽象与 `jcc_s19` 剥离**（`95a827a`）：5 方法 `EnvironmentCartridge` 协议、`CartridgeRegistry`、`JccS19Cartridge` 及 15 个旧模块迁移（保留一周期兼容垫片，敏感词硬停优先于元数据校验，批次回执保留 `uncertain_write`/`cancelled` 索引）。
5. **Wave 2A `windows_desktop` 卡带**（`3edcd96`）：可强杀 MTA COM UIA 子进程（Win32 Job Object `KILL_ON_JOB_CLOSE`、`NUL` stderr 防死锁、`max_in_flight=8`、非阻塞写线程、PMv2 拒返）、DPI V2 抓窗（`SelectObject` 先还原、遮挡先行、移动失效 Epoch）、双层效果核验（仅 `idempotent_nav` 持 `PhysicalInputLease` 允许至多 1 次指针回退，`side_effect_mutating` 严禁自动重试/回退一律返回 `UNCERTAIN`）、`DesktopSafetyGuard`（UAC 硬停、`focus_window` 目标白名单、`pointer_click/drag` `norm_box` 命中测试拦截密码与敏感控件）。
6. **Wave 2B `acp_coding` 卡带**（`9ed8935`）：ACP JSON-RPC 版本协商、挂起态 Win32 Job Object 进程树归属、单次 UI/实体键权限审批 + 超时 auto-deny、并发 `stdout`/`stdin` 防死锁、只读 `stream-json` CLI 兜底。
7. **Wave 2C 双解耦编排器与全双工语音前端**（`45ed5dc`）：`DualDecoupledOrchestrator`（`DeliveryCollector` 说话静默合并交付、任务异常回收）、`VoiceCancelGuard`（声学门控 + 否定词防护）、`QwenAudioLiveAdapter`（跨 `speech_stopped` 0.25s 拼接、`error`/无音频 `response.done` 无 30s 锁阻塞、本地 `< 5 ms` 打断清空）。
8. **Wave 3A Electron v2 双窗舞台**（`b1feaa1`）：`pet-stage` + `overlay-l2` 双窗均启用 `setContentProtection(true)` / `contextIsolation` / `sandbox`（`overlay-l2` 不可聚焦且点击穿透）、`lingpaw-asset://` `realpathSync` 沙箱、OpenPet 11-GIF / 16 方向凝视、WebRTC 16kHz 上行 + 24kHz 原生播放与 `< 5 ms` 清空、多屏异构 DPI 叠加层、Preview-and-Commit 高危确认卡（仅 `event.isTrusted` 点击或 `Ctrl+Enter`/`Ctrl+Backspace`）。
9. **Wave 3B Brain 双通道 WS 服务与配置**（`f05135d`）：`/v2/control`（Loopback `4403` + 双向 HMAC `4401` + `2.5s` 心跳 + 断连急停 + `"voice"` 审批三层拒绝）与 `/v2/audio`（握手后纯二进制 `!BIIH`，100 帧音频洪峰下 `/v2/control` 急停 `< 50 ms` 零队头阻塞，硬件/非 WS 急停同步触发 `0x03 FLUSH_PLAYBACK`）、`SixClocksLogger` v3 脱敏遥测、`config.py` / `.env.example`（含 `DASHSCOPE_API_KEY` 全局脱敏）。
10. **Wave 3 总装与跨进程 Python↔Node E2E**（`2b74a54`）：`core/runtime/v3_bootstrap.py`（卡带无关总装，动态将 `pre_dispatch_guard.requires_confirmation` 接入 `ConfirmGate` 并 fail-closed 物理租约）与 `apps/desktop-stage/test/cross-process-v2.test.js`（真实拉起 Python FastAPI `create_v3_app` 与 Node `BrainClientV2` 跑通完整握手、卡带切换、任务授权、语音拒批/UI 批准、16k→24k PCM 往返与急停 `0x03 FLUSH_PLAYBACK`，退出零孤儿进程）。

---

## 3. 诚实未覆盖项（待真实外设 / 云端凭据 / 模拟器实机补验）

按「证据先于断言」原则，以下 4 项需要真人桌面外设、云端凭据或模拟器实机环境，**当前不宣称已实机通过**，`ADR-010` 保持 `Proposed` 直到下列实机门禁补齐：

1. **百炼真实云端语音门禁**：需在 `.env` 填入 `DASHSCOPE_API_KEY` 与 `DASHSCOPE_WORKSPACE_ID`，实跑 `uv run python -m lingpaw.probes.qwen_live_probe --live` 完成 10 轮问答 + 3 次打断验证，并核实 `session.commentary.append` 与线上协议兼容性。
2. **多屏异构 DPI / 保护窗 / Edge / VS Code 实机矩阵**：当前本机为单屏环境，待连接异构 DPI 双屏（如 150%+100%）并开启 Edge / VS Code / Electron `overlay-l2` 后复跑 `uia_probe --live --iterations 15` 闭环全矩阵。
3. **真人桌面端到端 L0–L3 交互与物理接管实机验收**：在真实可见桌面环境下由真人操作验证高危确认卡片弹窗、物理 `Esc`/键鼠移动 `> 6px` 抢占 `< 50 ms` 与 L2 透明叠加层像素对齐。
4. **（可选）《金铲铲之战》`jcc_s19` 卡带 M4A 真机回归**：待具备登录态与 MuMu 模拟器实机条件时，补跑 `m4_mechanics_smoke.py` 与完整首局闭环。
