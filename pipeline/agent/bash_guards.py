"""`bash` 工具新增硬危险规则（建期 CLI 防绕过 + 引擎源码出网防护）。

独立深模块承载新增静态规则，保持 `status_card.py` 精简在行数棘轮内，同时让
`gate.py` 与 `status_card.py` 共用同一份标签常量与「禁本会话都批准」清单。
"""

from __future__ import annotations

import re

# 建期 CLI 防绕过：在会话内经 bash 跑 `ava new` 会绕过人审卡、宿主侧栏刷新与对话迁移
EPISODE_CREATE_CLI_TAG = "[建期命令行] 建期请用 create_episode 工具或桌面端「＋ 新建一期」"

# 源码出网防护：`director.md` §3 要求 `pipeline/` 源码绝不出网；bash 读源码会直接把代码塞进 LLM 请求
SOURCE_READ_TAG = "[读取引擎源码] pipeline/ 源码不得出网"

# 命中这两类标签一律逐条弹卡，绝不开放「本会话都批准」（同 [访问敏感凭据] / [网络外传/下载]）
NO_SESSION_ALLOW_BASH_TAGS: frozenset[str] = frozenset(
    {EPISODE_CREATE_CLI_TAG, SOURCE_READ_TAG}
)

# 命令位调用 `ava new` / `ava new-project` / `ava attach-idea` 或经 python -m pipeline.agent.cli 调用同子命令
_CMD_PREFIX = (
    r"(?:^|[;&|(`{\n])\s*"
    r"(?:(?:then|do|else|elif|!)\s+)*"
    r"(?:env\s+)?"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
    r"(?:(?:nohup|exec|xargs|command|time)\s+)*"
    r"(?:uv\s+run\s+)?"
)

_EPISODE_CREATE_CLI_PAT = re.compile(
    _CMD_PREFIX
    + r"(?:"
    + r"(?:/[^\s;&|()'\"]+/)?ava"
    + r"|(?:(?:/[^\s;&|()'\"]+/)?python3?(?:\.\d+)?\s+(?:-[A-Za-z]+\s+)*-m\s+pipeline\.agent\.cli)"
    + r"|(?:(?:/[^\s;&|()'\"]+/)?python3?(?:\.\d+)?\s+[^\s;&|()]*pipeline/agent/cli\.py)"
    + r")\s+"
    + r"(?:new|new-project|attach-idea)(?=$|[\s;&|)`}])"
)

# 读取引擎源码路径：`pipeline/` 目录或文件（不含 `python -m pipeline.<mod>` 点号模块调用），
# 以及 `find $AVA_ROOT ... *.py` 类整仓源码枚举
_PIPELINE_SOURCE_PATH_PAT = re.compile(
    r"(?:^|[\s'\"/=,])pipeline/(?!__pycache__\b)"
    r"|\bfind\b[^\n]*(?:\$AVA_ROOT|\$\{AVA_ROOT\})[^\n]*\*\.py"
)


def extra_bash_danger_tags(
    command: str,
    *,
    stripped: str,
    is_freeze_write: bool,
) -> list[str]:
    """返回新增两类硬危险标签列表（供 `status_card.bash_danger_tags` 追加）。"""
    tags: list[str] = []
    if _EPISODE_CREATE_CLI_PAT.search(command):
        tags.append(EPISODE_CREATE_CLI_TAG)
    if not is_freeze_write and _PIPELINE_SOURCE_PATH_PAT.search(stripped):
        tags.append(SOURCE_READ_TAG)
    return tags
