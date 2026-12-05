// P0-4：验证 clearComposerState() 同步推进模块级 repoEpoch，在 React render 尚未提交的同一微任务窗口内即拦截旧仓回灌。
import { describe, expect, it } from "vitest";
import { clearComposerState, currentRepoEpoch } from "../../src/renderer/Composer";

describe("Composer 切仓同步代次（P0-4）", () => {
  it("clearComposerState 同步递增 repoEpoch，同一微任务内拒绝的旧请求立即识别为过期", async () => {
    const sentEpoch = currentRepoEpoch();
    let rejectOldSend!: (err: Error) => void;
    const oldSend = new Promise<void>((_, reject) => {
      rejectOldSend = reject;
    });

    let leakedToNewRepo = false;
    const settled = oldSend.then(
      () => {},
      () => {
        if (currentRepoEpoch() !== sentEpoch) return;
        leakedToNewRepo = true;
      },
    );

    // 模拟切仓：同步执行 clearComposerState，在任何 React render 发生前的同一轮微任务里 reject 旧请求
    clearComposerState();
    expect(currentRepoEpoch()).toBe(sentEpoch + 1);
    rejectOldSend(new Error("E_BUSY: repo switching"));
    await settled;
    expect(leakedToNewRepo).toBe(false);
  });
});
