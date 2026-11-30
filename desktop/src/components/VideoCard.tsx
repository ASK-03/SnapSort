import { useState } from 'react';
import { Film, Play } from 'lucide-react';
import { getFaceThumbnailUrl, getVideoCoverUrl, type VideoItem } from '../api';
import { formatSeconds } from '../lib/format';

export const VideoCard = ({
  video,
  isBestMatch = false,
  onOpen,
}: {
  video: VideoItem;
  isBestMatch?: boolean;
  onOpen: (videoId: number, startSec: number) => void;
}) => {
  const [imgFailed, setImgFailed] = useState(false);

  const moments = (video.moments ?? []).slice(0, 5);
  const intervals = moments.length === 0 ? (video.intervals ?? []).slice(0, 5) : [];
  const firstStart =
    moments.length > 0
      ? moments[0].best_timestamp ?? moments[0].start_sec
      : intervals.length > 0
        ? Math.max(0, intervals[0].start_sec - 1)
        : 0;
  const people = (video.people ?? []).slice(0, 4);

  return (
    <article className="bg-surface border border-border rounded-[10px] overflow-hidden flex flex-col text-left transition-colors duration-150 hover:border-accent">
      <button
        type="button"
        onClick={() => onOpen(video.id, firstStart)}
        aria-label={`Play ${video.filename}`}
        className="relative aspect-video bg-[#0b0c0f] overflow-hidden cursor-pointer w-full block group focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-accent"
      >
        {!imgFailed ? (
          <img
            src={getVideoCoverUrl(video.id)}
            alt={video.filename}
            loading="lazy"
            decoding="async"
            onError={() => setImgFailed(true)}
            className="w-full h-full object-cover block transition-transform duration-200 group-hover:scale-[1.03]"
          />
        ) : (
          <div className="w-full h-full flex items-center justify-center text-text-mute">
            <Film size={28} strokeWidth={1.5} />
          </div>
        )}
        {isBestMatch && (
          <span className="absolute left-2 top-2 bg-success text-white text-xs font-semibold px-2 py-0.5 rounded-full">
            Best match
          </span>
        )}
        <span className="absolute right-2 bottom-2 bg-black/80 text-white text-xs font-semibold px-1.5 py-0.5 rounded tabular-nums">
          {formatSeconds(video.duration)}
        </span>
      </button>

      <div className="p-3 flex flex-col gap-2">
        <div className="text-[13px] font-semibold text-text truncate" title={video.filename}>
          {video.filename}
        </div>

        <div className="flex items-center justify-between gap-2 text-xs text-text-mute">
          <span className="tabular-nums truncate">
            {video.width > 0 && video.height > 0 ? `${video.width}×${video.height}` : 'Video'}
            {video.codec ? ` · ${video.codec.toUpperCase()}` : ''}
          </span>
          {people.length > 0 && (
            <div className="flex items-center shrink-0">
              {people.map((p) => (
                <img
                  key={p.face_id}
                  src={getFaceThumbnailUrl(p.face_id)}
                  alt={p.name}
                  title={`${p.name} (${Math.round(p.total_sec)}s)`}
                  className="w-[22px] h-[22px] rounded-full object-cover border-2 border-surface -ml-1.5 first:ml-0 bg-surface-hi"
                />
              ))}
            </div>
          )}
        </div>

        {moments.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            {moments.map((m, idx) => {
              const t = m.best_timestamp ?? m.start_sec;
              const isBestChip = idx === 0 && isBestMatch;
              return (
                <button
                  key={`${video.id}-m-${idx}`}
                  type="button"
                  onClick={() => onOpen(video.id, t)}
                  className={`pressable inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-xs font-medium border tabular-nums cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent ${
                    isBestChip
                      ? 'border-amber-500/55 bg-amber-500/10 text-amber-500'
                      : 'border-border bg-surface-hi text-text hover:border-accent hover:text-accent'
                  }`}
                >
                  <Play size={10} fill="currentColor" aria-hidden="true" />
                  <span>{formatSeconds(t)}</span>
                </button>
              );
            })}
          </div>
        )}

        {intervals.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            {intervals.map((intv, idx) => {
              const seekSec = Math.max(0, intv.start_sec - 1);
              return (
                <button
                  key={`${video.id}-i-${idx}`}
                  type="button"
                  onClick={() => onOpen(video.id, seekSec)}
                  className="pressable inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-xs font-medium border border-border bg-surface-hi text-text hover:border-accent hover:text-accent tabular-nums cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                >
                  <Play size={10} fill="currentColor" aria-hidden="true" />
                  <span>{formatSeconds(intv.start_sec)}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </article>
  );
};
