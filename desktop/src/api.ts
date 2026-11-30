import axios from 'axios';

let BASE_URL = 'http://127.0.0.1:8000';
export const api = axios.create({
  baseURL: `${BASE_URL}/api`,
});

export const initApi = async () => {
  if (window.electronAPI) {
    if (window.electronAPI.getBackendConfig) {
      const { port, token } = await window.electronAPI.getBackendConfig();
      BASE_URL = `http://127.0.0.1:${port}`;
      api.defaults.baseURL = `${BASE_URL}/api`;
      if (token) {
        api.defaults.headers.common['Authorization'] = `Bearer ${token}`;
      }
    } else {
      const port = await window.electronAPI.getBackendPort();
      BASE_URL = `http://127.0.0.1:${port}`;
      api.defaults.baseURL = `${BASE_URL}/api`;
    }
  }
};

export const scanFolder = async (folderPath: string) => {
  const { data } = await api.post('/scan', { folder_path: folderPath });
  return data;
};

export const getProgress = async () => {
  const { data } = await api.get('/progress');
  return data;
};

export const getImages = async (offset = 0, limit = 50) => {
  const { data } = await api.get('/images', { params: { offset, limit } });
  return data.images;
};

export const getSearch = async (query: string, signal: AbortSignal) => {
  const { data } = await api.get<{ path: string; score: number }[]>('/search', { params: { q: query }, signal });
  return data;
};

export const getStats = async () => {
  const { data } = await api.get('/stats');
  return data;
};

export const getImagesForFace = async (faceId: number) => {
  const { data } = await api.get(`/faces/${faceId}/images`);
  return data.images || [];
};

export type FilterPreset = 'original' | 'vivid' | 'warm' | 'cool' | 'mono' | 'noir';

export interface SaveEditPayload {
  source_path: string;
  mode: 'copy' | 'replace';
  crop?: { x: number; y: number; w: number; h: number } | null;
  rotate_deg: number;
  flip_h: boolean;
  flip_v: boolean;
  straighten_deg: number;
  filter_preset: FilterPreset;
  adjustments: {
    light: number;
    contrast: number;
    saturation: number;
    warmth: number;
  };
}

export const saveEditedImage = async (payload: SaveEditPayload) => {
  const { data } = await api.post<{ status: string; saved_path: string; mode: 'copy' | 'replace' }>(
    '/images/save-copy',
    payload,
  );
  return data;
};

export interface ImageMetadata {
  filename: string;
  path: string;
  format: string;
  width: number;
  height: number;
  megapixels: number;
  file_size_bytes: number;
  modified_at: string;
  date_taken: string | null;
  camera: string | null;
  lens: string | null;
  focal_length: string | null;
  aperture: string | null;
  shutter_speed: string | null;
  iso: number | null;
  latitude: number | null;
  longitude: number | null;
  location_label: string | null;
}

export const getImageMetadata = async (path: string) => {
  const { data } = await api.get<ImageMetadata>('/images/metadata', { params: { path } });
  return data;
};

export const getImageUrl = (path: string) => `${BASE_URL}/media/image?path=${encodeURIComponent(path)}`;
export const getPreviewUrl = (path: string) => `${BASE_URL}/media/preview?path=${encodeURIComponent(path)}`;
export const getFaceThumbnailUrl = (faceId: number) => `${BASE_URL}/media/thumbnail/${faceId}`;

export interface VideoMoment {
  start_sec: number;
  end_sec: number;
  best_timestamp: number;
  score: number;
  kf_id?: number | null;
  thumb_path?: string | null;
}

export interface VideoPersonInterval {
  start_sec: number;
  end_sec: number;
}

export interface VideoPerson {
  face_id: number;
  name: string;
  thumb_path?: string | null;
  total_sec: number;
  first_seen?: number;
  segment_count?: number;
  intervals: VideoPersonInterval[];
}

export interface VideoItem {
  id: number;
  path: string;
  filename: string;
  duration: number;
  width: number;
  height: number;
  fps?: number;
  codec?: string | null;
  status?: string;
  thumb_path?: string | null;
  proxy_path?: string | null;
  score?: number;
  total_sec?: number;
  moments?: VideoMoment[];
  people?: VideoPerson[];
  intervals?: VideoPersonInterval[];
}

export interface VideoSearchResponse {
  videos: VideoItem[];
  total_matches: number;
  mode: string;
  query: string;
  scene_query?: string;
  person_names?: string[];
}

export interface VideoKeyframe {
  id: number;
  video_id: number;
  t: number;
  span_start: number;
  span_end: number;
  thumb_path?: string | null;
}

export interface VideoSearchHit {
  start_sec: number;
  end_sec: number;
  best_timestamp: number;
  score: number;
  label: string;
  thumb_path?: string | null;
}

export interface VideoTimelineResponse {
  video: VideoItem;
  duration: number;
  cuts: number[];
  people: VideoPerson[];
  keyframes: VideoKeyframe[];
  search_hits: VideoSearchHit[];
}

export interface VideoIndexingProgress {
  is_indexing: boolean;
  queued_videos: number;
  completed_videos: number;
  failed_videos: number;
  total_videos: number;
  current_video_id: number | null;
  current_video_path: string | null;
  current_stage: string;
  current_progress: number;
}

export interface VideoSettings {
  tiny_faces_mode: boolean;
  owner_face_id: number | null;
}

export interface VideoProxyStatus {
  video_id: number;
  status: 'none' | 'queued' | 'transcoding' | 'ready' | 'paused' | 'failed' | 'not_found';
  proxy_path: string | null;
  error?: string | null;
}

export const getVideos = async (offset = 0, limit = 100) => {
  const { data } = await api.get<{ videos: VideoItem[]; total: number }>('/videos', {
    params: { offset, limit },
  });
  return data;
};

export const searchVideos = async (
  query: string,
  signal?: AbortSignal,
  personId?: number | null,
) => {
  const { data } = await api.get<VideoSearchResponse>('/videos/search', {
    params: { q: query, ...(personId != null ? { person_id: personId } : {}) },
    signal,
  });
  return data;
};

export const getVideoTimeline = async (
  videoId: number,
  query?: string | null,
  signal?: AbortSignal,
) => {
  const { data } = await api.get<VideoTimelineResponse>(`/videos/${videoId}/timeline`, {
    params: query ? { q: query } : undefined,
    signal,
  });
  return data;
};

export const getVideosForFace = async (faceId: number, offset = 0, limit = 100) => {
  const { data } = await api.get<{ face_id: number; videos: VideoItem[] }>(`/faces/${faceId}/videos`, {
    params: { offset, limit },
  });
  return data.videos || [];
};

export const getVideoSettings = async () => {
  const { data } = await api.get<VideoSettings>('/settings/video');
  return data;
};

export const updateVideoSettings = async (payload: {
  tiny_faces_mode?: boolean;
  owner_face_id?: number | null;
  clear_owner?: boolean;
}) => {
  const { data } = await api.put<VideoSettings>('/settings/video', payload);
  return data;
};

export const requestVideoProxy = async (videoId: number) => {
  const { data } = await api.post<VideoProxyStatus>(`/videos/${videoId}/proxy`);
  return data;
};

export const getVideoProxyStatus = async (videoId: number) => {
  const { data } = await api.get<VideoProxyStatus>(`/videos/${videoId}/proxy`);
  return data;
};

export const getVideoStreamUrl = (videoId: number, proxy = false) =>
  `${BASE_URL}/media/video/${videoId}${proxy ? '?proxy=1' : ''}`;
export const getVideoCoverUrl = (videoId: number) => `${BASE_URL}/media/video-cover/${videoId}`;
export const getVideoKeyframeThumbUrl = (kfId: number) => `${BASE_URL}/media/video-thumb/${kfId}`;
