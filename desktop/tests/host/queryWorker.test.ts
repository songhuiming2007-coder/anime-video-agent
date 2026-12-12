// Perf v2 P3：桌面端常驻只读 Python Query Worker 单测（并发乱序按 id 匹配、崩溃回退冷启、单请求超时清理、env 隔离、切仓/关闭销毁）。
import { chmodSync, mkdirSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterAll, afterEach, describe, expect, it } from "vitest";
import { HostService } from "../../src/host/service";
import {
  QUERY_WORKER_TEMPLATES,
  __avaTestSetKeychainExec,
  disposeQueryWorker,
  groupAlive,
  keychainExecPath,
  queryViaWorker,
  queryWorkerPid,
  runCore,
  spawnLog,
} from "../../src/host/spawner";
import { cleanup, PY, tmp } from "../helpers";

const root = tmp("qworker");
afterEach(() => {
  disposeQueryWorker();
});
afterAll(() => {
  disposeQueryWorker();
  cleanup(root);
});

/** 构造带假 pipeline.agent.query_worker 与回退入口 pipeline.status 的临时 repo。 */
function makeWorkerRepo(name: string, workerPy: string, statusPy?: string): string {
  const repo = join(root, `${name}-${Math.random().toString(16).slice(2, 8)}`);
  mkdirSync(join(repo, ".venv/bin"), { recursive: true });
  mkdirSync(join(repo, "pipeline/agent"), { recursive: true });
  mkdirSync(join(repo, "data/episodes"), { recursive: true });
  symlinkSync(PY, join(repo, ".venv/bin/python"));
  writeFileSync(join(repo, "pyproject.toml"), '[project]\nname = "anime-video-agent"\n');
  writeFileSync(join(repo, "pipeline/__init__.py"), "");
  writeFileSync(join(repo, "pipeline/agent/__init__.py"), "");
  writeFileSync(join(repo, "pipeline/agent/query_worker.py"), workerPy);
  writeFileSync(
    join(repo, "pipeline/status.py"),
    statusPy ??
      [
        "import json, sys",
        'print(json.dumps({"source": "cold-fallback", "argv": sys.argv[1:]}))',
      ].join("\n") + "\n",
  );
  return repo;
}

async function waitDead(pid: number, timeoutMs = 3000): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (!groupAlive(pid)) return true;
    await new Promise<void>((r) => setTimeout(r, 30));
  }
  return !groupAlive(pid);
}

describe("P3 Query Worker 白名单与只读/写隔离", () => {
  it("白名单恰好包含 6 个纯只读模板，写操作模板被拒", async () => {
    expect([...QUERY_WORKER_TEMPLATES].sort()).toEqual([
      "AUTH_STATUS",
      "PROBE_MODEL_LIST",
      "PROJECT_META",
      "SCRIPT_STAT",
      "STATUS",
      "VOICE_INFO",
    ]);
    await expect(queryViaWorker("SAVE_SCRIPT", { ep: "/ep", size: "1", mtimeNs: "1" }, root, 1000)).rejects.toThrow(/白名单/);
    await expect(queryViaWorker("APPROVE", { ep: "/ep", stop: "02.5", approvalId: "a1" }, root, 1000)).rejects.toThrow(/白名单/);
    await expect(queryViaWorker("AUTH_COMPLETE", { provider: "deepseek" }, root, 1000)).rejects.toThrow(/白名单/);
  });

  it("写操作模板走 runCore 时不启动常驻 query worker", async () => {
    const repo = makeWorkerRepo(
      "write-bypass",
      "raise SystemExit(99)\n",
    );
    writeFileSync(join(repo, "pipeline/agent/cli.py"), 'print("write-ok")\n');
    const r = await runCore("SEAL_SCRIPT", { ep: "/ep" }, { repoRoot: repo });
    expect(r.code).toBe(0);
    expect(r.stdoutTail.trim()).toBe("write-ok");
    expect(queryWorkerPid(repo)).toBeNull();
  });
});

describe("P3 Query Worker 复用、并发乱序与故障回退", () => {
  it("同 repo 多次只读查询复用同一个常驻 worker PID，并保留 recordSpawn 计数", async () => {
    const repo = makeWorkerRepo(
      "reuse",
      [
        "import json, os, sys",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        '    out = json.dumps({"pid": os.getpid(), "op": req["op"], "args": req["args"]})',
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );
    const beforeLog = spawnLog.length;
    const r1 = await runCore("STATUS", { ep: "/ep1" }, { repoRoot: repo });
    const pid1 = queryWorkerPid(repo);
    const r2 = await runCore("VOICE_INFO", { ep: "/ep2" }, { repoRoot: repo });
    const pid2 = queryWorkerPid(repo);

    expect(r1.code).toBe(0);
    expect(r2.code).toBe(0);
    expect(pid1).not.toBeNull();
    expect(pid2).toBe(pid1);
    expect(JSON.parse(r1.stdoutFull!).pid).toBe(pid1);
    expect(JSON.parse(r2.stdoutFull!).pid).toBe(pid1);
    expect(JSON.parse(r2.stdoutFull!).op).toBe("VOICE_INFO");
    // 兼容既有 spawnNames 观测：每次逻辑调用记 1 条
    const recent = spawnLog.slice(beforeLog);
    expect(recent.map((e) => e.template)).toEqual(["STATUS", "VOICE_INFO"]);
  });

  it("并发多请求乱序回包按 id 精确匹配", async () => {
    const repo = makeWorkerRepo(
      "out-of-order",
      [
        "import json, sys",
        "batch = []",
        "for line in sys.stdin:",
        "    batch.append(json.loads(line))",
        "    if len(batch) == 3:",
        "        for req in (batch[2], batch[0], batch[1]):",
        '            out = json.dumps({"ep": req["args"]["ep"], "id": req["id"]})',
        '            sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "        sys.stdout.flush()",
        "        batch.clear()",
      ].join("\n") + "\n",
    );

    const [a, b, c] = await Promise.all([
      runCore("STATUS", { ep: "/ep-A" }, { repoRoot: repo }),
      runCore("STATUS", { ep: "/ep-B" }, { repoRoot: repo }),
      runCore("STATUS", { ep: "/ep-C" }, { repoRoot: repo }),
    ]);
    expect(JSON.parse(a.stdoutFull!).ep).toBe("/ep-A");
    expect(JSON.parse(b.stdoutFull!).ep).toBe("/ep-B");
    expect(JSON.parse(c.stdoutFull!).ep).toBe("/ep-C");
  });

  it("worker 崩溃后清理坏实例并自动透明回退到一次性冷启", async () => {
    const repo = makeWorkerRepo(
      "crash-fallback",
      [
        "import json, os, sys",
        "count = 0",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        "    count += 1",
        "    if count == 2:",
        "        os._exit(1)",
        '    out = json.dumps({"source": "worker", "ep": req["args"]["ep"]})',
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );

    const first = await runCore("STATUS", { ep: "/ok" }, { repoRoot: repo });
    expect(JSON.parse(first.stdoutFull!).source).toBe("worker");
    const oldPid = queryWorkerPid(repo)!;
    expect(oldPid).toBeGreaterThan(0);

    // 第 2 条请求触发 worker 崩溃 → 透明回退 runArgv 跑 pipeline.status
    const second = await runCore("STATUS", { ep: "/after-crash" }, { repoRoot: repo });
    expect(second.code).toBe(0);
    expect(JSON.parse(second.stdoutFull!).source).toBe("cold-fallback");
    expect(queryWorkerPid(repo)).toBeNull();
    expect(await waitDead(oldPid)).toBe(true);

    // 第 3 条请求自动懒重启新 worker
    const third = await runCore("STATUS", { ep: "/respawn" }, { repoRoot: repo });
    expect(JSON.parse(third.stdoutFull!).source).toBe("worker");
    const newPid = queryWorkerPid(repo);
    expect(newPid).not.toBeNull();
    expect(newPid).not.toBe(oldPid);
  });

  it("单请求超时立即 kill 坏 worker 并清理 pending，不死锁", async () => {
    const repo = makeWorkerRepo(
      "timeout",
      [
        "import sys, time",
        "for _ in sys.stdin:",
        "    time.sleep(30)",
      ].join("\n") + "\n",
    );

    const p1 = queryViaWorker("STATUS", { ep: "/hang-1" }, repo, 150, 64 * 1024);
    const p2 = queryViaWorker("STATUS", { ep: "/hang-2" }, repo, 5000, 64 * 1024);
    const pid = queryWorkerPid(repo)!;
    expect(pid).toBeGreaterThan(0);

    await expect(p1).rejects.toThrow(/超时/);
    await expect(p2).rejects.toThrow(/超时/);
    expect(queryWorkerPid(repo)).toBeNull();
    expect(await waitDead(pid)).toBe(true);
  });

  it("环境变量变化时销毁旧 worker 重建，绝不串旧 env", async () => {
    const repo = makeWorkerRepo(
      "env-refresh",
      [
        "import json, os, sys",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        '    out = json.dumps({"lang": os.environ.get("LANG"), "pid": os.getpid()})',
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );
    const origLang = process.env.LANG;
    try {
      process.env.LANG = "C.UTF-8";
      const r1 = await runCore("STATUS", { ep: "/e1" }, { repoRoot: repo });
      const d1 = JSON.parse(r1.stdoutFull!);
      expect(d1.lang).toBe("C.UTF-8");

      process.env.LANG = "zh_CN.UTF-8";
      const r2 = await runCore("STATUS", { ep: "/e2" }, { repoRoot: repo });
      const d2 = JSON.parse(r2.stdoutFull!);
      expect(d2.lang).toBe("zh_CN.UTF-8");
      expect(d2.pid).not.toBe(d1.pid);
      expect(await waitDead(d1.pid)).toBe(true);
    } finally {
      if (origLang === undefined) delete process.env.LANG;
      else process.env.LANG = origLang;
    }
  });

  it("测试钩子（keychainExec 非默认值）激活时绕过常驻 worker 走冷启，恢复后恢复复用", async () => {
    const repo = makeWorkerRepo(
      "hook-bypass",
      [
        "import json, sys",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        '    out = json.dumps({"source": "worker"})',
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );
    const origExec = keychainExecPath();
    try {
      __avaTestSetKeychainExec("/tmp/fake-keychain");
      const rBypass = await runCore("STATUS", { ep: "/ep" }, { repoRoot: repo });
      expect(rBypass.code).toBe(0);
      expect(JSON.parse(rBypass.stdoutFull!).source).toBe("cold-fallback");
      expect(queryWorkerPid(repo)).toBeNull();

      __avaTestSetKeychainExec("/usr/bin/security");
      const rWorker = await runCore("STATUS", { ep: "/ep" }, { repoRoot: repo });
      expect(rWorker.code).toBe(0);
      expect(JSON.parse(rWorker.stdoutFull!).source).toBe("worker");
      expect(queryWorkerPid(repo)).not.toBeNull();
    } finally {
      __avaTestSetKeychainExec(origExec);
    }
  });
});

describe("P3 生命周期：HostService stop 与切仓销毁旧 worker", () => {
  function makeValidRepo(tag: string): string {
    const repo = makeWorkerRepo(
      tag,
      [
        "import json, os, sys",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        '    out = json.dumps({"pid": os.getpid(), "tag": ' + JSON.stringify(tag) + "})",
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );
    // validateRepoRoot 需要可执行的 .venv/bin/python + pyproject.toml 含 anime-video-agent + pipeline/agent/cli.py
    writeFileSync(join(repo, "pipeline/agent/cli.py"), "");
    chmodSync(join(repo, ".venv/bin/python"), 0o755);
    return repo;
  }

  it("HostService.stop() 销毁常驻 query worker，零孤儿进程", async () => {
    const repo = makeValidRepo("stop-repo");
    const userData = join(root, `ud-stop-${Math.random().toString(16).slice(2, 6)}`);
    mkdirSync(userData, { recursive: true });
    const svc = new HostService(
      { userData, isPackaged: false, appPath: join(repo, "desktop"), devRepoRoot: repo },
      { timers: false },
    );
    svc.resolveRepoRoot();
    // 触发启动该仓库的 query worker
    const r = await runCore("STATUS", { ep: "/ep" }, { repoRoot: repo });
    expect(r.code).toBe(0);
    const pid = queryWorkerPid(repo)!;
    expect(pid).toBeGreaterThan(0);

    svc.stop();
    expect(queryWorkerPid(repo)).toBeNull();
    expect(await waitDead(pid)).toBe(true);
  });

  it("HostService.requestRepoRootChange() 切仓时销毁旧仓库 query worker", async () => {
    const repoA = makeValidRepo("repo-A");
    const repoB = makeValidRepo("repo-B");
    const userData = join(root, `ud-switch-${Math.random().toString(16).slice(2, 6)}`);
    mkdirSync(userData, { recursive: true });
    const svc = new HostService(
      { userData, isPackaged: false, appPath: join(repoA, "desktop"), devRepoRoot: repoA },
      {
        timers: false,
        chooseRepoRoot: async () => repoB,
        runCore: async () => ({
          code: 0,
          signal: null,
          stdoutTail: "",
          stderrTail: "",
          timedOut: false,
          stdoutFull: "",
          stdoutOverflow: false,
        }),
      },
    );
    svc.resolveRepoRoot();
    expect(svc.repoRoot).toBe(repoA);

    // 预热 repoA 的常驻 query worker
    const rA = await runCore("STATUS", { ep: "/epA" }, { repoRoot: repoA });
    expect(rA.code).toBe(0);
    const pidA = queryWorkerPid(repoA)!;
    expect(pidA).toBeGreaterThan(0);

    const switched = await svc.requestRepoRootChange();
    expect(switched.changed).toBe(true);
    expect(switched.repoRoot).toBe(repoB);
    expect(queryWorkerPid(repoA)).toBeNull();
    expect(await waitDead(pidA)).toBe(true);
    svc.stop();
  });
});
