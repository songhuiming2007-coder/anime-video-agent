#!/usr/bin/env bash
# 环境自检。任何 pipeline 脚本运行前先跑，或 source 本文件复用 require_data。
#
#   ./pipeline/preflight.sh                    核心自检（data + ffmpeg/libass + ffprobe + python3 + fc-match）
#   ./pipeline/preflight.sh --tools            核心自检 + 扩展工具链能力诊断（ffmpeg_env/yt-dlp/deno/aria2c/rsync/swift/node）
#   ./pipeline/preflight.sh --init             在仓库里建 data/ 实体目录 + 骨架
#   ./pipeline/preflight.sh --init /Volumes/X/anime-video-data
#                                              在外置盘上建骨架，data/ 做符号链接指过去
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="$ROOT/data"
fail=0

# 最重要的一条：data/ 不可达时必须报错退出，**绝不自动创建**（AGENTS.md / docs/dev/STANDARD.md E5）。
# 三种失败分开报——修法完全不同，混成一句会让人查错方向。
require_data() {
  if [ ! -e "$DATA" ]; then
    if [ -L "$DATA" ]; then
      echo "FAIL  data 是悬空的符号链接，指向 $(readlink "$DATA")" >&2
      echo "      插上那块盘再跑。别 mkdir——会在挂载点里建实体目录，盘插上反而看不见" >&2
    else
      echo "FAIL  data 不存在。先建骨架：./pipeline/preflight.sh --init [外置盘目标目录]" >&2
    fi
    return 1
  fi
  if [ ! -d "$DATA/library" ]; then
    echo "FAIL  data 在，但 data/library 不在——骨架不全，或者指错了位置" >&2
    echo "      ./pipeline/preflight.sh --init [外置盘目标目录] 会补齐" >&2
    return 1
  fi
  return 0
}

# 被 source 时只提供函数，不执行检查
(return 0 2>/dev/null) && return 0

# --init：建骨架。**显式动作**，而且只在 data/ 还不存在时干活——
# 已经有 data/ 却指错位置时，替人「修好」它比报错更危险。
if [ "${1:-}" = "--init" ]; then
  target="${2:-}"
  if [ -e "$DATA" ] || [ -L "$DATA" ]; then
    where=$(readlink "$DATA" 2>/dev/null || echo "实体目录")
    # 花括号是必须的：全角「）」的字节会被 bash 当成变量名的一部分
    echo "FAIL  data 已存在（${where}）" >&2
    echo "      要换位置请自己处理，脚本不动已有数据" >&2
    exit 1
  fi
  if [ -n "$target" ]; then
    mkdir -p "$target" || exit 1
    ln -s "$target" "$DATA" || exit 1
  else
    mkdir -p "$DATA" || exit 1
  fi
  # 骨架与 docs/WORKFLOW.md / STANDARD.md 存储约定一致。models/hub 由 HF_HOME 自己建，不预建。
  mkdir -p "$DATA"/library/{raw,subs,index,notes,bgm,shots,vindex} \
           "$DATA"/models/local \
           "$DATA"/voice/{reference,probe} \
           "$DATA"/episodes || exit 1
  echo "OK    骨架已建：$(cd "$DATA" && pwd -P)"
  df -h "$DATA" | awk 'NR==2 {print "      落在 "$1"，剩余 "$4}'
  echo "      片源放 data/library/raw/<番>/，参考干声放 data/voice/reference/"
  exit 0
fi

check_tools=0
if [ "${1:-}" = "--tools" ]; then
  check_tools=1
elif [ -n "${1:-}" ]; then
  echo "FAIL  未知参数：${1}（支持：无参数 / --tools / --init [目标目录]）" >&2
  exit 2
fi

require_data || fail=1

if require_data 2>/dev/null; then
  avail=$(df -h "$DATA" | awk 'NR==2 {print $4}')
  echo "OK    data 可达，剩余 $avail"
fi

# 只列流水线真正会调的外部命令。ffmpeg 必须带 libass（烧字幕）。
# 不列 yt-dlp 之类「拿素材时可能用到」的工具（放到 --tools 按需诊断）——自检里列了用不到的东西，
# 就会有人为了让它变绿去装一个流水线根本不碰的包。
# 与 pipeline/ffmpeg_env.py 同源：ffmpeg / ffprobe 在 PATH 缺失时自动探测标准 Homebrew keg-only
# ffmpeg-full 前缀（避免纯 ffmpeg-full 环境下先报 FAIL 再报 OK 的 Split-Brain 矛盾）。
_find_ff_tool() {
  local name="$1"
  if command -v "$name" >/dev/null 2>&1; then
    printf 'path:%s\n' "$(command -v "$name")"
    return 0
  fi
  local cand
  for cand in "/opt/homebrew/opt/ffmpeg-full/bin/${name}" "/usr/local/opt/ffmpeg-full/bin/${name}"; do
    if [ -x "$cand" ]; then
      printf 'keg:%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

for t in ffmpeg ffprobe; do
  found=$(_find_ff_tool "$t" || true)
  if [ -n "$found" ]; then
    case "$found" in
      path:*) echo "OK    ${t}（${found#path:}）" ;;
      keg:*)  echo "OK    ${t}（经 keg-only ffmpeg-full：${found#keg:}；pipeline 运行时自动回落）" ;;
    esac
  else
    echo "FAIL  缺少 ${t}（macOS 可执行 brew install ffmpeg-full）" >&2
    fail=1
  fi
done

if command -v python3 >/dev/null 2>&1; then
  echo "OK    python3"
else
  echo "FAIL  缺少 python3" >&2
  fail=1
fi

# 有 ffmpeg 不等于能烧字幕：ass 滤镜要编译时链上 libass，缺了整条渲染在最后一步才炸。
# Homebrew 自 ffmpeg 9 起将 libass 移入 keg-only 的 ffmpeg-full；先探 PATH 中 ffmpeg，
# 缺失 ass 时再探标准 Homebrew ffmpeg-full 前缀（与 pipeline/ffmpeg_env.py 保持一致）。
# **别用管道判**：`set -o pipefail` 下 `ffmpeg -filters | grep -q` 会因为 grep 提前
# 关掉管道让 ffmpeg 吃 SIGPIPE，整条管道判非零；改为 2>/dev/null 隔离 stderr 警告，
# 再用 herestring `grep -Eq` 逐行精确匹配，彻底免疫首行 Fontconfig/dyld warning。
_has_ass_filter() {
  local bin="$1"
  local probe
  probe=$("$bin" -hide_banner -h filter=ass 2>/dev/null || true)
  grep -Eq '^[[:space:]]*Filter ass([[:space:]]|$)' <<< "$probe"
}

libass_ffmpeg=""
if command -v ffmpeg >/dev/null 2>&1 && _has_ass_filter ffmpeg; then
  libass_ffmpeg="$(command -v ffmpeg)"
  echo "OK    ffmpeg 带 libass（${libass_ffmpeg}）"
else
  for cand in /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg /usr/local/opt/ffmpeg-full/bin/ffmpeg; do
    if [ -x "$cand" ] && _has_ass_filter "$cand"; then
      libass_ffmpeg="$cand"
      echo "OK    ffmpeg 带 libass（经 keg-only ffmpeg-full：${cand}；pipeline 运行时自动回落）"
      break
    fi
  done
  if [ -z "$libass_ffmpeg" ]; then
    echo "FAIL  ffmpeg 没有 ass 滤镜，烧不了字幕（Homebrew 自 ffmpeg 9 起将 libass 移入 keg-only 的 ffmpeg-full；执行 brew install ffmpeg-full）" >&2
    fail=1
  fi
fi

# subtitle_metrics 依赖 fontconfig（fc-match）解析真实字体文件；缺失时提醒但不阻断纯渲染
if command -v fc-match >/dev/null 2>&1; then
  echo "OK    fc-match"
else
  echo "WARN  缺少 fc-match（fontconfig），subtitle_metrics 字宽精确测算可能退化（macOS 可执行 brew install fontconfig）" >&2
fi

# 系统盘余量偏低时提醒，避免误写
root_avail=$(df -g / | awk 'NR==2 {print $4}')
if [ "$root_avail" -lt 20 ]; then
  echo "WARN  系统盘仅剩 ${root_avail}G，确认所有大件都写在 data/ 下" >&2
fi

if [ "$check_tools" -eq 1 ]; then
  echo "--- 扩展工具链能力诊断（--tools，可选工具缺失仅报 WARN） ---"
  py_bin=""
  if [ -x "$ROOT/.venv/bin/python" ]; then
    py_bin="$ROOT/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    py_bin="$(command -v python3)"
  fi

  if [ -n "$py_bin" ]; then
    if PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" -m pipeline.ffmpeg_env --check; then
      echo "OK    ffmpeg_env 核心滤镜与脚本参数能力探测通过"
    else
      echo "FAIL  ffmpeg_env 核心能力探测未通过" >&2
      fail=1
    fi

    if ! PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" "$py_bin" - <<'PY'; then
import importlib.metadata as md
from pipeline.acquire import yt_dlp_runtime_status

st = yt_dlp_runtime_status()
def fmt(ok, msg):
    print(f"{'OK   ' if ok else 'WARN '} {msg}")

ejs_ver = ""
if st.get("yt_dlp_ejs"):
    try:
        ejs_ver = md.version("yt-dlp-ejs")
    except Exception:
        ejs_ver = "installed"
if st.get("yt_dlp_in_venv"):
    fmt(bool(st.get("yt_dlp_version")), f"yt-dlp={st.get('yt_dlp_version') or '版本未知'} (venv=True)")
elif st.get("yt_dlp_path"):
    fmt(False, f"yt-dlp 仅存在于系统 PATH（{st.get('yt_dlp_path')}），未装入项目 venv（缺少项目内 yt-dlp-ejs）")
else:
    fmt(False, "yt-dlp=未安装")
fmt(bool(st.get("yt_dlp_ejs")), f"yt-dlp-ejs={ejs_ver or '未安装（YouTube 签名求解需要）'}")
fmt(bool(st.get("deno")), f"deno={st.get('deno') or '未安装（YouTube EJS 推荐）'}")
fmt(bool(st.get("aria2c")), f"aria2c={st.get('aria2c') or '未安装（可选分段加速）'}")
PY
      echo "WARN  yt-dlp 运行时探针执行失败（${py_bin}）" >&2
    fi
  else
    echo "WARN  无可用 python3，跳过 ffmpeg_env / yt-dlp 探针" >&2
  fi

  if command -v rsync >/dev/null 2>&1; then
    rsync_ver=$(rsync --version 2>&1 || true)
    echo "OK    rsync：${rsync_ver%%$'\n'*}"
  else
    echo "WARN  缺少 rsync（云端同步需要）" >&2
  fi

  if command -v swift >/dev/null 2>&1; then
    swift_ver=$(swift --version 2>&1 || true)
    echo "OK    swift：${swift_ver%%$'\n'*}"
  else
    echo "WARN  缺少 swift（macOS Vision OCR 需要）" >&2
  fi

  if command -v node >/dev/null 2>&1; then
    node_ver=$(node -v 2>&1 || true)
    node_clean="${node_ver#v}"
    IFS='.' read -r node_maj node_min _node_patch <<< "$node_clean"
    if [[ "${node_maj:-}" =~ ^[0-9]+$ && "${node_min:-}" =~ ^[0-9]+$ ]] && \
       { [ "$node_maj" -gt 22 ] || { [ "$node_maj" -eq 22 ] && [ "$node_min" -ge 12 ]; }; }; then
      echo "OK    node：${node_ver}（满足桌面端 >=22.12.0）"
    else
      echo "WARN  node 版本过低或无法解析：${node_ver}（桌面端要求 >=22.12.0）" >&2
    fi
  else
    echo "WARN  缺少 node（桌面端构建与单测需要 >=22.12.0）" >&2
  fi
fi

exit "$fail"
