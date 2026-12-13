// TI-7：子进程环境变量白名单；spawn 形态（stdin ignore、argv 不经 shell）；spawn 日志有界；status stdout 完整读入（S22）。
import { mkdirSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import { KEYCHAIN_SERVICE, SPAWN_LOG_MAX, SPAWN_TIMEOUT_SHORT_MS, STATUS_STDOUT_MAX_BYTES } from "../../src/shared/constants";
import { __avaTestSetKeychainExec, buildArgv, childEnv, isLongRunning, keychainExecPath, recordSpawn, runArgv, runCore, sessionArgv, spawnLog, spawnTotal } from "../../src/host/spawner";
import { fetchStatus } from "../../src/host/status";
import { cleanup, PY, shellScript, tmp } from "../helpers";

const root = tmp("spawn");
afterAll(() => cleanup(root));

function fakeRepo(body: string): string {
  const repo = join(root, `r${Math.random().toString(16).slice(2, 8)}`);
  mkdirSync(join(repo, ".venv/bin"), { recursive: true });
  shellScript(join(repo, ".venv/bin/python"), body);
  return repo;
}

const WHITELIST = ["PATH", "HOME", "USER", "TMPDIR", "LANG", "PYTHONUTF8", "PYTHONUNBUFFERED"];

describe("TI-7 环境变量白名单", () => {
  it("子进程 os.environ 键集合 ⊆ 白名单；AVA_EVENTS_ROOT 与 FOO_API_KEY 看不到", async () => {
    process.env.AVA_EVENTS_ROOT = "/tmp/should-not-leak";
    process.env.FOO_API_KEY = "secret-should-not-leak";
    process.env.NODE_OPTIONS = "--inspect";
    try {
      // 真实解释器 + 假 pipeline/status.py：测的是 Python 子进程自己的 os.environ（cwd = repoRoot，-m 解析到假模块）
      const repo = join(root, "pyenv");
      mkdirSync(join(repo, ".venv/bin"), { recursive: true });
      symlinkSync(PY, join(repo, ".venv/bin/python"));
      mkdirSync(join(repo, "pipeline"));
      writeFileSync(join(repo, "pipeline/__init__.py"), "");
      writeFileSync(join(repo, "pipeline/status.py"), "import os\nfor k in sorted(os.environ): print(f'{k}={os.environ[k]}')\n");
      const r = await runCore("STATUS", { ep: "/x" }, { repoRoot: repo });
      expect(r.code).toBe(0);
      const keys = r.stdoutTail.split("\n").filter(Boolean).map((l) => l.slice(0, l.indexOf("=")));
      // macOS 的 CoreFoundation 会给每个进程补 __CF_USER_TEXT_ENCODING，不是继承来的
      const unexpected = keys.filter((k) => !WHITELIST.includes(k) && k !== "__CF_USER_TEXT_ENCODING");
      expect(unexpected).toEqual([]);
      expect(r.stdoutTail).not.toContain("should-not-leak");
      expect(keys).toContain("PATH");
      expect(r.stdoutTail).toContain("PATH=/usr/bin:/bin:/usr/sbin:/sbin\n");
    } finally {
      delete process.env.AVA_EVENTS_ROOT;
      delete process.env.FOO_API_KEY;
      delete process.env.NODE_OPTIONS;
    }
  });
  it("childEnv 纯函数：LANG 缺省补 en_US.UTF-8", () => {
    expect(childEnv({ HOME: "/h", FOO_TOKEN: "x" })).toEqual({
      PATH: "/usr/bin:/bin:/usr/sbin:/sbin", LANG: "en_US.UTF-8", PYTHONUTF8: "1", PYTHONUNBUFFERED: "1", HOME: "/h",
    });
  });
});

describe("spawn 形态", () => {
  it("stdin 恒为 ignore：读 stdin 的子进程立即 EOF", async () => {
    const repo = fakeRepo('read line; echo "got=[$line] rc=$?"');
    const t0 = Date.now();
    const r = await runCore("STATUS", { ep: "/x" }, { repoRoot: repo });
    const ms = Date.now() - t0;
    // 要区分的是「立即 EOF」与「挂到 10 s 超时」（MUT-10）；阈值取超时的一半，不卡机器负载
    expect(r.timedOut, `耗时 ${ms} ms`).toBe(false);
    expect(ms, `耗时 ${ms} ms`).toBeLessThan(5000);
    expect(r.stdoutTail).toBe("got=[] rc=1\n");
  });
  it("argv 不经 shell：期路径里的 shell 元字符原样到达", async () => {
    const repo = fakeRepo('printf "%s|" "$@"');
    const r = await runCore("STATUS", { ep: "/a b/$(touch pwned);x" }, { repoRoot: repo });
    expect(r.stdoutTail).toBe("-m|pipeline.status|/a b/$(touch pwned);x|--json|");
  });
});

describe("S22 🔵5 spawn 日志有界", () => {
  it("超过 SPAWN_LOG_MAX 后只保留最近的条目；累计次数仍单调", () => {
    const total0 = spawnTotal();
    for (let i = 0; i < SPAWN_LOG_MAX + 5; i++) recordSpawn({ template: "GIT_HEAD", argv: [`#${i}`], at: i });
    expect(spawnLog).toHaveLength(SPAWN_LOG_MAX);
    expect(spawnLog[0].argv).toEqual(["#5"]);
    expect(spawnLog[SPAWN_LOG_MAX - 1].argv).toEqual([`#${SPAWN_LOG_MAX + 4}`]);
    expect(spawnTotal()).toBe(total0 + SPAWN_LOG_MAX + 5);
  });
});

describe("S22 🔵6 status --json 的 stdout 完整读入（上限 STATUS_STDOUT_MAX_BYTES，超出按错误）", () => {
  /** 恰为 bytes 字节的合法 status JSON；advisories 里用中文填充 */
  function statusJson(bytes: number): string {
    const base = { episode_dir: "/x", episode_name: "x", current_step: "05 审时间码", is_blocked: false, block_reason: null, completed_steps: [], next_action: "", next_command: null, docs_ref: "", advisories: [""] };
    const empty = Buffer.byteLength(JSON.stringify(base));
    const pad = bytes - empty;
    base.advisories = ["审".repeat(Math.floor(pad / 3)) + "a".repeat(pad % 3)];
    const text = JSON.stringify(base);
    expect(Buffer.byteLength(text)).toBe(bytes);
    return text;
  }
  /** 假解释器：分两块写出文件，切分点落在一个中文字符（3 字节）中间 */
  function repoPrinting(text: string): string {
    const f = join(root, `out${Math.random().toString(16).slice(2, 8)}.json`);
    writeFileSync(f, text);
    const cut = Buffer.from(text).indexOf(Buffer.from("审")) + 1000 * 3 + 1;
    return fakeRepo(`head -c ${cut} '${f}'; sleep 0.1; tail -c +${cut + 1} '${f}'`);
  }

  it("20 KiB（远超旧的 8 KiB 尾部）分两块到达、切点在多字节字符中间 → 完整解析", async () => {
    const text = statusJson(20 * 1024);
    const r = await fetchStatus(repoPrinting(text), "/x");
    expect(r.ok).toBe(true);
    if (r.ok) expect(r.value.advisories[0]).toBe(JSON.parse(text).advisories[0]);
  });
  it("恰为上限 → 正常；上限 + 1 字节 → E_CORE（超过上限）", async () => {
    const atCap = await fetchStatus(repoPrinting(statusJson(STATUS_STDOUT_MAX_BYTES)), "/x");
    expect(atCap.ok).toBe(true);
    const over = await fetchStatus(repoPrinting(statusJson(STATUS_STDOUT_MAX_BYTES + 1)), "/x");
    expect(over).toEqual({ ok: false, code: "E_CORE", message: `期状态输出超过 ${STATUS_STDOUT_MAX_BYTES} 字节上限` });
  });
});

describe("Spec 10 S8-R2 / Spec 12 S8-R19：NEW_EPISODE 与 09 定稿的 argv 形状", () => {
  it("NEW_EPISODE：期名单个 argv 元素，不经 shell", () => {
    const pyPath = join("/repo", ".venv/bin/python");
    expect(buildArgv("NEW_EPISODE", { name: "2026-09-26-建期测试" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "new", "2026-09-26-建期测试", "--from-idea",
    ]);
    // 名字里的空格 / 怪字符都是一个 argv 元素（无 shell，逐字节到达 core）；Spec 18 §3.3：恒带 --from-idea
    expect(buildArgv("NEW_EPISODE", { name: "a b;$(x)" }, "/repo").argv.slice(-2)).toEqual(["a b;$(x)", "--from-idea"]);
  });

  it("D81 PR-2b：NEW_PROJECT / NEW_VOLUME 名字单个 argv 元素；PROJECT_META 等号形式、完整读入 stdout", () => {
    const pyPath = join("/repo", ".venv/bin/python");
    expect(buildArgv("NEW_PROJECT", { name: "supercell 编年史;$(x)" }, "/repo").argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "new-project", "supercell 编年史;$(x)"]);
    expect(buildArgv("NEW_VOLUME", { project: "P", name: "01 a b" }, "/repo").argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "new", "--project", "P", "01 a b"]);
    const meta = buildArgv("PROJECT_META", { proj: "/eps/-P x" }, "/repo");
    expect(meta.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/project-meta", "--dir=/eps/-P x"]);
    expect(meta.stdoutMax).toBeGreaterThan(0);
  });

  it("APPROVE 09 变体：四个额外元素 --cover <路径> --title <标题>；其余停机点只有五元素形态", () => {
    const pyPath = join("/repo", ".venv/bin/python");
    expect(buildArgv("APPROVE", { ep: "/ep", stop: "09", approvalId: "appr_1", cover: "07-cover/a.png", title: "标题 带空格" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "/ep", "/approve", "09", "--id", "appr_1", "--cover", "07-cover/a.png", "--title", "标题 带空格",
    ]);
    expect(buildArgv("APPROVE", { ep: "/ep", stop: "05", approvalId: "appr_2" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "/ep", "/approve", "05", "--id", "appr_2",
    ]);
  });
});

describe("Spec 15 §2.7 PROBE_WEB_KEY_ENVS", () => {
  it("argv 逐位钉住：只调 core 的 web_key_env_names、每行一个名字；短超时；不开 PATH 口子", () => {
    const { argv, timeoutMs, homebrewPath } = buildArgv("PROBE_WEB_KEY_ENVS", {}, "/repo");
    expect(argv).toEqual([
      join("/repo", ".venv/bin/python"),
      "-c",
      "import sys; from pipeline.agent.web import web_key_env_names; sys.stdout.write(''.join(n + '\\n' for n in web_key_env_names()))",
    ]);
    expect(timeoutMs).toBe(SPAWN_TIMEOUT_SHORT_MS);
    expect(homebrewPath).toBeUndefined();
  });
});

describe("M7 F-3 钥匙串读取的 argv 形状与真实退出码", () => {
  it("KEYCHAIN_READ 的 argv 逐位钉住（-s <服务> -a <变量名> -w）", () => {
    const { argv, timeoutMs } = buildArgv("KEYCHAIN_READ", { envName: "MY_API_KEY" }, "/repo");
    expect(argv).toEqual([keychainExecPath(), "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", "MY_API_KEY", "-w"]);
    expect(timeoutMs).toBeGreaterThan(0);
  });

  it.skipIf(process.platform !== "darwin")(
    "真实 /usr/bin/security 按 buildArgv 的 argv 查不存在的账户 → 退 44（不碰真实条目、无交互）",
    async () => {
      __avaTestSetKeychainExec("/usr/bin/security"); // 默认值即此，显式写死以免夹具残留
      const { argv, timeoutMs } = buildArgv("KEYCHAIN_READ", { envName: "M7_NO_SUCH_ACCOUNT" }, "/repo");
      const r = await runArgv(argv, timeoutMs, root, childEnv(process.env));
      expect(r.code).toBe(44); // security 的「item could not be found」
      expect(keychainExecPath()).toBe("/usr/bin/security");
    },
  );
});

describe("Spec 11 §3.4 / Spec 12 §3.5：停机点模板的 argv 形状、超时与 PATH 开口", () => {
  const pyPath = join("/repo", ".venv/bin/python");
  const NS = "1790171112636927676";

  it("SAVE_SCRIPT：等号形式携带期望指纹 + stdin pipe", () => {
    const b = buildArgv("SAVE_SCRIPT", { ep: "/ep", size: "12", mtimeNs: NS }, "/repo");
    expect(b.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/save-script", "--expect-size=12", `--expect-mtime-ns=${NS}`]);
    expect(b.stdinPipe).toBe(true);
    expect(b.timeoutMs).toBe(30000);
    expect(b.homebrewPath).toBeUndefined();
  });

  it("SEAL_SCRIPT / RUN_TTS_APPLY_PATCH 显式开口 /opt/homebrew/bin；后者无超时（S8-R17）", () => {
    const seal = buildArgv("SEAL_SCRIPT", { ep: "/ep" }, "/repo");
    expect(seal.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/seal-script"]);
    expect(seal.homebrewPath).toBe(true);
    const done = buildArgv("RUN_TTS_APPLY_PATCH", { ep: "/ep" }, "/repo");
    expect(done.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/run", "tts", "--apply-patch"]);
    expect(done.timeoutMs).toBeNull();
    expect(done.homebrewPath).toBe(true);
    expect(childEnv(process.env, true).PATH).toBe("/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/opt/ffmpeg-full/bin:/opt/homebrew/bin");
    expect(childEnv(process.env).PATH).toBe("/usr/bin:/bin:/usr/sbin:/sbin");
  });

  it("VOICE_* 与 RECORD_TIME、CHECK_SCRIPT 的 argv 形状", () => {
    expect(buildArgv("VOICE_INFO", { ep: "/ep" }, "/repo").argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/voice-info"]);
    expect(buildArgv("VOICE_PARSE", { ep: "/ep" }, "/repo").stdinPipe).toBe(true);
    expect(buildArgv("VOICE_ADD", { ep: "/ep" }, "/repo").stdinPipe).toBe(true);
    expect(buildArgv("VOICE_REVERT", { ep: "/ep", label: "2" }, "/repo").argv.at(-1)).toBe("2");
    expect(buildArgv("VOICE_RETRACT", { ep: "/ep", id: "7" }, "/repo").argv.at(-1)).toBe("7");
    expect(buildArgv("RECORD_TIME", { ep: "/ep", stop: "02.5", entered: "1000.000", left: "1060.000" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "/ep", "/record-time", "02.5", "--entered=1000.000", "--left=1060.000",
    ]);
    const chk = buildArgv("CHECK_SCRIPT", { scriptAbs: "/ep/02-script.md" }, "/repo");
    expect(chk.argv).toEqual([pyPath, "-m", "pipeline.check_script", "/ep/02-script.md"]);
    expect(chk.homebrewPath).toBe(true);
  });

  it("D50-A S6：VOICE_CHECK / VOICE_GLOBAL / RUN_TTS 的 argv 形状；用户输入一律 --flag=value 单元素", () => {
    expect(buildArgv("VOICE_CHECK", { word: "-x", pinyin: "jie3 di4" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.corrections", "check", "--word=-x", "--pinyin=jie3 di4",
    ]);
    expect(buildArgv("VOICE_GLOBAL", { ep: "/ep", word: "绚都", homophone: "炫嘟", expect: "xuan4du1", supersede: true }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.corrections", "global", "/ep", "--word=绚都", "--homophone=炫嘟", "--expect=xuan4du1", "--supersede",
    ]);
    expect(buildArgv("VOICE_GLOBAL", { ep: "/ep", word: "绚都", pinyin: "xuan4du1", supersede: false }, "/repo").argv.at(-1)).toBe("--pinyin=xuan4du1");
    const tts = buildArgv("RUN_TTS", { ep: "/ep" }, "/repo");
    expect(tts.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/run", "tts"]);
    expect(tts.timeoutMs).toBeNull();
    expect(isLongRunning("RUN_TTS")).toBe(true);
  });

  it("英文改写：--latin=value 单元素，带空格的写法不被拆开", () => {
    expect(buildArgv("VOICE_GLOBAL", { ep: "/ep", word: "ETERNAL WIND", latin: "Eternal Wind", supersede: false }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.corrections", "global", "/ep", "--word=ETERNAL WIND", "--latin=Eternal Wind",
    ]);
    expect(buildArgv("VOICE_CHECK", { word: "ETERNAL WIND", latin: "-wind" }, "/repo").argv.at(-1)).toBe("--latin=-wind");
  });

  it("D50-A S7：TTS_REVIEW 只收三维 1–5，单个 --review= 元素；格式不对不 spawn", () => {
    expect(buildArgv("TTS_REVIEW", { ep: "/ep", review: "voice=4,prosody=3,misread=5" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.tts", "/ep", "--review=voice=4,prosody=3,misread=5",
    ]);
    for (const bad of ["voice=6,prosody=3,misread=5", "voice=4,prosody=3", "voice=4,prosody=3,misread=5,rhythm=2", "voice=4,prosody=3,misread=5 --force-all"]) {
      expect(() => buildArgv("TTS_REVIEW", { ep: "/ep", review: bad }, "/repo")).toThrow(/打点格式不对/);
    }
  });

  it("IMPORT_COVER：--name 为单个 argv 元素、stdin pipe（S8-R18）", () => {
    const b = buildArgv("IMPORT_COVER", { ep: "/ep", name: "我的图 名.png" }, "/repo");
    expect(b.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/import-cover", "--name=我的图 名.png"]);
    expect(b.stdinPipe).toBe(true);
  });

  it("runArgv 的 stdin pipe：逐字节到达、写完即 end()（stdoutFull 完整读入大载荷）", async () => {
    const r = await runArgv(["/bin/cat"], 30_000, root, childEnv(process.env), undefined, "hello 雪乃\n");
    expect(r.stdoutTail).toBe("hello 雪乃\n");
    const big = "x".repeat(300_000);
    const full = await runArgv(["/bin/cat"], 30_000, root, childEnv(process.env), 1 << 20, big);
    expect(full.stdoutFull).toBe(big);
  });

  it("无 stdin 数据时仍为 ignore（既有闭集不变）", async () => {
    const r = await runArgv(["/bin/sh", "-c", "read -r x; echo got=[$x]"], 30_000, root, childEnv(process.env));
    expect(r.stdoutTail).toBe("got=[]\n");
  });
});

describe("D45 会话管理模板的 argv 形状", () => {
  const pyPath = "/repo/.venv/bin/python";
  it("LIST_SESSIONS 完整读入 stdout；DELETE_SESSION 等号形式带会话号", () => {
    const list = buildArgv("LIST_SESSIONS", { ep: "/ep" }, "/repo");
    expect(list.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/list-sessions"]);
    expect(list.stdoutMax).toBeGreaterThan(0);
    // D57：选题会话的只读列表，不带期目录
    const idea = buildArgv("LIST_IDEA_SESSIONS", {}, "/repo");
    expect(idea.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "idea", "/list-sessions"]);
    expect(idea.stdoutMax).toBe(list.stdoutMax);
    // D58：删除一段选题对话；建期只带指定段
    expect(buildArgv("DELETE_IDEA_SESSION", { sid: "aaaaaaaaaaaaaaa1" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "idea", "/delete-session", "--sid=aaaaaaaaaaaaaaa1",
    ]);
    expect(buildArgv("NEW_EPISODE", { name: "期", ideaSid: "aaaaaaaaaaaaaaa1" }, "/repo").argv.slice(-1)).toEqual(["--from-idea=aaaaaaaaaaaaaaa1"]);
    expect(buildArgv("NEW_EPISODE", { name: "期" }, "/repo").argv.slice(-1)).toEqual(["--from-idea"]);
    expect(() => buildArgv("NEW_EPISODE", { name: "期", ideaSid: "../x" }, "/repo")).toThrow();
    expect(buildArgv("DELETE_SESSION", { ep: "/ep", sid: "aaaaaaaaaaaaaaa1" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "/ep", "/delete-session", "--sid=aaaaaaaaaaaaaaa1",
    ]);
  });
  it("D66 回收站模板：LIST_TRASH 完整读入 stdout（沿用 SESSIONS_STDOUT_MAX_BYTES）；PURGE_TRASH 等号形式带文件名", () => {
    const list = buildArgv("LIST_TRASH", { ep: "/ep" }, "/repo");
    expect(list.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "/ep", "/list-trash"]);
    // 红队发现 3：无 stdoutMax 只有 8 KB 尾部，清单超长时 JSON.parse 炸 E_CORE——必须存在且沿用先例
    expect(list.stdoutMax).toBeGreaterThan(0);
    expect(list.stdoutMax).toBe(buildArgv("LIST_SESSIONS", { ep: "/ep" }, "/repo").stdoutMax);
    expect(buildArgv("LIST_IDEA_TRASH", {}, "/repo").argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "idea", "/list-trash"]);
    expect(buildArgv("LIST_IDEA_TRASH", {}, "/repo").stdoutMax).toBe(list.stdoutMax);
    expect(buildArgv("PURGE_TRASH", { ep: "/ep", file: "aaaaaaaaaaaaaaa1.jsonl" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "/ep", "/purge-trash", "--file=aaaaaaaaaaaaaaa1.jsonl",
    ]);
    expect(buildArgv("PURGE_IDEA_TRASH", { file: "aaaaaaaaaaaaaaa1-20261010T010203000000.jsonl" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "idea", "/purge-trash", "--file=aaaaaaaaaaaaaaa1-20261010T010203000000.jsonl",
    ]);
  });
  it("D80 改名模板：等号形式带会话号与标题（标题是单个 argv 元素，去首尾空白）；idea 两叉不带期目录", () => {
    expect(buildArgv("RENAME_SESSION", { ep: "/ep", sid: "aaaaaaaaaaaaaaa1", title: " 修稿 那次 " }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "/ep", "/rename-session", "--sid=aaaaaaaaaaaaaaa1", "--title=修稿 那次",
    ]);
    expect(buildArgv("RENAME_IDEA_SESSION", { sid: "aaaaaaaaaaaaaaa1", title: "--force" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "idea", "/rename-session", "--sid=aaaaaaaaaaaaaaa1", "--title=--force",
    ]);
  });
  it.each(["", "   ", "两行\n标题", "带\u0007控制符", "长".repeat(21)])("D80 不合格标题 %j 抛错、不生成 argv", (title) => {
    expect(() => buildArgv("RENAME_SESSION", { ep: "/ep", sid: "aaaaaaaaaaaaaaa1", title }, "/repo")).toThrow();
    expect(() => buildArgv("RENAME_IDEA_SESSION", { sid: "aaaaaaaaaaaaaaa1", title }, "/repo")).toThrow();
  });
  it("D80 标题按码点计字：20 个表情（40 个 UTF-16 码元）照样合格", () => {
    expect(() => buildArgv("RENAME_SESSION", { ep: "/ep", sid: "aaaaaaaaaaaaaaa1", title: "😀".repeat(20) }, "/repo")).not.toThrow();
  });
  it.each(["../x.jsonl", "/etc/passwd", "a/b.jsonl", "..", "x.txt", ""])("非法回收站文件名 %j 抛错、不生成 argv", (file) => {
    expect(() => buildArgv("PURGE_TRASH", { ep: "/ep", file }, "/repo")).toThrow();
    expect(() => buildArgv("PURGE_IDEA_TRASH", { file }, "/repo")).toThrow();
  });
  it("D58 SESSION_IDEA：带 sid → --idea --continue <sid>；fresh → --idea --fresh；都不带 → --idea（原形态）", () => {
    expect(sessionArgv("SESSION_IDEA", undefined, "/repo")).toEqual([pyPath, "-m", "pipeline.agent.protocol", "--idea"]);
    expect(sessionArgv("SESSION_IDEA", undefined, "/repo", "bbbbbbbbbbbbbbb2")).toEqual([pyPath, "-m", "pipeline.agent.protocol", "--idea", "--continue", "bbbbbbbbbbbbbbb2"]);
    expect(sessionArgv("SESSION_IDEA", undefined, "/repo", undefined, true)).toEqual([pyPath, "-m", "pipeline.agent.protocol", "--idea", "--fresh"]);
    expect(() => sessionArgv("SESSION_IDEA", undefined, "/repo", "x")).toThrow();
  });
  it("D81 SESSION_PROJECT：--project <企划>；继续时带 --continue [sid]；非法 sid 抛错", () => {
    expect(sessionArgv("SESSION_PROJECT", "/eps/P", "/repo")).toEqual([pyPath, "-m", "pipeline.agent.protocol", "--project", "/eps/P"]);
    expect(sessionArgv("SESSION_PROJECT", "/eps/P", "/repo", undefined, false, true)).toEqual([pyPath, "-m", "pipeline.agent.protocol", "--project", "/eps/P", "--continue"]);
    expect(sessionArgv("SESSION_PROJECT", "/eps/P", "/repo", "bbbbbbbbbbbbbbb2", false, true)).toEqual([pyPath, "-m", "pipeline.agent.protocol", "--project", "/eps/P", "--continue", "bbbbbbbbbbbbbbb2"]);
    expect(() => sessionArgv("SESSION_PROJECT", "/eps/P", "/repo", "x", false, true)).toThrow();
  });
  it("SESSION_CONTINUE 带 sid → --continue <sid>；不带 → 恢复最近会话（原形态不变）", () => {
    expect(sessionArgv("SESSION_CONTINUE", "/ep", "/repo", "bbbbbbbbbbbbbbb2")).toEqual([pyPath, "-m", "pipeline.agent.protocol", "/ep", "--continue", "bbbbbbbbbbbbbbb2"]);
    expect(sessionArgv("SESSION_CONTINUE", "/ep", "/repo")).toEqual([pyPath, "-m", "pipeline.agent.protocol", "/ep", "--continue"]);
  });
  it.each(["", "AAAAAAAAAAAAAAA1", "aaaa", "aaaaaaaaaaaaaaa1 ", "--force", "../aaaaaaaaaaaa"])("非法会话号 %j 抛错、不生成 argv", (sid) => {
    expect(() => buildArgv("DELETE_SESSION", { ep: "/ep", sid }, "/repo")).toThrow();
    expect(() => sessionArgv("SESSION_CONTINUE", "/ep", "/repo", sid)).toThrow();
  });
  it("D170 AUTH_* 模板：密钥经 stdin 传入而不进 argv，非法 provider ID 抛错", () => {
    expect(buildArgv("AUTH_STATUS", {}, "/repo").argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "--auth-status"]);
    expect(buildArgv("AUTH_START", { provider: "openai-codex", mode: "oauth_pkce" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "--auth-start", "openai-codex", "oauth_pkce",
    ]);
    const gheStart = buildArgv("AUTH_START", { provider: "github-copilot", mode: "oauth_device", payload: '{"extra_config":{"enterprise_domain":"ghe.example.com"}}' }, "/repo");
    expect(gheStart.argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "--auth-start", "github-copilot", "oauth_device", "--stdin",
    ]);
    expect(gheStart.stdinPipe).toBe(true);
    const comp = buildArgv("AUTH_COMPLETE", { provider: "deepseek" }, "/repo");
    expect(comp.argv).toEqual([pyPath, "-m", "pipeline.agent.cli", "--auth-complete", "deepseek", "--stdin"]);
    expect(comp.stdinPipe).toBe(true);
    expect(buildArgv("AUTH_LOGOUT", { provider: "deepseek" }, "/repo").argv).toEqual([
      pyPath, "-m", "pipeline.agent.cli", "--auth-logout", "deepseek",
    ]);
    for (const bad of ["", "OpenAI", "../x", "a b", "bad;cmd"]) {
      expect(() => buildArgv("AUTH_START", { provider: bad }, "/repo")).toThrow();
      expect(() => buildArgv("AUTH_COMPLETE", { provider: bad }, "/repo")).toThrow();
      expect(() => buildArgv("AUTH_LOGOUT", { provider: bad }, "/repo")).toThrow();
    }
    for (const badMode of ["--stdin", "oauth", "api_key;id", "../evil"]) {
      expect(() => buildArgv("AUTH_START", { provider: "deepseek", mode: badMode }, "/repo")).toThrow();
    }
  });
});
