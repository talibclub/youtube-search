import React, { useState, useEffect, useRef } from "react";
import useLocalStorage from "./hooks/useLocalStorage";
import { ChatInterface } from "./components/ChatInterface";

interface Video {
  id: string;
  title: string;
  published_at: string;
  thumbnail: string;
  description?: string;
}

interface Playlist {
  id: string;
  title: string;
  channel_handle?: string;
  channel_name?: string;
  video_count: number;
  video_ids: string[];
}

interface Match {
  text: string;
  start: number;
  end: number;
  timestamp: string;
  score: number;
  match_type: "exact" | "partial" | "fuzzy" | "estimated" | "semantic" | "fts";
  speaker?: string;
}

interface SearchResult {
  video_id: string;
  title?: string;
  thumbnail?: string;
  published_at?: string | null;
  channel_handle?: string;
  channel_name?: string;
  title_matched?: boolean;
  result_type?: "title" | "transcript" | "both";
  ai_reason?: string | null;
  match_count?: number;
  max_score?: number;
  matches: Match[];
}

interface Toast {
  id: string;
  message: string;
  type: "success" | "error";
}

interface Bookmark {
  video_id: string;
  video_title: string;
  text: string;
  start: number;
  timestamp: string;
  bookmarked_at: number;
}

interface StatsData {
  transcribed_count: number;
  total_videos?: number;
  transcribed_ids: string[];
  book_draft_count?: number;
  book_draft_ids?: string[];
  embedded_count?: number;
  embedded_ids?: string[];
  repaired_count?: number;
  repaired_ids?: string[];
  retranscribe_total?: number;
  retranscribe_done?: number;
  retranscribe_done_ids?: string[];
  retranscribe_pending_ids?: string[];
  total_segments?: number;
  db_mode?: string;
}

interface TranscriptionStatus {
  status: "running" | "idle";
  current_index: number;
  total_to_process: number;
  current_video_id: string;
  current_video_title: string;
  progress_state: string;
  detail_percent?: number;
  eta_seconds?: number;
  success_count: number;
  fail_count: number;
  last_updated: number;
}

const ADMIN_SECRET = import.meta.env.VITE_ADMIN_SECRET || "";

const API_BASE =
  import.meta.env.VITE_API_URL ||
  (typeof window !== "undefined" &&
  (window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1")
    ? "http://localhost:5000"
    : "");

const QUICK_TOPICS = ["ซุนนะฮ์", "ดุอาอ์", "การอาบน้ำละหมาด", "ความศรัทธา", "วันกิยามะฮ์"];

const LIFE_TOPICS: { label: string; query: string; mode: "smart" | "ai" }[] = [
  { label: "ใจไม่สงบ / บททดสอบ", query: "บททดสอบ ใจไม่สงบ ความเครียด", mode: "ai" },
  { label: "การเงิน / ดอกเบี้ย", query: "ดอกเบี้ย", mode: "smart" },
  { label: "ครอบครัว / แต่งงาน", query: "แต่งงาน ครอบครัว", mode: "smart" },
  { label: "ละหมาด / มือใหม่", query: "การละหมาด", mode: "smart" },
  { label: "สงสัยเรื่องพระเจ้า", query: "พิสูจน์การมีอยู่ของพระเจ้า", mode: "ai" },
  { label: "แนะนำหนังสือ", query: "แนะนำหนังสือ", mode: "smart" },
];

const CHANNEL_OPTIONS = [
  { handle: "all", label: "ทุกช่อง" },
  { handle: "@AssabiqoonPublisher", label: "สำนักพิมพ์อัซซาบิกูน" },
  { handle: "@MuslimsFriendFoundation", label: "มูลนิธิเพื่อนมุสลิม" },
];

const SPEAKER_QUICK_FILTERS = [
  { key: "อามีน", label: "อ.อามีน ลอนา" },
  { key: "ชารีฟ", label: "อ.ชารีฟ วงศ์เสงี่ยม" },
  { key: "ยูนุส", label: "อ.ยูนุส แสงไพจิตร์" },
  { key: "วาริ", label: "อ.อับดุลวาริซ พงศ์เพ็ญชัย" },
  { key: "อารีฟีน", label: "อ.อารีฟีน อะบู มุญาฮิด" },
  { key: "อารัช", label: "อ.อารัช แซ่ลิ่ม" },
  { key: "อิลยาส", label: "อ.อิลยาส เลิศสุขศักดา" },
  { key: "รอมซี", label: "อ.รอมซี" },
];

const getErrorMessage = (error: any, fallback: string): string => {
  if (!error) return fallback;
  if (typeof error === "object") {
    return error.message || error.error || JSON.stringify(error);
  }
  return String(error);
};

export function App() {
  const [channelName, setChannelName] = useState<string>("all");
  const [videos, setVideos] = useLocalStorage<Video[]>("cached_videos", []);
  const [selectedVideoIds, setSelectedVideoIds] = useState<string[]>(() => {
    try {
      const cached = localStorage.getItem("cached_videos");
      if (cached) {
        const parsed = JSON.parse(cached);
        if (Array.isArray(parsed)) {
          return parsed.map((v: any) => v.id);
        }
      }
    } catch {
      // ignore
    }
    return [];
  });

  const [searchQuery, setSearchQuery] = useState<string>("");
  const [searchMode, setSearchMode] = useState<"exact" | "smart" | "ai">("exact");
  const [aiHint, setAiHint] = useState<string | null>(null);
  const [aiDetailsOpen, setAiDetailsOpen] = useState<boolean>(false);
  const [previewClip, setPreviewClip] = useState<{ videoId: string; start: number } | null>(null);
  const [expandedTerms, setExpandedTerms] = useState<string[]>([]);
  const [refineSuggestions, setRefineSuggestions] = useState<string[]>([]);
  const [relatedPlaylists, setRelatedPlaylists] = useState<
    { id: string; title: string; match_count: number; video_ids: string[] }[]
  >([]);
  const [suggestedMode, setSuggestedMode] = useState<"exact" | "smart" | "ai" | null>(null);
  const [suggestedReason, setSuggestedReason] = useState<string | null>(null);
  const [hasSearched, setHasSearched] = useState<boolean>(false);
  const [searchResults, setSearchResults] = useState<SearchResult[]>([]);
  const [resultFilter, setResultFilter] = useState<"all" | "title" | "transcript">("all");
  const [withinQuery, setWithinQuery] = useState<string>("");
  const [sortBy, setSortBy] = useState<"relevance" | "hits" | "newest" | "oldest">("relevance");
  const [yearFilter, setYearFilter] = useState<string>("all");
  const [totalSearchVideos, setTotalSearchVideos] = useState<number>(0);
  const [searchPage, setSearchPage] = useState<number>(1);
  const [hasMoreResults, setHasMoreResults] = useState<boolean>(false);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [loadingClipMatches, setLoadingClipMatches] = useState<Record<string, boolean>>({});
  const [searchHistory, setSearchHistory] = useLocalStorage<string[]>("search_history", []);

  const [loading, setLoading] = useState<boolean>(false);
  const [videosLoading, setVideosLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [toasts, setToasts] = useState<Toast[]>([]);

  // Filter panel
  const [isFilterExpanded, setIsFilterExpanded] = useState<boolean>(false);
  const [videoSearchText, setVideoSearchText] = useState<string>("");
  const [playlists, setPlaylists] = useState<Playlist[]>([]);
  const [selectedPlaylistId, setSelectedPlaylistId] = useState<string>("");
  const [selectedSpeaker, setSelectedSpeaker] = useState<string>("");

  // Full transcript & Book-draft modal
  const [activeTranscriptVideoId, setActiveTranscriptVideoId] = useState<string | null>(null);
  const [activeTranscriptTitle, setActiveTranscriptTitle] = useState<string>("");
  const [fullTranscript, setFullTranscript] = useState<
    { text: string; start: number; timestamp: string; speaker?: string }[]
  >([]);
  const [transcriptLoading, setTranscriptLoading] = useState<boolean>(false);
  const [highlightedStart, setHighlightedStart] = useState<number | null>(null);
  const [modalView, setModalView] = useState<"transcript" | "book">("transcript");
  const [bookDraft, setBookDraft] = useState<string>("");
  const [bookDraftStatus, setBookDraftStatus] = useState<string>("");
  const [bookDraftLoading, setBookDraftLoading] = useState<boolean>(false);
  const [bookDraftSaving, setBookDraftSaving] = useState<boolean>(false);
  const [bookDraftStyle, setBookDraftStyle] = useState<"book" | "clean_transcript">("book");
  const transcriptCacheRef = useRef<
    Record<string, { text: string; start: number; timestamp: string; speaker?: string }[]>
  >({});
  const bookDraftCacheRef = useRef<Record<string, { draft: string; status: string }>>({});

  // Bookmarks
  const [bookmarks, setBookmarks] = useLocalStorage<Bookmark[]>("starred_bookmarks", []);

  // Video AI summaries
  const [videoSummaries, setVideoSummaries] = useState<
    Record<string, { summary?: string; loading?: boolean; error?: string }>
  >({});

  // Tabs & Dashboard
  const [activeTab, setActiveTab] = useState<"search" | "chat" | "bookmarks" | "dashboard">("search");
  const [stats, setStats] = useState<StatsData | null>(null);
  const [statsLoading, setStatsLoading] = useState<boolean>(false);
  const [dashboardSearchText, setDashboardSearchText] = useState<string>("");
  const [transcriptionStatus, setTranscriptionStatus] = useState<TranscriptionStatus | null>(null);
  const [filterType, setFilterType] = useState<
    "all" | "transcribed" | "book_draft" | "embedded" | "repaired" | "retranscribe_done" | "pending"
  >("all");
  const [visibleVideoCount, setVisibleVideoCount] = useState<number>(150);
  const [syncProgress, setSyncProgress] = useState<{
    current: number;
    total: number;
    success: number;
    failed: number;
  } | null>(null);
  const syncAbortRef = useRef<boolean>(false);

  useEffect(() => {
    fetchVideos(channelName);
    fetchPlaylists(channelName);
  }, []);

  const fetchPlaylists = async (targetChannel: string) => {
    try {
      const res = await fetch(
        `${API_BASE}/api/channel-playlists?channel_name=${encodeURIComponent(targetChannel || "all")}`
      );
      if (res.ok) {
        const data = await res.json();
        setPlaylists(Array.isArray(data.playlists) ? data.playlists : []);
      }
    } catch {
      // ignore playlist fetch failure
    }
  };

  const handleSelectPlaylist = (playlistId: string) => {
    setSelectedPlaylistId(playlistId);
    setSelectedSpeaker("");
    if (!playlistId) {
      setSelectedVideoIds(videos.map((v) => v.id));
      return;
    }
    const pl = playlists.find((p) => p.id === playlistId);
    if (pl && pl.video_ids.length > 0) {
      setSelectedVideoIds(pl.video_ids);
      addToast(`กรองเฉพาะเพลย์ลิสต์ "${pl.title}" (${pl.video_ids.length} คลิป)`);
    }
  };

  const handleSelectSpeakerFilter = (speakerKey: string) => {
    setSelectedPlaylistId("");
    if (selectedSpeaker === speakerKey) {
      setSelectedSpeaker("");
      setSelectedVideoIds(videos.map((v) => v.id));
      return;
    }
    setSelectedSpeaker(speakerKey);
    const matchedIds = videos
      .filter((v) => `${v.title || ""} ${v.description || ""}`.toLowerCase().includes(speakerKey.toLowerCase()))
      .map((v) => v.id);
    if (matchedIds.length > 0) {
      setSelectedVideoIds(matchedIds);
      const spLabel = SPEAKER_QUICK_FILTERS.find((s) => s.key === speakerKey)?.label || speakerKey;
      addToast(`กรองเฉพาะคลิปของ ${spLabel} (${matchedIds.length} คลิป)`);
    } else {
      addToast(`ไม่พบคลิปของวิทยากรนี้ในช่องที่เลือก`, "error");
    }
  };

  useEffect(() => {
    if (activeTab === "dashboard") {
      fetchStats();
      fetchTranscriptionStatus();
      const statusInterval = setInterval(fetchTranscriptionStatus, 5000);
      const statsInterval = setInterval(fetchStats, 60000);
      return () => {
        clearInterval(statusInterval);
        clearInterval(statsInterval);
      };
    }
  }, [activeTab]);

  useEffect(() => {
    if (activeTranscriptVideoId) {
      document.body.style.overflow = "hidden";
      const handleEscape = (e: KeyboardEvent) => {
        if (e.key === "Escape") setActiveTranscriptVideoId(null);
      };
      document.addEventListener("keydown", handleEscape);
      return () => {
        document.body.style.overflow = "";
        document.removeEventListener("keydown", handleEscape);
      };
    }
  }, [activeTranscriptVideoId]);

  const addToast = (message: string, type: "success" | "error" = "success") => {
    const id = Math.random().toString(36).substring(2, 9);
    setToasts((prev) => [...prev, { id, message, type }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 3000);
  };

  const formatSeconds = (seconds: number): string => {
    const secs = Math.max(0, Math.floor(seconds));
    const h = Math.floor(secs / 3600);
    const m = Math.floor((secs % 3600) / 60);
    const s = secs % 60;
    if (h > 0) {
      return `${h.toString().padStart(2, "0")}:${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
    }
    return `${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
  };

  const formatETA = (seconds?: number): string => {
    if (!seconds || seconds <= 0) return "กำลังคำนวณเวลา...";
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    if (h === 0 && m === 0) return "คาดว่าจะเสร็จในไม่ถึง 1 นาที";
    if (h > 0) return `คาดว่าจะเสร็จในอีกประมาณ ${h} ชม. ${m} นาที`;
    return `คาดว่าจะเสร็จในอีกประมาณ ${m} นาที`;
  };

  const fetchStats = async (force = false) => {
    setStatsLoading(true);
    try {
      const url = force
        ? `${API_BASE}/api/transcription-stats?force=1`
        : `${API_BASE}/api/transcription-stats`;
      const response = await fetch(url);
      if (!response.ok) throw new Error("ไม่สามารถดึงข้อมูลสถิติได้");
      const data = await response.json();
      setStats(data);
    } catch (err: any) {
      addToast(err.message || "โหลดสถิติล้มเหลว", "error");
    } finally {
      setStatsLoading(false);
    }
  };

  const fetchTranscriptionStatus = async () => {
    try {
      const response = await fetch(`${API_BASE}/api/transcription-status`);
      if (response.ok) {
        const data = await response.json();
        setTranscriptionStatus(data);
      }
    } catch {
      // ignore polling error
    }
  };

  const fetchVideos = async (targetChannel: string) => {
    if (!targetChannel.trim()) return;
    const hasCache = videos.length > 0;
    if (!hasCache) setVideosLoading(true);
    setError(null);

    try {
      const response = await fetch(`${API_BASE}/api/channel-videos`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ channel_name: targetChannel.trim() }),
      });

      const contentType = response.headers.get("content-type");
      const data = contentType?.includes("application/json")
        ? await response.json()
        : { error: await response.text() };

      if (!response.ok) {
        throw new Error(getErrorMessage(data.error, "ไม่สามารถดึงข้อมูลวิดีโอได้"));
      }

      const fetchedVideos = data.videos || [];
      const isDifferent =
        fetchedVideos.length !== videos.length ||
        (fetchedVideos.length > 0 && videos.length > 0 && fetchedVideos[0].id !== videos[0].id);

      if (isDifferent || !hasCache) {
        setVideos(fetchedVideos);
        setSelectedVideoIds(fetchedVideos.map((v: Video) => v.id));
      }
    } catch (err: any) {
      if (!hasCache) {
        setError(err.message || "เกิดข้อผิดพลาดในการโหลดวิดีโอ");
      }
    } finally {
      setVideosLoading(false);
    }
  };

  const looksLikeMemoryQuery = (q: string) =>
    q.length >= 28 ||
    /(จำได้ว่า|จำชื่อไม่ได้|พูดเรื่อง|ที่บอกว่า|เคยพูด|คลิปไหน|อาจารย์.*พูด|ทำไม|อย่างไร|ยังไง|ผิดไหม|ได้ไหม|คืออะไร|ต้องทำไง|แบบไหน)/.test(
      q
    );

  const handleSearch = async (
    e?: React.FormEvent,
    customQuery?: string,
    customMode?: "exact" | "smart" | "ai",
    customChannel?: string,
    customVideoIds?: string[]
  ) => {
    if (e) e.preventDefault();
    const queryToUse = (customQuery !== undefined ? customQuery : searchQuery).trim();
    let modeToUse = customMode ?? searchMode;
    const channelToUse = (customChannel !== undefined ? customChannel : channelName).trim() || "all";

    if (!queryToUse) {
      addToast("กรุณากรอกคำที่ต้องการค้นหา", "error");
      return;
    }

    // Automatically switch to AI mode when user types a descriptive/vague memory sentence
    if (customMode === undefined && modeToUse === "exact" && looksLikeMemoryQuery(queryToUse)) {
      modeToUse = "ai";
      setSearchMode("ai");
    }

    setLoading(true);
    setHasSearched(true);
    setError(null);
    setAiHint(null);
    setExpandedTerms([]);
    setRefineSuggestions([]);
    setRelatedPlaylists([]);
    setSearchPage(1);
    setHasMoreResults(false);
    setTotalSearchVideos(0);

    const activeVideoIds = customVideoIds !== undefined ? customVideoIds : selectedVideoIds;
    const isSearchAll =
      customVideoIds === undefined &&
      (customChannel !== undefined ||
        videos.length === 0 ||
        activeVideoIds.length === 0 ||
        activeVideoIds.length === videos.length);

    try {
      const response = await fetch(`${API_BASE}/api/search`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_ids: isSearchAll ? [] : activeVideoIds,
          query: queryToUse,
          mode: modeToUse,
          channel_name: channelToUse,
          page: 1,
          page_size: 25,
        }),
      });

      const contentType = response.headers.get("content-type");
      const data = contentType?.includes("application/json")
        ? await response.json()
        : { error: await response.text() };

      if (!response.ok) {
        throw new Error(getErrorMessage(data.error, "เกิดข้อผิดพลาดในการค้นหา"));
      }

      const results = data.results || [];
      setSearchResults(results);
      setResultFilter("all");
      setWithinQuery("");
      setSortBy("relevance");
      setYearFilter("all");
      setTotalSearchVideos(typeof data.total_videos === "number" ? data.total_videos : results.length);
      setHasMoreResults(Boolean(data.has_more));
      setSearchPage(1);
      setAiHint(data.ai_hint || null);
      setExpandedTerms(Array.isArray(data.expanded_queries) ? data.expanded_queries : []);
      setRefineSuggestions(Array.isArray(data.refine_suggestions) ? data.refine_suggestions : []);
      setRelatedPlaylists(Array.isArray(data.related_playlists) ? data.related_playlists : []);
      setSuggestedMode(data.suggested_mode || null);
      setSuggestedReason(data.suggested_reason || null);

      const nextHistory = [queryToUse, ...searchHistory.filter((q) => q !== queryToUse)].slice(0, 6);
      setSearchHistory(nextHistory);
    } catch (err: any) {
      setError(err.message || "เกิดข้อผิดพลาดในการค้นหา");
      addToast("การค้นหาล้มเหลว", "error");
    } finally {
      setLoading(false);
    }
  };

  const handleLoadMoreResults = async () => {
    if (loadingMore || !hasMoreResults || !searchQuery.trim()) return;
    setLoadingMore(true);
    const nextPage = searchPage + 1;
    const isSearchAll =
      videos.length === 0 || selectedVideoIds.length === 0 || selectedVideoIds.length === videos.length;
    try {
      const response = await fetch(`${API_BASE}/api/search`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_ids: isSearchAll ? [] : selectedVideoIds,
          query: searchQuery.trim(),
          mode: searchMode,
          channel_name: channelName.trim(),
          page: nextPage,
          page_size: 25,
        }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "โหลดเพิ่มเติมไม่สำเร็จ");
      const more: SearchResult[] = data.results || [];
      setSearchResults((prev) => {
        const seen = new Set(prev.map((r) => r.video_id));
        return [...prev, ...more.filter((r) => !seen.has(r.video_id))];
      });
      setSearchPage(nextPage);
      setHasMoreResults(Boolean(data.has_more));
      if (typeof data.total_videos === "number") setTotalSearchVideos(data.total_videos);
    } catch (err: any) {
      addToast(err.message || "โหลดเพิ่มเติมไม่สำเร็จ", "error");
    } finally {
      setLoadingMore(false);
    }
  };

  const handleLoadAllClipMatches = async (videoId: string) => {
    if (loadingClipMatches[videoId] || !searchQuery.trim()) return;
    setLoadingClipMatches((prev) => ({ ...prev, [videoId]: true }));
    try {
      const response = await fetch(`${API_BASE}/api/video-matches`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_id: videoId,
          query: searchQuery.trim(),
          expanded_queries: expandedTerms,
        }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "โหลดจุดเวลาไม่สำเร็จ");
      if (Array.isArray(data.matches) && data.matches.length > 0) {
        setSearchResults((prev) =>
          prev.map((r) =>
            r.video_id === videoId
              ? { ...r, matches: data.matches, match_count: data.matches.length }
              : r
          )
        );
      }
    } catch (err: any) {
      addToast(err.message || "โหลดจุดเวลาไม่สำเร็จ", "error");
    } finally {
      setLoadingClipMatches((prev) => ({ ...prev, [videoId]: false }));
    }
  };

  const handleSummarizeVideo = async (videoId: string) => {
    if (videoSummaries[videoId]?.loading) return;
    setVideoSummaries((prev) => ({
      ...prev,
      [videoId]: { loading: true },
    }));

    try {
      const response = await fetch(`${API_BASE}/api/summarize-video`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ video_id: videoId }),
      });

      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "ไม่สามารถสรุปวิดีโอได้");

      setVideoSummaries((prev) => ({
        ...prev,
        [videoId]: { summary: data.summary, loading: false },
      }));
      addToast("สรุปเนื้อหาด้วย AI เรียบร้อยแล้ว");
    } catch (err: any) {
      setVideoSummaries((prev) => ({
        ...prev,
        [videoId]: { error: err.message, loading: false },
      }));
      addToast(err.message || "การสรุปล้มเหลว", "error");
    }
  };

  const handleCopyLink = (videoId: string, seconds: number) => {
    const url = `https://youtu.be/${videoId}?t=${Math.floor(seconds)}`;
    navigator.clipboard.writeText(url);
    addToast("คัดลอกลิงก์แล้ว");
  };

  const toggleBookmark = (
    video_id: string,
    video_title: string,
    text: string,
    start: number,
    timestamp: string
  ) => {
    const exists = bookmarks.some((b) => b.video_id === video_id && b.start === start);
    if (exists) {
      setBookmarks(bookmarks.filter((b) => !(b.video_id === video_id && b.start === start)));
      addToast("ลบออกจากรายการโปรดแล้ว");
    } else {
      setBookmarks([
        { video_id, video_title, text, start, timestamp, bookmarked_at: Date.now() },
        ...bookmarks,
      ]);
      addToast("บันทึกลงรายการโปรดแล้ว");
    }
  };

  const fetchFullTranscript = async (videoId: string, highlightStart?: number, titleOverride?: string) => {
    const matchedVid = videos.find((v) => v.id === videoId);
    setActiveTranscriptVideoId(videoId);
    setActiveTranscriptTitle(titleOverride || matchedVid?.title || `วิดีโอ ${videoId}`);
    setModalView("transcript");
    const cachedBook = bookDraftCacheRef.current[`${videoId}:book`];
    setBookDraft(cachedBook ? cachedBook.draft : "");
    setBookDraftStatus(cachedBook ? cachedBook.status : "");
    setHighlightedStart(highlightStart !== undefined ? highlightStart : null);

    const cachedTranscript = transcriptCacheRef.current[videoId];
    if (cachedTranscript && cachedTranscript.length > 0) {
      setFullTranscript(cachedTranscript);
      setTranscriptLoading(false);
      return;
    }

    setTranscriptLoading(true);
    setFullTranscript([]);

    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), 25000);

    try {
      const response = await fetch(`${API_BASE}/api/video-transcript`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ video_id: videoId, allow_live_fetch: false }),
        signal: controller.signal,
      });

      const contentType = response.headers.get("content-type");
      const data = contentType?.includes("application/json")
        ? await response.json()
        : { error: await response.text() };

      if (!response.ok) {
        throw new Error(getErrorMessage(data.error, "ไม่พบสคริปต์เต็มของคลิปนี้"));
      }

      const formatted = (data.transcript || []).map((t: any) => {
        const start = parseFloat(t.start) || 0;
        return {
          text: t.text,
          start,
          timestamp: formatSeconds(start),
          speaker: t.speaker,
        };
      });
      transcriptCacheRef.current[videoId] = formatted;
      setFullTranscript(formatted);
    } catch (err: any) {
      const message =
        err?.name === "AbortError"
          ? "โหลดสคริปต์นานเกินไป กรุณาลองใหม่อีกครั้ง"
          : err.message || "ไม่สามารถโหลดสคริปต์ได้";
      addToast(message, "error");
      setActiveTranscriptVideoId(null);
    } finally {
      window.clearTimeout(timeoutId);
      setTranscriptLoading(false);
    }
  };

  const handleGenerateBookDraft = async (
    style: "book" | "clean_transcript" = bookDraftStyle,
    force = false
  ) => {
    if (!activeTranscriptVideoId || bookDraftLoading) return;
    setBookDraftStyle(style);
    setModalView("book");
    const cacheKey = `${activeTranscriptVideoId}:${style}`;
    if (!force && bookDraftCacheRef.current[cacheKey]) {
      setBookDraft(bookDraftCacheRef.current[cacheKey].draft);
      setBookDraftStatus(bookDraftCacheRef.current[cacheKey].status);
      return;
    }
    setBookDraftLoading(true);
    try {
      const response = await fetch(`${API_BASE}/api/format-book-draft`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_id: activeTranscriptVideoId,
          title: activeTranscriptTitle,
          style,
          force,
        }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "เรียบเรียงต้นฉบับไม่สำเร็จ");
      const draftText = data.draft || "";
      const draftStatus = data.status || "draft";
      bookDraftCacheRef.current[cacheKey] = { draft: draftText, status: draftStatus };
      setBookDraft(draftText);
      setBookDraftStatus(draftStatus);
      addToast(data.cached ? "โหลดต้นฉบับที่ AI เรียบเรียงไว้แล้ว" : "เรียบเรียงต้นฉบับพร้อมตรวจคำแล้ว");
    } catch (err: any) {
      addToast(err.message || "เกิดข้อผิดพลาดในการเรียบเรียง", "error");
    } finally {
      setBookDraftLoading(false);
    }
  };

  const handleSaveBookDraft = async () => {
    if (!activeTranscriptVideoId || !bookDraft.trim() || bookDraftSaving) return;
    setBookDraftSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/save-book-draft`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          video_id: activeTranscriptVideoId,
          title: activeTranscriptTitle,
          draft: bookDraft,
          style: bookDraftStyle,
          status: "reviewed",
        }),
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "บันทึกไม่สำเร็จ");
      const saveCacheKey = `${activeTranscriptVideoId}:${bookDraftStyle}`;
      bookDraftCacheRef.current[saveCacheKey] = { draft: bookDraft, status: "reviewed" };
      setBookDraftStatus("reviewed");
      addToast("บันทึกการตรวจคำลงฐานข้อมูลแล้ว ✓");
    } catch (err: any) {
      addToast(err.message || "ไม่สามารถบันทึกได้", "error");
    } finally {
      setBookDraftSaving(false);
    }
  };

  const downloadTextFile = (filename: string, content: string, mime = "text/plain;charset=utf-8") => {
    const blob = new Blob(["\uFEFF" + content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    addToast(`ดาวน์โหลด ${filename} แล้ว`);
  };

  const exportRawTranscriptText = () => {
    const body = fullTranscript.map((l) => `[${l.timestamp}] ${l.text}`).join("\n");
    return `${activeTranscriptTitle}\nhttps://youtu.be/${activeTranscriptVideoId}\n\n${body}`;
  };

  const exportBookWordDoc = (markdownText: string) => {
    const safeTitle = activeTranscriptTitle.replace(/[<>&]/g, "");
    const htmlLines = markdownText
      .split("\n")
      .map((line) => {
        const trimmed = line.trim();
        if (!trimmed) return "<br/>";
        if (trimmed.startsWith("## ")) return `<h2>${trimmed.slice(3)}</h2>`;
        if (trimmed.startsWith("# ")) return `<h1>${trimmed.slice(2)}</h1>`;
        if (trimmed.startsWith("> ")) return `<blockquote>${trimmed.slice(2)}</blockquote>`;
        return `<p>${trimmed}</p>`;
      })
      .join("\n");

    const docHtml = `<!DOCTYPE html><html lang="th"><head><meta charset="utf-8"><title>${safeTitle}</title><style>body{font-family:'TH Sarabun New','Noto Sans Thai',sans-serif;font-size:16pt;line-height:1.7;margin:2.5cm;}h1{font-size:20pt;}h2{font-size:18pt;margin-top:1.2em;}blockquote{border-left:3px solid #0f766e;padding-left:12px;color:#333;}</style></head><body>${htmlLines}</body></html>`;
    const safeFile = (activeTranscriptVideoId || "draft") + "_book_draft.doc";
    downloadTextFile(safeFile, docHtml, "application/msword;charset=utf-8");
  };

  const handleBulkSyncCC = async () => {
    if (videos.length === 0) {
      addToast("ไม่พบรายการวิดีโอ", "error");
      return;
    }

    const transcribedSet = new Set(stats?.transcribed_ids || []);
    const pendingVideos = videos.filter((v) => !transcribedSet.has(v.id));

    if (pendingVideos.length === 0) {
      addToast("วิดีโอทั้งหมดมีสคริปต์ครบแล้ว");
      return;
    }

    if (!confirm(`ต้องการดึง CC ภาษาไทยสำหรับคลิปที่ยังไม่มีสคริปต์ ${pendingVideos.length} คลิปหรือไม่?`)) {
      return;
    }

    let tokenToUse = ADMIN_SECRET || sessionStorage.getItem("admin_secret_token") || "";
    if (!tokenToUse) {
      const userInput = prompt("กรุณาใส่รหัสผ่าน Admin Secret (ที่ตั้งไว้ใน Vercel Environment Variables):");
      if (!userInput) return;
      tokenToUse = userInput.trim();
    }

    syncAbortRef.current = false;
    setLoading(true);
    setSyncProgress({ current: 0, total: pendingVideos.length, success: 0, failed: 0 });
    let successCount = 0;
    let failedCount = 0;
    const batchSize = 5;

    try {
      for (let i = 0; i < pendingVideos.length; i += batchSize) {
        if (syncAbortRef.current) {
          addToast(`หยุดการซิงค์แล้ว (สำเร็จ ${successCount} คลิป)`);
          break;
        }
        const batchIds = pendingVideos.slice(i, i + batchSize).map((v) => v.id);
        setSyncProgress({ current: i, total: pendingVideos.length, success: successCount, failed: failedCount });

        const response = await fetch(`${API_BASE}/api/bulk-sync-cc`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Authorization: `Bearer ${tokenToUse}`,
          },
          body: JSON.stringify({ video_ids: batchIds }),
        });

        if (response.ok) {
          sessionStorage.setItem("admin_secret_token", tokenToUse);
          const data = await response.json();
          successCount += data.success || 0;
          failedCount += data.failed || 0;
          setSyncProgress({
            current: Math.min(i + batchIds.length, pendingVideos.length),
            total: pendingVideos.length,
            success: successCount,
            failed: failedCount,
          });
        } else {
          if (response.status === 401) {
            sessionStorage.removeItem("admin_secret_token");
            addToast("รหัสผ่าน Admin ไม่ถูกต้อง (เช็ก ADMIN_SECRET ใน Vercel Settings)", "error");
            break;
          }
          failedCount += batchIds.length;
        }

        if (i + batchSize < pendingVideos.length && !syncAbortRef.current) {
          await new Promise((r) => setTimeout(r, 800));
        }
      }
      if (!syncAbortRef.current) {
        addToast(`ซิงค์เสร็จสิ้น สำเร็จ ${successCount} คลิป (ไม่พบ CC ${failedCount} คลิป)`);
      }
      fetchStats(true);
    } catch (err: any) {
      addToast(err.message || "การซิงค์ขัดข้อง", "error");
    } finally {
      setLoading(false);
      setSyncProgress(null);
    }
  };

  const handleToggleSelectAll = () => {
    if (selectedVideoIds.length === videos.length) {
      setSelectedVideoIds([]);
    } else {
      setSelectedVideoIds(videos.map((v) => v.id));
    }
  };

  const toggleVideoSelection = (id: string) => {
    setSelectedVideoIds((prev) =>
      prev.includes(id) ? prev.filter((vid) => vid !== id) : [...prev, id]
    );
  };

  const filteredVideosForSelection = videos.filter((v) =>
    v.title.toLowerCase().includes(videoSearchText.toLowerCase())
  );

  const transcribedSet = new Set(stats?.transcribed_ids || []);
  const bookDraftSet = new Set(stats?.book_draft_ids || []);
  const embeddedSet = new Set(stats?.embedded_ids || []);
  const repairedSet = new Set(stats?.repaired_ids || []);
  const retranscribeDoneSet = new Set(stats?.retranscribe_done_ids || []);
  const retranscribePendingSet = new Set(stats?.retranscribe_pending_ids || []);
  const transcribedCount = stats?.transcribed_count || 0;
  const bookDraftTotalCount = stats?.book_draft_count ?? bookDraftSet.size;
  const embeddedTotalCount = stats?.embedded_count ?? embeddedSet.size;
  const repairedTotalCount = stats?.repaired_count ?? repairedSet.size;
  const retranscribeDoneTotalCount = stats?.retranscribe_done ?? retranscribeDoneSet.size;
  const pendingCount = Math.max(0, videos.length - transcribedCount);
  const progressPercent =
    videos.length > 0 ? Math.min(100, (transcribedCount / videos.length) * 100) : 0;

  return (
    <div className="container">
      {/* Toasts */}
      <div className="toast-container">
        {toasts.map((toast) => (
          <div key={toast.id} className={`toast ${toast.type}`}>
            {toast.message}
          </div>
        ))}
      </div>

      {/* Header */}
      <header className="header">
        <div className="logo-wrap">
          <div className="logo-mark" aria-hidden="true">
            <svg width="24" height="24" viewBox="0 0 48 48" fill="none">
              <path d="M10 15.5C10 13.84 11.34 12.5 13 12.5H19.5C21.99 12.5 24 14.51 24 17V36C24 34.34 22.66 33 21 33H13C11.34 33 10 31.66 10 30V15.5Z" stroke="#FFFFFF" strokeWidth="2.8" strokeLinejoin="round"/>
              <path d="M38 15.5C38 13.84 36.66 12.5 35 12.5H28.5C26.01 12.5 24 14.51 24 17V36C24 34.34 25.34 33 27 33H35C36.66 33 38 31.66 38 30V15.5Z" stroke="#FFFFFF" strokeWidth="2.8" strokeLinejoin="round"/>
              <circle cx="24" cy="8.5" r="2.6" fill="#99F6E4"/>
            </svg>
          </div>
          <div className="header-brand">{channelName}</div>
        </div>
        <h1>คลังค้นหาคำบรรยาย YouTube</h1>
        <p>ค้นหาคำพูด ถามผู้ช่วย AI และเรียบเรียงสคริปต์ต่อยอดทำหนังสือได้ทันที</p>
      </header>

      {/* Navigation Tabs */}
      <nav className="tabs-nav" aria-label="เมนูหลัก">
        <button
          type="button"
          className={`tab-btn ${activeTab === "search" ? "active" : ""}`}
          onClick={() => setActiveTab("search")}
        >
          ค้นหาในคลิป
        </button>
        <button
          type="button"
          className={`tab-btn ${activeTab === "chat" ? "active" : ""}`}
          onClick={() => setActiveTab("chat")}
        >
          ถามผู้ช่วย AI
        </button>
        <button
          type="button"
          className={`tab-btn ${activeTab === "bookmarks" ? "active" : ""}`}
          onClick={() => setActiveTab("bookmarks")}
        >
          รายการโปรด
          {bookmarks.length > 0 && <span className="tab-count">{bookmarks.length}</span>}
        </button>
        <button
          type="button"
          className={`tab-btn ${activeTab === "dashboard" ? "active" : ""}`}
          onClick={() => setActiveTab("dashboard")}
        >
          สถานะสคริปต์
        </button>
      </nav>

      {/* TAB 1: SEARCH */}
      {activeTab === "search" && (
        <>
          <div className="search-container">
            <form onSubmit={handleSearch} className="search-box">
              <input
                type="text"
                className="search-input"
                placeholder={
                  searchMode === "ai"
                    ? "พิมพ์เล่าหรือหาคลิปได้เลย เช่น อาจารย์อามีนกับอาจารย์ชารีฟบรรยายที่ ม.อ. หรือเรื่องผู้อ้างตัวเป็นนบี..."
                    : "พิมพ์คำหรือประโยคที่ต้องการค้นหา เช่น ซุนนะฮ์, เตาฮีด, التوحيد..."
                }
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
              />
              <button type="submit" className="btn btn-primary" disabled={loading}>
                {loading ? "กำลังค้นหา..." : "ค้นหา"}
              </button>
            </form>

            {/* Channel Selector */}
            <div className="mode-row">
              <span className="chips-label">ช่อง YouTube:</span>
              <div className="mode-toggle" role="group" aria-label="เลือกช่อง YouTube">
                {CHANNEL_OPTIONS.map((ch) => (
                  <button
                    key={ch.handle}
                    type="button"
                    className={`mode-btn ${channelName === ch.handle ? "active" : ""}`}
                    onClick={() => {
                      setChannelName(ch.handle);
                      setSelectedPlaylistId("");
                      setSelectedSpeaker("");
                      fetchVideos(ch.handle);
                      fetchPlaylists(ch.handle);
                      if (searchQuery.trim()) {
                        handleSearch(undefined, searchQuery, searchMode, ch.handle);
                      }
                    }}
                  >
                    {ch.label}
                  </button>
                ))}
              </div>
            </div>

            {/* Search Mode Toggle */}
            <div className="mode-row">
              <span className="chips-label">โหมดค้นหา:</span>
              <div className="mode-toggle" role="group" aria-label="โหมดการค้นหา">
                <button
                  type="button"
                  className={`mode-btn ${searchMode === "exact" ? "active" : ""}`}
                  onClick={() => {
                    setSearchMode("exact");
                    if (searchQuery.trim()) handleSearch(undefined, searchQuery, "exact");
                  }}
                >
                  ตรงคำค้น (แม่นยำ)
                </button>
                <button
                  type="button"
                  className={`mode-btn ${searchMode === "smart" ? "active" : ""}`}
                  onClick={() => {
                    setSearchMode("smart");
                    if (searchQuery.trim()) handleSearch(undefined, searchQuery, "smart");
                  }}
                >
                  รวมคำพ้อง / สะกดใกล้เคียง
                </button>
                <button
                  type="button"
                  className={`mode-btn ${searchMode === "ai" ? "active" : ""}`}
                  onClick={() => {
                    setSearchMode("ai");
                    if (searchQuery.trim()) handleSearch(undefined, searchQuery, "ai");
                  }}
                >
                  ค้นหาด้วย AI (จำได้คร่าวๆ)
                </button>
              </div>
            </div>

            {/* Quick topic suggestions (shown before searching to keep results clean) */}
            {!hasSearched && searchMode === "ai" && (
              <div className="chips-row chips-row-compact" style={{ opacity: 0.9 }}>
                <span className="chips-label">
                  💡 ยิ่งใส่เบาะแสยิ่งแม่น: ระบุ <strong>วิทยากร</strong> · <strong>สถานที่/ซีรีส์</strong> ·{" "}
                  <strong>ชื่อคนหรือเหตุการณ์ในคลิป</strong>
                </span>
              </div>
            )}
            {!hasSearched && (
              <>
                <div className="chips-row chips-row-compact">
                  <span className="chips-label">เริ่มจากเรื่อง:</span>
                  {LIFE_TOPICS.map((t) => (
                    <button
                      key={t.label}
                      type="button"
                      className="chip chip-starter"
                      onClick={() => {
                        setSearchQuery(t.query);
                        setSearchMode(t.mode);
                        handleSearch(undefined, t.query, t.mode);
                      }}
                    >
                      {t.label}
                    </button>
                  ))}
                </div>
                <div className="chips-row chips-row-compact">
                  <span className="chips-label">ยอดนิยม:</span>
                  {QUICK_TOPICS.map((term) => (
                    <button
                      key={term}
                      type="button"
                      className="chip"
                      onClick={() => {
                        setSearchQuery(term);
                        handleSearch(undefined, term);
                      }}
                    >
                      {term}
                    </button>
                  ))}
                </div>
              </>
            )}

            {/* Recent History (compact single-line truncated chips + delete/clear controls) */}
            {searchHistory.length > 0 && (
              <div className="chips-row chips-row-compact">
                <span className="chips-label">ล่าสุด:</span>
                {searchHistory.slice(0, 4).map((h) => (
                  <span key={h} className="chip chip-history" title={h}>
                    <button
                      type="button"
                      className="chip-text"
                      onClick={() => {
                        setSearchQuery(h);
                        handleSearch(undefined, h);
                      }}
                    >
                      {h}
                    </button>
                    <button
                      type="button"
                      className="chip-del"
                      aria-label="ลบคำค้นนี้"
                      onClick={(e) => {
                        e.stopPropagation();
                        setSearchHistory(searchHistory.filter((item) => item !== h));
                      }}
                    >
                      ×
                    </button>
                  </span>
                ))}
                <button
                  type="button"
                  className="chip-clear-btn"
                  onClick={() => setSearchHistory([])}
                >
                  ล้าง
                </button>
              </div>
            )}

            {/* Status bar & filter toggle */}
            <div className="status-bar" style={{ flexWrap: "wrap", gap: "0.5rem" }}>
              <div className="status-left" style={{ flexWrap: "wrap", gap: "0.5rem" }}>
                <span className={`dot ${videosLoading ? "loading" : ""}`} />
                <span>
                  {videosLoading
                    ? "กำลังโหลดรายการวิดีโอ..."
                    : videos.length > 0
                    ? `พร้อมค้นหาจาก ${selectedVideoIds.length || videos.length} / ${videos.length} วิดีโอ`
                    : "พร้อมค้นหาจากฐานข้อมูลทั้งหมด"}
                </span>
                {selectedPlaylistId && (
                  <span className="chip chip-history" style={{ margin: 0 }}>
                    <span>
                      เพลย์ลิสต์: {playlists.find((p) => p.id === selectedPlaylistId)?.title || selectedPlaylistId}
                    </span>
                    <button
                      type="button"
                      className="chip-del"
                      aria-label="ล้างตัวกรองเพลย์ลิสต์"
                      onClick={() => handleSelectPlaylist("")}
                    >
                      ×
                    </button>
                  </span>
                )}
                {selectedSpeaker && (
                  <span className="chip chip-history" style={{ margin: 0 }}>
                    <span>วิทยากร: {selectedSpeaker}</span>
                    <button
                      type="button"
                      className="chip-del"
                      aria-label="ล้างตัวกรองวิทยากร"
                      onClick={() => handleSelectSpeakerFilter(selectedSpeaker)}
                    >
                      ×
                    </button>
                  </span>
                )}
              </div>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setIsFilterExpanded(!isFilterExpanded)}
              >
                {isFilterExpanded ? "ซ่อนตัวกรอง ▲" : "ตัวกรองวิดีโอ / เพลย์ลิสต์ ▼"}
              </button>
            </div>

            {error && <div className="alert-error">{error}</div>}

            {/* Collapsible Filter Panel */}
            {isFilterExpanded && (
              <div className="filter-panel">
                {/* Playlist Filter */}
                {playlists.length > 0 && (
                  <div style={{ marginBottom: "0.85rem" }}>
                    <label className="field-label">กรองตามเพลย์ลิสต์ ({playlists.length} เพลย์ลิสต์)</label>
                    <select
                      className="text-input"
                      value={selectedPlaylistId}
                      onChange={(e) => handleSelectPlaylist(e.target.value)}
                    >
                      <option value="">— ทุกเพลย์ลิสต์ ({videos.length} วิดีโอ) —</option>
                      {playlists.map((pl) => (
                        <option key={pl.id} value={pl.id}>
                          {pl.title} ({pl.video_count} คลิป)
                          {channelName === "all" && pl.channel_name ? ` · ${pl.channel_name}` : ""}
                        </option>
                      ))}
                    </select>
                  </div>
                )}

                {/* Quick Speaker Filter Chips */}
                <div style={{ marginBottom: "0.85rem" }}>
                  <label className="field-label">กรองด่วนตามชื่อวิทยากร</label>
                  <div className="chips-row" style={{ marginTop: "0.25rem" }}>
                    {SPEAKER_QUICK_FILTERS.map((sp) => (
                      <button
                        key={sp.key}
                        type="button"
                        className={`chip ${selectedSpeaker === sp.key ? "active" : ""}`}
                        style={
                          selectedSpeaker === sp.key
                            ? { background: "var(--accent)", color: "#fff", borderColor: "var(--accent)" }
                            : undefined
                        }
                        onClick={() => handleSelectSpeakerFilter(sp.key)}
                      >
                        {sp.label}
                      </button>
                    ))}
                  </div>
                </div>
                <div style={{ display: "flex", gap: "0.6rem", alignItems: "flex-end" }}>
                  <div style={{ flex: 1 }}>
                    <label className="field-label">ชื่อช่อง YouTube</label>
                    <input
                      type="text"
                      className="text-input"
                      value={channelName}
                      onChange={(e) => setChannelName(e.target.value)}
                      placeholder="เช่น @AssabiqoonPublisher"
                    />
                  </div>
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={() => fetchVideos(channelName)}
                    disabled={videosLoading}
                  >
                    โหลดใหม่
                  </button>
                </div>

                <div>
                  <div className="video-selection-header">
                    <span className="field-label" style={{ margin: 0 }}>
                      เลือกวิดีโอที่ต้องการค้นหา ({selectedVideoIds.length}/{videos.length})
                    </span>
                    <button type="button" className="link-btn active" onClick={handleToggleSelectAll}>
                      {selectedVideoIds.length === videos.length ? "ล้างทั้งหมด" : "เลือกทั้งหมด"}
                    </button>
                  </div>
                  <input
                    type="text"
                    className="text-input"
                    style={{ marginBottom: "0.65rem" }}
                    placeholder="พิมพ์กรองชื่อวิดีโอ..."
                    value={videoSearchText}
                    onChange={(e) => setVideoSearchText(e.target.value)}
                  />
                  <div className="video-grid-scroll">
                    {filteredVideosForSelection.length === 0 ? (
                      <div style={{ textAlign: "center", padding: "1.5rem", fontSize: "0.85rem", color: "var(--text-muted)" }}>
                        ไม่พบวิดีโอที่ตรงกัน
                      </div>
                    ) : (
                      <div className="video-grid">
                        {filteredVideosForSelection.slice(0, 60).map((video) => {
                          const isSelected = selectedVideoIds.includes(video.id);
                          return (
                            <div
                              key={video.id}
                              className={`video-card ${isSelected ? "selected" : ""}`}
                              onClick={() => toggleVideoSelection(video.id)}
                            >
                              <div className="video-card-checkbox-wrapper">
                                <input type="checkbox" checked={isSelected} onChange={() => {}} />
                              </div>
                              <img
                                src={video.thumbnail}
                                alt={video.title}
                                className="video-card-thumbnail"
                                loading="lazy"
                              />
                              <div className="video-card-info">
                                <span className="video-card-title">{video.title}</span>
                                <span className="video-card-date">{video.published_at}</span>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>

          {/* Search Results */}
          <div className="results-section">
            {loading && (
              <>
                {[1, 2, 3].map((n) => (
                  <div key={n} className="skeleton-card">
                    <div className="skeleton-header">
                      <div className="skeleton skeleton-thumb" />
                      <div className="skeleton-lines">
                        <div className="skeleton skeleton-line medium" />
                        <div className="skeleton skeleton-line short" />
                      </div>
                    </div>
                    <div className="skeleton-lines">
                      <div className="skeleton skeleton-line long" />
                      <div className="skeleton skeleton-line medium" />
                    </div>
                  </div>
                ))}
              </>
            )}

            {!loading && aiHint && (
              <div className="ai-hint-banner ai-hint-compact">
                <div className="ai-hint-top-row">
                  <div className="ai-hint-text">{aiHint}</div>
                  {(expandedTerms.length > 0 || refineSuggestions.length > 0) && (
                    <button
                      type="button"
                      className="ai-hint-toggle"
                      onClick={() => setAiDetailsOpen((v) => !v)}
                    >
                      {aiDetailsOpen ? "ซ่อนเบาะแส ▲" : "เพิ่มเบาะแส ▼"}
                    </button>
                  )}
                </div>
                {aiDetailsOpen && (
                  <div className="ai-hint-details">
                    {expandedTerms.length > 0 && (
                      <div className="ai-hint-terms">
                        คำที่ใช้ค้น: {expandedTerms.slice(0, 8).join(" · ")}
                      </div>
                    )}
                    {refineSuggestions.length > 0 && (
                      <div className="chips-row chips-row-compact" style={{ marginTop: "0.45rem" }}>
                        <span className="chips-label">เบาะแส:</span>
                        {refineSuggestions.map((hint) => (
                          <button
                            key={hint}
                            type="button"
                            className="chip"
                            onClick={() => {
                              const nextQ = `${searchQuery.trim()} ${hint.split("/")[0].trim()}`.trim();
                              setSearchQuery(nextQ);
                              handleSearch(undefined, nextQ, "ai");
                            }}
                          >
                            + {hint}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}

            {!loading && relatedPlaylists.length > 0 && !selectedPlaylistId && (
              <div className="series-picker-bar">
                <label className="series-picker-label" htmlFor="related-series-select">
                  จำได้ไหมว่าอยู่ในชุดไหน?
                </label>
                <select
                  id="related-series-select"
                  className="series-picker-select"
                  value=""
                  onChange={(e) => {
                    const plId = e.target.value;
                    const pl = relatedPlaylists.find((p) => p.id === plId);
                    if (!pl) return;
                    setSelectedPlaylistId(pl.id);
                    setSelectedSpeaker("");
                    setSelectedVideoIds(pl.video_ids);
                    handleSearch(undefined, searchQuery, searchMode, channelName, pl.video_ids);
                  }}
                >
                  <option value="">เลือกชุดซีรีส์ (ทั้งหมด {relatedPlaylists.length} ชุด)...</option>
                  {relatedPlaylists.map((pl) => (
                    <option key={pl.id} value={pl.id}>
                      {pl.title} ({pl.match_count} คลิป)
                    </option>
                  ))}
                </select>
              </div>
            )}

            {!loading && searchResults.length > 0 && (() => {
              const titleMatchCount = searchResults.filter((r) => r.title_matched).length;
              const transcriptMatchCount = searchResults.filter((r) => (r.matches?.length || 0) > 0).length;

              const getYear = (r: SearchResult) => {
                const pub = r.published_at || videos.find((v) => v.id === r.video_id)?.published_at || "";
                const m = String(pub).match(/\b(20\d{2})\b/);
                return m ? m[1] : "";
              };

              const availableYears = Array.from(
                new Set(searchResults.map(getYear).filter(Boolean))
              ).sort((a, b) => b.localeCompare(a));

              const wq = withinQuery.trim().toLowerCase();
              let displayedResults =
                resultFilter === "title"
                  ? searchResults.filter((r) => r.title_matched)
                  : resultFilter === "transcript"
                  ? searchResults.filter((r) => (r.matches?.length || 0) > 0)
                  : [...searchResults];

              if (yearFilter !== "all") {
                displayedResults = displayedResults.filter((r) => getYear(r) === yearFilter);
              }
              if (wq) {
                displayedResults = displayedResults.filter((r) => {
                  const vInfo = videos.find((v) => v.id === r.video_id);
                  const haystack = [
                    r.title || vInfo?.title || "",
                    r.ai_reason || "",
                    r.channel_name || "",
                    ...(r.matches || []).map((m) => m.text),
                  ]
                    .join(" ")
                    .toLowerCase();
                  return haystack.includes(wq);
                });
              }

              if (sortBy === "hits") {
                displayedResults = [...displayedResults].sort(
                  (a, b) => (b.match_count || b.matches.length) - (a.match_count || a.matches.length)
                );
              } else if (sortBy === "newest") {
                displayedResults = [...displayedResults].sort((a, b) => {
                  const pa = a.published_at || videos.find((v) => v.id === a.video_id)?.published_at || "";
                  const pb = b.published_at || videos.find((v) => v.id === b.video_id)?.published_at || "";
                  return pb.localeCompare(pa);
                });
              } else if (sortBy === "oldest") {
                displayedResults = [...displayedResults].sort((a, b) => {
                  const pa = a.published_at || videos.find((v) => v.id === a.video_id)?.published_at || "9999";
                  const pb = b.published_at || videos.find((v) => v.id === b.video_id)?.published_at || "9999";
                  return pa.localeCompare(pb);
                });
              }

              return (
              <>
                <div className="results-header" style={{ flexWrap: "wrap", gap: "0.65rem" }}>
                  <span>
                    พบผลลัพธ์ทั้งหมด {(totalSearchVideos || searchResults.length).toLocaleString()} วิดีโอ
                    {totalSearchVideos > searchResults.length
                      ? ` (กำลังแสดง ${displayedResults.length.toLocaleString()} / ${searchResults.length.toLocaleString()})`
                      : displayedResults.length !== searchResults.length
                      ? ` (กรองเหลือ ${displayedResults.length.toLocaleString()})`
                      : ""}
                  </span>
                  <div className="mode-toggle" role="group" aria-label="กรองประเภทผลลัพธ์">
                    <button
                      type="button"
                      className={`mode-btn ${resultFilter === "all" ? "active" : ""}`}
                      onClick={() => setResultFilter("all")}
                    >
                      ทั้งหมด ({searchResults.length})
                    </button>
                    <button
                      type="button"
                      className={`mode-btn ${resultFilter === "title" ? "active" : ""}`}
                      onClick={() => setResultFilter("title")}
                    >
                      ตรงชื่อคลิป ({titleMatchCount})
                    </button>
                    <button
                      type="button"
                      className={`mode-btn ${resultFilter === "transcript" ? "active" : ""}`}
                      onClick={() => setResultFilter("transcript")}
                    >
                      พบในคำพูด ({transcriptMatchCount})
                    </button>
                  </div>
                </div>

                {/* Precision Narrow-Down Bar: Search-Within-Results + Deep Search + Year + Sort */}
                <div
                  style={{
                    display: "flex",
                    flexWrap: "wrap",
                    gap: "0.5rem",
                    alignItems: "center",
                    marginBottom: "0.9rem",
                  }}
                >
                  <input
                    type="text"
                    className="text-input"
                    style={{ flex: "1 1 220px", padding: "0.45rem 0.75rem", fontSize: "0.85rem" }}
                    placeholder="กรองในผลลัพธ์นี้ หรือพิมพ์คำใบ้แล้วกด Enter เพื่อค้นลึกทั้ง 3,840 คลิป..."
                    value={withinQuery}
                    onChange={(e) => setWithinQuery(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && withinQuery.trim()) {
                        e.preventDefault();
                        const nextQ = `${searchQuery.trim()} ${withinQuery.trim()}`.trim();
                        setSearchQuery(nextQ);
                        setWithinQuery("");
                        handleSearch(undefined, nextQ, searchMode);
                      }
                    }}
                  />
                  {withinQuery.trim() && (
                    <button
                      type="button"
                      className="btn btn-primary"
                      style={{ padding: "0.45rem 0.85rem", fontSize: "0.82rem", whiteSpace: "nowrap" }}
                      onClick={() => {
                        const nextQ = `${searchQuery.trim()} ${withinQuery.trim()}`.trim();
                        setSearchQuery(nextQ);
                        setWithinQuery("");
                        handleSearch(undefined, nextQ, searchMode);
                      }}
                    >
                      ค้นลึกทั้งคลัง + "{withinQuery.trim()}"
                    </button>
                  )}
                  {availableYears.length > 1 && (
                    <select
                      className="text-input"
                      style={{ width: "auto", padding: "0.45rem 0.65rem", fontSize: "0.85rem" }}
                      value={yearFilter}
                      onChange={(e) => setYearFilter(e.target.value)}
                      aria-label="กรองตามปี"
                    >
                      <option value="all">ทุกปี</option>
                      {availableYears.map((yr) => (
                        <option key={yr} value={yr}>
                          ปี {yr}
                        </option>
                      ))}
                    </select>
                  )}
                  <select
                    className="text-input"
                    style={{ width: "auto", padding: "0.45rem 0.65rem", fontSize: "0.85rem" }}
                    value={sortBy}
                    onChange={(e) => setSortBy(e.target.value as any)}
                    aria-label="เรียงลำดับผลลัพธ์"
                  >
                    <option value="relevance">เรียง: ตรงที่สุด</option>
                    <option value="hits">เรียง: พูดถึงบ่อยสุด</option>
                    <option value="newest">เรียง: คลิปล่าสุด</option>
                    <option value="oldest">เรียง: คลิปเก่าสุด</option>
                  </select>
                </div>

                {displayedResults.length === 0 && (
                  <div className="empty-state" style={{ padding: "2rem 1rem" }}>
                    <div className="empty-state-title">ไม่มีผลลัพธ์ในหมวดนี้</div>
                    <div className="empty-state-sub">ลองสลับไปดูหมวด "ทั้งหมด" หรืออีกหมวดหนึ่ง</div>
                  </div>
                )}

                {displayedResults.map((result) => {
                  const videoInfo = videos.find((v) => v.id === result.video_id);
                  const title = (result as any).title || videoInfo?.title || `วิดีโอ ${result.video_id}`;
                  const thumbnail =
                    (result as any).thumbnail ||
                    videoInfo?.thumbnail ||
                    `https://img.youtube.com/vi/${result.video_id}/mqdefault.jpg`;
                  const summaryState = videoSummaries[result.video_id];

                  return (
                    <article key={result.video_id} className="result-card">
                      <div className="result-card-header">
                        <img
                          src={thumbnail}
                          alt={title}
                          className="result-card-thumbnail"
                          loading="lazy"
                        />
                        <div className="result-card-info">
                          <h3 className="result-card-title">
                            {title}
                            {result.channel_name && (
                              <span className="title-match-pill" style={{ opacity: 0.85, marginLeft: "0.4rem" }}>
                                {result.channel_name}
                              </span>
                            )}
                            {result.title_matched && (
                              <span className="title-match-pill">
                                {searchMode === "ai" ? "ตรงชื่อคลิป / วิทยากร" : "ตรงชื่อคลิป"}
                              </span>
                            )}
                          </h3>
                          {result.ai_reason && (
                            <p className="ai-reason-line">{result.ai_reason}</p>
                          )}
                          <div className="result-card-actions">
                            <button
                              type="button"
                              className="action-btn"
                              onClick={() => fetchFullTranscript(result.video_id, undefined, title)}
                            >
                              อ่านสคริปต์ / ถอดเทปทำหนังสือ
                            </button>
                            <button
                              type="button"
                              className="action-btn"
                              onClick={() => handleSummarizeVideo(result.video_id)}
                              disabled={summaryState?.loading}
                            >
                              {summaryState?.loading ? "กำลังสรุป..." : "สรุปด้วย AI"}
                            </button>
                            <a
                              href={`https://youtu.be/${result.video_id}`}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="action-btn"
                            >
                              เปิดใน YouTube ↗
                            </a>
                          </div>
                        </div>
                      </div>

                      {summaryState?.summary && (
                        <div className="ai-summary-box">
                          <div className="ai-summary-title">สรุปประเด็นสำคัญด้วย AI</div>
                          <div className="ai-summary-body">{summaryState.summary}</div>
                        </div>
                      )}

                      {result.matches.length === 0 ? (
                        <div className="result-matches">
                          <div className="match-row" style={{ opacity: 0.85 }}>
                            <div className="match-text-container">
                              <p className="match-text" style={{ fontStyle: "normal" }}>
                                พบคลิปนี้จากชื่อเรื่อง / วิทยากร / สถานที่ — กด{" "}
                                <strong>เปิดใน YouTube ↗</strong> เพื่อดูคลิป หรือกด{" "}
                                <strong>อ่านสคริปต์</strong> เพื่อดูเนื้อหา
                              </p>
                            </div>
                          </div>
                        </div>
                      ) : (
                      <div className="result-matches">
                        {result.matches.map((match, idx) => {
                          const isBookmarked = bookmarks.some(
                            (b) => b.video_id === result.video_id && b.start === match.start
                          );
                          return (
                            <div key={idx} className="match-row">
                              <a
                                href={`https://youtu.be/${result.video_id}?t=${Math.floor(match.start)}`}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="match-time"
                                title="เปิด YouTube ที่ช่วงเวลานี้"
                              >
                                ▶ {match.timestamp}
                              </a>
                              <div className="match-text-container">
                                <p className="match-text">
                                  {match.speaker && (
                                    <strong style={{ color: "var(--accent)", marginRight: "0.4rem" }}>
                                      [{match.speaker}]
                                    </strong>
                                  )}
                                  "
                                  {(() => {
                                    if (!searchQuery.trim()) return match.text;
                                    const escaped = searchQuery
                                      .trim()
                                      .replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
                                    const parts = match.text.split(new RegExp(`(${escaped})`, "gi"));
                                    return parts.map((part, i) =>
                                      part.toLowerCase() === searchQuery.trim().toLowerCase() ? (
                                        <mark key={i}>{part}</mark>
                                      ) : (
                                        part
                                      )
                                    );
                                  })()}
                                  "
                                </p>
                                <div className="match-meta">
                                  <span className={`badge ${match.match_type}`}>
                                    {match.match_type === "exact"
                                      ? "ตรงเป๊ะ"
                                      : match.match_type === "partial"
                                      ? "สะกดใกล้เคียง"
                                      : match.match_type === "semantic"
                                      ? "ความหมายใกล้เคียง"
                                      : "คำพ้อง"}{" "}
                                    • {Math.round(match.score)}%
                                  </span>
                                  <span>·</span>
                                  <button
                                    type="button"
                                    className={`link-btn ${
                                      previewClip?.videoId === result.video_id &&
                                      previewClip?.start === match.start
                                        ? "active"
                                        : ""
                                    }`}
                                    onClick={() =>
                                      setPreviewClip((prev) =>
                                        prev && prev.videoId === result.video_id && prev.start === match.start
                                          ? null
                                          : { videoId: result.video_id, start: match.start }
                                      )
                                    }
                                  >
                                    {previewClip?.videoId === result.video_id &&
                                    previewClip?.start === match.start
                                      ? "ปิดคลิป"
                                      : "ฟังช่วงนี้"}
                                  </button>
                                  <span>·</span>
                                  <button
                                    type="button"
                                    className="link-btn"
                                    onClick={() => handleCopyLink(result.video_id, match.start)}
                                  >
                                    คัดลอกลิงก์
                                  </button>
                                  <span>·</span>
                                  <button
                                    type="button"
                                    className={`link-btn ${isBookmarked ? "active" : ""}`}
                                    onClick={() =>
                                      toggleBookmark(
                                        result.video_id,
                                        title,
                                        match.text,
                                        match.start,
                                        match.timestamp
                                      )
                                    }
                                  >
                                    {isBookmarked ? "บันทึกแล้ว" : "บันทึก"}
                                  </button>
                                  <span>·</span>
                                  <button
                                    type="button"
                                    className="link-btn"
                                    onClick={() => fetchFullTranscript(result.video_id, match.start)}
                                  >
                                    ดูบริบท
                                  </button>
                                </div>
                                {previewClip?.videoId === result.video_id &&
                                  previewClip?.start === match.start && (
                                    <div className="inline-player-wrap">
                                      <iframe
                                        className="inline-player-frame"
                                        src={`https://www.youtube.com/embed/${result.video_id}?start=${Math.floor(
                                          match.start
                                        )}&autoplay=1&rel=0`}
                                        title={title}
                                        allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
                                        allowFullScreen
                                      />
                                    </div>
                                  )}
                              </div>
                            </div>
                          );
                        })}
                        {(result.match_count || 0) > result.matches.length && (
                          <div style={{ marginTop: "0.5rem" }}>
                            <button
                              type="button"
                              className="action-btn"
                              disabled={Boolean(loadingClipMatches[result.video_id])}
                              onClick={() => handleLoadAllClipMatches(result.video_id)}
                            >
                              {loadingClipMatches[result.video_id]
                                ? "กำลังโหลดทุกจุดเวลา..."
                                : `ดูทุกจุดที่พูดในคลิปนี้ (${result.match_count} จุด)`}
                            </button>
                          </div>
                        )}
                      </div>
                      )}
                    </article>
                  );
                })}
                {hasMoreResults && (
                  <div style={{ textAlign: "center", margin: "1.25rem 0" }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      disabled={loadingMore}
                      onClick={handleLoadMoreResults}
                    >
                      {loadingMore
                        ? "กำลังโหลดเพิ่มเติม..."
                        : `ดูคลิปเพิ่มเติม (+25 วิดีโอ · เหลืออีก ${(totalSearchVideos - searchResults.length).toLocaleString()} วิดีโอ)`}
                    </button>
                  </div>
                )}
              </>
              );
            })()}

            {!loading && hasSearched && searchResults.length === 0 && (
              <div className="empty-state">
                <div className="empty-state-title">ไม่พบผลลัพธ์ที่ตรงกับ "{searchQuery}" ในโหมดนี้</div>
                <div className="empty-state-sub">
                  {suggestedReason || "ลองเปลี่ยนคำค้นหาให้สั้นลง หรือสลับโหมดการค้นหาด้านบน"}
                </div>
                {suggestedMode && (
                  <div style={{ marginTop: "1rem" }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      onClick={() => {
                        setSearchMode(suggestedMode);
                        handleSearch(undefined, searchQuery, suggestedMode);
                      }}
                    >
                      {suggestedMode === "ai"
                        ? 'ลองค้นด้วยโหมด "ค้นหาด้วย AI (จำได้คร่าวๆ)" แทน'
                        : suggestedMode === "smart"
                        ? 'ลองค้นด้วยโหมด "รวมคำพ้อง / สะกดใกล้เคียง" แทน'
                        : 'ลองค้นด้วยโหมด "ตรงคำค้น (แม่นยำ)" แทน'}
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        </>
      )}

      {/* TAB 2: AI CHAT */}
      {activeTab === "chat" && (
        <div className="tab-panel-motion">
          <ChatInterface videos={videos} />
        </div>
      )}

      {/* TAB 3: BOOKMARKS */}
      {activeTab === "bookmarks" && (
        <div className="tab-panel-motion">
          <div className="results-header">
            <span>ประโยคที่บันทึกไว้ ({bookmarks.length})</span>
            {bookmarks.length > 0 && (
              <button
                type="button"
                className="link-btn danger"
                onClick={() => {
                  if (confirm("ต้องการล้างรายการโปรดทั้งหมดหรือไม่?")) setBookmarks([]);
                }}
              >
                ล้างทั้งหมด
              </button>
            )}
          </div>

          {bookmarks.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state-title">ยังไม่มีรายการโปรด</div>
              <div className="empty-state-sub">
                กดปุ่ม "บันทึก" ใต้ประโยคที่ต้องการจากผลการค้นหาเพื่อเก็บไว้อ่านภายหลัง
              </div>
            </div>
          ) : (
            bookmarks.map((bookmark, idx) => (
              <div key={idx} className="result-card" style={{ padding: "1.1rem 1.25rem" }}>
                <div style={{ display: "flex", justifyContent: "space-between", gap: "1rem", marginBottom: "0.75rem" }}>
                  <div>
                    <div style={{ fontWeight: 600, fontSize: "0.95rem", color: "var(--text)" }}>
                      {bookmark.video_title}
                    </div>
                    <div style={{ fontSize: "0.76rem", color: "var(--text-muted)" }}>
                      บันทึกเมื่อ {new Date(bookmark.bookmarked_at).toLocaleDateString("th-TH")}{" "}
                      {new Date(bookmark.bookmarked_at).toLocaleTimeString("th-TH")}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="link-btn danger"
                    onClick={() =>
                      setBookmarks(
                        bookmarks.filter(
                          (b) => !(b.video_id === bookmark.video_id && b.start === bookmark.start)
                        )
                      )
                    }
                  >
                    ลบออก
                  </button>
                </div>
                <div style={{ display: "flex", gap: "0.75rem", alignItems: "flex-start" }}>
                  <a
                    href={`https://youtu.be/${bookmark.video_id}?t=${Math.floor(bookmark.start)}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="match-time"
                  >
                    ▶ {bookmark.timestamp}
                  </a>
                  <p className="match-text" style={{ margin: 0 }}>
                    "{bookmark.text}"
                  </p>
                </div>
              </div>
            ))
          )}
        </div>
      )}

      {/* TAB 4: MINIMAL DASHBOARD */}
      {activeTab === "dashboard" && (
        <div className="dashboard-section">
          <div className="stats-grid">
            <div className="stat-card">
              <span className="stat-label">วิดีโอทั้งหมดในช่อง</span>
              <span className="stat-value">{videos.length.toLocaleString()}</span>
            </div>
            <div className="stat-card">
              <span className="stat-label">มีสคริปต์พร้อมค้นหา</span>
              <span className="stat-value accent">
                {statsLoading ? "..." : transcribedCount.toLocaleString()}
              </span>
            </div>
            <div className="stat-card">
              <span className="stat-label">รอถอดความ</span>
              <span className="stat-value">
                {statsLoading ? "..." : pendingCount.toLocaleString()}
              </span>
            </div>
          </div>

          <div className="card-box">
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span style={{ fontWeight: 600, fontSize: "0.94rem" }}>ความคืบหน้าคลังสคริปต์</span>
              <span style={{ fontWeight: 600, fontSize: "0.94rem", color: "var(--accent)" }}>
                {progressPercent.toFixed(1)}%
              </span>
            </div>
            <div className="progress-track">
              <div className="progress-fill" style={{ width: `${progressPercent}%` }} />
            </div>
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                flexWrap: "wrap",
                gap: "0.5rem",
                fontSize: "0.82rem",
                color: "var(--text-muted)",
              }}
            >
              <span>
                {transcriptionStatus?.status === "running"
                  ? `กำลังถอดความคลิปที่ ${transcriptionStatus.current_index}/${transcriptionStatus.total_to_process} (${formatETA(transcriptionStatus.eta_seconds)})`
                  : "ระบบพร้อมใช้งาน"}
              </span>
              <div style={{ display: "flex", gap: "0.5rem" }}>
                <button
                  type="button"
                  className="action-btn"
                  onClick={() => {
                    fetchVideos(channelName);
                    fetchStats(true);
                  }}
                  disabled={statsLoading || videosLoading}
                >
                  {statsLoading || videosLoading ? "กำลังอัปเดต..." : "รีเฟรชทั้งหมด"}
                </button>
                <button
                  type="button"
                  className="action-btn"
                  onClick={handleBulkSyncCC}
                  disabled={loading || videos.length === 0}
                >
                  ซิงค์ CC จาก YouTube
                </button>
              </div>
            </div>

            {syncProgress && (
              <div style={{ marginTop: "0.85rem", display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", fontSize: "0.82rem", color: "var(--accent)" }}>
                <span>
                  กำลังซิงค์ CC: {syncProgress.current}/{syncProgress.total} คลิป (สำเร็จ {syncProgress.success} • ไม่พบ CC {syncProgress.failed})
                </span>
                <button
                  type="button"
                  className="action-btn"
                  onClick={() => { syncAbortRef.current = true; }}
                >
                  หยุดซิงค์
                </button>
              </div>
            )}
          </div>

          <div className="card-box">
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.85rem", flexWrap: "wrap", gap: "0.5rem" }}>
              <h3 style={{ fontSize: "0.96rem", fontWeight: 600, margin: 0 }}>
                สถานะหลังบ้าน & ความคืบหน้าแต่ละระบบ (Admin)
              </h3>
              <span style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
                ฐานข้อมูล: {stats?.db_mode === "turso_cloud" ? "Turso Cloud 🟢" : "Local SQLite"}
                {videos[0]?.published_at ? ` • คลิปล่าสุด: ${videos[0].published_at.slice(0, 10)}` : ""}
              </span>
            </div>

            {(() => {
              const draftCount = stats?.book_draft_count ?? 0;
              const embCount = stats?.embedded_count ?? 0;
              const repairedCount = stats?.repaired_count ?? 0;
              const segCount = stats?.total_segments ?? 0;

              const ccRemain = Math.max(0, videos.length - transcribedCount);
              const ccEstHours = Math.ceil(ccRemain / 40) * 2;
              const ccEstDays = (ccEstHours / 24).toFixed(1);

              const draftPct = transcribedCount > 0 ? Math.min(100, (draftCount / transcribedCount) * 100) : 0;
              const draftRemain = Math.max(0, transcribedCount - draftCount);

              const embPct = transcribedCount > 0 ? Math.min(100, (embCount / transcribedCount) * 100) : 0;
              const embRemain = Math.max(0, transcribedCount - embCount);

              const repairedPct = transcribedCount > 0 ? Math.min(100, (repairedCount / transcribedCount) * 100) : 0;
              const repairedRemain = Math.max(0, transcribedCount - repairedCount);

              const retranscribeTotal = videos.length;
              const retranscribeDone = stats?.retranscribe_done ?? 0;
              const retranscribePct = retranscribeTotal > 0 ? Math.min(100, (retranscribeDone / retranscribeTotal) * 100) : 0;
              const retranscribeRemain = Math.max(0, retranscribeTotal - retranscribeDone);

              return (
                <div style={{ display: "flex", flexDirection: "column", gap: "0.9rem" }}>
                  <div
                    onClick={() => { setFilterType("transcribed"); setVisibleVideoCount(150); }}
                    style={{ cursor: "pointer", padding: "0.35rem 0.5rem", borderRadius: "8px", background: filterType === "transcribed" ? "rgba(16, 185, 129, 0.08)" : "transparent" }}
                    title="คลิกเพื่อกรองรายการวิดีโอด้านล่างตามหลอดที่ 1"
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: "0.84rem", marginBottom: "0.25rem" }}>
                      <span>1. ถอดคำบรรยาย (CC / Transcripts)</span>
                      <span style={{ fontWeight: 600 }}>
                        {transcribedCount.toLocaleString()} / {videos.length.toLocaleString()} คลิป ({progressPercent.toFixed(1)}%)
                      </span>
                    </div>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ width: `${progressPercent}%` }} />
                    </div>
                    <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: "0.2rem" }}>
                      {ccRemain > 0
                        ? `เหลืออีก ${ccRemain.toLocaleString()} คลิป • คาดว่าจะครบ 100% ใน ~${ccEstDays} วัน (คลิกหลอดเพื่อกรองรายการ)`
                        : "ถอดคำบรรยายครบทุกคลิปแล้ว!"}
                    </div>
                  </div>

                  <div
                    onClick={() => { setFilterType("book_draft"); setVisibleVideoCount(150); }}
                    style={{ cursor: "pointer", padding: "0.35rem 0.5rem", borderRadius: "8px", background: filterType === "book_draft" ? "rgba(14, 165, 233, 0.08)" : "transparent" }}
                    title="คลิกเพื่อกรองรายการวิดีโอด้านล่างตามหลอดที่ 2"
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: "0.84rem", marginBottom: "0.25rem" }}>
                      <span>2. ร่างหนังสือ & เกลาภาษา (Book Drafts)</span>
                      <span style={{ fontWeight: 600 }}>
                        {draftCount.toLocaleString()} / {transcribedCount.toLocaleString()} คลิป ({draftPct.toFixed(1)}%)
                      </span>
                    </div>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ width: `${draftPct}%`, background: "#0ea5e9" }} />
                    </div>
                    <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: "0.2rem" }}>
                      {draftRemain > 0
                        ? `เหลืออีก ${draftRemain.toLocaleString()} คลิปที่รอเกลาเป็นฉบับหนังสือ (คลิกหลอดเพื่อกรองรายการ)`
                        : "เกลาเป็นร่างหนังสือครบทุกคลิปที่มีซับแล้ว"}
                    </div>
                  </div>

                  <div
                    onClick={() => { setFilterType("embedded"); setVisibleVideoCount(150); }}
                    style={{ cursor: "pointer", padding: "0.35rem 0.5rem", borderRadius: "8px", background: filterType === "embedded" ? "rgba(139, 92, 246, 0.08)" : "transparent" }}
                    title="คลิกเพื่อกรองรายการวิดีโอด้านล่างตามหลอดที่ 3"
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: "0.84rem", marginBottom: "0.25rem" }}>
                      <span>3. ดัชนีค้นหาเชิงความหมาย (AI Vector Search)</span>
                      <span style={{ fontWeight: 600 }}>
                        {embCount.toLocaleString()} / {transcribedCount.toLocaleString()} คลิป ({embPct.toFixed(1)}%)
                      </span>
                    </div>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ width: `${embPct}%`, background: "#8b5cf6" }} />
                    </div>
                    <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: "0.2rem" }}>
                      {embRemain > 0
                        ? `เหลืออีก ${embRemain.toLocaleString()} คลิปที่ยังไม่ได้สร้าง Vector Embedding (คลิกหลอดเพื่อกรองรายการ)`
                        : `สร้าง Vector ครบแล้ว • ประโยคซับทั้งหมดในระบบ: ${segCount.toLocaleString()} บรรทัด`}
                    </div>
                  </div>

                  <div
                    onClick={() => { setFilterType("repaired"); setVisibleVideoCount(150); }}
                    style={{ cursor: "pointer", padding: "0.35rem 0.5rem", borderRadius: "8px", background: filterType === "repaired" ? "rgba(245, 158, 11, 0.08)" : "transparent" }}
                    title="คลิกเพื่อกรองรายการวิดีโอด้านล่างตามหลอดที่ 4"
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: "0.84rem", marginBottom: "0.25rem" }}>
                      <span>4. ตรวจแก้คำเพี้ยนในสคริปต์ (Transcript QA / Proofread)</span>
                      <span style={{ fontWeight: 600 }}>
                        {repairedCount.toLocaleString()} / {transcribedCount.toLocaleString()} คลิป ({repairedPct.toFixed(1)}%)
                      </span>
                    </div>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ width: `${repairedPct}%`, background: "#f59e0b" }} />
                    </div>
                    <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: "0.2rem" }}>
                      {repairedRemain > 0
                        ? `เหลืออีก ${repairedRemain.toLocaleString()} คลิปที่รอตรวจแก้คำศัพท์ศาสนา/ดุอาอ์ในสคริปต์ตามเวลา (คลิกหลอดเพื่อกรองรายการ)`
                        : "ตรวจแก้คำเพี้ยนในสคริปต์ครบทุกคลิปแล้ว!"}
                    </div>
                  </div>

                  <div
                    onClick={() => { setFilterType("retranscribe_done"); setVisibleVideoCount(150); }}
                    style={{ cursor: "pointer", padding: "0.35rem 0.5rem", borderRadius: "8px", background: filterType === "retranscribe_done" ? "rgba(236, 72, 153, 0.08)" : "transparent" }}
                    title="คลิกเพื่อกรองรายการวิดีโอด้านล่างตามหลอดที่ 5"
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: "0.84rem", marginBottom: "0.25rem" }}>
                      <span>5. ถอดเสียงใหม่ (Gemini Native Audio ไทย+อาหรับตรงเสียงจริง)</span>
                      <span style={{ fontWeight: 600 }}>
                        {retranscribeDone.toLocaleString()} / {retranscribeTotal.toLocaleString()} คลิป ({retranscribePct.toFixed(1)}%)
                      </span>
                    </div>
                    <div className="progress-track">
                      <div className="progress-fill" style={{ width: `${retranscribePct}%`, background: "#ec4899" }} />
                    </div>
                    <div style={{ fontSize: "0.76rem", color: "var(--text-muted)", marginTop: "0.2rem" }}>
                      {retranscribeRemain > 0
                        ? `เหลืออีก ${retranscribeRemain.toLocaleString()} คลิปที่รอถอดเสียงใหม่แบบตรงเสียงจริง (คลิกหลอดเพื่อกรองรายการ)`
                        : "ถอดเสียงใหม่ครบทุกคลิปทั้งช่องแล้ว!"}
                    </div>
                  </div>
                </div>
              );
            })()}
          </div>

          <div className="card-box">
            <div className="dashboard-toolbar">
              <h3 style={{ fontSize: "0.96rem", fontWeight: 600 }}>รายการวิดีโอ</h3>
              <input
                type="text"
                className="text-input"
                style={{ maxWidth: "260px" }}
                placeholder="ค้นหาชื่อวิดีโอ..."
                value={dashboardSearchText}
                onChange={(e) => setDashboardSearchText(e.target.value)}
              />
            </div>

            <div className="filter-pills">
              <button
                type="button"
                className={`filter-pill ${filterType === "all" ? "active" : ""}`}
                onClick={() => { setFilterType("all"); setVisibleVideoCount(150); }}
              >
                ทั้งหมด ({videos.length.toLocaleString()})
              </button>
              <button
                type="button"
                className={`filter-pill ${filterType === "transcribed" ? "active" : ""}`}
                onClick={() => { setFilterType("transcribed"); setVisibleVideoCount(150); }}
              >
                1. มีสคริปต์แล้ว ({transcribedCount.toLocaleString()})
              </button>
              <button
                type="button"
                className={`filter-pill ${filterType === "book_draft" ? "active" : ""}`}
                onClick={() => { setFilterType("book_draft"); setVisibleVideoCount(150); }}
              >
                2. ร่างหนังสือ ({bookDraftTotalCount.toLocaleString()})
              </button>
              <button
                type="button"
                className={`filter-pill ${filterType === "embedded" ? "active" : ""}`}
                onClick={() => { setFilterType("embedded"); setVisibleVideoCount(150); }}
              >
                3. AI Vector ({embeddedTotalCount.toLocaleString()})
              </button>
              <button
                type="button"
                className={`filter-pill ${filterType === "repaired" ? "active" : ""}`}
                onClick={() => { setFilterType("repaired"); setVisibleVideoCount(150); }}
              >
                4. แก้คำผิดแล้ว ✓ ({repairedTotalCount.toLocaleString()})
              </button>
              <button
                type="button"
                className={`filter-pill ${filterType === "retranscribe_done" ? "active" : ""}`}
                onClick={() => { setFilterType("retranscribe_done"); setVisibleVideoCount(150); }}
              >
                5. ถอดเสียงใหม่แล้ว ✓ ({retranscribeDoneTotalCount.toLocaleString()})
              </button>
              <button
                type="button"
                className={`filter-pill ${filterType === "pending" ? "active" : ""}`}
                onClick={() => { setFilterType("pending"); setVisibleVideoCount(150); }}
              >
                รอถอดความ ({pendingCount.toLocaleString()})
              </button>
            </div>

            {(() => {
              const matchedVideos = videos.filter((v) => {
                const matchesSearch = v.title
                  .toLowerCase()
                  .includes(dashboardSearchText.toLowerCase());
                if (!matchesSearch) return false;
                const isDone = transcribedSet.has(v.id);
                if (filterType === "transcribed") return isDone;
                if (filterType === "book_draft") return bookDraftSet.has(v.id);
                if (filterType === "embedded") return embeddedSet.has(v.id);
                if (filterType === "repaired") return repairedSet.has(v.id);
                if (filterType === "retranscribe_done") return retranscribeDoneSet.has(v.id);
                if (filterType === "pending") return !isDone;
                return true;
              });
              const displayedVideos = matchedVideos.slice(0, visibleVideoCount);
              return (
                <>
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "0.78rem", color: "var(--text-muted)", marginBottom: "0.5rem" }}>
                    <span>
                      กำลังแสดง {displayedVideos.length.toLocaleString()} จาก {matchedVideos.length.toLocaleString()} คลิป
                    </span>
                    {displayedVideos.length < matchedVideos.length && (
                      <button
                        type="button"
                        className="action-btn"
                        style={{ padding: "0.2rem 0.6rem", fontSize: "0.76rem" }}
                        onClick={() => setVisibleVideoCount(matchedVideos.length)}
                      >
                        แสดงทั้งหมด ({matchedVideos.length.toLocaleString()} คลิป)
                      </button>
                    )}
                  </div>
                  <div style={{ maxHeight: "560px", overflowY: "auto" }}>
                    {displayedVideos.map((video) => {
                      const isDone = transcribedSet.has(video.id);
                      const isRepaired = repairedSet.has(video.id);
                      const isBookDraft = bookDraftSet.has(video.id);
                      const isEmbedded = embeddedSet.has(video.id);
                      const isRunning =
                        transcriptionStatus?.status === "running" &&
                        transcriptionStatus?.current_video_id === video.id;
                      return (
                        <div key={video.id} className="video-list-row">
                          <img
                            src={video.thumbnail}
                            alt={video.title}
                            className="video-list-img"
                            loading="lazy"
                          />
                          <div className="video-list-content">
                            <div className="video-list-title" title={video.title}>
                              {video.title}
                            </div>
                            <div className="video-list-meta">
                              <span>{video.published_at}</span>
                              <span>·</span>
                              {isRunning ? (
                                <span className="pill-status running">กำลังถอดความ</span>
                              ) : isDone ? (
                                <>
                                  <span className="pill-status done">พร้อมค้นหา</span>
                                  {retranscribeDoneSet.has(video.id) && (
                                    <span
                                      className="pill-status repaired"
                                      style={{ background: "rgba(236, 72, 153, 0.14)", color: "#db2777" }}
                                      title="คลิปนี้ถอดเสียงใหม่ด้วย Gemini Native Audio แล้ว"
                                    >
                                      ✓ ถอดเสียงใหม่แล้ว
                                    </span>
                                  )}
                                  {isBookDraft && (
                                    <span
                                      className="pill-status done"
                                      style={{ background: "rgba(14, 165, 233, 0.14)", color: "#0284c7" }}
                                      title="มีร่างหนังสือแล้ว"
                                    >
                                      ร่างหนังสือ
                                    </span>
                                  )}
                                  {isEmbedded && (
                                    <span
                                      className="pill-status done"
                                      style={{ background: "rgba(139, 92, 246, 0.14)", color: "#7c3aed" }}
                                      title="สร้างดัชนี AI Vector แล้ว"
                                    >
                                      AI Vector
                                    </span>
                                  )}
                                  {isRepaired && (
                                    <span
                                      className="pill-status repaired"
                                      title="ผ่านการตรวจแก้คำผิดในสคริปต์ตามเวลาแล้ว"
                                    >
                                      ✓ แก้คำผิดแล้ว
                                    </span>
                                  )}
                                  {retranscribePendingSet.has(video.id) && !retranscribeDoneSet.has(video.id) && (
                                    <span
                                      className="pill-status running"
                                      title="คลิปนี้อยู่ในคิวถอดเสียงใหม่"
                                    >
                                      รอถอดเสียงใหม่
                                    </span>
                                  )}
                                </>
                              ) : (
                                <span className="pill-status pending">รอถอดความ</span>
                              )}
                            </div>
                          </div>
                          {isDone && (
                            <button
                              type="button"
                              className="action-btn"
                              onClick={() => fetchFullTranscript(video.id)}
                            >
                              อ่านสคริปต์
                            </button>
                          )}
                        </div>
                      );
                    })}
                    {displayedVideos.length < matchedVideos.length && (
                      <div style={{ display: "flex", gap: "0.5rem", justifyContent: "center", padding: "0.75rem 0" }}>
                        <button
                          type="button"
                          className="action-btn"
                          onClick={() => setVisibleVideoCount((c) => c + 300)}
                        >
                          โหลดเพิ่ม +300 คลิป (เหลืออีก {(matchedVideos.length - displayedVideos.length).toLocaleString()})
                        </button>
                        <button
                          type="button"
                          className="action-btn"
                          onClick={() => setVisibleVideoCount(matchedVideos.length)}
                        >
                          แสดงทั้งหมด ({matchedVideos.length.toLocaleString()} คลิป)
                        </button>
                      </div>
                    )}
                  </div>
                </>
              );
            })()}
          </div>
        </div>
      )}

      {/* Full Transcript & Book-Drafting Modal */}
      {activeTranscriptVideoId && (
        <div className="modal-overlay" onClick={() => setActiveTranscriptVideoId(null)}>
          <div className="modal-content" onClick={(e) => e.stopPropagation()}>
            <div className="modal-header">
              <h3 style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", paddingRight: "0.75rem" }}>
                {activeTranscriptTitle || "สคริปต์วิดีโอฉบับเต็ม"}
              </h3>
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setActiveTranscriptVideoId(null)}
              >
                ปิด ✕
              </button>
            </div>

            <div className="modal-toolbar">
              <div style={{ display: "flex", alignItems: "center", gap: "0.55rem", flexWrap: "wrap" }}>
                <div className="mode-toggle" role="tablist">
                  <button
                    type="button"
                    className={`mode-btn ${modalView === "transcript" ? "active" : ""}`}
                    onClick={() => setModalView("transcript")}
                  >
                    สคริปต์ตามเวลา
                  </button>
                  <button
                    type="button"
                    className={`mode-btn ${modalView === "book" ? "active" : ""}`}
                    onClick={() => {
                      setModalView("book");
                      if (!bookDraft && !bookDraftLoading) handleGenerateBookDraft("book");
                    }}
                  >
                    เรียบเรียงทำหนังสือ (AI)
                  </button>
                </div>
                {modalView === "transcript" && (
                  repairedSet.has(activeTranscriptVideoId) ? (
                    <span
                      className="pill-status repaired"
                      title="สคริปต์ตามเวลาของคลิปนี้ผ่านการตรวจแก้คำผิดแล้ว"
                    >
                      ✓ ตรวจแก้คำผิดแล้ว
                    </span>
                  ) : (
                    <span
                      className="pill-status pending"
                      title="สคริปต์ดิบจากการถอดเสียง ยังไม่ถึงคิวตรวจแก้คำผิด"
                    >
                      รอตรวจแก้คำผิด
                    </span>
                  )
                )}
              </div>

              {modalView === "transcript" && fullTranscript.length > 0 && (
                <div style={{ display: "flex", gap: "0.4rem" }}>
                  <button
                    type="button"
                    className="action-btn"
                    onClick={() => {
                      navigator.clipboard.writeText(exportRawTranscriptText());
                      addToast("คัดลอกสคริปต์ทั้งหมดแล้ว");
                    }}
                  >
                    คัดลอกทั้งหมด
                  </button>
                  <button
                    type="button"
                    className="action-btn"
                    onClick={() =>
                      downloadTextFile(`${activeTranscriptVideoId}_transcript.txt`, exportRawTranscriptText())
                    }
                  >
                    ดาวน์โหลด .txt
                  </button>
                </div>
              )}
            </div>

            <div className="modal-body">
              {modalView === "transcript" ? (
                transcriptLoading ? (
                  <div style={{ textAlign: "center", padding: "2.5rem", color: "var(--text-muted)" }}>
                    กำลังโหลดสคริปต์...
                  </div>
                ) : (
                  fullTranscript.map((line, idx) => {
                    const isHighlighted =
                      highlightedStart !== null && Math.abs(line.start - highlightedStart) < 0.5;
                    return (
                      <div
                        key={idx}
                        ref={(el) => {
                          if (el && isHighlighted) {
                            el.scrollIntoView({ behavior: "smooth", block: "center" });
                          }
                        }}
                        className={`transcript-line ${isHighlighted ? "highlighted-line" : ""}`}
                      >
                        <a
                          href={`https://youtu.be/${activeTranscriptVideoId}?t=${Math.floor(line.start)}`}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="transcript-time"
                        >
                          {line.timestamp}
                        </a>
                        <p className="transcript-text">
                          {line.speaker && (
                            <strong style={{ color: "var(--accent)", marginRight: "0.4rem" }}>
                              [{line.speaker}]
                            </strong>
                          )}
                          {line.text}
                        </p>
                      </div>
                    );
                  })
                )
              ) : (
                <div>
                  <div className="book-draft-actions">
                    <button
                      type="button"
                      className="action-btn"
                      onClick={() => handleGenerateBookDraft("book", true)}
                      disabled={bookDraftLoading}
                    >
                      เรียบเรียงใหม่ (บทหนังสือ)
                    </button>
                    <button
                      type="button"
                      className="action-btn"
                      onClick={() => handleGenerateBookDraft("clean_transcript", true)}
                      disabled={bookDraftLoading}
                    >
                      เกลาถอดเทปใหม่
                    </button>
                    {bookDraft && !bookDraftLoading && (
                      <>
                        <button
                          type="button"
                          className="btn btn-primary"
                          style={{ padding: "0.35rem 0.85rem", fontSize: "0.8rem" }}
                          onClick={handleSaveBookDraft}
                          disabled={bookDraftSaving}
                        >
                          {bookDraftSaving ? "กำลังบันทึก..." : "บันทึกการตรวจคำ ✓"}
                        </button>
                        <button
                          type="button"
                          className="action-btn"
                          onClick={() => {
                            navigator.clipboard.writeText(bookDraft);
                            addToast("คัดลอกต้นฉบับแล้ว");
                          }}
                        >
                          คัดลอก
                        </button>
                        <button
                          type="button"
                          className="action-btn"
                          onClick={() =>
                            downloadTextFile(`${activeTranscriptVideoId}_book.md`, bookDraft, "text/markdown;charset=utf-8")
                          }
                        >
                          .md
                        </button>
                        <button
                          type="button"
                          className="action-btn"
                          onClick={() => exportBookWordDoc(bookDraft)}
                        >
                          Word (.doc)
                        </button>
                      </>
                    )}
                  </div>

                  {bookDraftStatus && !bookDraftLoading && (
                    <div className="draft-status-row">
                      <span className={`pill-status ${bookDraftStatus === "reviewed" ? "done" : "running"}`}>
                        {bookDraftStatus === "reviewed"
                          ? "ตรวจคำแล้ว ✓"
                          : "AI เรียบเรียงไว้แล้ว · สามารถแก้ไขตรวจคำด้านล่างได้เลย"}
                      </span>
                    </div>
                  )}

                  {bookDraftLoading ? (
                    <div style={{ textAlign: "center", padding: "3rem 1rem", color: "var(--text-muted)" }}>
                      <div className="chat-status-indicator">
                        <span className="chat-spinner" />
                        <span>กำลังโหลด/เรียบเรียงต้นฉบับหนังสือ...</span>
                      </div>
                    </div>
                  ) : bookDraft ? (
                    <textarea
                      className="book-draft-editor"
                      value={bookDraft}
                      onChange={(e) => setBookDraft(e.target.value)}
                      spellCheck={false}
                    />
                  ) : (
                    <div style={{ textAlign: "center", padding: "2.5rem", color: "var(--text-muted)" }}>
                      กดปุ่มด้านบนเพื่อเริ่มเรียบเรียงสคริปต์เป็นต้นฉบับหนังสือ
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export default App;
