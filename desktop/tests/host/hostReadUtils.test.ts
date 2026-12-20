// hostReadUtils：验证 ENOENT 放行空列表，而 EACCES/EIO/ENOTDIR 诚实抛 E_UNREACHABLE（绝不静默吞错），
// 且 reach !== "ok" 时即使 reachDetail 为空也带可读默认诊断。
import { describe, expect, it } from "vitest";
import { listShots, readDirIfPresent, RpcFail } from "../../src/host/hostReadUtils";
import type { FsRead } from "../../src/host/fsio";

function makeErrno(code: string, msg: string): NodeJS.ErrnoException {
  const err = new Error(msg) as NodeJS.ErrnoException;
  err.code = code;
  return err;
}

function stubFs(overrides: Partial<FsRead>): FsRead {
  return {
    readdir: () => [],
    stat: () => { throw makeErrno("ENOENT", "no stat"); },
    statBig: () => { throw makeErrno("ENOENT", "no statBig"); },
    lstat: () => { throw makeErrno("ENOENT", "no lstat"); },
    readlink: () => { throw makeErrno("ENOENT", "no readlink"); },
    realpath: (p) => p,
    readFile: () => new Uint8Array(),
    readRange: () => new Uint8Array(),
    ...overrides,
  };
}

describe("readDirIfPresent 与 listShots 诚实报错（绝不静默吞 I/O 错）", () => {
  it("目录不存在（ENOENT）返回空数组", () => {
    const fsRead = stubFs({ readdir: () => { throw makeErrno("ENOENT", "missing"); } });
    expect(readDirIfPresent(fsRead, "/data/library/shots")).toEqual([]);
    expect(listShots(fsRead, "/data", "ok", "")).toEqual([]);
  });

  it("权限不足（EACCES）/ I/O 错（EIO）/ 非目录（ENOTDIR）抛 E_UNREACHABLE 而非静默返回 []", () => {
    for (const code of ["EACCES", "EPERM", "EIO", "ENOTDIR"]) {
      const fsRead = stubFs({ readdir: () => { throw makeErrno(code, `${code} boom`); } });
      expect(() => readDirIfPresent(fsRead, "/data/library/shots")).toThrowError(RpcFail);
      try {
        listShots(fsRead, "/data", "ok", "");
        expect.unreachable("应抛 E_UNREACHABLE");
      } catch (e) {
        expect(e).toBeInstanceOf(RpcFail);
        expect((e as RpcFail).code).toBe("E_UNREACHABLE");
        expect((e as RpcFail).message).toContain(code);
      }
    }
  });

  it("reach !== 'ok' 且 reachDetail 为空串时仍返回非空可读报错", () => {
    const fsRead = stubFs({});
    try {
      listShots(fsRead, "/data", "missing", "");
      expect.unreachable("应抛 E_UNREACHABLE");
    } catch (e) {
      expect(e).toBeInstanceOf(RpcFail);
      expect((e as RpcFail).code).toBe("E_UNREACHABLE");
      expect((e as RpcFail).message).toBe("数据目录不可达");
    }
  });

  it("正常目录只返回顶层非隐藏 .html 并按自然序排序", () => {
    const fsRead = stubFs({
      readdir: () => ["b10.html", "b2.html", ".hidden.html", "note.txt"],
      stat: () => ({ isFile: () => true, size: 128, mtimeMs: 1000 } as ReturnType<FsRead["stat"]>),
    });
    const out = listShots(fsRead, "/data", "ok", "");
    expect(out.map((x) => x.name)).toEqual(["b2.html", "b10.html"]);
  });
});
