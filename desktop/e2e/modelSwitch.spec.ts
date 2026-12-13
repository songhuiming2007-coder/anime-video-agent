// D91：输入框工具栏的模型 / 推理按钮（照 ZCode），真实 core + 本地假 LLM。
// 断言：按钮跟着 model_config 帧变；切换只影响本会话下一轮请求；回合在跑时置灰；对话框 /model 同一条路；
// 裸 /model、/thinking 展开下拉；长会话名 + 窄窗时按钮不被挤没。
// 设 AVA_SHOTS=<目录> 时另截真实窗口图（浅色 / 深色：空闲、模型下拉、推理下拉、回合进行中）给人看样子。
import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { expect, test, type Page } from "@playwright/test";
import { assistant, startFakeLlm } from "./fakeLlm";
import { launchSession, realCoreFixture, stubQuit } from "./sessionFixtures";

const SHOTS = process.env.AVA_SHOTS;

const send = async (page: Page, text: string): Promise<void> => {
  await page.getByTestId("composer-input").fill(text);
  await page.getByTestId("composer-input").press("Enter");
};

const idle = async (page: Page): Promise<void> => {
  await expect(page.getByTestId("composer-stop")).toHaveCount(0, { timeout: 30_000 });
};

async function setTheme(page: Page, dark: boolean): Promise<void> {
  await page.evaluate((d) => {
    if (d) document.documentElement.setAttribute("data-theme", "dark");
    else document.documentElement.removeAttribute("data-theme");
  }, dark);
  await page.emulateMedia({ colorScheme: dark ? "dark" : "light" });
  await page.waitForTimeout(150);
}

async function shoot(page: Page, name: string): Promise<void> {
  if (!SHOTS) return;
  mkdirSync(SHOTS, { recursive: true });
  for (const dark of [false, true]) {
    await setTheme(page, dark);
    await page.screenshot({ path: join(SHOTS, `${name}-${dark ? "dark" : "light"}.png`) });
  }
  await setTheme(page, false);
}

test("D91 模型 / 推理按钮：显示、切换、只影响本会话、回合中置灰", async () => {
  test.setTimeout(180_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, ["SESS-A"]);
  const L = await launchSession(fx.repo);
  const page = L.page;
  try {
    await page.setViewportSize({ width: 1280, height: 820 });
    await page.locator("[data-testid=episode]", { hasText: "SESS-A" }).first().click();
    // 会话没起：显示「—」；D147 起按钮可用（存 pending，发第一条消息时生效）
    await expect(page.getByTestId("model-label")).toHaveText("—");
    await expect(page.getByTestId("model-btn")).toBeEnabled();

    llm.push(assistant("好的，先看看稿件。"));
    await send(page, "你好");
    await expect(page.getByTestId("model-label")).toHaveText("fake");
    await expect(page.getByTestId("effort-label")).toHaveText("默认");
    await expect(page.getByTestId("model-btn")).toHaveAttribute("data-source", "default");
    await idle(page);
    await shoot(page, "1-idle");

    // 模型下拉：列表来自代理 /models，当前项打勾
    await page.getByTestId("model-btn").click();
    await expect(page.getByTestId("model-row")).toHaveCount(4);
    await expect(page.locator('[data-testid=model-row][data-model="fake"]')).toHaveAttribute("aria-current", "true");
    await shoot(page, "2-model-open");
    await page.locator('[data-testid=model-row][data-model="kimi-k3"]').click();
    await expect(page.getByTestId("model-label")).toHaveText("kimi-k3");
    await expect(page.getByTestId("model-btn")).toHaveAttribute("data-source", "session");

    // 推理下拉（A1 精简为单套分段滑块 + 实时说明）
    await page.getByTestId("effort-btn").click();
    await expect(page.getByTestId("effort-seg-btn")).toHaveCount(7);
    await shoot(page, "3-effort-open");
    await page.locator('[data-testid=effort-seg-btn][data-effort="low"]').click();
    await expect(page.getByTestId("effort-label")).toHaveText("低");

    // 下一轮请求用新设置；回合在跑时两个按钮置灰
    llm.push({ message: { role: "assistant", content: "换了模型之后的回答。" }, delayMs: 2500 });
    await send(page, "再说一次");
    await expect(page.getByTestId("composer-stop")).toBeVisible();
    // D149：running 也可用（core 排队到回合收尾执行，下个回合生效）——不再置灰
    await expect(page.getByTestId("model-btn")).toBeEnabled();
    await expect(page.getByTestId("effort-btn")).toBeEnabled();
    await shoot(page, "4-running");
    await idle(page);
    const last = llm.requests[llm.requests.length - 1];
    expect([last.model, last.reasoning_effort]).toEqual(["kimi-k3", "low"]);
    expect(llm.requests[0].model).toBe("fake");
    expect("reasoning_effort" in llm.requests[0]).toBe(false);

    // 对话框文字命令走同一条路：/model default → 回到默认，按钮跟着变；不进模型
    const before = llm.requests.length;
    await send(page, "/model default");
    await expect(page.getByTestId("model-label")).toHaveText("fake");
    await expect(page.getByTestId("model-btn")).toHaveAttribute("data-source", "default");
    await expect(page.getByTestId("effort-label")).toHaveText("低");
    await idle(page);
    expect(llm.requests.length).toBe(before);
    await shoot(page, "5-after-slash");

    // 裸 /model、/thinking：展开对应下拉（不发送、不进模型），点一行才切换
    await send(page, "/model");
    await expect(page.getByTestId("model-pop")).toBeVisible();
    await expect(page.getByTestId("composer-input")).toHaveValue("");
    await expect(page.getByTestId("model-row")).toHaveCount(4);
    await shoot(page, "6-slash-model");
    await page.locator('[data-testid=model-row][data-model="kimi-k2.8"]').click();
    await expect(page.getByTestId("model-label")).toHaveText("kimi-k2.8");
    await send(page, "/thinking");
    await expect(page.getByTestId("effort-pop")).toBeVisible();
    await page.locator('[data-testid=effort-seg-btn][data-effort="high"]').click();
    await expect(page.getByTestId("effort-label")).toHaveText("高");
    await idle(page);
    expect(llm.requests.length).toBe(before);

    // D156 + A1：换到实测支持集窄的模型（gemini-3.8-flash-high 表里只 low/medium/high/none），
    // effort 分段条只列 4 档（不是全档 7）；切回不在表里的 kimi-k3 恢复全档。
    await page.getByTestId("model-btn").click();
    await page.locator('[data-testid=model-row][data-model="gemini-3.8-flash-high"]').click();
    await expect(page.getByTestId("model-label")).toHaveText("gemini-3.8-flash-high");
    await page.getByTestId("effort-btn").click();
    await expect(page.getByTestId("effort-pop")).toBeVisible();
    await expect(page.getByTestId("effort-seg-btn")).toHaveCount(4); // none/low/medium/high 子集 → 4
    await expect(page.locator('[data-testid=effort-seg-btn][data-effort="xhigh"]')).toHaveCount(0);
    // Shift+Tab 循环：当前 high → Shift+Tab 到 none（绕回）；再按一轮 → low
    await page.locator('[data-testid=effort-seg-btn][data-effort="high"]').focus();
    await page.keyboard.press("Shift+Tab");
    await expect(page.getByTestId("effort-label")).toHaveText("关");
    // gemini-3.8 支持集 [none,low,medium,high]（无 minimal）：none → low
    await page.keyboard.press("Shift+Tab");
    await expect(page.getByTestId("effort-label")).toHaveText("低");
    await page.keyboard.press("Escape");
    // 换回 kimi-k3（表里没记 → 全档）
    await page.getByTestId("model-btn").click();
    await page.locator('[data-testid=model-row][data-model="kimi-k3"]').click();
    await expect(page.getByTestId("model-label")).toHaveText("kimi-k3");
    await page.getByTestId("effort-btn").click();
    await expect(page.getByTestId("effort-seg-btn")).toHaveCount(7);
    await page.keyboard.press("Escape");
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});

test("D91 长会话名 + 窄窗：会话名截断，模型 / 推理按钮完整、不重叠", async () => {
  test.setTimeout(120_000);
  const LONG = "2026-10-13-伪恋-鹅诚士郎的束胸力学";
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, [LONG]);
  const L = await launchSession(fx.repo);
  const page = L.page;
  try {
    await page.setViewportSize({ width: 1000, height: 820 });
    await page.locator("[data-testid=episode]", { hasText: LONG }).first().click();
    llm.push(assistant("好。"));
    await send(page, "你好");
    await expect(page.getByTestId("model-label")).toHaveText("fake");
    await idle(page);
    await shoot(page, "7-long-name");
    const box = async (id: string) => (await page.getByTestId(id).boundingBox())!;
    const [target, model, effort, input] = [await box("composer-target"), await box("model-btn"), await box("effort-btn"), await box("composer-input")];
    // 按钮按内容宽度完整显示（没被压扁）：按钮与标签都不溢出
    for (const id of ["model-btn", "model-label", "effort-btn"]) {
      expect(await page.getByTestId(id).evaluate((el) => el.scrollWidth <= el.clientWidth), id).toBe(true);
    }
    expect(target.x + target.width).toBeLessThanOrEqual(model.x + 0.5);
    expect(model.x + model.width).toBeLessThanOrEqual(effort.x + 0.5);
    expect(effort.x + effort.width).toBeLessThanOrEqual(input.x + input.width + 0.5);
    // 会话名被截断（全名在悬停提示里）
    await expect(page.getByTestId("composer-target")).toHaveAttribute("title", LONG);
    expect(await page.getByTestId("composer-target").evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);

    // 真实长模型名 + 更窄的栏：模型名先截断（全名在悬停提示），推理与发送按钮仍完整、都在输入框里
    await page.getByTestId("model-btn").click();
    await page.locator('[data-testid=model-row][data-model="gemini-3.8-flash-high"]').click();
    await expect(page.getByTestId("model-label")).toHaveText("gemini-3.8-flash-high");
    await page.setViewportSize({ width: 900, height: 820 }); // 对话栏约 300px，与人实际窗口相当
    await page.waitForTimeout(200);
    await shoot(page, "8-narrow-long-model");
    await expect(page.getByTestId("model-btn")).toHaveAttribute("title", /^gemini-3\.8-flash-high · /);
    const [m2, e2, send2, input2] = [await box("model-btn"), await box("effort-btn"), await box("composer-send"), await box("composer-input")];
    expect(m2.x + m2.width).toBeLessThanOrEqual(e2.x + 0.5);
    expect(e2.x + e2.width).toBeLessThanOrEqual(send2.x + 0.5);
    expect(send2.x + send2.width).toBeLessThanOrEqual(input2.x + input2.width + 0.5);
    for (const id of ["effort-btn", "composer-send"]) {
      expect(await page.getByTestId(id).evaluate((el) => el.scrollWidth <= el.clientWidth), id).toBe(true);
    }
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});

test("D168 新会话未发消息前（phase=none）也可调推理强度 + 信号格 + 分段滑块", async () => {
  test.setTimeout(90_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, ["ep1"]);
  const L = await launchSession(fx.repo);
  const page = L.page;
  try {
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.locator("[data-testid=episode]", { hasText: "ep1" }).first().click();
    // phase === "none"（尚未发送任何消息）：模型与推理按钮立即可用、无置灰锁死
    await expect(page.getByTestId("model-btn")).toBeEnabled();
    await expect(page.getByTestId("effort-btn")).toBeEnabled();
    await expect(page.getByTestId("effort-meter")).toBeVisible();

    await page.getByTestId("effort-btn").click();
    await expect(page.getByTestId("effort-pop")).toBeVisible();
    await expect(page.getByTestId("effort-seg-bar")).toBeVisible();
    const segCount = await page.getByTestId("effort-seg-btn").count();
    expect(segCount).toBeGreaterThanOrEqual(4);

    // 点分段滑块「高」→ pending 生效，按钮信号格亮 4 格
    await page.locator('[data-testid=effort-seg-btn][data-effort="high"]').click();
    await expect(page.getByTestId("effort-label")).toHaveText("高");
    await expect(page.getByTestId("effort-pending")).toBeVisible();
    await expect(page.getByTestId("effort-meter")).toHaveAttribute("data-level", "4");

    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true });
      await page.getByTestId("effort-btn").click();
      await page.getByTestId("effort-seg-bar").waitFor();
      await page.waitForTimeout(150);
      await page.screenshot({ path: join(SHOTS, "d168-1280.png") });
      await page.keyboard.press("Escape");
    }

    // 切到 devin/gpt-6-luna 后仍能自由选高/超高档位（不因未入旧探针表被锁）
    await page.getByTestId("model-btn").click();
    if (SHOTS) {
      await page.locator('[data-testid=model-row]').first().waitFor();
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.waitForTimeout(150);
      await page.screenshot({ path: join(SHOTS, "d168-1440.png") });
      await page.setViewportSize({ width: 1280, height: 800 });
    }
    await page.getByTestId("model-custom-input").fill("devin/gpt-6-luna");
    await page.getByTestId("model-custom-submit").click();
    await expect(page.getByTestId("model-label")).toHaveText("devin/gpt-6-luna");
    await page.getByTestId("effort-btn").click();
    await expect(page.locator('[data-testid=effort-seg-btn][data-effort="xhigh"]')).toBeVisible();
    await page.locator('[data-testid=effort-seg-btn][data-effort="xhigh"]').click();
    await expect(page.getByTestId("effort-label")).toHaveText("超高");
    await expect(page.getByTestId("effort-meter")).toHaveAttribute("data-level", "5");

    // 发首条消息时，预选的模型与推理强度一起带出并落库请求
    llm.push(assistant("明白。"));
    await send(page, "你好");
    await expect(page.getByTestId("model-label")).toHaveText("devin/gpt-6-luna");
    await expect(page.getByTestId("effort-label")).toHaveText("超高");
    await expect(page.getByTestId("effort-pending")).toHaveCount(0);
    await idle(page);
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});

test("D170：/login 与工具栏弹窗支持 44 家服务商、分组过滤、连入后 /model 联动及 1280/1440 无溢出", async () => {
  test.setTimeout(90_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, ["ep1"]);
  const L = await launchSession(fx.repo);
  const checkModalLayout = async (page: any) => {
    const metrics = await page.evaluate(() => {
      const m = document.querySelector("[data-testid=login-modal]") as HTMLElement | null;
      const listPane = document.querySelector(".login-provider-list") as HTMLElement | null;
      const detailPane = document.querySelector(".login-detail-pane") as HTMLElement | null;
      const closeBtn = document.querySelector("[data-testid=login-close-btn]") as HTMLElement | null;
      const submitBtn = document.querySelector("[data-testid=login-submit-btn]") as HTMLElement | null;
      if (!m || !listPane || !detailPane || !closeBtn) return null;
      const mr = m.getBoundingClientRect();
      const lr = listPane.getBoundingClientRect();
      const dr = detailPane.getBoundingClientRect();
      const cr = closeBtn.getBoundingClientRect();
      const sr = submitBtn ? submitBtn.getBoundingClientRect() : null;
      return {
        vw: window.innerWidth,
        vh: window.innerHeight,
        modalRight: mr.right,
        modalBottom: mr.bottom,
        modalOverflowX: m.scrollWidth - m.clientWidth,
        detailOverflowX: detailPane.scrollWidth - detailPane.clientWidth,
        panesOverlapX: lr.right > dr.left + 1,
        closeOutsideModal: cr.right > mr.right + 1 || cr.left < mr.left - 1,
        submitClipped: sr ? sr.bottom > mr.bottom + 1 : false,
      };
    });
    expect(metrics).not.toBeNull();
    expect(metrics!.modalRight).toBeLessThanOrEqual(metrics!.vw + 1);
    expect(metrics!.modalBottom).toBeLessThanOrEqual(metrics!.vh + 1);
    expect(metrics!.modalOverflowX).toBeLessThanOrEqual(1);
    expect(metrics!.detailOverflowX).toBeLessThanOrEqual(1);
    expect(metrics!.panesOverlapX).toBe(false);
    expect(metrics!.closeOutsideModal).toBe(false);
    expect(metrics!.submitClipped).toBe(false);
  };
  try {
    const { page } = L;
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.locator("[data-testid=episode]", { hasText: "ep1" }).first().click();
    await expect(page.getByTestId("login-btn")).toBeVisible();

    // 输入框发 /login 直接弹认证窗（不发给模型）
    const box = page.getByTestId("composer-input");
    await box.fill("/login");
    await box.press("Enter");
    const modal = page.getByTestId("login-modal");
    await expect(modal).toBeVisible();
    await expect(page.getByTestId("login-provider-row")).toHaveCount(44);
    await expect(page.getByTestId("login-group-oauth")).toBeVisible();
    await expect(page.getByTestId("login-group-flagship")).toBeVisible();
    await expect(page.getByTestId("login-group-cloud")).toBeVisible();
    await expect(page.getByTestId("login-group-local")).toBeVisible();
    await checkModalLayout(page);

    // 搜索支持环境变量名 & 协议名过滤，并渲染云平台附加字段
    const search = page.getByTestId("login-provider-search");
    await search.fill("GEMINI_API_KEY");
    await expect(page.locator('[data-testid=login-provider-row][data-provider="google"]')).toBeVisible();
    await search.fill("bedrock-converse-stream");
    await expect(page.getByTestId("login-provider-row")).toHaveCount(1);
    await page.locator('[data-testid=login-provider-row][data-provider="amazon-bedrock"]').click();
    await expect(page.getByTestId("login-extra-aws_region")).toBeVisible();
    await checkModalLayout(page);
    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true });
      await page.waitForTimeout(150);
      await page.screenshot({ path: join(SHOTS, "d170-cloud-1280.png") });
    }

    // 切换到 github-copilot oauth_device，确认 extra_fields（enterprise_domain）可见且可输入
    await search.fill("copilot");
    await page.locator('[data-testid=login-provider-row][data-provider="github-copilot"]').click();
    await expect(page.getByTestId("login-extra-enterprise_domain")).toBeVisible();
    await page.getByTestId("login-extra-enterprise_domain").fill("ghe.example.com");
    await checkModalLayout(page);

    // 搜索过滤服务商并连接 DeepSeek
    await search.fill("DeepSeek");
    await expect(page.getByTestId("login-provider-row")).toHaveCount(1);
    await page.locator('[data-testid=login-provider-row][data-provider="deepseek"]').click();
    await page.getByTestId("login-key-input").fill("sk-deepseek-e2e-test-987654");
    await page.getByTestId("login-submit-btn").click();
    await expect(page.getByTestId("login-connected-card")).toBeVisible();
    await expect(page.getByTestId("login-key-input")).toHaveValue("");
    await search.fill("");
    await expect(page.getByTestId("login-provider-row")).toHaveCount(44);
    await expect(page.getByTestId("login-group-connected")).toBeVisible();
    await checkModalLayout(page);

    if (SHOTS) {
      mkdirSync(SHOTS, { recursive: true });
      await page.waitForTimeout(150);
      await page.screenshot({ path: join(SHOTS, "d170-1280.png") });
      await page.locator('[data-testid=login-provider-row][data-provider="anthropic"]').click();
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.waitForTimeout(150);
      await checkModalLayout(page);
      await page.screenshot({ path: join(SHOTS, "d170-1440.png") });
      await page.setViewportSize({ width: 1280, height: 800 });
    }

    await page.getByTestId("login-close-btn").click();
    await expect(modal).toHaveCount(0);
    // 已连接服务商且模型正常时，工具栏「登录」按钮自动收起，省出窄栏空间
    await expect(page.getByTestId("login-btn")).toHaveCount(0);

    // 模型菜单立刻包含已登录服务商的模型并可选中，且菜单头提供“服务商登录”入口与已连接计数
    await page.getByTestId("model-btn").click();
    await expect(page.getByTestId("model-pop-login")).toBeVisible();
    await expect(page.getByTestId("login-connected-count")).toHaveText("1");
    const dsRow = page.locator('[data-testid=model-row][data-model="deepseek/deepseek-chat"]');
    await expect(dsRow).toBeVisible();
    await dsRow.click();
    await expect(page.getByTestId("model-label")).toHaveText("deepseek/deepseek-chat");

    // 通过模型菜单顶部的“服务商登录”进入并退出登录 DeepSeek → 工具栏恢复“登录”提示、模型菜单移除该服务商模型
    await page.getByTestId("model-btn").click();
    await page.getByTestId("model-pop-login").click();
    await expect(modal).toBeVisible();
    await page.locator('[data-testid=login-provider-row][data-provider="deepseek"]').click();
    await page.getByTestId("login-key-input").fill("sk-should-reset-on-logout");
    await expect(page.getByTestId("login-logout-btn")).toBeVisible();
    await page.getByTestId("login-logout-btn").click();
    // A2：退出登录采用弹窗内二段确认，防误点
    await expect(page.getByTestId("login-logout-confirm")).toBeVisible();
    await page.getByTestId("login-logout-confirm").click();
    await expect(page.getByTestId("login-connected-card")).toHaveCount(0);
    await expect(page.getByTestId("login-key-input")).toHaveValue("");
    await page.getByTestId("login-close-btn").click();
    await expect(page.getByTestId("login-btn")).toBeVisible();

    await page.getByTestId("model-btn").click();
    await expect(page.getByTestId("login-connected-count")).toHaveCount(0);
    await expect(page.locator('[data-testid=model-row][data-model="deepseek/deepseek-chat"]')).toHaveCount(0);
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});

test("A2 跨会话默认模型：保存默认 → 新会话顶栏直接展示并生效 → 也可临时恢复仓库默认", async () => {
  test.setTimeout(120_000);
  const llm = await startFakeLlm();
  const fx = realCoreFixture(llm.url, ["ep1", "ep2"]);
  const L = await launchSession(fx.repo);
  const page = L.page;
  try {
    await page.setViewportSize({ width: 1280, height: 820 });
    await page.locator("[data-testid=episode]", { hasText: "ep1" }).first().click();
    // 选 kimi-k3 并显式设为新会话默认
    await page.getByTestId("model-btn").click();
    await page.locator('[data-testid=model-row][data-model="kimi-k3"]').click();
    await expect(page.getByTestId("model-label")).toHaveText("kimi-k3");
    await page.getByTestId("model-btn").click();
    await page.getByTestId("model-set-default").click();
    await expect(page.getByTestId("model-pop-user-default")).toContainText("kimi-k3");
    await page.keyboard.press("Escape");

    // 切到未启动的新期 ep2：顶栏直接展示即将生效的 kimi-k3，下拉对应行带当前勾选标记，且可点「恢复默认模型」临时回退仓库默认
    await page.locator("[data-testid=episode]", { hasText: "ep2" }).first().click();
    await expect(page.getByTestId("model-label")).toHaveText("kimi-k3");
    await page.getByTestId("model-btn").click();
    await expect(page.locator('[data-testid=model-row][data-model="kimi-k3"]')).toHaveAttribute("aria-current", "true");
    await expect(page.getByTestId("model-reset")).toBeVisible();
    await page.getByTestId("model-reset").click();
    await expect(page.getByTestId("model-label")).toHaveText("—");

    // 发出首条消息：必须使用仓库默认 fake，而不是被 settings.json 里的 kimi-k3 强行覆盖
    llm.push(assistant("好，用默认模型。"));
    await send(page, "你好");
    await expect(page.getByTestId("model-label")).toHaveText("fake");
    await idle(page);
    expect(llm.requests[llm.requests.length - 1].model).toBe("fake");
  } finally {
    await stubQuit(L, "quit").catch(() => undefined);
    await L.app.close().catch(() => undefined);
    await llm.close();
    fx.cleanup();
  }
});
