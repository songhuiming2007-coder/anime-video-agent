# anime-video-agent 运行时引用锚点（STANDARD）

> 面向 Coding Agent 的工程约束已全部迁入可执行守卫（`tests/test_{static,repo_guards,arch_guards,docs_invariants}.py`、`desktop/tests/static/`）与精简 [`AGENTS.md`](../../AGENTS.md)。本文件仅保留被生产运行时代码（`pipeline/scout.py`、`pipeline/agent/web*.py`）及历史归档直接锚定的领域判据条目。

- <a name="S8"></a>**S8. 素材边界判据**：以 `vindex status` 七项集数（片源 / 字幕索引 / 笔记 / 镜头表 / 角色在场 / 画面语义 / 意象打标）严格相等且非零为准，不以「检索得到结果」为准。
- <a name="S11"></a>**S11. 番剧笔记对抗审查**：零上下文独立执行，兼顾正确性与厚度密度（单集场景 ≥ 4、行级台词引用 ≥ 2），报告须含通过率抽样并完成终审裁决回写（`<番>.md` / `<番>.audit.md` / `<番>.verdict.md` 落 `data/library/notes/`）。
- <a name="S12"></a>**S12. 引文行级时间码**：对准台词所在行而非场景起点。
- <a name="N2"></a>**N2. 选题类型与张力**：`01-topic.md` 必带 `类型`（人物志 / 剧情回顾 / 杂谈 / 盘点 / 共鸣 / 纪录片 / 拉片视听）；`张力` 仅杂谈必需，人物志不硬造张力、不讨论创作争议。
- <a name="N6"></a>**N6. 封面与标题三层分工**：机器剔除低质帧并去重（不排序）→ agent 按主题挑候选 → 人定稿；候选之间无排名。
- **五节 · 抓取升级链与诚实失败**：静态 `web_fetch` 遇反爬/403 逐级升级 `crawl` → `browser`（独立 profile）→ `chrome`（`--autoConnect` 后台），严禁静默降级水百科；全失败直接停下报告。
- **人时与 03.5 口径**：人类耗时记入 `human_time.json` 作观测量，不设硬预算；03.5 配音纠错走 `corrections.json` → `--apply-patch`。
