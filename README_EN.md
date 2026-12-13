**English** | [中文](README.md)

# anime-video-agent (AVA)

A desktop workbench and agent-driven production pipeline (**AVA**) for producing long-form anime and ACG documentary/commentary videos (character profiles, series chronicles, essays, and rankings, supporting both standalone episodes and multi-volume series). Given a topic, AVA drives the workflow from research and scripting through 1080p MP4 rendering, thumbnail candidates, and 5 title options; once approved, it exports landscape (`16:9`), vertical (`3:4`), and `4:3` covers.

## Architecture

- **Desktop Workbench (`desktop/`)**: The primary daily interface (macOS Electron + React + TypeScript). Provides episode/project boards, agent chat (with partial-reply quoting and region-box image annotation), a global job bar, artifact previews, and dedicated panels for Step `02.5` script editing and Step `03.5` audio proofreading. Supports provider-grouped model switching, reasoning-effort controls, multi-theme accent colors, multi-provider authentication, and macOS Dock bounce alerts when human input is required.
- **Agent Harness (`pipeline/agent/`)**: A custom Python agent runtime launched and driven by the desktop app. Reads episode state from disk, drafts text, invokes tools, manages context compaction, and routes across LLM providers. Side-effecting actions confirm in chat; high-risk operations (cloud billing, config overrides, bypassing checkpoints, opening tickets, multi-volume assembly, and dangerous `bash`/`chrome` calls) require explicit approval cards.
- **Pipeline Modules (`pipeline/`)**: Standalone Python processing stages (TTS, visual/subtitle retrieval and clip assembly, `ffmpeg` rendering, QC, cover generation) connected strictly through files on disk. Supports original-audio auditioning and dynamic BGM arrangement, invoking specialized TTS, ASR, VLM, and vector-retrieval models only where needed.

## Episode Workflow

AVA supports **Topic sessions** (pre-creation ideation), **Episode sessions** (single-episode production), and **Project sessions** (multi-volume series management). Each episode moves through 9 sequential stages:

| Step | Stage | Owner | Artifact |
|---|---|---|---|
| 01 | Topic & brief | Human (agent-assisted drafting) | `01-topic.md` |
| 02 | Script drafting, linting & `02.8` adversarial review | Agent | `02-script.draft.md` |
| **02.5** | **Script review & sign-off** | **Human** | `02-script.md` (`02-diff.patch` sealed on approval) |
| 03 | Voice synthesis (cloud or local) | Module | `03-audio/` |
| **03.5** | **Audio proofreading & targeted re-synthesis** | **Human** | Flag mispronounced segments in the review panel for targeted re-gen |
| 04 | Clip retrieval & timeline assembly | Module | `04-clips.json` |
| **05** | **Visual & voiceover verification** | **Human** | Inspect `04-review.html`; approve into `04-clips.approved.json` |
| 06 | Video rendering | Module | `05-final.mp4` |
| 07 | Automated QC | Module | `06-check.log` |
| 08 | Cover & title candidate generation | Module (covers) + Agent (titles/copy) | `07-cover/`, `07-titles.md` |
| **09** | **Final cover/title selection & upload** | **Human** | `08-cover.jpg` / `08-cover-vertical.jpg` / `08-cover-4x3.jpg` |

The 4 **bold** steps are explicit human-in-the-loop checkpoints confirmed inside the desktop app. Missing visual assets can be supplemented at any stage.

## Core Design Principles

- **Artifacts as State**: No database or job queue. All stage outputs live on disk under `data/episodes/<episode-id>/`, making every run inspectable and crash-resumable.
- **Explicit Failure Over Silent Degradation**: Any check failure halts the stage with an explicit error instead of shipping blank frames, truncated audio, or mismatched clips.
- **Measured Human Time, No Hard Cap**: Human checkpoint durations are logged in `human_time.json` to locate workflow bottlenecks rather than enforced as a rigid budget.
- **Local–Cloud Split**: Apple Silicon Macs handle UI interaction and `ffmpeg` rendering; heavy models (TTS, VLM tagging, ASR arbitration) spin up on cloud GPUs on demand and shut down after completion, with a local MLX fallback for lightweight TTS.

## Installation & Startup

Requirements: macOS, [`uv`](https://github.com/astral-sh/uv), `ffmpeg` built with `libass` (since Homebrew FFmpeg 9, install `brew install ffmpeg-full`; the pipeline auto-probes the keg-only prefix), Python `3.12–3.14`, and Node.js `>= 22.12.0`.

```bash
# 1. Set up Python environment and data directory
git clone <repo-url> && cd anime-video-agent-ava
uv sync --frozen --extra apple --extra dev
./pipeline/preflight.sh --init   # Initialize data/ (pass a path to link an external drive)
./pipeline/preflight.sh          # Verify environment and ffmpeg/libass (--tools for full toolchain check)

# 2. Launch or package the AVA desktop app
cd desktop && npm ci
npm run dev                      # Start in development mode
npm run release-build            # Build macOS application bundle
```

Run the pure-function test suite from the repository root with `pytest` (~3 minutes). Before production runs, copy `config/*.example.json` to `config/{project,voice,bgm,characters,scenes}.json` and fill in local settings (git-ignored). Optional web-acquisition dependencies (`crawl`, `browser`) are declared in [`pyproject.toml`](pyproject.toml). API secrets are read from the system keychain, and provider credentials are stored in `config/auth.local.json` (mode `0600`, git-ignored).

## Common Workflows

- **Single Episode**: Create an episode from the AVA sidebar (or promote a topic session) and drive production through the agent chat. During Step `03.5`, mark mispronounced words directly in the audio panel to re-synthesize only affected segments. Cloud TTS supports both AutoDL and Google Colab backends (with `--slot` multi-slot concurrency); instance startup, job dispatch, code sync, and shutdown each require explicit approval.
- **Asset Acquisition**: When library footage is insufficient (official art, PVs, interviews), the agent searches candidates, downloads user-approved items, and converts still images into subtle-motion clips. Episode-scoped assets go into the episode patch pool for shot splitting and tagging; series-wide assets go into the project pool. Web extraction follows an escalation chain (`web_fetch` → `crawl` → `browser` → main `chrome`) and archives source text; see [`skills/acquire-assets/SKILL.md`](skills/acquire-assets/SKILL.md).
- **Multi-Volume Series**: Create a project with child volumes in the sidebar. Project sessions manage `00-project.md`, pre-collect shared assets, deduplicate across volumes, and assemble compilation releases (see [`docs/runbook/10-assemble.md`](docs/runbook/10-assemble.md)). Fact entries require verbatim source citations and independent verification before entry.
- **Series Onboarding (Phase 0)**: Place source episodes under `data/library/raw/<series>/`, then run video validation, subtitle alignment/indexing, visual calibration and face labeling, index verification, reference voice auditioning, and BGM registration through AVA. Raw anime footage is not VLM-tagged; see Phase 0 in [`docs/dev/postmortems/workflow-history.md`](docs/dev/postmortems/workflow-history.md).

> Note: The `ava` CLI and `python -m pipeline.<module>` remain available underneath for headless debugging and troubleshooting, but day-to-day operation runs through the desktop app.

## Known Limitations

| Issue | Impact | ID |
|---|---|---|
| Homophone blind spot in ASR QC | If TTS mispronounces a character as a homophone that Whisper transcribes back as the original character, automated QC cannot catch it; caught manually in Step `03.5`. | N6 / N22 |

See [`docs/dev/issues/README.md`](docs/dev/issues/README.md) for the full issue list.

## Documentation

> Note: Internal operational manuals, ADRs, and skill specifications are currently maintained in Chinese.

- [`docs/WORKFLOW.md`](docs/WORKFLOW.md) — 9-step episode quick reference
- [`docs/runbook/`](docs/runbook/) — Per-stage operational SOPs (including Step 10 compilation assembly)
- [`skills/`](skills/) — Scriptwriting, asset acquisition, and motion-asset skills
- [`docs/INDEX.md`](docs/INDEX.md) — Full index of production and engineering docs
- [`docs/dev/adr/`](docs/dev/adr/) — Architecture Decision Records
- [`AGENTS.md`](AGENTS.md) — Coding-agent rules and invariants

## License

MIT — see [LICENSE](LICENSE). All source video, subtitle, and audio copyrights belong to their respective owners; this repository provides processing tools only.
