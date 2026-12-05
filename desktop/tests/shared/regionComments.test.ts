// 图片预览区域批注：归一化坐标、屏幕几何映射、入站严格校验与草稿辅助单测。
import { describe, expect, it } from "vitest";
import { checkParamKeys } from "../../src/shared/protocol";
import {
  clampNormalizedBox,
  clientToNormalized,
  COMMENT_MAX_CHARS,
  computePinPlacement,
  containRect,
  countUniqueImages,
  draftsFromAnnotations,
  formatBoxPercent,
  imageDisplayRect,
  MAX_PATH_SEG_BYTES,
  MAX_REGION_COMMENTS_PER_MESSAGE,
  MIN_BOX_NORM,
  normBoxToDisplayRect,
  regionCommentPreview,
  restoreRegionDrafts,
  shortImageName,
  stripDraftAnnotations,
  validateImageAnnotations,
} from "../../src/shared/regionComments";

const sample = {
  root: "episodes" as const,
  rel: "2026-ep1/07-cover/edit-16x9.png",
  x: 0.1,
  y: 0.2,
  w: 0.3,
  h: 0.25,
  comment: "标题偏左",
};

describe("regionComments 坐标与几何映射", () => {
  it("clampNormalizedBox 支持反向拖拽、越界截断，并拒收退化小框与非有限数", () => {
    expect(clampNormalizedBox(0.6, 0.8, 0.2, 0.3)).toEqual({ x: 0.2, y: 0.3, w: 0.4, h: 0.5 });
    expect(clampNormalizedBox(-0.5, 0.9, 1.4, 1.5)).toEqual({ x: 0, y: 0.9, w: 1, h: 0.1 });
    expect(clampNormalizedBox(0.5, 0.5, 0.5 + MIN_BOX_NORM / 2, 0.7)).toBeNull();
    expect(clampNormalizedBox(Number.NaN, 0.1, 0.5, 0.5)).toBeNull();
    expect(clampNormalizedBox(0.1, 0.1, Number.POSITIVE_INFINITY, 0.5)).toBeNull();
  });

  it("containRect 与 CSS max-width/max-height:100% + flex 居中口径一致", () => {
    // 小图不放大，保持 1:1 居中
    expect(containRect(800, 600, 400, 300)).toEqual({ left: 200, top: 150, width: 400, height: 300 });
    // 大 16:9 图按宽度受限等比缩小并上下留白
    expect(containRect(800, 600, 1920, 1080)).toEqual({ left: 0, top: 75, width: 800, height: 450 });
    // 大 3:4 竖图按高度受限等比缩小并左右留白
    expect(containRect(800, 600, 1200, 1600)).toEqual({ left: 175, top: 0, width: 450, height: 600 });
  });

  it("窗口缩放、缩放倍率与平移变换下，几何映射与精确像素数值一致（非恒等式自证）", () => {
    const view = { x: 42, y: -28, z: 2.5 };
    const imgRect = imageDisplayRect(640, 480, 1920, 1080, view);
    // 手算精确期望值：contain(640,480,1920,1080) = 640×360；×2.5 → 1600×900；
    // left = 320 + 42 - 800 = -438；top = 240 - 28 - 450 = -238
    expect(imgRect).toEqual({ left: -438, top: -238, width: 1600, height: 900 });

    const wrapRect = { left: 320, top: 80 };
    const box = { x: 0.125, y: 0.35, w: 0.4, h: 0.22 };
    const display = normBoxToDisplayRect(box, imgRect);
    expect(display.left).toBeCloseTo(-238, 6);
    expect(display.top).toBeCloseTo(77, 6);
    expect(display.width).toBeCloseTo(640, 6);
    expect(display.height).toBeCloseTo(198, 6);

    // 独立给定视口坐标验证 clientToNormalized 精确结果：
    // clientX = 320 + (-238) = 82 → localX = -238 → (-238 - (-438)) / 1600 = 0.125
    // clientY = 80 + 77 = 157 → localY = 77 → (77 - (-238)) / 900 = 0.35
    expect(clientToNormalized(82, 157, wrapRect, imgRect)).toEqual({ nx: 0.125, ny: 0.35 });
    expect(clientToNormalized(722, 355, wrapRect, imgRect)).toEqual({ nx: 0.525, ny: 0.57 });

    // 换一组窗口尺寸（模拟拖拽分隔条调宽）后，精确核对显示矩形与归一化框映射
    const resizedImgRect = imageDisplayRect(420, 720, 1920, 1080, { x: 0, y: 0, z: 1 });
    expect(resizedImgRect.left).toBeCloseTo(0, 6);
    expect(resizedImgRect.top).toBeCloseTo(241.875, 6);
    expect(resizedImgRect.width).toBeCloseTo(420, 6);
    expect(resizedImgRect.height).toBeCloseTo(236.25, 6);
    const resizedBox = normBoxToDisplayRect(box, resizedImgRect);
    expect(resizedBox.left).toBeCloseTo(52.5, 6);
    expect(resizedBox.top).toBeCloseTo(324.5625, 6);
  });

  it("computePinPlacement 对移出可视画布的框返回 null，避免角标贴边堆叠", () => {
    // 完整在画布内：角标贴在框上方
    expect(computePinPlacement({ left: 100, top: 80, width: 120, height: 60 }, 640, 480)).toEqual({ x: 100, y: 58 });
    // 完全移出顶部 / 底部 / 左侧 / 右侧 → 不渲染角标
    expect(computePinPlacement({ left: 100, top: -120, width: 80, height: 60 }, 640, 480)).toBeNull();
    expect(computePinPlacement({ left: 100, top: 500, width: 80, height: 60 }, 640, 480)).toBeNull();
    expect(computePinPlacement({ left: -200, top: 100, width: 80, height: 60 }, 640, 480)).toBeNull();
    expect(computePinPlacement({ left: 660, top: 100, width: 80, height: 60 }, 640, 480)).toBeNull();
    // 部分越出顶边但仍有交集：夹在可视顶部内侧
    expect(computePinPlacement({ left: 100, top: -20, width: 120, height: 80 }, 640, 480)).toEqual({ x: 100, y: 4 });
  });
});

describe("regionComments 协议校验与边界防线", () => {
  it("conv.send 接受可选非字符串 annotations，仍拒收未知键", () => {
    expect(checkParamKeys("conv.send", { convKey: "ep:e1", text: "", annotations: [sample] })).toBeNull();
    expect(checkParamKeys("conv.send", { convKey: "ep:e1", text: "hi" })).toBeNull();
    expect(checkParamKeys("conv.send", { convKey: "ep:e1", text: "hi", extra: "x" })).toContain("未知参数键");
  });

  it("接受合法多图批注直至上限（12 处），规范化裁剪 comment 首尾空白", () => {
    const batch = Array.from({ length: MAX_REGION_COMMENTS_PER_MESSAGE }, (_, i) => ({
      ...sample,
      root: i % 2 === 0 ? ("episodes" as const) : ("shots" as const),
      rel: i % 2 === 0 ? `2026-ep1/07-cover/c${i}.png` : `anime-a/sheet-${i}.webp`,
      comment: `  批注 #${i + 1}  `,
    }));
    const res = validateImageAnnotations(batch);
    expect(res.ok).toBe(true);
    if (res.ok) {
      expect(res.value).toHaveLength(MAX_REGION_COMMENTS_PER_MESSAGE);
      expect(res.value[0].comment).toBe("批注 #1");
    }
  });

  it("拒收超限、空数组、越界路径、非图片后缀、越界坐标、空评论与未知字段", () => {
    const tooMany = Array.from({ length: MAX_REGION_COMMENTS_PER_MESSAGE + 1 }, () => sample);
    expect(validateImageAnnotations(tooMany).ok).toBe(false);
    expect(validateImageAnnotations([]).ok).toBe(false);
    expect(validateImageAnnotations("not-array").ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, extra: 1 }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, root: "other" }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, rel: "../secret.png" }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, rel: "/abs/path.png" }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, rel: `ep1/${"a".repeat(MAX_PATH_SEG_BYTES + 1)}.png` }]).ok).toBe(false);
    // 多字节 UTF-8 段：86 汉字 = 86 字符 / 258 字节 > 255 字节上限（80 汉字 = 240 字节放行）
    expect(validateImageAnnotations([{ ...sample, rel: `ep1/${"测".repeat(86)}.png` }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, rel: `ep1/${"测".repeat(80)}.png` }]).ok).toBe(true);
    expect(validateImageAnnotations([{ ...sample, rel: "2026-ep1/02-script.md" }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, x: -0.1 }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, x: 0.8, w: 0.3 }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, w: MIN_BOX_NORM / 2 }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, comment: "   " }]).ok).toBe(false);
    expect(validateImageAnnotations([{ ...sample, comment: "a".repeat(COMMENT_MAX_CHARS + 1) }]).ok).toBe(false);
  });

  it("草稿剥离 id、失败恢复去重与摘要辅助函数工作正确", () => {
    const drafts = draftsFromAnnotations([sample, { ...sample, rel: "2026-ep1/07-cover/edit-4x3.png" }], "d");
    expect(stripDraftAnnotations(drafts)[0]).toEqual(sample);
    expect("id" in stripDraftAnnotations(drafts)[0]).toBe(false);
    expect(countUniqueImages(drafts)).toBe(2);
    expect(shortImageName(sample.rel)).toBe("edit-16x9.png");
    expect(formatBoxPercent(sample)).toBe("10%,20% 30%×25%");
    expect(regionCommentPreview("第一行\n  第二行", 64)).toBe("第一行 第二行");

    const restored = restoreRegionDrafts([drafts[1]], [drafts[0], drafts[1]]);
    expect(restored.map((x) => x.id)).toEqual(["d:0", "d:1"]);

    // 退回 + 既有草稿超过 12 处时绝不静默截断，完整保留给 UI 显式提示删减
    const ten = draftsFromAnnotations(Array.from({ length: 10 }, () => sample), "s");
    const five = draftsFromAnnotations(Array.from({ length: 5 }, () => sample), "e");
    expect(restoreRegionDrafts(five, ten)).toHaveLength(15);
  });
});
