import os
import time
import logging
from logging.handlers import RotatingFileHandler
from flask import Flask, request, jsonify
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import html

from backend.config import Config
from backend.utils.youtube import YouTubeClient
from backend.utils.search import search_transcript, check_and_convert_milliseconds, expand_query

# Setup Logger
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Formatter
formatter = logging.Formatter(
    '[%(asctime)s] %(levelname)s in %(module)s: %(message)s'
)

# File log handler (disabled in Vercel Serverless environment)
if not Config.IS_VERCEL:
    file_handler = RotatingFileHandler(
        Config.LOG_FILE, maxBytes=10000000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.WARNING)  # Log warnings and errors to file
    logger.addHandler(file_handler)

# Console log handler
console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
console_handler.setLevel(logging.INFO)
logger.addHandler(console_handler)

app = Flask(__name__)
app.config.from_object(Config)

# Enable CORS (allow specific origin if specified, else allow all for dev)
CORS(app, resources={r"/api/*": {"origins": "*"}})

# Flask-Limiter for Rate Limiting
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[Config.RATELIMIT_DEFAULT],
    storage_uri="memory://"
)

youtube_client = YouTubeClient(api_key=Config.YOUTUBE_API_KEY)

def sanitize_input(value: str) -> str:
    """Escapes string inputs to prevent XSS."""
    if not isinstance(value, str):
        return ""
    return html.escape(value.strip())

@app.errorhandler(Exception)
def handle_global_error(error):
    """Global error handler returning standard JSON format."""
    # Check if it's a limiter error
    if hasattr(error, 'code') and error.code == 429:
        logger.warning(f"Rate limit exceeded by {get_remote_address()}")
        return jsonify({
            "error": "Rate limit exceeded. Maximum 30 requests per minute.",
            "status_code": 429
        }), 429

    # Check for specific ValueError (often user errors)
    if isinstance(error, ValueError):
        logger.warning(f"Bad Request: {str(error)}")
        return jsonify({
            "error": str(error),
            "status_code": 400
        }), 400

    # Default server error
    logger.exception(f"Unhandled Exception: {str(error)} | Path: {request.path} | Method: {request.method}")
    return jsonify({
        "error": "Internal server error. Please try again later.",
        "status_code": 500
    }), 500

@app.route("/api/health", methods=["GET"])
@limiter.exempt  # Health check exempt from rate limiting
def health():
    return jsonify({
        "status": "healthy",
        "database": "firebase" if youtube_client.db_manager.use_firebase else "local_cache",
        "firebase_env_present": os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON") is not None,
        "firebase_init_error": youtube_client.db_manager.init_error
    }), 200

@app.route("/api/transcription-stats", methods=["GET"])
def get_transcription_stats():
    from backend.utils.search_db import get_db_stats
    force = request.args.get("force") in ("1", "true", "yes")
    stats = get_db_stats(force_refresh=force)
    resp = jsonify(stats)
    if force:
        resp.headers["Cache-Control"] = "no-store"
    else:
        # Cache on Vercel Edge CDN for 30 min (cuts Turso Row Reads by 95-99% across cold starts!)
        resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=3600"
    return resp, 200

@app.route("/api/transcription-status", methods=["GET"])
def get_transcription_status():
    status_path = os.path.join(app.config["CACHE_DIR"], "transcription_status.json")
    if os.path.exists(status_path):
        try:
            with open(status_path, "r", encoding="utf-8") as f:
                import json
                data = json.load(f)
            return jsonify(data), 200
        except Exception as e:
            return jsonify({"error": f"Failed to read status file: {str(e)}"}), 500
    else:
        return jsonify({
            "status": "idle",
            "current_index": 0,
            "total_to_process": 0,
            "current_video_id": "",
            "current_video_title": "",
            "progress_state": "not_started",
            "success_count": 0,
            "fail_count": 0,
            "last_updated": 0
        }), 200

@app.route("/api/channels", methods=["GET"])
def get_channels():
    return jsonify({"channels": Config.SUPPORTED_CHANNELS}), 200


_playlists_cache: dict = {}

def _load_channel_playlists(channel_name: str) -> list:
    import gzip, json
    key = (channel_name or "all").strip()
    now = time.time()
    cached = _playlists_cache.get(key)
    if cached and now < cached["expires_at"]:
        return cached["data"]

    handles = (
        [c["handle"] for c in Config.SUPPORTED_CHANNELS]
        if key.lower() == "all"
        else [key]
    )
    out = []
    seen_pids = set()
    base_dirs = [
        os.path.join(youtube_client.db_manager.writable_cache_dir, "channel_playlists"),
        os.path.join(youtube_client.db_manager.bundled_cache_dir, "channel_playlists"),
    ]
    for handle in handles:
        safe = "".join(c if c.isalnum() else "_" for c in handle)
        fname = f"playlists_{safe}.json.gz"
        loaded = None
        for d in base_dirs:
            p = os.path.join(d, fname)
            if os.path.exists(p):
                try:
                    with gzip.open(p, "rt", encoding="utf-8") as f:
                        loaded = json.load(f)
                    break
                except Exception as e:
                    logger.warning(f"Failed reading playlist cache {p}: {e}")
        if isinstance(loaded, list):
            for pl in loaded:
                pid = pl.get("id")
                if pid and pid not in seen_pids:
                    seen_pids.add(pid)
                    out.append(pl)

    out.sort(key=lambda x: -int(x.get("video_count") or 0))
    _playlists_cache[key] = {"data": out, "expires_at": now + 1800}
    return out


@app.route("/api/channel-playlists", methods=["GET", "POST"])
def get_channel_playlists():
    if request.method == "POST":
        data = request.get_json() or {}
        channel_name = sanitize_input(data.get("channel_name", "")) or "all"
    else:
        channel_name = sanitize_input(request.args.get("channel_name", "")) or "all"
    playlists = _load_channel_playlists(channel_name)
    resp = jsonify({"playlists": playlists})
    resp.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800"
    return resp, 200


@app.route("/api/channel-videos", methods=["POST"])
def get_channel_videos():
    data = request.get_json() or {}
    channel_name = sanitize_input(data.get("channel_name", "")) or "all"

    try:
        try:
            limit = min(max(int(data.get("limit", 5000)), 1), 10000)
        except (TypeError, ValueError):
            limit = 5000

        desc_map = _load_video_descriptions()
        if channel_name.lower() == "all":
            combined = []
            seen_ids = set()
            for ch in Config.SUPPORTED_CHANNELS:
                handle = ch["handle"]
                ch_label = ch["name"]
                try:
                    vids = youtube_client.fetch_channel_videos(handle, limit=limit)
                    if isinstance(vids, list):
                        for v in vids:
                            vid = v.get("id")
                            if vid and vid not in seen_ids:
                                seen_ids.add(vid)
                                combined.append({
                                    **v,
                                    "description": desc_map.get(vid, ""),
                                    "channel_handle": handle,
                                    "channel_name": ch_label,
                                })
                except Exception as ce:
                    logger.warning(f"Failed to fetch channel {handle}: {ce}")
            return jsonify({"videos": combined, "channels": Config.SUPPORTED_CHANNELS}), 200

        ch_label = next((c["name"] for c in Config.SUPPORTED_CHANNELS if c["handle"].lower() == channel_name.lower()), channel_name)
        videos = youtube_client.fetch_channel_videos(channel_name, limit=limit)
        tagged = [
            {**v, "description": desc_map.get(v.get("id"), ""), "channel_handle": channel_name, "channel_name": ch_label}
            for v in (videos or [])
        ]
        return jsonify({"videos": tagged, "channels": Config.SUPPORTED_CHANNELS}), 200
    except Exception as e:
        logger.error(f"Error fetching channel videos for {channel_name}: {str(e)}")
        raise e

@app.route("/api/video-transcript", methods=["POST"])
def get_video_transcript():
    data = request.get_json() or {}
    video_id = sanitize_input(data.get("video_id", ""))
    allow_live_fetch = bool(data.get("allow_live_fetch", False))
    
    if not video_id:
        raise ValueError("video_id parameter is required")
        
    try:
        # Check Turso Cloud DB FIRST so newly Gemini-transcribed & repaired transcripts are always shown
        from backend.utils.search_db import fetch_full_transcript
        db_transcript = fetch_full_transcript(video_id)
        if db_transcript:
            transcript = check_and_convert_milliseconds(db_transcript)
            return jsonify({"video_id": video_id, "transcript": transcript, "source": "database"}), 200

        cached_transcripts = load_all_transcripts()
        cached_transcript = cached_transcripts.get(video_id)
        if cached_transcript:
            transcript = check_and_convert_milliseconds(cached_transcript)
            return jsonify({"video_id": video_id, "transcript": transcript, "source": "cache"}), 200

        cached_transcript = youtube_client.db_manager.get_document("transcripts", video_id)
        if cached_transcript:
            transcript = check_and_convert_milliseconds(cached_transcript)
            return jsonify({"video_id": video_id, "transcript": transcript, "source": "document_cache"}), 200

        if not allow_live_fetch:
            return jsonify({
                "error": "ยังไม่พบสคริปต์ฉบับเต็มของคลิปนี้ในระบบ",
                "status_code": 404
            }), 404

        transcript = youtube_client.fetch_video_transcript(video_id)
        transcript = check_and_convert_milliseconds(transcript)
        return jsonify({"video_id": video_id, "transcript": transcript, "source": "live"}), 200
    except Exception as e:
        logger.error(f"Error fetching transcript for video {video_id}: {str(e)}")
        raise e


import threading
# Global in-memory cache for transcripts
global_transcripts_cache = None
_cache_lock = threading.Lock()

def load_all_transcripts():
    global global_transcripts_cache
    with _cache_lock:
        if global_transcripts_cache is not None:
            return global_transcripts_cache
            
        import gzip, json
        # Try writable cache dir first (e.g., /tmp on Vercel)
        path = os.path.join(youtube_client.db_manager.writable_cache_dir, "all_transcripts.json.gz")
        if not os.path.exists(path):
            # Fallback to bundled cache dir
            path = os.path.join(youtube_client.db_manager.bundled_cache_dir, "all_transcripts.json.gz")
            
        if os.path.exists(path):
            try:
                logger.info(f"Loading all_transcripts from {path} into memory...")
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    global_transcripts_cache = json.load(f)
                logger.info(f"Loaded {len(global_transcripts_cache)} transcripts into memory.")
            except Exception as e:
                logger.error(f"Failed to load global transcripts: {e}")
                global_transcripts_cache = {}
        else:
            logger.warning("all_transcripts.json.gz not found anywhere!")
            global_transcripts_cache = {}
            
        return global_transcripts_cache

_video_meta_map_cache: dict = {}
_video_descriptions_cache: dict = None
_search_response_cache: dict = {}
_SEARCH_CACHE_TTL = 900  # 15 minutes
_SEARCH_CACHE_MAX = 250


def _load_video_descriptions() -> dict:
    global _video_descriptions_cache
    if _video_descriptions_cache is not None:
        return _video_descriptions_cache
    import gzip, json
    for d in (youtube_client.db_manager.writable_cache_dir, youtube_client.db_manager.bundled_cache_dir):
        p = os.path.join(d, "video_descriptions.json.gz")
        if os.path.exists(p):
            try:
                with gzip.open(p, "rt", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    _video_descriptions_cache = data
                    return _video_descriptions_cache
            except Exception as e:
                logger.warning(f"Failed loading video_descriptions from {p}: {e}")
    _video_descriptions_cache = {}
    return _video_descriptions_cache


def _search_cache_get(cache_key):
    entry = _search_response_cache.get(cache_key)
    if entry and time.time() < entry["expires_at"]:
        return entry["payload"]
    return None


def _search_cache_set(cache_key, payload):
    if len(_search_response_cache) >= _SEARCH_CACHE_MAX:
        # Evict oldest 50 entries
        oldest = sorted(_search_response_cache.items(), key=lambda kv: kv[1]["expires_at"])[:50]
        for k, _ in oldest:
            _search_response_cache.pop(k, None)
    _search_response_cache[cache_key] = {"payload": payload, "expires_at": time.time() + _SEARCH_CACHE_TTL}

def _get_cached_video_meta_map(channel_name: str) -> dict:
    key = (channel_name or "all").strip()
    now = time.time()
    cached = _video_meta_map_cache.get(key)
    if cached and now < cached["expires_at"]:
        return cached["map"]
    meta_map = {}
    channels_to_load = (
        Config.SUPPORTED_CHANNELS
        if key.lower() == "all"
        else [{"handle": key, "name": next((c["name"] for c in Config.SUPPORTED_CHANNELS if c["handle"].lower() == key.lower()), key)}]
    )
    desc_map = _load_video_descriptions()
    for ch in channels_to_load:
        handle = ch["handle"]
        ch_label = ch["name"]
        try:
            ch_videos = youtube_client.fetch_channel_videos(handle, limit=5000)
            if isinstance(ch_videos, list):
                for v in ch_videos:
                    vid = v.get("id")
                    if vid:
                        meta_map[vid] = {
                            **v,
                            "description": desc_map.get(vid, ""),
                            "channel_handle": handle,
                            "channel_name": ch_label,
                        }
        except Exception:
            pass
    if meta_map:
        _video_meta_map_cache[key] = {"map": meta_map, "expires_at": now + 600}
    return meta_map


@app.route("/api/search", methods=["POST"])
@limiter.limit("30 per minute")
def search():
    from backend.utils.search import (
        normalize_text,
        get_local_synonyms,
        has_arabic,
        expand_query_ai,
        analyze_vague_query_ai,
        search_video_titles,
        split_thai_compound_query,
        recommend_search_mode,
        rerank_candidates_ai,
    )
    from backend.utils.search_db import search_sqlite_fts, search_sqlite_fts_grouped, search_vector

    data = request.get_json() or {}
    video_ids = data.get("video_ids", [])
    query = sanitize_input(data.get("query", ""))
    mode = sanitize_input(data.get("mode", "exact")).lower()  # "exact", "smart", or "ai"
    channel_name = sanitize_input(data.get("channel_name", "")) or "all"
    try:
        page = max(1, int(data.get("page", 1)))
    except Exception:
        page = 1
    try:
        page_size = min(100, max(10, int(data.get("page_size", 25))))
    except Exception:
        page_size = 25

    if not query:
        raise ValueError("query parameter is required")

    # Parse Google-style exclude terms (e.g. "ซูฟีย์ -อิควาน -ชีอะฮ์")
    import re as _re_ex
    exclude_terms = [m.strip() for m in _re_ex.findall(r"(?:^|\s)-([^\s]+)", query) if len(m.strip()) >= 2]
    if exclude_terms:
        query = _re_ex.sub(r"(?:^|\s)-[^\s]+", " ", query).strip()
        query = _re_ex.sub(r"\s+", " ", query)
        if not query:
            raise ValueError("กรุณาระบุคำค้นหาหลักนอกเหนือจากคำที่ตัดออก")
    exclude_norms = [normalize_text(t) for t in exclude_terms if normalize_text(t)]

    def _is_excluded(title_s: str, matches_list: list) -> bool:
        if not exclude_norms:
            return False
        t_norm = normalize_text(title_s or "")
        if any(ex in t_norm for ex in exclude_norms):
            return True
        if matches_list:
            combined = " ".join(normalize_text(m.get("text", "")) for m in matches_list[:5])
            if any(ex in combined for ex in exclude_norms):
                return True
        return False

    raw_lower = query.lower().strip()
    norm_query = normalize_text(query)
    vid_filter = video_ids if video_ids else None

    def _compute_related_playlists(result_items: list, ch_name: str, max_items: int = 50) -> list:
        """Group matched videos into their YouTube playlists (<2ms in-memory, 0 DB/API calls) to jog user memory."""
        if not result_items:
            return []
        matched_vids = {r.get("video_id") for r in result_items if r.get("video_id")}
        if not matched_vids:
            return []
        pls = _load_channel_playlists(ch_name)
        scored_pls = []
        catch_all_words = ("ล่าสุด", "ทั้งหมด", "ยอดนิยม", "รวมคลิป")
        for pl in pls:
            pl_vids = pl.get("video_ids") or []
            overlap = [v for v in pl_vids if v in matched_vids]
            if not overlap:
                continue
            title = pl.get("title") or ""
            is_catch_all = any(w in title for w in catch_all_words) or len(pl_vids) > 350
            # Prefer specific lecture series over generic catch-all playlists
            rank = len(overlap) * (0.35 if is_catch_all else 1.0)
            scored_pls.append({
                "id": pl["id"],
                "title": title,
                "channel_name": pl.get("channel_name"),
                "match_count": len(overlap),
                "video_count": pl.get("video_count") or len(pl_vids),
                "video_ids": pl_vids,
                "_rank": rank,
            })
        scored_pls.sort(key=lambda x: (-x["_rank"], -x["match_count"]))
        out = []
        for item in scored_pls[:max_items]:
            item.pop("_rank", None)
            out.append(item)
        return out

    def _paginate_payload(full_payload: dict) -> dict:
        all_res = full_payload.get("results") or []
        start_i = (page - 1) * page_size
        end_i = start_i + page_size
        return {
            **full_payload,
            "results": all_res[start_i:end_i],
            "total_videos": len(all_res),
            "page": page,
            "page_size": page_size,
            "has_more": end_i < len(all_res),
        }

    # Fast Search Cache (returns repeat / paginated searches in <0.05s with 0 DB/API calls)
    cache_key = (channel_name, mode, raw_lower, tuple(sorted(vid_filter)) if (vid_filter and len(vid_filter) <= 20) else (len(vid_filter) if vid_filter else 0))
    cached_resp = _search_cache_get(cache_key)
    if cached_resp is not None:
        return jsonify(_paginate_payload(cached_resp)), 200

    # Load video metadata map (cached in-memory per channel for 10 min)
    video_meta_map = _get_cached_video_meta_map(channel_name)

    # When a specific single channel is requested (not "all"), restrict results to that channel's videos.
    # For small channels (<= 500 videos), pass directly into SQL/Vector vid_filter; for larger channels, post-filter in Python.
    channel_vid_set = set(video_meta_map.keys()) if (channel_name.lower() != "all" and video_meta_map) else None
    if channel_vid_set is not None and not vid_filter and len(channel_vid_set) <= 500:
        vid_filter = list(channel_vid_set)

    # ── AI VAGUE-MEMORY SEARCH MODE ──
    if mode == "ai":
        from concurrent.futures import ThreadPoolExecutor
        gemini_key = Config.GEMINI_API_KEY
        has_embed_provider = bool((os.environ.get("CLOUDFLARE_ACCOUNT_ID") and os.environ.get("CLOUDFLARE_API_TOKEN")) or Config.GEMINI_API_KEY)
        has_vec_backend = bool((os.environ.get("PINECONE_HOST") and os.environ.get("PINECONE_API_KEY")) or (os.environ.get("TURSO_DATABASE_URL") and "turso.io" in os.environ.get("TURSO_DATABASE_URL", "")))

        # Step 1: Analyze vague memory query -> speaker keywords, title/venue keywords, relaxed FTS phrases, and 2-3 HyDE spoken quotes
        analysis = analyze_vague_query_ai(query, gemini_key)
        speaker_kws = analysis.get("speaker_keywords", [])
        title_kws = analysis.get("title_keywords", [])
        resolved_terms = analysis.get("resolved_terms", [])
        search_phrases = analysis.get("search_phrases", []) or [query]
        hyde_quotes = analysis.get("hyde_quotes", []) or [query]
        refine_suggestions = analysis.get("refine_suggestions", [])
        ai_hint = analysis.get("ai_hint", "")

        # Narrow down to matching speaker's videos first (checking BOTH title AND YouTube description!)
        speaker_vid_ids = None
        if speaker_kws and video_meta_map:
            norm_speakers = [normalize_text(s) for s in speaker_kws if normalize_text(s)]
            matched_vids = [
                vid for vid, meta in video_meta_map.items()
                if any(
                    ns in normalize_text(f"{meta.get('title', '')} {meta.get('description', '')}")
                    for ns in norm_speakers
                )
            ]
            if vid_filter:
                vid_set = set(vid_filter)
                matched_vids = [v for v in matched_vids if v in vid_set]
            if matched_vids:
                speaker_vid_ids = matched_vids[:850]

        # Direct Video Title / Speaker / Venue Discovery (finds videos even without transcript hits!)
        ai_title_hits = search_video_titles(
            video_meta_map,
            query=query,
            speaker_keywords=speaker_kws,
            title_keywords=title_kws + resolved_terms,
            video_ids=vid_filter,
            limit=15,
        )

        # Clean out overly generic single-word phrases that flood FTS limit=40 with unrelated videos
        noisy_tokens = {"ผู้", "คน", "ที่", "การ", "ความ", "เรื่อง", "อิสลาม", "ศาสนา", "อาจารย์"}
        generic_single_words = {
            "หนังสือ", "ตำรา", "แนวทาง", "หลักการ", "ประวัติศาสตร์", "ปัญหา",
            "คำพูด", "ตัวอย่าง", "ความหมาย", "เวลา", "ชีวิต", "สังคม", "มุสลิม",
        }
        clean_phrases = []
        for p in search_phrases:
            parts = [w for w in p.split() if w not in noisy_tokens and len(w) > 1]
            if not parts:
                continue
            # Drop bare single generic words (e.g. "หนังสือ" or "แนวทาง" alone), keep them when paired (e.g. "หนังสือ ซูฟี")
            if len(parts) == 1 and parts[0] in generic_single_words:
                continue
            cleaned_p = " ".join(parts)
            if cleaned_p not in clean_phrases:
                clean_phrases.append(cleaned_p)
        if not clean_phrases:
            clean_phrases = search_phrases[:5]

        logger.info(
            f"AI Search: '{query}' | speakers={speaker_kws} ({len(speaker_vid_ids) if speaker_vid_ids else 'all'} vids) | title_hits={len(ai_title_hits)} | phrases={clean_phrases} | hyde={len(hyde_quotes)}"
        )

        # Step 2: Run fast FTS + Multi-Query HyDE Pinecone IN PARALLEL
        # When user explicitly named a speaker with <= 500 matching videos (e.g. อ.ยูนุส), scope FTS & Pinecone to that speaker first!
        effective_ai_vid_filter = (
            speaker_vid_ids if (speaker_vid_ids and len(speaker_vid_ids) <= 500) else vid_filter
        )

        def _run_ai_fts():
            res = search_sqlite_fts(clean_phrases[:8], limit=40, video_ids=effective_ai_vid_filter, exact_only=True)
            if not res and effective_ai_vid_filter is not vid_filter:
                res = search_sqlite_fts(clean_phrases[:8], limit=40, video_ids=vid_filter, exact_only=True)
            return res

        def _run_multi_hyde_vector():
            if not (has_embed_provider and has_vec_backend):
                return []
            try:
                from backend.utils.youtube import generate_query_embeddings_batch
                vec_texts = list(dict.fromkeys([query] + hyde_quotes[:2]))[:3]
                embs = generate_query_embeddings_batch(vec_texts)
                if not embs:
                    return []
                # Query Pinecone in parallel for raw query + HyDE quotes
                with ThreadPoolExecutor(max_workers=len(embs)) as vpool:
                    futs = [vpool.submit(search_vector, emb, 18, effective_ai_vid_filter) for emb in embs[:3]]
                    all_lists = [f.result() for f in futs]
                # Interleave raw-query hits first, then HyDE hits so generic HyDE hits never drown out exact query hits
                merged_v = {}
                ordered_ids = []
                for rank in range(18):
                    for lst in all_lists:
                        if rank < len(lst):
                            item = lst[rank]
                            vid = item["video_id"]
                            if vid not in merged_v:
                                ordered_ids.append(vid)
                                merged_v[vid] = {
                                    "video_id": vid,
                                    "max_score": item["max_score"],
                                    "matches": list(item["matches"]),
                                }
                            else:
                                merged_v[vid]["max_score"] = max(merged_v[vid]["max_score"], item["max_score"]) + 3.0
                                seen_s = {round(m["start"], 1) for m in merged_v[vid]["matches"]}
                                for m in item["matches"]:
                                    if round(m["start"], 1) not in seen_s:
                                        seen_s.add(round(m["start"], 1))
                                        merged_v[vid]["matches"].append(m)
                return [merged_v[vid] for vid in ordered_ids][:15]
            except Exception as ve:
                logger.error(f"AI mode Multi-Query HyDE vector search failed: {ve}")
            return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_fts = pool.submit(_run_ai_fts)
            fut_vec = pool.submit(_run_multi_hyde_vector)
            ai_fts = fut_fts.result()
            ai_vec = fut_vec.result()

        # Merge candidates (boost videos found by title/metadata AND/OR FTS/Pinecone!)
        cand_map = {}
        speaker_vid_set = set(speaker_vid_ids) if speaker_vid_ids else set()

        # Inject direct title/speaker/venue matches first
        for th in ai_title_hits:
            vid = th["video_id"]
            meta = video_meta_map.get(vid, {})
            cand_map[vid] = {
                "video_id": vid,
                "title": th["title"],
                "description": meta.get("description") or "",
                "thumbnail": th["thumbnail"],
                "channel_handle": meta.get("channel_handle"),
                "channel_name": meta.get("channel_name"),
                "speaker_matched": bool(th.get("matched_speakers")) or (vid in speaker_vid_set),
                "title_matched": True,
                "title_score": float(th.get("title_score", 75.0)),
                "matched_title_terms": list(dict.fromkeys((th.get("matched_speakers") or []) + (th.get("matched_keywords") or []))),
                "matches": [],
                "_kinds": {"title"},
            }

        for source_list, kind in [(ai_fts, "fts"), (ai_vec, "semantic")]:
            for item in source_list:
                vid = item["video_id"]
                if channel_vid_set is not None and vid not in channel_vid_set:
                    continue
                if vid not in cand_map:
                    meta = video_meta_map.get(vid, {})
                    cand_map[vid] = {
                        "video_id": vid,
                        "title": meta.get("title") or None,
                        "description": meta.get("description") or "",
                        "thumbnail": meta.get("thumbnail") or f"https://img.youtube.com/vi/{vid}/mqdefault.jpg",
                        "channel_handle": meta.get("channel_handle"),
                        "channel_name": meta.get("channel_name"),
                        "speaker_matched": vid in speaker_vid_set,
                        "title_matched": False,
                        "title_score": 0.0,
                        "matched_title_terms": [],
                        "matches": [],
                        "_kinds": {kind},
                    }
                else:
                    cand_map[vid]["_kinds"].add(kind)
                existing_st = {round(m["start"], 1) for m in cand_map[vid]["matches"]}
                for m in item["matches"]:
                    rs = round(m["start"], 1)
                    if rs not in existing_st:
                        existing_st.add(rs)
                        cand_map[vid]["matches"].append({
                            **m,
                            "match_type": "semantic" if kind == "semantic" else "fuzzy",
                            "score": round(float(m.get("score", 85.0)), 1),
                        })

        # Build balanced top-18 pool for AI Reranker:
        # Combine multi-source hybrids + top title/venue/speaker matches + top Pinecone semantic hits + top FTS hits
        title_vids = [item["video_id"] for item in ai_title_hits]
        vec_vids = [item["video_id"] for item in ai_vec]
        fts_vids = [item["video_id"] for item in ai_fts]
        top_pool_ids = []
        seen_pool = set()

        # 1. Hybrid hits (found by 2+ sources, e.g., title + semantic/FTS or FTS + semantic) go first
        for vid in title_vids + vec_vids:
            if vid in cand_map and len(cand_map[vid].get("_kinds", ())) > 1 and vid not in seen_pool:
                top_pool_ids.append(vid)
                seen_pool.add(vid)
        # 2. Strong direct video title/speaker/venue matches (only high-confidence title_score >= 55, max 5 slots
        #    so weak single-speaker title hits never crowd out Pinecone semantic or FTS content hits!)
        title_added = 0
        for vid in title_vids:
            if title_added >= 5 or len(top_pool_ids) >= 9:
                break
            if vid in cand_map and cand_map[vid].get("title_score", 0.0) >= 55.0 and vid not in seen_pool:
                top_pool_ids.append(vid)
                seen_pool.add(vid)
                title_added += 1
        # 3. Top Pinecone semantic hits (reserve strong presence up to 14 total)
        for vid in vec_vids:
            if len(top_pool_ids) >= 14:
                break
            if vid in cand_map and vid not in seen_pool:
                top_pool_ids.append(vid)
                seen_pool.add(vid)
        # 4. Top FTS hits (fill up to 18 total)
        for vid in fts_vids:
            if len(top_pool_ids) >= 18:
                break
            if vid in cand_map and vid not in seen_pool:
                top_pool_ids.append(vid)
                seen_pool.add(vid)
        # 5. Any remaining title hits if pool still has room
        for vid in title_vids:
            if len(top_pool_ids) >= 18:
                break
            if vid in cand_map and vid not in seen_pool:
                top_pool_ids.append(vid)
                seen_pool.add(vid)
        # Append any remaining candidates
        for vid in cand_map:
            if vid not in seen_pool:
                top_pool_ids.append(vid)
                seen_pool.add(vid)

        candidates = [cand_map[vid] for vid in top_pool_ids]

        # Sort each candidate's matches by relevance to query/resolved terms BEFORE fetching context & reranking
        # (prevents generic 00:00 intro hits from hiding the exact 12:30 passage from Gemini!)
        key_check_terms = [
            normalize_text(t) for t in (resolved_terms + clean_phrases)
            if len(normalize_text(t)) >= 3
        ][:12]
        for c in candidates:
            if c.get("matches"):
                def _match_rank(m):
                    m_norm = normalize_text(m.get("text", ""))
                    term_hits = sum(1 for kt in key_check_terms if kt in m_norm)
                    return (term_hits, float(m.get("score", 70.0)))
                c["matches"].sort(key=_match_rank, reverse=True)

        # Step 3: Fetch ±35s surrounding context for top 2 matches of top 12 candidates
        context_map = {}
        try:
            from backend.utils.search_db import fetch_batch_surrounding_context
            ctx_items = []
            for c in candidates[:12]:
                for m in (c.get("matches") or [])[:2]:
                    ctx_items.append({"video_id": c["video_id"], "start": m["start"], "text": m.get("text", "")})
            if ctx_items:
                context_map = fetch_batch_surrounding_context(ctx_items, window_seconds=35)
        except Exception as ce:
            logger.warning(f"AI mode context fetch skipped: {ce}")

        # AI Reranking & Verification with both title/metadata & surrounding context (top 18 candidates)
        rerank_map = rerank_candidates_ai(query, candidates[:18], gemini_key, context_map=context_map)

        verified_results = []
        secondary_results = []
        for c in candidates:
            vid = c["video_id"]
            if _is_excluded(c.get("title") or "", c.get("matches") or []):
                continue
            rr = rerank_map.get(vid)
            meta = video_meta_map.get(vid, {})
            # Keep matches in relevance order (most relevant timestamp FIRST, never truncated by 00:00 intro hits!)
            best_raw = max(
                [float(m.get("score", 70.0)) for m in c["matches"]] + ([c["title_score"]] if c.get("title_matched") else []),
                default=70.0,
            )
            is_title_hit = bool(c.get("title_matched") or c.get("speaker_matched"))
            has_transcript_hits = len(c["matches"]) > 0
            r_type = "both" if (is_title_hit and has_transcript_hits) else ("title" if is_title_hit else "transcript")
            if rr:
                score = float(rr["relevance"])
                verified_results.append({
                    "video_id": vid,
                    "title": c["title"],
                    "thumbnail": c["thumbnail"],
                    "published_at": meta.get("published_at") or None,
                    "channel_handle": c.get("channel_handle"),
                    "channel_name": c.get("channel_name"),
                    "title_matched": is_title_hit,
                    "result_type": r_type,
                    "ai_reason": rr["reason"],
                    "match_count": len(c["matches"]),
                    "max_score": round(score, 1),
                    "best_score": round(score, 1),
                    "matches": c["matches"][:8],
                })
            else:
                # Drop unverified weak speaker-only title hits (0 transcript hits & title_score < 55)
                # so unrelated clips like "คุตบะฮ์นิกะห์ | อ.ยูนุส" never pollute topic searches!
                if not has_transcript_hits and c.get("title_score", 0.0) < 55.0:
                    continue
                # Keep unverified high-confidence title/FTS/Pinecone hits below AI-verified ones
                score = min(78.0, best_raw * 0.85)
                secondary_results.append({
                    "video_id": vid,
                    "title": c["title"],
                    "thumbnail": c["thumbnail"],
                    "published_at": meta.get("published_at") or None,
                    "channel_handle": c.get("channel_handle"),
                    "channel_name": c.get("channel_name"),
                    "title_matched": is_title_hit,
                    "result_type": r_type,
                    "ai_reason": None,
                    "match_count": len(c["matches"]),
                    "max_score": round(score, 1),
                    "best_score": round(score, 1),
                    "matches": c["matches"][:5],
                })

        verified_results.sort(key=lambda x: x["max_score"], reverse=True)
        secondary_results.sort(key=lambda x: x["max_score"], reverse=True)
        # Keep AI-verified top clips FIRST, followed by remaining candidate clips (paginated via "ดูคลิปเพิ่มเติม")
        # so users who can't remember exact details can still browse past #15 and see all related series playlists!
        final_results = (verified_results + secondary_results)[:75]
        logger.info(f"AI Search complete: '{query}' — {len(verified_results)} AI-verified + {len(final_results) - len(verified_results)} secondary videos returned.")
        suggestion = recommend_search_mode(query, "ai", len(final_results))
        ai_payload = {
            "query": query,
            "mode": "ai",
            "ai_hint": ai_hint,
            "expanded_queries": list(dict.fromkeys(speaker_kws + title_kws + resolved_terms + search_phrases))[:10],
            "refine_suggestions": refine_suggestions[:4],
            "related_playlists": _compute_related_playlists(final_results, channel_name),
            "suggested_mode": suggestion["suggested_mode"],
            "suggested_reason": suggestion["suggested_reason"],
            "result_counts": {
                "all": len(final_results),
                "title": sum(1 for r in final_results if r.get("title_matched")),
                "transcript": sum(1 for r in final_results if len(r.get("matches") or []) > 0),
            },
            "results": final_results,
        }
        if final_results:
            _search_cache_set(cache_key, ai_payload)
        return jsonify(_paginate_payload(ai_payload)), 200

    # Cross-script Thai <-> Arabic exact equivalents (without noisy English auto-CC)
    cross_script_terms = get_local_synonyms(query, include_english=False)
    # Include Thai trailing -ี <-> -ีย์ spelling variant (e.g. ซูฟี <-> ซูฟีย์)
    if query.endswith("ีย์") and len(query) >= 4 and query[:-2] not in cross_script_terms:
        cross_script_terms.append(query[:-2])
    elif query.endswith("ี") and not query.endswith("ีย์") and len(query) >= 3 and (query + "ย์") not in cross_script_terms:
        cross_script_terms.append(query + "ย์")

    # Split unspaced Thai compound queries (e.g. "หนังสือในการทำความเข้าใจต่อแนวทางซูฟีย์")
    # Build clean 2-word AND pairs using distinctive topic tokens so FTS5 requires the actual topic
    # (e.g. "หนังสือ" AND "ซูฟีย์"), NEVER a single generic word alone!
    compound_tokens = split_thai_compound_query(query)
    is_sentence_query = len(query) >= 18 or len(compound_tokens) >= 4
    generic_filler = {
        "หนังสือ", "ตำรา", "แนวทาง", "เรื่อง", "หลักการ", "การ", "ความ", "ของ", "และ",
        "กับ", "ใน", "ที่", "เวลา", "ต่อ", "เพื่อ", "ให้", "ได้", "เป็น", "มี", "จะ",
    }
    distinctive_tokens = [
        t for t in compound_tokens
        if t not in generic_filler
        and not any(t.startswith(p) for p in ("ในการ", "เพื่อ", "เกี่ยว", "ทำไม", "อย่าง"))
        and len(t) >= 3
    ]
    if mode == "smart" and len(compound_tokens) >= 2:
        if len(compound_tokens) <= 3:
            spaced_phrase = " ".join(compound_tokens)
            if spaced_phrase not in cross_script_terms:
                cross_script_terms.append(spaced_phrase)
        # Pair a context word (e.g. หนังสือ/แนวทาง) with the distinctive topic (e.g. ซูฟีย์) as an AND phrase
        if distinctive_tokens:
            main_topic = distinctive_tokens[-1]
            for anchor in compound_tokens:
                if anchor != main_topic and anchor in ("หนังสือ", "ตำรา", "แนวทาง", "หลักการ", "ประวัติศาสตร์", "เวลาละหมาด", "ละหมาด"):
                    pair = f"{anchor} {main_topic}"
                    if pair not in cross_script_terms:
                        cross_script_terms.append(pair)
                    break
            if len(distinctive_tokens) >= 2:
                pair2 = f"{distinctive_tokens[0]} {distinctive_tokens[-1]}"
                if pair2 not in cross_script_terms:
                    cross_script_terms.append(pair2)

    # If the user typed Arabic script not in our local dictionary, ask Gemini for exact Thai transliterations
    if has_arabic(query) and len(cross_script_terms) <= 2 and Config.GEMINI_API_KEY:
        ai_cross = expand_query_ai(query, Config.GEMINI_API_KEY)
        seen_n = {normalize_text(t) for t in cross_script_terms if normalize_text(t)}
        for t in ai_cross:
            tn = normalize_text(t)
            if tn and tn not in seen_n:
                seen_n.add(tn)
                cross_script_terms.append(t)

    exact_norms = {normalize_text(t) for t in cross_script_terms if normalize_text(t)}

    # Step 1-3: In "smart" mode, run Pinecone semantic search IN PARALLEL with FTS (saves 4-6s!)
    from concurrent.futures import ThreadPoolExecutor
    expanded_queries = list(cross_script_terms)
    synonym_results = []
    vector_results = []

    has_embed_provider = bool((os.environ.get("CLOUDFLARE_ACCOUNT_ID") and os.environ.get("CLOUDFLARE_API_TOKEN")) or Config.GEMINI_API_KEY)
    has_vec_backend = bool((os.environ.get("PINECONE_HOST") and os.environ.get("PINECONE_API_KEY")) or (os.environ.get("TURSO_DATABASE_URL") and "turso.io" in os.environ.get("TURSO_DATABASE_URL", "")))

    def _run_primary_fts():
        # GROUP BY video_id finds ALL matching videos across the entire channel in 1 fast query!
        res = search_sqlite_fts_grouped(cross_script_terms, video_ids=vid_filter, exact_only=True)
        if not res:
            res = search_sqlite_fts_grouped(cross_script_terms, video_ids=vid_filter, exact_only=False)
        return res

    def _run_smart_vector():
        try:
            from backend.utils.youtube import generate_query_embedding
            q_emb = generate_query_embedding(query)
            if q_emb:
                return search_vector(q_emb, limit=35, video_ids=vid_filter)
        except Exception as ve:
            logger.error(f"Vector search failed: {ve}")
        return []

    if mode == "smart" and has_embed_provider and has_vec_backend:
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_fts = pool.submit(_run_primary_fts)
            fut_vec = pool.submit(_run_smart_vector)
            primary_results = fut_fts.result()
            vector_results = fut_vec.result()
    else:
        primary_results = _run_primary_fts()

    logger.info(f"Search [{mode}]: '{query}' -> primary={len(primary_results)}, vector={len(vector_results)}")

    # Step 4: Deterministic precision scoring (exact > normalized > synonym > semantic, plus title & frequency boost)
    merged = {}

    import re as _re_sc
    def _strip_thai_marks(s: str) -> str:
        return _re_sc.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", normalize_text(s)).strip()
    loose_query_tokens = [t for t in _strip_thai_marks(query).split() if len(t) >= 4]
    compound_norm_tokens = [normalize_text(t) for t in compound_tokens if len(normalize_text(t)) >= 2]
    distinctive_norm_tokens = [normalize_text(t) for t in distinctive_tokens if len(normalize_text(t)) >= 2]

    def classify_and_add(source_results, source_kind):
        for item in source_results:
            vid = item["video_id"]
            if channel_vid_set is not None and vid not in channel_vid_set:
                continue
            if vid not in merged:
                merged[vid] = {
                    "video_id": vid,
                    "matches": [],
                    "exact_hits": 0,
                    "norm_hits": 0,
                    "hit_count": int(item.get("hit_count") or len(item.get("matches") or [])),
                    "best_match_score": 0.0,
                    "sources": {source_kind},
                }
            else:
                merged[vid]["hit_count"] = max(merged[vid]["hit_count"], int(item.get("hit_count") or 0))
                merged[vid].setdefault("sources", set()).add(source_kind)

            existing_starts = {round(m["start"], 1) for m in merged[vid]["matches"]}
            for match in item["matches"]:
                rounded_start = round(match["start"], 1)
                if rounded_start in existing_starts:
                    continue

                seg_text = match.get("text", "")
                seg_lower = seg_text.lower()
                seg_norm = normalize_text(seg_text)
                seg_stripped = _strip_thai_marks(seg_text)

                if raw_lower in seg_lower:
                    m_type = "exact"
                    m_score = 100.0
                    merged[vid]["exact_hits"] += 1
                elif norm_query and norm_query in seg_norm:
                    m_type = "partial"
                    m_score = 94.0
                    merged[vid]["norm_hits"] += 1
                elif (
                    len(compound_norm_tokens) >= 2
                    and sum(1 for ct in compound_norm_tokens if ct in seg_norm) >= 2
                    and (not distinctive_norm_tokens or any(dt in seg_norm for dt in distinctive_norm_tokens))
                ):
                    m_type = "partial"
                    m_score = 96.0
                    merged[vid]["norm_hits"] += 1
                elif any(en in seg_norm for en in exact_norms):
                    m_type = "partial"
                    m_score = 90.0
                    merged[vid]["norm_hits"] += 1
                elif loose_query_tokens and all(tok in seg_stripped for tok in loose_query_tokens):
                    m_type = "partial"
                    m_score = 88.0
                    merged[vid]["norm_hits"] += 1
                elif mode == "exact":
                    # In strict exact mode, drop false trigram collisions (e.g. รบา inside รัฐบาล)
                    continue
                elif source_kind == "semantic":
                    m_type = "semantic"
                    # For sentence/topic queries in smart mode, let strong Pinecone semantic hits rank at the top!
                    raw_sem = float(match.get("score", 75.0))
                    m_score = min(96.0, raw_sem + 8.0) if is_sentence_query else min(85.0, raw_sem)
                else:
                    m_type = "fuzzy"
                    m_score = 78.0

                existing_starts.add(rounded_start)
                merged[vid]["matches"].append({
                    **match,
                    "match_type": m_type,
                    "score": round(m_score, 1),
                })
                if m_score > merged[vid]["best_match_score"]:
                    merged[vid]["best_match_score"] = m_score

    classify_and_add(primary_results, "primary")
    classify_and_add(synonym_results, "synonym")
    classify_and_add(vector_results, "semantic")

    # Also include videos whose titles match the query directly (even with 0 transcript hits)
    if video_meta_map:
        vid_filter_set = set(vid_filter) if vid_filter else None
        for vid, meta in video_meta_map.items():
            if vid in merged:
                continue
            if vid_filter_set is not None and vid not in vid_filter_set:
                continue
            title = meta.get("title") or ""
            if not title:
                continue
            title_norm = normalize_text(title)
            if (
                raw_lower in title.lower()
                or (norm_query and norm_query in title_norm)
                or any(en in title_norm for en in exact_norms)
            ):
                merged[vid] = {
                    "video_id": vid,
                    "matches": [],
                    "exact_hits": 0,
                    "norm_hits": 0,
                    "hit_count": 0,
                    "best_match_score": 82.0,
                    "title_only": True,
                }

    # Build final ranked list across ALL matching videos (paginated on output)
    results = []
    for vid, entry in merged.items():
        if not entry["matches"] and not entry.get("title_only"):
            continue

        entry["matches"].sort(key=lambda m: (-m["score"], m["start"]))
        total_clip_hits = max(entry["hit_count"], len(entry["matches"]))

        meta = video_meta_map.get(vid, {})
        title = meta.get("title", "")
        if _is_excluded(title, entry["matches"]):
            continue
        title_norm = normalize_text(title) if title else ""
        title_matched = bool(
            title and (
                raw_lower in title.lower()
                or (norm_query and norm_query in title_norm)
                or any(en in title_norm for en in exact_norms)
            )
        )

        is_hybrid = ("primary" in (entry.get("sources") or set())) and ("semantic" in (entry.get("sources") or set()))
        rank_score = (
            entry["best_match_score"]
            + (18.0 if title_matched else 0.0)
            + (12.0 if is_hybrid else 0.0)
            + min(15.0, total_clip_hits * 1.5)
        )

        has_transcript_hits = len(entry["matches"]) > 0
        r_type = "both" if (title_matched and has_transcript_hits) else ("title" if title_matched else "transcript")
        results.append({
            "video_id": vid,
            "title": title or None,
            "thumbnail": meta.get("thumbnail") or f"https://img.youtube.com/vi/{vid}/mqdefault.jpg",
            "published_at": meta.get("published_at") or None,
            "channel_handle": meta.get("channel_handle"),
            "channel_name": meta.get("channel_name"),
            "title_matched": title_matched,
            "result_type": r_type,
            "match_count": total_clip_hits,
            "max_score": round(min(100.0, entry["best_match_score"]), 1),
            "best_score": round(min(100.0, entry["best_match_score"]), 1),
            "_rank_score": rank_score,
            "matches": entry["matches"][:5],
        })

    results.sort(key=lambda x: x["_rank_score"], reverse=True)
    for r in results:
        r.pop("_rank_score", None)

    logger.info(f"Search complete [{mode}]: '{query}' — {len(results)} total videos matched (page {page}/{page_size}).")
    suggestion = recommend_search_mode(query, mode, len(results))
    resp_payload = {
        "query": query,
        "mode": mode,
        "expanded_queries": expanded_queries,
        "related_playlists": _compute_related_playlists(results, channel_name),
        "suggested_mode": suggestion["suggested_mode"],
        "suggested_reason": suggestion["suggested_reason"],
        "result_counts": {
            "all": len(results),
            "title": sum(1 for r in results if r.get("title_matched")),
            "transcript": sum(1 for r in results if len(r.get("matches") or []) > 0),
        },
        "results": results,
    }
    if results:
        _search_cache_set(cache_key, resp_payload)
    return jsonify(_paginate_payload(resp_payload)), 200


@app.route("/api/video-matches", methods=["POST"])
@limiter.limit("60 per minute")
def video_matches():
    """Lazy-load ALL matching timestamps inside a single video on user click."""
    from backend.utils.search import get_local_synonyms
    from backend.utils.search_db import fetch_video_keyword_matches

    data = request.get_json() or {}
    video_id = sanitize_input(data.get("video_id", ""))
    query = sanitize_input(data.get("query", ""))
    expanded = data.get("expanded_queries") or []
    if not video_id or not query:
        return jsonify({"error": "video_id and query are required"}), 400

    terms = list(dict.fromkeys([query] + [str(x) for x in expanded if x] + get_local_synonyms(query, include_english=False)))
    matches = fetch_video_keyword_matches(video_id, terms, limit=80)
    return jsonify({"video_id": video_id, "match_count": len(matches), "matches": matches}), 200


@app.route("/api/summarize-video", methods=["POST"])
@limiter.limit("10 per minute")
def summarize_video():
    """
    Summarize a video transcript using AI into 3 bullet points.
    """
    data = request.get_json() or {}
    video_id = sanitize_input(data.get("video_id", ""))
    
    if not video_id:
        raise ValueError("video_id parameter is required")
        
    try:
        # Check cache & DB first before attempting live YouTube fetch
        transcript = None
        cached_transcripts = load_all_transcripts()
        if video_id in cached_transcripts:
            transcript = cached_transcripts[video_id]
        if not transcript:
            transcript = youtube_client.db_manager.get_document("transcripts", video_id)
        if not transcript:
            from backend.utils.search_db import fetch_full_transcript
            transcript = fetch_full_transcript(video_id)
        if not transcript:
            transcript = youtube_client.fetch_video_transcript(video_id)
        if not transcript:
            return jsonify({"error": "ไม่พบสคริปต์สำหรับวิดีโอนี้"}), 404
            
        full_text = " ".join([line.get("text", "") for line in transcript])
        
        # Safe limit to keep within prompt sizes
        if len(full_text) > 40000:
            full_text = full_text[:40000] + "... (เนื้อหามีการตัดทอนเพื่อการสรุป)"
            
        prompt = [
            {
                "role": "system", 
                "content": "คุณคือผู้เชี่ยวชาญด้านอิสลามศึกษาและ AI อัจฉริยะ ทำหน้าที่สรุปเนื้อหาจากซับไตเติ้ลวิดีโอการบรรยายศาสนาเป็นภาษาไทยแบบกระชับ 3 หัวข้อหลัก (Bullet points) เท่านั้น แต่ละหัวข้อย่อยควรครอบคลุมใจความสำคัญ ลึกซึ้ง และตรงตามหลักการศาสนา ใช้ภาษาที่เข้าใจง่ายและสละสลวย"
            },
            {
                "role": "user", 
                "content": f"กรุณาสรุปเนื้อหาวิดีโอนี้จากซับไตเติ้ลบรรยาย:\n\n{full_text}"
            }
        ]
        
        from backend.utils.llm import generate_completion
        summary = generate_completion(prompt, temperature=0.3)
        return jsonify({
            "video_id": video_id,
            "summary": summary
        }), 200
    except Exception as e:
        logger.error(f"Error summarizing video {video_id}: {str(e)}")
        return jsonify({"error": "การสรุปวิดีโอล้มเหลว กรุณาลองใหม่อีกครั้ง"}), 500


@app.route("/api/format-book-draft", methods=["POST"])
@limiter.limit("20 per minute")
def format_book_draft():
    """
    Return a pre-polished book draft from Turso DB if available,
    or generate one with AI and save it to Turso DB for future instant proofreading.
    """
    from backend.utils.search_db import get_book_draft, save_book_draft, fetch_full_transcript

    data = request.get_json() or {}
    video_id = sanitize_input(data.get("video_id", ""))
    video_title = sanitize_input(data.get("title", ""))
    style = sanitize_input(data.get("style", "book")).lower()  # "book" or "clean_transcript"
    force = bool(data.get("force", False))

    if not video_id:
        raise ValueError("video_id parameter is required")

    try:
        # 1. Return already-polished draft instantly if present and not forcing regeneration
        if not force:
            existing = get_book_draft(video_id)
            if existing and existing.get("draft_text") and (existing.get("style") == style or existing.get("status") == "reviewed"):
                return jsonify({
                    "video_id": video_id,
                    "style": existing.get("style", style),
                    "status": existing.get("status", "draft"),
                    "cached": True,
                    "truncated": False,
                    "draft": existing["draft_text"],
                }), 200

        transcript = None
        cached_transcripts = load_all_transcripts()
        if video_id in cached_transcripts:
            transcript = cached_transcripts[video_id]
        if not transcript:
            transcript = youtube_client.db_manager.get_document("transcripts", video_id)
        if not transcript:
            transcript = fetch_full_transcript(video_id)
        if not transcript:
            return jsonify({"error": "ไม่พบสคริปต์สำหรับวิดีโอนี้ในฐานข้อมูล"}), 404

        full_text = " ".join([(line.get("text") or "").strip() for line in transcript if (line.get("text") or "").strip()])
        truncated = False
        # Full-length unabridged chunk-by-chunk book formatting (no 45,000-char truncation, no summarizing)
        from backend.utils.book_formatter import format_full_book_draft
        draft = format_full_book_draft(
            title=video_title or video_id,
            full_text=full_text,
            style=style,
            chunk_chars=6500,
            max_chunk_workers=4,
        )

        # Save to Turso DB so next open is instant
        save_book_draft(video_id, video_title or video_id, draft, style=style, status="draft")

        return jsonify({
            "video_id": video_id,
            "style": style,
            "status": "draft",
            "cached": False,
            "truncated": False,
            "draft": draft,
        }), 200
    except Exception as e:
        logger.error(f"Error formatting book draft for {video_id}: {str(e)}")
        return jsonify({"error": "การเรียบเรียงต้นฉบับล้มเหลว กรุณาลองใหม่อีกครั้ง"}), 500


@app.route("/api/save-book-draft", methods=["POST"])
@limiter.limit("30 per minute")
def save_edited_book_draft():
    """Save user's proofread/edited book draft back to Turso DB."""
    from backend.utils.search_db import save_book_draft

    data = request.get_json() or {}
    video_id = sanitize_input(data.get("video_id", ""))
    title = sanitize_input(data.get("title", ""))
    draft_text = (data.get("draft") or "").strip()
    style = sanitize_input(data.get("style", "book")).lower()
    status = sanitize_input(data.get("status", "reviewed")).lower()

    if not video_id or not draft_text:
        return jsonify({"error": "กรุณาระบุ video_id และข้อความต้นฉบับ"}), 400

    ok = save_book_draft(video_id, title or video_id, draft_text, style=style, status=status)
    if not ok:
        return jsonify({"error": "ไม่สามารถบันทึกต้นฉบับลงฐานข้อมูลได้"}), 500

    return jsonify({"video_id": video_id, "status": status, "saved": True}), 200


@app.route("/api/bulk-index", methods=["POST"])
def bulk_index():
    """
    Pre-indexes transcripts for a list of video IDs into Firebase/local cache.
    ใช้สำหรับ batch ดึง transcript ล่วงหน้า ก่อนที่ผู้ใช้จะค้นหา
    เพื่อให้การค้นหาในอนาคตครอบคลุมทุกคลิปและเร็วขึ้น
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or auth_header != f"Bearer {Config.ADMIN_SECRET}":
        return jsonify({"error": "Unauthorized. Invalid Admin Token."}), 401

    if Config.IS_VERCEL:
        return jsonify({"error": "Bulk indexing is not supported on Vercel (timeout limit). Run locally."}), 400

    data = request.get_json() or {}
    video_ids = data.get("video_ids", [])
    channel_name = sanitize_input(data.get("channel_name", ""))

    # ถ้าไม่ส่ง video_ids แต่ส่ง channel_name ให้ดึง video list จาก channel นั้น
    if not video_ids and channel_name:
        try:
            videos = youtube_client.fetch_channel_videos(channel_name, limit=5000)
            video_ids = [v["id"] for v in videos]
            logger.info(f"Bulk index: resolved {len(video_ids)} videos from channel '{channel_name}'")
        except Exception as e:
            raise ValueError(f"Could not fetch channel videos for '{channel_name}': {str(e)}")

    if not video_ids:
        raise ValueError("video_ids หรือ channel_name is required")

    # จำกัด batch ไว้ที่ 500 ต่อครั้ง
    video_ids = video_ids[:500]
    indexed = []
    already_cached = []
    failed = []

    for vid in video_ids:
        vid = sanitize_input(vid)
        if not vid:
            continue
        try:
            existing = youtube_client.db_manager.get_document("transcripts", vid)
            if existing:
                already_cached.append(vid)
                continue
            transcript = youtube_client.fetch_video_transcript(vid)
            if transcript:
                indexed.append(vid)
            else:
                failed.append(vid)
        except Exception as e:
            logger.warning(f"bulk_index: failed for {vid}: {str(e)}")
            failed.append(vid)

    logger.info(
        f"Bulk index done: {len(indexed)} indexed, "
        f"{len(already_cached)} already cached, {len(failed)} failed."
    )
    return jsonify({
        "indexed": indexed,
        "already_cached": already_cached,
        "failed": failed,
        "summary": {
            "total": len(video_ids),
            "indexed": len(indexed),
            "already_cached": len(already_cached),
            "failed": len(failed)
        }
    }), 200


@app.route("/api/bulk-sync-cc", methods=["POST"])
def bulk_sync_cc():
    """
    Fast sync of native YouTube CCs. Skips videos that already exist in DB.
    Uses youtube-transcript-api and bulk Turso inserts.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or auth_header != f"Bearer {Config.ADMIN_SECRET}":
        return jsonify({
            "error": "รหัสผ่าน Admin ไม่ถูกต้อง (กรุณาตรวจสอบตัวแปร ADMIN_SECRET ใน Vercel Settings)"
        }), 401

    data = request.get_json() or {}
    video_ids = data.get("video_ids", [])
    
    if not video_ids:
        return jsonify({"error": "video_ids is required"}), 400
        
    try:
        from backend.utils.search_db import get_db_stats
        from backend.utils.youtube import YouTubeTranscriptApi, save_transcript_to_sqlite
        
        # Get existing transcribed IDs to skip
        stats = get_db_stats()
        existing_ids = set(stats.get("transcribed_ids") or [])
        
        success = 0
        failed = 0
        skipped = 0
        
        # Limit to 5 per request to prevent Vercel 10s timeout
        video_ids = video_ids[:5]
        
        for vid in video_ids:
            if vid in existing_ids:
                skipped += 1
                continue
                
            transcript = None
            try:
                raw_transcript = YouTubeTranscriptApi.get_transcript(vid, languages=['th', 'th-TH', 'en'])
                transcript = [
                    {
                        "text": s["text"] if isinstance(s, dict) else s.text,
                        "start": s["start"] if isinstance(s, dict) else s.start,
                        "duration": s["duration"] if isinstance(s, dict) else s.duration,
                    }
                    for s in raw_transcript
                ]
            except Exception as e:
                logger.info(f"Direct CC fetch failed for {vid}: {str(e)}")
                # Fallback to public transcript API when Vercel IP is blocked by YouTube
                try:
                    transcript = youtube_client._fetch_via_public_api(vid)
                except Exception as pub_e:
                    logger.info(f"Public API CC fetch failed for {vid}: {str(pub_e)}")

            if transcript:
                save_transcript_to_sqlite(vid, transcript)
                success += 1
            else:
                failed += 1

        if success > 0:
            get_db_stats(force_refresh=True)
                
        return jsonify({
            "success": success,
            "failed": failed,
            "skipped": skipped,
            "processed": len(video_ids)
        }), 200
    except Exception as e:
        logger.error(f"Bulk CC Sync error: {str(e)}")
        return jsonify({"error": str(e)}), 500

@app.route("/api/debug/cache", methods=["GET"])
def debug_cache():
    import os
    import sys
    cache_path = os.path.join(app.config["CACHE_DIR"], "transcripts")
    files = []
    if os.path.exists(cache_path):
        files = os.listdir(cache_path)
    return jsonify({
        "cache_path": cache_path,
        "exists": os.path.exists(cache_path),
        "files_count": len(files),
        "files_sample": files[:10],
        "sys_path": sys.path
    }), 200

@app.route("/api/chat", methods=["POST"])
@limiter.limit("15 per minute")
def chat():
    from backend.utils.llm import generate_completion
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No JSON data provided"}), 400
            
        messages = data.get("messages", [])
        if not messages:
            return jsonify({"error": "Messages array is required"}), 400
            
        # Sanitize messages list to prevent prompt injection and system instruction spoofing
        sanitized_messages = []
        for msg in messages:
            role = msg.get("role")
            content = msg.get("content", "")
            if not content or not isinstance(content, str):
                continue
            if role in ["user", "assistant"]:
                sanitized_messages.append({"role": role, "content": content})
            else:
                logger.warning(f"Filtered out suspicious message with role '{role}' from chat request.")
        
        if not sanitized_messages:
            return jsonify({"error": "Valid messages are required"}), 400
            
        # Get the latest user question
        last_message = next((m["content"] for m in reversed(sanitized_messages) if m["role"] == "user"), None)
        if not last_message:
            return jsonify({"error": "No user message found"}), 400

        # Optional: Channel filter
        channel_name = sanitize_input(data.get("channel_name", ""))

        # Start of streaming response
        from flask import Response, stream_with_context
        import json
        
        def generate():
            from backend.utils.llm import generate_completion
            from backend.utils.search_db import search_sqlite_fts, fetch_batch_surrounding_context
            
            try:
                # Step 1: Extract keywords
                yield f"data: {json.dumps({'type': 'status', 'message': 'กำลังวิเคราะห์คำถาม...'}, ensure_ascii=False)}\n\n"
                
                extraction_prompt = [
                    {"role": "system", "content": (
                        "You are a search query extractor for Thai Islamic lecture transcripts. "
                        "Extract 2 to 3 specific topical keywords or scholar names from the user's question. "
                        "Preserve specific names (e.g. อิบนุตัยมียะ, อัลบานี) and key topics (e.g. เวลาละหมาด). "
                        "Exclude generic filler words (e.g. คือ, อะไร, ทำไม, ใน, อิสลาม, ศาสนา, มุสลิม, ความสำคัญ, วิธี, อย่างไร, ที่, เปรียบเทียบ, เรื่อง, ของ, เกี่ยวกับ). "
                        "Return ONLY the keywords separated by spaces. "
                        "Example: 'อิบนุตัยมียะ ที่เปรียบเทียบเรื่องเวลาละหมาด' -> 'อิบนุตัยมียะ เวลาละหมาด'"
                    )},
                    {"role": "user", "content": last_message}
                ]
                
                try:
                    llm_response = generate_completion(extraction_prompt, stream=False)
                    if llm_response and llm_response.strip():
                        keywords = llm_response.strip()
                        logger.info(f"LLM extracted keywords: {keywords}")
                    else:
                        keywords = last_message
                except Exception as e:
                    logger.error(f"LLM keyword extraction failed: {e}")
                    keywords = last_message
                    
                stopwords = [
                    "คือ", "อะไร", "ไหม", "ครับ", "ค่ะ", "ช่วยบอก", "หน่อย", "อยากรู้",
                    "เรื่อง", "ว่า", "ยังไง", "บ้าง", "ทำไม", "?", "ในคลิป", "อาจารย์",
                    "ที่", "เกี่ยวกับ", "เปรียบเทียบ", "ของ", "กับ", "และ", "พูดถึง", "กล่าวว่า"
                ]
                for word in stopwords:
                    keywords = keywords.replace(word, " ")
                keywords = " ".join(keywords.split())
                
                # Step 2: Search transcripts (True Hybrid: FTS + Pinecone Vector IN PARALLEL!)
                yield f"data: {json.dumps({'type': 'status', 'message': 'กำลังวิเคราะห์ความหมายและค้นหา...'}, ensure_ascii=False)}\n\n"
                logger.info(f"RAG searching for keywords: {keywords}")

                from concurrent.futures import ThreadPoolExecutor

                def _chat_fts():
                    res = search_sqlite_fts(keywords, limit=5)
                    if not res:
                        words = [w for w in keywords.split() if len(w) > 2]
                        if words:
                            res = search_sqlite_fts(words, limit=5)
                            for item in res:
                                item["max_score"] = min(item["max_score"], 72.0)
                                for m in item["matches"]:
                                    m["score"] = min(m["score"], 72.0)
                    return res

                def _chat_vec():
                    has_embed_provider = bool((os.environ.get("CLOUDFLARE_ACCOUNT_ID") and os.environ.get("CLOUDFLARE_API_TOKEN")) or Config.GEMINI_API_KEY)
                    has_vec_backend = bool((os.environ.get("PINECONE_HOST") and os.environ.get("PINECONE_API_KEY")) or (os.environ.get("TURSO_DATABASE_URL") and "turso.io" in os.environ.get("TURSO_DATABASE_URL", "")))
                    if not (has_embed_provider and has_vec_backend):
                        return []
                    try:
                        from backend.utils.youtube import generate_query_embedding
                        from backend.utils.search_db import search_vector
                        q_emb = generate_query_embedding(last_message)
                        if q_emb:
                            raw_vec = search_vector(q_emb, limit=6)
                            return [r for r in raw_vec if r.get("max_score", 0) >= 65.0]
                    except Exception as ve:
                        logger.error(f"Vector search in chat failed: {ve}")
                    return []

                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_fts = pool.submit(_chat_fts)
                    fut_vec = pool.submit(_chat_vec)
                    fts_results = fut_fts.result()
                    vector_results = fut_vec.result()
                
                # Merge FTS and Vector (Hybrid) — boost clips found by BOTH
                merged_dict = {}
                def add_to_merged(source_results, source_name):
                    for item in source_results:
                        vid = item["video_id"]
                        if vid not in merged_dict:
                            merged_dict[vid] = dict(item)
                            merged_dict[vid]["matches"] = list(item["matches"])
                            merged_dict[vid]["_sources"] = {source_name}
                        else:
                            merged_dict[vid]["matches"].extend(item["matches"])
                            merged_dict[vid]["_sources"].add(source_name)
                            merged_dict[vid]["max_score"] = max(merged_dict[vid]["max_score"], item["max_score"]) + 12.0
                
                add_to_merged(fts_results, "fts")
                add_to_merged(vector_results, "vector")
                
                combined_results = list(merged_dict.values())
                for item in combined_results:
                    item.pop("_sources", None)
                combined_results.sort(key=lambda x: x["max_score"], reverse=True)
                top_matches = combined_results[:5]
                context_text = ""
                
                if top_matches:
                    yield f"data: {json.dumps({'type': 'status', 'message': 'กำลังอ่านซับไตเติ้ลจากคลิปที่เกี่ยวข้อง...'}, ensure_ascii=False)}\n\n"
                    context_items = []
                    for r in top_matches:
                        vid = r["video_id"]
                        for m in r["matches"][:2]:
                            context_items.append({"video_id": vid, "start": m["start"], "text": m["text"]})
                    
                    context_map = fetch_batch_surrounding_context(context_items, window_seconds=30)
                    
                    # Map video titles from frontend payload or cached channel map
                    video_list = data.get("videos", [])
                    if video_list:
                        video_title_map = {v.get("id"): v.get("title") for v in video_list}
                    else:
                        meta_map = _get_cached_video_meta_map(channel_name or "@AssabiqoonPublisher")
                        video_title_map = {vid_k: (m.get("title") if isinstance(m, dict) else None) for vid_k, m in meta_map.items()}
                    
                    context_text = "อ้างอิงจากข้อมูลซับไตเติ้ลในฐานข้อมูล:\n"
                    for r in top_matches:
                        vid = r["video_id"]
                        title = video_title_map.get(vid) or r.get("title") or f"วิดีโอ {vid}"
                        for m in r["matches"][:2]:
                            merged_text = context_map.get((vid, m["start"]), m["text"])
                            context_text += f"- ชื่อคลิป: \"{title}\" (นาทีที่ {m['timestamp']}): \"{merged_text}\"\n"
                else:
                    context_text = "ไม่มีข้อมูลในฐานข้อมูลที่ตรงกับคำถามนี้"
        
                # Step 3: Build the final prompt and call the LLM
                yield f"data: {json.dumps({'type': 'status', 'message': 'กำลังเรียบเรียงคำตอบ...'}, ensure_ascii=False)}\n\n"
                system_prompt = f"""คุณคือ 'ผู้ช่วย AI อัจฉริยะด้านอิสลามศึกษา' ที่มีความฉลาดระดับโลก เป็นมิตร คุยเก่ง และมีความรู้ลึกซึ้ง 
บุคลิกของคุณคือ: อบอุ่น เป็นธรรมชาติ ฉลาดหลักแหลม อธิบายเรื่องยากให้เห็นภาพง่ายๆ เหมือนเพื่อนที่รอบรู้หรือพี่ชายที่กำลังให้คำปรึกษา (สามารถใช้อีโมจิ 🌟💡✨ ได้ตามความเหมาะสมเพื่อให้ดูเป็นมนุษย์)

ข้อมูลจากคลังสมอง (วิดีโอของอาจารย์) ที่ค้นพบสำหรับคำถามนี้:
{context_text}

=== กฎเหล็กในการทำงานของคุณ ===
1. **การคัดกรองความเกี่ยวข้อง (สำคัญที่สุด! ห้ามตอบนอกเรื่องเด็ดขาด)**:
   - **ต้องตอบให้ตรงกับคำถามล่าสุดของผู้ใช้เสมอ!**
   - ก่อนหยิบข้อมูลจาก 'คลังสมอง' มาตอบ ให้ตรวจสอบก่อนว่าเนื้อหาซับไตเติ้ลนั้น **พูดถึงเรื่องเดียวกับคำถามของผู้ใช้จริงๆ หรือไม่**
   - หากซับไตเติ้ลที่ค้นมาเป็น **คนละเรื่องกับคำถาม** (เช่น ผู้ใช้ถามเรื่องเวลาละหมาดของอิบนุตัยมียะ แต่ซับไตเติ้ลพูดเรื่องลางร้ายหรือเรื่องอื่นที่ไม่เกี่ยว) **ห้ามหยิบคลิปที่ไม่เกี่ยวนั้นมาตอบหรืออ้างอิงเด็ดขาด!** ให้ถือว่าไม่พบคลิปที่ตรงประเด็น แล้วข้ามไปทำตามข้อ 2 แทน

2. **การผสมผสานข้อมูล (RAG) เมื่อคลิปตรงประเด็น**:
   - หากใน 'คลังสมอง' มีเนื้อหาที่ **ตรงกับคำถามจริงๆ** ให้อธิบายเนื้อหานั้นอย่างลื่นไหล และให้เครดิตแบบเนียนๆ เช่น "เรื่องนี้มีคำตอบชัดเจนเลยครับ ในคลิปที่ชื่อว่า [ชื่อคลิป] ช่วงนาทีที่ X:XX อาจารย์ได้อธิบายไว้ว่า..."
   - **ห้ามพิมพ์รหัสวิดีโอ (Video ID) ออกมาเด็ดขาด!** ให้เรียกชื่อคลิปตรงๆ ให้มนุษย์อ่านเข้าใจง่าย

3. **เมื่อคลังสมองไม่มีคลิปที่ตรงกับคำถาม**:
   - ห้ามตอบทื่อๆ ว่า "ไม่พบข้อมูล" และห้ามฝืนตอบเรื่องจากคลิปที่ไม่เกี่ยวข้อง!
   - ให้ใช้ความรู้หลักการอิสลามที่ถูกต้องตอบให้ **ตรงประเด็นคำถามของผู้ใช้** อย่างชัดเจนและละเอียด
   - จากนั้นบอกทิ้งท้ายแบบเนียนๆ ว่า "(ปล. ตอนนี้ผมยังหาคลิปของอาจารย์ที่พูดถึงประเด็นนี้แบบตรงๆ ไม่เจอ เลยขออธิบายจากหลักวิชาการให้ก่อนนะครับ 😊)"

4. **เทคนิคการคุยแบบมนุษย์ (Human-like)**:
   - ใช้คำเชื่อมที่ดูเป็นธรรมชาติ สุภาพ อ่านง่าย ไม่แข็งทื่อ
   - ห้ามใช้ Markdown แบบหัวข้อ (#) หรือตัวหนา (**) ที่ดูเป็นหุ่นยนต์ ให้ใช้วิธีเว้นวรรคและขึ้นบรรทัดใหม่ให้อ่านง่ายสบายตา

5. **ความถูกต้องทางศาสนา**:
   - ทุกคำตอบต้องอิงตามหลักการอิสลามที่ถูกต้อง ห้ามแต่งเติมหลักการหรือแต่งคำพูดของอุละมาอ์เองเด็ดขาด
"""
                
                final_messages = [{"role": "system", "content": system_prompt}]
                final_messages.extend(sanitized_messages[-5:])
                
                # First yield the context used so frontend can display it
                yield f"data: {json.dumps({'type': 'context', 'context_used': top_matches, 'keywords_searched': keywords}, ensure_ascii=False)}\n\n"
                
                # Then yield chunks of the answer
                answer_stream = generate_completion(final_messages, temperature=0.7, stream=True)
                for chunk in answer_stream:
                    if chunk:
                        yield f"data: {json.dumps({'type': 'chunk', 'content': chunk}, ensure_ascii=False)}\n\n"
                        
            except Exception as e:
                logger.error(f"Stream error: {e}")
                err_data = {"type": "chunk", "content": f"\n\n[ระบบขัดข้อง: เกิดข้อผิดพลาด กรุณาลองใหม่อีกครั้ง: {str(e)}]"}
                yield f"data: {json.dumps(err_data, ensure_ascii=False)}\n\n"
                
            # Finally send done
            yield f"data: [DONE]\n\n"
            
        return Response(stream_with_context(generate()), mimetype='text/event-stream')

    except Exception as e:
        logger.exception("Chat API Error")
        return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=Config.DEBUG)

