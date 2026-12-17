# LingPaw（灵爪）— Agent Working Guide

LingPaw is an open-source embodied AI desktop pet built on ideas and components from `saadkamal/opensky` (MIT). It watches the screen at low cost, chats by your side, and lends a paw in turn-based games.

**North Star (Phase 1 MVP):** Windows-only. Independently observe, reason about, and play one full match of **《金铲铲之战》 (Golden Spatula)** inside a Windows Android emulator with low API cost and fast turn latency.

---

## Session Continuity Protocol (Read First, Update Before Ending)

This repository is developed agent-first across multiple sessions and tools. Keep continuity tight:

1. **On session start:** Read [`docs/STATUS.md`](docs/STATUS.md) first to load the current phase, active blockers, and next verified step.
2. **Before ending any work session or milestone:** Update [`docs/STATUS.md`](docs/STATUS.md) (completed work, changed assumptions, exact next step). Whenever a technical choice is made or reversed, append/update an ADR entry in [`docs/DECISIONS.md`](docs/DECISIONS.md).
3. **Single source of truth:** Keep each fact in one file. Do not duplicate checklists or architecture specs across `AGENTS.md`, `README.md`, and `docs/`.

---

## Context Pointers (Read On Demand)

| Document | Read when… |
| :--- | :--- |
| [`docs/STATUS.md`](docs/STATUS.md) | Starting any session, planning next work, or handing off. |
| [`docs/DECISIONS.md`](docs/DECISIONS.md) | Choosing tools/stacks, changing architecture, or resolving open trade-offs. |
| [`docs/MVP_PLAN.md`](docs/MVP_PLAN.md) | Preparing the 《金铲铲之战》 MVP environment, emulator, models, or build milestones. |
| [`docs/RESEARCH.md`](docs/RESEARCH.md) | Integrating `opensky`, MuMu/ADB/`scrcpy`/`MaaFramework`, JCC data sources, or evaluating models. |
| [`docs/VISION_AND_PRD.md`](docs/VISION_AND_PRD.md) | Designing L0–L3 interaction flows, OpenPet asset formats, overlay UX, or P0/P1/P2 scope. |

---

## Engineering & Compliance Guardrails

- **Windows-first for MVP:** Target Windows 10/11 only until the MVP match loop succeeds; keep platform-specific adapters behind clean interfaces so macOS/Linux can be added later.
- **Human takeover & rate fuse:** Any desktop/mouse automation must yield immediately on physical mouse movement (`>6px`), keyboard input, or `Esc`, invalidate in-flight async calls via a session counter, and enforce a hard-coded turn-based rate fuse (`<= 3 actions/sec`).
- **Transparent input only:** Use standard OS user-mode APIs (`SendInput` / Accessibility) or standard Android emulator debug/control channels (ADB / `scrcpy` / `EmulatorExtras`). Never touch game memory, kernel drivers, input-flag spoofing, or real-time competitive games (FPS/MOBA).
- **MIT license firewall:** Core repository remains MIT. Never bundle proprietary Live2D Cubism Core binaries, Spine runtimes, CC-BY-only/AGPL weights, or unlicensed game/pet artwork; integrate non-MIT ecosystems strictly via external plugin/process boundaries.
- **Secrets & runtime artifacts:** Keep API keys in `.env` (gitignored) and central config. Never commit keys, real match screenshots, recordings, or raw logs.
- **Minimalism (YAGNI):** Validate the narrowest end-to-end slice before building generic abstractions. Prefer verified local CLI/library outputs over assumptions.

---

## Git Workflow

- **Default branch for work:** `dev`. Create short-lived branches from `dev`: `feat/<topic>`, `fix/<topic>`, or `agent/<topic>`.
- **Branch promotion:** Strictly one-way `dev -> test -> prod`, then `prod -> main` on release. Never commit directly to `test`, `prod`, or `main`.
- **Commit identity (GitHub):** Verify `git config --local user.name` is `"Qian Xi"` and `user.email` is `"1964055097@qq.com"`.
- **Commits:** One logical change per commit; explain *why* in the message.
