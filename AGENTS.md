# LingPaw（灵爪）— Agent Working Guide

LingPaw is an open-source embodied AI desktop pet inspired by `saadkamal/opensky` (MIT). It observes the screen at low cost, chats by your side, and lends a paw in turn-based games.

**North Star (Phase 1 MVP):** Windows 10/11 only. Under explicit per-match human authorization, independently observe, reason about, and complete full matches of **《金铲铲之战》 (Golden Spatula)** inside MuMu Emulator 12 with strict safety takeover guarantees, verified action feedback, low API cost, and predictable turn latency.

---

## 1. Session Continuity Protocol (Read First, Update Before Ending)

This repository is developed agent-first across multiple tools (Codex, Claude Code, Antigravity/Gemini). Follow this protocol strictly:

1. **On session start:** Read [`docs/memory/STATUS.md`](docs/memory/STATUS.md) first to load the active phase, blockers, and next verified step. When orchestrating multi-agent / cross-machine work in Alma Herdr, follow [`docs/workflow/ALMA_COLLAB_PROTOCOL.md`](docs/workflow/ALMA_COLLAB_PROTOCOL.md).
2. **Before ending any session or milestone:**
   - Update [`docs/memory/STATUS.md`](docs/memory/STATUS.md) (completed work, empirical findings, changed assumptions, exact next step).
   - Whenever an architectural choice is approved, modified, or superseded, update [`docs/adr/DECISIONS.md`](docs/adr/DECISIONS.md).
   - For major cross-agent reviews or milestone handoffs, archive a dated note in [`docs/memory/handoffs/`](docs/memory/handoffs/).
3. **Single source of truth:** Keep each fact in one canonical file. Never drop ad-hoc markdown files flat into `docs/` or repository root, and never duplicate milestone checklists across multiple files.

---

## 2. Repository & Documentation Directory Map

| Path | Role & Responsibility | Agent Read / Write Rule |
| :--- | :--- | :--- |
| `AGENTS.md` | Master collaboration protocol, directory map, safety & Git rules (`CLAUDE.md` / `GEMINI.md` point here). | Read on entry; edit only when repository governance or layout changes. |
| `docs/README.md` | Documentation taxonomy index and single-source-of-truth routing guide. | Read when adding new documentation files. |
| `docs/memory/` | **Live Memory & Handoffs.** `STATUS.md` tracks live project state; `handoffs/` stores cross-agent review & milestone handoff logs. | **Read `STATUS.md` first every session; update before session end.** |
| `docs/specs/` | **Product Specs.** `VISION_AND_PRD.md` defines L0–L3 interaction flows, OpenPet format tiers, and product scope. | Read when designing UX/pet features; keep aligned with accepted ADRs. |
| `docs/adr/` | **Architecture Decisions.** `DECISIONS.md` records `Accepted` / `Proposed` / `Deferred` / `Superseded` ADRs. | Read before changing stacks or boundaries; append/update ADRs on decisions. |
| `docs/plans/` | **Implementation Plans.** `phase1-mvp-plan.md` (`v2.1`) is the canonical engineering blueprint & M0–M6 milestone gate matrix. | Read before implementing M0–M6 tasks; update version header on plan revisions. |
| `docs/research/` | **Research & Empirical Reports.** `ecosystem-research.md` holds upstream source audits; `reports/` stores M0–M6 probe & benchmark outputs. | Read when integrating upstream tools; write measured probe/eval reports to `reports/`. |
| `docs/workflow/` | **Multi-Agent Collaboration Protocol.** `ALMA_COLLAB_PROTOCOL.md` defines the 9-unit Alma Herdr Legion roster, harness concurrency/effort caps, and dual-speed heterogeneous review SOP. | Read before spawning subagents/threads across local & `winbox` in Alma Herdr. |
| `protocol/` | *(M1+)* Cross-process JSON Schema contracts (`lingpaw-protocol.v1.json`) between Python Brain and Electron Stage. | Treat as strict contract; validate both sides on any schema bump. |
| `profiles/` | *(M2+)* Deterministic resolution ROI tables (`jcc_16_9.json`) and locked-season minimal rule snapshots (`jcc_<season>_rules_snapshot.json`). | Version-tag every game profile (`game/region/season/patch/mode/source/updated_at`). |
| `packages/brain/` | *(M0+)* Python (`uv` + FastAPI/WS) sidecar: emulator drivers, native input guard, single-consumer safety gate, OCR/CV pipelines, rule engine, and LLM router. | Enforce 5-unit thread isolation (`AsyncIO` / `InputGuard` / `VisualPool` / `Planner` / `SingleExecutor`) and offline `pytest`/`ruff`/`mypy` gates. |
| `apps/desktop-stage/` | *(M1+)* Electron Windows client: M1 minimal control bar, M6 `setContentProtection(true)` transparent pet stage, sandboxed `lingpaw-asset://` protocol, and L2 overlay. | Keep renderer sandboxed; never bundle proprietary Live2D/Spine binaries. |
| `pets/local/` | *(Gitignored)* Local private custom pet packs (e.g., user GIF packs) for personal testing. | **Never commit** third-party or unlicensed pet assets to Git. |
| `captures/` & `runs/` | *(Gitignored)* Local calibration screenshots, recordings, and `Six Clocks` per-action JSONL logs. | **Never commit** raw match screenshots, recordings, or runtime logs. |

---

## 3. Engineering & Compliance Guardrails

- **Windows-first for MVP:** Target Windows 10/11 only until Phase 1 succeeds; isolate OS/emulator specifics behind clean driver interfaces.
- **Immediate human takeover & atomic rate fuse:**
  - M0–M4 enforces strict global takeover: a **single `Esc`**, **any physical keyboard input**, or **physical mouse movement `> 6px`** (captured via a dedicated native input listener thread, supplemented by polling, UI stop button, and `2.5s` WS heartbeat) must trigger lock-free `StopSignal`, increment `session_counter`, cancel queued actions, and release active touch contacts (target `< 50ms` end-to-end).
  - All normal semantic actions flow through a **single-consumer serial queue** enforcing `<= 6 normal actions / 1000ms rolling window` (`>= 160ms` min interval, amended in `ADR-014` for multi-select responsiveness; single-batch cap `<= 14`, `< 50ms` `Ctrl+F12` emergency stop, and real-money hard stop remain unchanged) plus pre-dispatch phase/target/expiry re-verification. Cleanup (`touch_up` / `release_all`) is idempotent and bypasses rate-limiting.
- **Single-match authorization & state allowlist:** One human authorization grants at most **one match** (`EndScreen -> Idle`). Unknown/low-confidence screens pause for human confirmation (zero free-coordinate clicking on unknown popups); payment/store/disenchant screens trigger an immediate Hard Stop.
- **Transparent user-mode interfaces only:** Use standard OS user-mode APIs or standard Android emulator interfaces (`external_renderer_ipc.dll` loaded dynamically at runtime, `scrcpy`, or ADB). Never touch game memory, kernel drivers, input-flag spoofing, commercial bot farms, or real-time competitive games (FPS/MOBA).
- **MIT license firewall:** Core repository remains 100% MIT. Never commit proprietary SDKs, CC-BY/AGPL model weights, emulator DLLs, or unlicensed artwork.
- **Secrets & minimalism (YAGNI):** Keep keys in gitignored `.env` with log redaction. Replace `[Hypothesis]` estimates with measured local probe outputs before building generic abstractions.

---

## 4. Git Workflow

- **Default branch for work:** `dev`. Create short-lived branches from `dev`: `feat/<topic>`, `fix/<topic>`, or `agent/<topic>`.
- **Branch promotion:** Strictly one-way `dev -> test -> prod`, then `prod -> main` on release. Never commit directly to `test`, `prod`, or `main`.
- **Commit identity (GitHub):** Verify `git config --local user.name` is `"Qian Xi"` and `user.email` is `"1964055097@qq.com"`.
- **Commits:** One logical change per commit; run `git diff --check` and explain *why* in the message.
