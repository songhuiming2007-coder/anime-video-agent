// host 侧只读文件遍历、RPC 错误类型与纯格式化/校验原语（对 data/ 零写入、零 spawn）。
import * as fs from "node:fs";
import { join } from "node:path";
import type { Reach } from "../shared/contracts";
import { formatRelTime } from "../shared/relTime";
import { relPathProblem } from "../shared/mediaUrl";
import { repoRootProblem } from "../shared/repoRoot";
import type { ErrCode, FingerJson, ShotsEntry, TreeEntry } from "../shared/protocol";
import { errnoOf, type FsRead } from "./fsio";
import type { EpisodeEntry } from "./episodes";

export class RpcFail extends Error {
  constructor(
    readonly code: ErrCode,
    message: string,
    readonly tails: { stdoutTail?: string; stderrTail?: string } = {},
  ) {
    super(message);
  }
}

export const HIDDEN_TREE = (name: string) => name === ".DS_Store" || name.endsWith(".tmp") || name.endsWith(".lock");

export function defaultPidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return errnoOf(e) === "EPERM";
  }
}

export function validateRepoRoot(repoRoot: string): string | null {
  return repoRootProblem(repoRoot, {
    readText: (p) => {
      try {
        return fs.readFileSync(p, "utf-8");
      } catch {
        return null;
      }
    },
    isExecutable: (p) => {
      try {
        fs.accessSync(p, fs.constants.X_OK);
        return true;
      } catch {
        return false;
      }
    },
    exists: (p) => fs.existsSync(p),
  });
}

export function fingerOf(fsRead: FsRead, abs: string): FingerJson | null {
  try {
    const st = fsRead.statBig(abs);
    if (!st.isFile()) return null;
    return { size: Number(st.size), mtimeNs: st.mtimeNs.toString() };
  } catch {
    return null;
  }
}

/** 目录不存在（ENOENT）返回空数组；权限/I/O/非目录等真实错误按 E_UNREACHABLE 诚实抛出，绝不静默吞错。 */
export function readDirIfPresent(fsRead: FsRead, dir: string): string[] {
  try {
    return fsRead.readdir(dir);
  } catch (err) {
    if (errnoOf(err) === "ENOENT") return [];
    throw new RpcFail("E_UNREACHABLE", `目录不可读：${errnoOf(err) ?? String(err)}`);
  }
}

/** 镜头画廊（shots 根顶层 *.html；内容仍经 ava-media:// 读）。 */
export function listShots(fsRead: FsRead, dataRoot: string | null, reach: Reach, reachDetail: string): ShotsEntry[] {
  if (!dataRoot || reach !== "ok") throw new RpcFail("E_UNREACHABLE", reachDetail || "数据目录不可达");
  const root = join(dataRoot, "library/shots");
  const names = readDirIfPresent(fsRead, root);
  const out: ShotsEntry[] = [];
  for (const name of names) {
    if (!name.endsWith(".html") || name.startsWith(".")) continue;
    try {
      const st = fsRead.stat(`${root}/${name}`);
      if (st.isFile()) out.push({ name, size: st.size, mtimeMs: st.mtimeMs });
    } catch {
      /* 悬空链接等：跳过 */
    }
  }
  return out.sort((a, b) => a.name.localeCompare(b.name, "en", { numeric: true }));
}

/** 产物树列表（只读；符号链接不得越出期目录）。 */
export function listTree(
  fsRead: FsRead,
  reach: Reach,
  reachDetail: string,
  dirExists: (p: string) => boolean,
  refreshEpisodes: () => void,
  e: EpisodeEntry,
  relDir: string,
): TreeEntry[] {
  if (relDir !== "" && relPathProblem(relDir) !== null) throw new RpcFail("E_BAD_REQUEST", `非法目录 ${relDir}`);
  if (reach !== "ok") throw new RpcFail("E_UNREACHABLE", reachDetail || "数据目录不可达");
  const dir = relDir === "" ? e.abs : `${e.abs}/${relDir}`;
  let names: string[];
  try {
    if (relDir !== "") {
      const epReal = fsRead.realpath(e.abs);
      const dirReal = fsRead.realpath(dir);
      if (!dirReal.startsWith(`${epReal}/`)) throw new RpcFail("E_BAD_REQUEST", `目录经符号链接指向期目录之外：${relDir}`);
    }
    names = fsRead.readdir(dir);
  } catch (err) {
    if (err instanceof RpcFail) throw err;
    if (!dirExists(e.abs)) {
      refreshEpisodes();
      throw new RpcFail("E_STALE", "期目录已不存在");
    }
    throw new RpcFail("E_UNREACHABLE", `目录不可读：${errnoOf(err) ?? String(err)}`);
  }
  const out: TreeEntry[] = [];
  for (const name of names) {
    if (HIDDEN_TREE(name)) continue;
    const rel = relDir === "" ? name : `${relDir}/${name}`;
    try {
      const st = fsRead.stat(`${dir}/${name}`);
      out.push({ name, rel, kind: st.isDirectory() ? "dir" : st.isFile() ? "file" : "other", size: st.size, mtimeMs: st.mtimeMs });
    } catch {
      out.push({ name, rel, kind: "other", size: 0, mtimeMs: 0 });
    }
  }
  return out.sort((a, b) => ((a.kind === "dir") !== (b.kind === "dir") ? (a.kind === "dir" ? -1 : 1) : a.name.localeCompare(b.name, "en", { numeric: true })));
}

export function linesOf(stdout: string, stderr: string): string[] {
  return `${stdout}\n${stderr}`.split("\n").map((l) => l.trimEnd()).filter((l) => l !== "");
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) {
    const kb = n / 1024;
    return `${kb >= 100 || Number.isInteger(kb) ? Math.round(kb) : kb.toFixed(1)} KB`;
  }
  const mb = n / (1024 * 1024);
  return `${mb >= 100 || Number.isInteger(mb) ? Math.round(mb) : mb.toFixed(1)} MB`;
}

export function relTimeOfIso(iso: string, nowMs: number): string {
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? formatRelTime(ms, nowMs) : iso;
}

/** 严格规范化 https:// 链接（大小写无关协议、拒控制字符与凭据段），不合式返回 null。 */
export function normalizeHttpsUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 4096 || /[\x00-\x1f\x7f]/.test(trimmed)) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password) return null;
    return parsed.toString();
  } catch {
    return null;
  }
}
