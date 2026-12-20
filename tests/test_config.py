"""`paths.conf`：把写死的常量搬进配置文件的那套机制。

这个函数的设计有一条硬规矩，写在它的 docstring 里：
**每个调用点都必须给出 default，而且 default 要等于原来写死的那个值。**

理由是配置文件是用来「调」的，不是用来「让程序能跑」的。把默认值搬进 json
会让「文件缺失」变成一种新的失败模式——而这个仓库已经有太多静默失败了。
所以这里测的重点全在**降级路径**：文件没有、键没有、层级中途撞上非字典，
三种情况都必须原样返回 default，不许抛异常、不许返回 None。

唯一允许炸的是 json 语法错误：那说明人改坏了配置，静默用默认值反而会让他
以为改生效了。
"""

import json
from pathlib import Path

import pytest

from pipeline import paths


@pytest.fixture
def conf_dir(tmp_path, monkeypatch):
    """把配置目录指到 tmp，并清掉进程级缓存。

    `_CONF` 是模块全局的一次性缓存，不清的话第二个用例读到的还是第一个的内容。
    """
    monkeypatch.setattr(paths, "CONFIG", tmp_path)
    monkeypatch.setattr(paths, "_CONF", None)

    def write(obj):
        (tmp_path / "project.json").write_text(
            obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        paths._CONF = None
    return write


class TestLookup:
    def test_点分取嵌套值(self, conf_dir):
        conf_dir({"video": {"crf": "20"}})
        assert paths.conf("video.crf", "18") == "20"

    def test_取顶层值(self, conf_dir):
        conf_dir({"anime": {"default": "春物"}})
        assert paths.conf("anime.default") == "春物"

    def test_零和空串是合法值不会被当成缺失(self, conf_dir):
        # 曾经想过用 `or default` 写这个函数，那样 0 / "" / [] 会被默认值悄悄顶掉。
        conf_dir({"audio": {"lufs": 0}, "x": {"y": ""}})
        assert paths.conf("audio.lufs", -16) == 0
        assert paths.conf("x.y", "fallback") == ""


class TestFallback:
    def test_配置文件不存在就用_default(self, conf_dir, tmp_path):
        # 别人 clone 下来还没建配置，行为必须与从前完全一致
        paths._CONF = None
        assert not (tmp_path / "project.json").exists()
        assert paths.conf("video.crf", "18") == "18"

    def test_键不存在就用_default(self, conf_dir):
        conf_dir({"video": {"crf": "20"}})
        assert paths.conf("video.preset", "medium") == "medium"

    def test_中途撞上非字典也用_default(self, conf_dir):
        # `video` 被写成字符串，再往下取 `.crf` 不能炸
        conf_dir({"video": "1080p"})
        assert paths.conf("video.crf", "18") == "18"

    def test_不给_default_时返回_None(self, conf_dir):
        conf_dir({})
        assert paths.conf("anime.default") is None


class TestBrokenJson:
    def test_语法错误要当场报错而不是退到默认值(self, conf_dir):
        # 这是唯一该炸的情况。人明明改了配置却静默用默认值跑，
        # 他会以为改生效了——比直接失败糟得多。
        conf_dir("{ 这不是 json")
        with pytest.raises(SystemExit):
            paths.conf("video.crf", "18")


class TestCache:
    def test_只读一次盘(self, conf_dir, tmp_path):
        conf_dir({"video": {"crf": "20"}})
        assert paths.conf("video.crf", "18") == "20"
        (tmp_path / "project.json").write_text('{"video":{"crf":"30"}}', encoding="utf-8")
        # 没清 _CONF，仍然读到旧值——这是有意的：一次运行里配置不该中途变
        assert paths.conf("video.crf", "18") == "20"


class TestDeadKeysRemoved:
    """声而不用的键已删（2026-08-16 审计 2-37/2-38）：font_fallback 全库零读取；
    frames_per_shot 的 _frames_note 承诺了 shots.frames 不存在的调参能力。"""

    def test_死键没有回来(self):
        targets = [paths.CONFIG / "project.example.json"]
        local = paths.CONFIG / "project.json"
        if local.exists():
            targets.append(local)
        for p in targets:
            cfg = json.loads(p.read_text(encoding="utf-8"))
            assert "duration_band" not in cfg["video"], p
            assert "_duration_note" not in cfg["video"], p
            assert "font_fallback" not in cfg["subtitle"], p
            assert "frames_per_shot" not in cfg["visual"], p
            assert all(not k.startswith("_") or k != "_frames_note"
                       for k in cfg["visual"]), p


class TestAtomicWrite:
    """paths.atomic_write：落盘要么完整要么没有，不许半份（2026-09-05 审计合并于此）。"""

    def test_正常写入且不留临时文件(self, tmp_path):
        dest = tmp_path / "x.json"
        paths.atomic_write(dest, '{"a": 1}')
        assert json.loads(dest.read_text(encoding="utf-8")) == {"a": 1}
        assert not (tmp_path / "x.json.tmp").exists()

    def test_写一半崩溃目标文件不变(self, tmp_path, monkeypatch):
        dest = tmp_path / "x.json"
        dest.write_text("old", encoding="utf-8")

        def boom(self, *a, **k):
            raise OSError("模拟写一半断电")

        monkeypatch.setattr(Path, "write_text", boom)
        with pytest.raises(OSError):
            paths.atomic_write(dest, "new")
        monkeypatch.undo()
        assert dest.read_text(encoding="utf-8") == "old"


class TestRequireDataWiring:
    """写 data/ 的入口 main() 必须先过 require_data：盘没挂时报引导性 FAIL，
    而不是几层调用之后的裸 FileNotFoundError（2026-09-05 审计补齐）。
    check_script 不在此列：--raw 模式明确支持 data/ 之外的参照样本文件。
    music 是库模块无 CLI 入口，同样不在此列。
    """

    def _assert_guarded(self, monkeypatch, mod_name, argv):
        import importlib
        import sys
        monkeypatch.setattr(
            paths, "require_data",
            lambda: (_ for _ in ()).throw(SystemExit(42)))
        monkeypatch.setattr(sys, "argv", argv)
        mod = importlib.import_module(f"pipeline.{mod_name}")
        with pytest.raises(SystemExit) as e:
            mod.main()
        # 不是 42 说明拦我们的不是 require_data，而是更下游的某个失败——
        # 那意味着 require_data 没接线（变异检验：删掉接线后这里红）
        assert e.value.code == 42

    def test_render(self, monkeypatch):
        self._assert_guarded(monkeypatch, "render", ["render", "x"])

    def test_clips(self, monkeypatch):
        self._assert_guarded(monkeypatch, "clips", ["clips", "x"])

    def test_qc(self, monkeypatch):
        self._assert_guarded(monkeypatch, "qc", ["qc", "x"])

    def test_timeline(self, monkeypatch):
        self._assert_guarded(monkeypatch, "timeline", ["timeline", "某番"])


class TestHfCacheEnv:
    """HF 缓存环境变量（红队 R5）：外部显式设了 HF_HOME 时，HF_HUB_CACHE 的默认值
    必须派生自它，而不是钉死项目目录——否则 docstring 的「尊重外部」是句空话，
    模型照样写进项目盘。变异：setdefault 改回钉死 MODELS/hub → 第一条红。"""

    def test_外部HF_HOME决定hub缓存(self, monkeypatch):
        import importlib
        import os
        import sys
        # 其他测试（如 test_clips 经 subindex→sentence_transformers）可能已把
        # huggingface_hub.constants 钉成常量；reload 时 paths 的防呆校验会发现
        # 常量与新 env 不符而 SystemExit——那正是守卫该干的活，这里把它摘掉单测 env 逻辑
        monkeypatch.delitem(sys.modules, "huggingface_hub.constants", raising=False)
        monkeypatch.setenv("HF_HOME", "/ext/ssd-models")
        monkeypatch.delenv("HF_HUB_CACHE", raising=False)
        try:
            importlib.reload(paths)
            assert os.environ["HF_HUB_CACHE"] == "/ext/ssd-models/hub"
        finally:
            monkeypatch.undo()
            importlib.reload(paths)

    def test_默认仍钉在项目数据盘(self, monkeypatch):
        import importlib
        import os
        import sys
        monkeypatch.delitem(sys.modules, "huggingface_hub.constants", raising=False)
        monkeypatch.delenv("HF_HOME", raising=False)
        monkeypatch.delenv("HF_HUB_CACHE", raising=False)
        try:
            importlib.reload(paths)
            assert os.environ["HF_HOME"] == str(paths.MODELS)
            assert os.environ["HF_HUB_CACHE"] == str(paths.MODELS / "hub")
        finally:
            monkeypatch.undo()
            importlib.reload(paths)


class TestPersonalConfigsGitIsolation:
    """个人经验与逐番积累的配置资产（5 份 Phase 0 表）只留本机，不进 git；仓内留脱敏模板。"""

    @pytest.mark.parametrize("stem", ["voice", "bgm", "characters", "scenes", "project"])
    def test_个人配置被忽略且未追踪_模板存在且受追踪(self, stem: str):
        import subprocess

        rel_local = f"config/{stem}.json"
        rel_example = f"config/{stem}.example.json"
        ig_local = subprocess.run(
            ["git", "-C", str(paths.ROOT), "check-ignore", "-q", rel_local], check=False
        )
        assert ig_local.returncode == 0, f"{rel_local} 未被 .gitignore 忽略"

        ls_local = subprocess.run(
            ["git", "-C", str(paths.ROOT), "ls-files", rel_local],
            capture_output=True, text=True, check=True,
        )
        assert ls_local.stdout.strip() == "", f"{rel_local} 仍被 git 追踪"

        ex_path = paths.CONFIG / f"{stem}.example.json"
        assert ex_path.is_file(), f"缺少模板文件 {rel_example}"
        assert isinstance(json.loads(ex_path.read_text(encoding="utf-8")), dict)

        ig_ex = subprocess.run(
            ["git", "-C", str(paths.ROOT), "check-ignore", "-q", rel_example], check=False
        )
        assert ig_ex.returncode != 0, f"模板 {rel_example} 不应被 .gitignore 忽略"

        ls_ex = subprocess.run(
            ["git", "-C", str(paths.ROOT), "ls-files", rel_example],
            capture_output=True, text=True, check=True,
        )
        assert ls_ex.stdout.strip() == rel_example, f"模板 {rel_example} 必须被 git 追踪"


class TestZeroLocalConfigAndExampleCleanliness:
    """AGENTS.md §一契约：无本地配置时默认路径可正常运行，且 `config/*.example.json` 零本机路径泄露。"""

    def test_example_json_无本机路径泄露(self):
        examples = sorted((paths.ROOT / "config").glob("*.example.json"))
        assert examples, "缺少 config/*.example.json 模板"
        for ex in examples:
            raw = ex.read_text(encoding="utf-8")
            assert isinstance(json.loads(raw), dict), f"{ex.name} 不是合法 JSON 对象"
            assert "/Users/" not in raw, f"{ex.name} 泄露了 /Users/ 本机路径"
            assert "/Volumes/" not in raw, f"{ex.name} 泄露了 /Volumes/ 外置盘路径"

    def test_空配置目录下核心默认值读取不崩溃(self, conf_dir):
        from pipeline import qc, shots, vindex

        assert shots.shot_detector("AnyAnime") == "scdet"
        assert vindex.presence_producer("AnyAnime") == "ccip"
        assert qc.black_max_for_pool("AnyAnime") == qc.BLACK_MAX
        assert paths.conf("video.crf", "18") == "18"
        assert paths.conf("audio.lufs", -16.0) == -16.0
