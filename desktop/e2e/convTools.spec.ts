// D80 → D173（2A / 3A / 4A，对齐 Pi Agent 1.7.0）：扁平工具块、思考块与 Ctrl+O / Ctrl+T、
// 0 工具页脚透明度、超长回合（> 6 工具）早期步骤收拢、两档窗口不重叠不溢出、减弱动效真停、历史回放一致。
// 机检只做底线（plans/README UI 规则 5）：数据显示对、不重叠不溢出、减弱动效真停、恢复的行不播入场。「好不好用」归人验收。
import { expect, test, type Page } from "@playwright/test";
import { domAudit } from "./audit";
import { assistant, startFakeLlm, toolCalls } from "./fakeLlm";
import { convSnapshot, launchSession, realCoreFixture, sessionFixture, stubQuit } from "./sessionFixtures";
import { sessionScript } from "../tests/fixtures/session";

const EP = "SESS-A";
const OTHER = "SESS-B";

const openEp = async (page: Page, ep: string): Promise<void> => {
  await page.locator("[data-testid=episode]", { hasText: ep }).first().click();
  await expect(page.getByTestId("center")).toHaveAttribute("data-ep", ep);
};
const send = async (page: Page, text: string): Promise<void> => {
  await page.getByTestId("composer-input").fill(text);
  await page.getByTestId("composer-input").press("Enter");
};
const bash = (command: string, description: string) => ({ name: "bash", args: { command, description } });

/** 两两 boundingBox 不相交（面积为 0 的跳过）；返回相交的对子，便于失败时看是谁 */
async function overlaps(page: Page, selector: string): Promise<string[]> {
  return page.evaluate((sel) => {
    const boxes = Array.from(document.querySelectorAll<HTMLElement>(sel))
      .map((el) => ({ el, r: el.getBoundingClientRect() }))
      .filter(({ r }) => r.width > 0 && r.height > 0);
    const bad: string[] = [];
    for (let i = 0; i < boxes.length; i += 1)
      for (let j = i + 1; j < boxes.length; j += 1) {
        const a = boxes[i].r;
        const b = boxes[j].r;
        if (a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5)
          bad.push(`${boxes[i].el.textContent?.slice(0, 30) ?? ""} ✕ ${boxes[j].el.textContent?.slice(0, 30) ?? ""}`);
      }
    return bad;
  }, selector);
}

test("D173 真实 core：扁平工具块 + 结果预览、思考块与 Ctrl+T/Ctrl+O、0 工具透明标示、超长回合收拢、两档窗口底线与历史回放一致", async () => {
  test.setTimeout(150_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, [EP, OTHER]);
  const L = await launchSession(fx.repo, [], { previewOpen: false });
  const p = L.page;
  const turnsDone = (n: number) =>
    expect.poll(async () => (await convSnapshot(L, `ep:${EP}`)).entries.filter((e) => e.k === "frame" && e.frame?.t === "turn_finished").length, { timeout: 30_000 }).toBeGreaterThanOrEqual(n);
  try {
    await p.setViewportSize({ width: 1440, height: 900 });
    await openEp(p, EP);

    // 回合 1（3 个工具 + 思考内容）：结束后全量扁平直出，不再整块折叠；思考块定型后收成单行摘要，Ctrl+T / Ctrl+O 生效
    llm.push(
      {
        message: {
          role: "assistant",
          content: null,
          reasoning_content: "先读期状态再核对目录结构，确认当前进度。",
          tool_calls: [{ id: "call_t1_1", type: "function", function: { name: "read_status", arguments: "{}" } }],
        },
      } as never,
      toolCalls(bash("ls -la", "列出期目录"), bash("pwd", "看当前目录")),
      assistant("停在 05。"),
    );
    await send(p, "这期走到哪了");
    await turnsDone(1);

    const t1 = p.getByTestId("conv-turn").nth(0);
    await expect(t1).toHaveAttribute("data-outcome", "done");
    await expect(t1).toHaveAttribute("data-tools", "3");
    // 实时到达的用户消息与答复在首轮落盘瞬间挂入场标记（在后续快捷键触发重渲染并清理已播动画标记之前断言）
    await expect(p.locator("[data-testid=conv-row][data-kind=user][data-enter='1']")).toHaveCount(1);
    await expect(p.locator("[data-testid=conv-row][data-kind=answer][data-enter='1']")).toHaveCount(1);
    await expect(p.getByTestId("turn-fold")).toHaveCount(0);
    await expect(p.getByTestId("conv-group")).toHaveCount(0);
    // 全部 3 个工具行直接可见，且带结果元信息
    await expect(t1.locator("[data-testid=conv-row][data-kind=tool]")).toHaveCount(3);
    await expect(t1.getByTestId("tool-meta").first()).toBeVisible();
    // 思考块：定型默认收起成单行摘要，Ctrl+T 全局展开、再按 Ctrl+T 收起
    const think = t1.locator("[data-testid=conv-row][data-kind=thinking]");
    await expect(think).toHaveCount(1);
    await expect(think).toHaveAttribute("data-open", "0");
    await expect(think.getByTestId("thinking-headline")).toContainText("先读期状态");
    await p.keyboard.press("Control+t");
    await expect(think).toHaveAttribute("data-open", "1");
    await expect(think.getByTestId("thinking-body")).toContainText("确认当前进度");
    await p.keyboard.press("Control+t");
    await expect(think).toHaveAttribute("data-open", "0");

    // Ctrl+O 全局展开/收起全部工具详情
    await p.keyboard.press("Control+o");
    await expect(t1.locator("[data-testid=conv-row][data-kind=tool]").nth(1)).toHaveAttribute("data-open", "1");
    await p.keyboard.press("Control+o");
    await expect(t1.locator("[data-testid=conv-row][data-kind=tool]").nth(1)).toHaveAttribute("data-open", "0");

    // 页脚短摘要显式带工具数，ⓘ 展开完整遥测
    const foot1 = t1.locator("[data-testid=conv-row][data-kind=footer]");
    await expect(foot1.getByTestId("footer-notool")).toHaveCount(0);
    await expect(foot1.getByTestId("footer-brief")).toContainText("3 个工具");
    await expect(foot1.getByTestId("footer-full")).toHaveCount(0);
    await foot1.getByTestId("footer-more").click();
    await expect(foot1.getByTestId("footer-full")).toContainText("模型调用");
    await expect(foot1.getByTestId("footer-full")).toContainText("查证");
    await expect(p.getByTestId("session-when").first()).toHaveText("刚刚");

    // 回合 2（0 工具）：页脚显式标出「未调工具」徽标，一眼区分
    llm.push(assistant("明白，我们一段一段改。"));
    await send(p, "先别改，记住节奏就行");
    await turnsDone(2);
    const t2 = p.getByTestId("conv-turn").nth(1);
    await expect(t2).toHaveAttribute("data-tools", "0");
    await expect(t2.getByTestId("footer-notool")).toHaveText("未调工具");
    await expect(t2.getByTestId("footer-brief")).toContainText("未调工具 · 1 次模型调用");

    // 回合 3（3 条 bash 含 1 失败）：不折成终端组，每条带类别词「终端」；失败行直接露出紧凑错误预览
    llm.push(toolCalls(bash("ls _agent", "列出留底目录"), bash("cat 旧稿-v1.md", "读取旧稿"), bash("head -3 01-topic.md", "看选题开头")), assistant("旧稿不在。"));
    await send(p, "把旧稿找出来");
    await turnsDone(3);
    const t3 = p.getByTestId("conv-turn").nth(2);
    await expect(t3).toHaveAttribute("data-outcome", "fail");
    const t3Tools = t3.locator("[data-testid=conv-row][data-kind=tool]");
    await expect(t3Tools).toHaveCount(3);
    const failRow = t3Tools.nth(1);
    await expect(failRow).toHaveAttribute("data-status", "fail");
    await expect(failRow.locator(".conv-tool-cat")).toHaveText("终端");
    await expect(failRow.locator(".conv-tool-main")).toHaveText("读取旧稿");
    await expect(failRow.locator(".conv-tool-sub")).toHaveText("cat 旧稿-v1.md");
    await expect(failRow.getByTestId("tool-status")).toHaveText("执行失败");
    await expect(failRow.getByTestId("tool-preview")).toBeVisible();
    await expect(failRow.getByTestId("tool-preview")).toContainText("旧稿-v1.md");
    const colors = await failRow.evaluate((el) => {
      const c = (q: string) => getComputedStyle(el.querySelector(q)!).color;
      return { main: c(".conv-tool-main"), status: c("[data-testid=tool-status]"), sub: c(".conv-tool-sub") };
    });
    expect(colors.status).not.toBe(colors.main);
    expect(colors.sub).not.toBe(colors.status);
    // 展开：命令全文 + 模型看到的原文
    await failRow.getByTestId("tool-toggle").click();
    await expect(failRow.locator(".conv-tool-cmd code")).toHaveText("cat 旧稿-v1.md");
    await expect(failRow.getByTestId("conv-observation").locator("pre")).toContainText("旧稿-v1.md");
    await expect(failRow.getByTestId("tool-copy")).toHaveCount(0);

    // 回合 4（7 个工具 > 6 阈值）：早期 3 步收拢为按类计数折条，末尾 4 步保留直出；点折条原地展开
    llm.push(
      toolCalls(
        bash("echo step1", "步骤 1"),
        bash("echo step2", "步骤 2"),
        bash("echo step3", "步骤 3"),
        bash("echo step4", "步骤 4"),
        bash("echo step5", "步骤 5"),
        bash("echo step6", "步骤 6"),
        bash("echo step7", "步骤 7"),
      ),
      assistant("7 步都跑完了。"),
    );
    await send(p, "连跑七步");
    await turnsDone(4);
    const t4 = p.getByTestId("conv-turn").nth(3);
    await expect(t4).toHaveAttribute("data-tools", "7");
    const col = t4.getByTestId("conv-collapsed");
    await expect(col).toHaveCount(1);
    await expect(col).toHaveAttribute("data-open", "0");
    await expect(col.getByTestId("collapsed-toggle")).toContainText("已收起早期 3 个步骤（终端 3）");
    await expect(t4.locator("[data-testid=conv-row][data-kind=tool]")).toHaveCount(4); // 仅末尾 4 步可见
    await col.getByTestId("collapsed-toggle").click();
    await expect(col).toHaveAttribute("data-open", "1");
    await expect(t4.locator("[data-testid=conv-row][data-kind=tool]")).toHaveCount(7);

    // 底线：两档窗口下工具头、思考头、收拢条、消息两两不相交，对话流不横向溢出；
    // 并在含成功/失败工具、思考块、收拢条与页脚的真实对话流上同时跑 VE-1 浅/深主题对比度审计（P1-1）
    const LINES = ".conv-tool-row > .conv-tool, .conv-think-head, .conv-collapsed-btn, [data-testid=conv-row][data-kind=user], [data-testid=conv-row][data-kind=answer]";
    for (const [w, h] of [[1440, 900], [1280, 800]] as const) {
      await p.setViewportSize({ width: w, height: h });
      await p.waitForTimeout(300);
      expect(await overlaps(p, LINES), `${w}×${h} 重叠`).toEqual([]);
      const sw = await p.getByTestId("conv-stream").evaluate((el) => [el.scrollWidth, el.clientWidth]);
      expect(sw[0], `${w}×${h} 横向溢出`).toBeLessThanOrEqual(sw[1]);
    }
    for (const mode of ["light", "dark"] as const) {
      await p.evaluate((m) => {
        document.documentElement.dataset.theme = m;
      }, mode);
      await p.waitForTimeout(100);
      const audit = await p.evaluate(domAudit, "[data-testid=conv-stream]");
      expect(audit.n, `D173 对话流 ${mode} 主题审计不应为空`).toBeGreaterThan(10);
      expect(audit.fails, `D173 对话流 ${mode} 主题对比度未达 4.5:1`).toEqual([]);
      expect(audit.small, `D173 对话流 ${mode} 主题存在过小字号`).toEqual([]);
    }
    await p.evaluate(() => {
      document.documentElement.dataset.theme = "light";
    });

    // P1-6：1280×800 预览展开的窄中栏下，工具行（含长描述、元信息、耗时、状态）不得横向溢出且主文本保持可读宽度
    await p.setViewportSize({ width: 1280, height: 800 });
    await p.getByTestId("toggle-preview").click();
    await p.waitForTimeout(250);
    const narrowCheck = await p.getByTestId("conv-stream").evaluate((stream) => {
      const overflow = stream.scrollWidth > stream.clientWidth;
      const toolMains = Array.from(stream.querySelectorAll<HTMLElement>(".conv-tool-main")).map((el) => Math.round(el.getBoundingClientRect().width));
      return { overflow, minMainWidth: toolMains.length ? Math.min(...toolMains) : 0 };
    });
    expect(narrowCheck.overflow, "1280×800 预览展开时对话流横向溢出").toBe(false);
    expect(narrowCheck.minMainWidth, "窄中栏下工具主文本被压扁").toBeGreaterThanOrEqual(20);
    await p.getByTestId("toggle-preview").click();
    await p.waitForTimeout(200);

    // 回合 5：运行中——类别词扫光、末尾「正在执行」；减弱动效下 animation-name 为 none；完成后保留可见
    llm.push(toolCalls(bash("sleep 3", "等待机检作业")), assistant("跑完了。"));
    await send(p, "跑一下机检");
    const shimmer = p.getByTestId("conv-tool-shimmer");
    await expect(shimmer).toHaveCount(1);
    await expect(p.locator("[data-testid=session-row][data-live='1'] [data-testid=session-title]")).toHaveAttribute("data-running", "1");
    await expect(p.getByTestId("conv-activity")).toContainText("正在执行");
    expect(await shimmer.evaluate((el) => getComputedStyle(el).animationName)).toBe("conv-shimmer");
    await p.emulateMedia({ reducedMotion: "reduce" });
    expect(await shimmer.evaluate((el) => getComputedStyle(el).animationName)).toBe("none");
    expect(await p.locator(".conv-enter").first().evaluate((el) => getComputedStyle(el).animationName)).toBe("none");
    await p.emulateMedia({ reducedMotion: "no-preference" });
    await turnsDone(5);
    await expect(shimmer).toHaveCount(0);
    await expect(p.locator("[data-testid=conv-row][data-kind=stop]")).toHaveCount(0);
    await expect(p.locator("[data-testid=session-title][data-running]")).toHaveCount(0);
    await expect(p.getByTestId("conv-turn").nth(4).locator("[data-testid=conv-row][data-kind=tool]")).toHaveCount(1);

    // 回合 6：要批的卡——1280×800 下卡面与批准按钮同在视野，批准后结局直接留在时间线里可见
    llm.push(toolCalls(bash("rm stale.tmp", "清理临时文件")), assistant("清理完了。"));
    await p.setViewportSize({ width: 1280, height: 800 });
    await send(p, "把临时文件清掉");
    const cardRow = p.locator("[data-testid=conv-row][data-kind=card]");
    await expect(cardRow.locator(".conv-card-phrase")).toHaveText("等待批准", { timeout: 20_000 });
    await expect(p.locator("[data-testid=conv-stream] [data-testid=request-card]")).toHaveCount(1);
    await expect(p.locator("[data-testid=decisions] [data-testid=request-card]")).toHaveCount(0);
    await expect(p.getByTestId("request-answer-approve")).toBeFocused();
    const cardVisible = () => p.evaluate(() => {
      const box = document.querySelector<HTMLElement>("[data-testid=conv-stream]")!.getBoundingClientRect();
      const inside = (q: string) => {
        const r = document.querySelector<HTMLElement>(q)!.getBoundingClientRect();
        return r.top >= box.top - 0.5 && r.bottom <= box.bottom + 0.5;
      };
      return { text: inside("[data-testid=request-card-face]"), approve: inside("[data-testid=request-answer-approve]") };
    });
    await expect.poll(cardVisible, { message: "1280×800" }).toEqual({ text: true, approve: true });
    await p.getByTestId("request-answer-approve").click();
    await turnsDone(6);
    await expect(p.getByTestId("session-open")).toHaveCount(0);
    await expect(p.getByTestId("conv-turn").nth(5).locator("[data-kind=card] .conv-card-phrase")).toHaveText("已批准");

    // 回合 7（D174）：超 6 步长回合（8 工具）中早期穿插重复调用拦截——
    // 实时流：不劈断早期收拢条、回合 outcome=done、该行中性 note 态「已跳过（重复）」、不摊开 JSON、展开仍保 TX-1 原文
    llm.push(
      toolCalls(
        { name: "read_status", args: {} },
        bash("echo d1", "步骤 d1"),
        { name: "read_status", args: {} }, // 与步骤 1 完全同参 → 触发防重拦截
        bash("echo d2", "步骤 d2"),
        bash("echo d3", "步骤 d3"),
        bash("echo d4", "步骤 d4"),
        bash("echo d5", "步骤 d5"),
        bash("echo d6", "步骤 d6"),
      ),
      assistant("8 步核查完成。"),
    );
    await send(p, "连跑八步含重复");
    await turnsDone(7);
    const t7 = p.getByTestId("conv-turn").nth(6);
    await expect(t7).toHaveAttribute("data-outcome", "done");
    await expect(t7).toHaveAttribute("data-tools", "8");
    const t7Col = t7.getByTestId("conv-collapsed");
    await expect(t7Col).toHaveCount(1);
    await expect(t7Col.getByTestId("collapsed-toggle")).toContainText("已收起早期 4 个步骤（读取 2 · 终端 2）");
    await t7Col.getByTestId("collapsed-toggle").click();
    const dupLive = t7.locator("[data-testid=conv-row][data-kind=tool][data-duplicate='1']");
    await expect(dupLive).toHaveCount(1);
    await expect(dupLive).toHaveAttribute("data-status", "note");
    await expect(dupLive.getByTestId("tool-status")).toHaveText("已跳过（重复）");
    await expect(dupLive.locator(".ui-badge")).toHaveCount(0);
    await expect(dupLive.getByTestId("tool-preview")).toHaveCount(0);
    await dupLive.getByTestId("tool-toggle").click();
    await expect(dupLive.getByTestId("conv-observation").locator("pre")).toContainText("重复调用：");

    // 切走再切回：已在的行一律不带入场标记
    await openEp(p, OTHER);
    await openEp(p, EP);
    await expect(p.getByTestId("conv-turn")).toHaveCount(7);
    await expect(p.locator("[data-testid=conv-stream] [data-enter]")).toHaveCount(0);
    await expect(p.locator("[data-testid=conv-stream] .conv-enter")).toHaveCount(0);

    // 结束会话 → 继续会话历史回放：思考块、0 工具「未调工具」页脚、工具结果摘要与 D174 重复调用中性态全部还原，且零空白助手幽灵行
    await p.getByTestId("session-end").click();
    await expect(p.getByTestId("session-head")).toHaveAttribute("data-phase", "exited", { timeout: 20_000 });
    await p.locator("[data-testid=session-row] button.ep-session").first().click();
    await expect(p.getByTestId("conv-stream")).toContainText("以下为恢复的历史", { timeout: 15_000 });
    await expect(p.locator("[data-testid=conv-row][data-kind=thinking]")).toHaveCount(1);
    await expect(p.getByTestId("footer-notool")).toHaveCount(1);
    const t7Hist = p.getByTestId("conv-turn").nth(6);
    await expect(t7Hist).toHaveAttribute("data-outcome", "done");
    await expect(t7Hist.getByTestId("conv-collapsed")).toHaveCount(1);
    await t7Hist.getByTestId("collapsed-toggle").click();
    const dupHist = t7Hist.locator("[data-testid=conv-row][data-kind=tool][data-duplicate='1']");
    await expect(dupHist).toHaveCount(1);
    await expect(dupHist).toHaveAttribute("data-status", "note");
    await expect(dupHist.getByTestId("tool-status")).toHaveText("已跳过（重复）");
    await expect(dupHist.getByTestId("tool-preview")).toHaveCount(0);
    await dupHist.getByTestId("tool-toggle").click();
    await expect(dupHist.getByTestId("conv-observation").locator("pre")).toContainText("重复调用：");
    const blankAnswers = await p.locator("[data-testid=conv-row][data-kind=answer]").evaluateAll((els) =>
      els.filter((el) => (el.textContent ?? "").trim() === "").length,
    );
    expect(blankAnswers).toBe(0);
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});

test("D80 R6 真实 core：卡片比对话流还高（多行命令）→ 弹出后危险标记与命令开头仍在可见区内（不因贴底被裁）", async () => {
  test.setTimeout(60_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, [EP]);
  const L = await launchSession(fx.repo, [], { previewOpen: false });
  const p = L.page;
  try {
    await p.setViewportSize({ width: 1280, height: 800 });
    await openEp(p, EP);
    const command = ["rm -f a.tmp", ...Array.from({ length: 16 }, (_, i) => `rm -f b${String(i)}.tmp`)].join(" && \\\n  ");
    llm.push(toolCalls(bash(command, "清理一批临时文件")), assistant("清理完了。"));
    await send(p, "把临时文件都清掉");
    await expect(p.getByTestId("request-answer-approve")).toBeFocused({ timeout: 20_000 });
    const m = await p.evaluate(() => {
      const box = document.querySelector<HTMLElement>("[data-testid=conv-stream]")!;
      const text = document.querySelector<HTMLElement>("[data-testid=request-card-face]")!.getBoundingClientRect();
      const b = box.getBoundingClientRect();
      return { taller: document.querySelector<HTMLElement>("[data-testid=request-card]")!.offsetHeight > box.clientHeight, textTop: text.top >= b.top - 0.5 && text.top + 60 <= b.bottom };
    });
    expect(m).toEqual({ taller: true, textTop: true });
    await expect(p.getByTestId("request-card")).toContainText("删除");
    await expect(p.getByTestId("request-card-face")).toContainText("rm -f a.tmp");
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});

test("单一权威运行态 UI：真实 core 首包等待 + 503 重试倒计时；并发工具早完不误切思考 + 无思维流诚实提示 + 压缩态", async () => {
  test.setTimeout(90_000);
  // 1) 真实 core：首包等待(requesting) → 503 退避重试(retrying 倒计时) → 流式思考与答复收尾
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, [EP]);
  const L = await launchSession(fx.repo, [], { previewOpen: false });
  const p = L.page;
  try {
    await p.setViewportSize({ width: 1280, height: 800 });
    await openEp(p, EP);
    llm.push(
      { message: { role: "assistant", content: null }, delayMs: 900, status: 503, errorMessage: "upstream overloaded" },
      {
        message: { role: "assistant", content: "重试后已成功返回。", reasoning_content: "检查完上下文后直接回答。" },
        stream: true,
      },
    );
    await send(p, "测试首包等待与重试倒计时");
    const act = p.getByTestId("conv-activity");
    await expect(act).toHaveAttribute("data-phase", "requesting", { timeout: 10_000 });
    await expect(act).toContainText("等待模型首包");
    await expect(act).toHaveAttribute("data-phase", "retrying", { timeout: 10_000 });
    await expect(act).toContainText("请求失败");
    await expect(act).toContainText("重试");
    await expect(act).toContainText(/秒后重发|正在重发/);
    await expect(p.locator("[data-testid=conv-row][data-kind=answer]")).toContainText("重试后已成功返回。", { timeout: 20_000 });
    await expect(act).toHaveCount(0);
    const snap = await convSnapshot(L, `ep:${EP}`);
    expect(snap.framesLost).toBe(0);
    expect(snap.entries.some((e) => e.k === "frame" && e.frame?.t === "activity")).toBe(false);
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }

  // 2) 并发多工具早完不误退回「正在思考」 + 无思维流诚实提示 + 压缩态 + VE-1 浅/深双主题对比度
  const fx2 = sessionFixture([EP]);
  const READY = { op: "emit", frame: { t: "ready", episode: EP, scope: "pipeline", continue_status: "new", llm: "ok", degrade_reason: null, code_freeze_ok: true, history_count: 0, session_bytes: 0, other_sessions: [], resume_prompt_tokens: null, resume_prompt_chars: null, context_window: 1_048_576, session_kind: "episode", project: null, model: "gemini-4-neon", reasoning_effort: "high", model_source: "default", effort_source: "default" } };
  const now = Date.now();
  sessionScript(fx2.repo, EP, [
    READY,
    { op: "wait", lines: 1 },
    {
      op: "reply",
      frames: [
        { t: "turn_started", turn_id: "$turn", rid: "$rid" },
        { t: "tool", turn_id: "$turn", phase: "start", index: 0, name: "web_fetch", summary: "https://a", ok: null, observation: null, duplicate: false },
        { t: "tool", turn_id: "$turn", phase: "start", index: 1, name: "search_notes", summary: "S01", ok: null, observation: null, duplicate: false },
        { t: "tool", turn_id: "$turn", phase: "end", index: 1, name: "search_notes", summary: "S01", ok: true, observation: null, duplicate: false },
        {
          t: "activity",
          turn_id: "$turn",
          phase: "tools",
          step: 1,
          since_ms: now,
          active: [{ index: 0, name: "web_fetch", summary: "https://a", started_ms: now }],
        },
      ],
    },
    { op: "sleep", seconds: 1.8 },
    {
      op: "reply",
      frames: [
        { t: "tool", turn_id: "$turn", phase: "end", index: 0, name: "web_fetch", summary: "https://a", ok: true, observation: null, duplicate: false },
        { t: "activity", turn_id: "$turn", phase: "thinking", step: 2, since_ms: now + 1800, has_stream: false },
      ],
    },
    { op: "sleep", seconds: 1.4 },
    {
      op: "reply",
      frames: [{ t: "activity", turn_id: "$turn", phase: "compacting", step: 2, since_ms: now + 3200, reason: "manual" }],
    },
    { op: "sleep", seconds: 1.2 },
    {
      op: "reply",
      frames: [
        { t: "assistant", turn_id: "$turn", step: 2, kind: "answer", text: "全部核查完毕。" },
        { t: "turn_finished", turn_id: "$turn", stopped: "done", llm_calls: 2, tool_calls: 2, tool_executions: 2, duplicates_rejected: 0, checkpoints: 0, wrapup: "none", duration_s: 4.5, prompt_chars: 260_000, prompt_tokens: 190_000, lookups: null, compacted: false, tokens_before: null, tokens_after: null, context_window: 1_048_576 },
        { t: "stop_points", items: [], turn_id: "$turn" },
      ],
    },
    { op: "loop" },
  ]);
  const L2 = await launchSession(fx2.repo, [], { previewOpen: false });
  const p2 = L2.page;
  try {
    await p2.setViewportSize({ width: 1280, height: 800 });
    await openEp(p2, EP);
    await send(p2, "并发查证");
    const act2 = p2.getByTestId("conv-activity");
    // 末条 tool(index=1) 已经结束，但 index=0 仍在跑 → 必须稳稳停留在 tools 态
    await expect(act2).toHaveAttribute("data-phase", "tools", { timeout: 10_000 });
    await expect(act2).toHaveAttribute("data-what", "tool");
    await expect(act2).toContainText("正在执行 网页");
    // 全部结束后进入无思维流 thinking 态：诚实提示
    await expect(act2).toHaveAttribute("data-phase", "thinking", { timeout: 10_000 });
    await expect(act2).toContainText("等待模型推理（当前通道不返回思维流）");
    // 进入压缩态
    await expect(act2).toHaveAttribute("data-phase", "compacting", { timeout: 10_000 });
    await expect(act2).toContainText("正在压缩上下文（手动）");
    // 回合结束：prompt_tokens=190k ≥ 180k → 非阻塞 /compact 建议条出现，且通过浅/深 VE-1 对比度审计
    const suggest = p2.getByTestId("compact-suggest");
    await expect(suggest).toBeVisible({ timeout: 10_000 });
    for (const mode of ["light", "dark"] as const) {
      await p2.evaluate((m) => {
        document.documentElement.dataset.theme = m;
      }, mode);
      await p2.waitForTimeout(80);
      const audit = await p2.evaluate(domAudit, "[data-testid=compact-suggest]");
      expect(audit.n, `compact-suggest ${mode} 审计不应为空`).toBeGreaterThan(0);
      expect(audit.fails, `compact-suggest ${mode} 对比度不足`).toEqual([]);
      expect(audit.small, `compact-suggest ${mode} 字号过小`).toEqual([]);
    }
    await suggest.getByTestId("compact-suggest-btn").click();
    await expect(p2.getByTestId("composer-input")).toHaveValue("/compact");
  } finally {
    await stubQuit(L2, "quit").catch(() => undefined);
    await L2.app.close().catch(() => undefined);
    fx2.cleanup();
  }
});

test("D176 真实 core：非命令行工具展开显示完整入参（含冲突键）、人拒对齐「已拒绝」、历史回放一致与 1280×800 / 1440×900 布局底线", async () => {
  test.setTimeout(90_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, [EP]);
  const L = await launchSession(fx.repo, [], { previewOpen: false });
  const p = L.page;
  try {
    await p.setViewportSize({ width: 1280, height: 800 });
    await openEp(p, EP);
    // 复现 2026-12-05 D176 真实病例：read_artifact 同时传 area/query/end_line，外加一条被人类拒绝的 bash rm
    const conflictArgs = {
      path: "docs/dev/postmortems/workflow-history.md",
      area: "repo",
      query: "番剧笔记",
      end_line: 200,
    };
    llm.push(
      toolCalls({ name: "read_artifact", args: conflictArgs }, bash("rm stale.tmp", "清理临时文件")),
      assistant("已定位到冲突参数并停下。"),
    );
    await send(p, "查一下文档里的番剧笔记");
    await expect(p.getByTestId("request-answer-reject")).toBeVisible({ timeout: 20_000 });
    await p.getByTestId("request-feedback-toggle").click();
    await p.getByTestId("request-feedback").fill("不要删临时文件");
    await p.getByTestId("request-answer-reject").click();
    await expect(p.locator("[data-testid=conv-row][data-kind=answer]")).toContainText("已定位到冲突参数并停下。", { timeout: 20_000 });

    const snap = await convSnapshot(L, `ep:${EP}`);
    expect(snap.framesLost).toBe(0);

    // 1) 实时流：read_artifact 行标题已露 [repo] 与 L1-200，紧凑预览无裸 JSON 壳，展开后参数表完整展出 4 个键
    const raRow = p.locator("[data-testid=conv-row][data-kind=tool]").first();
    await expect(raRow).toHaveAttribute("data-status", "fail");
    await expect(raRow.getByTestId("tool-meta")).toHaveText("参数无效");
    await expect(raRow).toContainText("L1-200");
    await expect(raRow.getByTestId("tool-preview")).toContainText("end_line=200");
    await expect(raRow.getByTestId("tool-preview")).not.toContainText('{"ok":');
    await raRow.getByTestId("tool-toggle").click();
    const argsBox = raRow.getByTestId("tool-args");
    await expect(argsBox).toBeVisible();
    await expect(argsBox.locator("[data-testid=tool-arg-row]")).toHaveCount(4);
    await expect(argsBox.locator("[data-testid=tool-arg-row][data-key=area]")).toContainText("repo");
    await expect(argsBox.locator("[data-testid=tool-arg-row][data-key=query]")).toContainText("番剧笔记");
    await expect(argsBox.locator("[data-testid=tool-arg-row][data-key=end_line]")).toContainText("200");
    await expect(argsBox.getByTestId("tool-args-copy")).toBeVisible();
    // TX-1 原文仍逐字保留
    await expect(raRow.getByTestId("conv-observation").locator("pre")).toContainText("end_line=200");

    // 2) 被人类拒绝的 bash 工具行状态词对齐「已拒绝」（中性 note 态，不再标红色「执行失败」）
    const rejRow = p.locator("[data-testid=conv-row][data-kind=tool]").nth(1);
    await expect(rejRow).toHaveAttribute("data-status", "note");
    await expect(rejRow.getByTestId("tool-status")).toHaveText("已拒绝");

    // 3) 布局底线检查（1280×800 与 1440×900）：无横向溢出、参数键值列不重叠、浅/深主题 VE-1 对比度达标
    for (const vp of [
      { width: 1280, height: 800 },
      { width: 1440, height: 900 },
    ]) {
      await p.setViewportSize(vp);
      await p.waitForTimeout(80);
      const layout = await p.evaluate(() => {
        const stream = document.querySelector<HTMLElement>("[data-testid=conv-stream]")!;
        const argsEl = document.querySelector<HTMLElement>("[data-testid=tool-args]")!;
        const rows = Array.from(argsEl.querySelectorAll<HTMLElement>("[data-testid=tool-arg-row]"));
        let overlap = false;
        for (const r of rows) {
          const k = r.querySelector("dt")!.getBoundingClientRect();
          const v = r.querySelector("dd")!.getBoundingClientRect();
          if (k.right > v.left + 1 && Math.min(k.bottom, v.bottom) - Math.max(k.top, v.top) > 1) {
            overlap = true;
          }
        }
        return {
          streamOverflow: stream.scrollWidth > stream.clientWidth + 1,
          argsOverflow: argsEl.scrollWidth > argsEl.clientWidth + 1,
          overlap,
          forbiddenLinksOrImgs: stream.querySelectorAll("a, img").length,
        };
      });
      expect(layout, `${vp.width}×${vp.height}`).toEqual({
        streamOverflow: false,
        argsOverflow: false,
        overlap: false,
        forbiddenLinksOrImgs: 0,
      });
    }
    for (const mode of ["light", "dark"] as const) {
      await p.evaluate((m) => {
        document.documentElement.dataset.theme = m;
      }, mode);
      await p.waitForTimeout(80);
      const audit = await p.evaluate(domAudit, "[data-testid=tool-args]");
      expect(audit.n, `tool-args ${mode} 审计不应为空`).toBeGreaterThan(0);
      expect(audit.fails, `tool-args ${mode} 对比度不足`).toEqual([]);
      expect(audit.small, `tool-args ${mode} 字号过小`).toEqual([]);
    }

    // 4) 结束会话并续开历史回放：参数表与「已拒绝」状态词完全还原
    await p.getByTestId("session-end").click();
    await expect(p.getByTestId("session-head")).toHaveAttribute("data-phase", "exited", { timeout: 20_000 });
    await p.locator("[data-testid=session-row] button.ep-session").first().click();
    await expect(p.getByTestId("conv-stream")).toContainText("以下为恢复的历史", { timeout: 15_000 });
    const histRa = p.locator("[data-testid=conv-row][data-kind=tool]").first();
    await histRa.getByTestId("tool-toggle").click();
    await expect(histRa.getByTestId("tool-args").locator("[data-testid=tool-arg-row][data-key=end_line]")).toContainText("200");
    const histRej = p.locator("[data-testid=conv-row][data-kind=tool]").nth(1);
    await expect(histRej).toHaveAttribute("data-status", "note");
    await expect(histRej.getByTestId("tool-status")).toHaveText("已拒绝");
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});
