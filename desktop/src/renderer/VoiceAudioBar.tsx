// 03.5 顺听面板子组件（从 VoicePanel.tsx 抽离）：独立音频播放条 NowPlayingBar、待重配词高亮 Marked 与时钟格式化。
// 无任何 RPC 写调用（受 TG-4′/TG-10 保护的 voice.* 写路径全部保留在 VoicePanel.tsx）。
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { encodeMediaUrl } from "../shared/mediaUrl";
import { Icon } from "./icons";
import { Disclosure, IconSwap } from "./motion";

/** 播放条时钟：段都是秒级，不显小时。NaN / 负数落 0:00。 */
export function formatAudioClock(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) return "0:00";
  const s = Math.floor(sec);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}


export type QueueItem = { wav: string; label: string; mtime: number | null };

/**
 * 独立播放条组件：自己持有 <audio> 与 rAF 60fps 进度条 DOM 更新，
 * 避免播放期间每秒多次重渲染整张段落列表（40+ 段零重排）。
 */
export function NowPlayingBar({
  epKey,
  current,
  remainingCount,
  paused,
  onPausedChange,
  onTogglePauseRef,
  onEnded,
  onStop,
}: {
  epKey: string;
  current: QueueItem | null;
  remainingCount: number;
  paused: boolean;
  onPausedChange: (p: boolean) => void;
  onTogglePauseRef: React.MutableRefObject<(() => void) | null>;
  onEnded: () => void;
  onStop: () => void;
}) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const seekRef = useRef<HTMLInputElement | null>(null);
  const draggingSeekRef = useRef(false);
  const [clock, setClock] = useState<{ sec: number; dur: number }>({ sec: 0, dur: 0 });
  const [playErr, setPlayErr] = useState<string | null>(null);

  const src = current ? encodeMediaUrl("episodes", `${epKey}/03-audio/${current.wav}`) : "";

  const togglePause = useCallback(() => {
    const a = audioRef.current;
    if (!a || !current) return;
    if (a.paused) {
      onPausedChange(false);
      void a.play().catch(() => onPausedChange(true));
    } else {
      a.pause();
      onPausedChange(true);
    }
  }, [current, onPausedChange]);

  useEffect(() => {
    onTogglePauseRef.current = togglePause;
    return () => {
      onTogglePauseRef.current = null;
    };
  }, [togglePause, onTogglePauseRef]);

  // 切段自动播放
  useEffect(() => {
    draggingSeekRef.current = false;
    setPlayErr(null);
    setClock({ sec: 0, dur: 0 });
    if (seekRef.current) {
      seekRef.current.max = "0";
      seekRef.current.value = "0";
      seekRef.current.disabled = true;
    }
    if (!current) {
      onPausedChange(false);
      return;
    }
    const a = audioRef.current;
    if (!a) return;
    onPausedChange(false);
    void a.play().catch(() => onPausedChange(true));
  }, [current, onPausedChange]);

  // 60fps 进度条直接写 DOM ref，数字时钟仅在整数秒变化时更新 React 状态
  useEffect(() => {
    const a = audioRef.current;
    if (!a || !current) return;
    let rafId = 0;
    const syncDom = () => {
      const t = Number.isFinite(a.currentTime) ? a.currentTime : 0;
      const d = Number.isFinite(a.duration) && a.duration > 0 ? a.duration : 0;
      const inp = seekRef.current;
      if (inp && !draggingSeekRef.current) {
        inp.max = String(d);
        inp.disabled = d <= 0;
        inp.value = String(d > 0 ? Math.min(t, d) : 0);
        inp.setAttribute("aria-valuetext", `${formatAudioClock(t)} / ${formatAudioClock(d)}`);
      }
      const sec = Math.floor(t);
      const dur = Math.floor(d);
      setClock((prev) => (prev.sec === sec && prev.dur === dur ? prev : { sec, dur }));
    };
    const loop = () => {
      syncDom();
      if (!a.paused && !a.ended) {
        rafId = requestAnimationFrame(loop);
      } else {
        rafId = 0;
      }
    };
    const startLoop = () => {
      if (rafId === 0) rafId = requestAnimationFrame(loop);
    };
    const stopLoop = () => {
      if (rafId !== 0) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      syncDom();
    };
    a.addEventListener("play", startLoop);
    a.addEventListener("playing", startLoop);
    a.addEventListener("pause", stopLoop);
    a.addEventListener("ended", stopLoop);
    a.addEventListener("loadedmetadata", syncDom);
    a.addEventListener("durationchange", syncDom);
    a.addEventListener("seeked", syncDom);
    syncDom();
    if (!a.paused) startLoop();
    return () => {
      if (rafId !== 0) cancelAnimationFrame(rafId);
      a.removeEventListener("play", startLoop);
      a.removeEventListener("playing", startLoop);
      a.removeEventListener("pause", stopLoop);
      a.removeEventListener("ended", stopLoop);
      a.removeEventListener("loadedmetadata", syncDom);
      a.removeEventListener("durationchange", syncDom);
      a.removeEventListener("seeked", syncDom);
    };
  }, [current]);

  return (
    <>
      <Disclosure open={current !== null} keepLastContent>
        {current !== null && (
          <div className="voice-nowplaying ui-card-enter" data-testid="voice-nowplaying">
            <button
              type="button"
              className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
              data-testid="voice-nowplaying-toggle"
              onClick={togglePause}
              aria-label={paused ? "继续播放" : "暂停播放"}
            >
              <IconSwap
                active={paused ? "play" : "pause"}
                items={[
                  { key: "play", icon: <Icon name="play" size="sm" /> },
                  { key: "pause", icon: <Icon name="pause" size="sm" /> },
                ]}
              />
            </button>
            <span key={current.label} className="voice-nowplaying-name ui-fade-swap">段 {current.label}</span>
            {remainingCount > 0 && <span className="ui-badge">余 {remainingCount} 段</span>}
            <input
              ref={seekRef}
              type="range"
              className="voice-nowplaying-seek"
              data-testid="voice-seek"
              aria-label="播放进度"
              aria-valuetext={`${formatAudioClock(clock.sec)} / ${formatAudioClock(clock.dur)}`}
              min={0}
              max={0}
              step={0.05}
              defaultValue={0}
              disabled
              onPointerDown={(e) => {
                draggingSeekRef.current = true;
                try {
                  e.currentTarget.setPointerCapture(e.pointerId);
                } catch {
                  /* 合成事件或已失效指针 */
                }
              }}
              onPointerUp={(e) => {
                draggingSeekRef.current = false;
                try {
                  if (e.currentTarget.hasPointerCapture(e.pointerId)) e.currentTarget.releasePointerCapture(e.pointerId);
                } catch {
                  /* 忽略释放失败 */
                }
              }}
              onPointerCancel={() => {
                draggingSeekRef.current = false;
              }}
              onLostPointerCapture={() => {
                draggingSeekRef.current = false;
              }}
              onChange={(e) => {
                const a = audioRef.current;
                const next = Number(e.target.value);
                if (!a || !Number.isFinite(next) || !Number.isFinite(a.duration) || a.duration <= 0) return;
                a.currentTime = Math.max(0, Math.min(a.duration, next));
                const sec = Math.floor(a.currentTime);
                const dur = Math.floor(a.duration);
                setClock((prev) => (prev.sec === sec && prev.dur === dur ? prev : { sec, dur }));
              }}
            />
            <span className="voice-nowplaying-clock">
              {formatAudioClock(clock.sec)} / {formatAudioClock(clock.dur)}
            </span>
            <button
              type="button"
              className="ui-btn ui-btn--ghost ui-btn--sm ui-btn--icon"
              onClick={() => {
                audioRef.current?.pause();
                onStop();
              }}
              aria-label="停止播放"
            >
              <Icon name="close" size="sm" />
            </button>
          </div>
        )}
      </Disclosure>
      <Disclosure open={playErr !== null} keepLastContent>
        {playErr && (
          <div className="notice notice--err voice-msg-bar ui-error-shake" role="alert">
            <Icon name="alert" size="sm" />
            <span>{playErr}</span>
          </div>
        )}
      </Disclosure>
      {/* key 带 mtime：重配后同名 wav 换了内容，强制换一个元素重新取，不播旧缓冲（D87） */}
      {current !== null && (
        <audio
          key={`${current.wav}@${current.mtime ?? ""}`}
          ref={audioRef}
          src={src}
          data-testid="voice-audio"
          onPlay={() => onPausedChange(false)}
          onPause={() => onPausedChange(true)}
          onEnded={onEnded}
          onError={() => {
            onPausedChange(true);
            setPlayErr(`段 ${current.label} 音频无法播放，可能文件尚未写完或已损坏`);
          }}
        />
      )}
    </>
  );
}


/** 段落文字里标出已录、待重配的词 */
export function Marked({ text, marks }: { text: string; marks: string[] }) {
  if (marks.length === 0) return <>{text}</>;
  const uniq = [...new Set(marks)];
  const re = new RegExp(`(${uniq.map((m) => m.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "g");
  return (
    <>
      {text.split(re).map((part, i) =>
        uniq.includes(part) ? (
          <mark key={i} className="voice-mark">
            {part}
          </mark>
        ) : (
          <Fragment key={i}>{part}</Fragment>
        ),
      )}
    </>
  );
}

