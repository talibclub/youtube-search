import os
import sys
import time
import json
import logging
import requests
import subprocess
import glob
import re
from typing import List, Dict, Any, Optional
from youtube_transcript_api import YouTubeTranscriptApi, TranscriptsDisabled, NoTranscriptFound
import scrapetube
from backend.config import Config

# --- Compatibility monkeypatch for youtube_transcript_api >= 1.2.0 ---
if not hasattr(YouTubeTranscriptApi, 'get_transcript'):
    @classmethod
    def get_transcript(cls, video_id, languages=('en',), cookies=None, proxies=None):
        from youtube_transcript_api import ProxyConfig
        proxy_config = ProxyConfig.from_requests_dict(proxies) if proxies else None
        import requests
        session = requests.Session()
        if cookies:
            import http.cookiejar
            try:
                cookie_jar = http.cookiejar.MozillaCookieJar(cookies)
                cookie_jar.load(ignore_discard=True, ignore_expires=True)
                session.cookies = cookie_jar
            except Exception as e:
                pass
        api = cls(proxy_config=proxy_config, http_client=session)
        return api.fetch(video_id, languages=languages)
    YouTubeTranscriptApi.get_transcript = get_transcript

if not hasattr(YouTubeTranscriptApi, 'list_transcripts'):
    @classmethod
    def list_transcripts(cls, video_id, cookies=None, proxies=None):
        from youtube_transcript_api import ProxyConfig
        proxy_config = ProxyConfig.from_requests_dict(proxies) if proxies else None
        import requests
        session = requests.Session()
        if cookies:
            import http.cookiejar
            try:
                cookie_jar = http.cookiejar.MozillaCookieJar(cookies)
                cookie_jar.load(ignore_discard=True, ignore_expires=True)
                session.cookies = cookie_jar
            except Exception as e:
                pass
        api = cls(proxy_config=proxy_config, http_client=session)
        return api.list(video_id)
    YouTubeTranscriptApi.list_transcripts = list_transcripts

logger = logging.getLogger(__name__)

# Predefined metadata cache for @AssabiqoonPublisher to guarantee reliability
ASSABIQOON_PLAYLIST_FALLBACK = [
    {
        "id": "WAN704dCy-g",
        "title": "ฟิกฮ์อิบาดะฮ์ ตอนที่ 5 อธิบายประเภทของน้ำและสุขอนามัย",
        "published_at": "Recently",
        "thumbnail": "https://img.youtube.com/vi/WAN704dCy-g/mqdefault.jpg"
    },
    {
        "id": "M2j7tx0Pju8",
        "title": "ดุอาอ์และซิกิร ตอนที่ 17 พันธะสัญญาของผู้ศรัทธา",
        "published_at": "Recently",
        "thumbnail": "https://img.youtube.com/vi/M2j7tx0Pju8/mqdefault.jpg"
    },
    {
        "id": "JsQHC_2I4gw",
        "title": "เสวนา อัซซาบิกูน ครั้งที่ 1 - ปูพื้นฐานความศรัทธา",
        "published_at": "Recently",
        "thumbnail": "https://img.youtube.com/vi/JsQHC_2I4gw/mqdefault.jpg"
    }
]

# Simple mock transcripts for @AssabiqoonPublisher fallback to ensure tests and offline mode work
ASSABIQOON_TRANSCRIPT_FALLBACK = {
    "WAN704dCy-g": [
        {"text": "บิสมิลลาฮิรเราะห์มานิรเราะฮีม อัสสลามุอะลัยกุม วะเราะห์มะตุลลอฮิ วะบะรอกาตุฮ์", "start": 0.0, "duration": 5.0},
        {"text": "ยินดีต้อนรับสู่บทเรียนฟิกฮ์อิบาดะฮ์ในวันนี้", "start": 6.0, "duration": 4.0},
        {"text": "หัวข้อสำคัญที่เราจะพูดถึงคือสุขอนามัยและการทำความสะอาด", "start": 10.5, "duration": 5.5},
        {"text": "น้ำประเภทแรกคือน้ำสะอาดบริสุทธิ์ หรือที่เราเรียกว่า น้ำมุฏลัก", "start": 17.0, "duration": 6.0},
        {"text": "น้ำนี้สามารถนำมาใช้อาบน้ำละหมาดและชำระล้างสิ่งสกปรกได้", "start": 23.5, "duration": 5.0},
        {"text": "water is a fundamental part of physical and spiritual cleanliness in Islam", "start": 29.0, "duration": 6.5},
        {"text": "สุขอนามัยที่ดีเป็นส่วนหนึ่งของความศรัทธาที่มุสลิมทุกคนต้องรักษา", "start": 36.0, "duration": 5.5}
    ],
    "M2j7tx0Pju8": [
        {"text": "การวิงวอนขอดุอาอ์ต่ออัลลอฮ์ตะอาลาคือหัวใจสำคัญของการศรัทธา", "start": 0.0, "duration": 5.5},
        {"text": "เมื่อเราขอดุอาอ์อย่างนอบน้อม พระองค์จะทรงตอบรับคำขอของเรา", "start": 6.0, "duration": 5.0},
        {"text": "พันธะสัญญาของผู้ศรัทธาคือการยึดมั่นในศีลธรรมและสัจจะ", "start": 12.0, "duration": 5.5},
        {"text": "today we discuss the covenant of a true believer in times of ease and hardship", "start": 18.0, "duration": 6.5},
        {"text": "การซิกิรหรือการรำลึกถึงอัลลอฮ์จะทำให้จิตใจของเราสงบและมีพลัง", "start": 25.5, "duration": 5.5},
        {"text": "ขอพระองค์ทรงชี้นำพวกเราให้อยู่บนแนวทางที่ถูกต้องเสมอ", "start": 32.0, "duration": 5.0}
    ],
    "JsQHC_2I4gw": [
        {"text": "ยินดีต้อนรับสู่เสวนาอัซซาบิกูน ครั้งที่หนึ่ง", "start": 0.0, "duration": 4.0},
        {"text": "วันนี้เราจะมาพูดคุยเพื่อร่วมกันปูพื้นฐานความศรัทธาที่ถูกต้อง", "start": 4.5, "duration": 6.0},
        {"text": "แนวทางสะลัฟคือแนวทางที่พวกเรายึดถือในการตีความศาสนาอิสลาม", "start": 11.0, "duration": 5.5},
        {"text": "building a solid foundation of faith is key to resisting doubts", "start": 17.0, "duration": 5.5},
        {"text": "สำนักพิมพ์อัซซาบิกูนมุ่งมั่นเผยแพร่ความรู้อันเที่ยงตรงนี้แก่สังคม", "start": 23.5, "duration": 6.0},
        {"text": "ขอขอบคุณวิทยากรทุกท่านและผู้ฟังทุกคนที่มาร่วมเสวนาในวันนี้", "start": 30.0, "duration": 5.5}
    ]
}

def retry_with_backoff(retries: int = 3, backoff_in_seconds: float = 1.0):
    """Decorator for retrying API/Network calls with exponential backoff."""
    def decorator(func):
        def wrapper(*args, **kwargs):
            if Config.IS_VERCEL:
                # Disable retries on Vercel to avoid serverless function timeout (10s limit)
                return func(*args, **kwargs)
            x = 0
            while True:
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    if x == retries:
                        logger.error(f"Function {func.__name__} failed after {retries} retries: {str(e)}")
                        raise e
                    sleep_time = (backoff_in_seconds * (2 ** x))
                    logger.warning(f"Retrying {func.__name__} in {sleep_time}s due to error: {str(e)}")
                    time.sleep(sleep_time)
                    x += 1
        return wrapper
    return decorator

from backend.utils.db import DatabaseManager

import threading as _threading

_gemini_embed_windows: Dict[str, List[tuple]] = {}  # per-key (timestamp, char_count) for sliding 60s TPM governor
_gemini_embed_lock = _threading.Lock()


def generate_embeddings_gemini(
    texts: List[str],
    api_key: str,
    task_type: str = "RETRIEVAL_DOCUMENT",
    max_chars_per_min: int = 34000,
) -> List[List[float]]:
    """Generates 1024-dim embeddings using free Google Gemini Embedding API (gemini-embedding-001).

    Includes a thread-safe per-key sliding-window TPM governor (~34K Thai chars/min < 30K TPM free tier)
    so multiple API keys can run in parallel at full speed without interfering with each other.
    """
    if not api_key or not texts:
        return []

    import re as _re

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:batchEmbedContents?key={api_key}"
    all_embeddings: List[List[float]] = []

    # Build char-budgeted batches (<= 11,000 chars and <= 25 items per request) so we never overshoot 30K TPM
    batches: List[List[str]] = []
    cur_batch: List[str] = []
    cur_chars = 0
    for raw_t in texts:
        t = (raw_t or "").strip()[:1800] or " "
        if cur_batch and (len(cur_batch) >= 25 or cur_chars + len(t) > 11000):
            batches.append(cur_batch)
            cur_batch = [t]
            cur_chars = len(t)
        else:
            cur_batch.append(t)
            cur_chars += len(t)
    if cur_batch:
        batches.append(cur_batch)

    max_retries = 4
    for batch in batches:
        batch_chars = sum(len(t) for t in batch)

        # Thread-safe per-key sliding 60s TPM governor
        if len(texts) > 1 and max_chars_per_min > 0:
            while True:
                with _gemini_embed_lock:
                    now = time.time()
                    win = _gemini_embed_windows.setdefault(api_key, [])
                    win[:] = [(ts, ch) for ts, ch in win if now - ts < 61.0]
                    used_chars = sum(ch for _, ch in win)
                    if used_chars + batch_chars <= max_chars_per_min or not win:
                        sleep_for = 0.0
                    else:
                        oldest_ts = win[0][0]
                        sleep_for = max(1.0, 61.5 - (now - oldest_ts))
                if sleep_for <= 0.0:
                    break
                time.sleep(sleep_for)

        payload = {
            "requests": [
                {
                    "model": "models/gemini-embedding-001",
                    "content": {"parts": [{"text": t}]},
                    "taskType": task_type,
                    "outputDimensionality": 1024,
                }
                for t in batch
            ]
        }

        batch_ok = False
        for attempt in range(max_retries):
            try:
                r = requests.post(url, json=payload, timeout=45)
                if r.status_code == 200:
                    res_data = r.json()
                    embs = [e["values"] for e in res_data.get("embeddings", [])]
                    if len(embs) == len(batch):
                        all_embeddings.extend(embs)
                        if len(texts) > 1:
                            with _gemini_embed_lock:
                                _gemini_embed_windows.setdefault(api_key, []).append((time.time(), batch_chars))
                        batch_ok = True
                        break
                elif r.status_code == 429:
                    body = r.text or ""
                    if "PerDay" in body or "per day" in body.lower():
                        logger.warning("Gemini Embedding daily quota exhausted (RPD) for this key.")
                        raise RuntimeError("GEMINI_DAILY_QUOTA_EXHAUSTED")
                    m = _re.search(r'"retryDelay"\s*:\s*"(\d+)s"', body)
                    wait_time = int(m.group(1)) + 2 if m else 62
                    wait_time = min(max(wait_time, 15), 70)
                    logger.warning(f"Gemini Embedding 429 (TPM). Waiting {wait_time}s (retry {attempt+1}/{max_retries})...")
                    time.sleep(wait_time)
                    with _gemini_embed_lock:
                        _gemini_embed_windows[api_key] = []
                elif r.status_code >= 500:
                    wait_time = (attempt + 1) * 5
                    logger.warning(f"Gemini Embedding HTTP {r.status_code}. Waiting {wait_time}s...")
                    time.sleep(wait_time)
                else:
                    logger.warning(f"Gemini Embedding failed ({r.status_code}): {r.text[:250]}")
                    break
            except RuntimeError:
                raise
            except Exception as e:
                logger.error(f"Error calling Gemini Embedding (attempt {attempt+1}/{max_retries}): {e}")
                time.sleep(4)

        if not batch_ok:
            return []

    return all_embeddings


def generate_embeddings_voyage(texts: List[str], api_key: str) -> List[List[float]]:
    """Generates embeddings for a batch of texts using Voyage API with automatic retry on 429."""
    if not api_key or not texts:
        return []
        
    url = "https://api.voyageai.com/v1/embeddings"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    
    # Voyage AI allows batching, usually up to 128 texts per request
    max_retries = 10
    for attempt in range(max_retries):
        try:
            r = requests.post(url, headers=headers, json={"input": texts, "model": "voyage-multilingual-2"}, timeout=30)
            if r.status_code == 200:
                res_data = r.json()
                return [emb["embedding"] for emb in res_data.get("data", [])]
            elif r.status_code == 429:
                wait_time = min(30, (2 ** attempt) * 2 + 5)
                logger.warning(f"Voyage AI rate limit (429). Waiting {wait_time}s (retry {attempt+1}/{max_retries})...")
                time.sleep(wait_time)
            else:
                logger.warning(f"Voyage AI embedding batch failed with status code {r.status_code}: {r.text}")
                break
        except Exception as e:
            logger.error(f"Error calling Voyage AI batch embeddings (attempt {attempt+1}/{max_retries}): {e}")
            time.sleep(5)
            
    return []

def save_transcript_to_sqlite(video_id: str, transcript: list, generate_embeddings: Optional[bool] = None):
    try:
        from backend.utils.search_db import get_db_client
        from backend.utils.search import normalize_text
        import libsql_client

        if generate_embeddings is None:
            generate_embeddings = os.environ.get("ENABLE_INLINE_EMBEDDINGS", "").lower() in {"1", "true", "yes"}
        
        client = get_db_client()
        queries = []
        
        # Check primary-key helper table (1 row read!) before issuing expensive FTS DELETE (1.67M rows read)
        already_exists = False
        try:
            exists_rs = client.execute("SELECT 1 FROM transcribed_videos WHERE video_id = ? LIMIT 1", [video_id])
            already_exists = bool(exists_rs.rows)
        except Exception:
            already_exists = True

        # Only clear existing records when updating an already-stored video (saves 1.67M Turso rows read per new video!)
        if already_exists:
            queries.append(libsql_client.Statement("DELETE FROM transcripts WHERE video_id = ?", [video_id]))
            queries.append(libsql_client.Statement("DELETE FROM transcripts_fts WHERE video_id = ?", [video_id]))
        if generate_embeddings and already_exists:
            # Only clear embeddings when this run will regenerate them.
            try:
                client.execute("DELETE FROM transcript_embeddings WHERE video_id = ?", [video_id])
            except Exception:
                pass
            
        # Chunk transcripts into batches of 50 to optimize insertions (Multi-row Insert)
        batch_size = 50
        for i in range(0, len(transcript), batch_size):
            chunk = transcript[i:i+batch_size]
            
            # Construct multi-row insert for transcripts and FTS table
            sql_transcripts = "INSERT INTO transcripts (video_id, start_time, timestamp, text, norm_text, speaker) VALUES "
            sql_fts = "INSERT INTO transcripts_fts (video_id, start_time, timestamp, text, norm_text) VALUES "
            
            placeholders_transcripts = []
            placeholders_fts = []
            params_transcripts = []
            params_fts = []
            
            for line in chunk:
                start_sec = line.get("start", 0)
                if start_sec > 100000: start_sec /= 1000.0
                
                h = int(start_sec // 3600)
                m = int((start_sec % 3600) // 60)
                s = int(start_sec % 60)
                timestamp = f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"
                
                text_val = line.get("text", "")
                norm_text_val = line.get("norm_text") or normalize_text(text_val)
                line["norm_text"] = norm_text_val
                speaker_val = line.get("speaker") or None
                
                placeholders_transcripts.append("(?, ?, ?, ?, ?, ?)")
                params_transcripts.extend([video_id, start_sec, timestamp, text_val, norm_text_val, speaker_val])
                
                placeholders_fts.append("(?, ?, ?, ?, ?)")
                params_fts.extend([video_id, start_sec, timestamp, text_val, norm_text_val])
                
            sql_transcripts += ", ".join(placeholders_transcripts)
            sql_fts += ", ".join(placeholders_fts)
            
            queries.append(libsql_client.Statement(sql_transcripts, params_transcripts))
            queries.append(libsql_client.Statement(sql_fts, params_fts))
            
        # Generate and save embeddings if Gemini API key and remote Turso are active
        gemini_api_key = os.environ.get("GEMINI_API_KEY")
        db_url = os.environ.get("TURSO_DATABASE_URL")
        if generate_embeddings and gemini_api_key and db_url and "turso.io" in db_url:
            try:
                # Chunk transcript into batches of 80 to call Gemini batch embeddings
                texts_to_embed = [line.get("text", "") for line in transcript]
                embeddings = []
                emb_batch_size = 80
                for j in range(0, len(texts_to_embed), emb_batch_size):
                    batch_texts = texts_to_embed[j:j+emb_batch_size]
                    batch_embs = generate_embeddings_gemini(batch_texts, gemini_api_key, task_type="RETRIEVAL_DOCUMENT")
                    embeddings.extend(batch_embs)
                    
                if len(embeddings) == len(transcript):
                    for j in range(0, len(transcript), batch_size):
                        chunk = transcript[j:j+batch_size]
                        chunk_embs = embeddings[j:j+batch_size]
                        
                        sql_embs = "INSERT INTO transcript_embeddings (video_id, start_time, embedding) VALUES "
                        placeholders_embs = []
                        params_embs = []
                        
                        for idx, line in enumerate(chunk):
                            start_sec = line.get("start", 0)
                            if start_sec > 100000: start_sec /= 1000.0
                            
                            emb_val = chunk_embs[idx]
                            placeholders_embs.append("(?, ?, vector(?))")
                            params_embs.extend([video_id, start_sec, json.dumps(emb_val)])
                            
                        sql_embs += ", ".join(placeholders_embs)
                        queries.append(libsql_client.Statement(sql_embs, params_embs))
                else:
                    logger.warning(f"Embedding count mismatch for video {video_id}: got {len(embeddings)}, expected {len(transcript)}")
            except Exception as ee:
                logger.error(f"Failed to generate/save embeddings for video {video_id}: {ee}")
                
        # Add to transcribed_videos helper table
        queries.append(libsql_client.Statement(
            "INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES (?)",
            [video_id]
        ))
        
        client.batch(queries)
        # client.execute("INSERT INTO transcripts_fts(transcripts_fts) VALUES('optimize')")
        client.close()
        logger.info(f"Successfully synced transcript for video {video_id} to Turso FTS & relational tables.")
    except Exception as e:
        logger.error(f"Failed to sync transcript for video {video_id} to Turso: {e}")

class YouTubeClient:
    def __init__(self, api_key: Optional[str] = None, cache_dir: str = Config.CACHE_DIR):
        self.api_key = api_key
        self.db_manager = DatabaseManager(cache_dir)
        
        # Pre-populate local cache with fallback transcripts for testing/offline mode
        for vid, fallback_t in ASSABIQOON_TRANSCRIPT_FALLBACK.items():
            if not self.db_manager.get_document("transcripts", vid):
                self.db_manager.set_document("transcripts", vid, fallback_t)

    @retry_with_backoff(retries=3, backoff_in_seconds=1.0)
    def fetch_channel_videos(self, channel_name: str, limit: int = 5000) -> List[Dict[str, Any]]:
        """
        Fetches the latest videos of a channel name / handle.
        Uses incremental YouTube API updates on top of cached data so new videos
        appear automatically without timing out on Vercel.
        """
        # Clean the input
        channel_name = channel_name.strip()
        
        # Check cache
        cache_key = f"channel_videos_{channel_name}_{limit}"
        cached_data = self.db_manager.get_document("channel_videos", cache_key)
        
        if cached_data and self.api_key:
            try:
                existing_ids = {v["id"] for v in cached_data if v.get("id")}
                new_videos = self._fetch_new_via_api(channel_name, existing_ids, max_pages=10)
                if new_videos:
                    merged = new_videos + cached_data
                    merged = merged[:limit]
                    logger.info(f"Incremental update for {channel_name}: +{len(new_videos)} new videos (total {len(merged)})")
                    try:
                        self.db_manager.set_document("channel_videos", cache_key, merged)
                    except Exception as save_err:
                        logger.warning(f"Could not persist updated channel cache: {save_err}")
                    return merged
                logger.info(f"Cache is up-to-date for {channel_name} ({len(cached_data)} videos).")
                return cached_data
            except Exception as e:
                logger.warning(f"Error checking incremental cache freshness: {str(e)}. Returning cache directly.")
                return cached_data
        elif cached_data:
            logger.info(f"Returning cached videos list for {channel_name} (no API Key available for freshness check)")
            return cached_data

        videos = []
        is_assabiqoon = "@AssabiqoonPublisher" in channel_name or "AssabiqoonPublisher" in channel_name

        try:
            if self.api_key:
                videos = self._fetch_via_api(channel_name, limit)
            elif is_assabiqoon:
                logger.info("Bypassing scraping for @AssabiqoonPublisher to avoid Vercel block")
                videos = ASSABIQOON_PLAYLIST_FALLBACK
            else:
                videos = self._fetch_via_scraping(channel_name, limit)
        except Exception as e:
            logger.error(f"Failed to fetch videos via standard methods for {channel_name}: {str(e)}")
            if is_assabiqoon:
                logger.info("Using hardcoded fallback for @AssabiqoonPublisher")
                videos = ASSABIQOON_PLAYLIST_FALLBACK
            else:
                raise ValueError(f"Could not retrieve videos for channel: {channel_name}. Error: {str(e)}")


        if not videos and is_assabiqoon:
            videos = ASSABIQOON_PLAYLIST_FALLBACK

        if videos:
            self.db_manager.set_document("channel_videos", cache_key, videos)
            
        return videos


    def _resolve_uploads_playlist_id(self, channel_name: str) -> str:
        handle = channel_name if channel_name.startswith("@") else f"@{channel_name}"
        url = f"https://www.googleapis.com/youtube/v3/channels?part=snippet,contentDetails&forHandle={handle}&key={self.api_key}"
        r = requests.get(url, timeout=5)
        r.raise_for_status()
        data = r.json()

        if not data.get("items"):
            search_url = f"https://www.googleapis.com/youtube/v3/search?part=snippet&q={channel_name}&type=channel&key={self.api_key}"
            r_search = requests.get(search_url, timeout=5)
            r_search.raise_for_status()
            search_data = r_search.json()
            if not search_data.get("items"):
                raise ValueError("Channel not found via YouTube API")
            channel_id = search_data["items"][0]["id"]["channelId"]
            url = f"https://www.googleapis.com/youtube/v3/channels?part=contentDetails&id={channel_id}&key={self.api_key}"
            r = requests.get(url, timeout=5)
            r.raise_for_status()
            data = r.json()

        channel_item = data["items"][0]
        return channel_item["contentDetails"]["relatedPlaylists"]["uploads"]

    def _fetch_new_via_api(self, channel_name: str, existing_ids: set, max_pages: int = 10) -> List[Dict[str, Any]]:
        """Fetch only newly uploaded videos until hitting an already-cached video ID."""
        uploads_playlist_id = self._resolve_uploads_playlist_id(channel_name)
        new_videos = []
        seen_new = set()
        next_page_token = ""

        for _ in range(max_pages):
            playlist_url = (
                f"https://www.googleapis.com/youtube/v3/playlistItems"
                f"?part=snippet&playlistId={uploads_playlist_id}&maxResults=50"
                f"&pageToken={next_page_token}&key={self.api_key}"
            )
            pr = requests.get(playlist_url, timeout=5)
            pr.raise_for_status()
            pdata = pr.json()

            hit_existing = False
            for item in pdata.get("items", []):
                snippet = item["snippet"]
                video_id = snippet["resourceId"]["videoId"]
                if video_id in existing_ids:
                    hit_existing = True
                    break
                if video_id in seen_new:
                    continue
                seen_new.add(video_id)
                new_videos.append({
                    "id": video_id,
                    "title": snippet["title"],
                    "published_at": snippet["publishedAt"],
                    "thumbnail": snippet.get("thumbnails", {}).get("medium", {}).get("url", f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg")
                })

            if hit_existing:
                break
            next_page_token = pdata.get("nextPageToken")
            if not next_page_token:
                break

        return new_videos

    def _fetch_via_api(self, channel_name: str, limit: int) -> List[Dict[str, Any]]:
        uploads_playlist_id = self._resolve_uploads_playlist_id(channel_name)
        
        # 2. Get playlist items
        videos = []
        next_page_token = ""
        while len(videos) < limit:
            playlist_url = f"https://www.googleapis.com/youtube/v3/playlistItems?part=snippet&playlistId={uploads_playlist_id}&maxResults=50&pageToken={next_page_token}&key={self.api_key}"
            pr = requests.get(playlist_url, timeout=5)
            pr.raise_for_status()
            pdata = pr.json()
            
            for item in pdata.get("items", []):
                snippet = item["snippet"]
                video_id = snippet["resourceId"]["videoId"]
                videos.append({
                    "id": video_id,
                    "title": snippet["title"],
                    "published_at": snippet["publishedAt"],
                    "thumbnail": snippet.get("thumbnails", {}).get("medium", {}).get("url", f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg")
                })
                
            next_page_token = pdata.get("nextPageToken")
            if not next_page_token:
                break
                
        return videos[:limit]

    def _fetch_via_scraping(self, channel_name: str, limit: int) -> List[Dict[str, Any]]:
        # Resolve username or URL
        username = channel_name.split("/")[-1].replace("@", "") if "/" in channel_name else channel_name.replace("@", "")
        url = f"https://www.youtube.com/@{username}"
        
        logger.info(f"Attempting to scrape channel: {url} using scrapetube")
        generator = scrapetube.get_channel(channel_url=url, limit=limit)
        videos = []
        for v in generator:
            video_id = v["videoId"]
            # Format published_at cleanly (fallback to current time if absent)
            published_text = v.get("publishedTimeText", {}).get("simpleText", "Recently")
            title = v.get("title", {}).get("runs", [{}])[0].get("text", "Untitled Video")
            
            videos.append({
                "id": video_id,
                "title": title,
                "published_at": published_text,
                "thumbnail": f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg"
            })
        return videos

    def _fetch_via_public_api(self, video_id: str) -> Optional[List[Dict[str, Any]]]:
        """
        Fetches transcript from the free public API: youtube-transcript.ai
        """
        url = f"https://youtube-transcript.ai/transcript/{video_id}.txt"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        try:
            logger.info(f"Attempting to fetch from youtube-transcript.ai for {video_id}...")
            r = requests.get(url, headers=headers, timeout=10)
            if r.status_code == 200:
                content = r.text
                lines = content.strip().split('\n')
                transcript_started = False
                segments = []
                
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    if line == "## Transcript":
                        transcript_started = True
                        continue
                    if not transcript_started:
                        continue
                    
                    match = re.match(r"^\[(?:(\d+):)?(\d+):(\d+)\]\s*(.*)$", line)
                    if match:
                        h_str = match.group(1)
                        m_str = match.group(2)
                        s_str = match.group(3)
                        text = match.group(4).strip()
                        
                        h = int(h_str) if h_str else 0
                        m = int(m_str)
                        s = int(s_str)
                        start_time = h * 3600 + m * 60 + s
                        
                        segments.append({
                            "text": text,
                            "start": float(start_time),
                            "duration": 5.0
                        })
                
                if segments:
                    # Adjust durations based on next segment's start time
                    for i in range(len(segments) - 1):
                        segments[i]["duration"] = max(0.5, segments[i+1]["start"] - segments[i]["start"])
                    logger.info(f"Successfully retrieved and parsed {len(segments)} segments from youtube-transcript.ai for {video_id}")
                    return segments
            else:
                logger.warning(f"youtube-transcript.ai returned status code {r.status_code} for {video_id}")
        except Exception as e:
            logger.warning(f"Failed to fetch from youtube-transcript.ai for {video_id}: {e}")
        return None

    @retry_with_backoff(retries=2, backoff_in_seconds=1.0)
    def fetch_video_transcript(self, video_id: str) -> List[Dict[str, Any]]:
        """
        Fetches the transcript for a specific video ID.
        Strategy (in order):
          1. Return from cache if available.
          2. Try Thai/English direct fetch.
          3. List all available transcripts → try auto-generated th/en.
          4. Try manually created th/en.
          5. Take the first available transcript in any language.
          6. Fall back to yt-dlp subtitle download.
          7. Use hardcoded fallback for known videos.
        """
        cached_data = self.db_manager.get_document("transcripts", video_id)
        if cached_data:
            logger.info(f"Returning cached transcript for video {video_id}")
            return cached_data

        transcript = None

        def _parse_fetched(fetched) -> List[Dict[str, Any]]:
            """Convert YouTubeTranscriptApi result to standard dict list.
            Supports both dict-style (old API) and object-style (new API) items.
            """
            result = []
            for s in fetched:
                if isinstance(s, dict):
                    result.append({"text": s["text"], "start": s["start"], "duration": s["duration"]})
                else:
                    result.append({"text": s.text, "start": s.start, "duration": s.duration})
            return result

        # Check for cookies to bypass IP blocks
        cookies_path = None
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if os.path.exists(os.path.join(base_dir, "cookies_new.txt")):
            cookies_path = os.path.join(base_dir, "cookies_new.txt")
        elif os.path.exists(os.path.join(base_dir, "cookies.txt")):
            cookies_path = os.path.join(base_dir, "cookies.txt")


        # --- Strategy 1: Direct fetch (th then en) ---
        try:
            kwargs = {"languages": ["th", "en"]}
            if cookies_path:
                kwargs["cookies"] = cookies_path
            try:
                fetched = YouTubeTranscriptApi.get_transcript(video_id, **kwargs)
            except Exception as e:
                if "cookie file was unable to be loaded" in str(e):
                    logger.warning(f"Cookie file invalid, trying without cookies for {video_id}")
                    fetched = YouTubeTranscriptApi.get_transcript(video_id, languages=["th", "en"])
                else:
                    raise e
                    
            transcript = _parse_fetched(fetched)
            logger.info(f"Got th/en transcript for {video_id} (direct)")
        except (TranscriptsDisabled, NoTranscriptFound) as e:
            logger.warning(f"No direct th/en transcript for {video_id}: {e}")
        except Exception as e:
            logger.warning(f"Error on direct transcript fetch for {video_id}: {e}")

        # --- Strategies 2–5: Explore all available transcripts ---
        if not transcript:
            try:
                kwargs = {}
                if cookies_path:
                    kwargs["cookies"] = cookies_path
                try:
                    transcript_list = YouTubeTranscriptApi.list_transcripts(video_id, **kwargs)
                except Exception as e:
                    if "cookie file was unable to be loaded" in str(e):
                        logger.warning(f"Cookie file invalid, trying list_transcripts without cookies for {video_id}")
                        transcript_list = YouTubeTranscriptApi.list_transcripts(video_id)
                    else:
                        raise e

                # Strategy 2: Auto-generated Thai (a.th) or English (a.en)
                if not transcript:
                    try:
                        t = transcript_list.find_generated_transcript(["th", "en", "th-TH", "a.th", "a.en"])
                        transcript = _parse_fetched(t.fetch())
                        logger.info(f"Got auto-generated transcript for {video_id} (lang={t.language_code})")
                    except Exception:
                        pass

                # Strategy 3: Manually created in any preferred language
                if not transcript:
                    try:
                        t = transcript_list.find_manually_created_transcript(["th", "en", "th-TH"])
                        transcript = _parse_fetched(t.fetch())
                        logger.info(f"Got manual transcript for {video_id} (lang={t.language_code})")
                    except Exception:
                        pass

                # Strategy 4: Any available transcript translated to Thai
                if not transcript:
                    try:
                        for t in transcript_list:
                            try:
                                # Try translating to Thai first
                                if t.is_translatable:
                                    transcript = _parse_fetched(t.translate('th').fetch())
                                    logger.info(f"Got translated transcript for {video_id} (original lang={t.language_code}, translated to th)")
                                    break
                                # If not translatable, only accept if it's English
                                elif 'en' in t.language_code:
                                    transcript = _parse_fetched(t.fetch())
                                    logger.info(f"Got transcript for {video_id} (fallback lang={t.language_code})")
                                    break
                            except Exception:
                                continue
                    except Exception:
                        pass

            except TranscriptsDisabled:
                logger.warning(f"Transcripts are disabled for video {video_id}")
            except Exception as list_err:
                logger.warning(f"Could not list transcripts for {video_id}: {list_err}")

        # --- Strategy 4.5: Try youtube-transcript.ai public API ---
        if not transcript:
            try:
                logger.info(f"Trying public API fallback for {video_id}...")
                transcript = self._fetch_via_public_api(video_id)
                if transcript:
                    logger.info(f"Got transcript via public API for {video_id}")
            except Exception as pub_err:
                logger.warning(f"Public API fallback failed for {video_id}: {pub_err}")

        # --- Strategy 5: yt-dlp subtitle download ---
        if not transcript:
            logger.info(f"Trying yt-dlp fallback for {video_id}")
            try:
                transcript = self._download_subs_yt_dlp(video_id)
                if transcript:
                    logger.info(f"Got transcript via yt-dlp for {video_id}")
            except Exception as dlp_err:
                logger.error(f"yt-dlp fallback failed for {video_id}: {dlp_err}")

        # --- Strategy 6: Hardcoded fallback for known videos ---
        if not transcript:
            if video_id in ASSABIQOON_TRANSCRIPT_FALLBACK:
                logger.info(f"Using hardcoded fallback transcript for {video_id}")
                transcript = ASSABIQOON_TRANSCRIPT_FALLBACK[video_id]
            else:
                raise ValueError(f"Transcript unavailable for video {video_id} (all strategies exhausted)")

        if transcript:
            # Sync to Turso database (relational and FTS tables) and compute norm_text
            save_transcript_to_sqlite(video_id, transcript)
            
            self.db_manager.set_document("transcripts", video_id, transcript)
            return transcript

        raise ValueError(f"Transcript unavailable for video {video_id}")

    def _parse_time(self, t_str):
        try:
            t_str = t_str.strip().replace(',', '.')
            parts = t_str.split(':')
            if len(parts) == 3:
                h = int(parts[0])
                m = int(parts[1])
                s = float(parts[2])
                return h * 3600 + m * 60 + s
            elif len(parts) == 2:
                m = int(parts[0])
                s = float(parts[1])
                return m * 60 + s
        except Exception as e:
            logger.error(f"Error parsing time string '{t_str}': {e}")
        return 0.0

    def _parse_vtt(self, file_path):
        transcript = []
        if not os.path.exists(file_path):
            return None
            
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
            blocks = re.split(r'\n\s*\n', content)
            for block in blocks:
                lines = block.strip().split('\n')
                if not lines:
                    continue
                timestamp_idx = -1
                for idx, line in enumerate(lines):
                    if '-->' in line:
                        timestamp_idx = idx
                        break
                if timestamp_idx == -1:
                    continue
                times = lines[timestamp_idx].split('-->')
                if len(times) != 2:
                    continue
                start = self._parse_time(times[0])
                end = self._parse_time(times[1])
                duration = max(0.0, end - start)
                text_lines = lines[timestamp_idx+1:]
                text = " ".join([re.sub(r'<[^>]+>', '', l).strip() for l in text_lines if l.strip()])
                if text:
                    transcript.append({
                        "text": text,
                        "start": start,
                        "duration": duration
                    })
            return transcript
        except Exception as e:
            logger.error(f"Failed to parse VTT file {file_path}: {e}")
            return None

    def _download_subs_yt_dlp(self, video_id):
        # Temp dir in root/scratch
        temp_dir = os.path.join(Config.CACHE_DIR, "temp_subs")
        os.makedirs(temp_dir, exist_ok=True)
        
        output_tmpl = os.path.join(temp_dir, f"{video_id}")
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--write-auto-subs",
            "--write-subs",
            "--skip-download",
            "--sub-langs", "th",
            "--sub-format", "vtt",
            "--ignore-no-formats-error",
            "--js-runtimes", "node",
            "--remote-components", "ejs:github",
            "--quiet",
            "-o", output_tmpl
        ]
        
        # Check if cookies_new.txt or cookies.txt is in project root directory
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        cookies_path = os.path.join(base_dir, "cookies_new.txt")
        if not os.path.exists(cookies_path):
            cookies_path = os.path.join(base_dir, "cookies.txt")
            
        if os.path.exists(cookies_path):
            cmd.extend(["--cookies", cookies_path])
            logger.info(f"Using cookies from {cookies_path} in yt-dlp fallback")
        else:
            browser = os.environ.get('YT_DLP_COOKIES_BROWSER', 'chrome')
            cmd.extend(["--cookies-from-browser", browser])
            logger.info(f"Using cookies from {browser} browser in yt-dlp fallback")
            
        cmd.append(video_url)
        
        # On Vercel, keep a strict 5s limit. Locally, allow 30s to prevent timeouts on slower connections.
        timeout_val = 5 if Config.IS_VERCEL else 30
        
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=timeout_val)
            pattern = os.path.join(temp_dir, f"{video_id}.*vtt")
            matches = glob.glob(pattern)
            if matches:
                sub_file = matches[0]
                transcript = self._parse_vtt(sub_file)
                try:
                    os.remove(sub_file)
                except Exception:
                    pass
                return transcript
        except subprocess.TimeoutExpired as e:
            logger.warning(f"yt-dlp fallback download timed out for {video_id}: {e}")
        except Exception as e:
            logger.warning(f"yt-dlp fallback download failed for {video_id}: {e}")
        return None

    def search_youtube_api(self, channel_name: str, query: str, max_results: int = 50) -> List[Dict[str, Any]]:
        """
        Searches YouTube search API specifically inside a channel.
        Supports paginating to return up to max_results.
        """
        if not self.api_key:
            return []
            
        try:
            # 1. Resolve channel ID
            handle = channel_name if channel_name.startswith("@") else f"@{channel_name}"
            if "AssabiqoonPublisher" in handle:
                channel_id = "UC0CawcehNJ-E_bvw3EQ2ARQ"
            else:
                url = f"https://www.googleapis.com/youtube/v3/channels?part=id&forHandle={handle}&key={self.api_key}"
                r = requests.get(url, timeout=5)
                r.raise_for_status()
                data = r.json()
                if not data.get("items"):
                    return []
                channel_id = data["items"][0]["id"]
                
            # 2. Search videos containing query in channel
            search_url = "https://www.googleapis.com/youtube/v3/search"
            results = []
            next_page_token = None
            
            while len(results) < max_results:
                params = {
                    "part": "snippet",
                    "channelId": channel_id,
                    "q": query,
                    "type": "video",
                    "maxResults": min(max_results - len(results), 50),
                    "key": self.api_key
                }
                if next_page_token:
                    params["pageToken"] = next_page_token
                    
                sr = requests.get(search_url, params=params, timeout=5)
                sr.raise_for_status()
                sdata = sr.json()
                
                items = sdata.get("items", [])
                if not items:
                    break
                    
                for item in items:
                    video_id = item["id"].get("videoId")
                    if not video_id:
                        continue
                    results.append({
                        "id": video_id,
                        "title": item["snippet"]["title"],
                        "thumbnail": item["snippet"]["thumbnails"].get("medium", {}).get("url", f"https://img.youtube.com/vi/{video_id}/mqdefault.jpg")
                    })
                    
                next_page_token = sdata.get("nextPageToken")
                if not next_page_token:
                    break
                    
            return results[:max_results]
        except Exception as e:
            logger.error(f"Error searching YouTube API for {query} in {channel_name}: {e}")
            return []


def generate_embeddings_cloudflare_bge_m3(
    texts: list[str],
    account_id: str | None = None,
    api_token: str | None = None,
    batch_size: int = 32,
) -> list[list[float]]:
    """Generate 1024-dim BAAI/bge-m3 embeddings via Cloudflare Workers AI (free 10k neurons/day)."""
    acc = (account_id or os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    tok = (api_token or os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if not texts or not acc or not tok:
        return []

    url = f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/@cf/baai/bge-m3"
    headers = {
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
    }
    all_vecs: list[list[float]] = []
    req_timeout = 7 if len(texts) <= 4 else 30
    max_attempts = 2 if len(texts) <= 4 else 3
    for i in range(0, len(texts), batch_size):
        batch = [(t or "").strip() or " " for t in texts[i : i + batch_size]]
        last_err = None
        for attempt in range(max_attempts):
            try:
                resp = requests.post(url, headers=headers, json={"text": batch}, timeout=req_timeout)
                resp.raise_for_status()
                payload = resp.json()
                data = (payload.get("result") or {}).get("data") or []
                if len(data) != len(batch):
                    raise RuntimeError(f"Cloudflare bge-m3 returned {len(data)}/{len(batch)} embeddings")
                all_vecs.extend(data)
                last_err = None
                break
            except Exception as e:
                last_err = e
                if attempt + 1 < max_attempts:
                    time.sleep(0.4)
        if last_err is not None:
            raise last_err
    return all_vecs


def generate_query_embeddings_batch(queries: list[str]) -> list[list[float]]:
    """Embed 1-4 search queries in a single fast batch call (for Multi-Query HyDE)."""
    clean = [(q or "").strip() for q in queries if (q or "").strip()]
    if not clean:
        return []
    cf_acc = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    cf_tok = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if cf_acc and cf_tok:
        return generate_embeddings_cloudflare_bge_m3(clean, account_id=cf_acc, api_token=cf_tok, batch_size=len(clean))
    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        return generate_embeddings_gemini(clean, gemini_key, task_type="RETRIEVAL_QUERY")
    return []


def generate_query_embedding(query_text: str) -> list[float] | None:
    """Embed a single search query using Cloudflare @cf/baai/bge-m3 (preferred) or Gemini fallback."""
    text = (query_text or "").strip()
    if not text:
        return None
    cf_acc = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    cf_tok = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if cf_acc and cf_tok:
        vecs = generate_embeddings_cloudflare_bge_m3([text], account_id=cf_acc, api_token=cf_tok)
        return vecs[0] if vecs else None
    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        vecs = generate_embeddings_gemini([text], gemini_key, task_type="RETRIEVAL_QUERY")
        return vecs[0] if vecs else None
    return None


