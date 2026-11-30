import { useCallback, useEffect, useState } from 'react';
import { useAppStore } from './store';
import { getImages, getProgress, getStats, getVideos, initApi } from './api';

import { Sidebar } from './components/Sidebar';
import { TopBar } from './components/TopBar';
import { Gallery } from './components/Gallery';
import { VideoGrid } from './components/VideoGrid';
import { Faces } from './components/Faces';
import { PersonView } from './components/PersonView';
import { Lightbox } from './components/Lightbox';
import { VideoViewer } from './components/VideoViewer';
import { ContextMenu } from './components/ContextMenu';
import { Settings } from './components/Settings';
import { About } from './components/About';
import { McpViewer } from './components/McpViewer';
import { StartupSplash } from './components/StartupSplash';

function App() {
  const {
    isScanning,
    setIsScanning,
    setScanningFolder,
    setProgress,
    videoProgress,
    setVideoProgress,
    setImages,
    setVideos,
    searchQuery,
    setStats,
    viewMode,
    theme,
    selectedPerson,
    setMcpViewerSession,
    setVideoViewerSession,
  } = useAppStore();
  const query = searchQuery.trim();
  const [isReady, setIsReady] = useState(false);
  const [splashDone, setSplashDone] = useState(false);

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark');
  }, [theme]);

  const loadImages = useCallback(async () => {
    try {
      const stats = await getStats();
      setStats(stats);

      const data = await getImages(0, 1000);
      const current = useAppStore.getState().images;
      if (data.length !== current.length || data.some((path: string, index: number) => path !== current[index])) {
        setImages(data);
      }

      const vidRes = await getVideos(0, 200);
      if (Array.isArray(vidRes.videos)) {
        setVideos(vidRes.videos);
      }
    } catch (e) {
      console.error(e);
    }
  }, [setImages, setStats, setVideos]);

  useEffect(() => {
    initApi().then(() => {
      setIsReady(true);
    });
  }, []);

  const isVideoIndexing = videoProgress.is_indexing;

  useEffect(() => {
    if (!isReady) return;

    let interval: ReturnType<typeof setInterval>;
    if (isScanning || isVideoIndexing) {
      interval = setInterval(async () => {
        try {
          const prog = await getProgress();
          setProgress({ total: prog.total_images, processed: prog.processed_images, pending: prog.pending_tasks });
          if (prog.video_indexing) {
            setVideoProgress(prog.video_indexing);
          }
          loadImages();
          if (!prog.is_scanning) {
            setIsScanning(false);
            setScanningFolder(null);
          }
        } catch (e) {
          console.error(e);
        }
      }, 1000);
    }
    return () => clearInterval(interval);
  }, [isScanning, isVideoIndexing, isReady, loadImages, setIsScanning, setScanningFolder, setProgress, setVideoProgress]);

  useEffect(() => {
    if (!isReady) return;
    // Initial load + attach to any headless scan already in progress
    loadImages();
    getProgress()
      .then((prog) => {
        if (prog.is_scanning) {
          setIsScanning(true);
          setProgress({ total: prog.total_images, processed: prog.processed_images, pending: prog.pending_tasks });
        }
        if (prog.video_indexing) {
          setVideoProgress(prog.video_indexing);
        }
      })
      .catch(console.error);

    const handleMcpViewerPayload = (req: NonNullable<Awaited<ReturnType<NonNullable<typeof window.electronAPI>['consumePendingMcpViewer']>>>) => {
      const videoItems = (req.items ?? []).filter(
        (it): it is typeof it & { video_id: number } => it.media_type === 'video' && it.video_id != null
      );
      if (videoItems.length > 0) {
        const first = videoItems[0];
        setVideoViewerSession({
          videoId: first.video_id,
          startTime: first.timestamp_sec ?? req.timestamp_sec ?? 0,
          query: req.query ?? null,
          playlist: videoItems.map((v) => ({
            videoId: v.video_id,
            filename: v.path.split(/[\\/]/).pop() || v.path,
            startTime: v.timestamp_sec ?? 0,
          })),
        });
        setSplashDone(true);
        return;
      }
      if (req?.paths?.length) {
        setMcpViewerSession({ paths: req.paths, query: req.query ?? null });
        setSplashDone(true);
      }
    };

    window.electronAPI?.consumePendingMcpViewer?.().then((req) => {
      if (req) handleMcpViewerPayload(req);
    }).catch(console.error);

    const unsubscribe = window.electronAPI?.onMcpOpenViewer?.((req) => {
      if (req) handleMcpViewerPayload(req);
    });
    return () => {
      unsubscribe?.();
    };
  }, [isReady, loadImages, setIsScanning, setProgress, setVideoProgress, setMcpViewerSession, setVideoViewerSession]);

  return (
    <div className="flex h-dvh flex-col bg-bg text-text overflow-hidden font-sans selection:bg-accent/30">
      <TopBar />
      {isReady ? (
        <div className="flex flex-1 min-h-0">
          <Sidebar />
          <main className="relative flex min-w-0 flex-1 overflow-hidden">
            <div className={`flex flex-1 min-w-0 ${query ? 'invisible' : ''}`} inert={Boolean(query)}>
              {viewMode === 'photos' && <Gallery />}
              {viewMode === 'videos' && <VideoGrid />}
              {viewMode === 'people' && selectedPerson && <PersonView />}
              {(viewMode === 'faces' || (viewMode === 'people' && !selectedPerson)) && <Faces />}
              {viewMode === 'settings' && <Settings />}
              {viewMode === 'about' && <About />}
            </div>
            {query && <div className="absolute inset-0 flex"><Gallery query={query} /></div>}
          </main>
        </div>
      ) : (
        <div className="flex-1 bg-bg" />
      )}

      {isReady && (
        <>
          <Lightbox />
          <VideoViewer />
          <ContextMenu />
          <McpViewer />
        </>
      )}

      {!splashDone && (
        <StartupSplash backendReady={isReady} onFinished={() => setSplashDone(true)} />
      )}
    </div>
  );
}

export default App;
