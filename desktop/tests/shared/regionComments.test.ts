// 图片预览区域批注：归一化坐标、屏幕几何映射、入站严格校验与草稿辅助单测。
import { describe, expect, it } from "vitest";
import { checkParamKeys } from "../../src/shared/protocol";
import {
  clampNormalizedBox,
  clientToNormalized,
  COMMENT_MAX_CHARS,
  containRect,
  countUniqueImages,
  draftsFromAnnotations,
  formatBoxPercent,
  imageDisplayRect,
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

  it("窗口缩放、缩放倍率与平移变换下，归一化坐标往返映射零偏移", () => {
    const view = { x: 42, y: -28, z: 2.5 };
    const imgRect = imageDisplayRect(640, 480, 1920, 1080, view);
    const wrapRect = { left: 320, top: 80 };
    const box = { x: 0.125, y: 0.35, w: 0.4, h: 0.22 };
    const display = normBoxToDisplayRect(box, imgRect);
    const tl = clientToNormalized(wrapRect.left + display.left, wrapRect.top + display.top, wrapRect, imgRect);
    const br = clientToNormalized(
      wrapRect.left + display.left + display.width,
      wrapRect.top + display.top + display.height,
      wrapRect,
      imgRect,
    );
    expect(tl).not.toBeNull();
    expect(br).not.toBeNull();
    expect(tl!.nx).toBeCloseTo(box.x, 6);
    expect(tl!.ny).toBeCloseTo(box.y, 6);
    expect(br!.nx - tl!.nx).toBeCloseTo(box.w, 6);
    expect(br!.ny - tl!.ny).toBeCloseTo(box.h, 6);

    // 换一组窗口尺寸（模拟拖拽分隔条调宽）后，同一归一化框仍映射在图片同比例位置
    const resizedImgRect = imageDisplayRect(420, 720, 1920, 1080, { x: 0, y: 0, z: 1 });
    const resizedBox = normBoxToDisplayRect(box, resizedImgRect);
    expect((resizedBox.left - resizedImgRect.left) / resizedImgRect.width).toBeCloseTo(box.x, 6);
    expect((resizedBox.top - resizedImgRect.top) / resizedImgRect.height).toBeCloseTo(box.y, 6);
    expect(resizedBox.width / resizedImgRect.width).toBeCloseTo(box.w, 6);
    expect(resizedBox.height / resizedImgRect.height).toBeCloseTo(box.h, 6);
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
  });
});
