// Perf v2 P3：桌面端常驻只读 Python Query Worker 单测（并发乱序按 id 匹配、崩溃回退冷启、单请求超时不二次派发、disposed 不起孤儿、lane 隔离、env 隔离、切仓/关闭销毁）。
import { chmodSync, existsSync, mkdirSync, symlinkSync, writeFileSync } from "node:fs";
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
  queryWorkerLane,
  queryWorkerPid,
  runCore,
  spawnLog,
} from "../../src/host/spawner";
import { cleanup, PY, shellScript, tmp } from "../helpers";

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

  it("P1-1：查询在途时 disposeQueryWorker 绝不回退冷启起孤儿进程", async () => {
    const marker = join(root, `dispose-fallback-${Math.random().toString(16).slice(2, 8)}.txt`);
    const repo = makeWorkerRepo(
      "dispose-no-fallback",
      [
        "import sys, time",
        "for _ in sys.stdin:",
        "    time.sleep(30)",
      ].join("\n") + "\n",
      [
        "from pathlib import Path",
        `Path(${JSON.stringify(marker)}).write_text("SHOULD_NOT_RUN")`,
        'print("cold-ran")',
      ].join("\n") + "\n",
    );

    const inflight = runCore("STATUS", { ep: "/inflight" }, { repoRoot: repo });
    const pid = queryWorkerPid(repo)!;
    expect(pid).toBeGreaterThan(0);

    disposeQueryWorker(repo);
    const res = await inflight;
    expect(res.timedOut).toBe(false);
    expect(res.code).toBeNull();
    expect(res.signal).toBe("SIGTERM");
    expect(existsSync(marker)).toBe(false);
    expect(queryWorkerPid(repo)).toBeNull();
    expect(await waitDead(pid)).toBe(true);
  });

  it("P1-1：单请求真实超时走 runCore 直接回报 timedOut=true，冷启回退脚本零次执行且不双倍超时", async () => {
    const marker = join(root, `timeout-fallback-${Math.random().toString(16).slice(2, 8)}.txt`);
    const repo = makeWorkerRepo(
      "timeout-no-double-dispatch",
      [
        "import sys, time",
        "for _ in sys.stdin:",
        "    time.sleep(30)",
      ].join("\n") + "\n",
      [
        "from pathlib import Path",
        `Path(${JSON.stringify(marker)}).write_text("DOUBLE_DISPATCH")`,
        'print("cold-ran")',
      ].join("\n") + "\n",
    );

    const t0 = Date.now();
    const res = await runCore("STATUS", { ep: "/slow" }, { repoRoot: repo });
    const elapsed = Date.now() - t0;

    expect(res.timedOut).toBe(true);
    expect(res.code).toBeNull();
    expect(existsSync(marker)).toBe(false);
    // 单倍 SPAWN_TIMEOUT_SHORT_MS (10s)，绝不退回再等一轮（20s）
    expect(elapsed).toBeGreaterThanOrEqual(9_500);
    expect(elapsed).toBeLessThan(14_000);
    expect(queryWorkerPid(repo)).toBeNull();
  }, 18_000);

  it("P1-2：PROBE_MODEL_LIST 走独立 network lane，阻塞 1.2s 不拖慢 local lane 的 STATUS 也不连坐杀进程", async () => {
    expect(queryWorkerLane("PROBE_MODEL_LIST")).toBe("network");
    expect(queryWorkerLane("STATUS")).toBe("local");
    expect(queryWorkerLane("VOICE_INFO")).toBe("local");

    const repo = makeWorkerRepo(
      "lane-isolation",
      [
        "import json, os, sys, time",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        '    if req["op"] == "PROBE_MODEL_LIST":',
        "        time.sleep(1.2)",
        '        out = json.dumps({"items": ["m-net"], "pid": os.getpid()})',
        "    else:",
        '        out = json.dumps({"ep": req["args"]["ep"], "pid": os.getpid()})',
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );

    const netPromise = runCore("PROBE_MODEL_LIST", {}, { repoRoot: repo });
    // 等 network worker 起稳并进入 1.2s 阻塞
    await new Promise<void>((r) => setTimeout(r, 100));
    const netPid = queryWorkerPid(repo, "network");
    expect(netPid).not.toBeNull();

    const t0 = Date.now();
    const localRes = await runCore("STATUS", { ep: "/fast-local" }, { repoRoot: repo });
    const localMs = Date.now() - t0;
    const localPid = queryWorkerPid(repo, "local");

    expect(localRes.code).toBe(0);
    expect(JSON.parse(localRes.stdoutFull!).ep).toBe("/fast-local");
    expect(localMs).toBeLessThan(800);
    expect(localPid).not.toBeNull();
    expect(localPid).not.toBe(netPid);
    // network worker 未被连坐杀掉，1.2s 后正常完成
    const netRes = await netPromise;
    expect(netRes.code).toBe(0);
    expect(JSON.parse(netRes.stdoutFull!).items).toEqual(["m-net"]);
    expect(queryWorkerPid(repo, "network")).toBe(netPid);

    disposeQueryWorker(repo);
    expect(queryWorkerPid(repo, "local")).toBeNull();
    expect(queryWorkerPid(repo, "network")).toBeNull();
    expect(await waitDead(localPid!)).toBe(true);
    expect(await waitDead(netPid!)).toBe(true);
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

  it("P0-3：设置 __avaTestSetKeychainExec 后，KEYCHAIN_READ 走桩不启 worker，而 STATUS/AUTH_STATUS 仍正常命中常驻 worker", async () => {
    const repo = makeWorkerRepo(
      "keychain-hook-coexist",
      [
        "import json, os, sys",
        "for line in sys.stdin:",
        "    req = json.loads(line)",
        '    out = json.dumps({"source": "worker", "op": req["op"], "pid": os.getpid()})',
        '    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "stdout": out, "stderr": "", "returncode": 0, "stdoutOverflow": False}) + "\\n")',
        "    sys.stdout.flush()",
      ].join("\n") + "\n",
    );
    const fakeSec = join(root, `sec-${Math.random().toString(16).slice(2, 6)}`);
    shellScript(fakeSec, 'printf "stub-secret"');
    const origExec = keychainExecPath();
    try {
      __avaTestSetKeychainExec(fakeSec);
      const rKey = await runCore("KEYCHAIN_READ", { envName: "AVA_TEST_KEY" }, { repoRoot: repo });
      expect(rKey.code).toBe(0);
      expect(rKey.stdoutTail).toBe("stub-secret");
      expect(queryWorkerPid(repo)).toBeNull();

      const rStatus = await runCore("STATUS", { ep: "/ep" }, { repoRoot: repo });
      expect(rStatus.code).toBe(0);
      expect(JSON.parse(rStatus.stdoutFull!).source).toBe("worker");
      const pid = queryWorkerPid(repo);
      expect(pid).not.toBeNull();

      const rAuth = await runCore("AUTH_STATUS", {}, { repoRoot: repo });
      expect(rAuth.code).toBe(0);
      expect(JSON.parse(rAuth.stdoutFull!).source).toBe("worker");
      expect(JSON.parse(rAuth.stdoutFull!).pid).toBe(pid);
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
