import { useEffect, useMemo } from 'react';
import { Film, Folder, FolderPlus, X } from 'lucide-react';
import { getVideos, scanFolder } from '../api';
import { useAppStore } from '../store';
import { VideoCard } from './VideoCard';

const dirname = (path: string) => {
  const parts = path.split(/[\\/]/);
  parts.pop();
  return parts.join('/') || '/';
};

const basename = (path: string) => {
  const parts = path.split(/[\\/]/);
  return parts[parts.length - 1] || path;
};

export const VideoGrid = () => {
  const {
    videos,
    setVideos,
    stats,
    videoProgress,
    setVideoProgress,
    folderFilter,
    setFolderFilter,
    setVideoViewerSession,
    setIsScanning,
    setScanningFolder,
  } = useAppStore();

  useEffect(() => {
    let active = true;
    getVideos(0, 200)
      .then((res) => {
        if (active && Array.isArray(res.videos)) {
          setVideos(res.videos);
        }
      })
      .catch(console.error);
    return () => {
      active = false;
    };
  }, [stats.videos, videoProgress.completed_videos, setVideos]);

  const displayVideos = useMemo(
    () => (folderFilter ? videos.filter((v) => dirname(v.path) === folderFilter) : videos),
    [videos, folderFilter]
  );

  const handleOpenVideo = (videoId: number, startSec: number) => {
    setVideoViewerSession({
      videoId,
      startTime: startSec,
      query: null,
      playlist: displayVideos.map((v) => ({ videoId: v.id, filename: v.filename })),
    });
  };

  const handleAddFolder = async () => {
    const folderPath = await window.electronAPI?.openDirectory();
    if (folderPath) {
      setScanningFolder(basename(folderPath));
      setIsScanning(true);
      const res = await scanFolder(folderPath);
      if (res && (res.new_videos ?? 0) > 0) {
        setVideoProgress({
          ...videoProgress,
          is_indexing: true,
          total_videos: Math.max(videoProgress.total_videos, res.new_videos),
        });
      }
    }
  };

  return (
    <div className="flex-1 flex flex-col bg-bg h-full overflow-hidden">
      <header className="flex shrink-0 items-baseline justify-between gap-4 px-6 pt-5 pb-3.5">
        <div className="flex flex-wrap items-baseline gap-3 min-w-0">
          <h1 className="text-3xl leading-tight font-semibold tracking-[-0.025em] text-text truncate">
            {folderFilter ? basename(folderFilter) : 'Videos'}
          </h1>
          <span className="text-sm text-text-mute tabular-nums">
            · {displayVideos.length.toLocaleString()} {displayVideos.length === 1 ? 'video' : 'videos'}
          </span>
          {folderFilter && (
            <button
              type="button"
              onClick={() => setFolderFilter(null)}
              aria-label="Clear folder filter"
              className="pressable inline-flex items-center gap-1.5 bg-surface border border-border text-text-dim hover:bg-surface-hi hover:text-text px-2.5 py-1 rounded-full text-xs font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              <Folder size={12} aria-hidden="true" />
              <span>All videos</span>
              <X size={12} aria-hidden="true" />
            </button>
          )}
        </div>
      </header>

      <div className="flex-1 min-h-0 overflow-y-auto px-6 pb-4">
        {displayVideos.length > 0 ? (
          <div className="grid grid-cols-[repeat(auto-fill,minmax(260px,1fr))] gap-3.5 pb-6">
            {displayVideos.map((v) => (
              <VideoCard key={v.id} video={v} onOpen={handleOpenVideo} />
            ))}
          </div>
        ) : (
          <div className="h-full flex flex-col items-center justify-center gap-3 text-center">
            <div className="w-12 h-12 rounded-xl bg-surface border border-border grid place-items-center text-text-dim">
              <Film size={20} strokeWidth={1.75} aria-hidden="true" />
            </div>
            <h2 className="text-base font-semibold text-text">No indexed videos yet</h2>
            <p className="text-[13px] text-text-dim max-w-[36ch]">
              Scan a folder containing MP4, MOV, MKV, or WebM clips to search people and moments locally.
            </p>
            <button
              type="button"
              onClick={handleAddFolder}
              className="pressable inline-flex items-center gap-2 rounded-lg bg-accent text-on-accent px-4 py-2 text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              <FolderPlus size={16} aria-hidden="true" />
              <span>Add Folder</span>
            </button>
          </div>
        )}
      </div>
    </div>
  );
};
