import os
import time
import json
import logging
from typing import List, Dict, Any
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

# Cache for get_db_stats() — avoids querying DB on every page load
_stats_cache = {"data": None, "expires_at": 0}

def get_db_client():
    import libsql_client
    db_url = os.environ.get("TURSO_DATABASE_URL")
    auth_token = os.environ.get("TURSO_AUTH_TOKEN")
    
    if not db_url or not auth_token:
        # Fallback to local SQLite file database
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        local_db_path = os.path.join(base_dir, "backend", "cache", "search.db")
        os.makedirs(os.path.dirname(local_db_path), exist_ok=True)
        logger.info(f"Using local SQLite database at: {local_db_path}")
        return libsql_client.create_client_sync(url=f"file:{local_db_path}")
        
    return libsql_client.create_client_sync(url=db_url, auth_token=auth_token)

def ensure_tables(client):
    """Ensures that both the relational transcripts table (with indexes) and FTS table exist."""
    # On Vercel serverless read-only requests, tables already exist in Turso Cloud;
    # skipping DDL avoids taking SQLite write locks on cold start and keeps the site fast/online.
    if os.environ.get("VERCEL") == "1" and os.environ.get("TURSO_DATABASE_URL"):
        return
    try:
        client.batch([
            "CREATE TABLE IF NOT EXISTS transcribed_videos (video_id TEXT PRIMARY KEY)",
            """CREATE TABLE IF NOT EXISTS transcripts (
                video_id TEXT,
                start_time REAL,
                timestamp TEXT,
                text TEXT,
                norm_text TEXT,
                speaker TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_transcripts_video_start ON transcripts(video_id, start_time)",
            "CREATE INDEX IF NOT EXISTS idx_transcripts_video_id ON transcripts(video_id)",
            """CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
                video_id UNINDEXED,
                start_time UNINDEXED,
                timestamp UNINDEXED,
                text,
                norm_text
            )""",
            """CREATE TABLE IF NOT EXISTS book_drafts (
                video_id TEXT PRIMARY KEY,
                title TEXT,
                style TEXT DEFAULT 'book',
                draft_text TEXT,
                status TEXT DEFAULT 'draft',
                updated_at REAL
            )""",
            """CREATE TABLE IF NOT EXISTS repaired_videos (
                video_id TEXT PRIMARY KEY,
                lines_fixed INTEGER DEFAULT 0,
                repaired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS retranscribe_audit (
                video_id TEXT PRIMARY KEY,
                status TEXT DEFAULT 'pending',
                reason TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        ])
        
        # Try to dynamically add speaker column to transcripts relational table for compatibility
        try:
            client.execute("ALTER TABLE transcripts ADD COLUMN speaker TEXT")
        except Exception:
            pass
            
        # Dynamically create vector table and index if using remote Turso DB
        db_url = os.environ.get("TURSO_DATABASE_URL")
        if db_url and "turso.io" in db_url:
            try:
                client.execute("CREATE TABLE IF NOT EXISTS transcript_embeddings (video_id TEXT, start_time REAL, embedding F32_BLOB(1024))")
                # Only auto-create vector index when explicitly enabled (avoid slowing down bulk Colab GPU backfill)
                if os.environ.get("AUTO_CREATE_VECTOR_INDEX", "0") == "1":
                    client.execute("CREATE INDEX IF NOT EXISTS idx_embeddings ON transcript_embeddings (libsql_vector_idx(embedding, 'metric=cosine'))")
                logger.info("Turso vector table verified/created.")
            except Exception as ve:
                logger.warning(f"Could not initialize Turso vector tables: {ve}")
                
        logger.info("Database tables and indexes verified/created successfully.")
    except Exception as e:
        logger.error(f"Failed to ensure database tables and indexes: {e}")

def search_sqlite_fts(query: Any, limit: int = 50, video_ids: List[str] = None, exact_only: bool = False) -> List[Dict[str, Any]]:
    """
    Search using Turso FTS5 with exact-first precision.
    If video_ids is provided, filter by those videos.
    Returns results grouped by video_id with matched snippets.
    Supports single query string or list of query strings (synonyms/alternative queries).
    """
    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to Turso DB: {e}")
        return []
        
    # Standardize input to list of query strings
    if isinstance(query, str):
        queries = [query]
    else:
        queries = list(query)

    fts_query = _build_fts_trigram_query(queries, exact_only=exact_only)
    if not fts_query:
        client.close()
        return []
    
    video_filter = ""
    params = [fts_query]
    
    # Safeguard against SQLite parameter limit (too many SQL variables)
    if video_ids and len(video_ids) > 900:
        logger.info(f"Bypassing video_ids filter: length {len(video_ids)} is close to SQLite parameter limits.")
        video_ids = None
        
    if video_ids:
        placeholders = ",".join("?" * len(video_ids))
        video_filter = f" AND video_id IN ({placeholders})"
        params.extend(video_ids)
        
    # Query FTS only (no JOIN) — much fewer rows read on Turso
    sql = f"""
        SELECT 
            video_id, 
            start_time, 
            timestamp, 
            text, 
            bm25(transcripts_fts) as score
        FROM transcripts_fts
        WHERE transcripts_fts MATCH ?
        {video_filter}
        ORDER BY score
        LIMIT {limit * 3}
    """
    
    try:
        try:
            rs = client.execute(sql, params)
            rows = rs.rows
        except Exception as e:
            logger.error(f"Turso FTS5 error: {e}")
            rows = []
            
        # Group by video_id
        grouped_results = {}
        for row in rows:
            vid = row[0]
            start_time = row[1]
            timestamp = row[2]
            text = row[3]
            score = row[4]
            
            if vid not in grouped_results:
                grouped_results[vid] = {
                    "video_id": vid,
                    "max_score": 0,
                    "matches": []
                }
            
            # Calculate a normalized score for UI consistency.
            if score < 0:
                # FTS5 BM25 score: more negative is better (e.g. -0.5 -> 91%, -5.0 -> 100%)
                score_val = -score
                ui_score = 90 + min(10, score_val * 2)
            else:
                # Fallback LIKE query has score = 0
                ui_score = 85.0
            
            grouped_results[vid]["matches"].append({
                "timestamp": timestamp,
                "start": start_time,
                "text": text,
                "score": ui_score,
                "speaker": None  # will be filled in below
            })
            
            if ui_score > grouped_results[vid]["max_score"]:
                grouped_results[vid]["max_score"] = ui_score
                
        # Sort by max_score and limit FIRST, then fetch speaker only for final results
        results = list(grouped_results.values())
        results.sort(key=lambda x: x["max_score"], reverse=True)
        results = results[:limit]
        
        # Batch-fetch speaker for only the final result matches (much fewer rows than JOIN)
        final_keys = set()
        for r in results:
            for m in r["matches"]:
                final_keys.add((r["video_id"], m["start"]))
        
        if final_keys and len(final_keys) <= 30:
            try:
                # Build a single query with UNION ALL for targeted index lookups (only for small result sets)
                parts = []
                sp_params = []
                for vid, st in final_keys:
                    parts.append("SELECT video_id, start_time, speaker FROM transcripts WHERE video_id = ? AND start_time = ?")
                    sp_params.extend([vid, st])
                
                sp_sql = " UNION ALL ".join(parts)
                sp_rs = client.execute(sp_sql, sp_params)
                speaker_map = {}
                for sp_row in sp_rs.rows:
                    speaker_map[(sp_row[0], sp_row[1])] = sp_row[2]
                
                # Fill in speaker data
                for r in results:
                    for m in r["matches"]:
                        m["speaker"] = speaker_map.get((r["video_id"], m["start"]))
            except Exception as e:
                logger.warning(f"Speaker enrichment failed (non-critical): {e}")
        
        return results
    finally:
        client.close()


def _build_fts_trigram_query(queries: List[str], exact_only: bool = False) -> str:
    import re as _re
    from backend.utils.search import normalize_text

    def _legacy_fts_norm(s: str) -> str:
        s2 = normalize_text(s)
        s2 = _re.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", s2)
        return _re.sub(r"\s+", " ", s2).strip().lower()

    def _gemini_fts_norm(s: str) -> str:
        # Matches `retranscribe_gemini_audio.py`'s `normalize_thai` (preserves ซ, ศ, ษ, ธ, ถ, ฎ, ฏ, ญ, ภ!)
        s2 = _re.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", s or "")
        s2 = _re.sub(r"[^\u0E00-\u0E7Fa-zA-Z0-9\u0600-\u06FF\s]", "", s2)
        return _re.sub(r"\s+", " ", s2).strip().lower()

    def _term_fts_expr(t: str) -> str:
        if len(t) >= 3:
            return f'"{t}"'
        if len(t) == 2:
            # 2-char stripped Thai words (e.g. ซูฟี -> ซฟ, นบี -> นบ) need space-padded 3-char trigrams
            return f'(" {t}" OR "{t} ")'
        return ""

    # Expand universal Thai transliteration variants:
    # - trailing -ี <-> -ีย์ (ซูฟี <-> ซูฟีย์)
    # - trailing ฮ์ <-> ห์ <-> bare stem (ซุนนะฮ์ <-> ซุนนะห์ <-> ซุนนะ, บิดอะฮ์ <-> บิดอะห์, ฟิกฮ์ <-> ฟิกห์)
    # - trailing อ์ <-> bare stem (ริบาอ์ <-> ริบา, ดุอาอ์ <-> ดุอา, อุละมาอ์ <-> อุละมา)
    # - ไ- <-> -ัย (อิบนุไตมียะฮ์ <-> อิบนุตัยมียะฮ์)
    expanded_queries = []
    seen_eq = set()

    def _add_eq(cand: str):
        cand = (cand or "").strip()
        if cand and cand not in seen_eq:
            seen_eq.add(cand)
            expanded_queries.append(cand)

    for q in queries:
        cq = (q or "").replace('"', '').replace("'", "").strip()
        if not cq:
            continue
        _add_eq(cq)
        if cq.endswith("ีย์") and len(cq) >= 4:
            _add_eq(cq[:-2])  # ซูฟีย์ -> ซูฟี
        elif cq.endswith("ี") and not cq.endswith("ีย์") and len(cq) >= 3:
            _add_eq(cq + "ย์")  # ซูฟี -> ซูฟีย์
        if cq.endswith("ฮ์") and len(cq) >= 4:
            _add_eq(cq[:-2] + "ห์")
            _add_eq(cq[:-2])
        elif cq.endswith("ห์") and len(cq) >= 4:
            _add_eq(cq[:-2] + "ฮ์")
            _add_eq(cq[:-2])
        if cq.endswith("อ์") and len(cq) >= 4:
            _add_eq(cq[:-2])
        if "ไต" in cq:
            _add_eq(cq.replace("ไต", "ตัย"))
        elif "ตัย" in cq:
            _add_eq(cq.replace("ตัย", "ไต"))

    clauses = []
    seen_clauses = set()

    for q in expanded_queries:
        raw_terms = [term for term in q.split() if term]
        if not raw_terms:
            continue

        # Build FTS clauses for BOTH Gemini norm_text (original consonants) and legacy norm_text
        for norm_fn in (_gemini_fts_norm, _legacy_fts_norm):
            normalized_terms = [norm_fn(term) for term in raw_terms]
            normalized_terms = [term for term in normalized_terms if term]
            if not normalized_terms:
                continue
            full_phrase = norm_fn(q)
            term_exprs = [_term_fts_expr(t) for t in normalized_terms]
            valid_exprs = [e for e in term_exprs if e]

            clause = ""
            if exact_only:
                if len(normalized_terms) > 1 and len(full_phrase) >= 3:
                    if len(valid_exprs) == len(normalized_terms):
                        clause = f'("{full_phrase}" OR (' + " AND ".join(valid_exprs) + "))"
                    else:
                        clause = f'"{full_phrase}"'
                elif len(valid_exprs) == 1:
                    clause = valid_exprs[0]
                elif len(full_phrase) >= 3:
                    clause = f'"{full_phrase}"'
            else:
                if len(valid_exprs) == len(normalized_terms) and len(valid_exprs) > 1:
                    clause = "(" + " AND ".join(valid_exprs) + ")"
                elif len(full_phrase) >= 3:
                    clause = f'"{full_phrase}"'
                elif len(valid_exprs) == 1:
                    clause = valid_exprs[0]

            if clause and clause not in seen_clauses:
                seen_clauses.add(clause)
                clauses.append(clause)

    return " OR ".join(clauses)


def search_sqlite_fts_grouped(query: Any, video_ids: List[str] = None, exact_only: bool = False) -> List[Dict[str, Any]]:
    """
    Find ALL matching videos across the entire channel using FTS5 GROUP BY video_id
    (1 row per matching video with total hit_count + sample timestamp/text).
    Never drops clips even when 500–3,000+ videos match, while using minimal Turso Row Reads.
    """
    queries = [query] if isinstance(query, str) else list(query)
    fts_query = _build_fts_trigram_query(queries, exact_only=exact_only)
    if not fts_query:
        return []

    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to Turso DB for grouped FTS: {e}")
        return []

    video_filter = ""
    params: List[Any] = [fts_query]
    if video_ids and len(video_ids) > 900:
        video_ids = None
    if video_ids:
        placeholders = ",".join("?" * len(video_ids))
        video_filter = f" AND video_id IN ({placeholders})"
        params.extend(video_ids)

    sql = f"""
        SELECT
            video_id,
            COUNT(*) AS hit_count,
            start_time,
            timestamp,
            text
        FROM transcripts_fts
        WHERE transcripts_fts MATCH ?
        {video_filter}
        GROUP BY video_id
        ORDER BY hit_count DESC
    """
    try:
        rs = client.execute(sql, params)
        results = []
        for row in rs.rows:
            vid = row[0]
            hit_count = int(row[1] or 1)
            st = float(row[2] or 0.0)
            ts = row[3] or "0:00"
            txt = row[4] or ""
            ui_score = min(100.0, 90.0 + min(10.0, hit_count * 0.5))
            results.append({
                "video_id": vid,
                "max_score": ui_score,
                "hit_count": hit_count,
                "matches": [{
                    "timestamp": ts,
                    "start": st,
                    "text": txt,
                    "score": ui_score,
                    "speaker": None,
                }],
            })
        return results
    except Exception as e:
        logger.error(f"Turso grouped FTS5 error: {e}")
        return []
    finally:
        client.close()


def fetch_video_keyword_matches(video_id: str, queries: List[str], limit: int = 80) -> List[Dict[str, Any]]:
    """
    Lazy-load ALL matching timestamps inside a single video using indexed `transcripts` scan
    (~50-800 Row Reads total, <0.2s, deduplicated by rounded start_time).
    """
    if not video_id or not queries:
        return []
    import re as _re
    from backend.utils.search import normalize_text

    def _strip(s: str) -> str:
        return _re.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", normalize_text(s)).strip().lower()

    norm_variants = [normalize_text(q) for q in queries if normalize_text(q)]
    stripped_variants = [_strip(q) for q in queries if len(_strip(q)) >= 3]
    if not norm_variants and not stripped_variants:
        return []

    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to Turso DB for video matches: {e}")
        return []

    try:
        rs = client.execute(
            "SELECT start_time, timestamp, text, speaker FROM transcripts WHERE video_id = ? ORDER BY start_time ASC",
            [video_id],
        )
        matches = []
        seen_starts = set()
        for row in rs.rows:
            st = float(row[0] or 0.0)
            rs_key = round(st, 1)
            if rs_key in seen_starts:
                continue
            ts = row[1] or "0:00"
            txt = row[2] or ""
            sp = row[3] if len(row) > 3 else None
            txt_norm = normalize_text(txt)
            txt_stripped = _strip(txt)

            matched = False
            m_type = "exact"
            m_score = 100.0
            if any(nv in txt_norm for nv in norm_variants):
                matched = True
            elif any(
                all(tok in txt_stripped for tok in sv.split() if len(tok) >= 2)
                for sv in stripped_variants
                if len(sv) >= 4
            ):
                matched = True
                m_type = "partial"
                m_score = 90.0

            if matched:
                seen_starts.add(rs_key)
                matches.append({
                    "timestamp": ts,
                    "start": st,
                    "text": txt,
                    "score": m_score,
                    "match_type": m_type,
                    "speaker": sp,
                })
                if len(matches) >= limit:
                    break
        return matches
    except Exception as e:
        logger.error(f"fetch_video_keyword_matches error for {video_id}: {e}")
        return []
    finally:
        client.close()

def _search_vector_pinecone(query_embedding: List[float], limit: int = 50, video_ids: List[str] = None) -> List[Dict[str, Any]]:
    """
    Search using Pinecone Serverless REST API (cosine 1024-dim BAAI/bge-m3)
    and hydrate snippet text from Turso `transcripts` in one fast batch.
    """
    import requests as _req
    import libsql_client

    pc_host = os.environ.get("PINECONE_HOST", "").strip().rstrip("/")
    pc_key = os.environ.get("PINECONE_API_KEY", "").strip()
    if not pc_host or not pc_key or not query_embedding:
        return []

    top_k = min(max(limit * 2, 15), 40)
    body: Dict[str, Any] = {
        "vector": query_embedding,
        "topK": top_k,
        "includeMetadata": True,
    }
    if video_ids and len(video_ids) <= 500:
        body["filter"] = {"v": {"$in": video_ids}}

    try:
        resp = _req.post(
            f"{pc_host}/query",
            headers={
                "Api-Key": pc_key,
                "Content-Type": "application/json",
                "X-Pinecone-API-Version": "2025-01",
            },
            json=body,
            timeout=10,
        )
        resp.raise_for_status()
        matches = resp.json().get("matches") or []
    except Exception as e:
        logger.error(f"Pinecone vector search error: {e}")
        return []

    hits = []
    seen_pairs = set()
    for m in matches:
        meta = m.get("metadata") or {}
        vid = meta.get("v")
        st = meta.get("s")
        if not vid or st is None:
            continue
        pair = (vid, round(float(st), 1))
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        cos_sim = float(m.get("score") or 0.0)
        score = max(0.0, min(100.0, ((cos_sim + 1.0) / 2.0) * 100.0))
        hits.append((vid, float(st), score, meta.get("ts"), meta.get("txt"), meta.get("sp")))
        if len(hits) >= min(limit * 2, 30):
            break

    if not hits:
        return []

    # Fast-path: if Pinecone metadata already contains snippet text & timestamp, skip Turso hydration completely!
    need_hydrate = [(idx_h, vid, st) for idx_h, (vid, st, _, ts, txt, _) in enumerate(hits) if not txt]
    hydrated = {}
    if need_hydrate:
        try:
            client = get_db_client()
        except Exception as e:
            logger.error(f"Cannot connect to Turso DB for Pinecone hydration: {e}")
            client = None
        if client is not None:
            try:
                parts = []
                params: List[Any] = []
                for idx_h, vid, st in need_hydrate:
                    parts.append(
                        f"SELECT {idx_h} AS h_idx, "
                        "MIN(timestamp) AS timestamp, "
                        "SUBSTR(GROUP_CONCAT(text, ' '), 1, 280) AS text, "
                        "MAX(speaker) AS speaker FROM ("
                        "SELECT timestamp, text, speaker FROM transcripts "
                        "WHERE video_id = ? AND start_time >= ? ORDER BY start_time ASC LIMIT 4)"
                    )
                    params.extend([vid, max(0.0, st - 0.5)])
                rs = client.execute(" UNION ALL ".join(parts), params)
                hydrated = {
                    int(row[0]): (row[1], row[2], row[3] if len(row) > 3 else None)
                    for row in rs.rows
                    if row[1] and row[2]
                }
            except Exception as e:
                logger.error(f"Turso hydration error for Pinecone hits: {e}")
            finally:
                client.close()

    grouped_results: Dict[str, Dict[str, Any]] = {}
    for idx_h, (vid, st, score, ts_meta, txt_meta, sp_meta) in enumerate(hits):
        if txt_meta:
            timestamp, text, speaker = (ts_meta or f"{int(st // 60)}:{int(st % 60):02d}"), txt_meta, sp_meta
        else:
            info = hydrated.get(idx_h)
            if not info:
                continue
            timestamp, text, speaker = info

        if vid not in grouped_results:
            grouped_results[vid] = {
                "video_id": vid,
                "max_score": 0,
                "matches": [],
            }
        grouped_results[vid]["matches"].append({
            "timestamp": timestamp,
            "start": st,
            "text": text,
            "score": round(score, 1),
            "match_type": "semantic",
            "speaker": speaker,
        })
        if score > grouped_results[vid]["max_score"]:
            grouped_results[vid]["max_score"] = score

    results = list(grouped_results.values())
    results.sort(key=lambda x: x["max_score"], reverse=True)
    return results[:limit]


def search_vector(query_embedding: List[float], limit: int = 50, video_ids: List[str] = None) -> List[Dict[str, Any]]:
    """
    Search using Pinecone Serverless (preferred when PINECONE_HOST + PINECONE_API_KEY are set)
    or fallback to Turso Vector Similarity.
    """
    if os.environ.get("PINECONE_HOST") and os.environ.get("PINECONE_API_KEY"):
        return _search_vector_pinecone(query_embedding, limit=limit, video_ids=video_ids)

    db_url = os.environ.get("TURSO_DATABASE_URL")
    if not db_url or not query_embedding:
        return []
        
    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to Turso DB for vector search: {e}")
        return []
        
    # We use Turso's table-valued vector_top_k function and join with transcripts.
    top_k = min(max(limit * 2, 10), 40)
    emb_json = json.dumps(query_embedding)
    video_filter = ""
    params = [emb_json, emb_json]
    
    if video_ids and len(video_ids) > 900:
        video_ids = None
        
    if video_ids:
        placeholders = ",".join("?" * len(video_ids))
        video_filter = f" WHERE e.video_id IN ({placeholders})"
        params.extend(video_ids)

    sql = f"""
        SELECT 
            e.video_id, 
            e.start_time, 
            t.timestamp, 
            t.text, 
            vector_distance_cos(e.embedding, vector32(?)) as distance,
            t.speaker
        FROM vector_top_k('idx_embeddings', vector32(?), {top_k}) AS v
        JOIN transcript_embeddings e ON e.rowid = v.id
        JOIN transcripts t ON e.video_id = t.video_id AND e.start_time = t.start_time
        {video_filter}
        ORDER BY distance ASC
        LIMIT {limit}
    """
    
    try:
        rs = client.execute(sql, params)
        rows = rs.rows
    except Exception as e:
        logger.error(f"Turso vector search error: {e}")
        return []
    finally:
        client.close()
        
    # Group results by video_id
    grouped_results = {}
    for row in rows:
        vid = row[0]
        start_time = row[1]
        timestamp = row[2]
        text = row[3]
        distance = row[4]
        speaker = row[5] if len(row) > 5 else None
        
        # Convert cosine distance to compatibility score (0.0 to 1.0, lower distance is better)
        score = (1.0 - (distance / 2.0)) * 100.0
        
        if vid not in grouped_results:
            grouped_results[vid] = {
                "video_id": vid,
                "max_score": 0,
                "matches": []
            }
            
        grouped_results[vid]["matches"].append({
            "timestamp": timestamp,
            "start": start_time,
            "text": text,
            "score": round(score, 1),
            "match_type": "semantic",
            "speaker": speaker
        })
        
        if score > grouped_results[vid]["max_score"]:
            grouped_results[vid]["max_score"] = score
            
    results = list(grouped_results.values())
    results.sort(key=lambda x: x["max_score"], reverse=True)
    return results[:limit]

def fetch_full_transcript(video_id: str) -> List[Dict[str, Any]]:
    """
    Fetches the full transcript for a single video from the relational table.
    This is used by the full transcript modal when the prebuilt JSON cache is stale.
    """
    if not video_id:
        return []

    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to DB for full transcript: {e}")
        return []

    try:
        rs = client.execute(
            """
            SELECT start_time, timestamp, text, speaker
            FROM transcripts
            WHERE video_id = ?
            ORDER BY start_time ASC
            """,
            [video_id],
        )
        transcript = []
        for row in rs.rows:
            transcript.append({
                "start": row[0],
                "timestamp": row[1],
                "text": row[2],
                "speaker": row[3] if len(row) > 3 else None,
            })
        return transcript
    except Exception as e:
        logger.error(f"Error fetching full transcript for {video_id}: {e}")
        return []
    finally:
        client.close()

def get_db_stats(force_refresh: bool = False) -> Dict[str, Any]:
    """Get DB stats with 5-minute cache to avoid hitting Turso on every page load."""
    global _stats_cache
    
    # Return cached data if still valid
    if not force_refresh and _stats_cache["data"] is not None and time.time() < _stats_cache["expires_at"]:
        logger.debug("Returning cached DB stats")
        return _stats_cache["data"]
    
    try:
        client = get_db_client()
        
        # 1. Ensure the helper and standard tables exist
        ensure_tables(client)
        
        # 2. Query transcribed video IDs ONCE (eliminates 2 redundant COUNT(*) queries on Turso!)
        rs = client.execute("SELECT video_id FROM transcribed_videos")
        transcribed_ids = [row[0] for row in rs.rows]
        if not transcribed_ids:
            logger.info("Migrating existing video IDs to transcribed_videos helper table...")
            client.execute("INSERT OR IGNORE INTO transcribed_videos (video_id) SELECT DISTINCT video_id FROM transcripts")
            rs = client.execute("SELECT video_id FROM transcribed_videos")
            transcribed_ids = [row[0] for row in rs.rows]
        transcribed_count = len(transcribed_ids)

        book_draft_count = 0
        book_draft_ids = []
        try:
            # Track v2 clean-Gemini book drafts only (resets Bar 2 to 0 without deleting old drafts = 0 Turso Row Writes!)
            rs_drafts = client.execute("SELECT video_id FROM book_drafts WHERE updated_at >= '2026-12-26 00:00:00'")
            book_draft_ids = [r[0] for r in rs_drafts.rows]
            book_draft_count = len(book_draft_ids)
        except Exception:
            pass

        embedded_count = 0
        embedded_ids = []
        try:
            rs_emb = client.execute("SELECT video_id FROM embedded_videos")
            embedded_ids = [r[0] for r in rs_emb.rows]
            embedded_count = len(embedded_ids)
        except Exception:
            pass
        if not embedded_ids:
            try:
                rs_emb = client.execute("SELECT DISTINCT video_id FROM transcript_embeddings")
                embedded_ids = [r[0] for r in rs_emb.rows]
                embedded_count = len(embedded_ids)
            except Exception:
                pass

        repaired_count = 0
        repaired_ids = []
        try:
            rs_rep = client.execute("SELECT video_id FROM repaired_videos")
            repaired_ids = [r[0] for r in rs_rep.rows]
            repaired_count = len(repaired_ids)
        except Exception:
            pass

        retranscribe_total = 0
        retranscribe_done = 0
        retranscribe_done_ids = []
        retranscribe_pending_ids = []
        try:
            rs_rt = client.execute("SELECT video_id, status FROM retranscribe_audit")
            for r in rs_rt.rows:
                vid_r, st_r = r[0], r[1]
                if st_r == "done":
                    retranscribe_done_ids.append(vid_r)
                else:
                    retranscribe_pending_ids.append(vid_r)
            retranscribe_done = len(retranscribe_done_ids)
            retranscribe_total = retranscribe_done + len(retranscribe_pending_ids)
        except Exception:
            pass

        # Avoid full-table scan on transcripts (~700k+ rows = massive Turso Row Reads per call)
        total_segments = 0
        
        client.close()
        
        db_url = os.environ.get("TURSO_DATABASE_URL", "")
        result = {
            "total_videos": transcribed_count,
            "transcribed_count": transcribed_count,
            "transcribed_ids": transcribed_ids,
            "book_draft_count": book_draft_count,
            "book_draft_ids": book_draft_ids,
            "embedded_count": embedded_count,
            "embedded_ids": embedded_ids,
            "repaired_count": repaired_count,
            "repaired_ids": repaired_ids,
            "retranscribe_total": retranscribe_total,
            "retranscribe_done": retranscribe_done,
            "retranscribe_done_ids": retranscribe_done_ids,
            "retranscribe_pending_ids": retranscribe_pending_ids,
            "total_segments": total_segments,
            "db_mode": "turso_cloud" if (db_url and "turso.io" in db_url) else "local_sqlite",
        }
        
        # Cache for 60 minutes to minimize Turso Row Reads
        _stats_cache["data"] = result
        _stats_cache["expires_at"] = time.time() + 3600
        
        return result
    except Exception as e:
        logger.error(f"Error getting Turso DB stats: {e}")
        # Return None to signal DB error - callers must handle this
        # to avoid re-processing all videos when DB is unreachable
        return {
            "total_videos": -1,
            "transcribed_count": -1,
            "transcribed_ids": None,
            "error": str(e)
        }

def fetch_batch_surrounding_context(items: List[Dict[str, Any]], window_seconds: int = 120) -> Dict[tuple, str]:
    """
    items is a list of dicts containing 'video_id' and 'start'.
    Returns a dict mapping (video_id, start) to the merged surrounding text.
    Querying from standard transcripts table using index to prevent FTS5 full table scan.
    """
    if not items:
        return {}
        
    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to Turso DB for batch context: {e}")
        return {}
        
    # Build conditions
    params = []
    query_parts = []
    for item in items:
        vid = item["video_id"]
        start = item["start"]
        lower = max(0, start - window_seconds)
        upper = start + window_seconds
        query_parts.append("SELECT video_id, start_time, text FROM transcripts WHERE video_id = ? AND start_time >= ? AND start_time <= ?")
        params.extend([vid, lower, upper])
        
    sql = " UNION ALL ".join(query_parts)
    
    result_map = {}
    try:
        rs = client.execute(sql, params)
        # Group returned segments by video_id
        grouped = {}
        for row in rs.rows:
            vid, start_time, text = row[0], row[1], row[2]
            if vid not in grouped:
                grouped[vid] = []
            grouped[vid].append((start_time, text))
            
        # For each original item, find the segments that fall into its window
        for item in items:
            vid = item["video_id"]
            start = item["start"]
            lower = max(0, start - window_seconds)
            upper = start + window_seconds
            
            # Filter and sort segments in the window
            if vid in grouped:
                segments_in_window = sorted(
                    [(st, text) for st, text in grouped[vid] if lower <= st <= upper],
                    key=lambda x: x[0]
                )
                result_map[(vid, start)] = " ".join([text for _, text in segments_in_window])
            else:
                result_map[(vid, start)] = item.get("text", "")
                
        return result_map
    except Exception as e:
        logger.error(f"Error fetching batch surrounding context: {e}")
        return {}
    finally:
        client.close()


def get_book_draft(video_id: str):
    """Fetch a saved/auto-polished book draft from Turso DB."""
    if not video_id:
        return None
    try:
        client = get_db_client()
    except Exception as e:
        logger.error(f"Cannot connect to DB for get_book_draft: {e}")
        return None
    try:
        client.execute(
            """CREATE TABLE IF NOT EXISTS book_drafts (
                video_id TEXT PRIMARY KEY,
                title TEXT,
                style TEXT DEFAULT 'book',
                draft_text TEXT,
                status TEXT DEFAULT 'draft',
                updated_at REAL
            )""",
            """CREATE TABLE IF NOT EXISTS repaired_videos (
                video_id TEXT PRIMARY KEY,
                lines_fixed INTEGER DEFAULT 0,
                repaired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS retranscribe_audit (
                video_id TEXT PRIMARY KEY,
                status TEXT DEFAULT 'pending',
                reason TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        rs = client.execute(
            "SELECT video_id, title, style, draft_text, status, updated_at FROM book_drafts WHERE video_id = ?",
            [video_id],
        )
        if not rs.rows:
            return None
        row = rs.rows[0]
        return {
            "video_id": row[0],
            "title": row[1],
            "style": row[2],
            "draft_text": row[3],
            "status": row[4] or "draft",
            "updated_at": row[5],
        }
    except Exception as e:
        logger.error(f"Error getting book draft for {video_id}: {e}")
        return None
    finally:
        client.close()


def save_book_draft(video_id: str, title: str, draft_text: str, style: str = "book", status: str = "draft") -> bool:
    """Upsert a polished/edited book draft into Turso DB with automatic retry."""
    if not video_id or not draft_text:
        return False
    last_err = None
    for attempt in range(3):
        client = None
        try:
            client = get_db_client()
            try:
                client.execute(
                    """INSERT INTO book_drafts (video_id, title, style, draft_text, status, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(video_id) DO UPDATE SET
                           title = excluded.title,
                           style = excluded.style,
                           draft_text = excluded.draft_text,
                           status = excluded.status,
                           updated_at = excluded.updated_at""",
                    [video_id, title or "", style, draft_text, status, time.time()],
                )
            except Exception as ie:
                if "no such table" in str(ie).lower():
                    client.execute(
                        """CREATE TABLE IF NOT EXISTS book_drafts (
                            video_id TEXT PRIMARY KEY,
                            title TEXT,
                            style TEXT DEFAULT 'book',
                            draft_text TEXT,
                            status TEXT DEFAULT 'draft',
                            updated_at REAL
                        )"""
                    )
                    client.execute(
                        """INSERT INTO book_drafts (video_id, title, style, draft_text, status, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?)
                           ON CONFLICT(video_id) DO UPDATE SET
                               title = excluded.title,
                               style = excluded.style,
                               draft_text = excluded.draft_text,
                               status = excluded.status,
                               updated_at = excluded.updated_at""",
                        [video_id, title or "", style, draft_text, status, time.time()],
                    )
                else:
                    raise
            return True
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
        finally:
            if client:
                try:
                    client.close()
                except Exception:
                    pass
    logger.error(f"Error saving book draft for {video_id}: {last_err}")
    return False


def get_polished_draft_ids() -> set:
    """Return set of video_ids that already have a polished draft in book_drafts."""
    try:
        client = get_db_client()
    except Exception:
        return set()
    try:
        client.execute(
            """CREATE TABLE IF NOT EXISTS book_drafts (
                video_id TEXT PRIMARY KEY,
                title TEXT,
                style TEXT DEFAULT 'book',
                draft_text TEXT,
                status TEXT DEFAULT 'draft',
                updated_at REAL
            )""",
            """CREATE TABLE IF NOT EXISTS repaired_videos (
                video_id TEXT PRIMARY KEY,
                lines_fixed INTEGER DEFAULT 0,
                repaired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            """CREATE TABLE IF NOT EXISTS retranscribe_audit (
                video_id TEXT PRIMARY KEY,
                status TEXT DEFAULT 'pending',
                reason TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        rs = client.execute("SELECT video_id FROM book_drafts")
        return {row[0] for row in rs.rows}
    except Exception as e:
        logger.error(f"Error listing book_drafts: {e}")
        return set()
    finally:
        client.close()
