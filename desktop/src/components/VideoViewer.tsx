import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ChevronLeft,
  ChevronRight,
  Info,
  Loader2,
  Maximize2,
  Minimize2,
  Users,
  X,
} from 'lucide-react';
import {
  getFaceThumbnailUrl,
  getVideoProxyStatus,
  getVideoStreamUrl,
  getVideoTimeline,
  requestVideoProxy,
  type VideoTimelineResponse,
} from '../api';
import { formatSeconds } from '../lib/format';
import { useAppStore } from '../store';
import { VideoTimeline } from './VideoTimeline';
import { WindowControls } from './WindowControls';

const PROXY_PREFERRED_CODECS = new Set([
  'hevc',
  'h265',
  'prores',
  'mpeg2video',
  'mpeg4',
  'wmv3',
  'vc1',
]);

export const VideoViewer = () => {
  const {
    videoViewerSession,
    setVideoViewerSession,
    setSelectedPerson,
    setViewMode,
    setSearchQuery,
  } = useAppStore();

  const videoRef = useRef<HTMLVideoElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const prevFocusRef = useRef<HTMLElement | null>(null);
  const pendingSeekRef = useRef<number | null>(null);
  const isScrubbingRef = useRef(false);
  const wasPlayingBeforeScrubRef = useRef(false);
  const lastVideoSeekMsRef = useRef(0);
  const proxyRequestedForRef = useRef<number | null>(null);
  const currentTimeRef = useRef(0);
  const backdropPointerDownRef = useRef(false);

  const [timeline, setTimeline] = useState<VideoTimelineResponse | null>(null);
  const [playing, setPlaying] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  currentTimeRef.current = currentTime;
  const [duration, setDuration] = useState(0);
  const [speed, setSpeed] = useState<1 | 1.5 | 2>(1);
  const [drawer, setDrawer] = useState<'none' | 'people' | 'details'>('none');
  const [focusedPersonId, setFocusedPersonId] = useState<number | null>(null);
  const [useProxy, setUseProxy] = useState(false);
  const [proxyState, setProxyState] = useState<'idle' | 'converting' | 'failed'>('idle');
  const [proxyError, setProxyError] = useState<string | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  useEffect(() => {
    const onFsChange = () => {
      setIsFullscreen(
        document.fullscreenElement === dialogRef.current ||
          document.fullscreenElement === document.documentElement
      );
    };
    document.addEventListener('fullscreenchange', onFsChange);
    return () => document.removeEventListener('fullscreenchange', onFsChange);
  }, []);

  // Capture focus when opening & restore on close
  useEffect(() => {
    if (videoViewerSession) {
      if (!prevFocusRef.current) {
        prevFocusRef.current = document.activeElement as HTMLElement | null;
      }
    } else if (prevFocusRef.current) {
      prevFocusRef.current.focus?.();
      prevFocusRef.current = null;
    }
  }, [videoViewerSession]);

  const triggerProxyFallback = useCallback(async (targetVideoId: number) => {
    if (proxyRequestedForRef.current === targetVideoId) return;
    proxyRequestedForRef.current = targetVideoId;
    setProxyState('converting');
    setProxyError(null);
    try {
      const res = await requestVideoProxy(targetVideoId);
      if (res.status === 'ready') {
        pendingSeekRef.current = currentTimeRef.current;
        setProxyState('idle');
        setUseProxy(true);
      } else if (res.status === 'failed') {
        setProxyState('failed');
        setProxyError(res.error || 'Proxy transcoding failed');
      }
    } catch {
      setProxyState('failed');
      setProxyError('Could not start H.264 proxy transcoding');
    }
  }, []);

  // Load timeline metadata whenever active video or query changes
  useEffect(() => {
    if (!videoViewerSession) {
      setTimeline(null);
      return;
    }

    const controller = new AbortController();
    pendingSeekRef.current = Math.max(0, videoViewerSession.startTime || 0);
    setCurrentTime(pendingSeekRef.current);
    setPlaying(false);
    setFocusedPersonId(null);
    setUseProxy(false);
    setProxyState('idle');
    setProxyError(null);
    proxyRequestedForRef.current = null;

    getVideoTimeline(videoViewerSession.videoId, videoViewerSession.query, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) {
          setTimeline(data);
          setDuration(data.duration || data.video?.duration || 0);
          const codec = data.video?.codec?.toLowerCase() ?? '';
          if (data.video?.proxy_path) {
            setUseProxy(true);
            setProxyState('idle');
          } else if (codec && PROXY_PREFERRED_CODECS.has(codec)) {
            void triggerProxyFallback(videoViewerSession.videoId);
          }
        }
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          console.error('Failed to load video timeline:', err);
        }
      });

    return () => controller.abort();
  }, [videoViewerSession?.videoId, videoViewerSession?.query, triggerProxyFallback]);

  // Sync playback rate
  useEffect(() => {
    if (videoRef.current) {
      videoRef.current.playbackRate = speed;
    }
  }, [speed, useProxy, videoViewerSession?.videoId]);

  // Smooth rAF playhead sync while playing
  useEffect(() => {
    if (!playing) return;
    let rafId = 0;
    const tick = () => {
      if (!isScrubbingRef.current && videoRef.current) {
        setCurrentTime(videoRef.current.currentTime);
      }
      rafId = requestAnimationFrame(tick);
    };
    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [playing]);

  const closeViewer = useCallback(() => {
    videoRef.current?.pause();
    setPlaying(false);
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => {});
    }
    setVideoViewerSession(null);
  }, [setVideoViewerSession]);

  const seekTo = useCallback((sec: number) => {
    const safeDur = duration || timeline?.duration || 0;
    const clamped = Math.max(0, safeDur > 0 ? Math.min(safeDur, sec) : sec);
    setCurrentTime(clamped);
    if (isScrubbingRef.current) {
      const now = performance.now();
      if (now - lastVideoSeekMsRef.current >= 45) {
        lastVideoSeekMsRef.current = now;
        if (videoRef.current && videoRef.current.readyState >= 1) {
          videoRef.current.currentTime = clamped;
        } else {
          pendingSeekRef.current = clamped;
        }
      }
      return;
    }
    if (videoRef.current && videoRef.current.readyState >= 1) {
      videoRef.current.currentTime = clamped;
    } else {
      pendingSeekRef.current = clamped;
    }
  }, [duration, timeline?.duration]);

  const handleScrubStart = useCallback(() => {
    isScrubbingRef.current = true;
    lastVideoSeekMsRef.current = 0;
    const el = videoRef.current;
    if (el && !el.paused) {
      wasPlayingBeforeScrubRef.current = true;
      el.pause();
    } else {
      wasPlayingBeforeScrubRef.current = false;
    }
  }, []);

  const handleScrubEnd = useCallback((sec: number) => {
    isScrubbingRef.current = false;
    const safeDur = duration || timeline?.duration || 0;
    const clamped = Math.max(0, safeDur > 0 ? Math.min(safeDur, sec) : sec);
    setCurrentTime(clamped);
    const el = videoRef.current;
    if (el && el.readyState >= 1) {
      el.currentTime = clamped;
    } else {
      pendingSeekRef.current = clamped;
    }
    if (wasPlayingBeforeScrubRef.current) {
      wasPlayingBeforeScrubRef.current = false;
      el?.play().catch(() => {});
    }
  }, [duration, timeline?.duration]);

  const togglePlay = useCallback(() => {
    const el = videoRef.current;
    if (!el) return;
    if (el.paused) {
      el.play().catch((err: unknown) => {
        console.error('Video play failed:', err);
        const name = err instanceof Error ? err.name : '';
        if (name === 'NotSupportedError' && !useProxy && videoViewerSession) {
          void triggerProxyFallback(videoViewerSession.videoId);
        }
      });
    } else {
      el.pause();
    }
  }, [useProxy, videoViewerSession, triggerProxyFallback]);

  const searchHits = useMemo(() => timeline?.search_hits ?? [], [timeline?.search_hits]);
  const people = useMemo(() => timeline?.people ?? [], [timeline?.people]);

  const jumpPrevHit = useCallback(() => {
    if (!searchHits.length) return;
    const sorted = [...searchHits].sort((a, b) => a.best_timestamp - b.best_timestamp);
    const prev = [...sorted].reverse().find((h) => h.best_timestamp < currentTime - 1.0);
    if (prev) seekTo(prev.best_timestamp);
    else seekTo(sorted[sorted.length - 1].best_timestamp);
  }, [searchHits, currentTime, seekTo]);

  const jumpNextHit = useCallback(() => {
    if (!searchHits.length) return;
    const sorted = [...searchHits].sort((a, b) => a.best_timestamp - b.best_timestamp);
    const next = sorted.find((h) => h.best_timestamp > currentTime + 1.0);
    if (next) seekTo(next.best_timestamp);
    else seekTo(sorted[0].best_timestamp);
  }, [searchHits, currentTime, seekTo]);

  const jumpNextPersonAppearance = useCallback(() => {
    if (focusedPersonId === null) return;
    const person = people.find((p) => p.face_id === focusedPersonId);
    if (!person || !person.intervals.length) return;
    const next = person.intervals.find((iv) => iv.start_sec > currentTime + 0.5) ?? person.intervals[0];
    seekTo(Math.max(0, next.start_sec - 1));
  }, [focusedPersonId, people, currentTime, seekTo]);

  // Poll H.264 proxy transcode when converting
  useEffect(() => {
    if (proxyState !== 'converting' || !videoViewerSession) return;
    const vid = videoViewerSession.videoId;
    const timer = window.setInterval(async () => {
      try {
        const status = await getVideoProxyStatus(vid);
        if (status.status === 'ready') {
          pendingSeekRef.current = currentTime;
          setProxyState('idle');
          setUseProxy(true);
        } else if (status.status === 'failed') {
          setProxyState('failed');
          setProxyError(status.error || 'Proxy transcoding failed');
        }
      } catch (err) {
        console.error('Proxy poll error:', err);
      }
    }, 1200);
    return () => window.clearInterval(timer);
  }, [proxyState, videoViewerSession, currentTime]);

  // Keyboard shortcuts
  useEffect(() => {
    if (!videoViewerSession) return;
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA')) return;

      if (e.key === 'Escape') {
        e.preventDefault();
        if (document.fullscreenElement) {
          void document.exitFullscreen().catch(() => {});
          return;
        }
        closeViewer();
      } else if (e.key === ' ') {
        e.preventDefault();
        togglePlay();
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        seekTo(currentTime - 5);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        seekTo(currentTime + 5);
      } else if (e.key === '[') {
        e.preventDefault();
        jumpPrevHit();
      } else if (e.key === ']') {
        e.preventDefault();
        jumpNextHit();
      } else if (e.key.toLowerCase() === 'n' && focusedPersonId !== null) {
        e.preventDefault();
        jumpNextPersonAppearance();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    videoViewerSession,
    closeViewer,
    togglePlay,
    seekTo,
    currentTime,
    jumpPrevHit,
    jumpNextHit,
    focusedPersonId,
    jumpNextPersonAppearance,
  ]);

  if (!videoViewerSession) return null;

  const playlist = videoViewerSession.playlist ?? [];
  const currentIdx = Math.max(0, playlist.findIndex((p) => p.videoId === videoViewerSession.videoId));
  const hasPrevVideo = playlist.length > 1 && currentIdx > 0;
  const hasNextVideo = playlist.length > 1 && currentIdx < playlist.length - 1;

  const switchPlaylist = (nextIdx: number) => {
    const item = playlist[nextIdx];
    if (!item) return;
    setVideoViewerSession({
      ...videoViewerSession,
      videoId: item.videoId,
      startTime: item.startTime ?? 0,
    });
  };

  const toggleFullscreen = async () => {
    const el = dialogRef.current;
    if (!el) return;
    if (document.fullscreenElement) {
      await document.exitFullscreen().catch(() => {});
      setIsFullscreen(false);
      return;
    }
    if (el.requestFullscreen) {
      try {
        await el.requestFullscreen();
        setIsFullscreen(true);
        return;
      } catch {
        // Fallback below if element fullscreen is blocked
      }
    }
    if (document.documentElement.requestFullscreen) {
      try {
        await document.documentElement.requestFullscreen();
        setIsFullscreen(true);
        return;
      } catch {
        // Fallback below if document fullscreen is blocked
      }
    }
    setIsFullscreen((prev) => !prev);
  };

  const videoInfo = timeline?.video;
  const filename =
    videoInfo?.filename ||
    playlist[currentIdx]?.filename ||
    `Video ${videoViewerSession.videoId}`;
  const totalDur = duration || timeline?.duration || videoInfo?.duration || 0;
  const onScreenPeople = people
    .filter((p) => p.intervals.some((iv) => currentTime >= iv.start_sec && currentTime <= iv.end_sec))
    .map((p) => p.name);

  return (
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label={`Video viewer: ${filename}`}
      className={`fixed inset-0 ${isFullscreen ? 'z-[70]' : 'z-50'} bg-viewer-bg text-text flex flex-col select-none`}
    >
      {/* Header matching approved prototype and Electron frameless window rules */}
      <header
        className="window-drag relative z-30 h-11 min-h-[var(--window-height)] shrink-0 bg-viewer-header border-b border-border grid grid-cols-[1fr_auto_1fr] items-center gap-3"
        style={{
          paddingLeft: 'calc(16px + var(--window-left))',
          paddingRight: '12px',
        }}
      >
        <div className="window-interactive flex items-center gap-2 min-w-0">
          <button
            type="button"
            onClick={closeViewer}
            aria-label="Close video viewer"
            title="Close (Escape)"
            className="pressable cursor-pointer w-8 h-8 rounded-lg bg-viewer-control hover:bg-viewer-control-hover text-text grid place-items-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
          >
            <X size={17} />
          </button>
          {playlist.length > 1 && (
            <div className="flex items-center gap-1">
              <button
                type="button"
                disabled={!hasPrevVideo}
                onClick={() => switchPlaylist(currentIdx - 1)}
                aria-label="Previous video"
                className="pressable cursor-pointer w-7 h-7 rounded-md bg-viewer-control hover:bg-viewer-control-hover disabled:opacity-35 disabled:cursor-default text-text grid place-items-center"
              >
                <ChevronLeft size={15} />
              </button>
              <button
                type="button"
                disabled={!hasNextVideo}
                onClick={() => switchPlaylist(currentIdx + 1)}
                aria-label="Next video"
                className="pressable cursor-pointer w-7 h-7 rounded-md bg-viewer-control hover:bg-viewer-control-hover disabled:opacity-35 disabled:cursor-default text-text grid place-items-center"
              >
                <ChevronRight size={15} />
              </button>
            </div>
          )}
        </div>

        <div className="flex items-center justify-center gap-2 min-w-0 max-w-full">
          <span className="text-[13px] font-medium text-text truncate max-w-[240px]" title={filename}>
            {filename}
          </span>
          {playlist.length > 0 && (
            <>
              <span className="text-xs text-text-mute shrink-0" aria-hidden="true">·</span>
              <span className="text-xs text-text-mute tabular-nums shrink-0">
                {currentIdx + 1} of {playlist.length}
              </span>
            </>
          )}
          {videoViewerSession.query && (
            <span
              className="inline-flex items-center h-6 px-2.5 rounded-full border border-accent bg-accent-soft text-accent text-xs font-medium truncate max-w-[260px]"
              title={videoViewerSession.query}
            >
              “{videoViewerSession.query}”
            </span>
          )}
        </div>

        <div className="window-interactive justify-self-end flex items-center gap-2">
          <button
            type="button"
            onClick={() => setDrawer((d) => (d === 'people' ? 'none' : 'people'))}
            aria-label="People in video"
            aria-pressed={drawer === 'people'}
            title="People"
            className={`pressable cursor-pointer w-8 h-8 rounded-lg grid place-items-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
              drawer === 'people'
                ? 'bg-accent text-on-accent'
                : 'bg-viewer-control hover:bg-viewer-control-hover text-text'
            }`}
          >
            <Users size={16} />
          </button>
          <button
            type="button"
            onClick={() => setDrawer((d) => (d === 'details' ? 'none' : 'details'))}
            aria-label="Video details"
            aria-pressed={drawer === 'details'}
            title="Details"
            className={`pressable cursor-pointer w-8 h-8 rounded-lg grid place-items-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
              drawer === 'details'
                ? 'bg-accent text-on-accent'
                : 'bg-viewer-control hover:bg-viewer-control-hover text-text'
            }`}
          >
            <Info size={16} />
          </button>
          <button
            type="button"
            onClick={() => void toggleFullscreen()}
            aria-pressed={isFullscreen}
            aria-label={isFullscreen ? 'Exit fullscreen' : 'Enter fullscreen'}
            title={isFullscreen ? 'Exit fullscreen' : 'Fullscreen'}
            className={`pressable cursor-pointer w-8 h-8 rounded-lg grid place-items-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
              isFullscreen
                ? 'bg-accent text-on-accent'
                : 'bg-viewer-control hover:bg-viewer-control-hover text-text'
            }`}
          >
            {isFullscreen ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
          </button>
          <WindowControls variant="viewer" />
        </div>
      </header>

      {/* Main body: Stage + optional side drawer */}
      <div className="flex-1 min-h-0 flex relative overflow-hidden">
        <div className="flex-1 min-w-0 flex flex-col min-h-0">
          {/* Video Stage */}
          <div
            onPointerDown={(e) => {
              backdropPointerDownRef.current = e.target === e.currentTarget;
            }}
            onClick={(e) => {
              if (backdropPointerDownRef.current && e.target === e.currentTarget) {
                closeViewer();
              }
              backdropPointerDownRef.current = false;
            }}
            className="flex-1 min-h-0 flex items-center justify-center p-4 relative"
          >
            <div className="relative w-full max-w-[820px] aspect-video max-h-full bg-black rounded-[10px] overflow-hidden border border-border flex items-center justify-center">
              <video
                ref={videoRef}
                key={`${videoViewerSession.videoId}-${useProxy ? 'proxy' : 'orig'}`}
                src={getVideoStreamUrl(videoViewerSession.videoId, useProxy)}
                preload="metadata"
                playsInline
                onClick={togglePlay}
                onLoadedMetadata={() => {
                  const el = videoRef.current;
                  if (!el) return;
                  if (!useProxy && el.videoWidth === 0 && el.videoHeight === 0) {
                    void triggerProxyFallback(videoViewerSession.videoId);
                    return;
                  }
                  if (Number.isFinite(el.duration) && el.duration > 0) {
                    setDuration(el.duration);
                  }
                  if (pendingSeekRef.current !== null) {
                    el.currentTime = pendingSeekRef.current;
                    setCurrentTime(pendingSeekRef.current);
                    pendingSeekRef.current = null;
                  }
                  el.playbackRate = speed;
                }}
                onPlay={() => setPlaying(true)}
                onPause={() => {
                  if (!isScrubbingRef.current) {
                    setPlaying(false);
                  }
                }}
                onEnded={() => setPlaying(false)}
                onTimeUpdate={() => {
                  if (!isScrubbingRef.current && videoRef.current) {
                    setCurrentTime(videoRef.current.currentTime);
                  }
                }}
                onError={() => {
                  if (!useProxy) {
                    void triggerProxyFallback(videoViewerSession.videoId);
                  } else {
                    setProxyState('failed');
                    setProxyError('Browser could not decode this video stream');
                  }
                }}
                className="w-full h-full object-contain block cursor-pointer"
              />

              {/* Live HUD */}
              <div className="absolute left-3 bottom-3 bg-black/75 backdrop-blur-md text-white text-xs px-2.5 py-1.5 rounded-lg flex items-center gap-2 pointer-events-none">
                <strong className="tabular-nums">{formatSeconds(currentTime)}</strong>
                <span>
                  {onScreenPeople.length > 0
                    ? `On screen: ${onScreenPeople.join(', ')}`
                    : 'No faces in frame'}
                </span>
              </div>

              {proxyState === 'converting' && (
                <div className="absolute inset-0 bg-black/75 flex flex-col items-center justify-center gap-2 text-white text-sm">
                  <Loader2 size={24} className="animate-spin text-accent" />
                  <span>Converting video for smooth playback (720p H.264)…</span>
                </div>
              )}

              {proxyState === 'failed' && (
                <div className="absolute inset-0 bg-black/80 flex flex-col items-center justify-center gap-2 text-white text-sm p-4 text-center">
                  <span>{proxyError || 'Playback failed'}</span>
                </div>
              )}
            </div>
          </div>

          {/* Playback Controls Bar */}
          <div className="flex items-center gap-2 px-5 py-2 border-t border-border bg-viewer-header shrink-0">
            <button
              type="button"
              onClick={togglePlay}
              className="pressable h-7 px-2.5 rounded-md border border-border bg-viewer-control hover:bg-viewer-control-hover text-text text-xs font-medium cursor-pointer"
            >
              {playing ? 'Pause' : 'Play'}
            </button>
            <button
              type="button"
              onClick={() => seekTo(currentTime - 5)}
              className="pressable h-7 px-2.5 rounded-md border border-border bg-viewer-control hover:bg-viewer-control-hover text-text text-xs font-medium cursor-pointer"
            >
              -5s
            </button>
            <button
              type="button"
              onClick={() => seekTo(currentTime + 5)}
              className="pressable h-7 px-2.5 rounded-md border border-border bg-viewer-control hover:bg-viewer-control-hover text-text text-xs font-medium cursor-pointer"
            >
              +5s
            </button>
            <span className="text-xs text-text-dim tabular-nums mx-1">
              {formatSeconds(currentTime)} / {formatSeconds(totalDur)}
            </span>
            <button
              type="button"
              onClick={() => setSpeed((s) => (s === 1 ? 1.5 : s === 1.5 ? 2 : 1))}
              className="pressable h-7 px-2.5 rounded-md border border-border bg-viewer-control hover:bg-viewer-control-hover text-text text-xs font-medium tabular-nums cursor-pointer"
            >
              {speed}x
            </button>

            <div className="ml-auto flex items-center gap-1.5">
              {searchHits.length > 0 && (
                <>
                  <button
                    type="button"
                    onClick={jumpPrevHit}
                    title="Previous hit ([)"
                    className="pressable h-7 px-2.5 rounded-md border border-border bg-viewer-control hover:bg-viewer-control-hover text-text text-xs font-medium cursor-pointer"
                  >
                    [ Prev hit
                  </button>
                  <button
                    type="button"
                    onClick={jumpNextHit}
                    title="Next hit (])"
                    className="pressable h-7 px-2.5 rounded-md border border-border bg-viewer-control hover:bg-viewer-control-hover text-text text-xs font-medium cursor-pointer"
                  >
                    Next hit ]
                  </button>
                </>
              )}
              {focusedPersonId !== null && (
                <button
                  type="button"
                  onClick={jumpNextPersonAppearance}
                  title="Next appearance (N)"
                  className="pressable h-7 px-2.5 rounded-md border border-accent bg-accent-soft text-accent text-xs font-medium cursor-pointer"
                >
                  Next appearance (N)
                </button>
              )}
            </div>
          </div>

          {/* Person-Head Appearance Timeline */}
          <VideoTimeline
            duration={totalDur}
            currentTime={currentTime}
            cuts={timeline?.cuts ?? []}
            people={people}
            keyframes={timeline?.keyframes ?? []}
            searchHits={searchHits}
            focusedPersonId={focusedPersonId}
            onSeek={seekTo}
            onScrubStart={handleScrubStart}
            onScrubEnd={handleScrubEnd}
            onToggleFocusPerson={(fid) =>
              setFocusedPersonId((prev) => (prev === fid ? null : fid))
            }
          />
        </div>

        {/* Right Drawer: People / Details */}
        {drawer !== 'none' && (
          <aside
            aria-label="Video inspector"
            className="w-72 bg-viewer-panel border-l border-border p-4 overflow-y-auto shrink-0"
          >
            {drawer === 'people' ? (
              <div className="flex flex-col gap-2.5">
                <div className="text-xs font-semibold text-text-mute">
                  People in video ({people.length})
                </div>
                {people.length === 0 ? (
                  <p className="text-xs text-text-dim">No faces detected in this video.</p>
                ) : (
                  people.map((p) => {
                    const active = focusedPersonId === p.face_id;
                    return (
                      <div key={p.face_id} className="flex flex-col gap-1">
                        <button
                          type="button"
                          onClick={() =>
                            setFocusedPersonId((prev) => (prev === p.face_id ? null : p.face_id))
                          }
                          className={`flex items-center gap-2 w-full px-2 py-1.5 rounded-lg border text-xs font-medium text-left cursor-pointer ${
                            active
                              ? 'border-accent bg-accent-soft text-accent'
                              : 'border-border bg-surface text-text hover:bg-surface-hi'
                          }`}
                        >
                          <img
                            src={getFaceThumbnailUrl(p.face_id)}
                            alt=""
                            className="w-6 h-6 rounded-full object-cover shrink-0 bg-surface-hi"
                          />
                          <span className="flex-1 truncate">{p.name}</span>
                          <span className="tabular-nums text-text-mute">{Math.round(p.total_sec)}s</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            closeViewer();
                            setSearchQuery('');
                            setSelectedPerson({ id: p.face_id, name: p.name });
                            setViewMode('people');
                          }}
                          className="text-[11px] text-text-mute hover:text-accent text-left px-2 cursor-pointer"
                        >
                          Open {p.name}’s profile →
                        </button>
                      </div>
                    );
                  })
                )}
              </div>
            ) : (
              <div className="flex flex-col gap-2.5 text-xs">
                <div className="font-semibold text-text-mute">Video details</div>
                <div>
                  <strong className="text-text">File:</strong>{' '}
                  <span className="text-text-dim break-all">{filename}</span>
                </div>
                <div>
                  <strong className="text-text">Duration:</strong>{' '}
                  <span className="text-text-dim tabular-nums">{formatSeconds(totalDur)}</span>
                </div>
                {videoInfo && (
                  <>
                    <div>
                      <strong className="text-text">Resolution:</strong>{' '}
                      <span className="text-text-dim tabular-nums">
                        {videoInfo.width}×{videoInfo.height}
                      </span>
                    </div>
                    <div>
                      <strong className="text-text">Codec:</strong>{' '}
                      <span className="text-text-dim">{videoInfo.codec || 'unknown'}</span>
                    </div>
                    <div>
                      <strong className="text-text">Playback:</strong>{' '}
                      <span className="text-text-dim">{useProxy ? '720p H.264 Proxy' : 'Original'}</span>
                    </div>
                    {!useProxy && (
                      <button
                        type="button"
                        onClick={() => void triggerProxyFallback(videoViewerSession.videoId)}
                        disabled={proxyState === 'converting'}
                        className="mt-2 pressable px-3 py-1.5 rounded-lg border border-border bg-surface text-text hover:bg-surface-hi text-xs font-medium disabled:opacity-50 cursor-pointer"
                      >
                        {proxyState === 'converting' ? 'Generating H.264 Proxy…' : 'Generate 720p H.264 Proxy'}
                      </button>
                    )}
                  </>
                )}
              </div>
            )}
          </aside>
        )}
      </div>
    </div>
  );
};
