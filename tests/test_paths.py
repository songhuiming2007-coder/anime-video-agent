"""`pipeline.paths` E5 模型缓存钉盘守卫单元测试。"""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from pipeline import paths

REPO = Path(__file__).resolve().parent.parent


class TestHfCacheGuard:
    def test_未提前导入huggingface_hub_constants时放行(self):
        paths._check_hf_cache_guard(None, "/ssd/models/hub")

    def test_提前导入且缓存路径一致时放行(self):
        mod = types.SimpleNamespace(HF_HUB_CACHE="/ssd/models/hub/")
        paths._check_hf_cache_guard(mod, "/ssd/models/hub")

    def test_提前导入且缓存路径不匹配时阻断(self):
        mod = types.SimpleNamespace(HF_HUB_CACHE="/home/user/.cache/huggingface/hub")
        with pytest.raises(SystemExit, match="缓存已被钉在"):
            paths._check_hf_cache_guard(mod, "/ssd/models/hub")

    def test_提前导入且属性缺失时绝不静默放行(self):
        """P0-2 回归：未来版本重命名 HF_HUB_CACHE 时必须当场报错，不得静默放行落盘到内置盘。"""
        mod = types.SimpleNamespace()
        with pytest.raises(SystemExit, match="未能读取 HF_HUB_CACHE"):
            paths._check_hf_cache_guard(mod, "/ssd/models/hub")

        mod_empty = types.SimpleNamespace(HF_HUB_CACHE="")
        with pytest.raises(SystemExit, match="未能读取 HF_HUB_CACHE"):
            paths._check_hf_cache_guard(mod_empty, "/ssd/models/hub")

    def test_模块导入入口在属性缺失时真实触发拦截(self, tmp_path: Path):
        """端到端校验 `import pipeline.paths` 顶层确实执行了 `_check_hf_cache_guard`。"""
        code = (
            "import sys, types\n"
            "sys.modules['huggingface_hub.constants'] = types.ModuleType('huggingface_hub.constants')\n"
            "import pipeline.paths\n"
        )
        env = {**os.environ, "HF_HOME": str(tmp_path / "models")}
        env.pop("HF_HUB_CACHE", None)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "未能读取 HF_HUB_CACHE" in (proc.stderr or proc.stdout)
