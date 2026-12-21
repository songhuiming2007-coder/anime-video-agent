---
name: cloud-dispatch
description: >-
  Zero-UI cloud asynchronous development dispatch for anime-video-agent via GitHub Actions self-hosted
  cloud-dev-worker. Trigger whenever the user wants to hand off a development task to the cloud
  ("派给云端", "交给云端", "丢给云端", "云端异步开发", "我先合盖走人", or any bounded T0/T1 test,
  refactor, or bugfix task the user wants executed, reviewed, fixed, and auto-merged in the cloud
  without touching any web UI).
---

# Cloud Async Dispatch Protocol (Zero-UI → GitHub Actions Worker → Auto-Review → Auto-Merge)

When the user asks you to dispatch a task to the cloud, complete the entire dispatch in **under 30 seconds** so the user can close their laptop immediately. Never ask the user to open any web UI.

## Workflow (4 Strict Steps)

### 1. Translate Natural Language into Bounded Scope (No Guesswork)
Quickly inspect only the target files needed to pin down:
- **Goal** (`--goal`): 1–2 crisp sentences describing root cause and expected behavior change.
- **Title** (`--title`): conventional commit style (e.g. `test(desktop): add unit tests for repoRoot`).
- **Allowlist** (`--allow`, repeatable): exact repo-relative file paths the cloud agent may create or edit (keep `<= 8` files, never mix `pipeline/` and `desktop/` unless `--cross-stack`).
- **Out of Scope** (`--out-of-scope`, repeatable): adjacent files/modules explicitly off-limits.
- **Verify** (`--verify`, optional): exact commands if non-default.

### 2. Mandatory Local Preflight (Fail-Closed Before Touching GitHub)
Run:
```bash
uv run python scripts/cloud_dispatch.py preflight \
  --goal "<goal>" \
  --allow "<path1>" [--allow "<path2>"] \
  [--out-of-scope "<boundary>"]
```
- **If `effective_tier == "T3"` (preflight exits 1)**: STOP immediately. Tell the user which T3 forbidden file(s) matched and state it must be handled locally rather than in the cloud.
- **If `effective_tier == "T2"`**: Inform the user that T2 paths are locked by `.github/CODEOWNERS` (will NOT auto-merge; requires 1 manual GitHub Approve + `stitch-approved` label). Only pass `--allow-t2` if the user explicitly confirms they want a cloud PR for T2.
- **If deliberate-design warnings appear (`N1`/`N4`/`N6`/`N22`/`N11`/`D26`)**: Verify the user isn't asking to undo a deliberate design from `docs/dev/issues/README.md` §三 before dispatching.

### 3. One-Shot Headless Dispatch (Zero Local Model Keys Needed)
For approved **T0 / T1** (or explicitly confirmed T2) tasks, run:
```bash
uv run python scripts/cloud_dispatch.py dispatch \
  --repo songhuiming2007-coder/anime-video-agent \
  --title "<title>" \
  --goal "<goal>" \
  --allow "<path1>" [--allow "<path2>"] \
  [--out-of-scope "<boundary>"] \
  [--notes "<extra technical context>"]
```
This script automatically:
1. Creates a tracking GitHub Issue with scope, risk label, and machine-readable task spec (`<!-- ava-cloud-task-spec ... -->`);
2. Dispatches `.github/workflows/cloud-dev-worker.yml` (`mode=develop`) via `gh` CLI;
3. The cloud runner writes code, runs tests & mutation check in a zero-token sandbox, runs deterministic pre-push `pr_governance.py` + allowlist checks, opens a ready-for-review PR, triggers full CI + Sourcery AI + auto-fix bridge (up to 3 rounds), and auto-Squash-merges into `main` once green with 0 unresolved threads.

### 4. Concise Handoff Receipt (User Can Close Laptop Immediately)
Reply in 4–6 lines max:
- **Issue**: clickable URL + number
- **Worker Workflow**: clickable Actions URL (`cloud-dev-worker.yml`)
- **Risk & Merge Mode**: `T0/T1 → 全自动闭环（CI + 治理门禁 + 变异门禁 + Sourcery 清零后自动 Squash 合入 main，异常最多 3 轮自动返修）` or `T2 → 需人工审批`
- **Allowlist**: bullet list of files

Do **not** poll or wait for the cloud run unless the user explicitly asks to watch it.
