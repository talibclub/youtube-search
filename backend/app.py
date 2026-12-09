import os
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
    return jsonify(stats), 200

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

@app.route("/api/channel-videos", methods=["POST"])
def get_channel_videos():
    data = request.get_json() or {}
    channel_name = sanitize_input(data.get("channel_name", ""))
    
    if not channel_name:
        raise ValueError("channel_name parameter is required")
        
    try:
        try:
            limit = min(max(int(data.get("limit", 5000)), 1), 10000)
        except (TypeError, ValueError):
            limit = 5000
        videos = youtube_client.fetch_channel_videos(channel_name, limit=limit)
        return jsonify({"videos": videos}), 200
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
        cached_transcripts = load_all_transcripts()
        cached_transcript = cached_transcripts.get(video_id)
        if cached_transcript:
            transcript = check_and_convert_milliseconds(cached_transcript)
            return jsonify({"video_id": video_id, "transcript": transcript, "source": "cache"}), 200

        cached_transcript = youtube_client.db_manager.get_document("transcripts", video_id)
        if cached_transcript:
            transcript = check_and_convert_milliseconds(cached_transcript)
            return jsonify({"video_id": video_id, "transcript": transcript, "source": "document_cache"}), 200

        from backend.utils.search_db import fetch_full_transcript
        db_transcript = fetch_full_transcript(video_id)
        if db_transcript:
            transcript = check_and_convert_milliseconds(db_transcript)
            return jsonify({"video_id": video_id, "transcript": transcript, "source": "database"}), 200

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

@app.route("/api/search", methods=["POST"])
@limiter.limit("30 per minute")
def search():
    from backend.utils.search import (
        normalize_text,
        get_local_synonyms,
        has_arabic,
        expand_query_ai,
        analyze_vague_query_ai,
        rerank_candidates_ai,
    )
    from backend.utils.search_db import search_sqlite_fts, search_vector

    data = request.get_json() or {}
    video_ids = data.get("video_ids", [])
    query = sanitize_input(data.get("query", ""))
    mode = sanitize_input(data.get("mode", "exact")).lower()  # "exact", "smart", or "ai"
    channel_name = sanitize_input(data.get("channel_name", "")) or "@AssabiqoonPublisher"

    if not query:
        raise ValueError("query parameter is required")

    raw_lower = query.lower().strip()
    norm_query = normalize_text(query)
    vid_filter = video_ids if video_ids else None

    # Load video metadata map for title-aware boosting and speaker filtering
    video_meta_map = {}
    try:
        ch_videos = youtube_client.fetch_channel_videos(channel_name, limit=5000)
        if isinstance(ch_videos, list):
            for v in ch_videos:
                video_meta_map[v.get("id")] = v
    except Exception:
        pass

    # ── AI VAGUE-MEMORY SEARCH MODE ──
    if mode == "ai":
        gemini_key = Config.GEMINI_API_KEY
        analysis = analyze_vague_query_ai(query, gemini_key)
        speaker_kws = analysis.get("speaker_keywords", [])
        resolved_terms = analysis.get("resolved_terms", [])
        search_phrases = analysis.get("search_phrases", []) or [query]
        ai_hint = analysis.get("ai_hint", "")

        # Narrow down to matching speaker's videos first if a speaker was mentioned
        speaker_vid_ids = None
        if speaker_kws and video_meta_map:
            norm_speakers = [normalize_text(s) for s in speaker_kws if normalize_text(s)]
            matched_vids = [
                vid for vid, meta in video_meta_map.items()
                if any(ns in normalize_text(meta.get("title", "")) for ns in norm_speakers)
            ]
            if vid_filter:
                vid_set = set(vid_filter)
                matched_vids = [v for v in matched_vids if v in vid_set]
            if matched_vids:
                speaker_vid_ids = matched_vids[:850]

        # Clean out overly generic phrases that cause noisy prefix matches
        noisy_tokens = {"ผู้", "คน", "ที่", "การ", "ความ", "เรื่อง", "อิสลาม", "ศาสนา", "อาจารย์"}
        clean_phrases = []
        for p in search_phrases:
            parts = [w for w in p.split() if w not in noisy_tokens and len(w) > 1]
            if parts:
                cleaned_p = " ".join(parts)
                if cleaned_p not in clean_phrases:
                    clean_phrases.append(cleaned_p)
        if not clean_phrases:
            clean_phrases = search_phrases[:5]

        logger.info(
            f"AI Search: '{query}' | speakers={speaker_kws} ({len(speaker_vid_ids) if speaker_vid_ids else 'all'} vids) | phrases={clean_phrases}"
        )

        # 1. Search with AI-resolved phrases (speaker-scoped first for high precision)
        ai_fts = search_sqlite_fts(clean_phrases[:8], limit=30, video_ids=speaker_vid_ids or vid_filter, exact_only=False)

        # If speaker-scoped FTS found too few, also search across all videos
        if speaker_vid_ids and len(ai_fts) < 5:
            broad_fts = search_sqlite_fts(clean_phrases[:6], limit=20, video_ids=vid_filter, exact_only=False)
            seen_v = {r["video_id"] for r in ai_fts}
            for item in broad_fts:
                if item["video_id"] not in seen_v:
                    ai_fts.append(item)

        # 2. Vector semantic search (always run in AI mode when FTS has < 8 hits to catch phonetic CC typos!)
        ai_vec = []
        db_url = os.environ.get("TURSO_DATABASE_URL")
        gemini_key = Config.GEMINI_API_KEY
        if gemini_key and db_url and "turso.io" in db_url and len(ai_fts) < 8:
            try:
                from backend.utils.youtube import generate_embeddings_gemini
                semantic_query = f"{query} {' '.join(resolved_terms[:3])}".strip()
                query_embs = generate_embeddings_gemini([semantic_query], gemini_key, task_type="RETRIEVAL_QUERY")
                if query_embs:
                    ai_vec = search_vector(query_embs[0], limit=12, video_ids=speaker_vid_ids or vid_filter)
                    if speaker_vid_ids and len(ai_vec) < 3:
                        ai_vec.extend(search_vector(query_embs[0], limit=8, video_ids=vid_filter))
            except Exception as ve:
                logger.error(f"AI mode vector search failed: {ve}")

        # Merge candidates
        cand_map = {}
        speaker_vid_set = set(speaker_vid_ids) if speaker_vid_ids else set()
        for source_list, kind in [(ai_fts, "fts"), (ai_vec, "semantic")]:
            for item in source_list:
                vid = item["video_id"]
                if vid not in cand_map:
                    meta = video_meta_map.get(vid, {})
                    cand_map[vid] = {
                        "video_id": vid,
                        "title": meta.get("title") or None,
                        "thumbnail": meta.get("thumbnail") or f"https://img.youtube.com/vi/{vid}/mqdefault.jpg",
                        "speaker_matched": vid in speaker_vid_set,
                        "matches": [],
                    }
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

        candidates = list(cand_map.values())
        # Sort preliminarily by speaker match + number of hits before AI reranking
        candidates.sort(
            key=lambda c: (1 if c["speaker_matched"] else 0, len(c["matches"])),
            reverse=True,
        )

        # 3. AI Reranking & Verification
        rerank_map = rerank_candidates_ai(query, candidates[:18], gemini_key)

        final_results = []
        for c in candidates:
            vid = c["video_id"]
            rr = rerank_map.get(vid)
            if rerank_map and not rr:
                # AI explicitly filtered out irrelevant noise
                continue
            score = rr["relevance"] if rr else (88.0 if c["speaker_matched"] else 75.0)
            c["matches"].sort(key=lambda m: m["start"])
            final_results.append({
                "video_id": vid,
                "title": c["title"],
                "thumbnail": c["thumbnail"],
                "title_matched": c["speaker_matched"],
                "ai_reason": rr["reason"] if rr else None,
                "match_count": len(c["matches"]),
                "max_score": round(score, 1),
                "best_score": round(score, 1),
                "matches": c["matches"][:8],
            })

        final_results.sort(key=lambda x: x["max_score"], reverse=True)
        logger.info(f"AI Search complete: '{query}' — {len(final_results)} verified videos returned.")
        return jsonify({
            "query": query,
            "mode": "ai",
            "ai_hint": ai_hint,
            "expanded_queries": list(dict.fromkeys(resolved_terms + search_phrases))[:10],
            "results": final_results[:25],
        }), 200

    # Cross-script Thai <-> Arabic exact equivalents (without noisy English auto-CC)
    cross_script_terms = get_local_synonyms(query, include_english=False)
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

    # Step 1: Always search the user's exact query (+ cross-script Thai/Arabic equivalents) FIRST
    primary_results = search_sqlite_fts(cross_script_terms, limit=60, video_ids=vid_filter, exact_only=True)
    if not primary_results:
        primary_results = search_sqlite_fts(cross_script_terms, limit=60, video_ids=vid_filter, exact_only=False)

    # Step 2: In "smart" mode, also expand broader spelling/English synonyms as secondary matches
    expanded_queries = list(cross_script_terms)
    synonym_results = []
    if mode == "smart":
        gemini_key = Config.GEMINI_API_KEY
        expanded_queries = expand_query(query, api_key=gemini_key)
        extra_terms = [t for t in expanded_queries if normalize_text(t) not in exact_norms][:6]
        if extra_terms and len(primary_results) < 25:
            synonym_results = search_sqlite_fts(extra_terms, limit=30, video_ids=vid_filter, exact_only=False)

    logger.info(f"Search [{mode}]: '{query}' -> primary={len(primary_results)}, synonyms={len(synonym_results)}")

    # Step 3: Try semantic search ONLY in smart mode when FTS returned 0 results
    vector_results = []
    db_url = os.environ.get("TURSO_DATABASE_URL")
    gemini_key = Config.GEMINI_API_KEY
    if mode == "smart" and gemini_key and db_url and "turso.io" in db_url and not primary_results and not synonym_results:
        try:
            from backend.utils.youtube import generate_embeddings_gemini
            query_embs = generate_embeddings_gemini([query], gemini_key, task_type="RETRIEVAL_QUERY")
            if query_embs:
                vector_results = search_vector(query_embs[0], limit=15, video_ids=vid_filter)
        except Exception as ve:
            logger.error(f"Vector search failed: {ve}")

    # Step 4: Deterministic precision scoring (exact > normalized > synonym > semantic, plus title & frequency boost)
    merged = {}

    def classify_and_add(source_results, source_kind):
        for item in source_results:
            vid = item["video_id"]
            if vid not in merged:
                merged[vid] = {
                    "video_id": vid,
                    "matches": [],
                    "exact_hits": 0,
                    "norm_hits": 0,
                    "best_match_score": 0.0,
                }

            existing_starts = {round(m["start"], 1) for m in merged[vid]["matches"]}
            for match in item["matches"]:
                rounded_start = round(match["start"], 1)
                if rounded_start in existing_starts:
                    continue

                seg_text = match.get("text", "")
                seg_lower = seg_text.lower()
                seg_norm = normalize_text(seg_text)

                if raw_lower in seg_lower:
                    m_type = "exact"
                    m_score = 100.0
                    merged[vid]["exact_hits"] += 1
                elif norm_query and norm_query in seg_norm:
                    m_type = "partial"
                    m_score = 94.0
                    merged[vid]["norm_hits"] += 1
                elif any(en in seg_norm for en in exact_norms):
                    m_type = "partial"
                    m_score = 90.0
                    merged[vid]["norm_hits"] += 1
                elif mode == "exact":
                    # In strict exact mode, drop segments that don't actually contain the query or its Thai/Arabic equivalent
                    continue
                elif source_kind == "semantic":
                    m_type = "semantic"
                    m_score = min(80.0, float(match.get("score", 70.0)))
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

    # Build final ranked list with Title Match Boost & Topic Density Boost
    results = []
    for vid, entry in merged.items():
        if not entry["matches"]:
            continue

        # Sort matches inside each video: exact first, then chronological
        entry["matches"].sort(key=lambda m: (-m["score"], m["start"]))

        meta = video_meta_map.get(vid, {})
        title = meta.get("title", "")
        title_norm = normalize_text(title) if title else ""
        title_matched = bool(
            title and (
                raw_lower in title.lower()
                or (norm_query and norm_query in title_norm)
                or any(en in title_norm for en in exact_norms)
            )
        )

        # Final video relevance score:
        # 1. Best match tier (100 exact, 92 normalized, 78 synonym/fuzzy)
        # 2. Title relevance bonus (+18 if title directly mentions the topic)
        # 3. Topic density bonus (+min(12, count * 2) for videos discussing the topic repeatedly)
        rank_score = (
            entry["best_match_score"]
            + (18.0 if title_matched else 0.0)
            + min(12.0, len(entry["matches"]) * 2.0)
        )

        results.append({
            "video_id": vid,
            "title": title or None,
            "thumbnail": meta.get("thumbnail") or f"https://img.youtube.com/vi/{vid}/mqdefault.jpg",
            "title_matched": title_matched,
            "match_count": len(entry["matches"]),
            "max_score": round(min(100.0, entry["best_match_score"]), 1),
            "best_score": round(min(100.0, entry["best_match_score"]), 1),
            "_rank_score": rank_score,
            "matches": entry["matches"][:10],
        })

    results.sort(key=lambda x: x["_rank_score"], reverse=True)
    results = results[:40]
    for r in results:
        r.pop("_rank_score", None)

    logger.info(f"Search complete [{mode}]: '{query}' — {len(results)} targeted videos returned.")
    return jsonify({
        "query": query,
        "mode": mode,
        "expanded_queries": expanded_queries,
        "results": results
    }), 200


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
        if len(full_text) > 45000:
            full_text = full_text[:45000]
            truncated = True

        if style == "clean_transcript":
            sys_prompt = (
                "คุณคือบรรณาธิการถอดเทปมืออาชีพด้านอิสลามศึกษา "
                "หน้าที่ของคุณคือเกลาซับไตเติ้ลภาษาพูดให้เป็นข้อความถอดเทปที่อ่านง่าย "
                "แก้คำสะกดเพี้ยนจากระบบถอดเสียงอัตโนมัติ (โดยเฉพาะคำศัพท์อิสลาม/อาหรับ เช่น อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, เตาฮีด, อะกีดะฮ์, บิดอะฮ์) "
                "ตัดคำฟุ่มเฟือยที่ไม่จำเป็น (เช่น เออ, อ่ะ, นะครับซ้ำๆ) จัดแบ่งย่อหน้าให้ชัดเจน "
                "โดยคงเนื้อหาและน้ำเสียงการบรรยายเดิมของอาจารย์ไว้ครบถ้วน ห้ามแต่งเติมเนื้อหาใหม่"
            )
        else:
            sys_prompt = (
                "คุณคือบรรณาธิการหนังสือด้านอิสลามศึกษามืออาชีพ "
                "หน้าที่ของคุณคือเรียบเรียงข้อความถอดเสียงบรรยาย (CC) ให้เป็นต้นฉบับหนังสือภาษาไทยที่สละสลวย เป็นระบบ และพร้อมนำไปจัดเล่มต่อ\n"
                "แนวทางการเรียบเรียง:\n"
                "1. ตั้งชื่อบท (# ชื่อบท) และแบ่งหัวข้อย่อย (## หัวข้อย่อย) ตามลำดับประเด็นที่บรรยายอย่างเป็นธรรมชาติ\n"
                "2. แปลงภาษาพูดเป็นภาษาเขียนที่สุภาพ อ่านลื่นไหล ตัดคำสร้อย/คำซ้ำ แต่คงความหมายและหลักฐานทางศาสนาครบถ้วน 100%\n"
                "3. แก้ไขคำศัพท์อิสลาม/ภาษาอาหรับที่ระบบ CC อาจถอดเสียงเพี้ยนให้สะกดถูกต้องตามหลักวิชาการ (เช่น อัลลอฮ์, ซุนนะฮ์, หะดีษ, เตาฮีด, บิดอะฮ์)\n"
                "4. หากมีการยกอายะฮ์อัลกุรอาน หะดีษ หรือคำกล่าวของอุลามาอ์ ให้จัดวางให้อ่านเด่นชัด (ใช้ > หรือย่อหน้าแยก)\n"
                "5. ปิดท้ายด้วยหัวข้อ '## สรุปประเด็นสำคัญ' สั้นๆ 3-5 ข้อ\n"
                "ห้ามแต่งเติมหลักการศาสนาที่ไม่มีในเนื้อหาบรรยายเด็ดขาด"
            )

        user_prompt = (
            f"ชื่อคลิป: {video_title or video_id}\n\n"
            f"ข้อความถอดเสียงต้นฉบับ:\n{full_text}"
        )

        from backend.utils.llm import generate_completion
        draft = generate_completion(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            temperature=0.25,
        )

        # Save to Turso DB so next open is instant
        save_book_draft(video_id, video_title or video_id, draft, style=style, status="draft")

        return jsonify({
            "video_id": video_id,
            "style": style,
            "status": "draft",
            "cached": False,
            "truncated": truncated,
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
                
                # Step 2: Search transcripts (True Hybrid: FTS + Vector)
                yield f"data: {json.dumps({'type': 'status', 'message': 'กำลังวิเคราะห์ความหมายและค้นหา...'}, ensure_ascii=False)}\n\n"
                logger.info(f"RAG searching for keywords: {keywords}")
                
                # 1. FTS Search (exact multi-word first, then loose OR fallback with lower score cap)
                fts_results = search_sqlite_fts(keywords, limit=5)
                is_loose_fts = False
                if not fts_results:
                    words = [w for w in keywords.split() if len(w) > 2]
                    if words:
                        fts_results = search_sqlite_fts(words, limit=5)
                        is_loose_fts = True
                        for item in fts_results:
                            item["max_score"] = min(item["max_score"], 72.0)
                            for m in item["matches"]:
                                m["score"] = min(m["score"], 72.0)
                
                # 2. Vector Search (Semantic) — ALWAYS run when configured so vague/conceptual questions find the right clip
                vector_results = []
                gemini_key = Config.GEMINI_API_KEY
                db_url = os.environ.get("TURSO_DATABASE_URL")
                if gemini_key and db_url and "turso.io" in db_url:
                    try:
                        from backend.utils.youtube import generate_embeddings_gemini
                        from backend.utils.search_db import search_vector
                        query_embs = generate_embeddings_gemini([last_message], gemini_key, task_type="RETRIEVAL_QUERY")
                        if query_embs:
                            raw_vec = search_vector(query_embs[0], limit=6)
                            # Keep only reasonably relevant semantic matches (cosine similarity >= 65%)
                            vector_results = [r for r in raw_vec if r.get("max_score", 0) >= 65.0]
                    except Exception as ve:
                        logger.error(f"Vector search in chat failed: {ve}")
                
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
                    
                    # Map video titles from frontend payload or local channel cache
                    video_list = data.get("videos", [])
                    if not video_list:
                        try:
                            video_list = youtube_client.fetch_channel_videos(channel_name or "@AssabiqoonPublisher", limit=5000)
                        except Exception:
                            video_list = []
                    video_title_map = {v.get("id"): v.get("title") for v in video_list}
                    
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

