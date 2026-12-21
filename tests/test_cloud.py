"""纯函数测试：端云协同与调度（tests/test_cloud.py）。

对齐 STANDARD 第八节与 M1b 返修要求：
- 纯函数测试，内存构造 fixture，不触碰片源/外部网络/真实 SSH，保持 pytest 3 秒可跑。
- 每条断言注释说明防范的具体错误。
- 覆盖：
  1. exec tmux 命令包裹与首尾心跳（纯函数）
  2. 任务白名单放行（tts 与 probe）与非法命令拦截
  3. Watchdog 活跃任务检测（tmux ava-* 存活不关机，S1 测真实状态）
  4. 计费核算、分模式（cardless/gpu）账簿格式化与超预算判定
  5. 账簿解析损坏行向 stderr 报警不静默吞异常
  6. rsync 目录同步斜杠语义（src 带斜杠，dst 不带斜杠，防嵌套）
  7. Doctor GPU 项评估（无卡模式 INFO 与显存容量断言）与数据盘断言
"""

from __future__ import annotations

from pathlib import Path
import time
import pytest

from pipeline import cloud


@pytest.fixture(autouse=True)
def _isolate_cloud_test_env(tmp_path: Path, monkeypatch):
    """隔离 tests/test_cloud.py 的 paths.DATA 与 AVA_CLOUD_* 环境变量，严禁碰真实 data/cloud/。"""
    # 确保 shots/vindex 模块级目录常量先按真实 paths.ROOT 绑定，避免单独跑 test_cloud.py 时因加载顺序影响 lib_dirs()
    from pipeline import shots, vindex  # noqa: F401

    monkeypatch.delenv("AVA_CLOUD_PROVIDER", raising=False)
    monkeypatch.delenv("AVA_CLOUD_SLOT", raising=False)
    iso_data = tmp_path / "_iso_data"
    monkeypatch.setattr(cloud.paths, "DATA", iso_data)
    monkeypatch.setattr(cloud.paths, "require_data", lambda: iso_data)


# ---------------------------------------------------------------------------
# 1. exec 远端命令拼接与日志路径
# ---------------------------------------------------------------------------


def test_build_exec_tmux_command():
    """验证 exec 生成的 tmux 命令结构，首尾必须 touch 心跳，输出 tee 到日志文件。"""
    cmd = "python3 download.py"
    session = "ava-test123"
    tmux_cmd, log_path = cloud.build_exec_tmux_command(cmd, session, log_dir="/root/autodl-tmp/logs")

    assert log_path == "/root/autodl-tmp/logs/ava-test123.log"
    assert "mkdir -p /root/autodl-tmp/logs" in tmux_cmd, "必须确保日志目录存在"
    assert "tmux new-session -d -s ava-test123" in tmux_cmd, "必须以后台 -d 模式启动 tmux"
    assert f"touch {cloud.WATCHDOG_HEARTBEAT_PATH}" in tmux_cmd, "首尾必须包含心跳刷新"
    assert "tee /root/autodl-tmp/logs/ava-test123.log" in tmux_cmd, "必须 tee 到指定日志路径"


def test_build_exec_tmux_command_escaping():
    """命令中包含单引号时必须正确转义，防范 shell 语法报错。"""
    cmd = "echo 'hello world'"
    tmux_cmd, _ = cloud.build_exec_tmux_command(cmd, "ava-esc")
    assert "'\\''" in tmux_cmd, "内部单引号必须被正确转义"


# ---------------------------------------------------------------------------
# 2. 任务白名单与远端安全命令拼接（P2-5 支持 probe）
# ---------------------------------------------------------------------------


def test_validate_task_whitelist_allows_tts_and_probe():
    """验证 M1 阶段白名单任务 'tts' 与 'probe' 均正常放行。"""
    assert cloud.validate_task_whitelist("tts") == "tts"
    assert cloud.validate_task_whitelist("probe") == "probe"
    assert cloud.validate_task_whitelist("  PROBE  ") == "probe"


def test_validate_task_whitelist_rejects_arbitrary_commands():
    """非白名单任务或 shell 注入必须触发 SystemExit 拦截，防范远端执行非预期命令。"""
    with pytest.raises(SystemExit) as exc:
        cloud.validate_task_whitelist("rm -rf /")
    assert "不在允许的远端任务白名单内" in str(exc.value)

    with pytest.raises(SystemExit) as exc:
        cloud.validate_task_whitelist("bash")
    assert "不在允许的远端任务白名单内" in str(exc.value)


def test_build_remote_run_command_tts():
    """验证 tts 命令结构：切换目录、首尾双重心跳、调用指定 Python 解释器。"""
    cmd = cloud.build_remote_run_command(
        task="tts",
        ep_rel_path="data/episodes/test_ep",
        remote_root="/root/anime-video-agent",
    )
    assert "cd /root/anime-video-agent" in cmd, "命令必须先切换到远端仓库根目录"
    assert f"touch {cloud.WATCHDOG_HEARTBEAT_PATH}" in cmd, "命令必须显式 touch 心跳文件防止关机"
    assert (f"{cloud.DEFAULT_REMOTE_PYTHON} -m pipeline.tts data/episodes/test_ep" in cmd), (
        "远端解释器必须是装了模型栈的那个 venv（2026-09-11 实测 miniconda 里没有 transformers）")


def test_build_remote_run_command_probe():
    """验证 probe 探针命令结构：运行轻量 GPU/Torch 检测并写入 probe.log。"""
    cmd = cloud.build_remote_run_command(
        task="probe",
        ep_rel_path="data/episodes/test_ep",
        remote_root="/root/anime-video-agent",
    )
    assert "cd /root/anime-video-agent" in cmd
    assert "probe.log" in cmd, "probe 必须生成日志以供 pull 校验"
    assert "GPU Probe" in cmd


# ---------------------------------------------------------------------------
# 3. Watchdog 脚本生成与安全边界（P0-1 核心修复）
# ---------------------------------------------------------------------------


def test_generate_watchdog_script_has_active_task_guard():
    """Watchdog 循环内必须包含对活跃 tmux 会话的检测（S1 测真实状态），有任务活着绝不关机。"""
    script = cloud.generate_watchdog_script(idle_seconds=300, heartbeat_path="/root/.ava_heartbeat")
    assert "#!/bin/bash" in script
    assert "tmux ls 2>/dev/null | grep -q '^ava-'" in script, (
        "必须检查 tmux 是否有以 ava- 开头的活跃任务"
    )
    assert 'HEARTBEAT_FILE="/root/.ava_heartbeat"' in script
    assert "IDLE_LIMIT=300" in script


def test_generate_watchdog_script_uses_autodl_shutdown():
    """关机必须用 /usr/bin/shutdown。2026-09-11 实测：AutoDL 容器 PID 1 是 boot.sh、
    无 systemd，/sbin/shutdown 不存在、poweroff→systemctl 无效，只有 /usr/bin/shutdown 是平台包装脚本。"""
    script = cloud.generate_watchdog_script()
    assert "/usr/bin/shutdown -h now" in script, "必须调用 AutoDL 容器内真实存在的关机脚本"
    assert "/sbin/shutdown" not in script, "/sbin/shutdown 在 AutoDL 容器内不存在，写了也是白写"


def test_build_watchdog_deploy_command_kills_old_process():
    """部署命令必须先 pkill 旧 watchdog 再起新的。

    防的错误：bash 流式按偏移读脚本，重写运行中的脚本文件会让旧进程读到错位内容，
    2026-09-11 实测导致 watchdog 反复执行 touch ''、该关机时不关机、空转 7.5 小时。
    """
    cmd = cloud.build_watchdog_deploy_command("#!/bin/bash\necho hi\n")
    pat = "'^/bin/bash /root/watchdog\\.sh$'"
    assert f"pkill -f {pat}" in cmd, "必须先杀掉旧进程，否则新旧脚本错位"
    assert cmd.index("pkill") < cmd.index("setsid"), "pkill 必须发生在启动新进程之前"
    assert f"pgrep -f {pat}" in cmd, "必须回传新 PID 供调用方验证存活"
    assert "touch /root/.ava_heartbeat" in cmd, "部署时需刷新心跳作为初始基准"


def test_deploy_command_uses_setsid_not_nohup():
    """必须用 setsid 脱离进程组。

    防的错误：nohup 只忽略 SIGHUP，但 sshd 会话结束清理的是整个进程组，
    后台进程连带被杀 → watchdog 静默未启动（2026-09-11 实测：脚本写入了但无进程）。
    setsid 开新会话脱离进程组才是可靠的；< /dev/null 断掉继承的 stdin。
    """
    cmd = cloud.build_watchdog_deploy_command("#!/bin/bash\n")
    assert "setsid" in cmd, "必须用 setsid，nohup 在 ssh 会话结束时会被进程组清理杀掉"
    assert "nohup" not in cmd
    assert "< /dev/null" in cmd, "必须断开继承的 stdin"


def test_deploy_command_does_not_kill_itself():
    """部署命令不能 pkill 掉自己。

    防的错误（2026-09-11 实测，两次踩坑）：
    ① 早版本用 `[b]ash` 字符类防 pkill 自身，但命令里还有 `setsid /bin/bash <script>`
      这段裸文本，包装进程命令行依然含 `bash /root/watchdog.sh` → pkill 自匹配。
    ② 症状极具误导性：ssh 返回码 255、stderr 完全为空，看起来像网络问题，
      实际是把自己的 ssh 会话杀了。
    正解：pkill/pgrep 的模式必须**锚定**为整条命令行恰为 `/bin/bash <script>`，
    包装进程那串以 `bash -c` 开头的长命令行就永远匹配不上。
    """
    cmd = cloud.build_watchdog_deploy_command("#!/bin/bash\n")
    assert "'^/bin/bash /root/watchdog\\.sh$'" in cmd, "必须用锚定正则，否则会自匹配"
    assert "[b]ash" not in cmd, "字符类防法已被证伪：setsid 那段裸文本仍会自匹配"


def test_watchdog_proc_pattern_is_anchored_and_escaped():
    """锚定正则本身要正确；点号必须转义，避免正则通配。"""
    pat = cloud._watchdog_proc_pattern("/root/watchdog.sh")
    assert pat == "^/bin/bash /root/watchdog\\.sh$"
    assert cloud._watchdog_proc_pattern("/root/w.sh") == "^/bin/bash /root/w\\.sh$"


# ---------------------------------------------------------------------------
# 4. 计费核算、分模式账簿格式化与超预算判定（P1-2 / P2-3）
# ---------------------------------------------------------------------------


def test_calculate_session_cost():
    """根据秒数与单价计算费用，防范浮点舍入漂移。"""
    # 3600 秒，2.40 元/小时 = 2.40 元
    assert cloud.calculate_session_cost(3600, 2.40) == 2.40
    # 3600 秒，0.10 元/小时 = 0.10 元 (无卡模式)
    assert cloud.calculate_session_cost(3600, 0.10) == 0.10
    # 600 秒 (10 分钟)，0.10 元/小时 = 0.0167 元
    assert cloud.calculate_session_cost(600, 0.10) == 0.0167


def test_format_ledger_entry_mode_and_budget():
    """验证账簿 JSON 包含 mode 字段并准确计算 over_budget。"""
    # 无卡模式 (0.05 <= 0.35)
    r1 = cloud.format_ledger_entry(
        session_id="s1",
        up_time="10:00:00",
        down_time="10:30:00",
        gpu_seconds=1800,
        cost_cny=0.05,
        episode="ep1",
        tasks=["probe"],
        budget_cny=0.35,
        mode="cardless",
    )
    assert r1["mode"] == "cardless"
    assert r1["over_budget"] is False

    # 带卡超预算 (0.40 > 0.35)
    r2 = cloud.format_ledger_entry(
        session_id="s2",
        up_time="11:00:00",
        down_time="11:10:00",
        gpu_seconds=600,
        cost_cny=0.40,
        episode="ep2",
        tasks=["tts"],
        budget_cny=0.35,
        mode="gpu",
    )
    assert r2["mode"] == "gpu"
    assert r2["over_budget"] is True


def test_parse_ledger_warns_on_corrupted_line(capsys):
    """验证账簿损坏行向 stderr 输出警告，不静默吞异常（P2-3）。"""
    lines = (
        '{"session": "s1", "gpu_seconds": 300, "cny": 0.20, "over_budget": false}\n'
        'CORRUPTED_LINE_NOT_JSON\n'
    )
    tot_cny, tot_sec, records = cloud.parse_ledger(lines)
    assert tot_cny == 0.20 and tot_sec == 300 and len(records) == 1

    captured = capsys.readouterr()
    assert "WARN 账簿行损坏无法解析" in captured.err, "必须向 stderr 报告损坏行"
    assert "CORRUPTED_LINE_NOT_JSON" in captured.err


# ---------------------------------------------------------------------------
# 5. rsync 目录同步斜杠语义（P1-1 / P2-4）
# ---------------------------------------------------------------------------


def test_build_sync_up_files_directory_slash_semantics(tmp_path: Path):
    """上行同步规则：目录的 src 必须以 '/' 结尾，dst 不得以 '/' 结尾，防范远端产生嵌套目录。"""
    ep_dir = tmp_path / "ep1"
    ep_dir.mkdir()
    (ep_dir / "02-script.md").write_text("content", encoding="utf-8")
    (ep_dir / "01-topic.md").write_text("content", encoding="utf-8")

    sync_items = ["02-script.md", "01-topic.md", "config/"]
    pairs = cloud.build_sync_up_files(
        ep_dir=ep_dir,
        sync_items=sync_items,
        remote_ep_dir="/root/anime-video-agent/data/episodes/ep1",
        remote_root="/root/anime-video-agent",
    )

    pair_map = dict(pairs)
    # 文件类同步：两端均不带斜杠
    assert any(src.endswith("02-script.md") for src in pair_map)

    # 目录类同步（如 config/）：src 必须以 '/' 结尾，dst 不能以 '/' 结尾
    config_src = [src for src in pair_map if "config" in src][0]
    config_dst = pair_map[config_src]
    assert config_src.endswith("/"), "目录同步的 src 必须带尾斜杠"
    assert not config_dst.endswith("/"), "目录同步的 dst 绝不可带尾斜杠"
    assert config_dst == "/root/anime-video-agent/config"


def test_build_sync_down_files_directory_slash_semantics(tmp_path: Path):
    """下行拉取规则：目录的远端 src 必须以 '/' 结尾，本地 dst 不带尾斜杠。"""
    ep_dir = tmp_path / "ep1"
    sync_items = ["03-audio/", "04-clips.json"]
    pairs = cloud.build_sync_down_files(
        ep_dir=ep_dir,
        sync_items=sync_items,
        remote_ep_dir="/root/anime-video-agent/data/episodes/ep1",
    )

    pair_map = dict(pairs)
    # 03-audio/ 是目录
    audio_src = [src for src in pair_map if "03-audio" in src][0]
    audio_dst = pair_map[audio_src]
    assert audio_src.endswith("/"), "拉取目录的远端 src 必须带尾斜杠"
    assert not audio_dst.endswith("/"), "拉取目录的本地 dst 绝不带尾斜杠"
    assert audio_dst.endswith("03-audio")

    # 04-clips.json 是文件
    clips_src = [src for src in pair_map if "04-clips.json" in src][0]
    clips_dst = pair_map[clips_src]
    assert not clips_src.endswith("/")
    assert not clips_dst.endswith("/")


# ---------------------------------------------------------------------------
# 6. Doctor GPU 与存储评估逻辑
# ---------------------------------------------------------------------------


def test_evaluate_doctor_gpu_non_gpu_mode():
    """无卡模式下，GPU 项必须陈述状态为 INFO 并判定通过，不阻断环境准备工作。"""
    tag, desc, passed = cloud.evaluate_doctor_gpu("", returncode=1)
    assert tag == "INFO"
    assert "无卡模式" in desc
    assert passed is True


def test_evaluate_doctor_gpu_sufficient_vram():
    """带卡模式下，显存 ≥ 24GB 必须判定通过（断言容量，不断言型号名）。"""
    tag, desc, passed = cloud.evaluate_doctor_gpu("49152\n", returncode=0)
    assert tag == "OK"
    assert "48.0GB ≥ 24.0GB" in desc
    assert passed is True


def test_evaluate_doctor_gpu_insufficient_vram():
    """常规/TTS 检查下显存低于 24GB 报 INFO（T4 配音完全够用，避免误惊）；仅 --task captions 报 WARN。"""
    tag, desc, passed = cloud.evaluate_doctor_gpu("16384\n", returncode=0)
    assert tag == "INFO"
    assert "16.0GB" in desc and "VLM 打标" in desc
    assert passed is True

    tag_cap, desc_cap, passed_cap = cloud.evaluate_doctor_gpu("16384\n", returncode=0, task="captions")
    assert tag_cap == "WARN"
    assert "16.0GB < 24.0GB" in desc_cap and "VLM 打标" in desc_cap
    assert passed_cap is True

    tag_tts, _, passed_tts = cloud.evaluate_doctor_gpu("16384\n", returncode=0, task="tts")
    assert tag_tts == "INFO" and passed_tts is True


def test_evaluate_doctor_gpu_报型号():
    """D102：doctor 的查询带上 name 列，结论里要有型号（账本与人都要知道这次租的是什么卡）。"""
    tag, desc, passed = cloud.evaluate_doctor_gpu("NVIDIA vGPU-32GB, 32760\n", returncode=0)
    assert (tag, passed) == ("OK", True)
    assert desc.startswith("NVIDIA vGPU-32GB，") and "32.0GB" in desc


def test_evaluate_doctor_disk():
    """数据盘可用容量断言（≥10GB 及格）。"""
    tag, desc, passed = cloud.evaluate_doctor_disk("50")
    assert tag == "OK" and passed is True

    tag, desc, passed = cloud.evaluate_doctor_disk("5")
    assert tag == "FAIL" and passed is False


def test_tmux_launch_base64_encodes_command():
    """tmux 启动必须走 base64 落地脚本：命令里的引号不能穿透到 tmux 的单引号参数里。

    防的错误：`tmux new-session -d -s ava-probe 'cd ... && python -c 'import torch''`
    —— 嵌套单引号会把命令截断，probe 静默跑错。
    """
    import base64 as _b64
    import re as _re

    inner = "python -c 'import torch; print(\"cuda\")' && touch /root/.ava_heartbeat"
    launch = cloud.build_tmux_launch_command("ava-probe", inner)
    assert _b64.b64encode(inner.encode()).decode() in launch, "命令体必须 base64 编码"
    assert "base64 -d >" in launch
    # 解码外层 wrapper 验证日志与退出码写入统一路径
    b64_tokens = _re.findall(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", launch)
    assert len(b64_tokens) == 2, f"应分别 base64 落盘任务脚本与 wrapper: {launch}"
    wrap_decoded = _b64.b64decode(b64_tokens[1]).decode("utf-8")
    assert "bash /root/.ava_task_ava-probe.sh 2>&1 | tee /root/autodl-tmp/logs/ava-probe.log" in wrap_decoded, \
        "wrapper 必须执行任务脚本并写入与 cloud logs / wait 统一的路径"
    assert "> /root/autodl-tmp/logs/ava-probe.exit" in wrap_decoded, "必须落盘真实退出码供 cloud wait 判定"
    # 核心断言：里头的单引号绝不能出现在 tmux 参数位置上
    assert inner not in launch, "原文不得直接内联，否则引号嵌套破裂"


def test_tmux_launch_stdout_tee_留证据():
    """D162 + P1-3：wrapper base64 落盘彻底消灭引号嵌套，含空格/单引号的 remote_root 与 log_dir 均通过 bash -n。"""
    import base64 as _b64
    import re as _re

    launch = cloud.build_tmux_launch_command("ava-tts-x", "python -m pipeline.tts /ep", log_dir="/content/logs")
    b64_tokens = _re.findall(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", launch)
    wrap_decoded = _b64.b64decode(b64_tokens[1]).decode("utf-8")
    assert "2>&1 | tee /content/logs/ava-tts-x.log" in wrap_decoded
    assert "> /content/logs/ava-tts-x.exit" in wrap_decoded

    # P1-3 回归：含空格与单引号的路径绝不截断/注入，生成命令与解码 wrapper 均通过 bash -n 语法校验
    tricky = cloud.build_tmux_launch_command(
        "ava-tts",
        "echo 'ok'",
        remote_root="/content/my 'repo' dir",
        log_dir="/content/my logs",
    )
    assert _sp.run(["bash", "-n", "-c", tricky], capture_output=True).returncode == 0
    tricky_b64 = _re.findall(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", tricky)
    tricky_wrap = _b64.b64decode(tricky_b64[1]).decode("utf-8")
    assert _sp.run(["bash", "-n", "-c", tricky_wrap], capture_output=True).returncode == 0


def test_tmux_launch_requires_ava_prefix():
    """会话名前缀是 watchdog 判活跃的唯一凭证，且拒绝 shell 注入特殊字符。"""
    import pytest as _pytest

    with _pytest.raises(ValueError):
        cloud.build_tmux_launch_command("probe", "echo hi")
    with _pytest.raises(ValueError):
        cloud.build_tmux_launch_command("", "echo hi")
    with _pytest.raises(ValueError):
        cloud.build_tmux_launch_command("ava-tts;rm -rf /", "echo hi")


def test_probe_command_creates_log_dir():
    """probe 任务自己建 03-audio 目录，不依赖先 push 原始素材。"""
    cmd = cloud.build_remote_run_command("probe", "data/episodes/A/01", "/root/anime-video-agent")
    assert "mkdir -p data/episodes/A/01/03-audio" in cmd
    assert "torch.cuda.is_available()" in cmd
    assert cmd.count("/root/.ava_heartbeat") == 2, "首尾双重心跳，否则 watchdog 会中途关机"


def test_resolve_episode_rel_path_keeps_symlinked_data_layer():
    """data/ 是指向外置盘的符号链接，解析必须保留中间层级，不能丢企划名那一层。

    防的错误：旧写法用 Path.resolve() 穿透符号链接到 /Volumes/...，
    relative_to(ROOT) 抛 ValueError 后静默回退成 data/episodes/<name>，
    于是远端把 EGOIST-传奇企划志/01-借躯降生 写成了 episodes/01-借躯降生。
    """
    ep, rel = cloud.resolve_episode_rel_path("data/episodes/EGOIST-传奇企划志/01-借躯降生")
    assert rel == "data/episodes/EGOIST-传奇企划志/01-借躯降生", "中间层级（企划名）不得丢失"
    assert "/Volumes/" not in str(ep), "不得穿透 data/ 符号链接"
    assert str(ep).startswith(str(cloud.paths.ROOT))


def test_resolve_episode_rel_path_rejects_outside_repo():
    """仓库外的路径必须显式报错，不能静默猜一个路径出来。"""
    import pytest as _pytest

    with _pytest.raises(ValueError, match="必须位于仓库内"):
        cloud.resolve_episode_rel_path("/tmp/not-in-repo/01")


def test_ledger_note_marks_upper_bound_estimate():
    """实例不可达时，时长只是上界估计，必须在账簿里标注而不是假装精确。

    场景：watchdog 自动关机后本地才发现，down 只能把时长算到「此刻」，
    必然多计一段延迟。旧代码默默写个数字，让账簿看起来精确。
    """
    with_note = cloud.format_ledger_entry(
        session_id="s1", up_time="10:00:00", down_time="10:10:00",
        gpu_seconds=600, cost_cny=0.4, episode="ep", tasks=["probe"],
        budget_cny=0.35, mode="gpu", note="上界估计",
    )
    assert with_note["note"] == "上界估计"
    assert with_note["over_budget"] is True

    without = cloud.format_ledger_entry(
        session_id="s2", up_time="10:00:00", down_time="10:05:00",
        gpu_seconds=300, cost_cny=0.2, episode=None, tasks=[],
        budget_cny=0.35, mode="cardless",
    )
    assert "note" not in without, "无注记时不该凭空多出字段"
    assert without["episode"] == "unknown", "episode 缺失应落 unknown 而不是 None"


def test_detect_runtime_mode_from_gpu_probe():
    """模式探测：nvidia-smi 成功=带卡，失败=无卡。

    防的错误：无会话文件时旧代码一律默认 gpu，若实例实际是无卡则账目虚高 24 倍
    （¥2.40/h vs ¥0.10/h）。
    """
    assert cloud.detect_runtime_mode_from_gpu_probe(0) == "gpu"
    assert cloud.detect_runtime_mode_from_gpu_probe(1) == "cardless"
    assert cloud.detect_runtime_mode_from_gpu_probe(127) == "cardless", "命令不存在（无卡模式）也归 cardless"


# ---------------------------------------------------------------------------
# 8. 模型权重结构校验（任务 0）：体积只证存在，结构才证完整
# ---------------------------------------------------------------------------

import json as _json
import struct as _struct
import subprocess as _subprocess
import sys as _sys


def _make_safetensors(path: Path, tensors: dict | None = None, truncate: int = 0) -> Path:
    """手工构造最小 safetensors：8 字节头长 + header JSON + 数据区。"""
    tensors = tensors or {"w": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]}}
    payload = b"\x00" * 8
    hdr = _json.dumps(tensors).encode("utf-8")
    blob = _struct.pack("<Q", len(hdr)) + hdr + payload
    if truncate:
        blob = blob[:-truncate]
    path.write_bytes(blob)
    return path


def _run_struct_probe(root: Path) -> dict:
    """把远端校验脚本拉下来在本地跑一遍（同样的代码、同样的判据）。"""
    script = root / "_probe.py"
    script.write_text(cloud._MODEL_STRUCT_PROBE_SCRIPT, encoding="utf-8")
    res = _subprocess.run(
        [_sys.executable, str(script), str(root)],
        capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stderr
    return _json.loads(res.stdout.strip().splitlines()[-1])


def test_structure_probe_accepts_intact_safetensors(tmp_path):
    """完好的 safetensors 必须判通过——否则新门禁会冤枉好模型。"""
    _make_safetensors(tmp_path / "ok.safetensors")
    out = _run_struct_probe(tmp_path)
    assert out["checked"] == 1
    assert out["bad"] == []


def test_structure_probe_catches_truncated_safetensors(tmp_path):
    """截断的 safetensors 必须被抓住。

    这是本任务存在的**唯一理由**：du 体积在截断下照样可能过阈值，
    而 max(data_offsets) 越出文件末尾是字节级铁证。
    """
    _make_safetensors(tmp_path / "cut.safetensors", truncate=3)
    out = _run_struct_probe(tmp_path)
    assert out["checked"] == 0
    assert len(out["bad"]) == 1 and "字节数不符" in out["bad"][0]


def test_structure_probe_handles_zip_and_bare_pickle(tmp_path):
    """zip 容器查条目越界；裸 pickle 诚实记为 unverifiable（不假装通过也不冤枉）。"""
    import zipfile
    with zipfile.ZipFile(tmp_path / "model.bin", "w") as z:
        z.writestr("data.pkl", b"payload")
    (tmp_path / "legacy.pth").write_bytes(b"\x80\x02" + b"pickle-bytes-here")
    out = _run_struct_probe(tmp_path)
    assert out["checked"] == 1, "zip 容器应通过条目越界检查"
    assert out["bad"] == []
    assert out["unverifiable"] == ["legacy.pth"], "裸 pickle 无完整性信息，不能算通过"


def test_structure_probe_catches_truncated_zip_as_damage_not_unverifiable(tmp_path):
    """被截断的 zip 容器必须报「损坏」，不能报「无法校验」。

    防的错误（由变异检验抓出）：zip 截断后中央目录读不出来，is_zipfile 返回 False，
    若把它一律归入 unverifiable，doctor 看到的就是 WARN「无法静态校验」——
    而下载中断造成的截断正是本项目最真实的失效模式，必须是 FAIL。
    """
    import zipfile
    p = tmp_path / "cut.bin"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("data.pkl", b"x" * 4096)
    p.write_bytes(p.read_bytes()[:20])   # 砍到只剩本地文件头
    out = _run_struct_probe(tmp_path)
    assert out["checked"] == 0
    assert len(out["bad"]) == 1 and "截断" in out["bad"][0]
    assert out["unverifiable"] == [], "截断不得被当成「无法校验」"


def test_structure_probe_flags_garbage_file(tmp_path):
    """既非 zip 也非 pickle 的二进制不能放行。"""
    (tmp_path / "junk.pt").write_bytes(b"NOPE-not-a-real-weight-file")
    out = _run_struct_probe(tmp_path)
    assert out["checked"] == 0 and len(out["bad"]) == 1
    assert "格式异常" in out["bad"][0]


def test_parse_model_structure_result_three_way(tmp_path):
    """OK / WARN / FAIL 必须严格区分：unverifiable 既不能当通过也不能当损坏。"""
    ok = _json.dumps({"files": 3, "checked": 3, "bad": [], "unverifiable": []})
    assert cloud.parse_model_structure_result(ok, 0)[0] == "OK"

    mixed = _json.dumps({"files": 3, "checked": 2, "bad": [], "unverifiable": ["a.pth"]})
    tag, desc = cloud.parse_model_structure_result(mixed, 0)
    assert tag == "OK" and "无法静态校验" in desc

    only_bare = _json.dumps({"files": 1, "checked": 0, "bad": [], "unverifiable": ["a.pth"]})
    assert cloud.parse_model_structure_result(only_bare, 0)[0] == "WARN"

    broken = _json.dumps({"files": 2, "checked": 1, "bad": ["x.safetensors: 字节数不符"], "unverifiable": []})
    tag, desc = cloud.parse_model_structure_result(broken, 0)
    assert tag == "FAIL" and "结构损坏" in desc

    empty = _json.dumps({"files": 0, "checked": 0, "bad": [], "unverifiable": []})
    assert cloud.parse_model_structure_result(empty, 0)[0] == "WARN"


def test_parse_model_structure_result_failure_is_warn_not_fail():
    """脚本跑不起来时判 WARN，不能拉倒整个 doctor。

    防的错误：把「校验机制本身故障」当成「模型损坏」上报，
    用户会去重下 33GB——而问题其实只是远端缺 python。
    """
    assert cloud.parse_model_structure_result("", 1)[0] == "WARN"
    assert cloud.parse_model_structure_result("bash: python: not found", 127)[0] == "WARN"
    assert cloud.parse_model_structure_result("not json at all", 0)[0] == "WARN"


def test_build_model_structure_probe_cmd_is_base64_landed():
    """校验脚本必须 base64 落地再跑：内联会让引号在 shell→ssh→远端 shell 三层间互相切断。"""
    cmd = cloud.build_model_structure_probe_cmd("BAAI/bge-m3")
    assert "base64 -d >" in cmd
    assert "'/root/autodl-tmp/models/BAAI/bge-m3'" in cmd
    assert "json.loads" not in cmd, "脚本正文不得内联，否则引号会切断"


def test_tts_run_uses_cloud_config_overlay():
    """tts 任务必须显式传云端覆盖层配置。

    防的错误：本地 Mac 只有 mlx（qwen3_tts），云端只有 CUDA（indextts2），
    若沿用默认 voice.json，云端会去加载 mlx 引擎并当场崩——
    而报错会指向「模块不存在」，离病根（配置没切）隔了好几层。
    """
    cmd = cloud.build_remote_run_command("tts", "data/episodes/A/01", "/root/anime-video-agent")
    assert "--config config/voice.cloud.json" in cmd

    probe = cloud.build_remote_run_command("probe", "data/episodes/A/01", "/root/anime-video-agent")
    assert "--config" not in probe, "probe 不碰配音配置，不该带这个参数"


class TestLedgerBudgetScope:
    """单期预算的适用范围（2026-09-11 误报修正）。

    事故：一个含 15GB 模型下载 + 两次部署尝试的会话被标「超预算 16 倍」，
    而它压根没在做任何一期。警告天天误报就没人看了——这正是 S1 说的
    「判据测错了对象」在预算维度的翻版。
    """

    def test_未绑定某一期时不判超预算(self):
        e = cloud.format_ledger_entry(
            session_id="s", up_time="10:00:00", down_time="12:00:00",
            gpu_seconds=7200, cost_cny=5.63, episode="unknown", tasks=[],
            budget_cny=0.35, mode="gpu",
        )
        assert e["over_budget"] is False, "没在做某一期，单期预算不适用"
        assert e["budget_scoped"] is False

    def test_绑定某一期时照常判(self):
        e = cloud.format_ledger_entry(
            session_id="s", up_time="10:00:00", down_time="10:20:00",
            gpu_seconds=1200, cost_cny=0.80, episode="01-借躯降生", tasks=["tts"],
            budget_cny=0.35, mode="gpu",
        )
        assert e["over_budget"] is True
        assert e["budget_scoped"] is True

    def test_绑定某一期且未超时(self):
        e = cloud.format_ledger_entry(
            session_id="s", up_time="10:00:00", down_time="10:05:00",
            gpu_seconds=300, cost_cny=0.20, episode="01-借躯降生", tasks=["tts"],
            budget_cny=0.35, mode="gpu",
        )
        assert e["over_budget"] is False
        assert e["budget_scoped"] is True


def test_远端解释器从配置读且可覆盖():
    """解释器路径必须可配：这台实例上模型栈只在 /root/it-venv 里。

    2026-09-11 实测：/root/miniconda3/bin/python 有 torch/torchvision 但没有 transformers，
    而 `run ... tts` 走的就是它 → 任务起来第一行 ImportError，账簿里却只记「任务已启动」。
    """
    assert cloud.remote_python({"remote_python": "/opt/x/bin/python"}) == "/opt/x/bin/python"
    assert cloud.remote_python({}) == cloud.DEFAULT_REMOTE_PYTHON


def test_配置里记着本机实例的解释器():
    cfg, _ = cloud.load_cloud_config()
    assert cfg.get("remote_python"), "云端解释器是实例事实，必须落在 config/cloud.json"


def test_run_命令用配置里的解释器():
    cmd = cloud.build_remote_run_command("tts", "data/episodes/A/01",
                                         "/root/anime-video-agent",
                                         python="/root/it-venv/bin/python")
    assert cmd.startswith("cd /root/anime-video-agent")
    assert "/root/it-venv/bin/python -m pipeline.tts" in cmd


def test_status_查的是同一个_watchdog_脚本():
    """部署与查进程必须指同一个文件，否则 status 永远报「未运行」（2026-09-11 崩溃修复）。"""
    assert cloud.REMOTE_WATCHDOG_PATH == "/root/watchdog.sh"
    assert cloud.REMOTE_WATCHDOG_PATH in cloud.build_watchdog_deploy_command("#!/bin/bash\n")
    assert cloud._watchdog_proc_pattern(cloud.REMOTE_WATCHDOG_PATH) == "^/bin/bash /root/watchdog\\.sh$"


def test_up_会核验声明的模式(monkeypatch):
    """`up --mode gpu` 不能只信参数：2026-09-11 实际开出来是无卡模式，
    账簿按 2.4 元/h 虚记 24 倍，而 GPU 任务在加载权重时被 OOM 杀掉（报错只有一行 Killed）。

    修法：开机后探一次 nvidia-smi，与声明不符时按实测记账并显式 WARN。
    """
    assert cloud.detect_runtime_mode_from_gpu_probe(0) == "gpu"
    assert cloud.detect_runtime_mode_from_gpu_probe(1) == "cardless"
    # 声明 gpu、实测 cardless → 必须改判（否则账簿虚高 24 倍）
    assert cloud.detect_runtime_mode_from_gpu_probe(255) == "cardless"


# ---------------------------------------------------------------------------
# 8. SSH I/O 薄壳的调用点观测（2026-09-16 审计 R1/R2/R3）
#    测试标准允许的唯一例外：monkeypatch subprocess 调用点，观测真实参数。
# ---------------------------------------------------------------------------

import argparse


def _no_config(monkeypatch):
    """cmd_* 入口会读本机 config/cloud*.json——测试不许碰本机配置与凭据。
    D102 起 ssh 参数还取决于本机 data/cloud/ssh_config 在不在，一并指向不存在的路径。"""
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({}, {}))
    monkeypatch.setattr(cloud, "ssh_config_file", lambda: Path("/nonexistent/ava-test/ssh_config"))


def test_attach_列表传参不带shell(monkeypatch):
    """审计 R1：cmd_attach 旧实现是 `subprocess.call(f"ssh -t {host} '…'", shell=True)`。
    本地 shell 在这里没有要展开的任何东西，引号拼接只会把合法的会话名截断。
    变异：改回字符串 + shell=True → 本条红。"""
    _no_config(monkeypatch)
    got = {}
    monkeypatch.setattr(cloud.subprocess, "call",
                        lambda *a, **k: got.update(argv=a[0], kw=k) or 0)
    rc = cloud.cmd_attach(argparse.Namespace(session="ava-probe"))
    assert rc == 0
    assert isinstance(got["argv"], list), "不许再用字符串 + shell=True"
    assert got["kw"].get("shell") is not True
    assert got["argv"] == ["ssh", "-t", "autodl", "tmux attach-session -t ava-probe"]


def test_exec_fg_限时与BatchMode(monkeypatch):
    """审计 R2：docstring 承诺「严格限制 <60s 探针」，旧实现裸 subprocess.run
    无 timeout 无 BatchMode——远端挂死 = 本地永久挂起，公钥失效 = 挂交互。
    变异：去掉 timeout=60 或 BatchMode → 本条红。"""
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    got = {}
    monkeypatch.setattr(
        cloud.subprocess, "run",
        lambda *a, **k: got.update(argv=a[0], kw=k)
        or cloud.subprocess.CompletedProcess(a[0], 0))
    rc = cloud.cmd_exec(argparse.Namespace(command="nvidia-smi", fg=True))
    assert rc == 0
    assert "BatchMode=yes" in got["argv"], "公钥失效必须立刻失败，不许挂交互"
    assert got["kw"].get("timeout") == 60, "承诺的 <60s 探针必须真限时"


def test_exec_fg_超时返回124且指路(monkeypatch, capsys):
    """超时不是崩溃，是「你走错通道了」：返回 124 并指向 tmux 通道。"""
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)

    def _hang(*a, **k):
        raise cloud.subprocess.TimeoutExpired(cmd=a[0], timeout=60)

    monkeypatch.setattr(cloud.subprocess, "run", _hang)
    rc = cloud.cmd_exec(argparse.Namespace(command="sleep 999", fg=True))
    assert rc == 124
    assert "--fg" in capsys.readouterr().err


def test_pull_rsync失败带上原话(monkeypatch, capsys, tmp_path):
    """审计 R3：pull 旧实现把 rsync 非零退出码一律报成「未发现远端产物或跳过」——
    网络闪断与文件缺失混成一句，排查的人会被带偏。跳过消息必须带退出码与
    stderr 尾行。（单项失败仍不拦整批：兜底在尾部的产物验收。）"""
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "resolve_episode_rel_path",
                        lambda t: (tmp_path, "data/episodes/x"))
    monkeypatch.setattr(cloud, "get_active_session_file",
                        lambda: tmp_path / "no-session.json")
    monkeypatch.setattr(cloud, "run_rsync",
                        lambda s, d, **k: cloud.subprocess.CompletedProcess(
                            s, 12, "", "rsync: connection unexpectedly closed"))
    rc = cloud.cmd_pull(argparse.Namespace(target="x"))
    assert rc == 1, "必选产物未拉回时必须返回非零退出码（诚实失败）"
    out = capsys.readouterr().out
    assert "退出码 12" in out and "connection unexpectedly closed" in out


def test_captions_task_allowed_and_builds_vindex_command():
    """云端路径连通性（Spec §4.6 R1-r15）：两件事钉在一条测试里。

    ① ALLOWED_TASKS 含 'captions'
    ② build_remote_run_command('captions', ...) 产出的是 python -m pipeline.vindex captions ...
       而非 python -m pipeline.captions。
    """
    assert "captions" in cloud.ALLOWED_TASKS, "ALLOWED_TASKS 必须包含 captions"
    cmd = cloud.build_remote_run_command(
        task="captions",
        ep_rel_path="data/episodes/EGOIST 03",
        remote_root="/root/anime-video-agent",
        extra_args="EGOIST--patch SP01 --batch 2",
    )
    assert "pipeline.vindex captions" in cmd, "captions 任务必须调用 pipeline.vindex captions"
    assert "pipeline.captions" not in cmd, "不可拼出不存在的 pipeline.captions 模块"
    assert "'data/episodes/EGOIST 03/04-patch/shots'" in cmd or "data/episodes/EGOIST\\ 03/04-patch/shots" in cmd
    assert "--shots-dir" in cmd and "--frames-dir" in cmd and "--out-dir" in cmd


def test_remote_active_tasks_and_status_display(monkeypatch, capsys):
    """Spec §4.3 r10：活跃任务提取与 cmd_status 展示。"""
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda h: True)

    class DummyRes:
        returncode = 0
        stdout = "ava-captions: 1 windows (created Mon)\nother-sess: 1 windows\nava-tts: 1 windows\n"
        stderr = ""

    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: DummyRes())
    tasks = cloud.remote_active_tasks()
    assert tasks == ["ava-captions", "ava-tts"]

    cloud.cmd_status(argparse.Namespace())
    out = capsys.readouterr().out
    assert "活跃后台任务" in out and "ava-captions" in out


def test_cmd_pull_unreachable_direct_fail(monkeypatch, tmp_path):
    """Spec §4.3 三态可辨 ①：实例不可达/关机时直接 FAIL，不降级为未发现产物。"""
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (tmp_path, "data/episodes/x"))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda h: False)

    with pytest.raises(SystemExit, match="实例不可达/已关机"):
        cloud.cmd_pull(argparse.Namespace(target="x"))



# ---------------------------------------------------------------------------
# 上行余量 pre-flight（Spec §4.6：判据必须落在系统盘，而不是数据盘）
# ---------------------------------------------------------------------------


class TestUploadCapacity:
    """纯函数：上行体积 vs 远端余量三态判定。"""

    def test_余量充足放行(self):
        verdict, detail = cloud.evaluate_upload_capacity(600 * 1024**2, "12")
        assert verdict == "ok"
        assert "1.17GB" in detail and "12.0GB" in detail

    def test_余量不足拦下(self):
        # 550MB 全季帧 / 系统盘只剩 0.5GB —— 正是「doctor 说数据盘充足、
        # 系统盘却在涨」那个盲区对应的场景
        verdict, detail = cloud.evaluate_upload_capacity(550 * 1024**2, "0.5")
        assert verdict == "insufficient"
        assert "仅剩 0.5GB" in detail

    def test_刚好够也判不够(self):
        # 「刚好够」的语义：upload == avail 时 2× 系数必须判拦，
        # 因为 rsync --partial 的临时件会让峰值占用翻倍
        verdict, _ = cloud.evaluate_upload_capacity(1024**3, "1")
        assert verdict == "insufficient"

    def test_读不到余量是unknown不是不足(self):
        # 「不知道」≠「有危险」：不许假装知道，但也不许拿它当借口拦人
        for bad in ("", "   ", "N/A", None):
            verdict, _ = cloud.evaluate_upload_capacity(1024, bad)
            assert verdict == "unknown", f"{bad!r} 应判 unknown"

    def test_零字节上行永远放行(self):
        # 空清单不该因为远端余量读不到而被拦
        verdict, _ = cloud.evaluate_upload_capacity(0, "")
        assert verdict == "unknown" or verdict == "ok"


class TestSyncPairsBytes:
    """估算上行清单体积：文件取大小、目录递归累加。"""

    def test_文件与目录都算进(self, tmp_path):
        f = tmp_path / "a.md"
        f.write_bytes(b"x" * 1000)
        d = tmp_path / "frames"
        (d / "sub").mkdir(parents=True)
        (d / "f1.jpg").write_bytes(b"y" * 500)
        (d / "sub" / "f2.jpg").write_bytes(b"z" * 300)

        assert cloud.sync_pairs_bytes([(str(f), "remote/f")]) == 1000
        assert cloud.sync_pairs_bytes([(str(d) + "/", "remote/d")]) == 800
        assert cloud.sync_pairs_bytes([(str(f), "r"), (str(d) + "/", "r2")]) == 1800

    def test_清单为空返回零(self):
        assert cloud.sync_pairs_bytes([]) == 0


class TestPreflightGate:
    """接线测试：闸真的接在 cmd_push 的上行路径上。"""

    def _push_env(self, monkeypatch, tmp_path, df_out, *, pairs_bytes=550 * 1024**2,
                  rel_path="data/episodes/x"):
        _no_config(monkeypatch)
        monkeypatch.setattr(cloud, "resolve_episode_rel_path",
                            lambda t: (tmp_path, rel_path))
        ep = tmp_path / "02-script.md"
        ep.write_bytes(b"x")
        monkeypatch.setattr(cloud, "sync_pairs_bytes", lambda pairs: pairs_bytes)
        seen = {}

        class _Res:
            returncode = 0
            stdout = df_out
            stderr = ""

        def fake_ssh(cmd, **kw):
            seen.setdefault("cmds", []).append(cmd)
            return _Res()

        monkeypatch.setattr(cloud, "_ssh", fake_ssh)
        monkeypatch.setattr(cloud, "run_rsync", lambda s, d, **k: _Res())
        return seen

    def test_余量不足时拒绝上行(self, monkeypatch, tmp_path):
        seen = self._push_env(monkeypatch, tmp_path, "0.5")
        with pytest.raises(SystemExit) as exc:
            cloud.cmd_push(argparse.Namespace(target="x"))
        msg = str(exc.value)
        assert "远端目标盘余量不足，拒绝上行" in msg
        assert "系统盘" in msg, "报错必须点明上行落在系统盘（这是闸存在的理由）"
        assert "改道数据盘" in msg and "caption-frames" in msg, "两条修法都要给"
        # 拦在 rsync 之前：不许先传一半才发现
        assert not any("rsync" in c for c in seen.get("cmds", []))

    def test_余量充足时放行(self, monkeypatch, tmp_path, capsys):
        self._push_env(monkeypatch, tmp_path, "20")
        rc = cloud.cmd_push(argparse.Namespace(target="x"))
        assert rc == 0
        assert "远端余量充足" in capsys.readouterr().out

    def test_余量读不到时WARN放行(self, monkeypatch, tmp_path, capsys):
        self._push_env(monkeypatch, tmp_path, "")
        rc = cloud.cmd_push(argparse.Namespace(target="x"))
        assert rc == 0
        assert "无法确认远端余量" in capsys.readouterr().err

    def test_mkdir路径过引号防空格中文(self, monkeypatch, tmp_path):
        # 期目录名含空格与中文时，裸插值会让远端 shell 在空格处断开
        # （B7-r5 同族）。用真含空格的 rel_path 考它——无特殊字符时
        # shlex.quote 本就不加引号，那不是漏网。
        seen = self._push_env(monkeypatch, tmp_path, "20",
                              rel_path="data/episodes/EGOIST 三期")
        cloud.cmd_push(argparse.Namespace(target="x"))
        mkdir_cmds = [c for c in seen["cmds"] if c.startswith("mkdir -p")]
        assert mkdir_cmds, "必须下发 mkdir"
        assert "'" in mkdir_cmds[0], f"含空格的路径未经 shlex.quote: {mkdir_cmds[0]}"


# ---------------------------------------------------------------------------
# 9. D102 实例用完即弃：connect / ssh_config / 模型软链 / 租机提示 / 按型号记账
# ---------------------------------------------------------------------------

import json
import os
import subprocess as _sp
import time as _time

REAL_LOGIN = "ssh -p 34557 root@connect.weste.seetacloud.com"
REAL_CONN = {"server": "connect.weste.seetacloud.com", "port": 34557, "user": "root"}


@pytest.mark.parametrize("text", [
    REAL_LOGIN,
    "  ssh   -p   34557    root@connect.weste.seetacloud.com  ",
    "ssh -o StrictHostKeyChecking=no -p 34557 root@connect.weste.seetacloud.com",
    "ssh -p34557 root@connect.weste.seetacloud.com",
    "ssh -l root -p 34557 connect.weste.seetacloud.com",
    "ssh -p 34557 -o ServerAliveInterval=30 root@connect.weste.seetacloud.com",
])
def test_connect解析控制台登录指令及变体(text):
    """控制台原样格式与常见变体（多空格、夹 -o、-p 连写、-l 给用户）都解析成同一组三项。"""
    assert cloud.parse_login_command(text) == REAL_CONN


@pytest.mark.parametrize("text,needle", [
    ("ssh root@connect.weste.seetacloud.com", "缺 port"),           # 缺端口：不补 22
    ("ssh -p 34557 connect.weste.seetacloud.com", "缺 user"),
    ("ssh -p 34557", "恰好一个"),
    ("ssh -p 34557 root@a.com b.com", "恰好一个"),
    ("scp -P 34557 root@a.com", "以 ssh 开头"),
    ("ssh -p 99999 root@a.com", "端口不合法"),
    ("ssh -p 34557 root@a.com;touch${IFS}x", "主机名"),           # 落进 ssh_config 的字符必须干净
    ("ssh -p 34557 'ro ot'@a.com", "用户名"),
    ("ssh -p", "缺值"),
])
def test_connect解析不出就报错并列出认出的部分(text, needle):
    with pytest.raises(ValueError) as ei:
        cloud.parse_login_command(text)
    assert needle in str(ei.value)


def test_connect缺端口时列出已认出的主机与用户():
    with pytest.raises(ValueError) as ei:
        cloud.parse_login_command("ssh root@connect.weste.seetacloud.com")
    assert "connect.weste.seetacloud.com" in str(ei.value) and "root" in str(ei.value)


def test_合并连接三项其余键原样保留():
    local = {"_note": "n", "ssh_host": "autodl", "instance_id": "i-1", "server": "old",
             "port": 1, "user": "u", "api_token": "TOKEN-xyz"}
    out = cloud.merge_local_connection(local, REAL_CONN)
    assert list(out) == list(local), "键顺序不许变"
    assert out["api_token"] == "TOKEN-xyz" and out["instance_id"] == "i-1"
    assert (out["server"], out["port"], out["user"]) == ("connect.weste.seetacloud.com", 34557, "root")
    assert local["server"] == "old", "不许原地改入参"


def test_ssh_config内容(tmp_path):
    text = cloud.render_ssh_config("autodl", REAL_CONN, tmp_path / "known_hosts")
    lines = [ln.strip() for ln in text.splitlines()]
    assert "Host autodl" in lines and "HostName connect.weste.seetacloud.com" in lines
    assert "Port 34557" in lines and "User root" in lines
    assert "StrictHostKeyChecking accept-new" in lines
    assert f'UserKnownHostsFile "{tmp_path / "known_hosts"}"' in lines
    assert "ControlPath /tmp/ava-%i-cm-%C" in lines
    # Include 必须在 Match all 之后，且位于前段连接块与后段默认复用/心跳块之间：
    # 前段 HostName/Port/ControlPath 优先于 ~/.ssh/config；后段 ControlMaster/ServerAlive 允许用户覆写
    idx_inc = lines.index("Include ~/.ssh/config")
    assert lines[idx_inc - 1] == "Match all"
    assert lines.index("HostName connect.weste.seetacloud.com") < idx_inc
    assert lines.index("ControlMaster auto") > idx_inc
    assert lines.index(f"ControlPersist {cloud.SSH_CONTROL_PERSIST_S}") > idx_inc
    assert lines.index(f"ServerAliveInterval {cloud.SSH_SERVER_ALIVE_INTERVAL_S}") > idx_inc
    assert lines.index(f"ServerAliveCountMax {cloud.SSH_SERVER_ALIVE_COUNT_MAX}") > idx_inc


def test_ssh_config真实OpenSSH解析_默认复用保活且允许用户config覆写(tmp_path):
    """用真实 `ssh -F <cfg> -G` 验证 OpenSSH 先匹配优先语义、cloudflared 短保活与 UID 隔离 ControlPath。"""
    import shutil

    if not shutil.which("ssh"):
        pytest.skip("需要 ssh 客户端")
    user_empty = tmp_path / "empty_user_cfg"
    user_empty.write_text("", encoding="utf-8")
    user_override = tmp_path / "override_user_cfg"
    user_override.write_text("Host *\n    ControlMaster no\n    ServerAliveInterval 60\n", encoding="utf-8")

    # 1. AutoDL 直连：空用户配置生效默认复用 120s + 15s×3 心跳；用户配置可覆写 ControlMaster/ServerAlive
    raw_autodl = cloud.render_ssh_config("autodl", REAL_CONN, tmp_path / "known_hosts")
    cfg_default = tmp_path / "cfg_default"
    cfg_default.write_text(raw_autodl.replace("Include ~/.ssh/config", f"Include {user_empty}"), encoding="utf-8")
    g_def = _sp.run(["ssh", "-F", str(cfg_default), "-G", "autodl"], capture_output=True, text=True, check=True).stdout
    kv_def = dict(ln.split(" ", 1) for ln in g_def.splitlines() if " " in ln)
    assert kv_def["controlmaster"] == "auto"
    assert kv_def["controlpersist"] == str(cloud.SSH_CONTROL_PERSIST_S)
    assert kv_def["serveraliveinterval"] == str(cloud.SSH_SERVER_ALIVE_INTERVAL_S)
    assert kv_def["serveralivecountmax"] == str(cloud.SSH_SERVER_ALIVE_COUNT_MAX)
    assert kv_def["controlpath"].startswith(f"/tmp/ava-{os.getuid()}-cm-")
    assert len(kv_def["controlpath"]) + 17 < 104

    cfg_over = tmp_path / "cfg_over"
    cfg_over.write_text(raw_autodl.replace("Include ~/.ssh/config", f"Include {user_override}"), encoding="utf-8")
    g_ov = _sp.run(["ssh", "-F", str(cfg_over), "-G", "autodl"], capture_output=True, text=True, check=True).stdout
    kv_ov = dict(ln.split(" ", 1) for ln in g_ov.splitlines() if " " in ln)
    assert kv_ov["hostname"] == "connect.weste.seetacloud.com" and kv_ov["port"] == "34557"
    assert kv_ov["controlmaster"] == "false" and kv_ov["serveraliveinterval"] == "60"

    # 2. Colab cloudflared 隧道使用短保活
    raw_cf = cloud.render_ssh_config(
        "ava-colab",
        {"server": "abc.trycloudflare.com", "user": "root", "proxy_type": "cloudflared"},
        tmp_path / "known_hosts",
    )
    cfg_cf = tmp_path / "cfg_cf"
    cfg_cf.write_text(raw_cf.replace("Include ~/.ssh/config", f"Include {user_empty}"), encoding="utf-8")
    g_cf = _sp.run(["ssh", "-F", str(cfg_cf), "-G", "ava-colab"], capture_output=True, text=True, check=True).stdout
    kv_cf = dict(ln.split(" ", 1) for ln in g_cf.splitlines() if " " in ln)
    assert kv_cf["controlpersist"] == str(cloud.SSH_CLOUDFLARED_CONTROL_PERSIST_S)


def test_换机重连与关机主动拆除旧ControlMaster(monkeypatch, tmp_path):
    # 1. 同主机端口回收重装（existing_target == new_target）且已有 ssh_config → connect 必须主动 ssh -O exit
    local = {"ssh_host": "autodl", **REAL_CONN, "api_token": "T"}
    _cfg, data = _fake_connect_env(monkeypatch, tmp_path, local)
    scfg = data / "cloud" / "ssh_config"
    scfg.parent.mkdir(parents=True, exist_ok=True)
    scfg.write_text("Host autodl\n    HostName connect.weste.seetacloud.com\n", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run(argv, **kw):
        seen.append(argv)
        out = "LINKED\n" if argv and "readlink" in argv[-1] else ""
        return _sp.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(cloud.subprocess, "run", fake_run)
    rc = cloud.cmd_connect(argparse.Namespace(login=REAL_LOGIN))
    assert rc == 0
    assert any(cmd[0] == "ssh" and "-O" in cmd and "exit" in cmd for cmd in seen), (
        "已有 ssh_config 时换机重连必须主动 ssh -O exit 拆除旧 mux"
    )

    # 2. cmd_down 发出停机指令后也必须主动拆除旧 mux，避免后续 is_ssh_reachable 命中半开套接字
    seen.clear()
    sfile = data / "cloud" / "sessions" / "autodl_default.json"
    sfile.parent.mkdir(parents=True, exist_ok=True)
    sfile.write_text(json.dumps({"session": "s1", "provider": "autodl", "mode": "gpu", "up_epoch": 1.0}), encoding="utf-8")
    monkeypatch.setattr(cloud.time, "sleep", lambda _s: None)
    reach_iter = iter([True, False])
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host="autodl": next(reach_iter, False))
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **kw: _sp.CompletedProcess([cmd], 0, "", ""))
    rc_down = cloud.cmd_down(argparse.Namespace(rate=None, force=True, provider="autodl", slot="default"))
    assert rc_down == 0
    assert any(cmd[0] == "ssh" and "-O" in cmd and "exit" in cmd for cmd in seen), (
        "down 停机后必须主动 ssh -O exit 拆除旧 ControlMaster"
    )


def _fake_connect_env(monkeypatch, tmp_path, local: dict | None):
    cfg = tmp_path / "config"
    data = tmp_path / "data"
    cfg.mkdir()
    data.mkdir()
    if local is not None:
        (cfg / "cloud.local.json").write_text(json.dumps(local), encoding="utf-8")
    (cfg / "cloud.json").write_text(json.dumps({"fs_models": "/root/autodl-fs/models"}), encoding="utf-8")
    monkeypatch.setattr(cloud.paths, "CONFIG", cfg)
    monkeypatch.setattr(cloud.paths, "DATA", data)
    monkeypatch.setattr(cloud.paths, "require_data", lambda: data)
    return cfg, data


def test_cmd_connect写三项生成ssh_config且不回显token(monkeypatch, tmp_path, capsys):
    local = {"ssh_host": "autodl", "server": "old.host", "port": 1, "user": "x", "api_token": "TOKEN-secret-123"}
    cfg, data = _fake_connect_env(monkeypatch, tmp_path, local)
    seen: list[list[str]] = []

    def fake_run(argv, **kw):
        seen.append(argv)
        out = "LINKED\n" if "readlink" in argv[-1] else ""
        return _sp.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(cloud.subprocess, "run", fake_run)
    rc = cloud.cmd_connect(argparse.Namespace(login=REAL_LOGIN))
    assert rc == 0
    got = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))
    assert got == {**local, **REAL_CONN}
    conf = (data / "cloud" / "ssh_config").read_text(encoding="utf-8")
    assert "HostName connect.weste.seetacloud.com" in conf and "Port 34557" in conf
    # 生成之后的 ssh 调用都带 -F 指向它（验连通与建软链两次）
    ssh_calls = [a for a in seen if a[0] == "ssh"]
    assert len(ssh_calls) == 2 and all(a[1:3] == ["-F", str(data / "cloud" / "ssh_config")] for a in ssh_calls)
    out = capsys.readouterr()
    assert "TOKEN-secret-123" not in out.out + out.err
    assert "root@connect.weste.seetacloud.com:34557" in out.out


def test_cmd_connect解析失败不写任何文件(monkeypatch, tmp_path):
    local = {"server": "old.host", "port": 1, "user": "x", "api_token": "T"}
    cfg, data = _fake_connect_env(monkeypatch, tmp_path, local)
    before = (cfg / "cloud.local.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit) as ei:
        cloud.cmd_connect(argparse.Namespace(login="ssh root@h.com"))
    assert "缺 port" in str(ei.value)
    assert (cfg / "cloud.local.json").read_text(encoding="utf-8") == before
    assert not (data / "cloud" / "ssh_config").exists()


def test_cmd_connect连不上返回1但连接信息已写(monkeypatch, tmp_path):
    """实例刚开机常常还没起来：写入保留（人贴的就是这台），返回 1 让人过会儿再连。"""
    cfg, data = _fake_connect_env(monkeypatch, tmp_path, {"api_token": "T"})
    monkeypatch.setattr(cloud.subprocess, "run", lambda argv, **kw: _sp.CompletedProcess(argv, 255, "", ""))
    assert cloud.cmd_connect(argparse.Namespace(login=REAL_LOGIN)) == 1
    assert json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))["port"] == 34557


def test_connect作废同一主机端口的旧主机密钥(monkeypatch, tmp_path):
    """端口会被回收给别的实例：connect 时只删这个 [主机]:端口 的旧密钥，别的条目不动（真跑 ssh-keygen）。"""
    monkeypatch.setattr(cloud, "known_hosts_file", lambda: tmp_path / "known_hosts")
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    (tmp_path / "known_hosts").write_text(
        f"[connect.weste.seetacloud.com]:34557 {key}\n[connect.weste.seetacloud.com]:40000 {key}\n",
        encoding="utf-8")
    cloud.forget_known_host(REAL_CONN)
    left = (tmp_path / "known_hosts").read_text(encoding="utf-8")
    assert ":34557" not in left and ":40000" in left


def test_ssh_base有配置文件才带F(monkeypatch, tmp_path):
    f = tmp_path / "ssh_config"
    monkeypatch.setattr(cloud, "ssh_config_file", lambda: f)
    assert cloud.ssh_base() == ["ssh"], "文件不存在时退回旧行为（~/.ssh/config 的别名）"
    f.write_text("Host autodl\n", encoding="utf-8")
    assert cloud.ssh_base() == ["ssh", "-F", str(f)]


def test_ssh与rsync与attach都带F(monkeypatch, tmp_path):
    d = tmp_path / "with space"
    d.mkdir()
    f = d / "ssh_config"
    f.write_text("Host autodl\n", encoding="utf-8")
    monkeypatch.setattr(cloud, "ssh_config_file", lambda: f)
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({}, {}))
    runs: list[list[str]] = []
    monkeypatch.setattr(cloud.subprocess, "run",
                        lambda argv, **kw: runs.append(argv) or _sp.CompletedProcess(argv, 0, "", ""))
    calls: list[list[str]] = []
    monkeypatch.setattr(cloud.subprocess, "call", lambda argv, **kw: calls.append(argv) or 0)

    cloud._ssh("true")
    assert runs[-1][:3] == ["ssh", "-F", str(f)]
    cloud.run_rsync("a", "autodl:b")
    e = runs[-1][runs[-1].index("-e") + 1]
    assert e == f"ssh -F '{f}'", "路径带空格必须加引号，rsync 才不会拆开"
    cloud.cmd_attach(argparse.Namespace(session="ava-tts"))
    cloud.cmd_logs(argparse.Namespace(session="ava-tts", lines=5, follow=True))
    assert all(c[:3] == ["ssh", "-F", str(f)] for c in calls) and len(calls) == 2


def test_up连不上时打印租机四项(monkeypatch, capsys):
    _no_config(monkeypatch)
    cfg = {"region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, {}))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    with pytest.raises(SystemExit):
        cloud.cmd_up(argparse.Namespace(mode="gpu", timeout=0, episode=None))
    out = capsys.readouterr().out
    assert "西北B区" in out and "显存" in out and "CUDA：≥ 12.8" in out
    assert "ava-py312-torch28-cu128-20261015" in out and "cloud connect" in out


def test_has_valid_active_session_for_target():
    tgt = "root@connect.weste.seetacloud.com:34557"
    assert cloud.has_valid_active_session_for_target({"session": "s1", "target": tgt}, tgt) is True
    assert cloud.has_valid_active_session_for_target({"session": "s1"}, tgt) is True
    assert cloud.has_valid_active_session_for_target({"session": "s1", "target": tgt}, None) is False
    assert cloud.has_valid_active_session_for_target({"session": "s1", "target": "root@other:1"}, tgt) is False
    assert cloud.has_valid_active_session_for_target({"target": tgt}, tgt) is False
    assert cloud.has_valid_active_session_for_target(None, tgt) is False
    assert cloud.has_valid_active_session_for_target(["broken"], tgt) is False


def test_should_fast_fail_unreachable_up():
    assert cloud.should_fast_fail_unreachable_up("autodl", has_active_session=False) is True
    assert cloud.should_fast_fail_unreachable_up("autodl", has_active_session=True) is False
    assert cloud.should_fast_fail_unreachable_up(
        "autodl", has_active_session=False, explicit_timeout=True, timeout=60
    ) is False
    assert cloud.should_fast_fail_unreachable_up(
        "autodl", has_active_session=False, explicit_timeout=True, timeout=0
    ) is True
    assert cloud.should_fast_fail_unreachable_up("colab", has_active_session=False) is False
    assert cloud.should_fast_fail_unreachable_up("colab", has_active_session=True) is False
    assert cloud.should_fast_fail_unreachable_up("colab-drive", has_active_session=False) is False


def test_up_autodl_无活跃会话离线时快速失败不轮询(monkeypatch, capsys):
    _no_config(monkeypatch)
    cfg = {"provider": "autodl", "region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}

    # A. 未配置 target：只探 1 次 SSH，0 次 sleep，立刻快速失败
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, {}))
    probes: list[str] = []
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: probes.append(host) or False)

    def no_sleep(_sec):
        raise AssertionError("未配置目标的 AutoDL 离线时不应 sleep 或轮询")

    monkeypatch.setattr(cloud.time, "sleep", no_sleep)
    with pytest.raises(SystemExit) as ei:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl"]))
    out = capsys.readouterr().out
    assert len(probes) == 1
    assert "西北B区" in out and "cloud connect --provider autodl" in out and "--provider colab" in out
    assert "轮询等待" not in out
    assert "--provider autodl" in str(ei.value) and "--provider colab" in str(ei.value)

    # B. 已配置 target（例如刚 connect 完但实例离线）：只做 1 次 2s 退避复探（共 2 次探测），不进入 5s 轮询
    local_cfg = {"profiles": {"autodl": {"server": "connect.weste.seetacloud.com", "port": 34557, "user": "root"}}}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, local_cfg))
    probes2: list[str] = []
    sleeps2: list[float] = []
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: probes2.append(host) or False)
    monkeypatch.setattr(cloud.time, "sleep", lambda s: sleeps2.append(s))
    with pytest.raises(SystemExit) as ei2:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl"]))
    out2 = capsys.readouterr().out
    assert len(probes2) == 2
    assert sleeps2 == [2]
    assert "轮询等待" not in out2
    assert "root@connect.weste.seetacloud.com:34557" in str(ei2.value)
    assert "--timeout" in str(ei2.value) and "--provider autodl" in str(ei2.value)


def test_up_autodl_connect后单次抖动重试恢复不误杀(monkeypatch):
    _no_config(monkeypatch)
    cfg = {"provider": "autodl", "region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}
    local_cfg = {"profiles": {"autodl": {"server": "connect.weste.seetacloud.com", "port": 34557, "user": "root"}}}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, local_cfg))
    probes: list[str] = []
    sleeps: list[float] = []
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: (probes.append(host) or len(probes) >= 2))
    monkeypatch.setattr(cloud.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(cloud, "ensure_models_link", lambda host, c: True)
    monkeypatch.setattr(cloud, "remote_boot_epoch", lambda host, now: now - 60)

    def fake_ssh(cmd, host="autodl", check=False, timeout=None):
        if "nvidia-smi -L" in cmd:
            return _sp.CompletedProcess(["ssh"], 0, "GPU 0: RTX 4090\n", "")
        if "query-gpu" in cmd:
            return _sp.CompletedProcess(["ssh"], 0, "RTX 4090, 24564\n", "")
        return _sp.CompletedProcess(["ssh"], 0, "12345\n", "")

    monkeypatch.setattr(cloud, "_ssh", fake_ssh)
    rc = cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl"]))
    assert rc == 0
    assert len(probes) == 2
    assert sleeps == [2]


def test_up_autodl_显式timeout参数允许轮询等待(monkeypatch, capsys):
    _no_config(monkeypatch)
    cfg = {"provider": "autodl", "region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, {}))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    now = [1000.0]
    sleeps: list[float] = []
    monkeypatch.setattr(cloud.time, "time", lambda: now[0])

    def fake_sleep(sec):
        sleeps.append(sec)
        now[0] += sec

    monkeypatch.setattr(cloud.time, "sleep", fake_sleep)
    with pytest.raises(SystemExit) as ei:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl", "--timeout", "10"]))
    out = capsys.readouterr().out
    assert "轮询等待 SSH 可达中" in out
    assert sleeps == [5, 5]
    assert "未能成功连接" in str(ei.value)


def test_up_autodl_损坏与目标错配会话不得绕过快速失败(monkeypatch, capsys):
    _no_config(monkeypatch)
    cfg = {"provider": "autodl", "region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}
    local_cfg = {"profiles": {"autodl": {"server": "connect.weste.seetacloud.com", "port": 34557, "user": "root"}}}
    sfile = cloud.session_file_for("autodl", "default", migrate=False)
    sfile.parent.mkdir(parents=True, exist_ok=True)

    # 1. 损坏 JSON 会话文件
    sfile.write_text("{broken-json", encoding="utf-8")
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, local_cfg))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    sleeps: list[float] = []
    monkeypatch.setattr(cloud.time, "sleep", lambda s: sleeps.append(s))
    with pytest.raises(SystemExit) as ei:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl"]))
    cap = capsys.readouterr()
    assert "会话文件已损坏" in cap.err
    assert sleeps == [2]
    assert "轮询等待" not in cap.out
    assert "--provider autodl" in str(ei.value)

    # 2. target 错配的旧会话残留
    sfile.write_text(
        json.dumps({"session": "s-old", "provider": "autodl", "slot": "default", "target": "root@old.host:11111"}),
        encoding="utf-8",
    )
    sleeps.clear()
    with pytest.raises(SystemExit) as ei2:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl"]))
    cap2 = capsys.readouterr()
    assert sleeps == [2]
    assert "轮询等待" not in cap2.out
    assert "--provider autodl" in str(ei2.value)


def test_up_autodl_存在活跃会话离线时保留轮询且中途连通可恢复(monkeypatch, capsys):
    _no_config(monkeypatch)
    tgt = "root@connect.weste.seetacloud.com:34557"
    local_cfg = {"profiles": {"autodl": {"server": "connect.weste.seetacloud.com", "port": 34557, "user": "root"}}}
    sfile = cloud.session_file_for("autodl", "default", migrate=False)
    sfile.parent.mkdir(parents=True, exist_ok=True)
    sfile.write_text(
        json.dumps({
            "session": "s-existing",
            "provider": "autodl",
            "slot": "default",
            "target": tgt,
            "up": "10:00:00",
            "up_epoch": 950.0,
        }),
        encoding="utf-8",
    )
    cfg = {"provider": "autodl", "region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, local_cfg))

    # A. 一直不可达：初探 2s 重试 + 5s 轮询直到超时
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    now = [1000.0]
    sleeps: list[float] = []
    monkeypatch.setattr(cloud.time, "time", lambda: now[0])

    def fake_sleep(sec):
        sleeps.append(sec)
        now[0] += sec

    monkeypatch.setattr(cloud.time, "sleep", fake_sleep)
    # 故意不传 CLI --timeout（保持 _timeout_explicit=False），确保轮询只能由 has_active_session=True 触发
    args_a = cloud.build_parser().parse_args(["up", "--provider", "autodl"])
    assert not getattr(args_a, "_timeout_explicit", False)
    args_a.timeout = 10
    with pytest.raises(SystemExit) as ei:
        cloud.cmd_up(args_a)
    out = capsys.readouterr().out
    assert "轮询等待 SSH 可达中" in out
    assert sleeps == [2, 5, 5]
    assert "未能成功连接" in str(ei.value)

    # B. 前两次初探失败，进入轮询后恢复可达 → 返回 0 且沿用原会话
    probes: list[str] = []
    sleeps.clear()
    now[0] = 1000.0
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: (probes.append(host) or len(probes) >= 4))
    monkeypatch.setattr(cloud, "ensure_models_link", lambda host, c: True)
    monkeypatch.setattr(cloud, "remote_boot_epoch", lambda host, t: 900.0)

    def fake_ssh(cmd, host="autodl", check=False, timeout=None):
        if "nvidia-smi -L" in cmd:
            return _sp.CompletedProcess(["ssh"], 0, "GPU 0: RTX 4090\n", "")
        if "query-gpu" in cmd:
            return _sp.CompletedProcess(["ssh"], 0, "RTX 4090, 24564\n", "")
        return _sp.CompletedProcess(["ssh"], 0, "54321\n", "")

    monkeypatch.setattr(cloud, "_ssh", fake_ssh)
    args_b = cloud.build_parser().parse_args(["up", "--provider", "autodl"])
    assert not getattr(args_b, "_timeout_explicit", False)
    args_b.timeout = 15
    rc = cloud.cmd_up(args_b)
    assert rc == 0
    assert sleeps == [2, 5]
    saved = json.loads(sfile.read_text(encoding="utf-8"))
    assert saved["session"] == "s-existing"


def test_up_autodl_active_colab与非默认槽位报错带作用域参数及auto槽位释锁(monkeypatch):
    _no_config(monkeypatch)
    cfg = {"provider": "autodl", "region": "西北B区", "image": "ava-py312-torch28-cu128-20261015"}
    local_colab = {"active_provider": "colab"}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, local_colab))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)

    # 1. active_provider=colab + slot=gpu2 报错必须带 --provider autodl --slot gpu2
    with pytest.raises(SystemExit) as ei:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl", "--slot", "gpu2"]))
    msg = str(ei.value)
    assert "--provider autodl --slot gpu2" in msg

    # 2. --slot auto 在 default 占位后自动分到 gpu2，快速失败后必须带 --slot gpu2 且释放 .alloc_*.lock
    default_sfile = cloud.session_file_for("autodl", "default", migrate=False)
    default_sfile.parent.mkdir(parents=True, exist_ok=True)
    default_sfile.write_text(json.dumps({"session": "s-busy", "provider": "autodl", "slot": "default"}), encoding="utf-8")
    with pytest.raises(SystemExit) as ei_auto:
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl", "--slot", "auto"]))
    assert "--provider autodl --slot gpu2" in str(ei_auto.value)
    assert list((cloud.paths.DATA / "cloud").glob(".alloc_*.lock")) == []

    # 3. --slot auto 拿到锁后（第 3 次 load_cloud_config）抛异常时，finally 仍必须清理 .alloc_*.lock（P2-2）
    calls = [0]
    locks_at_failure: list[Path] = []

    def fail_after_lock_acquired(*a, **k):
        calls[0] += 1
        # 第 1 次在 _cloud_context，第 2 次在 _reserve_auto_slot 内部，第 3 次在拿到 alloc_lock 后的重读
        if calls[0] <= 2:
            return (cfg, local_colab)
        locks_at_failure.extend((cloud.paths.DATA / "cloud").glob(".alloc_*.lock"))
        raise RuntimeError("boom during reload")

    monkeypatch.setattr(cloud, "load_cloud_config", fail_after_lock_acquired)
    with pytest.raises(RuntimeError, match="boom during reload"):
        cloud.cmd_up(cloud.build_parser().parse_args(["up", "--provider", "autodl", "--slot", "auto"]))
    assert calls[0] == 3
    assert len(locks_at_failure) == 1, "抛错瞬间必须已存在真实的 .alloc_*.lock 文件"
    assert list((cloud.paths.DATA / "cloud").glob(".alloc_*.lock")) == []


def _bash(script: str) -> str:
    return _sp.run(["bash", "-c", script], capture_output=True, text=True, check=False).stdout.strip()


def test_模型软链脚本六种情形(tmp_path):
    """真跑脚本：建、幂等、改指、实体目录不动、文件存储缺、同名文件。"""
    fs = tmp_path / "autodl-fs" / "models"
    tmp = tmp_path / "autodl-tmp" / "models"
    fs.mkdir(parents=True)
    script = cloud.models_link_script(str(fs), str(tmp))
    assert _bash(script) == "LINKED" and tmp.is_symlink() and Path(os.readlink(tmp)) == fs
    assert _bash(script) == "ALREADY"
    tmp.unlink()
    other = tmp_path / "other"
    other.mkdir()
    tmp.symlink_to(other)
    assert _bash(script) == "RELINKED" and Path(os.readlink(tmp)) == fs
    tmp.unlink()
    tmp.mkdir()
    (tmp / "keep").write_text("x")
    assert _bash(script) == "REALDIR" and (tmp / "keep").exists() and not (tmp / "models").exists()
    (tmp / "keep").unlink()
    tmp.rmdir()
    tmp.write_text("x")
    assert _bash(script) == "CONFLICT"
    tmp.unlink()
    fs.rmdir()
    assert _bash(script) == "NOFS" and not tmp.exists()


def test_模型软链只读版不动远端(tmp_path):
    fs = tmp_path / "fs"
    tmp = tmp_path / "tmp" / "models"
    fs.mkdir()
    ro = cloud.models_link_script(str(fs), str(tmp), create=False)
    assert _bash(ro) == "MISSING" and not tmp.exists() and not tmp.is_symlink()
    tmp.parent.mkdir()
    tmp.symlink_to(tmp_path)
    assert _bash(ro) == "ELSEWHERE" and Path(os.readlink(tmp)) == tmp_path


@pytest.mark.parametrize("word,tag,ok", [
    ("ALREADY", "OK", True), ("LINKED", "OK", True), ("RELINKED", "OK", True),
    ("REALDIR", "INFO", True), ("NOFS", "FAIL", False), ("CONFLICT", "FAIL", False),
    ("MISSING", "FAIL", False), ("ELSEWHERE", "FAIL", False), ("", "FAIL", False),
])
def test_模型软链结论解读(word, tag, ok):
    t, _desc, passed = cloud.evaluate_models_link(word + "\n", "/fs", "/tmp/models")
    assert (t, passed) == (tag, ok)


def _remote_manifest(stale: bool = False) -> str:
    m = cloud.code_manifest(cloud.paths.ROOT)
    if stale:
        m["pipeline/vindex.py"] = "0" * 64
        m.pop("pipeline/shots.py")
    return json.dumps(m)


def _doctor_fake(gpu="NVIDIA vGPU-32GB, 32760", mount="MOUNTED", link="ALREADY", code_stale=False):
    def fake(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        if cmd == "true":
            out = ""
        elif ".ava_code_manifest.py" in cmd:
            out = _remote_manifest(code_stale)
        elif cmd.startswith("nvidia-smi"):
            out = gpu
        elif "git rev-parse" in cmd:
            out = "abc1234"
        elif "import torch" in cmd:
            out = "2.8.0___True"
        elif cmd.startswith("df "):
            out = "40"
        elif cmd == cloud.FS_MOUNT_CHECK_CMD:
            out = mount
        elif "readlink" in cmd:
            assert "ln -s" not in cmd, "doctor 只读，不许建软链"
            out = link
        else:
            raise AssertionError(f"未预期的远端命令: {cmd}")
        return _sp.CompletedProcess(cmd, 0, out + "\n", "")
    return fake


@pytest.mark.parametrize("kw,rc,needle", [
    ({}, 0, "OK    [FS]"),
    ({"mount": "NOT_MOUNTED"}, 1, "FAIL  [FS]"),
    ({"link": "MISSING"}, 1, "FAIL  [LINK]"),
    ({"link": "REALDIR"}, 0, "INFO  [LINK]"),
    ({"gpu": "NVIDIA GeForce RTX 4080, 16376"}, 0, "INFO  [GPU] NVIDIA GeForce RTX 4080"),
    ({}, 0, "OK    [CODE] 远端代码与本地一致"),
    ({"code_stale": True}, 1, "FAIL  [CODE] 远端代码与本地不一致：缺 1 个、内容不同 1 个"),
])
def test_doctor三项新检查(monkeypatch, capsys, kw, rc, needle):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"models": {}}, {}))
    monkeypatch.setattr(cloud, "_ssh", _doctor_fake(**kw))
    assert cloud.cmd_doctor(argparse.Namespace()) == rc
    assert needle in capsys.readouterr().out


@pytest.mark.parametrize("name,rate,est", [
    ("NVIDIA vGPU-32GB", 1.58, False),
    ("nvidia vgpu-32gb", 1.58, False),               # 大小写不同
    ("NVIDIA GeForce RTX 4090D", 1.9, False),        # 多个键命中取最长：4090D 不被 4090 抢走
    ("NVIDIA GeForce RTX 4090", 1.6, False),
    ("NVIDIA H800", 2.4, True),                      # 表里没有 → 兜底单价，标估算
    (None, 2.4, True),
])
def test_按型号查单价(name, rate, est):
    rates = {"_note": "x", "vGPU-32GB": 1.58, "RTX 4090": 1.6, "RTX 4090D": 1.9}
    assert cloud.lookup_gpu_rate(name, rates, 2.4) == (rate, est)


def test_会话单价分来源():
    """D108：只有人报的单价可信；按型号查到的参考价、兜底价都标估算。"""
    cfg = {"cardless_rate_cny": 0.1, "hourly_rate_cny": 2.4, "gpu_rates_cny": {"vGPU-32GB": 1.58}}
    assert cloud.session_rate(cfg, "cardless", "NVIDIA vGPU-32GB") == (0.1, None)
    assert cloud.session_rate(cfg, "gpu", "NVIDIA GeForce RTX 4080 SUPER", 1.58) == (1.58, None)
    rate, note = cloud.session_rate(cfg, "gpu", "NVIDIA vGPU-32GB")
    assert rate == 1.58 and "单价估算" in note and "参考价" in note
    rate, note = cloud.session_rate(cfg, "gpu", "NVIDIA GeForce RTX 4080 SUPER")
    assert rate == 2.4 and "查不到" in note
    rate, note = cloud.session_rate(cfg, "unknown", None)
    assert rate == 2.4 and note, "模式不可知取带卡价"


@pytest.mark.parametrize("v", [0, -1, 51, 158])
def test_人报单价不合理就拒(v):
    with pytest.raises(SystemExit, match="不像按量时价"):
        cloud.check_rate(v)


def _down_once(monkeypatch, tmp_path, session: dict, rate_arg=None) -> dict:
    _no_config(monkeypatch)
    cfg = {"hourly_rate_cny": 2.4, "gpu_rates_cny": {"vGPU-32GB": 1.58}}
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: (cfg, {}))
    sfile = tmp_path / "active_session.json"
    sfile.write_text(json.dumps({"session": "s1", "mode": "gpu", "up": "10:00:00",
                                 "up_epoch": _time.time() - 3600, "tasks": ["tts"], "episode": None,
                                 **session}), encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: sfile)
    monkeypatch.setattr(cloud, "get_ledger_file", lambda: ledger)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    assert cloud.cmd_down(argparse.Namespace(force=False, rate=rate_arg)) == 0
    return json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])


@pytest.mark.parametrize("session,rate_arg,rate,estimated", [
    ({"gpu": "NVIDIA GeForce RTX 4080 SUPER", "rate_cny": 1.58}, None, 1.58, False),   # 10-17 那台：up 时报了
    ({"gpu": "NVIDIA GeForce RTX 4080 SUPER"}, 1.58, 1.58, False),                     # 结算时补报
    ({"gpu": "NVIDIA GeForce RTX 4080 SUPER", "rate_cny": 2.0}, 1.58, 1.58, False),    # 补报的优先
    ({"gpu": "NVIDIA vGPU-32GB"}, None, 1.58, True),                                   # 只查到参考价：估算
    ({"gpu": "NVIDIA GeForce RTX 4080 SUPER"}, None, 2.4, True),                       # 什么都没有：兜底估算
])
def test_down账本记型号与单价(monkeypatch, tmp_path, session, rate_arg, rate, estimated):
    entry = _down_once(monkeypatch, tmp_path, session, rate_arg)
    assert entry["gpu"] == session["gpu"] and entry["rate_cny"] == rate
    assert abs(entry["cny"] - rate) < 0.01, "一小时就是一个单价"
    assert ("单价估算" in entry.get("note", "")) is estimated


def test_up把型号写进会话文件并建软链(monkeypatch, tmp_path, capsys):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    sfile = tmp_path / "active_session.json"
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: sfile)
    seen: list[str] = []

    def fake(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        seen.append(cmd)
        if cmd == "nvidia-smi -L":
            out = "GPU 0: NVIDIA vGPU-32GB"
        elif cmd == cloud.GPU_QUERY_CMD:
            out = "NVIDIA vGPU-32GB, 32760"
        elif "readlink" in cmd:
            out = "LINKED"
        else:
            out = "4321"  # watchdog 部署回 pid
        return _sp.CompletedProcess(cmd, 0, out + "\n", "")

    monkeypatch.setattr(cloud, "_ssh", fake)
    assert cloud.cmd_up(argparse.Namespace(mode="gpu", timeout=0, episode=None, rate=1.58)) == 0
    data = json.loads(sfile.read_text(encoding="utf-8"))
    assert data["gpu"] == "NVIDIA vGPU-32GB" and data["gpu_mem_mib"] == 32760
    assert data["rate_cny"] == 1.58 and "人报" in data["rate_source"]
    assert any("ln -s" in c for c in seen), "up 要建软链（connect 之外的第二个入口）"

    sfile.unlink()
    assert cloud.cmd_up(argparse.Namespace(mode="gpu", timeout=0, episode=None, rate=None)) == 0
    assert "rate_cny" not in json.loads(sfile.read_text(encoding="utf-8"))
    assert "没报单价" in capsys.readouterr().err


def _fake_up_ssh(gpu: bool, uptime: str = "4321.0 100.0"):
    def fake(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        if cmd == "nvidia-smi -L":
            return _sp.CompletedProcess(cmd, 0 if gpu else 9, "GPU 0: NVIDIA GeForce RTX 4080\n", "")
        if cmd == cloud.GPU_QUERY_CMD:
            return _sp.CompletedProcess(cmd, 0, "NVIDIA GeForce RTX 4080, 32760\n", "")
        if cmd == "cat /proc/uptime":
            return _sp.CompletedProcess(cmd, 0, uptime + "\n", "")
        return _sp.CompletedProcess(cmd, 0, ("LINKED" if "readlink" in cmd else "4321") + "\n", "")
    return fake


@pytest.mark.parametrize("declared,gpu,kept", [
    (None, True, True),          # 2026-10-17 原样：up --rate 不带 --mode，实测带卡 → 记
    ("gpu", True, True),
    ("cardless", True, False),   # 明确声明了别的模式：这个价可能不是这台的，不记
    (None, False, False),        # 无卡是平台固定价
])
def test_up单价跟实测模式走_D108(monkeypatch, tmp_path, capsys, declared, gpu, kept):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    sfile = tmp_path / "active_session.json"
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: sfile)
    monkeypatch.setattr(cloud, "_ssh", _fake_up_ssh(gpu))
    args = cloud.build_parser().parse_args(["up", "--rate", "2.78"] + (["--mode", declared] if declared else []))
    assert cloud.cmd_up(args) == 0
    data = json.loads(sfile.read_text(encoding="utf-8"))
    assert data["mode"] == ("gpu" if gpu else "cardless")
    assert (data.get("rate_cny") == 2.78) is kept
    assert ("mode_corrected" in data) is (declared is not None and declared != data["mode"])


def test_resumable_session_D128():
    prev = {"session": "s", "up_epoch": 1000.0, "target": "root@h:1"}
    assert cloud.resumable_session(prev, "root@h:1", 900.0)                 # 会话开始前就开着机
    assert cloud.resumable_session(prev, "root@h:1", 1020.0)                # ssh 往返几秒的误差
    assert not cloud.resumable_session(prev, "root@h:1", 1400.0)            # 会话开始后重启过
    assert not cloud.resumable_session(prev, "root@h:2", 900.0)             # 换了一台
    assert not cloud.resumable_session(prev, "root@h:1", None)              # uptime 读不出
    assert not cloud.resumable_session({"session": "s", "target": "root@h:1"}, "root@h:1", 900.0)
    assert not cloud.resumable_session(None, "root@h:1", 900.0)
    assert cloud.connection_target({"server": "h", "port": 1}) == "root@h:1"
    assert cloud.connection_target({}) is None


def test_同一次开机再跑up沿用会话与单价_D128(monkeypatch, tmp_path, capsys):
    """2026-10-20：up --rate 1.58 开出 091844，一分钟后又一次不带 --rate 的 up 开出 091944，结算回退 2.4。"""
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "load_cloud_config",
                        lambda *a, **k: ({}, {"server": "connect.westb.seetacloud.com", "port": 51175}))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    sfile = tmp_path / "active_session.json"
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: sfile)
    monkeypatch.setattr(cloud, "_ssh", _fake_up_ssh(True, uptime="50.0 10.0"))
    clock = [1_000_000.0]
    monkeypatch.setattr(cloud.time, "time", lambda: clock[0])
    assert cloud.cmd_up(cloud.build_parser().parse_args(["up", "--rate", "1.58"])) == 0
    first = json.loads(sfile.read_text(encoding="utf-8"))
    sfile.write_text(json.dumps({**first, "tasks": ["captions"]}), encoding="utf-8")

    clock[0] += 60
    monkeypatch.setattr(cloud, "_ssh", _fake_up_ssh(True, uptime="110.0 10.0"))  # 同一次开机
    assert cloud.cmd_up(cloud.build_parser().parse_args(["up"])) == 0
    again = json.loads(sfile.read_text(encoding="utf-8"))
    assert again["session"] == first["session"] and again["up_epoch"] == first["up_epoch"]
    assert again["rate_cny"] == 1.58 and again["tasks"] == ["captions"]
    assert "没报单价" not in capsys.readouterr().err

    clock[0] += 600
    monkeypatch.setattr(cloud, "_ssh", _fake_up_ssh(True, uptime="20.0 10.0"))   # 重启过
    assert cloud.cmd_up(cloud.build_parser().parse_args(["up"])) == 0
    fresh = json.loads(sfile.read_text(encoding="utf-8"))
    assert fresh["up_epoch"] == clock[0] and "rate_cny" not in fresh and fresh["tasks"] == []
    assert "没有 down 结算就被替换" in capsys.readouterr().err


def test_parse_gpu_query():
    assert cloud.parse_gpu_query("NVIDIA vGPU-32GB, 32760\n") == ("NVIDIA vGPU-32GB", 32760.0)
    assert cloud.parse_gpu_query("49152\n") == (None, 49152.0)
    assert cloud.parse_gpu_query("") == (None, None)
    assert cloud.parse_gpu_query("garbage") == (None, None)


def test_connect进白名单且逐条人审():
    """Code Freeze 第 ④ 条例外：写 config/，每次弹卡、不开放「本会话都批准」（与另三条同一口径）。"""
    from pipeline.agent.session import CLOUD_CARD_SUBCOMMANDS, CONFIG_WRITE_COMMANDS
    from pipeline.agent.tools import ASSET_COMMANDS, HUMAN_GATED_COMMANDS, validate_pipeline_command

    assert "connect" in ASSET_COMMANDS["cloud"]
    assert ("cloud", "connect") in CONFIG_WRITE_COMMANDS <= HUMAN_GATED_COMMANDS
    assert "connect" not in CLOUD_CARD_SUBCOMMANDS, "放进去就会被当成可「本会话都批准」的计费卡"
    ok, msg, argv = validate_pipeline_command(f'python -m pipeline.cloud connect "{REAL_LOGIN}"')
    assert ok, msg
    assert argv[-2:] == ["connect", REAL_LOGIN]


def test_bash跑connect也弹卡():
    from pipeline.agent.status_card import bash_danger_tags

    assert "[须人审的流水线命令]" in bash_danger_tags(f'python -m pipeline.cloud connect "{REAL_LOGIN}"')


# ---------- D107：远端代码一致性 ----------


def test_代码清单本地与远端脚本同一算法(tmp_path):
    """远端跑的是同一段脚本：真起一个子进程跑它，结果必须与本地 code_manifest 逐键相等。"""
    root = tmp_path / "repo"
    (root / "pipeline" / "agent").mkdir(parents=True)
    (root / "pipeline" / "__pycache__").mkdir()
    (root / "config" / "agent").mkdir(parents=True)
    (root / "pipeline" / "a.py").write_text("x = 1\n")
    (root / "pipeline" / "agent" / "b.py").write_text("y = 2\n")
    (root / "pipeline" / "__pycache__" / "a.cpython-312.py").write_text("junk")
    (root / "config" / "project.json").write_text("{}")
    (root / "config" / "agent" / "web.json").write_text("{}")
    (root / "config" / "cloud.local.json").write_text('{"api_token": "secret"}')
    (root / "pyproject.toml").write_text("[project]\n")
    (root / "README.md").write_text("不比")
    script = tmp_path / "m.py"
    script.write_text(cloud._CODE_MANIFEST_SCRIPT, encoding="utf-8")
    remote = json.loads(_sp.run([_sys.executable, str(script), str(root)], capture_output=True,
                                text=True, check=True).stdout)
    local = cloud.code_manifest(root)
    assert remote == local
    assert sorted(local) == ["config/agent/web.json", "config/project.json", "pipeline/a.py",
                             "pipeline/agent/b.py", "pyproject.toml"]


def test_代码清单比对():
    d = cloud.compare_code_manifest({"a": "1", "b": "2", "c": "3"}, {"a": "1", "b": "X", "old": "9"})
    assert d == {"missing": ["c"], "differ": ["b"], "extra": ["old"]}
    ok, lines = cloud.code_drift_lines({"missing": [], "differ": [], "extra": ["old"]})
    assert ok and "旧文件" in lines[0]
    ok, lines = cloud.code_drift_lines("远端清单没算出来")
    assert not ok and "核对不了" in lines[0]


def test_run远端代码旧了不开跑(monkeypatch, tmp_path):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (tmp_path, "data/episodes/x"))
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({}, {}))
    launched: list[str] = []

    def fake(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        if ".ava_code_manifest.py" in cmd:
            return _sp.CompletedProcess(cmd, 0, _remote_manifest(stale=True) + "\n", "")
        launched.append(cmd)
        return _sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cloud, "_ssh", fake)
    # 1. --no-auto-sync 时维持原行为：直接拒绝、不发任何远端命令
    with pytest.raises(SystemExit, match="没开跑：远端代码与本地不一致") as exc:
        cloud.cmd_run(argparse.Namespace(task="tts", target=tmp_path, extra=[], no_auto_sync=True))
    assert "sync-code" in str(exc.value)
    assert launched == [], "禁用自动同步时一条远端命令都不许发（心跳、tmux 都不行）"

    # 2. 默认模式：无活跃任务时自动 sync-code 再继续启动任务
    synced = {"done": False}
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": [])
    monkeypatch.setattr(cloud, "STARTUP_PROBE_WAIT_S", 0.0)

    def fake_rsync(src, dst, extra_excludes=None):
        synced["done"] = True
        return _sp.CompletedProcess([], 0, "", "")

    def fake_ssh_auto(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        if ".ava_code_manifest.py" in cmd:
            return _sp.CompletedProcess(cmd, 0, _remote_manifest(stale=not synced["done"]) + "\n", "")
        if cloud._PROBE_ALIVE_MARK in cmd:
            return _sp.CompletedProcess(
                cmd, 0, f"{cloud._PROBE_ALIVE_MARK}\n1\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\n", ""
            )
        launched.append(cmd)
        return _sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cloud, "run_rsync", fake_rsync)
    monkeypatch.setattr(cloud, "_ssh", fake_ssh_auto)
    assert cloud.cmd_run(argparse.Namespace(task="tts", target=tmp_path, extra=[])) == 0
    assert synced["done"] is True
    assert any("tmux new-session" in c for c in launched)


def test_sync_code推三项且有任务在跑就拒(monkeypatch):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"remote_root": "/r"}, {}))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host: ["ava-tts"])
    pushed: list[tuple[str, str]] = []
    monkeypatch.setattr(cloud, "run_rsync",
                        lambda src, dst, extra_excludes=None: pushed.append((src, dst)) or _sp.CompletedProcess([], 0, "", ""))
    with pytest.raises(SystemExit, match="有任务在跑"):
        cloud.cmd_sync_code(argparse.Namespace())
    assert pushed == []

    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host: [])
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **kw: _sp.CompletedProcess(cmd, 0, _remote_manifest() + "\n", ""))
    assert cloud.cmd_sync_code(argparse.Namespace()) == 0
    assert [d.split(":", 1)[1] for _, d in pushed] == ["/r/pipeline/", "/r/config/", "/r/pyproject.toml"]
    assert pushed[0][0].endswith("pipeline/") and pushed[2][0].endswith("pyproject.toml")


def test_sync_code免卡且在白名单():
    """ADR-0030 2026-12-05 修订：sync-code 为非破坏性代码对齐，移出 CLOUD_CARD_SUBCOMMANDS。"""
    from pipeline.agent.session import CLOUD_CARD_SUBCOMMANDS, review_tool_call
    from pipeline.agent.tools import validate_pipeline_command

    assert "sync-code" not in CLOUD_CARD_SUBCOMMANDS
    assert validate_pipeline_command("python -m pipeline.cloud sync-code")[0]
    v = review_tool_call("run_pipeline", {"command": "cloud sync-code"}, ep_dir=Path("."), scope="pipeline")
    assert v.action == "allow"


# ---------- D103 ②：番池素材云端打标 ----------

LIB_DIRS = ("data/library/shots", "data/library/shots/frames", "data/library/vindex")


def test_lib路径取自shots与vindex常量():
    assert cloud.lib_dirs() == LIB_DIRS


@pytest.mark.parametrize("pool,keys,want", [
    ("supercell", ["SP01", "SP02,SP03", "SP01"], ["SP01", "SP02", "SP03"]),
    ("罪恶王冠", ["S01E01"], ["S01E01"]),
])
def test_lib目标校验_放行(pool, keys, want):
    assert cloud.validate_lib_target(pool, keys) == want


@pytest.mark.parametrize("pool,keys", [
    ("../x", ["SP01"]), ("a b", ["SP01"]), ("-rf", ["SP01"]), ("", ["SP01"]), ("..", ["SP01"]),
    ("supercell", ["SP1"]), ("supercell", ["SP01;rm"]), ("supercell", [","]),
])
def test_lib目标校验_拒收(pool, keys):
    with pytest.raises(ValueError):
        cloud.validate_lib_target(pool, keys)


def _lib_tree(root: Path, pool: str, keys: list[str], *, frames: bool = True) -> None:
    for k in keys:
        f = root / LIB_DIRS[0] / f"{pool}_{k}.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("{}")
        if frames:
            cap = root / LIB_DIRS[1] / f"{pool}_{k}_cap"
            cap.mkdir(parents=True, exist_ok=True)
            (cap / "00001_0.jpg").write_bytes(b"x")


def test_lib上行清单与缺输入(tmp_path):
    _lib_tree(tmp_path, "超级池", ["SP01"])
    _lib_tree(tmp_path, "超级池", ["SP02"], frames=False)
    assert cloud.lib_missing_inputs("超级池", ["SP01"], LIB_DIRS, tmp_path) == []
    miss = cloud.lib_missing_inputs("超级池", ["SP01", "SP02", "SP03"], LIB_DIRS, tmp_path)
    assert len(miss) == 3 and "SP02：没有打标帧" in miss[0] and miss[1].startswith("SP03：没有镜头表")
    pairs = cloud.build_lib_up_pairs("超级池", ["SP01"], "/r", LIB_DIRS, tmp_path)
    assert pairs == [
        (str(tmp_path / "data/library/shots/超级池_SP01.json"), "/r/data/library/shots/超级池_SP01.json"),
        (f"{tmp_path / 'data/library/shots/frames/超级池_SP01_cap'}/", "/r/data/library/shots/frames/超级池_SP01_cap"),
    ]


def test_lib打标命令():
    cmd = cloud.build_lib_captions_command("超级池", ["SP01", "SP02"], "/r", "/py", batch=2, confirm_cost=True)
    assert "/py -m pipeline.vindex captions '超级池' SP01 SP02 --batch 2 --confirm-cost" in cmd
    assert "--shots-dir" not in cmd, "番池用 vindex 默认目录，与本地同一相对路径"
    assert cmd.count(cloud.WATCHDOG_HEARTBEAT_PATH) == 2


def _lib_env(monkeypatch, tmp_path, *, active=(), stale=False):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud.paths, "ROOT", tmp_path)
    monkeypatch.setattr(cloud.paths, "require_data", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "lib_dirs", lambda: LIB_DIRS)
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"remote_root": "/r"}, {}))
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": list(active))
    monkeypatch.setattr(cloud, "remote_code_drift",
                        lambda host, cfg: {"missing": [], "differ": ["pipeline/vindex.py"] if stale else [], "extra": []})
    sent: list[str] = []

    def _lib_ssh(cmd, **kw):
        if cloud._PROBE_ALIVE_MARK in cmd:
            return _sp.CompletedProcess(
                cmd, 0, f"{cloud._PROBE_ALIVE_MARK}\n1\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\n", ""
            )
        sent.append(cmd)
        return _sp.CompletedProcess(cmd, 0, "40\n", "")

    monkeypatch.setattr(cloud, "_ssh", _lib_ssh)
    rsyncs: list[tuple[str, str]] = []
    monkeypatch.setattr(cloud, "run_rsync",
                        lambda src, dst, extra_excludes=None: rsyncs.append((src, dst)) or _sp.CompletedProcess([], 0, "", ""))
    sfile = tmp_path / "active_session.json"
    sfile.write_text(json.dumps({"session": "s", "mode": "gpu", "tasks": []}), encoding="utf-8")
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: sfile)
    return sent, rsyncs, sfile


def test_lib_push缺输入整批拒_一条都不传(monkeypatch, tmp_path):
    sent, rsyncs, _ = _lib_env(monkeypatch, tmp_path)
    _lib_tree(tmp_path, "supercell", ["SP01"])
    _lib_tree(tmp_path, "supercell", ["SP02"], frames=False)
    with pytest.raises(SystemExit, match="SP02：没有打标帧"):
        cloud.cmd_lib_push(argparse.Namespace(pool="supercell", keys=["SP01", "SP02"]))
    assert rsyncs == [] and sent == []
    with pytest.raises(SystemExit, match="池名写错了"):
        cloud.cmd_lib_push(argparse.Namespace(pool="supercel", keys=["SP01"]))
    assert cloud.cmd_lib_push(argparse.Namespace(pool="supercell", keys=["SP01"])) == 0
    assert [d for _, d in rsyncs] == ["autodl:/r/data/library/shots/supercell_SP01.json",
                                      "autodl:/r/data/library/shots/frames/supercell_SP01_cap"]
    assert any(c.startswith("mkdir -p") for c in sent)


def test_lib_captions代码旧了或上一批没跑完都不开跑(monkeypatch, tmp_path):
    ns_no_sync = argparse.Namespace(pool="supercell", keys=["SP01"], batch=None, limit=None, confirm_cost=False, no_auto_sync=True)
    ns = argparse.Namespace(pool="supercell", keys=["SP01"], batch=None, limit=None, confirm_cost=False)
    monkeypatch.setattr(cloud, "STARTUP_PROBE_WAIT_S", 0.0)
    sent, _, _ = _lib_env(monkeypatch, tmp_path, stale=True)
    with pytest.raises(SystemExit, match="没开跑：远端代码与本地不一致"):
        cloud.cmd_lib_captions(ns_no_sync)
    assert sent == []
    sent, _, _ = _lib_env(monkeypatch, tmp_path, active=[cloud.LIB_CAPTIONS_SESSION])
    with pytest.raises(SystemExit, match="还在跑"):
        cloud.cmd_lib_captions(ns)
    assert sent == []
    sent, _, sfile = _lib_env(monkeypatch, tmp_path)
    assert cloud.cmd_lib_captions(ns) == 0
    assert any("tmux new-session -d -s ava-lib-captions" in c for c in sent)
    data = json.loads(sfile.read_text(encoding="utf-8"))
    assert data["tasks"] == ["captions"] and data["episode"] == "library:supercell"


def test_lib_pull只拉写明的集_缺的报错(monkeypatch, tmp_path):
    _, rsyncs, _ = _lib_env(monkeypatch, tmp_path)

    def rsync(src, dst, extra_excludes=None):
        rsyncs.append((src, dst))
        rc = 23 if src.endswith("SP02.captions.json") else 0
        return _sp.CompletedProcess([], rc, "", "rsync: link_stat failed" if rc else "")

    monkeypatch.setattr(cloud, "run_rsync", rsync)
    assert cloud.cmd_lib_pull(argparse.Namespace(pool="supercell", keys=["SP01", "SP02"])) == 1
    assert [s.split(":", 1)[1] for s, _ in rsyncs] == [
        "/r/data/library/vindex/supercell_SP01.captions.json", "/r/data/library/vindex/supercell_SP02.captions.json"]
    assert all("*" not in s for s, _ in rsyncs), "不按通配整池拉"


def test_lib_pull打标还在跑就不拉(monkeypatch, tmp_path):
    _, rsyncs, _ = _lib_env(monkeypatch, tmp_path, active=[cloud.LIB_CAPTIONS_SESSION])
    with pytest.raises(SystemExit, match="半份产物"):
        cloud.cmd_lib_pull(argparse.Namespace(pool="supercell", keys=["SP01"]))
    assert rsyncs == []


def test_lib三命令进白名单_打标是计费卡():
    from pipeline.agent.session import CLOUD_CARD_SUBCOMMANDS
    from pipeline.agent.tools import validate_pipeline_command

    assert "lib-captions" in CLOUD_CARD_SUBCOMMANDS
    assert not {"lib-push", "lib-pull"} & CLOUD_CARD_SUBCOMMANDS
    for c in ("lib-push supercell SP01", "lib-captions supercell SP01 SP02 --batch 2", "lib-pull supercell SP01"):
        ok, msg, _ = validate_pipeline_command(f"python -m pipeline.cloud {c}")
        assert ok, msg


_D131_ENTRY = {"session": "20261023_202528", "mode": "gpu", "up": "20:25:28", "down": "21:27:49",
               "gpu_seconds": 3741, "cny": 2.494, "episode": "02-烟火绽放的至美之日", "tasks": ["tts"],
               "over_budget": True, "budget_scoped": True, "gpu": "NVIDIA RTX PRO 6000 Blackwell Server Edition",
               "rate_cny": 2.4,
               "note": "实例在结算前已停止响应（多为 watchdog 自动关机）；gpu_seconds 为上界估计，含关机到本地发现之间的延迟；"
                       "单价估算：没有人报单价，gpu_rates_cny 里也查不到 NVIDIA RTX PRO 6000 Blackwell Server Edition，"
                       "按 hourly_rate_cny 记"}


def _down_no_session(monkeypatch, tmp_path, ledger_rows, rate_arg, reachable=False):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"hourly_rate_cny": 2.4}, {}))
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ledger_rows), encoding="utf-8")
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: tmp_path / "active_session.json")
    monkeypatch.setattr(cloud, "get_ledger_file", lambda: ledger)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: reachable)
    monkeypatch.setattr(cloud, "_ssh", lambda *a, **k: _sp.CompletedProcess("x", 1, "", ""))
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host=None: "busy")
    rc = cloud.cmd_down(argparse.Namespace(force=False, rate=rate_arg))
    return rc, [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]


def test_d131_结算后补报单价_改写那一条不另开会话(monkeypatch, tmp_path):
    """2026-10-23 原样：up 没报价 → 人在控制台关机 → down 按 2.4 估算 → 人报 6.98 再跑 down --rate。"""
    older = {**_D131_ENTRY, "session": "20261020_231740", "rate_cny": 6.98, "note": None}
    rc, rows = _down_no_session(monkeypatch, tmp_path, [older, _D131_ENTRY], 6.98)
    assert rc == 0 and len(rows) == 2, "不许再记一条 0 秒的 manual 会话"
    assert rows[0] == older
    e = rows[1]
    assert e["rate_cny"] == 6.98 and e["cny"] == pytest.approx(7.2534) and e["gpu_seconds"] == 3741
    assert "单价估算" not in e["note"] and "watchdog" in e["note"]
    assert "人事后补报" in e["note"] and "原按 2.4 元/h 估算 ¥2.494" in e["note"]


def test_d131_最后一条已是人报单价_拒绝不改(monkeypatch, tmp_path):
    reported = {**_D131_ENTRY, "rate_cny": 6.98, "cny": 7.2534, "note": None}
    with pytest.raises(SystemExit, match="不是估算值，不改"):
        _down_no_session(monkeypatch, tmp_path, [reported], 5.0)
    assert json.loads((tmp_path / "ledger.jsonl").read_text(encoding="utf-8")) == reported


def test_d131_实例还连得上_是手动开的机_照旧新结算一条(monkeypatch, tmp_path):
    rc, rows = _down_no_session(monkeypatch, tmp_path, [_D131_ENTRY], 6.98, reachable=True)
    assert rc == 0 and len(rows) == 2 and rows[0] == _D131_ENTRY
    assert rows[1]["session"].startswith("manual_") and rows[1]["rate_cny"] == 6.98


# ---------------------------------------------------------------------------
# D130：cloud hold / release（配完不关机，2 h 自动释放）
# ---------------------------------------------------------------------------


def _bash(script: str) -> str:
    return _sp.run(["bash", "-c", script], capture_output=True, text=True, check=False).stdout.strip()


def test_d130_看门狗在tmux检查之后_空闲关机之前看保持标记():
    script = cloud.generate_watchdog_script(hold_path="/root/.ava_hold")
    loop = script[script.index("while true"):]
    assert loop.index("grep -q '^ava-'") < loop.index("if hold_active; then") < loop.index("IDLE_LIMIT")
    assert 'touch "$HEARTBEAT_FILE"\n        continue' in loop[loop.index("if hold_active"):]
    assert script.index("hold_active() {") < script.index("while true"), "函数要在主循环之前定义"


@pytest.mark.parametrize("content,held", [
    (lambda now: f"{now - 60} {now + 600}\n", True),       # 未到期
    (lambda now: f"{now - 7200} {now - 1}\n", False),      # 已过期：2 h 自动释放
    (lambda now: "垃圾内容\n", False),                     # 写坏了按没有处理，照常关机
    (lambda now: f"{now} \n", False),                      # 缺到期字段
    (None, False),                                         # 没有标记
])
def test_d130_保持判定用真bash跑(tmp_path, content, held):
    f = tmp_path / "hold"
    if content is not None:
        f.write_text(content(int(_time.time())), encoding="utf-8")
    done = _sp.run(["bash", "-c", cloud.watchdog_hold_function(str(f)) + "\nhold_active && echo HELD || echo FREE"],
                   capture_output=True, text=True, check=False)
    assert done.stdout.strip() == ("HELD" if held else "FREE")
    assert done.stderr == "", "看门狗每 20 秒判一次，写坏的标记不许往 watchdog.log 里刷报错"


def test_d130_hold续期保留开始时间_过期后重新起算(tmp_path):
    f = tmp_path / "hold"
    first = cloud.parse_hold(_bash(cloud.hold_write_command(7200, hold_path=str(f))))
    assert first is not None and first[1] - first[2] == 7200 and first[0] == first[2]
    now = int(_time.time())
    f.write_text(f"{now - 3000} {now + 100}\n", encoding="utf-8")
    renewed = cloud.parse_hold(_bash(cloud.hold_write_command(7200, hold_path=str(f))))
    assert renewed[0] == now - 3000 and renewed[1] - renewed[2] == 7200
    f.write_text(f"{now - 9000} {now - 10}\n", encoding="utf-8")
    restarted = cloud.parse_hold(_bash(cloud.hold_write_command(7200, hold_path=str(f))))
    assert restarted[0] >= now, "过期的标记不算续期"


def test_d130_status一行():
    assert "未保持" in cloud.hold_status_line(None, 6.98)
    line = cloud.hold_status_line((1000, 1000 + 7200, 1000 + 3600), 6.0)
    assert "剩余 60 分钟" in line and "已保持 60 分钟" in line and "¥6.00" in line
    expired = cloud.hold_status_line((1000, 1000 + 7200, 1000 + 7200 + 600), 6.0)
    assert "已过期 10 分钟" in expired and "共保持 120 分钟" in expired and "¥12.00" in expired
    assert cloud.parse_hold("") is None and cloud.parse_hold("1792839155") is None


def _hold_ssh(seen: list[str], watchdog_new: bool, now: int = 1_792_839_155):
    def fake(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        seen.append(cmd)
        if cmd.startswith("grep -q hold_active"):
            return _sp.CompletedProcess(cmd, 0 if watchdog_new else 1, "", "")
        if "AVA_WD_EOF" in cmd:
            return _sp.CompletedProcess(cmd, 0, "4321\n", "")
        if cmd.startswith("now=$(date +%s)"):
            return _sp.CompletedProcess(cmd, 0, f"{now} {now + 7200}\n{now}\n", "")
        return _sp.CompletedProcess(cmd, 0, "", "")
    return fake


@pytest.mark.parametrize("watchdog_new", [True, False])
def test_d130_hold写标记_旧看门狗先换新(monkeypatch, capsys, watchdog_new):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    seen: list[str] = []
    monkeypatch.setattr(cloud, "_ssh", _hold_ssh(seen, watchdog_new))
    assert cloud.cmd_hold(argparse.Namespace()) == 0
    redeployed = any("AVA_WD_EOF" in c for c in seen)
    assert redeployed is (not watchdog_new)
    if redeployed:
        deploy = next(c for c in seen if "AVA_WD_EOF" in c)
        assert "hold_active" in deploy and seen.index(deploy) < next(
            i for i, c in enumerate(seen) if c.startswith("now=$(date +%s)"))
    assert "120 分钟后自动释放" in capsys.readouterr().out


def test_d130_hold_旧看门狗换不掉就不写标记(monkeypatch):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    seen: list[str] = []
    base = _hold_ssh(seen, watchdog_new=False)
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 255, "", "")
                        if "AVA_WD_EOF" in cmd else base(cmd, **k))
    with pytest.raises(SystemExit, match="不写标记"):
        cloud.cmd_hold(argparse.Namespace())
    assert not any(c.startswith("now=$(date +%s)") for c in seen)


def test_d130_实例联系不上_hold拒绝(monkeypatch):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    with pytest.raises(SystemExit, match="联系不上"):
        cloud.cmd_hold(argparse.Namespace())


def test_d130_release与down都撤标记(monkeypatch, tmp_path):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    seen: list[str] = []
    monkeypatch.setattr(cloud, "_ssh", _hold_ssh(seen, True))
    assert cloud.cmd_release(argparse.Namespace()) == 0
    assert f"rm -f {cloud.REMOTE_HOLD_PATH}" in seen

    seen.clear()
    monkeypatch.setattr(cloud, "get_active_session_file", lambda: tmp_path / "none.json")
    monkeypatch.setattr(cloud, "get_ledger_file", lambda: tmp_path / "ledger.jsonl")
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host=None: ["ava-tts"])   # 有任务：结算后不关机
    assert cloud.cmd_down(argparse.Namespace(force=False, rate=None)) == 0
    assert f"rm -f {cloud.REMOTE_HOLD_PATH}" in seen


def test_d130_hold与release在命令表里():
    ap = cloud.build_parser()
    assert ap.parse_args(["hold"]).cmd == "hold" and ap.parse_args(["release"]).cmd == "release"


def test_d130_写标记命令遇到写坏的旧标记_重新起算且不报错(tmp_path):
    f = tmp_path / "hold"
    now = int(_time.time())
    for bad in (f"{now - 50} \n", "垃圾\n", f"x {now + 100}\n"):
        f.write_text(bad, encoding="utf-8")
        done = _sp.run(["bash", "-c", cloud.hold_write_command(7200, hold_path=str(f))],
                       capture_output=True, text=True, check=False)
        got = cloud.parse_hold(done.stdout)
        # hold_write_command 先取 now 写盘再调一次 date +%s 印出第 3 字段；跨整秒边界时 got[1]-got[2] 可为 7199
        assert done.stderr == "" and got[0] >= now and got[1] - got[0] == 7200 and 7198 <= got[1] - got[2] <= 7200, bad


class TestPushWithAudio:
    """D143：换了实例要点名重配，`push --with-audio` 把本地已配好的 03-audio/ 带上去；单文件的上级目录先建好。"""

    def _env(self, monkeypatch, tmp_path, *, manifest=True):
        _no_config(monkeypatch)
        ep = tmp_path / "ep"
        (ep / "03-audio" / "attic").mkdir(parents=True)
        (ep / "02-script.md").write_text("x", encoding="utf-8")
        (ep / "03-audio" / "corrections.json").write_text("{}", encoding="utf-8")
        (ep / "03-audio" / "seg-01.wav").write_bytes(b"x")
        if manifest:
            (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (ep, "data/episodes/卷 三"))
        monkeypatch.setattr(cloud, "_preflight_remote_capacity", lambda *a, **k: None)
        seen = {"ssh": [], "rsync": []}
        monkeypatch.setattr(cloud, "_ssh", lambda cmd, **kw: seen["ssh"].append(cmd)
                            or _sp.CompletedProcess(cmd, 0, "", ""))
        monkeypatch.setattr(cloud, "run_rsync", lambda s, d, extra_excludes=None: seen["rsync"].append(
            (s, d, extra_excludes)) or _sp.CompletedProcess([], 0, "", ""))
        return ep, seen

    def test_带音频_整个03audio上行且不带attic(self, monkeypatch, tmp_path):
        ep, seen = self._env(monkeypatch, tmp_path)
        assert cloud.cmd_push(argparse.Namespace(target="x", with_audio=True)) == 0
        audio = [r for r in seen["rsync"] if r[0] == f"{ep}/03-audio/"]
        assert len(audio) == 1
        assert audio[0][1].endswith("/data/episodes/卷 三/03-audio") and audio[0][2] == ["attic/"]

    def test_不带音频_不传wav(self, monkeypatch, tmp_path):
        ep, seen = self._env(monkeypatch, tmp_path)
        cloud.cmd_push(argparse.Namespace(target="x"))
        assert [r[0] for r in seen["rsync"] if "03-audio" in r[0]] == [f"{ep}/03-audio/corrections.json"]

    def test_本地没有manifest_不推(self, monkeypatch, tmp_path):
        _ep, seen = self._env(monkeypatch, tmp_path, manifest=False)
        with pytest.raises(SystemExit, match="本地没有.*manifest.json"):
            cloud.cmd_push(argparse.Namespace(target="x", with_audio=True))
        assert seen["rsync"] == []

    def test_单文件的上级目录先在远端建好(self, monkeypatch, tmp_path):
        # 新实例上还没有 03-audio/，rsync 不建上级目录，corrections.json 传不上去
        _ep, seen = self._env(monkeypatch, tmp_path)
        cloud.cmd_push(argparse.Namespace(target="x"))
        mk = [c for c in seen["ssh"] if c.startswith("mkdir -p")]
        assert len(mk) == 1 and "'/root/anime-video-agent/data/episodes/卷 三/03-audio'" in mk[0]


class TestRunApplyPatchProbe:
    """D143：`cloud run … tts -- --apply-patch` 开跑前探远端 manifest，缺了不开跑、指向 push --with-audio。"""

    def _env(self, monkeypatch, tmp_path, remote_has):
        _no_config(monkeypatch)
        monkeypatch.setattr(cloud, "STARTUP_PROBE_WAIT_S", 0.0)
        monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (tmp_path, "data/episodes/x"))
        monkeypatch.setattr(cloud, "remote_code_drift", lambda host, cfg: {"missing": [], "differ": [], "extra": []})
        monkeypatch.setattr(cloud, "get_active_session_file", lambda: tmp_path / "nonexistent.json")
        launched: list[str] = []

        def fake(cmd, host="autodl", check=True, timeout=60, capture_output=True):
            if cmd.startswith("test -f"):
                assert "03-audio/manifest.json" in cmd
                return _sp.CompletedProcess(cmd, 0, "present\n" if remote_has else "absent\n", "")
            if cloud._PROBE_ALIVE_MARK in cmd:
                return _sp.CompletedProcess(
                    cmd, 0, f"{cloud._PROBE_ALIVE_MARK}\n1\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\n", ""
                )
            launched.append(cmd)
            return _sp.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(cloud, "_ssh", fake)
        return launched

    def test_远端没有manifest_不开跑(self, monkeypatch, tmp_path):
        launched = self._env(monkeypatch, tmp_path, remote_has=False)
        with pytest.raises(SystemExit, match="没开跑：远端没有 03-audio/manifest.json") as exc:
            cloud.cmd_run(argparse.Namespace(task="tts", target=tmp_path, extra=["--apply-patch"]))
        assert "--with-audio" in str(exc.value)
        assert launched == [], "心跳、tmux 都不许发"

    def test_远端有manifest_照常开跑(self, monkeypatch, tmp_path):
        launched = self._env(monkeypatch, tmp_path, remote_has=True)
        assert cloud.cmd_run(argparse.Namespace(task="tts", target=tmp_path, extra=["--apply-patch"])) == 0
        assert any("tmux new-session" in c for c in launched)

    def test_不是apply_patch不探(self, monkeypatch, tmp_path):
        launched = self._env(monkeypatch, tmp_path, remote_has=False)
        assert cloud.cmd_run(argparse.Namespace(task="tts", target=tmp_path, extra=["--redo", "3"])) == 0
        assert any("tmux new-session" in c for c in launched)


# ---------------------------------------------------------------------------
# Google Colab 双后端（SSH + cloudflared / Drive 共享队列）与双单位账簿测试
# ---------------------------------------------------------------------------


def test_resolve_provider_优先级与非法拒绝(monkeypatch):
    monkeypatch.delenv("AVA_CLOUD_PROVIDER", raising=False)
    assert cloud.resolve_provider({}, {}) == "autodl"
    assert cloud.resolve_provider({"provider": "colab"}, {}) == "colab"
    assert cloud.resolve_provider({"provider": "autodl"}, {"active_provider": "colab-drive"}) == "colab-drive"
    monkeypatch.setenv("AVA_CLOUD_PROVIDER", "colab")
    assert cloud.resolve_provider({"provider": "autodl"}, {"active_provider": "colab-drive"}) == "colab"
    assert cloud.resolve_provider({"provider": "autodl"}, {"active_provider": "colab-drive"}, "autodl") == "autodl"
    with pytest.raises(ValueError, match="不支持的云算力后端"):
        cloud.resolve_provider({}, {}, "aws-ec2")


def test_parse_colab_connect_target与ssh_config渲染(tmp_path):
    c1 = cloud.parse_colab_connect_target(
        'ssh -o ProxyCommand="cloudflared access ssh --hostname %h" root@demo-tunnel.trycloudflare.com'
    )
    assert c1 == {
        "server": "demo-tunnel.trycloudflare.com",
        "port": 22,
        "user": "root",
        "proxy_type": "cloudflared",
    }
    c2 = cloud.parse_colab_connect_target("https://abc-123.trycloudflare.com")
    assert c2["server"] == "abc-123.trycloudflare.com" and c2["proxy_type"] == "cloudflared"

    c3 = cloud.parse_colab_connect_target("ssh -p 2222 root@1.2.3.4")
    assert c3["server"] == "1.2.3.4" and c3["port"] == 2222 and c3["proxy_type"] == "direct"

    with pytest.raises(ValueError):
        cloud.parse_colab_connect_target("ssh root@bad;rm -rf /.trycloudflare.com")

    cfg_txt = cloud.render_ssh_config("ava-colab", c1, tmp_path / "known_hosts")
    assert "ProxyCommand cloudflared access ssh --hostname %h" in cfg_txt
    assert "Port " not in cfg_txt
    assert "Host ava-colab" in cfg_txt


def test_cmd_use切换后端互不覆盖profiles(monkeypatch, tmp_path):
    cfg = tmp_path / "config"
    data = tmp_path / "data"
    cfg.mkdir()
    data.mkdir()
    monkeypatch.setattr(cloud.paths, "CONFIG", cfg)
    monkeypatch.setattr(cloud.paths, "DATA", data)
    monkeypatch.setattr(cloud.paths, "require_data", lambda: None)

    (cfg / "cloud.json").write_text(
        json.dumps({"provider": "autodl", "providers": {"colab": {"billing_unit": "cu"}, "colab-drive": {"billing_unit": "cu"}}}),
        encoding="utf-8",
    )
    local = {
        "server": "connect.weste.seetacloud.com",
        "port": 34557,
        "user": "root",
        "profiles": {
            "colab": {"server": "x.trycloudflare.com", "user": "root", "proxy_type": "cloudflared"},
        },
    }
    (cfg / "cloud.local.json").write_text(json.dumps(local), encoding="utf-8")

    assert cloud.cmd_use(argparse.Namespace(provider_name="colab")) == 0
    saved = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))
    assert saved["active_provider"] == "colab"
    assert saved["server"] == "connect.weste.seetacloud.com" and saved["port"] == 34557
    assert saved["profiles"]["colab"]["server"] == "x.trycloudflare.com"

    multi = cloud.render_all_ssh_configs(json.loads((cfg / "cloud.json").read_text(encoding="utf-8")), saved, data / "known_hosts")
    assert "Host autodl" in multi and "Host ava-colab" in multi


def test_colab纯函数_doctor_fix_env_watchdog_run_command():
    tag, _, ok = cloud.evaluate_doctor_gpu("", 1, provider="colab")
    assert tag == "FAIL" and not ok

    cmds = cloud.fix_env_commands(
        remote_root="/content/ava",
        models_root="/content/models",
        repo_missing=True,
        bad_models=[("BAAI/bge-m3", "bge-m3")],
        provider="colab",
        python="/content/venv/bin/python",
    )
    assert "network_turbo" not in cmds[0]
    assert "HF_ENDPOINT" not in cmds[1] and cmds[1].startswith("/content/venv/bin/python -c")

    wd = cloud.generate_watchdog_script(
        300,
        heartbeat_path=cloud.COLAB_HEARTBEAT_PATH,
        hold_path=cloud.COLAB_HOLD_PATH,
        unassign_path=cloud.COLAB_UNASSIGN_PATH,
        log_path="/content/watchdog.log",
    )
    assert "/usr/bin/shutdown" not in wd
    assert cloud.COLAB_UNASSIGN_PATH in wd

    run_cmd = cloud.build_remote_run_command(
        "tts",
        "data/episodes/ep1",
        "/content/ava",
        "/content/venv/bin/python",
        "--redo 1",
        provider="colab",
        models_root="/content/models",
        heartbeat_path=cloud.COLAB_HEARTBEAT_PATH,
    )
    assert "AVA_CLOUD_PROVIDER=colab" in run_cmd
    assert "AVA_REMOTE_MODELS=/content/models" in run_cmd
    assert cloud.COLAB_HEARTBEAT_PATH in run_cmd


def test_cu双单位账簿与费率估算():
    cfg_global = {
        "providers": {
            "colab": {
                "billing_unit": "cu",
                "cu_rate_fallback": 1.5,
                "cu_rates": {"T4": 1.3, "L4": 2.0, "A100": 5.3},
            }
        }
    }
    rate, note = cloud.session_rate(cfg_global, "gpu", "NVIDIA L4", provider="colab")
    assert rate == 2.0 and note is not None

    e1 = cloud.format_ledger_entry("s1", "10:00:00", "10:30:00", 1800, 0.18, "ep1", ["tts"], 0.35, provider="autodl", billing_unit="cny", rate_cny=0.36)
    e2 = cloud.format_ledger_entry("s2", "11:00:00", "11:30:00", 1800, 1.0, "ep2", ["captions"], 1.5, provider="colab", billing_unit="cu", rate_cny=2.0, gpu="NVIDIA L4")
    summary = cloud.parse_ledger_summary(json.dumps(e1) + "\n" + json.dumps(e2) + "\n")
    assert summary["total_cny"] == 0.18
    assert summary["total_cu"] == 1.0
    assert summary["by_provider"]["colab"]["cu"] == 1.0
    assert summary["by_provider"]["autodl"]["cny"] == 0.18


def test_colab_drive全链路生命周期与lib命令(monkeypatch, tmp_path):
    from pipeline import cloud_drive

    root = tmp_path / "repo"
    cfg = root / "config"
    data = root / "data"
    drive_root = tmp_path / "MyDrive" / "ava_cloud"
    ep = data / "episodes" / "ep-demo"
    for d in (root / "pipeline", cfg, ep / "03-audio", drive_root.parent):
        d.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("[project]\nname='ava'\n", encoding="utf-8")
    (root / "pipeline" / "__init__.py").write_text("", encoding="utf-8")
    (ep / "02-script.md").write_text("# 剧本\n", encoding="utf-8")
    (cfg / "cloud.json").write_text(
        json.dumps({"provider": "autodl", "providers": {"colab-drive": {"transport": "drive", "billing_unit": "cu", "cu_rate_fallback": 1.5, "cu_rates": {"T4": 1.3}, "budget_per_episode_cu": 2.0}}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(cloud.paths, "ROOT", root)
    monkeypatch.setattr(cloud.paths, "CONFIG", cfg)
    monkeypatch.setattr(cloud.paths, "DATA", data)
    monkeypatch.setattr(cloud.paths, "require_data", lambda: None)

    assert cloud.cmd_connect(argparse.Namespace(provider="colab-drive", drive_root=str(drive_root), login=None)) == 0
    assert cloud.cmd_use(argparse.Namespace(provider_name="colab-drive")) == 0

    # 写入在线心跳
    cloud_drive.ensure_drive_layout(drive_root)
    (drive_root / cloud_drive.HEARTBEAT_REL).write_text(
        json.dumps({"ts": time.time(), "boot_epoch": time.time() - 60, "gpu": "Tesla T4", "gpu_mem_mib": 15360, "torch_version": "2.8.0", "torch_cuda": True, "disk_free_gb": 50}),
        encoding="utf-8",
    )

    assert cloud.cmd_up(argparse.Namespace(provider="colab-drive", mode=None, rate=None, timeout=10, episode="ep-demo")) == 0
    assert cloud.cmd_sync_code(argparse.Namespace(provider="colab-drive")) == 0
    assert cloud.cmd_doctor(argparse.Namespace(provider="colab-drive")) == 0
    assert cloud.cmd_push(argparse.Namespace(provider="colab-drive", target=ep, with_audio=False)) == 0
    assert cloud.cmd_run(argparse.Namespace(provider="colab-drive", target=ep, task="probe", extra=[])) == 0

    jobs = cloud_drive.list_drive_jobs(drive_root)
    assert len(jobs) == 1
    out_probe = jobs[0]["dir"] / "output" / "data" / "episodes" / "ep-demo" / "03-audio" / "probe.log"
    out_probe.parent.mkdir(parents=True, exist_ok=True)
    out_probe.write_text("GPU Probe: torch=2.8.0, cuda=True\n", encoding="utf-8")
    (jobs[0]["dir"] / "status.json").write_text(json.dumps({"job_id": jobs[0]["job_id"], "state": "succeeded"}), encoding="utf-8")

    assert cloud.cmd_pull(argparse.Namespace(provider="colab-drive", target=ep)) == 0
    assert (ep / "03-audio" / "probe.log").read_text(encoding="utf-8").startswith("GPU Probe")
    assert cloud.cmd_hold(argparse.Namespace(provider="colab-drive")) == 0
    assert cloud_drive.read_drive_hold(drive_root) is not None
    assert cloud.cmd_release(argparse.Namespace(provider="colab-drive")) == 0
    assert cloud_drive.read_drive_hold(drive_root) is None

    # 心跳清成离线后执行 down，避免等 60s 轮询
    (drive_root / cloud_drive.HEARTBEAT_REL).write_text(json.dumps({"ts": 100.0}), encoding="utf-8")
    assert cloud.cmd_down(argparse.Namespace(provider="colab-drive", force=False, rate=1.4)) == 0
    assert (drive_root / cloud_drive.SHUTDOWN_REL).is_file()
    ledger = (data / "cloud" / "ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(ledger[-1])["unit"] == "cu" and json.loads(ledger[-1])["provider"] == "colab-drive"


def test_远端模型路径在Colab可直落HF或AVA_REMOTE_MODELS(monkeypatch, tmp_path):
    from pipeline import asr, tts, vindex

    # 1. ASR：AVA_REMOTE_MODELS 下目录不存在且 AVA_CLOUD_PROVIDER=colab 时允许 HF 直拉兜底
    monkeypatch.setenv("AVA_REMOTE_MODELS", str(tmp_path))
    monkeypatch.setenv("AVA_CLOUD_PROVIDER", "colab")
    local_w = tmp_path / "openai" / "whisper-large-v3"
    assert asr.cloud_model_dir("openai/whisper-large-v3", asr.CLOUD_WHISPER_DIR) == str(local_w)
    assert asr.hf_fallback_allowed() is True
    # 本地目录存在非空权重时直接命中该目录
    local_w.mkdir(parents=True)
    (local_w / "config.json").write_text("{}", encoding="utf-8")
    assert Path(asr.cloud_model_dir("openai/whisper-large-v3", asr.CLOUD_WHISPER_DIR)).is_dir()

    # 2. TTS：_resolve_cloud_model 把 AutoDL 前缀重写为 AVA_REMOTE_MODELS，缺失时回落 HF repo_id
    monkeypatch.setenv("AVA_REMOTE_MODELS", str(tmp_path / "empty"))
    assert tts._resolve_cloud_model("/root/autodl-tmp/models/Qwen/Qwen3-TTS-12Hz-1.7B-Base") == "Qwen/Qwen3-TTS-12Hz-1.7B-Base"

    # 3. vindex：caption_model_ref 在 Colab 未预下载时回落 HF repo_id
    assert vindex.caption_model_ref() == vindex.CAPTIONS_REPO


# ---------------------------------------------------------------------------
# 多槽位并发隔离（--slot / 多会话计费 / SSH 别名隔离 / 防误覆盖护栏）
# ---------------------------------------------------------------------------


def test_normalize_and_resolve_slot(monkeypatch):
    monkeypatch.delenv("AVA_CLOUD_SLOT", raising=False)
    assert cloud.normalize_slot(None) == "default"
    assert cloud.normalize_slot("   ") == "default"
    assert cloud.normalize_slot("tts") == "tts"
    assert cloud.normalize_slot("2") == "2"
    assert cloud.normalize_slot("gpu_2-a") == "gpu_2-a"
    assert cloud.normalize_slot("auto", allow_auto=True) == "auto"

    for bad in ("../etc", "a/b", "has space", "-leading", "_under", "a" * 33, "auto"):
        with pytest.raises(ValueError):
            cloud.normalize_slot(bad)

    assert cloud.resolve_slot() == ("default", False)
    monkeypatch.setenv("AVA_CLOUD_SLOT", "captions")
    assert cloud.resolve_slot() == ("captions", True)
    assert cloud.resolve_slot("tts") == ("tts", True)
    assert cloud.resolve_slot("auto", allow_auto=True) == ("auto", True)


def test_allocate_auto_slot():
    cfg_local = {"profiles": {"colab": {"server": "busy-def.trycloudflare.com", "user": "root", "proxy_type": "cloudflared"}}}
    cfg_global = {"providers": {"colab": {"ssh_host": "ava-colab"}}}

    assert cloud.allocate_auto_slot({}, "colab", []) == "default"
    assert cloud.allocate_auto_slot(cfg_local, "colab", [], is_reachable_fn=lambda h: False, cfg_global=cfg_global) == "default"
    # default 虽无会话记录但 SSH 已连通（例如刚连上或别的窗口开机）：跳到 gpu2
    assert cloud.allocate_auto_slot(
        cfg_local, "colab", [{"provider": "autodl", "slot": "default"}],
        is_reachable_fn=lambda h: h == "ava-colab", cfg_global=cfg_global,
    ) == "gpu2"
    # default 与 gpu2 均有活跃 Colab 会话时顺延到 gpu3
    assert cloud.allocate_auto_slot(
        cfg_local, "colab",
        [{"provider": "colab", "slot": "default"}, {"provider": "colab", "slot": "gpu2"}],
    ) == "gpu3"


def test_multislot_profile_and_ssh_config_isolation(tmp_path):
    cfg_global = {
        "provider": "autodl",
        "providers": {
            "autodl": {"ssh_host": "autodl"},
            "colab": {"ssh_host": "ava-colab"},
        },
    }
    local = {
        "active_provider": "colab",
        "server": "auto1.example.com",
        "port": 30001,
        "user": "root",
        "profiles": {
            "colab": {"server": "col0.trycloudflare.com", "port": 22, "user": "root", "proxy_type": "cloudflared"}
        },
    }
    assert cloud.provider_profile(local, "colab", slot="default")["server"] == "col0.trycloudflare.com"
    assert cloud.provider_profile(local, "colab", slot="tts")["ssh_host"] == "ava-colab-tts"

    merged = cloud.merge_profile_connection(
        local, "colab", {"server": "col1.trycloudflare.com", "port": 22, "user": "root", "proxy_type": "cloudflared"},
        ssh_host="ava-colab-tts", slot="tts",
    )
    merged = cloud.merge_profile_connection(
        merged, "autodl", {"server": "auto2.example.com", "port": 30002, "user": "root"},
        ssh_host="autodl-gpu2", slot="gpu2",
    )
    assert merged["profiles"]["colab"]["server"] == "col0.trycloudflare.com"
    assert merged["profiles"]["colab"]["slots"]["tts"]["server"] == "col1.trycloudflare.com"
    assert merged["server"] == "auto1.example.com"
    assert merged["profiles"]["autodl"]["slots"]["gpu2"]["port"] == 30002

    ssh_txt = cloud.render_all_ssh_configs(cfg_global, merged, tmp_path / "known_hosts")
    for expected in (
        "Host autodl", "Host autodl-gpu2", "Host ava-colab", "Host ava-colab-tts",
        "HostName auto1.example.com", "HostName auto2.example.com",
        "HostName col0.trycloudflare.com", "HostName col1.trycloudflare.com",
        "ControlPath /tmp/ava-%i-cm-%C", "ControlPath /tmp/ava-%i-cm-gpu2-%C", "ControlPath /tmp/ava-%i-cm-tts-%C",
    ):
        assert expected in ssh_txt

    long_cp = cloud.slot_control_path("very_long_instance_name_beyond_limit")
    expanded = long_cp.replace("%i", "65534").replace("%C", "a" * 40)
    assert len(expanded) + 17 < 104


def test_legacy_active_session_migration_and_multislot_lifecycle(monkeypatch, tmp_path, capsys):
    from pipeline import cloud_colab_boot

    root = tmp_path / "repo"
    cfg = root / "config"
    data = root / "data"
    ep = data / "episodes" / "02-demo"
    (cfg).mkdir(parents=True)
    (ep / "03-audio").mkdir(parents=True)
    (data / "cloud" / "colab-browser-profile-firefox").mkdir(parents=True)
    (data / "cloud" / "colab-browser-profile-firefox" / "cookies.sqlite").write_bytes(b"cookie")

    global_cfg = {
        "provider": "colab",
        "providers": {
            "colab": {
                "transport": "ssh",
                "ssh_host": "ava-colab",
                "billing_unit": "cu",
                "cu_rate_fallback": 1.5,
                "cu_rates": {"T4": 1.3, "A100": 5.3},
                "budget_per_episode_cu": 2.0,
                "remote_root": "/content/ava",
                "remote_models": "/content/models",
                "remote_data_disk": "/content",
                "remote_log_dir": "/content/logs",
                "remote_python": "/content/venv/bin/python",
                "idle_shutdown_seconds": 300,
            }
        },
    }
    (cfg / "cloud.json").write_text(json.dumps(global_cfg), encoding="utf-8")
    monkeypatch.setattr(cloud.paths, "ROOT", root)
    monkeypatch.setattr(cloud.paths, "CONFIG", cfg)
    monkeypatch.setattr(cloud.paths, "DATA", data)
    monkeypatch.setattr(cloud.paths, "require_data", lambda: data)
    monkeypatch.setattr(cloud.shutil, "which", lambda name: "/opt/homebrew/bin/cloudflared")
    monkeypatch.setattr(cloud, "forget_known_host", lambda conn: None)

    # 1. 旧单文件 active_session.json 自动迁移到 sessions/colab_default.json
    legacy_file = data / "cloud" / "active_session.json"
    legacy_file.write_text(
        json.dumps({"session": "20261118_090000", "provider": "colab", "up_epoch": 100.0}),
        encoding="utf-8",
    )
    migrated = cloud.session_file_for("colab", "default", migrate=True)
    assert migrated == data / "cloud" / "sessions" / "colab_default.json"
    assert migrated.is_file() and not legacy_file.exists()
    migrated.unlink()

    # 2. 同用 colab 并发拉起 captions 与 tts 两个槽位
    boot_calls: list[tuple[str, set[str]]] = []
    unassigned_hosts: list[str] = []
    launched_tmux: set[str] = set()

    def fake_auto_boot(nb_url, *, profile_dir, timeout_s=300, slot="default", exclude_hosts=()):
        boot_calls.append((slot, set(exclude_hosts)))
        return f"root@tunnel-{slot}.trycloudflare.com"

    monkeypatch.setattr(cloud_colab_boot, "auto_boot_colab_ssh", fake_auto_boot)

    def fake_reachable(host: str = "autodl") -> bool:
        if host in unassigned_hosts:
            return False
        local_now = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8")) if (cfg / "cloud.local.json").exists() else {}
        for s in cloud.list_configured_slots(local_now, "colab"):
            prof = cloud.provider_profile(local_now, "colab", slot=s)
            if prof.get("ssh_host") == host and prof.get("server"):
                return True
        return False

    monkeypatch.setattr(cloud, "is_ssh_reachable", fake_reachable)
    monkeypatch.setattr(cloud, "remote_code_drift", lambda host, cfg_g, **kw: {"missing": [], "differ": [], "extra": []})
    monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (ep, "data/episodes/02-demo"))

    def fake_ssh(cmd: str, host: str = "autodl", check: bool = True, timeout: int = 60, capture_output: bool = True):
        if "nvidia-smi -L" in cmd:
            gpu_line = "GPU 0: NVIDIA A100-SXM4-40GB" if "captions" in host else "GPU 0: Tesla T4"
            return _sp.CompletedProcess(cmd, 0, gpu_line + "\n", "")
        if "nvidia-smi --query-gpu" in cmd:
            if "captions" in host:
                return _sp.CompletedProcess(cmd, 0, "NVIDIA A100-SXM4-40GB, 40536 MiB, 8000 MiB, 60 %\n", "")
            return _sp.CompletedProcess(cmd, 0, "Tesla T4, 15360 MiB, 2000 MiB, 25 %\n", "")
        if "watchdog" in cmd and "pgrep" in cmd:
            return _sp.CompletedProcess(cmd, 0, "运行中\n", "")
        if ("watchdog" in cmd or "nohup" in cmd) and "tmux new-session" not in cmd:
            if "runtime.unassign" in cmd:
                unassigned_hosts.append(host)
                return _sp.CompletedProcess(cmd, 0, "", "")
            return _sp.CompletedProcess(cmd, 0, "1234\n", "")
        if "tmux new-session" in cmd:
            if "captions" in host:
                launched_tmux.add("captions")
            elif "tts" in host:
                launched_tmux.add("tts")
            return _sp.CompletedProcess(cmd, 0, "", "")
        if cmd.startswith("tmux ls"):
            out_lines = []
            if "captions" in host and "captions" in launched_tmux:
                out_lines.append("ava-lib-captions")
            if "tts" in host and "tts" in launched_tmux:
                out_lines.append("ava-tts")
            return _sp.CompletedProcess(cmd, 0, "\n".join(out_lines) + ("\n" if out_lines else ""), "")
        if cloud._PROBE_ALIVE_MARK in cmd:
            return _sp.CompletedProcess(
                cmd, 0, f"{cloud._PROBE_ALIVE_MARK}\n1\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\n", ""
            )
        if cloud.COLAB_HOLD_PATH in cmd and "cat " in cmd:
            now = int(time.time())
            if "captions" in host:
                return _sp.CompletedProcess(cmd, 0, f"{now - 60} {now + 3600}\n{now}\n", "")
            return _sp.CompletedProcess(cmd, 0, f"{now}\n", "")
        return _sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cloud, "_ssh", fake_ssh)
    monkeypatch.setattr(cloud.time, "sleep", lambda s: None)

    assert cloud.cmd_up(argparse.Namespace(provider="colab", slot="captions", boot_mode="browser", mode=None, rate=None, timeout=60, episode=None, no_auto_boot=False, recreate=False, notebook_url=None, browser_profile=None)) == 0
    assert cloud.cmd_up(argparse.Namespace(provider="colab", slot="tts", boot_mode="browser", mode=None, rate=None, timeout=60, episode="02-demo", no_auto_boot=False, recreate=False, notebook_url=None, browser_profile=None)) == 0

    assert boot_calls[0][0] == "captions"
    assert boot_calls[1][0] == "tts"
    assert "tunnel-captions.trycloudflare.com" in boot_calls[1][1], "开第二张卡时必须把 captions 槽位隧道传进 exclude_hosts"

    assert (data / "cloud" / "sessions" / "colab_captions.json").is_file()
    assert (data / "cloud" / "sessions" / "colab_tts.json").is_file()
    ssh_conf = (data / "cloud" / "ssh_config").read_text(encoding="utf-8")
    assert "Host ava-colab-captions" in ssh_conf and "Host ava-colab-tts" in ssh_conf

    # 为两个槽位各自通过真实入口记账：captions 跑 lib-captions，tts 跑 cmd_run tts
    (root / "data" / "library" / "shots").mkdir(parents=True, exist_ok=True)
    (root / "data" / "library" / "frames" / "demo_SP01_cap").mkdir(parents=True, exist_ok=True)
    (root / "data" / "library" / "shots" / "demo_SP01.json").write_text("[]", encoding="utf-8")
    (root / "data" / "library" / "frames" / "demo_SP01_cap" / "001.jpg").write_bytes(b"jpg")
    monkeypatch.setattr(cloud, "lib_dirs", lambda: ("data/library/shots", "data/library/frames", "data/library/vindex"))
    assert cloud.cmd_lib_captions(
        argparse.Namespace(provider="colab", slot="captions", pool="demo", keys=["SP01"], batch=None, limit=None, confirm_cost=False)
    ) == 0
    assert cloud.cmd_run(argparse.Namespace(provider="colab", slot="tts", target=ep, task="tts", extra=["--redo", "2"])) == 0

    cap_sess = json.loads((data / "cloud" / "sessions" / "colab_captions.json").read_text(encoding="utf-8"))
    tts_sess = json.loads((data / "cloud" / "sessions" / "colab_tts.json").read_text(encoding="utf-8"))
    assert cap_sess["tasks"] == ["captions"]
    assert tts_sess["tasks"] == ["tts"]

    # 跨槽位不传 --provider 也能凭唯一槽位定位：缺少产物时 cmd_pull 必须在 stderr 报 FAIL 并返回退出码 1，拉回后再返回 0
    capsys.readouterr()
    monkeypatch.setattr(cloud, "run_rsync", lambda src, dst, extra_excludes=None: _sp.CompletedProcess([], 0, "", ""))
    assert cloud.cmd_pull(argparse.Namespace(slot="tts", target=ep)) == 1
    miss_err = capsys.readouterr().err
    assert "FAIL 本次 tts 任务未拉回 03-audio/manifest.json" in miss_err

    (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")
    assert cloud.cmd_pull(argparse.Namespace(slot="tts", target=ep)) == 0
    ok_pull = capsys.readouterr().out
    assert "[OK] 03-audio/manifest.json 结构校验通过" in ok_pull and "[OK] pull 完成" in ok_pull

    # 默认后端切换到 autodl 时，不传 --provider 也能跨后端查找唯一命名槽位状态，且不穿台
    (cfg / "cloud.json").write_text(
        json.dumps({**global_cfg, "provider": "autodl", "providers": {**global_cfg["providers"], "autodl": {"ssh_host": "autodl"}}}),
        encoding="utf-8",
    )
    assert cloud.cmd_status(argparse.Namespace(slot="captions")) == 0
    cap_status = capsys.readouterr().out
    assert "当前后端: colab | 槽位: captions" in cap_status

    assert cloud.cmd_status(argparse.Namespace(provider="colab", slot=None)) == 0
    status_out = capsys.readouterr().out
    assert "多实例并发槽位汇总（共 2 个活跃会话）" in status_out
    assert "colab:captions" in status_out and "ava-lib-captions" in status_out
    assert "colab:tts" in status_out and "ava-tts" in status_out

    # 不带 --slot 执行 down（此时 default 无活跃会话）必须拒绝并提示具体 --slot
    with pytest.raises(SystemExit, match="--slot"):
        cloud.cmd_down(argparse.Namespace(provider=None, slot=None, force=False, rate=None))

    # 只释放 tts 槽位，不影响 captions 槽位
    assert cloud.cmd_down(argparse.Namespace(provider="colab", slot="tts", force=True, rate=None)) == 0
    assert "ava-colab-tts" in unassigned_hosts
    assert "ava-colab-captions" not in unassigned_hosts
    assert not (data / "cloud" / "sessions" / "colab_tts.json").exists()
    assert (data / "cloud" / "sessions" / "colab_captions.json").is_file()

    ledger_entries = [json.loads(line) for line in (data / "cloud" / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert ledger_entries[-1]["slot"] == "tts" and ledger_entries[-1]["provider"] == "colab"

    # 测试 rerate_last_entry 按 slot 精准补单价（即使后来追加了 captions 记录）
    e_cap = cloud.format_ledger_entry(
        "s_cap", "12:00:00", "13:00:00", 3600, 5.3, "lib:demo", ["lib-captions"],
        2.0, provider="colab", billing_unit="cu", rate_cny=5.3,
        note="单价估算：按 cu_rates 记", slot="captions",
    )
    e_tts = cloud.format_ledger_entry(
        "s_tts", "12:00:00", "13:00:00", 3600, 1.3, "02-demo", ["tts"],
        2.0, provider="colab", billing_unit="cu", rate_cny=1.3,
        note="单价估算：按 cu_rates 记", slot="tts",
    )
    rerated_lines, updated = cloud.rerate_last_entry(
        [json.dumps(e_tts, ensure_ascii=False), json.dumps(e_cap, ensure_ascii=False)],
        1.8, "2026-11-18", slot="tts",
    )
    assert updated["slot"] == "tts" and updated["cu"] == 1.8
    assert json.loads(rerated_lines[1])["slot"] == "captions" and json.loads(rerated_lines[1])["cu"] == 5.3


def test_busy_slot_guardrails(monkeypatch, tmp_path):
    now = int(time.time())
    assert cloud.evaluate_slot_busy_guard(
        provider="colab", slot="default", host="ava-colab",
        slot_explicit=False, action="up", active_tasks=[], hold=None,
    ) is None
    # 已过期的 hold 不算忙
    assert cloud.evaluate_slot_busy_guard(
        provider="colab", slot="default", host="ava-colab",
        slot_explicit=False, action="up", active_tasks=[], hold=(now - 7200, now - 10, now),
    ) is None

    msg_unslotted = cloud.evaluate_slot_busy_guard(
        provider="colab", slot="default", host="ava-colab",
        slot_explicit=False, action="up", active_tasks=["ava-lib-captions"], hold=None,
    )
    assert msg_unslotted and "--slot" in msg_unslotted and "--slot auto" in msg_unslotted

    msg_hold = cloud.evaluate_slot_busy_guard(
        provider="colab", slot="default", host="ava-colab",
        slot_explicit=False, action="up", active_tasks=[], hold=(now - 60, now + 1800, now),
    )
    assert msg_hold and "保活 hold 中" in msg_hold

    # 显式指明 --slot default（不带 --recreate）允许沿用当前槽位
    assert cloud.evaluate_slot_busy_guard(
        provider="colab", slot="default", host="ava-colab",
        slot_explicit=True, action="up", active_tasks=["ava-lib-captions"], hold=None, recreate=False,
    ) is None
    # 带 --recreate 即便显式指定槽位也拦截
    msg_recreate = cloud.evaluate_slot_busy_guard(
        provider="colab", slot="default", host="ava-colab",
        slot_explicit=True, action="up", active_tasks=["ava-lib-captions"], hold=None, recreate=True,
    )
    assert msg_recreate and "--recreate" in msg_recreate

    # connect 覆盖正忙或仍在线空闲槽位必须拦截
    msg_conn = cloud.evaluate_slot_busy_guard(
        provider="autodl", slot="default", host="autodl",
        slot_explicit=False, action="connect", active_tasks=["ava-tts"], hold=None,
    )
    assert msg_conn and "孤儿计费" in msg_conn
    msg_conn_idle_online = cloud.evaluate_slot_busy_guard(
        provider="autodl", slot="default", host="autodl",
        slot_explicit=False, action="connect", active_tasks=[], hold=None, online=True,
    )
    assert msg_conn_idle_online and "尚未 down 结算释放" in msg_conn_idle_online

    # 集成校验 cmd_up 与 cmd_connect
    cfg, data = _fake_connect_env(monkeypatch, tmp_path, {
        "active_provider": "autodl",
        "ssh_host": "autodl",
        "server": "old.host",
        "port": 11111,
        "user": "root",
    })
    (data / "cloud").mkdir(parents=True, exist_ok=True)
    (data / "cloud" / "ssh_config").write_text("Host autodl\n    HostName old.host\n    Port 11111\n", encoding="utf-8")
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": ["ava-lib-captions"])
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **kw: _sp.CompletedProcess(cmd, 0, f"{now}\n", ""))

    with pytest.raises(SystemExit, match="当前正忙"):
        cloud.cmd_up(argparse.Namespace(mode="gpu", rate=None, timeout=10, episode=None))

    # 即使原实例在线空闲（无后台任务、无 hold），connect 覆盖成新主机仍拦截
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": [])
    before_local = (cfg / "cloud.local.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="尚未 down 结算释放"):
        cloud.cmd_connect(argparse.Namespace(login=REAL_LOGIN))
    assert (cfg / "cloud.local.json").read_text(encoding="utf-8") == before_local

    # 若原实例已离线但还有未结算会话文件，connect 换新机时必须先把旧会话补计入账簿，且禁止两槽位绑定同一目标
    monkeypatch.setattr(cloud, "time", time)
    sfile = data / "cloud" / "sessions" / "autodl_default.json"
    sfile.parent.mkdir(parents=True, exist_ok=True)
    sfile.write_text(json.dumps({
        "session": "20261118_100000", "provider": "autodl", "slot": "default",
        "billing_unit": "cny", "mode": "gpu", "up": "10:00:00", "up_epoch": time.time() - 600,
        "tasks": ["tts"], "target": "root@old.host:11111", "rate_cny": 2.4,
    }), encoding="utf-8")
    def _reach_after_replace(host: str = "autodl") -> bool:
        if host != "autodl":
            return False
        cur_local = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))
        return cur_local.get("server") == REAL_CONN["server"]

    monkeypatch.setattr(cloud, "is_ssh_reachable", _reach_after_replace)
    monkeypatch.setattr(cloud.time, "sleep", lambda s: None)
    monkeypatch.setattr(cloud, "ensure_models_link", lambda a, g: True)
    assert cloud.cmd_connect(argparse.Namespace(login=REAL_LOGIN)) == 0
    assert not sfile.exists()
    settled_rows = [json.loads(x) for x in (data / "cloud" / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert settled_rows[-1]["session"] == "20261118_100000" and "离线旧会话" in settled_rows[-1]["note"]

    # 不许将同一个目标绑定到两个槽位
    with pytest.raises(SystemExit, match="已绑定"):
        cloud.cmd_connect(argparse.Namespace(login=REAL_LOGIN, slot="gpu2"))

    # 不许将 colab-drive 两个槽位绑定到同一个 Drive 队列目录
    drive_dir = tmp_path / "MyDrive" / "ava_cloud_shared"
    drive_dir.parent.mkdir(parents=True, exist_ok=True)
    assert cloud.cmd_connect(argparse.Namespace(provider="colab-drive", slot="default", drive_root=str(drive_dir), login=None)) == 0
    with pytest.raises(SystemExit, match="互相误杀"):
        cloud.cmd_connect(argparse.Namespace(provider="colab-drive", slot="tts", drive_root=str(drive_dir), login=None))


def test_parser_accepts_slot_and_instance_across_all_subcommands():
    ap = cloud.build_parser()
    cases = [
        (["connect", "--slot", "tts"], "tts"),
        (["up", "--slot", "auto"], "auto"),
        (["doctor", "--slot", "captions"], "captions"),
        (["status", "--slot", "tts"], "tts"),
        (["hold", "--slot", "tts"], "tts"),
        (["release", "--slot", "tts"], "tts"),
        (["sync-code", "--slot", "tts"], "tts"),
        (["push", "ep1", "--slot", "tts"], "tts"),
        (["run", "--slot", "gpu2", "ep1", "tts"], "gpu2"),
        (["pull", "ep1", "--slot", "tts"], "tts"),
        (["lib-push", "pool", "SP01", "--slot", "captions"], "captions"),
        (["lib-captions", "pool", "SP01", "--slot", "captions"], "captions"),
        (["lib-pull", "pool", "SP01", "--slot", "captions"], "captions"),
        (["logs", "ava-tts", "--slot", "tts"], "tts"),
        (["attach", "--slot", "tts"], "tts"),
        (["down", "--slot", "tts"], "tts"),
        (["exec", "ls", "--instance", "gpu2"], "gpu2"),
        (["relocate-data", "--instance", "gpu2"], "gpu2"),
        (["clean-frames", "--instance", "gpu2"], "gpu2"),
        (["fix-env", "--instance", "gpu2"], "gpu2"),
    ]
    for argv, expected_slot in cases:
        ns = ap.parse_args(argv)
        assert getattr(ns, "slot", None) == expected_slot, f"{argv} 解析 slot 失败"
        ns_before = ap.parse_args(["--instance", expected_slot, *argv[:1], *[x for x in argv[1:] if x not in ("--slot", "--instance", expected_slot)]])
        assert getattr(ns_before, "slot", None) == expected_slot

    # disallow_abbrev=False：禁止 --prov / --sl 等缩写被 argparse 接收
    for bad_argv in (["up", "--prov", "colab"], ["status", "--sl", "auto"], ["--inst", "tts", "status"]):
        with pytest.raises(SystemExit):
            ap.parse_args(bad_argv)

    # cloud run 尾部透传参数中携带 --slot，由 _extract_cloud_flags_from_extra 提取而不污染 extra
    ns_run_tail = ap.parse_args(["run", "ep1", "tts", "--slot", "tts", "--redo", "2"])
    prov, slot_ex, clean = cloud._extract_cloud_flags_from_extra(ns_run_tail.extra)
    assert prov is None and slot_ex == "tts" and clean == ["--redo", "2"]
    for bad_extra in (["--slot="], ["--provider=aws"], ["--slot", "../bad"]):
        with pytest.raises(ValueError):
            cloud._extract_cloud_flags_from_extra(bad_extra)


def test_concurrent_cmd_up_preserves_all_slots_and_auto_allocation(monkeypatch, tmp_path):
    import threading
    from pipeline import cloud_colab_boot

    cfg, data = _fake_connect_env(monkeypatch, tmp_path, {})
    (cfg / "cloud.json").write_text(
        json.dumps({
            "provider": "colab",
            "providers": {
                "colab": {
                    "transport": "ssh", "ssh_host": "ava-colab", "billing_unit": "cu",
                    "cu_rate_fallback": 1.5, "cu_rates": {"T4": 1.3},
                    "remote_root": "/content/ava", "remote_models": "/content/models",
                    "remote_data_disk": "/content", "remote_log_dir": "/content/logs",
                    "remote_python": "/content/venv/bin/python", "idle_shutdown_seconds": 300,
                }
            },
        }),
        encoding="utf-8",
    )
    prof_dir = data / "cloud" / "colab-browser-profile-firefox"
    prof_dir.mkdir(parents=True)
    (prof_dir / "cookies.sqlite").write_bytes(b"cookie")
    monkeypatch.setattr(cloud.shutil, "which", lambda name: "/opt/homebrew/bin/cloudflared")
    monkeypatch.setattr(cloud, "forget_known_host", lambda conn: None)

    boot_seq = 0
    boot_mu = threading.Lock()
    recorded_excludes: list[tuple[str, set[str]]] = []

    def fake_boot(nb_url, *, profile_dir, timeout_s=300, slot="default", exclude_hosts=(), _lock_held=False, recreate=False):
        nonlocal boot_seq
        assert _lock_held is True
        time.sleep(0.05)
        with boot_mu:
            boot_seq += 1
            n = boot_seq
        recorded_excludes.append((slot, set(exclude_hosts)))
        return f"root@conc-{n}-{slot}.trycloudflare.com"

    monkeypatch.setattr(cloud_colab_boot, "auto_boot_colab_ssh", fake_boot)

    def fake_reach(host: str = "autodl") -> bool:
        if not (cfg / "cloud.local.json").exists():
            return False
        local_now = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))
        for s in cloud.list_configured_slots(local_now, "colab"):
            p = cloud.provider_profile(local_now, "colab", slot=s)
            if p.get("ssh_host") == host and p.get("server"):
                return True
        return False

    monkeypatch.setattr(cloud, "is_ssh_reachable", fake_reach)
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 0, "NVIDIA T4, 15360\n" if "query-gpu" in cmd else "111\n", ""))

    errors: list[BaseException] = []
    def _run_up(sl: str):
        try:
            rc = cloud.cmd_up(argparse.Namespace(
                provider="colab", slot=sl, boot_mode="browser", mode=None, rate=None, timeout=30,
                episode=None, no_auto_boot=False, recreate=False, notebook_url=None, browser_profile=None,
            ))
            assert rc == 0
        except BaseException as exc:
            errors.append(exc)

    # 双线程同时 --slot auto 开机：分别分配到 default 与 gpu2，互不覆盖 cloud.local.json 与 ssh_config
    t1 = threading.Thread(target=_run_up, args=("auto",))
    t2 = threading.Thread(target=_run_up, args=("auto",))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert errors == []

    local_saved = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))
    assert local_saved["profiles"]["colab"]["server"].startswith("conc-")
    assert local_saved["profiles"]["colab"]["slots"]["gpu2"]["server"].startswith("conc-")
    ssh_txt = (data / "cloud" / "ssh_config").read_text(encoding="utf-8")
    assert "Host ava-colab\n" in ssh_txt and "Host ava-colab-gpu2\n" in ssh_txt
    assert {s for s, _ in recorded_excludes} == {"default", "gpu2"}
    assert len(recorded_excludes[1][1]) >= 1

    # 新槽位缺省应默认带 proxy_type=colab_cli；显式 --boot-mode browser 才检查 cloudflared
    assert cloud.provider_profile({}, "colab", slot="fresh")["proxy_type"] == "colab_cli"
    monkeypatch.setattr(cloud.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit, match="cloudflared"):
        cloud.cmd_up(argparse.Namespace(provider="colab", slot="fresh", boot_mode="browser", timeout=5))


def test_rerate_last_entry_isolates_provider_and_recreate_settles_old_session(monkeypatch, tmp_path):
    from pipeline import cloud_colab_boot

    e_colab = cloud.format_ledger_entry(
        "s_col", "10:00:00", "11:00:00", 3600, 2.0, "ep1", ["tts"],
        2.0, provider="colab", billing_unit="cu", rate_cny=2.0,
        note="单价估算：cu", slot="default",
    )
    e_autodl = cloud.format_ledger_entry(
        "s_ad", "09:00:00", "10:00:00", 3600, 2.4, "ep1", ["tts"],
        0.35, provider="autodl", billing_unit="cny", rate_cny=2.4,
        note="单价估算：cny", slot="default",
    )
    # autodl down --rate 补单价时，绝不能改写最近那条 colab 记录（CU 币种）
    new_lines, upd = cloud.rerate_last_entry(
        [json.dumps(e_autodl, ensure_ascii=False), json.dumps(e_colab, ensure_ascii=False)],
        6.98, "2026-11-18", slot="default", provider="autodl",
    )
    assert upd["session"] == "s_ad" and upd["rate_cny"] == 6.98
    assert json.loads(new_lines[1])["session"] == "s_col" and json.loads(new_lines[1])["rate_cu"] == 2.0

    # --recreate 重建前应先把原 colab 会话结算进 ledger 并给旧 host 发 runtime.unassign
    cfg, data = _fake_connect_env(monkeypatch, tmp_path, {
        "profiles": {"colab": {"server": "old.trycloudflare.com", "user": "root", "proxy_type": "cloudflared"}},
    })
    (cfg / "cloud.json").write_text(
        json.dumps({"providers": {"colab": {"ssh_host": "ava-colab", "billing_unit": "cu", "cu_rate_fallback": 1.5, "remote_root": "/content/ava", "remote_models": "/content/m", "remote_data_disk": "/content", "remote_log_dir": "/content/l", "remote_python": "/content/venv/bin/python"}}}),
        encoding="utf-8",
    )
    prof_dir = data / "cloud" / "colab-browser-profile-firefox"
    prof_dir.mkdir(parents=True)
    (prof_dir / "cookies.sqlite").write_bytes(b"cookie")
    sfile = data / "cloud" / "sessions" / "colab_default.json"
    sfile.parent.mkdir(parents=True, exist_ok=True)
    sfile.write_text(json.dumps({
        "session": "old_col_sess", "provider": "colab", "slot": "default", "billing_unit": "cu",
        "mode": "gpu", "up": "09:00:00", "up_epoch": time.time() - 1200, "tasks": [], "target": "root@old.trycloudflare.com",
    }), encoding="utf-8")

    monkeypatch.setattr(cloud.shutil, "which", lambda n: "/opt/homebrew/bin/cloudflared")
    monkeypatch.setattr(cloud, "forget_known_host", lambda c: None)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": [])
    monkeypatch.setattr(cloud.time, "sleep", lambda _s: None)
    unassign_sent = False
    unassign_polls = 0
    old_disconnected = False

    def _recreate_ssh_reachable(host: str = "autodl") -> bool:
        nonlocal unassign_polls, old_disconnected
        cur_local = json.loads((cfg / "cloud.local.json").read_text(encoding="utf-8"))
        if cur_local.get("profiles", {}).get("colab", {}).get("server") == "new.trycloudflare.com":
            return True
        if unassign_sent:
            unassign_polls += 1
            if unassign_polls >= 3:
                old_disconnected = True
                return False
        return True

    monkeypatch.setattr(cloud, "is_ssh_reachable", _recreate_ssh_reachable)
    ssh_cmds: list[str] = []

    def _recreate_ssh(cmd: str, **k):
        nonlocal unassign_sent
        ssh_cmds.append(cmd)
        if "runtime.unassign" in cmd:
            unassign_sent = True
        return _sp.CompletedProcess(cmd, 0, "Tesla T4, 15360\n" if "query-gpu" in cmd else "99\n", "")

    monkeypatch.setattr(cloud, "_ssh", _recreate_ssh)

    def _recreate_boot(*a, **k):
        assert old_disconnected is True, "必须等旧 Colab 隧道断开后再进 auto_boot_colab_ssh"
        return "root@new.trycloudflare.com"

    monkeypatch.setattr(cloud_colab_boot, "auto_boot_colab_ssh", _recreate_boot)

    assert cloud.cmd_up(argparse.Namespace(provider="colab", slot="default", boot_mode="browser", mode=None, rate=None, timeout=30, episode=None, no_auto_boot=False, recreate=True, notebook_url=None, browser_profile=None)) == 0
    assert any("runtime.unassign" in c for c in ssh_cmds)
    assert old_disconnected is True and unassign_polls >= 3
    ledger_rows = [json.loads(x) for x in (data / "cloud" / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert ledger_rows[-1]["session"] == "old_col_sess"


def test_cmd_connect_colab_gpu_failure_returns_1_and_lock_rejects_duplicate_target(monkeypatch, tmp_path, capsys):
    cfg, _ = _fake_connect_env(monkeypatch, tmp_path, {})
    (cfg / "cloud.json").write_text(
        json.dumps({"providers": {"colab": {"ssh_host": "ava-colab", "billing_unit": "cu"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cloud.shutil, "which", lambda _name: "/opt/homebrew/bin/cloudflared")
    monkeypatch.setattr(cloud, "forget_known_host", lambda _conn: None)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host="autodl": True)
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **kw: _sp.CompletedProcess(cmd, 1, "", "nvidia-smi not found"))

    rc = cloud.cmd_connect(argparse.Namespace(provider="colab", login="https://broken-gpu.trycloudflare.com"))
    assert rc == 1
    out = capsys.readouterr()
    assert "FAIL" in out.out

    # 模拟并发窗口：入口读取了旧 local 快照后，另一终端已在锁内先把该隧道写入 default 槽位；锁内重读仍必须拦截重复绑定
    cfg_g, _ = cloud.load_cloud_config()
    stale_local = {}
    with pytest.raises(SystemExit, match="已绑定在"):
        cloud._apply_ssh_profile_connection(
            cfg_g,
            stale_local,
            cfg / "cloud.local.json",
            "colab",
            {"user": "root", "server": "broken-gpu.trycloudflare.com", "port": 22, "proxy_type": "cloudflared"},
            slot="captions",
            reject_duplicate_target=True,
        )



def test_voice_json虽git忽略但非local_cloud同步上云后voice_cloud完整继承(tmp_path, monkeypatch):
    """D107 + 方案 B：config/voice.json 不进 git，但仍属于需同步到云端的运行时配置（非 *.local.json）。"""
    import shutil
    from pipeline import cloud_drive, tts

    repo = tmp_path / "repo"
    cfg = repo / "config"
    ep = repo / "data" / "episodes" / "ep-demo"
    drive_root = tmp_path / "MyDrive" / "ava_cloud"
    (repo / "pipeline").mkdir(parents=True)
    (repo / "pipeline" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='ava'\n", encoding="utf-8")
    cfg.mkdir(parents=True)
    ep.mkdir(parents=True)
    (ep / "02-script.md").write_text("## 段落 1\n\n配音：测试。\n", encoding="utf-8")

    # 造本机私有 config/voice.json 与凭据 config/cloud.local.json，另放真实的 voice.cloud.json
    voice_data = json.loads((cloud.paths.CONFIG / "voice.example.json").read_text(encoding="utf-8"))
    voice_data["ref_audio"] = "data/voice/reference/seg6.wav"
    voice_data["readings"]["AM02:00"] = "Gozen Niji"
    voice_data["titles"]["My Dearest"] = 1.44
    (cfg / "voice.json").write_text(json.dumps(voice_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    shutil.copy2(cloud.paths.CONFIG / "voice.cloud.json", cfg / "voice.cloud.json")
    (cfg / "cloud.local.json").write_text('{"api_token": "SECRET"}', encoding="utf-8")

    # 1. code_manifest 与 build_sync_up_files 必须包含 config/voice.json 并过滤 *.local.json
    mf = cloud.code_manifest(repo)
    assert "config/voice.json" in mf and "config/voice.cloud.json" in mf
    assert "config/cloud.local.json" not in mf

    monkeypatch.setattr(cloud.paths, "ROOT", repo)
    pairs = cloud.build_sync_up_files(ep, ["02-script.md", "config/"], "/remote/ep", "/remote")
    assert (f"{cfg}/", "/remote/config") in pairs

    # 2. colab-drive staging + sync_code_to_drive 后，远端工作目录加载 voice.cloud.json 能继承完整本机资产
    cloud_drive.sync_code_to_drive(drive_root, repo, mf)
    cloud_drive.stage_episode_inputs(drive_root, ep, "data/episodes/ep-demo", ["config/"], repo)
    remote_cfg = drive_root / "code" / "config"
    assert (remote_cfg / "voice.json").is_file()
    assert not (remote_cfg / "cloud.local.json").exists()

    monkeypatch.setattr(tts.paths, "CONFIG", remote_cfg)
    cloud_voice = tts.load_config(remote_cfg / "voice.cloud.json")
    assert cloud_voice["engine"] == "qwen3_tts_cuda"
    assert cloud_voice["ref_audio"] == "data/voice/reference/seg6.wav"
    assert cloud_voice["readings"]["AM02:00"] == "Gozen Niji"
    assert cloud_voice["titles"]["My Dearest"] == 1.44


def test_cloud_push_auto_syncs_voice_ref_and_icl_anchor(tmp_path: Path, monkeypatch):
    """voice.json / voice.cloud.json 配的 ref_audio 与 icl_anchor_audio 自动随 cloud push 同步，
    防止换新云端实例或替换锚点后漏传文件。"""
    from pipeline import cloud_drive

    repo = tmp_path / "repo"
    cfg = repo / "config"
    ref_dir = repo / "data" / "voice" / "reference"
    ep = repo / "data" / "episodes" / "ep-demo"
    drive_root = tmp_path / "drive"
    cfg.mkdir(parents=True)
    ref_dir.mkdir(parents=True)
    ep.mkdir(parents=True)
    (ep / "02-script.md").write_text("# demo\n", encoding="utf-8")
    (ref_dir / "seg6.wav").write_bytes(b"RIFF_SEG6")
    (ref_dir / "seg6_zh_anchor.wav").write_bytes(b"RIFF_ANCHOR")

    (cfg / "voice.json").write_text(json.dumps({
        "engine": "qwen3_tts",
        "ref_audio": "data/voice/reference/seg6.wav",
        "icl_anchor_audio": "data/voice/reference/seg6_zh_anchor.wav",
        "icl_anchor_text": "中性中文锚点。",
    }, ensure_ascii=False), encoding="utf-8")
    (cfg / "voice.cloud.json").write_text(json.dumps({
        "_extends": "voice.json",
        "engine": "qwen3_tts_cuda",
    }, ensure_ascii=False), encoding="utf-8")

    # 1. voice_reference_sync_items 解析 _extends 并返回去重保序的 data/ 相对路径
    items = cloud.voice_reference_sync_items(cfg)
    assert items == [
        "data/voice/reference/seg6.wav",
        "data/voice/reference/seg6_zh_anchor.wav",
    ]

    # 2. SSH 上行：data/ 条目按仓库根解析并落到远端仓库根
    monkeypatch.setattr(cloud.paths, "ROOT", repo)
    pairs = cloud.build_sync_up_files(ep, ["02-script.md", *items], "/remote/ep", "/remote")
    assert (str(ref_dir / "seg6.wav"), "/remote/data/voice/reference/seg6.wav") in pairs
    assert (
        str(ref_dir / "seg6_zh_anchor.wav"),
        "/remote/data/voice/reference/seg6_zh_anchor.wav",
    ) in pairs

    # 3. colab-drive 上行：data/ 条目暂存到 staging/data/...
    staged = cloud_drive.stage_episode_inputs(
        drive_root, ep, "data/episodes/ep-demo", ["02-script.md", *items], repo
    )
    assert "data/voice/reference/seg6_zh_anchor.wav" in staged
    assert (drive_root / "staging" / "data" / "voice" / "reference" / "seg6_zh_anchor.wav").read_bytes() == b"RIFF_ANCHOR"

    # 4. 非 data/ 或越界路径一律忽略，不把任意宿主路径塞进 rsync
    (cfg / "voice.cloud.json").write_text(json.dumps({
        "ref_audio": "/etc/passwd",
        "icl_anchor_audio": "../outside.wav",
    }), encoding="utf-8")
    assert cloud.voice_reference_sync_items(cfg) == []

    # 5. 分段多音色 voices 表（跨 _extends 合并）：收集全部合法 data/ 路径并忽略 _note 与越界路径
    (cfg / "voice.json").write_text(json.dumps({
        "ref_audio": "data/voice/reference/seg6.wav",
        "voices": {
            "_note": "双人",
            "caocao": {"ref_audio": "data/voice/reference/caocao.wav"},
            "bad": {"ref_audio": "/etc/shadow"},
        },
    }, ensure_ascii=False), encoding="utf-8")
    (cfg / "voice.cloud.json").write_text(json.dumps({
        "_extends": "voice.json",
        "voices": {
            "liubei": {
                "ref_audio": "data/voice/reference/liubei.wav",
                "icl_anchor_audio": "data/voice/reference/liubei_anchor.wav",
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    assert cloud.voice_reference_sync_items(cfg) == [
        "data/voice/reference/seg6.wav",
        "data/voice/reference/caocao.wav",
        "data/voice/reference/liubei.wav",
        "data/voice/reference/liubei_anchor.wav",
    ]

    # 6. P1-2 & P2-3：子配置只覆写 caocao.cpm 时字段级合并保留其 ref_audio，并忽略保留键 default
    (cfg / "voice.cloud.json").write_text(json.dumps({
        "_extends": "voice.json",
        "voices": {
            "caocao": {"cpm": 180},
            "default": {"ref_audio": "data/voice/reference/should_ignore.wav"},
            "liubei": {
                "ref_audio": "data/voice/reference/liubei.wav",
                "icl_anchor_audio": "data/voice/reference/liubei_anchor.wav",
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    items_merged = cloud.voice_reference_sync_items(cfg)
    assert items_merged == [
        "data/voice/reference/seg6.wav",
        "data/voice/reference/caocao.wav",
        "data/voice/reference/liubei.wav",
        "data/voice/reference/liubei_anchor.wav",
    ]

    # 7. P0-4：colab-drive 完整闭环 stage_episode_inputs → sync_drive_code_to_work → copy_staging_to_work
    from tools import colab_worker

    (ref_dir / "caocao.wav").write_bytes(b"RIFF_CC")
    (ref_dir / "liubei.wav").write_bytes(b"RIFF_LB")
    (ref_dir / "liubei_anchor.wav").write_bytes(b"RIFF_LB_ANC")
    cloud_drive.stage_episode_inputs(
        drive_root, ep, "data/episodes/ep-demo", ["config/", "02-script.md", *items_merged], repo
    )
    work_dir = tmp_path / "colab_work"
    colab_worker.sync_drive_code_to_work(drive_root, work_dir)
    colab_worker.copy_staging_to_work(drive_root, {"ep_rel_path": "data/episodes/ep-demo"}, work_dir)
    assert (work_dir / "data/voice/reference/seg6.wav").read_bytes() == b"RIFF_SEG6"
    assert (work_dir / "data/voice/reference/caocao.wav").read_bytes() == b"RIFF_CC"
    assert (work_dir / "data/voice/reference/liubei.wav").read_bytes() == b"RIFF_LB"
    assert (work_dir / "data/voice/reference/liubei_anchor.wav").read_bytes() == b"RIFF_LB_ANC"

    # 8. 2026-12-06：emotions 表内的 icl_anchor_audio 自动随 cloud push 上行（去重、忽略 _note/null/越界路径）
    (cfg / "voice.json").write_text(json.dumps({
        "ref_audio": "data/voice/reference/seg6.wav",
        "icl_anchor_audio": "data/voice/reference/seg6_zh_anchor.wav",
        "emotions": {
            "_note": "情绪锚点",
            "平静叙述": {},
            "轻快吐槽": {
                "icl_anchor_audio": "data/voice/reference/seg6_zh_lively.wav",
                "icl_anchor_text": "轻快。",
            },
            "递进强调": {
                "icl_anchor_audio": "data/voice/reference/seg6_zh_emphatic.wav",
                "icl_anchor_text": "强调。",
            },
            "激越陈词": {
                "icl_anchor_audio": "data/voice/reference/seg6_zh_emphatic.wav",
                "icl_anchor_text": "强调。",
            },
            "越界测试": {
                "icl_anchor_audio": "../outside_emo.wav",
                "icl_anchor_text": "越界。",
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    (cfg / "voice.cloud.json").write_text(json.dumps({
        "_extends": "voice.json",
        "engine": "qwen3_tts_cuda",
        "emotions": {
            "云端追加": {
                "icl_anchor_audio": "data/voice/reference/seg6_zh_extra.wav",
                "icl_anchor_text": "追加。",
            },
        },
    }, ensure_ascii=False), encoding="utf-8")
    assert cloud.voice_reference_sync_items(cfg) == [
        "data/voice/reference/seg6.wav",
        "data/voice/reference/seg6_zh_anchor.wav",
        "data/voice/reference/seg6_zh_lively.wav",
        "data/voice/reference/seg6_zh_emphatic.wav",
        "data/voice/reference/seg6_zh_extra.wav",
    ]


# ---------------------------------------------------------------------------
# 2026-12-05 端云重构专项测试：日志统一/过滤/wait、骨架自愈/存活探针、pull 去噪、Colab CLI 主后端
# ---------------------------------------------------------------------------


def test_filter_remote_task_log_strips_ml_noise_and_keeps_errors_and_progress():
    raw = "\n".join([
        "SoX could not be found!",
        "Warning: flash-attn is not installed. Will only run the manual PyTorch version.",
        "WARNING: All log messages before absl::InitializeLog() is called are written to STDERR",
        "I0000 00:00:1733 cpu_feature_guard.cc:182] This TensorFlow binary is optimized",
        "UserWarning: Pandas requires version '1.3.6' or newer of 'bottleneck'",
        "Fetching 12 files:  50%|█████     | 6/12 [00:01<00:01]\rFetching 12 files: 100%|██████████| 12/12",
        "载入 /content/models/Qwen3-TTS-12Hz-1.7B-Base …",
        "OK   段落 1  12.4s  CER   0%  1 次  开场白…",
        "FAIL 找不到 data/library，请先执行 ./pipeline/preflight.sh --init",
        "Traceback (most recent call last):",
        "RuntimeError: cuda out of memory",
    ])
    filtered, dropped = cloud.filter_remote_task_log(raw)
    assert dropped >= 5
    assert "SoX could not be found" not in filtered
    assert "flash-attn is not installed" not in filtered
    assert "absl::InitializeLog" not in filtered
    assert "cpu_feature_guard" not in filtered
    assert "bottleneck" not in filtered
    # 真实进度与真实错误绝不能被滤掉
    assert "OK   段落 1" in filtered
    assert "FAIL 找不到 data/library" in filtered
    assert "Traceback (most recent call last):" in filtered
    assert "RuntimeError: cuda out of memory" in filtered


def test_cmd_logs_and_cmd_wait_unified_path_and_structured_states(monkeypatch, capsys):
    _no_config(monkeypatch)
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"remote_root": "/r", "remote_log_dir": "/r/logs"}, {}))
    seen_cmds: list[str] = []

    noisy_log = (
        "SoX could not be found!\n"
        "Warning: flash-attn is not installed\n"
        "OK   段落 1  8.2s  CER  0%  1 次  测试…\n"
    )

    def fake_ssh_logs(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        seen_cmds.append(cmd)
        return _sp.CompletedProcess(cmd, 0, noisy_log, "")

    monkeypatch.setattr(cloud, "_ssh", fake_ssh_logs)
    # 同时支持 --session 与默认过滤 / --raw
    assert cloud.cmd_logs(argparse.Namespace(session="ava-tts", session_opt="ava-tts", follow=False, lines=20, raw=False)) == 0
    out = capsys.readouterr().out
    assert "OK   段落 1" in out and "SoX could not be found" not in out and "已过滤" in out
    assert "/r/logs/ava-tts.log" in seen_cmds[-1]

    assert cloud.cmd_logs(argparse.Namespace(session="ava-tts", session_opt=None, follow=False, lines=20, raw=True)) == 0
    raw_out = capsys.readouterr().out
    assert "SoX could not be found" in raw_out

    # cloud wait: running -> succeeded 状态机
    probes = iter([
        f"{cloud._PROBE_ALIVE_MARK}\n1\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\nOK   段落 1  8.2s  CER 0%  1 次  a\n",
        f"{cloud._PROBE_ALIVE_MARK}\n0\n{cloud._PROBE_EXIT_MARK}\n0\n{cloud._PROBE_LOG_MARK}\nOK   段落 1  8.2s  CER 0%  1 次  a\nOK   段落 2  9.1s  CER 0%  1 次  b\nOK 2 段，总时长 0.3 分钟\n",
    ])
    monkeypatch.setattr(cloud.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 0, next(probes), ""))
    rc_ok = cloud.cmd_wait(argparse.Namespace(session="ava-tts", session_opt=None, interval=1.0, timeout=60.0, raw=False))
    assert rc_ok == 0
    wait_out = capsys.readouterr().out
    assert "state=running" in wait_out and "state=succeeded" in wait_out and "已完成段数=2" in wait_out

    # cloud wait: failed 状态直接返回退出码 1 并吐出根因
    fail_probe = (
        f"{cloud._PROBE_ALIVE_MARK}\n0\n{cloud._PROBE_EXIT_MARK}\n1\n{cloud._PROBE_LOG_MARK}\n"
        "SoX could not be found!\nFAIL 找不到 data/library\n"
    )
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 0, fail_probe, ""))
    rc_fail = cloud.cmd_wait(argparse.Namespace(session="ava-tts", session_opt=None, interval=1.0, timeout=60.0, raw=False))
    assert rc_fail == 1
    fail_err = capsys.readouterr().err
    assert "state=failed" in fail_err and "FAIL 找不到 data/library" in fail_err


def test_remote_skeleton_self_heal_and_startup_alive_probe_catches_instant_crash(monkeypatch, tmp_path, capsys):
    _no_config(monkeypatch)
    ep = tmp_path / "data" / "episodes" / "ep1"
    ep.mkdir(parents=True)
    monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (ep, "data/episodes/ep1"))
    monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"remote_root": "/r", "remote_log_dir": "/r/logs"}, {}))
    monkeypatch.setattr(cloud, "STARTUP_PROBE_WAIT_S", 0.0)

    cmds: list[str] = []

    def fake_ssh_crash(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        cmds.append(cmd)
        if ".ava_code_manifest.py" in cmd:
            return _sp.CompletedProcess(cmd, 0, _remote_manifest() + "\n", "")
        if cloud._PROBE_ALIVE_MARK in cmd:
            return _sp.CompletedProcess(
                cmd,
                0,
                f"{cloud._PROBE_ALIVE_MARK}\n0\n{cloud._PROBE_EXIT_MARK}\n1\n{cloud._PROBE_LOG_MARK}\n"
                "FAIL 找不到 data/library\n",
                "",
            )
        return _sp.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cloud, "_ssh", fake_ssh_crash)
    rc = cloud.cmd_run(argparse.Namespace(task="tts", target=ep, extra=[]))
    assert rc == 1, "远端任务启动即挂绝不能假报 [OK]"
    err = capsys.readouterr().err
    assert "启动后立即退出" in err and "FAIL 找不到 data/library" in err
    # 同时验证在启动前自动补齐了远端 data/{library,episodes,voice,cloud} 骨架
    assert any("/r/data/library" in c and "/r/data/episodes" in c for c in cmds)


def test_cmd_pull_probes_remote_existence_and_skips_absent_optional_silently(monkeypatch, tmp_path, capsys):
    _no_config(monkeypatch)
    ep = tmp_path / "data" / "episodes" / "ep1"
    (ep / "03-audio").mkdir(parents=True)
    (ep / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")
    sfile = tmp_path / "active_session.json"
    sfile.write_text(json.dumps({"session": "s1", "tasks": ["tts"]}), encoding="utf-8")

    monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (ep, "data/episodes/ep1"))
    monkeypatch.setattr(cloud, "session_file_for", lambda *a, **k: sfile)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": [])

    # 仅第 0 项（03-audio/）存在于远端，其余 3 项可选目录不存在；同时混入 MOTD 纯数字噪声验证 P2-7 哨兵
    def fake_ssh(cmd, host="autodl", check=True, timeout=60, capture_output=True):
        if "[ -e " in cmd:
            return _sp.CompletedProcess(cmd, 0, f"1\n2\n{cloud._REMOTE_EXISTS_MARK}0\n", "")
        return _sp.CompletedProcess(cmd, 0, "", "")

    rsync_calls: list[list[str]] = []

    def fake_subprocess_run(argv, **kw):
        rsync_calls.append(list(argv))
        return _sp.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(cloud, "_ssh", fake_ssh)
    monkeypatch.setattr(cloud.subprocess, "run", fake_subprocess_run)

    rc = cloud.cmd_pull(argparse.Namespace(target=ep))
    assert rc == 0
    out = capsys.readouterr().out
    assert len(rsync_calls) == 1, f"只应 rsync 远端真实存在的 03-audio/，不应盲扫可选目录: {rsync_calls}"
    assert "03-audio/" in " ".join(rsync_calls[0])
    assert "退出码 23" not in out and "warning: child exited" not in out


def test_colab_cli_primary_cmd_up_cu_rate_info_and_cmd_down_stops_cli(monkeypatch, tmp_path, capsys):
    from pipeline import cloud_colab_cli

    cfg, data = _fake_connect_env(monkeypatch, tmp_path, {"active_provider": "colab"})
    (cfg / "cloud.json").write_text(
        json.dumps({
            "provider": "colab",
            "providers": {
                "colab": {
                    "ssh_host": "ava-colab",
                    "billing_unit": "cu",
                    "boot_mode": "cli",
                    "default_gpu": "T4",
                    "cu_rates": {"T4": 1.96},
                    "cu_rate_fallback": 1.96,
                    "budget_per_episode_cu": 1.5,
                    "remote_root": "/content/anime-video-agent",
                    "remote_models": "/content/models",
                    "remote_data_disk": "/content",
                    "remote_log_dir": "/content/logs",
                    "remote_python": "/content/venv/bin/python",
                    "drive_cache_dir": "/content/drive/MyDrive/ava_cache",
                }
            },
        }),
        encoding="utf-8",
    )
    key = tmp_path / "id_ed25519"
    key.write_text("KEY\n", encoding="utf-8")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAA user@host\n", encoding="utf-8")

    monkeypatch.setattr(cloud_colab_cli, "require_colab_cli_command", lambda explicit_bin=None: ["/usr/local/bin/colab"])
    monkeypatch.setattr(cloud_colab_cli, "resolve_colab_cli_command", lambda explicit_bin=None: ["/usr/local/bin/colab"])
    monkeypatch.setattr(cloud_colab_cli, "resolve_ssh_identity", lambda explicit=None: key)
    monkeypatch.setattr(
        cloud_colab_cli,
        "check_auth_status",
        lambda *, sessions_file, cli_cmd, auth_provider=None: (True, "user@example.com", {"email": "user@example.com"}),
    )
    alloc_calls: list[tuple] = []
    monkeypatch.setattr(cloud_colab_cli, "try_mount_drive_noninteractive", lambda *a, **k: (True, "mounted"))
    monkeypatch.setattr(cloud_colab_cli, "start_kernel_unassign_watcher", lambda *a, **k: True)
    stopped: list[str] = []
    monkeypatch.setattr(cloud_colab_cli, "stop_colab_runtime", lambda name, **kw: stopped.append(name) or (True, "stopped"))

    sessions_file = cloud_colab_cli.colab_cli_sessions_file()
    ssh_calls: list[str] = []
    monkeypatch.setattr(cloud, "forget_known_host", lambda c: None)

    def fake_ssh(cmd, host="ava-colab", check=True, timeout=60, capture_output=True):
        ssh_calls.append(cmd)
        if "nvidia-smi -L" in cmd:
            return _sp.CompletedProcess(cmd, 0, "GPU 0: Tesla T4\n", "")
        if "nvidia-smi --query-gpu" in cmd:
            return _sp.CompletedProcess(cmd, 0, "Tesla T4, 15360\n", "")
        return _sp.CompletedProcess(cmd, 0, "4321\n", "")

    def alloc_then_online(name, **kw):
        alloc_calls.append((name, kw))
        sessions_file.parent.mkdir(parents=True, exist_ok=True)
        sessions_file.write_text(
            json.dumps({name: {"endpoint": "m-s-live", "url": "https://x.colab.google"}}),
            encoding="utf-8",
        )
        return "Allocated T4"

    monkeypatch.setattr(cloud_colab_cli, "allocate_colab_runtime", alloc_then_online)
    monkeypatch.setattr(cloud, "_ssh", fake_ssh)

    rc_up = cloud.cmd_up(
        argparse.Namespace(
            provider="colab", slot=None, mode=None, gpu="T4", high_mem=False, no_drive=False,
            boot_mode=None, identity=None, cli_bin=None, rate=None, timeout=30,
            episode="ep-test", no_auto_boot=False, recreate=False, browser_profile=None, notebook_url=None,
        )
    )
    assert rc_up == 0
    captured = capsys.readouterr()
    assert alloc_calls and alloc_calls[0][0] == "ava-default"
    assert "INFO 单价未显式指定" in captured.out
    assert "WARN 没报单价" not in captured.err, "Colab 匹配 cu_rates 时只打 INFO，不再刷刺眼 WARN"

    ssh_conf = (data / "cloud" / "ssh_config").read_text(encoding="utf-8")
    assert "pipeline.cloud_colab_cli proxy" in ssh_conf
    assert "ControlPersist 600" in ssh_conf

    # 验证真实 is_ssh_reachable 对离线 colab_cli 槽位零网络短路（不触发 _ssh）
    sessions_file.write_text("{}", encoding="utf-8")
    before_ssh = len(ssh_calls)
    assert cloud.is_ssh_reachable("ava-colab") is False
    assert len(ssh_calls) == before_ssh, "sessions.json 无记录时 is_ssh_reachable 必须零网络短路"

    # 恢复 sessions.json 并将 SSH 置为不可达，验证 P0-2：即使不可达，cmd_down 仍必须调 stop_colab_runtime
    sessions_file.write_text(
        json.dumps({"ava-default": {"endpoint": "m-s-live", "url": "https://x.colab.google"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: False)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="ava-colab": [])
    rc_down = cloud.cmd_down(argparse.Namespace(provider="colab", slot=None, force=False, rate=None))
    assert rc_down == 0
    assert stopped == ["ava-default"]


def test_tts_display_model_ref_uses_resolved_cloud_model_in_real_run_log(monkeypatch, tmp_path, capsys):
    """P2-10 回归：走真实 tts.run 引擎加载路径打印 _display_model_ref，删掉调用或分支本测试必红。"""
    from pipeline import tts

    models_dir = tmp_path / "colab_models" / "Qwen3-TTS-12Hz-1.7B-Base"
    models_dir.mkdir(parents=True)
    monkeypatch.setenv("AVA_REMOTE_MODELS", str(tmp_path / "colab_models"))
    cfg = {
        "engine": "qwen3_tts_cuda",
        "model": "/root/autodl-tmp/models/Qwen3-TTS-12Hz-1.7B-Base",
        "ref_audio": "data/voice/ref.wav",
    }
    shown = tts._display_model_ref(cfg)
    assert str(models_dir) == shown
    assert "/root/autodl-tmp" not in shown

    ep = tmp_path / "ep1"
    ep.mkdir()
    (ep / "02-script.md").write_text("## 段落 1\n\n配音：测试一句。\n", encoding="utf-8")
    seg = tts.Segment(index=1, label="1", text="测试一句。", pause=0.5, voice=None)

    class FakeLock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeProg:
        def begin(self, *_a, **_k):
            pass

        def finish(self, *_a, **_k):
            pass

        def end(self, *_a, **_k):
            pass

    monkeypatch.setattr(tts, "load_config", lambda *a, **k: dict(cfg))
    monkeypatch.setattr(tts, "parse_script", lambda *a, **k: [seg])
    monkeypatch.setattr(tts, "_synth_lock", lambda *a, **k: FakeLock())
    monkeypatch.setattr(tts, "_Progress", lambda *a, **k: FakeProg())
    monkeypatch.setattr(tts, "resolve_tail_pause", lambda *a, **k: 0.5)
    monkeypatch.setattr(tts, "Engine", lambda c: object())
    monkeypatch.setattr(
        tts,
        "render_segment",
        lambda eng, s, dest: tts.Take(
            index=1, label="1", file="seg-01.wav", text=s.text, duration=1.5, cer=0.0,
            attempts=1, voice=None, voice_ref="", synth_logic=tts.SYNTH_LOGIC_VERSION,
            pause_after=0.5,
        ),
    )
    monkeypatch.setattr(tts.paths, "require_data", lambda: None)

    tts.run(ep, cfg_path=tmp_path / "voice.json")
    out = capsys.readouterr().out
    assert f"载入 {models_dir}" in out
    assert "/root/autodl-tmp" not in out


def test_review_fixes_p0_p1_p2_cloud_regressions(monkeypatch, tmp_path: Path, capsys):
    """集中回归审查检出的 P0-2/P0-3/P0-6/P0-7/P1-1/P1-4/P1-5/P1-6/P1-7/P1-8/P2-2/P2-7 缺陷。"""
    import contextlib
    import io
    from pipeline import cloud_colab_cli

    # 1. P0-3：resolve_episode_rel_path 拦截 data/episodes/ 内部软链逃逸（仓库外与 data/voice 跨区）
    repo = tmp_path / "repo_sym"
    (repo / "data" / "episodes").mkdir(parents=True)
    (repo / "data" / "voice").mkdir(parents=True)
    (repo / "secret").mkdir(parents=True)
    (repo / "data" / "episodes" / "evil_out").symlink_to(repo / "secret")
    (repo / "data" / "episodes" / "evil_voice").symlink_to(repo / "data" / "voice")
    with pytest.raises(ValueError, match="符号链接逃逸"):
        cloud.resolve_episode_rel_path("data/episodes/evil_out", root=repo)
    with pytest.raises(ValueError, match="符号链接逃逸"):
        cloud.resolve_episode_rel_path("data/episodes/evil_voice", root=repo)

    # 2. P1-4 & P1-5：日志过滤不吞 Fetching/Downloading 报错；无 .exit 时 OOM/ValueError 判 failed、孤立 [OK] 判 unknown
    for err_line in (
        "Fetching 12 files: ERROR 401 Unauthorized\n",
        "Downloading model.safetensors failed: ConnectionResetError\n",
        "Downloading weights: 403 Forbidden\n",
    ):
        kept, dropped = cloud.filter_remote_task_log(err_line)
        assert dropped == 0 and err_line.strip() in kept

    for fatal_body in ("[OK] init\nCUDA out of memory\n", "[OK] init\nValueError: bad input\n"):
        snap_f = cloud.parse_remote_task_snapshot(
            f"{cloud._PROBE_ALIVE_MARK}\n0\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\n{fatal_body}",
            session_name="ava-tts",
        )
        assert snap_f["state"] == "failed"

    snap_unk = cloud.parse_remote_task_snapshot(
        f"{cloud._PROBE_ALIVE_MARK}\n0\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\n[OK] VENV CUDA\n",
        session_name="ava-tts",
    )
    assert snap_unk["state"] == "unknown"

    # 3. P1-6：_SilentArgumentParser 遇 --help 零 stdout 泄漏
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok_h, _ = cloud.validate_cloud_cli_args(["up", "--help"], root=repo)
    assert ok_h is True and buf.getvalue() == ""

    # 4. P2-2：captions 支持 --batch=2 等号写法，拒绝布尔旗标带等号
    cap_cmd = cloud.build_remote_run_command("captions", "data/episodes/ep1", "/r", extra_args="Pool SP01 --batch=2")
    assert "--batch 2" in cap_cmd
    with pytest.raises(ValueError, match="不接受值"):
        cloud.build_remote_run_command("captions", "data/episodes/ep1", "/r", extra_args="Pool SP01 --dry-run=1")

    # 5. P0-6：cmd_pull 远端存在文件但 rsync 返回非 0 时，哪怕本地有旧 manifest.json 也必须返回 1
    _no_config(monkeypatch)
    ep_pull = tmp_path / "ep_pull"
    (ep_pull / "03-audio").mkdir(parents=True)
    (ep_pull / "03-audio" / "manifest.json").write_text("{}", encoding="utf-8")
    sf_pull = tmp_path / "sess_pull.json"
    sf_pull.write_text(json.dumps({"session": "s1", "tasks": ["tts"]}), encoding="utf-8")
    monkeypatch.setattr(cloud, "resolve_episode_rel_path", lambda t: (ep_pull, "data/episodes/ep_pull"))
    monkeypatch.setattr(cloud, "session_file_for", lambda *a, **k: sf_pull)
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": [])
    monkeypatch.setattr(
        cloud,
        "_ssh",
        lambda cmd, **k: _sp.CompletedProcess(cmd, 0, f"{cloud._REMOTE_EXISTS_MARK}0\n", "") if "[ -e " in cmd else _sp.CompletedProcess(cmd, 0, "", ""),
    )
    monkeypatch.setattr(
        cloud.subprocess,
        "run",
        lambda argv, **k: _sp.CompletedProcess(argv, 12, "", "connection reset"),
    )
    rc_pull = cloud.cmd_pull(argparse.Namespace(target=ep_pull))
    assert rc_pull == 1
    out_pull = capsys.readouterr()
    assert "[OK] pull 完成" not in out_pull.out

    # 5b. 无会话任务记录时（down 后补拉）本地已有 manifest.json 不应误报 probe.log 缺失
    sf_empty = tmp_path / "no_session.json"
    monkeypatch.setattr(cloud, "session_file_for", lambda *a, **k: sf_empty)
    assert cloud._verify_pulled_outputs(ep_pull) == 0

    # 6. P0-7：cmd_run 存活探针返回 state="unknown" 或 None 时均返回 1，绝不假报 [OK]
    monkeypatch.setattr(cloud, "_ensure_remote_code_synced", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "_note_session_task", lambda *a, **k: None)
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(
        cloud,
        "_verify_launched_task_alive",
        lambda *a, **k: {"state": "unknown", "exit_code": None, "error_tail": [], "filtered_log": "silent exit", "latest_progress": ""},
    )
    rc_unk = cloud.cmd_run(argparse.Namespace(target=ep_pull, task="tts", extra=[], wait=False, no_auto_sync=False))
    assert rc_unk == 1
    assert "[OK] 任务已在远端" not in capsys.readouterr().out

    monkeypatch.setattr(cloud, "_verify_launched_task_alive", lambda *a, **k: None)
    rc_none = cloud.cmd_run(argparse.Namespace(target=ep_pull, task="tts", extra=[], wait=False, no_auto_sync=False))
    assert rc_none == 1
    assert "[OK] 任务已在远端" not in capsys.readouterr().out

    # 7. P1-7：cmd_status --task 输出完整工况且包含任务快照（21 行不再是死代码）
    monkeypatch.setattr(cloud, "list_active_sessions", lambda **k: [])
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="autodl": ["ava-tts"])
    monkeypatch.setattr(
        cloud,
        "_ssh",
        lambda cmd, **k: _sp.CompletedProcess(
            cmd,
            0,
            f"{cloud._PROBE_ALIVE_MARK}\n1\n{cloud._PROBE_EXIT_MARK}\n\n{cloud._PROBE_LOG_MARK}\nOK 段落 1 2.0s\n",
            "",
        )
        if cloud._PROBE_ALIVE_MARK in cmd
        else _sp.CompletedProcess(cmd, 0, "Tesla T4, 15360, 1024, 50\n", ""),
    )
    rc_st = cloud.cmd_status(argparse.Namespace(provider=None, slot=None, task="tts"))
    assert rc_st == 0
    out_st = capsys.readouterr().out
    assert "端云工况状态" in out_st and "任务快照" in out_st and "state=running" in out_st

    # 8. P1-8：cmd_doctor colab-drive 分支透传 --task captions（T4 必须报 WARN）
    from pipeline import cloud_drive

    drive_dir = tmp_path / "drive_q"
    drive_dir.mkdir()
    monkeypatch.setattr(cloud_drive, "is_drive_reachable", lambda d: True)
    monkeypatch.setattr(cloud_drive, "ensure_drive_layout", lambda d: None)
    monkeypatch.setattr(cloud_drive, "read_drive_code_manifest", lambda d: cloud.code_manifest(cloud.paths.ROOT))
    monkeypatch.setattr(
        cloud_drive,
        "parse_worker_heartbeat",
        lambda d: {"online": True, "stale_s": 2, "gpu": "Tesla T4", "gpu_mem_mib": 15360, "torch_cuda": True, "disk_free_gb": 50},
    )
    rc_doc_cap = cloud._doctor_colab_drive(
        {"cfg_global": {"models": {}}, "drive_root": drive_dir, "rpaths": {"remote_data_disk": "/content"}},
        task="captions",
    )
    assert rc_doc_cap == 0
    assert "WARN  [GPU]" in capsys.readouterr().out


def test_cmd_up_legacy_cloudflared_guard_and_bootstrap_rollback(monkeypatch, tmp_path: Path):
    """P0-2 + P1-1 回归：历史 cloudflared 在线槽位拒静默切 cli 双开；远端 bootstrap 失败自动释放计费 VM。"""
    from pipeline import cloud_colab_cli

    colab_up_env = tmp_path / "colab_up_env"
    colab_up_env.mkdir()
    cfg, _data = _fake_connect_env(
        monkeypatch,
        colab_up_env,
        {
            "active_provider": "colab",
            "profiles": {
                "colab": {
                    "server": "old.trycloudflare.com",
                    "user": "root",
                    "proxy_type": "cloudflared",
                }
            },
        },
    )
    (cfg / "cloud.json").write_text(
        json.dumps({"provider": "colab", "providers": {"colab": {"ssh_host": "ava-colab", "billing_unit": "cu", "boot_mode": "cli"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: True)
    monkeypatch.setattr(cloud, "remote_active_tasks", lambda host="ava-colab": [])
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 0, "", ""))
    with pytest.raises(SystemExit, match="同时开出两台计费 VM"):
        cloud.cmd_up(
            argparse.Namespace(
                provider="colab", slot=None, mode=None, gpu="T4", high_mem=False, no_drive=True,
                boot_mode="cli", identity=None, cli_bin=None, rate=None, timeout=10,
                episode=None, no_auto_boot=False, recreate=False, browser_profile=None, notebook_url=None,
            )
        )

    # 远端初始化失败自动调用 stop_colab_runtime 释放计费 VM
    key2 = tmp_path / "k_ed25519"
    key2.write_text("KEY\n", encoding="utf-8")
    (tmp_path / "k_ed25519.pub").write_text("ssh-ed25519 AAAA u@h\n", encoding="utf-8")
    rolled_back: list[str] = []
    monkeypatch.setattr(cloud_colab_cli, "require_colab_cli_command", lambda explicit_bin=None: ["/usr/bin/colab"])
    monkeypatch.setattr(cloud_colab_cli, "resolve_ssh_identity", lambda explicit=None: key2)
    monkeypatch.setattr(cloud_colab_cli, "allocate_colab_runtime", lambda name, **kw: "Allocated")
    monkeypatch.setattr(cloud_colab_cli, "stop_colab_runtime", lambda name, **kw: rolled_back.append(name) or (True, "stopped"))
    monkeypatch.setattr(cloud, "forget_known_host", lambda c: None)
    probes = iter([False, True])
    monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: next(probes, True))
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 128, "", "git clone failed"))
    with pytest.raises(SystemExit, match="已自动释放刚分配的运行时"):
        cloud.cmd_up(
            argparse.Namespace(
                provider="colab", slot="fresh", mode=None, gpu="T4", high_mem=False, no_drive=True,
                boot_mode="cli", identity=None, cli_bin=None, rate=None, timeout=10,
                episode=None, no_auto_boot=False, recreate=False, browser_profile=None, notebook_url=None,
            )
        )
    assert rolled_back == ["ava-fresh"]


def test_r2_cmd_up_transient_usage_zero_still_stops_vm_and_drive_status_task(monkeypatch, tmp_path: Path, capsys):
    """第二轮回归：
    1. R2-P0-1：cmd_up 刚分配 VM 遇瞬态 usage==0 且握手未就绪时，绝不删空 sessions.json，回滚必调真实 colab stop；
       同时验证 _colab_cli_proxy_target_for_host 透传 --cli-bin；
    2. R2-P1-2：cmd_status --provider colab-drive --task tts 正确输出 Drive 任务快照与进度。
    """
    from pipeline import cloud_colab_cli, cloud_drive

    env_dir = tmp_path / "r2_env"
    env_dir.mkdir()
    cfg, data = _fake_connect_env(monkeypatch, env_dir, {"active_provider": "colab"})
    (cfg / "cloud.json").write_text(
        json.dumps({
            "provider": "colab",
            "providers": {
                "colab": {"ssh_host": "ava-colab", "billing_unit": "cu", "boot_mode": "cli"},
                "colab-drive": {"transport": "drive", "billing_unit": "cu", "cu_rates": {"T4": 1.3}},
            },
        }),
        encoding="utf-8",
    )
    key = tmp_path / "id_ed25519"
    key.write_text("KEY\n", encoding="utf-8")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAA u@h\n", encoding="utf-8")
    sf = data / "cloud" / "colab_cli_sessions.json"
    stop_invoked: list[list[str]] = []

    def fake_alloc(name, **kw):
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({name: {"endpoint": "m-s-live", "url": "https://colab"}}), encoding="utf-8")
        return "Allocated T4"

    def fake_sub_run(argv, **kw):
        if "stop" in argv:
            stop_invoked.append(list(argv))
        return _sp.CompletedProcess(argv, 0, "Session stopped", "")

    monkeypatch.setattr(cloud_colab_cli, "require_colab_cli_command", lambda explicit_bin=None: ["/custom/bin/colab"])
    monkeypatch.setattr(cloud_colab_cli, "resolve_colab_cli_command", lambda explicit_bin=None: ["/custom/bin/colab"])
    monkeypatch.setattr(cloud_colab_cli, "resolve_ssh_identity", lambda explicit=None: key)
    monkeypatch.setattr(cloud_colab_cli, "allocate_colab_runtime", fake_alloc)
    monkeypatch.setattr(cloud_colab_cli, "query_colab_usage", lambda **kw: {"active_assignments": 0, "balance_cu": 99.0})
    monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: _sp.CompletedProcess(cmd, 255, "", "not ready"))
    monkeypatch.setattr(cloud, "forget_known_host", lambda c: None)
    monkeypatch.setattr(cloud.time, "sleep", lambda s: None)
    monkeypatch.setattr(cloud_colab_cli.subprocess, "run", fake_sub_run)

    with pytest.raises(SystemExit, match="已自动释放刚分配的运行时"):
        cloud.cmd_up(
            argparse.Namespace(
                provider="colab", slot=None, mode=None, gpu="T4", high_mem=False, no_drive=True,
                boot_mode="cli", identity=None, cli_bin="/custom/bin/colab", rate=None, timeout=10,
                episode=None, no_auto_boot=False, recreate=False, browser_profile=None, notebook_url=None,
            )
        )
    assert len(stop_invoked) == 1 and "ava-default" in stop_invoked[0], "回滚必须真实执行 colab stop，不可因 usage==0 跳过"
    parsed_target = cloud._colab_cli_proxy_target_for_host("ava-colab")
    assert parsed_target is not None and parsed_target[2] == "/custom/bin/colab"

    # R2-P1-2：colab-drive 的 cmd_status --task tts 输出任务快照
    drive_q = tmp_path / "drive_q"
    drive_q.mkdir()
    (cfg / "cloud.local.json").write_text(
        json.dumps({"active_provider": "colab-drive", "profiles": {"colab-drive": {"drive_root": str(drive_q)}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cloud, "list_active_sessions", lambda **k: [])
    monkeypatch.setattr(cloud_drive, "is_drive_reachable", lambda d: True)
    monkeypatch.setattr(
        cloud_drive,
        "parse_worker_heartbeat",
        lambda d: {"online": True, "stale_s": 3, "gpu": "Tesla T4", "gpu_mem_mib": 15360},
    )
    monkeypatch.setattr(cloud_drive, "active_drive_jobs", lambda d: ["ep_tts_01"])
    monkeypatch.setattr(cloud_drive, "read_drive_hold", lambda d: None)
    monkeypatch.setattr(
        cloud_drive,
        "list_drive_jobs",
        lambda d: [{"job_id": "ep_tts_01", "task": "tts", "status": {"state": "running"}}],
    )
    monkeypatch.setattr(
        cloud_drive,
        "latest_job_for",
        lambda d, task=None: {"job_id": "ep_tts_01", "task": "tts", "status": {"state": "running"}},
    )
    monkeypatch.setattr(
        cloud_drive,
        "read_drive_job_logs",
        lambda d, jid, lines=40: "OK   段落 1  3.0s  CER 0%\nOK   段落 2  4.0s  CER 0%\n",
    )
    capsys.readouterr()
    rc_drv = cloud.cmd_status(argparse.Namespace(provider="colab-drive", slot=None, task="tts"))
    assert rc_drv == 0
    out_drv = capsys.readouterr().out
    assert "任务快照     : ep_tts_01 | state=running | 已完成 2 段" in out_drv
    assert "OK   段落 2" in out_drv


class TestMultiSlotShardedTtsD178:
    """D178：多槽位分片 TTS 分发命令构造、参数校验与拉回自动合并（纯函数 + I/O 边界桩）。"""

    def test_parse_slots_arg_与_plan_sharded_slots(self):
        assert cloud.parse_slots_arg("s1, s2, s3") == ["s1", "s2", "s3"]
        assert cloud.plan_sharded_slots("gpu1,gpu2,gpu3") == [
            ("gpu1", "1/3"),
            ("gpu2", "2/3"),
            ("gpu3", "3/3"),
        ]
        assert cloud.plan_sharded_slots(["only1"]) == [("only1", "1/1")]
        for bad in ("", "  ", "s1,,s2", "s1,s1", "auto", "s1,auto", "bad slot"):
            with pytest.raises(ValueError):
                cloud.parse_slots_arg(bad)

    def test_validate_extra_args_shard白名单边界与任务隔离(self):
        assert cloud.validate_extra_args("--shard 1/3") == "--shard 1/3"
        assert cloud.validate_extra_args("--shard=2/3") == "--shard 2/3"
        for bad in ("--shard 0/3", "--shard 4/3", "--shard 1/0", "--shard 01/3", "--shard 1/3;rm", "--force-all"):
            with pytest.raises(ValueError):
                cloud.validate_extra_args(bad)
        # captions 拒收 --shard
        with pytest.raises(ValueError, match="仅支持 tts"):
            cloud.build_remote_run_command("captions", "data/episodes/ep1", "/r", extra_args="Pool SP01 --shard 1/2")

    def test_build_sharded_run_plans_多槽位分发命令构造与非法组合拦截(self):
        plans = cloud.build_sharded_run_plans(
            "tts",
            "data/episodes/ep1",
            "t1,t2,t3",
            remote_root="/content/ava",
            python="/content/venv/bin/python",
            provider="colab",
            models_root="/content/models",
        )
        assert [p["slot"] for p in plans] == ["t1", "t2", "t3"]
        assert [p["shard"] for p in plans] == ["1/3", "2/3", "3/3"]
        assert all(p["session"] == "ava-tts" for p in plans)
        for k, p in enumerate(plans, 1):
            assert f"python -m pipeline.tts data/episodes/ep1 --config config/voice.cloud.json --shard {k}/3" in p["remote_cmd"]
            assert "AVA_CLOUD_PROVIDER=colab" in p["remote_cmd"]

        # 非 tts 任务或互斥参数必须拒收
        with pytest.raises(ValueError, match="仅支持 tts"):
            cloud.build_sharded_run_plans("probe", "data/episodes/ep1", "t1,t2")
        for bad_extra in ("--shard 1/2", "--redo 1,2", "--apply-patch", "--allow-engine-mix"):
            with pytest.raises(ValueError, match="不得与"):
                cloud.build_sharded_run_plans("tts", "data/episodes/ep1", "t1,t2", extra_args=bad_extra)

    def test_validate_cloud_cli_args_slots预检(self, tmp_path):
        ep = tmp_path / "data" / "episodes" / "01-test"
        ep.mkdir(parents=True)
        ok, msg = cloud.validate_cloud_cli_args(["run", str(ep), "tts", "--slots", "t1,t2"], root=tmp_path)
        assert ok, msg
        ok2, msg2 = cloud.validate_cloud_cli_args(["pull", str(ep), "--slots", "t1,t2"], root=tmp_path)
        assert ok2, msg2
        ok3, msg3 = cloud.validate_cloud_cli_args(["push", str(ep), "--slots", "t1,t2"], root=tmp_path)
        assert ok3, msg3
        # --slot 与 --slots 互斥
        bad1, m1 = cloud.validate_cloud_cli_args(["run", "--slot", "t1", "--slots", "t1,t2", str(ep), "tts"], root=tmp_path)
        assert not bad1 and "互斥" in m1
        # 重复槽位 / 非 tts 任务
        bad2, m2 = cloud.validate_cloud_cli_args(["run", str(ep), "tts", "--slots", "t1,t1"], root=tmp_path)
        assert not bad2 and "重复槽位" in m2
        bad3, m3 = cloud.validate_cloud_cli_args(["run", str(ep), "captions", "--slots", "t1,t2"], root=tmp_path)
        assert not bad3 and "仅支持 tts" in m3

        # P1-7：单槽位 --shard 与互斥参数及冲突重复 --shard 在审批前预检即拦截（绝不裸抛或烧审批）
        for bad_args in (
            ["run", str(ep), "tts", "--", "--shard", "1/2", "--redo", "1"],
            ["run", str(ep), "tts", "--", "--shard", "1/2", "--apply-patch"],
            ["run", str(ep), "tts", "--", "--shard", "1/2", "--allow-engine-mix"],
            ["run", str(ep), "tts", "--", "--shard", "1/2", "--shard", "2/2"],
        ):
            ok_b, msg_b = cloud.validate_cloud_cli_args(bad_args, root=tmp_path)
            assert not ok_b, f"{bad_args} 应被拦截，实际通过"
            assert "互斥" in msg_b or "重复" in msg_b

        # P2-4 + Round-2 P1-5：任意位置重复 --slots 均报错不静默覆盖（含 push/pull/run 前置重复）；-- --wait 正常通过
        for dup_args in (
            ["run", str(ep), "tts", "--slots", "t1,t2", "--slots", "t3,t4"],
            ["run", "--slots", "t1,t2", str(ep), "tts", "--slots", "t3,t4"],
            ["run", "--slots", "t1,t2", "--slots", "t3,t4", str(ep), "tts"],
            ["push", "--slots", "t1,t2", "--slots", "t3,t4", str(ep)],
            ["pull", "--slots", "t1,t2", "--slots", "t3,t4", str(ep)],
        ):
            ok_dup, msg_dup = cloud.validate_cloud_cli_args(dup_args, root=tmp_path)
            assert not ok_dup and "重复" in msg_dup, f"{dup_args} -> {(ok_dup, msg_dup)}"
        ok_wait, msg_wait = cloud.validate_cloud_cli_args(
            ["run", str(ep), "tts", "--slots", "t1,t2", "--", "--wait"], root=tmp_path
        )
        assert ok_wait, msg_wait

    def test_run_rsync_only_files精确生成白名单与兜底排除与自动补尾斜杠(self, monkeypatch):
        import subprocess

        seen: list[list[str]] = []
        monkeypatch.setattr(
            subprocess, "run",
            lambda cmd, **kw: (seen.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0, "", "")),
        )
        # Round-2 P2-2：src 故意不带尾斜杠，only_files 模式须自动补 `/`，防 openrsync 排除目录本身
        cloud.run_rsync(
            "host:/r/03-audio", "/local/03-audio/",
            extra_excludes=cloud.shard_pull_excludes(),
            only_files=["manifest.shard-2-of-2.json", "seg-02.wav"],
        )
        cmd = seen[0]
        # 防御排除在前，随后 --include 本片白名单，最后 --exclude * 彻底封死兄弟槽位旧文件
        inc_idx = cmd.index("--include")
        star_idx = len(cmd) - 1 - cmd[::-1].index("*")
        assert cmd[star_idx - 1] == "--exclude"
        assert cmd.index("manifest.json") < inc_idx < star_idx
        assert "manifest.shard-2-of-2.json" in cmd and "seg-02.wav" in cmd
        assert cmd[-2] == "host:/r/03-audio/"

    def test_D184_run_rsync与_ssh容忍openrsync非法UTF8字节不抛异常(self, tmp_path, monkeypatch):
        """D184：macOS openrsync 输出中文路径时可能吐出非标准 UTF-8 字节，run_rsync/_ssh 不得抛 UnicodeDecodeError。"""
        import subprocess
        import sys

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        script = (
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stdout.buffer.write(b'sending \\xe4\\xb8\\xad\\x80\\xff.json\\n')\n"
            "sys.stderr.buffer.write(b'warn \\xfe\\x81\\n')\n"
        )
        for name in ("rsync", "ssh"):
            exe = fake_bin / name
            exe.write_text(script, encoding="utf-8")
            exe.chmod(0o755)

        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
        monkeypatch.setattr(cloud, "ssh_config_file", lambda: tmp_path / "no_ssh_config")

        r_sync = cloud.run_rsync("/src/", "host:/dst/")
        assert r_sync.returncode == 0
        assert "\ufffd" in r_sync.stdout and "\ufffd" in r_sync.stderr

        r_ssh = cloud._ssh("echo ok", host="autodl", check=True)
        assert r_ssh.returncode == 0
        assert "\ufffd" in r_ssh.stdout and "\ufffd" in r_ssh.stderr

        # 同时核对参数契约（防仅靠 locale 巧合通过）
        seen_kw: list[dict] = []
        monkeypatch.setattr(
            subprocess, "run",
            lambda cmd, **kw: (seen_kw.append(kw) or subprocess.CompletedProcess(cmd, 0, "", "")),
        )
        cloud.run_rsync("a", "b")
        cloud._ssh("true")
        for kw in seen_kw:
            assert kw.get("encoding") == "utf-8" and kw.get("errors") == "replace"

    def test_cmd_run与cmd_pull多槽位分片分发拉回与白名单防覆写及自动合并(self, tmp_path, monkeypatch):
        import struct
        import subprocess
        import wave
        from pipeline import paths
        from pipeline import tts as tts_mod

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        ep = data / "episodes" / "01-long"
        (ep / "03-audio").mkdir(parents=True)
        (data / "cloud" / "sessions").mkdir(parents=True)
        cfg_dir.mkdir(parents=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n配音：第一段。\n\n## 段落 2\n配音：第二段。\n", encoding="utf-8"
        )
        (cfg_dir / "cloud.json").write_text(json.dumps({"provider": "colab"}), encoding="utf-8")
        (cfg_dir / "cloud.local.json").write_text(json.dumps({
            "active_provider": "colab",
            "profiles": {
                "colab": {
                    "slots": {
                        "t1": {"ssh_host": "ava-colab-t1", "server": "127.0.0.1", "port": 22, "user": "root"},
                        "t2": {"ssh_host": "ava-colab-t2", "server": "127.0.0.1", "port": 22, "user": "root"},
                    }
                }
            },
        }), encoding="utf-8")

        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(cloud, "_ensure_remote_code_synced", lambda *a, **k: None)
        monkeypatch.setattr(cloud, "_require_local_cloudflared", lambda *a, **k: None)

        # 为两槽位创建活跃会话，并故意在 t2 塞入历史 probe/captions（验证 P1-6 不误拒）
        for s, old_tasks in (("t1", []), ("t2", ["probe", "captions"])):
            sf = cloud.session_file_for("colab", s, migrate=False)
            sf.write_text(json.dumps({"provider": "colab", "slot": s, "tasks": old_tasks}), encoding="utf-8")

        launched_cmds: list[tuple[str, str]] = []

        def fake_ssh(cmd, host="autodl", **kw):
            if "tmux new-session" in cmd:
                launched_cmds.append((host, cmd))
            return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

        monkeypatch.setattr(cloud, "_ssh", fake_ssh)
        monkeypatch.setattr(
            cloud,
            "_verify_launched_task_alive",
            lambda host, sess, log_dir, rroot: {"state": "running", "exit_code": None, "latest_progress": "", "error_tail": [], "filtered_log": ""},
        )

        # 1) 多槽位分发
        rc_run = cloud.cmd_run(argparse.Namespace(
            provider="colab", slot=None, slots="t1,t2", target=ep, task="tts",
            extra=[], wait=False, no_auto_sync=True, wait_interval=None, wait_timeout=None,
        ))
        assert rc_run == 0
        assert [h for h, _ in launched_cmds] == ["ava-colab-t1", "ava-colab-t2"]
        assert json.loads(cloud.session_file_for("colab", "t1", migrate=False).read_text())["tts_shard"] == "1/2"
        assert json.loads(cloud.session_file_for("colab", "t2", migrate=False).read_text())["tts_shard"] == "2/2"

        # 1b) P1-7：--slots --wait 遇首槽位 SystemExit 时不中断等待第二槽位
        waited_slots: list[str] = []

        def fake_wait(ns):
            waited_slots.append(ns.slot)
            if ns.slot == "t1":
                raise SystemExit("FAIL t1 隧道断开")
            return 0

        monkeypatch.setattr(cloud, "cmd_wait", fake_wait)
        rc_wait_fail = cloud.cmd_run(argparse.Namespace(
            provider="colab", slot=None, slots="t1,t2", target=ep, task="tts",
            extra=[], wait=True, no_auto_sync=True, wait_interval=None, wait_timeout=None,
        ))
        assert rc_wait_fail == 1
        assert waited_slots == ["t1", "t2"]

        # 2) 多槽位拉回（P0-2 + P1-6 + P1-8）：构造模拟远端目录，其中 t2 故意藏有旧版截断 seg-01.wav、
        #    脏 manifest.json 与旧拆法 manifest.shard-1-of-3.json；按 only_files 过滤模拟真实 rsync 行为
        vo_hash = tts_mod.compute_script_vo_hash(ep / "02-script.md")
        fp = {
            "engine": "qwen3_tts_cuda", "model": "Qwen3", "ref_audio": "r.wav", "icl_anchor_audio": None,
            "readings": "r1", "injections": "i1", "synth_logic": tts_mod.SYNTH_LOGIC_VERSION,
        }

        def write_wav(p: Path, secs: float = 1.2):
            nframes = int(round(24000 * secs))
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
                w.writeframes(struct.pack(f"<{nframes}h", *([500] * nframes)))

        remote_t1 = tmp_path / "remote_t1"
        remote_t2 = tmp_path / "remote_t2"
        remote_t1.mkdir()
        remote_t2.mkdir()
        for k, rdir in ((1, remote_t1), (2, remote_t2)):
            write_wav(rdir / f"seg-{k:02d}.wav", secs=1.2)
            row = {
                "index": k, "label": str(k), "text": f"第{'一' if k == 1 else '二'}段。",
                "file": f"seg-{k:02d}.wav", "duration": 1.2, "cer": 0.0, "attempts": 1,
                "sentences": [{"text": f"第{'一' if k == 1 else '二'}段。", "start": 0.0, "duration": 0.5}],
                "seeds_used": [7], "seed_base": 7, "synth_logic": tts_mod.SYNTH_LOGIC_VERSION,
            }
            (rdir / f"manifest.shard-{k}-of-2.json").write_text(json.dumps({
                "script_vo_hash": vo_hash, **fp,
                "shard": {"index": k, "total": 2, "expected_total_segments": 2},
                "total_duration": 1.2, "human_review": None, "segments": [row],
            }, ensure_ascii=False), encoding="utf-8")
        # 在 t2 远端故意埋雷：旧兄弟 seg-01.wav（短 0.1s）、脏 manifest.json、旧分片 manifest.shard-1-of-3.json
        write_wav(remote_t2 / "seg-01.wav", secs=0.1)
        (remote_t2 / "manifest.json").write_text("{\"stale\": true}", encoding="utf-8")
        (remote_t2 / "manifest.shard-1-of-3.json").write_text("{}", encoding="utf-8")

        rsync_calls: list[tuple[str, str, list[str] | None, list[str] | None]] = []

        def fake_rsync(src: str, dst: str, extra_excludes=None, *, only_files=None):
            rsync_calls.append((
                src, dst,
                list(extra_excludes) if extra_excludes is not None else None,
                list(only_files) if only_files is not None else None,
            ))
            out_dir = Path(dst)
            out_dir.mkdir(parents=True, exist_ok=True)
            rdir = remote_t1 if src.startswith("ava-colab-t1:") else remote_t2
            excl_set = set(extra_excludes or ())
            for f in rdir.iterdir():
                if not f.is_file():
                    continue
                if f.name in excl_set:
                    continue
                if only_files is not None and f.name not in only_files:
                    continue
                (out_dir / f.name).write_bytes(f.read_bytes())
            return subprocess.CompletedProcess(["rsync"], 0, stdout="", stderr="")

        monkeypatch.setattr(cloud, "run_rsync", fake_rsync)
        rc_pull = cloud.cmd_pull(argparse.Namespace(provider="colab", slot=None, slots="t1,t2", target=ep))
        assert rc_pull == 0
        assert len(rsync_calls) == 2
        assert rsync_calls[0][3] == ["manifest.shard-1-of-2.json", "seg-01.wav"]
        assert rsync_calls[1][3] == ["manifest.shard-2-of-2.json", "seg-02.wav"]
        for _, _, excl, _ in rsync_calls:
            assert excl is not None and "manifest.json" in excl and "corrections.json" in excl
        # 确认 t2 的旧 seg-01.wav（0.1s）没有覆写 t1 的新 seg-01.wav（1.2s），且未拖回旧 1-of-3 清单
        assert tts_mod._probe_wav_duration(ep / "03-audio" / "seg-01.wav") == pytest.approx(1.2, abs=0.01)
        assert not (ep / "03-audio" / "manifest.shard-1-of-3.json").exists()
        merged = json.loads((ep / "03-audio" / "manifest.json").read_text(encoding="utf-8"))
        assert [r["index"] for r in merged["segments"]] == [1, 2]

        # 3) 某槽位拉回失败时不合并（不写残缺 manifest.json），但保留已成功槽位产物
        (ep / "03-audio" / "manifest.json").unlink()
        (ep / "03-audio" / "manifest.shard-2-of-2.json").unlink()

        def fake_rsync_partial(src: str, dst: str, extra_excludes=None, *, only_files=None):
            if src.startswith("ava-colab-t2:"):
                return subprocess.CompletedProcess(["rsync"], 23, stdout="", stderr="connection lost")
            return fake_rsync(src, dst, extra_excludes=extra_excludes, only_files=only_files)

        monkeypatch.setattr(cloud, "run_rsync", fake_rsync_partial)
        rc_fail = cloud.cmd_pull(argparse.Namespace(provider="colab", slot=None, slots="t1,t2", target=ep))
        assert rc_fail == 1
        assert (ep / "03-audio" / "manifest.shard-1-of-2.json").is_file()
        assert not (ep / "03-audio" / "manifest.json").exists()

    def test_cmd_pull多槽位colab_drive严格按白名单拉回不覆写manifest与corrections与兄弟音频(
        self, tmp_path, monkeypatch
    ):
        """P0-2 红路径：colab-drive 多槽位拉回时不得覆写本地 manifest.json / corrections.json / attic / 兄弟 WAV。"""
        import struct
        import wave
        from pipeline import cloud_drive, paths
        from pipeline import tts as tts_mod

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        (data / "cloud" / "sessions").mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        ep = data / "episodes" / "01-drive"
        local_audio = ep / "03-audio"
        (local_audio / "attic").mkdir(parents=True)
        (ep / "02-script.md").write_text(
            "## 段落 1\n配音：第一段。\n\n## 段落 2\n配音：第二段。\n", encoding="utf-8"
        )
        # 本地预置珍贵的 human_review、corrections.json 与 attic 快照
        (local_audio / "manifest.json").write_text(
            json.dumps({"human_review": {"voice_stability": 5}}, ensure_ascii=False), encoding="utf-8"
        )
        (local_audio / "corrections.json").write_text('{"keep": "local"}', encoding="utf-8")
        (local_audio / "attic" / "local_snap.wav").write_bytes(b"LOCAL_ATTIC")

        drive_root = tmp_path / "drive"
        drive_root.mkdir()
        (cfg_dir / "cloud.json").write_text(json.dumps({"provider": "colab-drive"}), encoding="utf-8")
        (cfg_dir / "cloud.local.json").write_text(json.dumps({
            "active_provider": "colab-drive",
            "profiles": {
                "colab-drive": {
                    "drive_root": str(drive_root),
                    "slots": {
                        "d1": {"drive_root": str(drive_root)},
                        "d2": {"drive_root": str(drive_root)},
                    },
                }
            },
        }), encoding="utf-8")

        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)

        def write_wav(p: Path, secs: float = 1.0):
            nframes = int(round(24000 * secs))
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000)
                w.writeframes(struct.pack(f"<{nframes}h", *([300] * nframes)))

        vo_hash = tts_mod.compute_script_vo_hash(ep / "02-script.md")
        fp = {
            "engine": "qwen3_tts_cuda", "model": "Qwen3", "ref_audio": "r.wav", "icl_anchor_audio": None,
            "readings": "r1", "injections": "i1", "synth_logic": tts_mod.SYNTH_LOGIC_VERSION,
        }
        rel_path = "data/episodes/01-drive"
        for k in (1, 2):
            job_id = f"ep_tts_20261209_00000{k}"
            jdir = cloud_drive.submit_drive_job(
                drive_root, job_id=job_id, task="tts", ep_rel_path=rel_path, extra_args=f"--shard {k}/2"
            )
            out_a = jdir / "output" / rel_path / "03-audio"
            (out_a / "attic").mkdir(parents=True)
            write_wav(out_a / f"seg-{k:02d}.wav", secs=1.0)
            row = {
                "index": k, "label": str(k), "text": f"第{'一' if k == 1 else '二'}段。",
                "file": f"seg-{k:02d}.wav", "duration": 1.0, "cer": 0.0, "attempts": 1,
                "sentences": [{"text": f"第{'一' if k == 1 else '二'}段。", "start": 0.0, "duration": 0.5}],
                "seeds_used": [7], "seed_base": 7, "synth_logic": tts_mod.SYNTH_LOGIC_VERSION,
            }
            (out_a / f"manifest.shard-{k}-of-2.json").write_text(json.dumps({
                "script_vo_hash": vo_hash, **fp,
                "shard": {"index": k, "total": 2, "expected_total_segments": 2},
                "total_duration": 1.0, "human_review": None, "segments": [row],
            }, ensure_ascii=False), encoding="utf-8")
            # 在两个 Drive 输出中都埋入干扰文件：脏 manifest/corrections/attic 与兄弟旧 WAV（0.1s）
            (out_a / "manifest.json").write_text('{"corrupt": true}', encoding="utf-8")
            (out_a / "corrections.json").write_text('{"evil": true}', encoding="utf-8")
            (out_a / "attic" / "remote_evil.wav").write_bytes(b"EVIL")
            if k == 2:
                write_wav(out_a / "seg-01.wav", secs=0.1)

        rc = cloud.cmd_pull(argparse.Namespace(provider="colab-drive", slot=None, slots="d1,d2", target=ep))
        assert rc == 0
        # 本地 corrections.json / attic / human_review 与兄弟新音频 seg-01.wav 均完整保住
        assert (local_audio / "corrections.json").read_text(encoding="utf-8") == '{"keep": "local"}'
        assert not (local_audio / "attic" / "remote_evil.wav").exists()
        assert (local_audio / "attic" / "local_snap.wav").read_bytes() == b"LOCAL_ATTIC"
        assert tts_mod._probe_wav_duration(local_audio / "seg-01.wav") == pytest.approx(1.0, abs=0.01)
        merged = json.loads((local_audio / "manifest.json").read_text(encoding="utf-8"))
        assert merged["human_review"] == {"voice_stability": 5}
        assert [r["index"] for r in merged["segments"]] == [1, 2]

    def test_cmd_push多槽位依次推送与单槽位失败汇报(self, tmp_path, monkeypatch):
        from pipeline import paths

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        ep = data / "episodes" / "01-push"
        ep.mkdir(parents=True)
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", data)

        pushed: list[str] = []
        orig_push = cloud.cmd_push

        def spy_push(ns):
            if getattr(ns, "slots", None):
                return orig_push(ns)
            pushed.append(ns.slot)
            if ns.slot == "s2":
                raise SystemExit("FAIL s2 不可达")
            return 0

        monkeypatch.setattr(cloud, "cmd_push", spy_push)
        rc = orig_push(argparse.Namespace(provider="colab", slot=None, slots="s1,s2,s3", target=ep, with_audio=False))
        assert rc == 1
        assert pushed == ["s1", "s2", "s3"]

    def test_colab_drive多槽位cmd_run同秒不撞车与cmd_wait严禁跨片回落(self, tmp_path, monkeypatch):
        """Round-2 P0-1：colab-drive 多槽位同秒提交产生独立 job_id（不覆写分片 1/2），且 cmd_wait 缺分片必报错。"""
        import shutil
        from pipeline import cloud_drive, paths

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        (data / "cloud" / "sessions").mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        ep = data / "episodes" / "01-drive-run"
        ep.mkdir(parents=True)
        (ep / "02-script.md").write_text("## 段落 1\n配音：一。\n\n## 段落 2\n配音：二。\n", encoding="utf-8")

        drive_root = tmp_path / "drive"
        drive_root.mkdir()
        (cfg_dir / "cloud.json").write_text(json.dumps({"provider": "colab-drive"}), encoding="utf-8")
        (cfg_dir / "cloud.local.json").write_text(json.dumps({
            "active_provider": "colab-drive",
            "profiles": {
                "colab-drive": {
                    "drive_root": str(drive_root),
                    "slots": {
                        "d1": {"drive_root": str(drive_root)},
                        "d2": {"drive_root": str(drive_root)},
                    },
                }
            },
        }), encoding="utf-8")
        # 写入完全匹配本地代码哈希的 Drive 代码清单以通过防漂移校验
        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(cloud, "code_manifest", lambda _r: {"pipeline/tts.py": "sha1"})
        cloud_drive.ensure_drive_layout(drive_root)
        (drive_root / cloud_drive.CODE_MANIFEST_REL).write_text(
            json.dumps({"pipeline/tts.py": "sha1"}), encoding="utf-8"
        )

        # 1) 同秒循环提交 2 槽位 → 必须生成 2 条独立任务，分片 1/2 与 2/2 完整共存
        rc = cloud.cmd_run(argparse.Namespace(
            provider="colab-drive", slot=None, slots="d1,d2", target=ep, task="tts",
            extra=[], wait=False, no_auto_sync=True, wait_interval=None, wait_timeout=None,
        ))
        assert rc == 0
        jobs = cloud_drive.list_drive_jobs(drive_root)
        assert len(jobs) == 2
        by_shard = {j["request"]["extra_args"]: j for j in jobs}
        assert "--shard 1/2" in by_shard and "--shard 2/2" in by_shard
        assert "_s1of2" in by_shard["--shard 1/2"]["job_id"]
        assert "_s2of2" in by_shard["--shard 2/2"]["job_id"]

        # 2) submit_drive_job 底层拒绝同 job_id 静默覆盖
        with pytest.raises(FileExistsError):
            cloud_drive.submit_drive_job(
                drive_root,
                job_id=by_shard["--shard 1/2"]["job_id"],
                task="tts",
                ep_rel_path="data/episodes/01-drive-run",
                extra_args="--shard 1/2",
            )

        # 3) cmd_wait 显式等分片 1/2 时，若删掉分片 1/2 只留已完成的分片 2/2，必须诚实报错返回 1，严禁回落 2/2 报 OK
        shutil.rmtree(by_shard["--shard 1/2"]["dir"])
        (by_shard["--shard 2/2"]["dir"] / "status.json").write_text(
            json.dumps({"job_id": by_shard["--shard 2/2"]["job_id"], "state": "succeeded"}), encoding="utf-8"
        )
        wrc_miss = cloud.cmd_wait(argparse.Namespace(
            provider="colab-drive", slot="d1", session="ava-tts", session_opt=None,
            interval=1.0, timeout=1.0, raw=False,
            _expected_shard="1/2", _expected_ep_rel_path="data/episodes/01-drive-run",
        ))
        assert wrc_miss == 1
        wrc_ok = cloud.cmd_wait(argparse.Namespace(
            provider="colab-drive", slot="d2", session="ava-tts", session_opt=None,
            interval=1.0, timeout=1.0, raw=False,
            _expected_shard="2/2", _expected_ep_rel_path="data/episodes/01-drive-run",
        ))
        assert wrc_ok == 0

    def test_单槽位会话含probe与tts_shard时pull自动并入probe_log不自相矛盾(self, tmp_path, monkeypatch):
        """Round-2 P1-3：单槽位先后跑 probe + tts --shard 1/2，pull --slot t1 白名单并入 probe.log。"""
        import subprocess
        from pipeline import paths
        from pipeline import tts as tts_mod

        data = tmp_path / "data"
        (data / "library").mkdir(parents=True)
        (data / "cloud" / "sessions").mkdir(parents=True)
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        ep = data / "episodes" / "01-probe-sh"
        (ep / "03-audio").mkdir(parents=True)
        (ep / "02-script.md").write_text("## 段落 1\n配音：一。\n\n## 段落 2\n配音：二。\n", encoding="utf-8")
        (cfg_dir / "cloud.json").write_text(json.dumps({"provider": "colab"}), encoding="utf-8")
        (cfg_dir / "cloud.local.json").write_text(json.dumps({
            "active_provider": "colab",
            "profiles": {"colab": {"slots": {"t1": {"ssh_host": "ava-colab-t1", "server": "127.0.0.1", "port": 22, "user": "root"}}}},
        }), encoding="utf-8")

        monkeypatch.setattr(paths, "ROOT", tmp_path)
        monkeypatch.setattr(paths, "DATA", data)
        monkeypatch.setattr(paths, "CONFIG", cfg_dir)
        monkeypatch.setattr(cloud, "_require_local_cloudflared", lambda *a, **k: None)

        sf = cloud.session_file_for("colab", "t1", migrate=False)
        sf.write_text(
            json.dumps({"provider": "colab", "slot": "t1", "tasks": ["probe", "tts"], "tts_shard": "1/2"}),
            encoding="utf-8",
        )

        seen_only: list[list[str] | None] = []

        def fake_rsync(src: str, dst: str, extra_excludes=None, *, only_files=None):
            if src.rstrip("/").endswith("/03-audio"):
                seen_only.append(list(only_files) if only_files is not None else None)
                out_dir = Path(dst)
                out_dir.mkdir(parents=True, exist_ok=True)
                if only_files and "probe.log" in only_files:
                    (out_dir / "probe.log").write_text("GPU Probe: OK\n", encoding="utf-8")
                if only_files and "manifest.shard-1-of-2.json" in only_files:
                    (out_dir / "manifest.shard-1-of-2.json").write_text(
                        json.dumps({"segments": [], "script_vo_hash": tts_mod.compute_script_vo_hash(ep / "02-script.md")}),
                        encoding="utf-8",
                    )
            return subprocess.CompletedProcess(["rsync"], 0, "", "")

        monkeypatch.setattr(cloud, "run_rsync", fake_rsync)
        rc = cloud.cmd_pull(argparse.Namespace(provider="colab", slot="t1", slots=None, target=ep))
        assert rc == 0
        assert seen_only and seen_only[0] is not None
        assert set(seen_only[0]) == {"manifest.shard-1-of-2.json", "seg-01.wav", "probe.log"}


class TestCloudSessionValidationAndQuoting:
    """安全回归：会话名白名单校验、路径穿越拦截、.log 显式剥离、Drive 口径对齐与远端命令全量 shlex.quote。"""

    def test_validate_session_name_边界与注入路径穿越全拦截(self):
        from pipeline import cloud_drive

        max80 = "a" * 80
        # 默认不剥离 .log 后缀（保护名为 foo.log 的 tmux 会话与 Drive job_id）
        for raw, want in (
            ("ava-tts", "ava-tts"), ("ava-tts.log", "ava-tts.log"), ("  ava-probe  ", "ava-probe"),
            ("tts", "tts"), ("ep_tts_20261221_120000_s1of2_d1", "ep_tts_20261221_120000_s1of2_d1"),
            ("ava-v1.2", "ava-v1.2"), ("foo.log", "foo.log"), (max80, max80),
        ):
            assert cloud.validate_session_name(raw) == want

        # strip_log_suffix=True 仅剥离一次 .log（避免 foo.log.log 双重剥离）
        assert cloud.validate_session_name("ava-tts.log", strip_log_suffix=True) == "ava-tts"
        assert cloud.validate_session_name("foo.log.log", strip_log_suffix=True) == "foo.log"
        assert cloud.validate_session_name(f"{max80}.log", strip_log_suffix=True) == max80
        with pytest.raises(ValueError, match="非法会话名"):
            cloud.validate_session_name(f"{max80}.log")  # 默认不剥离时 84 > 80 必拒

        # cloud_drive._JOB_ID_RE 与 SESSION_NAME_RE 口径严格对齐且拦截 .. 路径穿越
        assert cloud_drive._JOB_ID_RE.pattern == cloud.SESSION_NAME_RE.pattern
        assert cloud_drive.validate_job_id("job1.log") == "job1.log"
        assert cloud_drive.validate_job_id(max80) == max80

        bad_inputs = (
            "", "   ", ".log", "..", "../secret", "ava-../foo", "ava..tts", "ava..log",
            "ava/tts", "ava\\tts", "-f", "-ava-tts", ".hidden", "_leading",
            "ava-tts' ; id #", "ava-tts;rm -rf /", "ava-tts$(id)", "ava-tts`id`",
            "ava tts", "ava-tts\nid", "ava-tts\n", "ava-tts\x00", "a" * 81, "中文会话", None,
        )
        for bad in bad_inputs:
            with pytest.raises(ValueError, match="非法会话名"):
                cloud.validate_session_name(bad)  # type: ignore[arg-type]
            with pytest.raises(ValueError, match="非法会话名"):
                cloud.validate_session_name(bad, strip_log_suffix=True)  # type: ignore[arg-type]
            with pytest.raises(ValueError, match="非法 job_id"):
                cloud_drive.validate_job_id(bad)  # type: ignore[arg-type]

    def test_log_exit_probe_exec_tmux_launch_均拒绝非法会话名(self, tmp_path):
        from pipeline import cloud_drive

        for bad in ("../etc/passwd", "ava-tts' ; id #", "-f", "ava..tts", "ava/tts"):
            for fn in (
                lambda b=bad: cloud.remote_task_log_path(b),
                lambda b=bad: cloud.remote_task_exit_path(b),
                lambda b=bad: cloud.build_remote_task_probe_cmd(b, "/r/logs", "/r"),
                lambda b=bad: cloud.build_exec_tmux_command("echo hi", b),
            ):
                with pytest.raises(ValueError):
                    fn()
        for bad_launch in ("ava-..", "ava-foo..bar", "ava-" + "a" * 77):
            with pytest.raises(ValueError):
                cloud.build_tmux_launch_command(bad_launch, "echo hi")

        # Drive submit / read_logs 必须阻断 .. / . / 前导横线等路径穿越与非法首字符
        for bad_jid in ("..", ".", "foo..bar", "../escape", "-evil", "_lead", ".hidden", "a" * 81):
            with pytest.raises(ValueError, match="非法 job_id"):
                cloud_drive.submit_drive_job(tmp_path, job_id=bad_jid, task="tts", ep_rel_path="data/episodes/ep1")
            with pytest.raises(ValueError, match="非法 job_id"):
                cloud_drive.read_drive_job_logs(tmp_path, bad_jid)

        # 底层路径函数不再二次剥离 .log，确保名为 foo.log 的会话读写 foo.log.log / foo.log.exit
        assert cloud.remote_task_log_path("foo.log", "/r/logs") == "/r/logs/foo.log.log"
        assert cloud.remote_task_exit_path("foo.log", "/r/logs") == "/r/logs/foo.log.exit"
        probe = cloud.build_remote_task_probe_cmd("foo.log", "/r/logs", "/r")
        assert "tmux has-session -t foo.log " in probe
        assert "/r/logs/foo.log.log" in probe and "/r/.ava_task_foo.log.log" in probe and "/r/logs/foo.log.exit" in probe

    def test_validate_cloud_cli_args_拦截恶意会话名与任务名(self, tmp_path):
        for argv in (
            ["logs"], ["logs", "ava-tts", "-f"], ["logs", "ava-tts.log"], ["logs", "foo.log.log"],
            ["logs", "--session", "ep_tts_20261221_120000_s1of2"],
            ["logs", "--provider", "colab-drive", "job1.log"],
            ["wait", "ava-tts"], ["wait", "foo.log.log"], ["wait", "--session", "ep_tts_01"],
            ["attach", "ava-tts"], ["attach", "foo.log"], ["attach", "--session", "ava-probe"],
            ["status", "--task", "tts"], ["status", "--task", "ava-captions"],
            ["status", "--task", "a" * 76], ["status", "--task", "ava-" + "a" * 76],
            ["status", "--provider", "colab-drive", "--task", "a" * 80],
        ):
            ok, msg = cloud.validate_cloud_cli_args(argv, root=tmp_path)
            assert ok, f"{argv} 应放行，实际失败: {msg}"

        for argv in (
            ["logs", "ava-tts' ; touch /tmp/pwn #", "-f"], ["logs", "--session", "ava-tts' ; id #", "-f"],
            ["logs", "../secret"], ["logs", "ava/tts"], ["logs", "ava..tts"],
            ["logs", "--", "-evil"], ["logs", "--session=-evil"], ["logs", ""], ["logs", "--session", ""],
            ["logs", "--provider", "colab-drive", "a" * 80 + ".log"],
            ["wait", "ava-tts;rm -rf /"], ["wait", "--session", "../etc/passwd"], ["wait", "--", "-f"],
            ["attach", "ava-tts; id"], ["attach", "--session", "ava-tts && id"], ["attach", "../secret"],
            ["attach", "a" * 80 + ".log"],
            ["status", "--task", "../secret"], ["status", "--task", "tts' ; id #"],
            ["status", "--task=-evil"], ["status", "--task", ""],
            ["status", "--task", "a" * 77], ["status", "--provider", "autodl", "--task", "a" * 77],
            ["status", "--provider", "colab", "--task", "a" * 80],
            ["status", "--task", "ava-" + "a" * 77],
            ["status", "--provider", "colab-drive", "--task", "a" * 81],
        ):
            ok, msg = cloud.validate_cloud_cli_args(argv, root=tmp_path)
            assert not ok and msg, f"{argv} 必须被预检拦截"

    def test_cmd_logs_wait_attach_status_非法输入在SSH前硬失败与log后缀语义(self, monkeypatch, tmp_path, capsys):
        from pipeline import cloud_drive

        _no_config(monkeypatch)
        called: list[str] = []
        monkeypatch.setattr(cloud, "_ssh", lambda *a, **k: called.append("ssh"))
        monkeypatch.setattr(cloud, "is_ssh_reachable", lambda host: called.append("reach") or True)
        monkeypatch.setattr(cloud.subprocess, "call", lambda *a, **k: called.append("call") or 0)

        for bad in ("ava-tts' ; touch /tmp/pwn #", "../secret", "ava-tts;id", "-f", ""):
            for fn in (
                lambda b=bad: cloud.cmd_logs(argparse.Namespace(session=b, session_opt=None, follow=True, lines=10, raw=False)),
                lambda b=bad: cloud.cmd_logs(argparse.Namespace(session="ava-tts", session_opt=b, follow=False, lines=10, raw=False)),
                lambda b=bad: cloud.cmd_wait(argparse.Namespace(session=b, session_opt=None, interval=1.0, timeout=0.0, raw=False)),
                lambda b=bad: cloud.cmd_attach(argparse.Namespace(session_pos=b, session="ava-tts")),
                lambda b=bad: cloud.cmd_attach(argparse.Namespace(session_pos=None, session=b)),
                lambda b=bad: cloud.cmd_status(argparse.Namespace(provider=None, slot=None, task=b)),
            ):
                with pytest.raises(SystemExit, match="FAIL"):
                    fn()

        # 非 ava- 任务名 77–80 字符在 SSH 下补 ava- 后超 80，必须在任何输出/SSH 探测前硬失败
        capsys.readouterr()
        with pytest.raises(SystemExit, match="FAIL"):
            cloud.cmd_status(argparse.Namespace(provider="autodl", slot=None, task="a" * 77))
        assert capsys.readouterr().out == ""
        with pytest.raises(SystemExit, match="FAIL"):
            cloud.status_ops._status_ssh(
                argparse.Namespace(task="a" * 77), {"profile": {}}, cfg_global={},
                provider="autodl", host="autodl", rpaths=cloud.provider_remote_paths({}, "autodl"), sdata_primary={},
            )
        with pytest.raises(SystemExit, match="FAIL"):
            cloud.status_ops._status_colab_drive(argparse.Namespace(task="../secret"), {"drive_root": tmp_path}, {})

        assert called == [], f"非法或超长会话名不得触发任何远端探测/调用，实际调用: {called}"

        # 验证 .log 剥离精确行为：attach 不剥离；logs/wait 仅剥离一次（foo.log.log -> foo.log）；colab-drive 保留 job1.log
        att_argv: list[list[str]] = []
        monkeypatch.setattr(cloud.subprocess, "call", lambda argv, **k: att_argv.append(list(argv)) or 0)
        assert cloud.cmd_attach(argparse.Namespace(session_pos="foo.log", session="ava-tts")) == 0
        assert att_argv[-1][-1] == "tmux attach-session -t foo.log"

        seen_ssh: list[str] = []
        monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: seen_ssh.append(cmd) or _sp.CompletedProcess(cmd, 0, "ok\n", ""))
        assert cloud.cmd_logs(argparse.Namespace(session="foo.log.log", session_opt=None, follow=False, lines=10, raw=True)) == 0
        assert "/foo.log.log" in seen_ssh[-1] and "foo.log " not in seen_ssh[-1]

        done_probe = f"{cloud._PROBE_ALIVE_MARK}\n0\n{cloud._PROBE_EXIT_MARK}\n0\n{cloud._PROBE_LOG_MARK}\nOK\n"
        monkeypatch.setattr(cloud, "_ssh", lambda cmd, **k: seen_ssh.append(cmd) or _sp.CompletedProcess(cmd, 0, done_probe, ""))
        assert cloud.cmd_wait(argparse.Namespace(session="foo.log.log", session_opt=None, interval=1.0, timeout=0.0, raw=False)) == 0
        assert "tmux has-session -t foo.log " in seen_ssh[-1] and "/foo.log.log" in seen_ssh[-1] and "/foo.log.exit" in seen_ssh[-1]

        drive_dir = tmp_path / "drive_q"
        jdir = cloud_drive.submit_drive_job(drive_dir, job_id="job1.log", task="tts", ep_rel_path="data/episodes/ep1")
        (jdir / "worker.log").write_text("TARGET_JOB1_LOG\n", encoding="utf-8")
        (jdir / "status.json").write_text(json.dumps({"job_id": "job1.log", "state": "succeeded"}), encoding="utf-8")
        jdir2 = cloud_drive.submit_drive_job(drive_dir, job_id="job2_newer", task="tts", ep_rel_path="data/episodes/ep1")
        (jdir2 / "worker.log").write_text("WRONG_FALLBACK\n", encoding="utf-8")
        (jdir2 / "status.json").write_text(json.dumps({"job_id": "job2_newer", "state": "succeeded"}), encoding="utf-8")
        # 令 job2_newer 的 created_epoch 严格更新，若误剥离 job1.log 则会回落命中 job2_newer
        req2 = json.loads((jdir2 / "request.json").read_text(encoding="utf-8"))
        req2["created_epoch"] = float(req2.get("created_epoch", 0)) + 10.0
        (jdir2 / "request.json").write_text(json.dumps(req2), encoding="utf-8")
        monkeypatch.setattr(
            cloud,
            "load_cloud_config",
            lambda *a, **k: ({}, {"active_provider": "colab-drive", "profiles": {"colab-drive": {"drive_root": str(drive_dir)}}}),
        )
        capsys.readouterr()
        assert cloud.cmd_logs(argparse.Namespace(provider="colab-drive", session="job1.log", session_opt=None, follow=False, lines=10, raw=True)) == 0
        assert "TARGET_JOB1_LOG" in capsys.readouterr().out
        assert cloud.cmd_attach(argparse.Namespace(provider="colab-drive", session_pos="job1.log", session="ava-tts")) == 0
        assert "TARGET_JOB1_LOG" in capsys.readouterr().out

    def test_cmd_logs_follow_与_cmd_attach_纵深引号防御(self, monkeypatch):
        import shlex

        _no_config(monkeypatch)
        tricky_log_dir, tricky_root = "/tmp/log' ; touch /tmp/pwned #", "/tmp/root' ; echo hijacked #"
        monkeypatch.setattr(cloud, "load_cloud_config", lambda *a, **k: ({"remote_root": tricky_root, "remote_log_dir": tricky_log_dir}, {}))
        captured: list[list[str]] = []
        monkeypatch.setattr(cloud.subprocess, "call", lambda argv, **k: captured.append(list(argv)) or 0)

        assert cloud.cmd_logs(argparse.Namespace(session="ava-tts", session_opt=None, follow=True, lines=20, raw=False)) == 0
        remote_cmd = captured[0][-1]
        assert "printf '%s\\n'" in remote_cmd and _sp.run(["bash", "-n", "-c", remote_cmd], capture_output=True).returncode == 0
        toks = list(shlex.shlex(remote_cmd, posix=True, punctuation_chars=True))
        assert "touch" not in toks and "/tmp/pwned" not in toks
        assert f"No such file or directory: {tricky_log_dir}/ava-tts.log" in toks

        # 纵深校验 cmd_attach：即便未来放宽校验器，cmd_attach 自身仍对 session_name 做 shlex.quote
        captured.clear()
        monkeypatch.setattr(cloud.task_plan, "session_target", lambda *a, **k: "ava-tts; touch /tmp/pwned")
        assert cloud.cmd_attach(argparse.Namespace(session_pos=None, session="ava-tts")) == 0
        attach_cmd = captured[0][-1]
        assert _sp.run(["bash", "-n", "-c", attach_cmd], capture_output=True).returncode == 0
        assert list(shlex.shlex(attach_cmd, posix=True, punctuation_chars=True)) == ["tmux", "attach-session", "-t", "ava-tts; touch /tmp/pwned"]

    def test_build_remote_run_exec_tmux_lib_captions_含特殊字符路径安全转义(self):
        import shlex

        tricky_ep = "data/episodes/ep' ; touch /tmp/pwn $(id)"
        tricky_root, tricky_py, tricky_hb = "/tmp/root' ; echo rootpwn", "/tmp/py' ; echo pypwn/python", "/tmp/hb' ; rm -rf /"
        for task_name, extra in (("tts", "--redo '1, 2'"), ("probe", ""), ("captions", "Pool SP01 --batch 2")):
            cmd = cloud.build_remote_run_command(
                task=task_name, ep_rel_path=tricky_ep, remote_root=tricky_root,
                python=tricky_py, extra_args=extra, heartbeat_path=tricky_hb,
            )
            assert _sp.run(["bash", "-n", "-c", cmd], capture_output=True).returncode == 0
            toks = list(shlex.shlex(cmd, posix=True, punctuation_chars=True))
            assert not any(f in toks for f in ("/tmp/pwn", "rootpwn", "pypwn", "rm", "-rf")), f"{task_name}: {toks}"
            assert tricky_root in toks and tricky_hb in toks and tricky_py in toks
            if task_name == "tts":
                assert tricky_ep in toks and "1, 2" in toks
            elif task_name == "probe":
                assert f"{tricky_ep}/03-audio" in toks and f"{tricky_ep}/03-audio/probe.log" in toks
            else:
                assert f"{tricky_ep}/04-patch/shots" in toks

        # build_exec_tmux_command：外层与 tmux 内层命令均防注入且通过 bash -n
        tricky_log_dir = "/tmp/log' ; touch /tmp/pwn #"
        tmux_cmd, log_path = cloud.build_exec_tmux_command("echo 'hello world'", "ava-safe", log_dir=tricky_log_dir, heartbeat_path=tricky_hb)
        assert log_path == f"{tricky_log_dir}/ava-safe.log" and _sp.run(["bash", "-n", "-c", tmux_cmd], capture_output=True).returncode == 0
        outer_toks = list(shlex.shlex(tmux_cmd, posix=True, punctuation_chars=True))
        assert "/tmp/pwn" not in outer_toks and "rm" not in outer_toks and tricky_log_dir in outer_toks
        inner_arg = outer_toks[-1]
        assert _sp.run(["bash", "-n", "-c", inner_arg], capture_output=True).returncode == 0
        inner_toks = list(shlex.shlex(inner_arg, posix=True, punctuation_chars=True))
        assert "/tmp/pwn" not in inner_toks and "rm" not in inner_toks and tricky_hb in inner_toks and log_path in inner_toks

        # build_lib_captions_command：同样对 python 与 heartbeat_path 做安全转义
        lib_cmd = cloud.build_lib_captions_command("番池' ; rm -rf /", ["SP01"], tricky_root, python=tricky_py, heartbeat_path=tricky_hb)
        assert _sp.run(["bash", "-n", "-c", lib_cmd], capture_output=True).returncode == 0
        lib_toks = list(shlex.shlex(lib_cmd, posix=True, punctuation_chars=True))
        assert not any(f in lib_toks for f in ("rm", "pypwn", "rootpwn"))
        assert tricky_root in lib_toks and tricky_py in lib_toks and tricky_hb in lib_toks







