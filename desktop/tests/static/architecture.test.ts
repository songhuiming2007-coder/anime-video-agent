// Desktop 架构防反弹守卫：文件行数棘轮 + 零循环依赖（带正反例自测）。
import { dirname, relative, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { SRC, moduleSpecifiers, sourceFiles, type SourceFile } from "./scan";

// 新建 desktop/src/**/*.{ts,tsx} 文件硬上限。
// 依据：本轮抽离的新组件与服务子模块全部 <= 801 行，900 行兼顾深模块完整度与低认知负荷。
export const DESKTOP_NEW_FILE_MAX_LINES = 900;

// 存量超限文件基线表（只降不升）：
// - 若文件增长超过基线 → 失败；
// - 若文件降至 <= 900 行或被删除 → 失败（催促移出基线表，防死条目占位）。
export const DESKTOP_LINE_RATCHET: Readonly<Record<string, number>> = {
  "host/service.ts": 1872,
  "host/sessions.ts": 1703,
  "renderer/ConversationPane.tsx": 1563,
  "renderer/SessionHeader.tsx": 1375,
  "renderer/App.tsx": 1258,
  "host/spawner.ts": 1218,
  "renderer/LoginModal.tsx": 1181,
  "shared/convFold.ts": 1153,
  "renderer/VoicePanel.tsx": 1121,
};

function lineCount(text: string): number {
  if (text.length === 0) return 0;
  return text.split(/\r?\n/).length - (text.endsWith("\n") ? 1 : 0);
}

export function checkDesktopLineRatchet(
  files: readonly SourceFile[],
  ratchet: Readonly<Record<string, number>> = DESKTOP_LINE_RATCHET,
  newMax = DESKTOP_NEW_FILE_MAX_LINES,
): string[] {
  const counts = new Map<string, number>();
  const errors: string[] = [];
  for (const f of files) {
    const n = lineCount(f.text);
    counts.set(f.rel, n);
    const cap = ratchet[f.rel] ?? newMax;
    if (n > cap) {
      const kind = f.rel in ratchet ? "存量超限文件继续膨胀" : "新建/达标文件超过硬上限";
      errors.push(`${f.rel}: ${n} 行 > 上限 ${cap} 行（${kind}）`);
    }
  }
  for (const rel of Object.keys(ratchet).sort()) {
    const actual = counts.get(rel);
    if (actual === undefined) {
      errors.push(`棘轮基线死条目（文件已不存在，请移出 DESKTOP_LINE_RATCHET）: ${rel}`);
    } else if (actual <= newMax) {
      errors.push(`棘轮基线过期（${rel} 已降至 ${actual} 行 <= ${newMax}，请移出 DESKTOP_LINE_RATCHET）`);
    }
  }
  return errors;
}

function resolveRelativeTarget(fromRel: string, spec: string, known: ReadonlySet<string>): string | null {
  if (!spec.startsWith(".")) return null;
  const base = resolve(SRC, dirname(fromRel), spec);
  const relBase = relative(SRC, base).split("\\").join("/");
  for (const cand of [relBase, `${relBase}.ts`, `${relBase}.tsx`, `${relBase}/index.ts`, `${relBase}/index.tsx`]) {
    if (known.has(cand)) return cand;
  }
  return null;
}

export function findDesktopImportCycles(files: readonly SourceFile[]): string[][] {
  const known = new Set(files.map((f) => f.rel));
  const graph = new Map<string, string[]>();
  for (const f of files) {
    const edges = new Set<string>();
    for (const spec of moduleSpecifiers(f)) {
      const target = resolveRelativeTarget(f.rel, spec, known);
      if (target && target !== f.rel) edges.add(target);
    }
    graph.set(f.rel, [...edges].sort());
  }

  // Tarjan SCC
  let idx = 0;
  const indices = new Map<string, number>();
  const lowlink = new Map<string, number>();
  const stack: string[] = [];
  const onStack = new Set<string>();
  const cycles: string[][] = [];

  const strongconnect = (v: string): void => {
    indices.set(v, idx);
    lowlink.set(v, idx);
    idx += 1;
    stack.push(v);
    onStack.add(v);
    for (const w of graph.get(v) ?? []) {
      if (!indices.has(w)) {
        strongconnect(w);
        lowlink.set(v, Math.min(lowlink.get(v)!, lowlink.get(w)!));
      } else if (onStack.has(w)) {
        lowlink.set(v, Math.min(lowlink.get(v)!, indices.get(w)!));
      }
    }
    if (lowlink.get(v) === indices.get(v)) {
      const comp: string[] = [];
      for (;;) {
        const w = stack.pop()!;
        onStack.delete(w);
        comp.push(w);
        if (w === v) break;
      }
      if (comp.length > 1) cycles.push(comp.sort());
    }
  };

  for (const v of [...graph.keys()].sort()) {
    if (!indices.has(v)) strongconnect(v);
  }
  return cycles;
}

const src = (rel: string, text: string): SourceFile => ({ rel, text });
const linesOf = (n: number): string => "const x = 1;\n".repeat(n);

describe("ARCH-1 Desktop 文件行数棘轮（只降不升 + 新文件 <= 900 行）", () => {
  it("检查器自测（正反例）", () => {
    const r = { "renderer/Big.tsx": 1200 };
    expect(checkDesktopLineRatchet([src("renderer/Ok.tsx", linesOf(300)), src("renderer/Big.tsx", linesOf(1150))], r)).toEqual([]);
    expect(checkDesktopLineRatchet([src("renderer/NewTooBig.tsx", linesOf(901)), src("renderer/Big.tsx", linesOf(1200))], r)).toHaveLength(1);
    expect(checkDesktopLineRatchet([src("renderer/Big.tsx", linesOf(1201))], r)).toHaveLength(1);
    expect(checkDesktopLineRatchet([src("renderer/Ok.tsx", linesOf(100))], r)).toHaveLength(1);
    expect(checkDesktopLineRatchet([src("renderer/Big.tsx", linesOf(850))], r)).toHaveLength(1);
  });

  it("真实源码", () => {
    expect(checkDesktopLineRatchet(sourceFiles())).toEqual([]);
  });
});

describe("ARCH-2 Desktop 源码零循环导入（含相对 type import）", () => {
  it("检查器自测（正反例）", () => {
    const dag = [
      src("shared/a.ts", "export const a = 1;"),
      src("shared/b.ts", 'import { a } from "./a"; export const b = a;'),
    ];
    expect(findDesktopImportCycles(dag)).toEqual([]);

    const cyc = [
      src("shared/a.ts", 'import { b } from "./b"; export const a = b;'),
      src("shared/b.ts", 'import { a } from "./a"; export const b = a;'),
    ];
    expect(findDesktopImportCycles(cyc)).toEqual([["shared/a.ts", "shared/b.ts"]]);
  });

  it("真实源码", () => {
    expect(findDesktopImportCycles(sourceFiles())).toEqual([]);
  });
});
