import { describe, expect, it } from "vitest";
import { composeEpisodeName, todayDatePrefix, todayPlaceholder } from "../../src/renderer/NewEpisodeForm";

describe("NewEpisodeForm 日期前缀组合", () => {
  it("todayDatePrefix 按本地 YYYY-MM-DD- 补零，占位文案中性化不限于番剧", () => {
    expect(todayDatePrefix(new Date(2026, 0, 5))).toBe("2026-01-05-");
    expect(todayDatePrefix(new Date(2026, 11, 5))).toBe("2026-12-05-");
    const ph = todayPlaceholder("2026-12-05-");
    expect(ph).toContain("作品名-标题");
    expect(ph).not.toContain("番名");
  });

  it("兼容电影、多季美剧三位集号与纪录片期名", () => {
    expect(composeEpisodeName("奥本海默-视听拉片", true, "2026-12-11-")).toBe("2026-12-11-奥本海默-视听拉片");
    expect(composeEpisodeName("长篇剧集-S01E105拆解", true, "2026-12-11-")).toBe("2026-12-11-长篇剧集-S01E105拆解");
    expect(composeEpisodeName("BBC-1969登月档案", false, "2026-12-11-")).toBe("BBC-1969登月档案");
  });

  it("开启前缀时自动补齐，已有日期（含单数字月日）不重复拼，关闭时不补", () => {
    expect(composeEpisodeName("春物-一色彩羽的小恶魔茶艺学", true, "2026-12-05-")).toBe(
      "2026-12-05-春物-一色彩羽的小恶魔茶艺学",
    );
    expect(composeEpisodeName("  春物-测试  ", true, "2026-12-05-")).toBe("2026-12-05-春物-测试");
    expect(composeEpisodeName("2026-09-26-e2e-新期", true, "2026-12-05-")).toBe("2026-09-26-e2e-新期");
    expect(composeEpisodeName("2026-9-2-春物", true, "2026-12-05-")).toBe("2026-9-2-春物");
    expect(composeEpisodeName("2026-09-2-春物", true, "2026-12-05-")).toBe("2026-09-2-春物");
    expect(composeEpisodeName("春物-一色彩羽的小恶魔茶艺学", false, "2026-12-05-")).toBe(
      "春物-一色彩羽的小恶魔茶艺学",
    );
    expect(composeEpisodeName("   ", true, "2026-12-05-")).toBe("");
  });

  it("含非法前导符号或路径分隔符时原样透传给 core 报错，不靠前缀掩盖", () => {
    expect(composeEpisodeName("../x", true, "2026-12-05-")).toBe("../x");
    expect(composeEpisodeName(".hidden", true, "2026-12-05-")).toBe(".hidden");
    expect(composeEpisodeName("_private", true, "2026-12-05-")).toBe("_private");
    expect(composeEpisodeName("-flag", true, "2026-12-05-")).toBe("-flag");
    expect(composeEpisodeName("a/b", true, "2026-12-05-")).toBe("a/b");
    expect(composeEpisodeName("a\\b", true, "2026-12-05-")).toBe("a\\b");
  });
});
