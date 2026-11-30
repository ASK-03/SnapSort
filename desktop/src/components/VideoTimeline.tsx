import { useRef, useState } from 'react';
import {
  getFaceThumbnailUrl,
  getVideoKeyframeThumbUrl,
  type VideoKeyframe,
  type VideoPerson,
  type VideoSearchHit,
} from '../api';
import { formatSeconds } from '../lib/format';

const LANE_COLORS = ['#10B981', '#F97316', '#8B5CF6', '#3B82F6', '#EC4899', '#14B8A6'];

export const VideoTimeline = ({
  duration,
  currentTime,
  cuts,
  people,
  keyframes,
  searchHits,
  focusedPersonId,
  onSeek,
  onScrubStart,
  onScrubEnd,
  onToggleFocusPerson,
}: {
  duration: number;
  currentTime: number;
  cuts: number[];
  people: VideoPerson[];
  keyframes: VideoKeyframe[];
  searchHits: VideoSearchHit[];
  focusedPersonId: number | null;
  onSeek: (sec: number) => void;
  onScrubStart?: () => void;
  onScrubEnd?: (sec: number) => void;
  onToggleFocusPerson: (faceId: number) => void;
}) => {
  const scrubRef = useRef<HTMLDivElement>(null);
  const draggingPointerIdRef = useRef<number | null>(null);
  const lastScrubTimeRef = useRef<number>(currentTime);
  const [isDragging, setIsDragging] = useState(false);
  const [hoverInfo, setHoverInfo] = useState<{ frac: number; time: number } | null>(null);

  const safeDur = Math.max(duration, 0.1);
  const pct = Math.max(0, Math.min(100, (currentTime / safeDur) * 100));

  const onScreenIds = new Set<number>();
  for (const p of people) {
    if (p.intervals.some((iv) => currentTime >= iv.start_sec && currentTime <= iv.end_sec)) {
      onScreenIds.add(p.face_id);
    }
  }
  const hasAnyOnScreen = onScreenIds.size > 0;

  const clientXToFracAndTime = (clientX: number, el: HTMLElement) => {
    const rect = el.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
    return { frac, time: frac * safeDur, rect };
  };

  const startScrub = (e: React.PointerEvent<HTMLDivElement>, showHover: boolean) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    e.preventDefault();
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {
      // Ignore if pointer capture is unavailable
    }
    draggingPointerIdRef.current = e.pointerId;
    setIsDragging(true);
    onScrubStart?.();
    const { frac, time } = clientXToFracAndTime(e.clientX, e.currentTarget);
    lastScrubTimeRef.current = time;
    if (showHover) {
      setHoverInfo({ frac, time });
    }
    onSeek(time);
  };

  const moveScrub = (e: React.PointerEvent<HTMLDivElement>, showHover: boolean) => {
    const { frac, time } = clientXToFracAndTime(e.clientX, e.currentTarget);
    if (showHover) {
      setHoverInfo({ frac, time });
    }
    if (draggingPointerIdRef.current === e.pointerId) {
      lastScrubTimeRef.current = time;
      onSeek(time);
    }
  };

  const endScrub = (e: React.PointerEvent<HTMLDivElement>, showHover: boolean) => {
    if (draggingPointerIdRef.current !== e.pointerId) return;
    draggingPointerIdRef.current = null;
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {
      // Ignore if pointer capture already released
    }
    const { time, rect } = clientXToFracAndTime(e.clientX, e.currentTarget);
    lastScrubTimeRef.current = time;
    setIsDragging(false);
    if (onScrubEnd) {
      onScrubEnd(time);
    } else {
      onSeek(time);
    }
    if (
      showHover &&
      (e.clientX < rect.left ||
        e.clientX > rect.right ||
        e.clientY < rect.top ||
        e.clientY > rect.bottom)
    ) {
      setHoverInfo(null);
    }
  };

  let hoverThumbUrl: string | null = null;
  let hoverPeopleNames: string[] = [];
  if (hoverInfo) {
    if (keyframes.length > 0) {
      let nearest = keyframes[0];
      let bestDist = Math.abs(nearest.t - hoverInfo.time);
      for (const kf of keyframes) {
        const d = Math.abs(kf.t - hoverInfo.time);
        if (d < bestDist) {
          bestDist = d;
          nearest = kf;
        }
      }
      if (nearest.thumb_path) {
        hoverThumbUrl = getVideoKeyframeThumbUrl(nearest.id);
      }
    }
    hoverPeopleNames = people
      .filter((p) => p.intervals.some((iv) => hoverInfo.time >= iv.start_sec && hoverInfo.time <= iv.end_sec))
      .map((p) => p.name);
  }

  return (
    <div className="bg-viewer-panel border-t border-border px-5 pt-3 pb-3 flex flex-col gap-2 shrink-0 select-none">
      {/* Sticky Top Block: Scrubber + Search Hits */}
      <div className="shrink-0 flex flex-col gap-2 pb-1">
        <div className="flex items-center gap-3">
          <span className="w-[152px] shrink-0 text-xs font-medium text-text-dim px-2">Timeline</span>
          <div
            ref={scrubRef}
            role="slider"
            aria-label="Video timeline scrubber"
            aria-valuemin={0}
            aria-valuemax={Math.round(safeDur)}
            aria-valuenow={Math.round(currentTime)}
            tabIndex={0}
            onPointerDown={(e) => startScrub(e, true)}
            onPointerMove={(e) => moveScrub(e, true)}
            onPointerUp={(e) => endScrub(e, true)}
            onPointerCancel={(e) => endScrub(e, true)}
            onPointerLeave={() => {
              if (draggingPointerIdRef.current === null) {
                setHoverInfo(null);
              }
            }}
            onKeyDown={(e) => {
              if (e.key === 'ArrowLeft') {
                e.preventDefault();
                onSeek(Math.max(0, currentTime - 5));
              } else if (e.key === 'ArrowRight') {
                e.preventDefault();
                onSeek(Math.min(safeDur, currentTime + 5));
              }
            }}
            className={`group relative flex-1 h-5 flex items-center touch-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent rounded-full ${
              isDragging ? 'cursor-grabbing' : 'cursor-pointer'
            }`}
          >
            <div className="relative w-full h-2.5 group-hover:h-3 transition-[height] duration-100 bg-viewer-track rounded-full overflow-hidden pointer-events-none">
              <div
                className="absolute left-0 top-0 bottom-0 bg-accent rounded-full"
                style={{ width: `${pct}%` }}
              />
              {cuts.map((c, idx) => (
                <span
                  key={`cut-${idx}-${c}`}
                  title={`Scene cut ${formatSeconds(c)}`}
                  className="absolute top-0 bottom-0 w-[1.5px] bg-viewer-tick"
                  style={{ left: `${Math.max(0, Math.min(100, (c / safeDur) * 100))}%` }}
                />
              ))}
            </div>
            <div
              className="absolute top-0 bottom-0 w-0.5 bg-white shadow-[0_0_0_1px_rgba(0,0,0,0.45)] pointer-events-none z-[4]"
              style={{ left: `${pct}%` }}
            >
              <span
                className={`absolute top-1/2 left-1/2 -translate-x-1/2 -translate-y-1/2 w-3.5 h-3.5 rounded-full bg-white border-2 border-accent shadow-[0_1px_6px_rgba(0,0,0,0.65)] transition-transform duration-100 ${
                  isDragging
                    ? 'scale-125 ring-4 ring-accent/35'
                    : 'group-hover:scale-110'
                }`}
              />
            </div>

            {hoverInfo && (
              <div
                className="absolute bottom-[24px] -translate-x-1/2 bg-surface border border-border rounded-lg p-1.5 w-[144px] shadow-xl pointer-events-none z-10 text-xs text-text"
                style={{ left: `clamp(72px, ${hoverInfo.frac * 100}%, calc(100% - 72px))` }}
              >
                {hoverThumbUrl && (
                  <img
                    src={hoverThumbUrl}
                    alt=""
                    className="w-full aspect-video object-cover rounded block mb-1 bg-black"
                  />
                )}
                <div className="tabular-nums truncate">
                  {formatSeconds(hoverInfo.time)}
                  {hoverPeopleNames.length > 0 ? ` · ${hoverPeopleNames.join(', ')}` : ''}
                </div>
              </div>
            )}
          </div>
        </div>

        {searchHits.length > 0 && (
          <div className="flex items-center gap-3">
            <span className="w-[152px] shrink-0 text-xs font-medium text-text-dim px-2">Search hits</span>
            <div className="relative flex-1 h-4">
              {searchHits.map((hit, idx) => {
                const t = hit.best_timestamp ?? hit.start_sec;
                const leftPct = Math.max(0, Math.min(100, (t / safeDur) * 100));
                return (
                  <button
                    key={`hit-${idx}-${t}`}
                    type="button"
                    onClick={() => onSeek(t)}
                    title={`${formatSeconds(t)} · ${hit.label}`}
                    aria-label={`Jump to hit at ${formatSeconds(t)}`}
                    style={{ left: `${leftPct}%` }}
                    className="absolute top-1/2 w-2.5 h-2.5 bg-amber-500 border-[1.5px] border-viewer-panel -translate-x-1/2 -translate-y-1/2 rotate-45 cursor-pointer z-[3] hover:scale-125 transition-transform focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                  />
                );
              })}
            </div>
          </div>
        )}
      </div>

      {/* Scrollable Person Appearance Lanes */}
      {people.length > 0 && (
        <div className="overflow-y-auto overscroll-contain max-h-[220px] pr-1.5 flex flex-col gap-2">
          {people.map((person, idx) => {
            const color = LANE_COLORS[idx % LANE_COLORS.length];
            const isFocused = focusedPersonId === person.face_id;
            const isOnScreen = onScreenIds.has(person.face_id);
            const avatarSrc = getFaceThumbnailUrl(person.face_id);

            let laneClass = 'opacity-80';
            if (focusedPersonId !== null) {
              laneClass = isFocused ? 'opacity-100 bg-white/[0.04] rounded-lg' : 'opacity-30 saturate-50';
            } else if (hasAnyOnScreen) {
              laneClass = isOnScreen ? 'opacity-100 bg-white/[0.04] rounded-lg' : 'opacity-35 saturate-50';
            }

            return (
              <div
                key={person.face_id}
                className={`flex items-center gap-3 py-0.5 transition-[opacity,filter,background-color] duration-150 ${laneClass}`}
              >
                <button
                  type="button"
                  onClick={() => onToggleFocusPerson(person.face_id)}
                  title={`Focus ${person.name} (${Math.round(person.total_sec)}s)`}
                  className={`w-[152px] shrink-0 flex items-center gap-2.5 px-2 py-1 rounded-lg text-[13px] font-medium text-left min-w-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                    isFocused
                      ? 'bg-accent-soft text-accent'
                      : 'text-text hover:bg-accent-soft hover:text-accent'
                  }`}
                >
                  <img
                    src={avatarSrc}
                    alt=""
                    style={isOnScreen || isFocused ? { boxShadow: `0 0 0 2px ${color}` } : undefined}
                    className="w-8 h-8 rounded-full object-cover shrink-0 bg-surface-hi"
                  />
                  <span className="truncate flex-1">{person.name}</span>
                  {isOnScreen && (
                    <span
                      aria-label="In frame"
                      style={{ backgroundColor: color }}
                      className="w-2 h-2 rounded-full shrink-0"
                    />
                  )}
                </button>

                <div
                  onPointerDown={(e) => {
                    if (e.target !== e.currentTarget) return;
                    startScrub(e, false);
                  }}
                  onPointerMove={(e) => moveScrub(e, false)}
                  onPointerUp={(e) => endScrub(e, false)}
                  onPointerCancel={(e) => endScrub(e, false)}
                  className={`relative flex-1 h-8 rounded-lg bg-viewer-track overflow-hidden touch-none ${
                    isDragging ? 'cursor-grabbing' : 'cursor-pointer'
                  }`}
                >
                  <div
                    className="absolute top-0 bottom-0 w-[1.5px] bg-white/60 pointer-events-none z-[4]"
                    style={{ left: `${pct}%` }}
                  />
                  {person.intervals.map((iv, ivIdx) => {
                    const leftPct = Math.max(0, Math.min(100, (iv.start_sec / safeDur) * 100));
                    const widthPct = Math.max(
                      2.0,
                      Math.min(100 - leftPct, ((iv.end_sec - iv.start_sec) / safeDur) * 100),
                    );
                    const seekTo = Math.max(0, iv.start_sec - 1);
                    const isActiveBar = currentTime >= iv.start_sec && currentTime <= iv.end_sec;
                    return (
                      <button
                        key={`${person.face_id}-iv-${ivIdx}`}
                        type="button"
                        onClick={() => onSeek(seekTo)}
                        title={`${person.name}: ${formatSeconds(iv.start_sec)}–${formatSeconds(iv.end_sec)}`}
                        aria-label={`${person.name} from ${formatSeconds(iv.start_sec)} to ${formatSeconds(iv.end_sec)}`}
                        style={{
                          left: `${leftPct}%`,
                          width: `${widthPct}%`,
                          backgroundColor: color,
                        }}
                        className={`absolute top-0.5 bottom-0.5 rounded-full cursor-pointer flex items-center justify-between px-0.5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white ${
                          isActiveBar ? 'ring-2 ring-white/85 brightness-110 shadow-md z-[2]' : ''
                        }`}
                      >
                        <img
                          src={avatarSrc}
                          alt=""
                          className="w-6 h-6 rounded-full object-cover border-2 border-white shadow-md shrink-0 pointer-events-none"
                        />
                        {widthPct >= 10 && (
                          <img
                            src={avatarSrc}
                            alt=""
                            className="w-6 h-6 rounded-full object-cover border-2 border-white shadow-md shrink-0 pointer-events-none"
                          />
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
