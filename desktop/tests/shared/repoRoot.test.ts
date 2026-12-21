import { describe, expect, it } from "vitest";
import { pythonPathOf, repoRootProblem, type RepoRootProbe } from "../../src/shared/repoRoot";

const VALID_PYPROJECT = `[build-system]
requires = ["hatchling"]

[project]
name = "anime-video-agent"
version = "0.1.0"
description = "Anime video generation agent"
`;

const makeProbe = (overrides: Partial<RepoRootProbe> = {}): RepoRootProbe => ({
  readText: (p: string) => (p === "/valid/repo/pyproject.toml" ? VALID_PYPROJECT : null),
  isExecutable: (p: string) => p === "/valid/repo/.venv/bin/python",
  exists: (p: string) => p === "/valid/repo/pipeline/agent/cli.py",
  ...overrides,
});

describe("pythonPathOf", () => {
  it("拼接指定仓库根目录下的虚拟环境 Python 解释器路径", () => {
    expect(pythonPathOf("/Users/tester/anime-video-agent")).toBe(
      "/Users/tester/anime-video-agent/.venv/bin/python",
    );
    expect(pythonPathOf("/opt/repos/project")).toBe("/opt/repos/project/.venv/bin/python");
  });

  it("保留根目录斜杠与相对路径形式（纯字符串拼接无额外归一化）", () => {
    expect(pythonPathOf("/")).toBe("//.venv/bin/python");
    expect(pythonPathOf("/repo/")).toBe("/repo//.venv/bin/python");
    expect(pythonPathOf("relative-repo")).toBe("relative-repo/.venv/bin/python");
    expect(pythonPathOf("")).toBe("/.venv/bin/python");
  });
});

describe("repoRootProblem", () => {
  describe("非绝对路径校验", () => {
    it.each([
      ["空字符串", ""],
      ["相对路径", "relative/path"],
      ["当前目录前缀", "./repo"],
      ["父级目录前缀", "../repo"],
      ["普通名称", "anime-video-agent"],
    ])("拒绝%s：%s", (_label, path) => {
      const calls: string[] = [];
      const probe: RepoRootProbe = {
        readText: (p) => {
          calls.push(`readText:${p}`);
          return VALID_PYPROJECT;
        },
        isExecutable: (p) => {
          calls.push(`isExecutable:${p}`);
          return true;
        },
        exists: (p) => {
          calls.push(`exists:${p}`);
          return true;
        },
      };

      expect(repoRootProblem(path, probe)).toBe("请选择绝对路径目录");
      expect(calls).toEqual([]);
    });
  });

  describe("pyproject.toml 存在性与可读性校验", () => {
    it("pyproject.toml 不存在或不可读（readText 返回 null）时报错且短路", () => {
      const calls: string[] = [];
      const probe: RepoRootProbe = {
        readText: (p) => {
          calls.push(`readText:${p}`);
          return null;
        },
        isExecutable: (p) => {
          calls.push(`isExecutable:${p}`);
          return true;
        },
        exists: (p) => {
          calls.push(`exists:${p}`);
          return true;
        },
      };

      const result = repoRootProblem("/custom/root", probe);
      expect(result).toBe("所选目录不是 anime-video-agent 仓库（找不到 pyproject.toml）");
      expect(calls).toEqual(["readText:/custom/root/pyproject.toml"]);
    });
  });

  describe("pyproject.toml [project].name 校验", () => {
    // Spec 8 §3.6 纯函数形状探查：pyproject.toml 必须存在且包含标准 [project].name 标识。
    // 桌面宿主保持 TG-1 无多余外部 TOML 解析依赖，采用轻量级合规探查。
    it.each([
      ["空文件内容", ""],
      ["缺少 name 字段", "[project]\nversion = \"0.1.0\"\n"],
      ["其他项目名称", '[project]\nname = "other-video-agent"\nversion = "0.1.0"\n'],
      ["单引号语法", "[project]\nname = 'anime-video-agent'\n"],
      ["名称前缀不匹配", '[project]\nname = "prefix-anime-video-agent"\n'],
      ["名称后缀不匹配", '[project]\nname = "anime-video-agent-fork"\n'],
      ["下划线变体", '[project]\nname = "anime_video_agent"\n'],
      ["行首包含缩进", '[project]\n   name = "anime-video-agent"\n'],
      ["同一行包含行内注释", '[project]\nname = "anime-video-agent" # inline comment\n'],
      ["变量名前缀变形", '[project]\nproject_name = "anime-video-agent"\n'],
    ])("拒绝不匹配的 [project].name 配置（%s）", (_desc, content) => {
      const calls: string[] = [];
      const probe: RepoRootProbe = {
        readText: (p) => {
          calls.push(`readText:${p}`);
          return content;
        },
        isExecutable: (p) => {
          calls.push(`isExecutable:${p}`);
          return true;
        },
        exists: (p) => {
          calls.push(`exists:${p}`);
          return true;
        },
      };

      const result = repoRootProblem("/valid/repo", probe);
      expect(result).toBe("所选目录不是 anime-video-agent 仓库（pyproject.toml 名称不匹配）");
      expect(calls).toEqual(["readText:/valid/repo/pyproject.toml"]);
    });

    it.each([
      ["标准完整配置", VALID_PYPROJECT],
      [
        "紧凑无空格",
        `[build-system]
requires = ["hatchling"]

[project]
name="anime-video-agent"
version = "0.1.0"
`,
      ],
      [
        "等号两边多空格",
        `[build-system]
requires = ["hatchling"]

[project]
name    =    "anime-video-agent"
version = "0.1.0"
`,
      ],
      [
        "尾随空白",
        `[build-system]
requires = ["hatchling"]

[project]
name = "anime-video-agent"   
version = "0.1.0"
`,
      ],
      [
        "位于 [project] 表内多字段中间",
        `[build-system]
requires = ["hatchling"]

[project]
version = "0.1.0"
name = "anime-video-agent"
description = "Anime video generation agent"
`,
      ],
    ])("验证 [project].name 匹配时的合法 pyproject.toml 格式（%s）", (_desc, content) => {
      const probe = makeProbe({
        readText: () => content,
      });
      expect(repoRootProblem("/valid/repo", probe)).toBeNull();
    });
  });

  describe("虚拟环境 Python 可执行性校验", () => {
    it(".venv/bin/python 不可执行（isExecutable 返回 false）时报错且短路", () => {
      const calls: string[] = [];
      const probe: RepoRootProbe = {
        readText: (p) => {
          calls.push(`readText:${p}`);
          return VALID_PYPROJECT;
        },
        isExecutable: (p) => {
          calls.push(`isExecutable:${p}`);
          return false;
        },
        exists: (p) => {
          calls.push(`exists:${p}`);
          return true;
        },
      };

      const result = repoRootProblem("/valid/repo", probe);
      expect(result).toBe("缺少虚拟环境（.venv/bin/python 不可执行，请先在仓库目录运行 uv sync）");
      expect(calls).toEqual([
        "readText:/valid/repo/pyproject.toml",
        "isExecutable:/valid/repo/.venv/bin/python",
      ]);
    });
  });

  describe("CLI 启动入口文件存在性校验", () => {
    it("pipeline/agent/cli.py 不存在（exists 返回 false）时报错", () => {
      const calls: string[] = [];
      const probe: RepoRootProbe = {
        readText: (p) => {
          calls.push(`readText:${p}`);
          return VALID_PYPROJECT;
        },
        isExecutable: (p) => {
          calls.push(`isExecutable:${p}`);
          return true;
        },
        exists: (p) => {
          calls.push(`exists:${p}`);
          return false;
        },
      };

      const result = repoRootProblem("/valid/repo", probe);
      expect(result).toBe("仓库内容不完整（找不到 pipeline/agent/cli.py）");
      expect(calls).toEqual([
        "readText:/valid/repo/pyproject.toml",
        "isExecutable:/valid/repo/.venv/bin/python",
        "exists:/valid/repo/pipeline/agent/cli.py",
      ]);
    });
  });

  describe("完全合法仓库路径", () => {
    it("所有条件满足时返回 null 并依次完成全部探查", () => {
      const calls: string[] = [];
      const probe: RepoRootProbe = {
        readText: (p) => {
          calls.push(`readText:${p}`);
          return VALID_PYPROJECT;
        },
        isExecutable: (p) => {
          calls.push(`isExecutable:${p}`);
          return true;
        },
        exists: (p) => {
          calls.push(`exists:${p}`);
          return true;
        },
      };

      const result = repoRootProblem("/workspace/anime-video-agent", probe);
      expect(result).toBeNull();
      expect(calls).toEqual([
        "readText:/workspace/anime-video-agent/pyproject.toml",
        "isExecutable:/workspace/anime-video-agent/.venv/bin/python",
        "exists:/workspace/anime-video-agent/pipeline/agent/cli.py",
      ]);
    });
  });
});
