"""
Assabiqoon Official Gemini YouTube-URL Re-Transcription Engine
- 100% official Google Gemini API + YouTube Data API v3.
- ZERO yt-dlp, ZERO cookies.txt, ZERO ffmpeg, ZERO disk downloads, ZERO bot-checks!
- Uses `VideoMetadata(start_offset, end_offset, fps=0.05)` + `MEDIA_RESOLUTION_LOW`
  (~1,730 tokens/min — ~10% cheaper than raw audio MP3 upload!)
- Saves straight to Turso Cloud DB (`retranscribe_audit.reason = 'gemini_audio_v1'`),
  with local cache fallback (`backend/cache/gemini_audio_done/`) and Auto-Stop on quota exhaustion.

Usage:
  python -u retranscribe_gemini_yturl.py --workers 4 --reverse --limit 0
  python -u retranscribe_gemini_yturl.py --video-id <VIDEO_ID>
"""
import os
import re
import sys
import json
import time
import argparse
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

load_dotenv(".env")

import requests
from google import genai
from google.genai import types

from retranscribe_gemini_audio import (
    TursoHTTP,
    DONE_CACHE_DIR,
    normalize_thai,
    fmt_ts,
    parse_json_array,
    load_gemini_keys,
    load_channel_videos,
    save_video_transcript,
    _load_skipped_ids,
    _record_skipped_id,
)

CHUNK_SECONDS = 720  # 12 minutes per chunk (~20.8K prompt tokens at fps=0.05, LOW)
DURATION_CACHE_FILE = os.path.join("backend", "cache", "yt_durations_cache.json")
GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
    "gemini-3.5-flash",
)

TRANSCRIBE_PROMPT = """คุณคือผู้เชี่ยวชาญถอดเสียงบรรยายศาสนาอิสลาม (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ)
จงฟังเสียงในช่วงเวลานี้ของคลิปและถอดคำพูดออกมาแบบ **คำต่อคำ (Verbatim) ห้ามย่อความ ห้ามตัดเนื้อหา ห้ามแปลภาษา** พร้อมระบุเวลาเริ่มต้น (วินาทีจากต้นช่วงนี้) ทุกๆ ~10-25 วินาที:

กฎสำคัญ:
1. ช่วงพูดภาษาไทย: ถอดเป็นประโยคภาษาไทยปกติ (ไม่ต้องเว้นวรรคระหว่างทุกคำ) สะกดถูกต้อง และใช้คำทับศัพท์อิสลามมาตรฐาน (เช่น อัลลอฮ์, ซุบฮานะฮูวะตะอาลา, เราะซูลุลลอฮ์, ศ็อลลัลลอฮุอะลัยฮิวะซัลลัม, อัลกุรอาน, อัสซุนนะฮ์, หะดีษ, เตาฮีด, ชิริก, บิดอะฮ์, อะกีดะฮ์, ฟิกฮ์, ดุอาอ์, สะลัฟ, ศอฮาบะฮ์, อิบนุลก็อยยิม, อิบนุตัยมียะฮ์, เราะฮิมะฮุลลอฮ์, โลกอาคิเราะฮ์, ศรัทธา, เร้นลับ)
2. ช่วงอ่านดุอาอ์ / คุฏบะฮ์ / อายะฮ์อัลกุรอาน / หะดีษภาษาอาหรับ:
   - หากคลิปเป็นภาษาอาหรับล้วน ให้ถอดเป็นภาษาอาหรับที่ถูกต้อง
   - หากเป็นคลิปภาษาไทยที่มีท่อนอาหรับแทรก ให้ถอดเป็นคำทับศัพท์ไทยมาตรฐาน (เช่น บิสมิลลาฮิรเราะห์มานิรเราะฮีม, อัลฮัมดุลิลลาฮิ ร็อบบิลอาละมีน) หรือภาษาอาหรับที่ถูกต้อง
3. ช่วงพูดภาษาอังกฤษ: **ถอดเป็นภาษาอังกฤษตามเสียงพูดจริง ห้ามแปลเป็นไทย**
4. ตอบกลับเป็น JSON array เท่านั้น รูปแบบ:
[{"s": 0, "t": "ข้อความช่วงแรก..."}, {"s": 18, "t": "ข้อความช่วงถัดไป..."}]
โดย "s" คือวินาทีเริ่มต้น (จำนวนเต็มเริ่มจาก 0 ถึงไม่เกินความยาวช่วงนี้)"""

PERMANENT_GEMINI_YT_ERR = (
    "video is private",
    "private video",
    "video unavailable",
    "not found",
    "cannot be accessed",
    "does not exist",
    "permission denied",
    "age-restricted",
)

_STOP_EVENT = threading.Event()
_STOP_REASON = ""


def _trigger_stop(reason: str):
    global _STOP_REASON
    if not _STOP_EVENT.is_set():
        _STOP_REASON = reason
        _STOP_EVENT.set()
        print(f"\n[AUTO-STOP] {reason}\n", flush=True)


def parse_iso_duration(dur_str: str) -> int:
    if not dur_str:
        return 0
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", dur_str)
    if not m:
        return 0
    h = int(m.group(1) or 0)
    mi = int(m.group(2) or 0)
    s = int(m.group(3) or 0)
    return h * 3600 + mi * 60 + s


def load_duration_cache() -> dict:
    if os.path.exists(DURATION_CACHE_FILE):
        try:
            d = json.load(open(DURATION_CACHE_FILE, encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def save_duration_cache(cache: dict):
    os.makedirs(os.path.dirname(DURATION_CACHE_FILE), exist_ok=True)
    with open(DURATION_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)


def fetch_missing_durations(video_ids: list, dur_cache: dict) -> tuple:
    """Batch-fetch official durations & privacyStatus via YouTube Data API v3 (50 IDs/call)."""
    yt_key = (os.environ.get("YOUTUBE_API_KEY") or "").strip()
    if not yt_key:
        print("[YouTubeAPI] Missing YOUTUBE_API_KEY in .env!", flush=True)
        return dur_cache, set()

    missing = [v for v in video_ids if v not in dur_cache]
    if not missing:
        return dur_cache, set()

    print(f"[YouTubeAPI] Fetching official durations for {len(missing)} videos ({(len(missing)+49)//50} calls)...", flush=True)
    newly_skipped = set()
    for i in range(0, len(missing), 50):
        batch = missing[i : i + 50]
        try:
            r = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "contentDetails,status", "id": ",".join(batch), "key": yt_key},
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            found_map = {it["id"]: it for it in data.get("items", [])}
            for vid in batch:
                it = found_map.get(vid)
                if not it:
                    dur_cache[vid] = {"dur": 0, "status": "missing"}
                    newly_skipped.add(vid)
                    _record_skipped_id(vid, "deleted_or_private_api")
                    continue
                status = it.get("status", {}).get("privacyStatus", "")
                dur_s = parse_iso_duration(it.get("contentDetails", {}).get("duration", ""))
                dur_cache[vid] = {"dur": dur_s, "status": status}
                if status != "public" or dur_s <= 0:
                    newly_skipped.add(vid)
                    _record_skipped_id(vid, f"non_public_{status}_{dur_s}s")
        except Exception as e:
            print(f"  [YouTubeAPI batch err] {str(e)[:120]}", flush=True)
    save_duration_cache(dur_cache)
    print(f"[YouTubeAPI] Cached {len(dur_cache)} durations | newly skipped (private/deleted/live): {len(newly_skipped)}", flush=True)
    return dur_cache, newly_skipped


class GeminiYTUrlPool:
    def __init__(self, keys: list):
        if not keys:
            raise RuntimeError("No GEMINI_API_KEYS found in .env")
        self.clients = [genai.Client(api_key=k, http_options={"timeout": 120000}) for k in keys]
        self.slots = [(ki, m) for m in GEMINI_MODELS for ki in range(len(keys))]
        self.cooldown_until = {}
        self.dead_slots = set()
        self._lock = threading.Lock()
        self._cursor = 0
        print(f"[GeminiYTUrlPool] {len(keys)} key(s) x {len(GEMINI_MODELS)} models = {len(self.slots)} slots", flush=True)

    def _pick_slot(self):
        now = time.time()
        with self._lock:
            n = len(self.slots)
            for _ in range(n):
                slot = self.slots[self._cursor % n]
                self._cursor += 1
                if slot in self.dead_slots:
                    continue
                if self.cooldown_until.get(slot, 0) <= now:
                    return slot
            alive = [s for s in self.slots if s not in self.dead_slots]
            if not alive:
                return None
            soonest = min(alive, key=lambda s: self.cooldown_until.get(s, 0))
            wait_s = max(1.0, self.cooldown_until.get(soonest, now) - now)
            return ("WAIT", min(wait_s, 30.0))

    def transcribe_yt_chunk(self, vid: str, title: str, start_s: int, end_s: int, chunk_idx: int, total_chunks: int):
        yt_url = f"https://www.youtube.com/watch?v={vid}"
        prompt = f"ชื่อคลิป: {title}\nส่วนที่ {chunk_idx + 1}/{total_chunks} (ความยาวช่วงนี้ {end_s - start_s} วินาที)\n\n{TRANSCRIBE_PROMPT}"
        part_video = types.Part(
            file_data=types.FileData(file_uri=yt_url),
            video_metadata=types.VideoMetadata(
                start_offset=f"{start_s}s",
                end_offset=f"{end_s}s",
                fps=0.05,
            ),
        )
        part_text = types.Part(text=prompt)
        cfg = types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
        )

        max_attempts = max(24, len(self.slots) * 2)
        bad_req_hits = 0
        for _ in range(max_attempts):
            if _STOP_EVENT.is_set():
                return [], "stopped"
            pick = self._pick_slot()
            if pick is None:
                return [], "all_dead"
            if isinstance(pick, tuple) and pick[0] == "WAIT":
                time.sleep(pick[1])
                continue

            ki, model_name = pick
            try:
                resp = self.clients[ki].models.generate_content(
                    model=model_name,
                    contents=types.Content(parts=[part_video, part_text]),
                    config=cfg,
                )
                items = parse_json_array((resp.text or "").strip())
                if items:
                    return items, f"k{ki+1}/{model_name}"
                with self._lock:
                    self.cooldown_until[(ki, model_name)] = time.time() + 10
            except Exception as e:
                msg = str(e)
                ml = msg.lower()
                if any(p in ml for p in PERMANENT_GEMINI_YT_ERR) or "the caller does not have permission" in ml:
                    return [], "yt_unavailable"
                if "400" in msg or "invalid_argument" in ml:
                    bad_req_hits += 1
                    print(f"  [k{ki+1}/{model_name} 400 #{bad_req_hits}] {vid} {start_s}-{end_s}s: {msg[:180]}", flush=True)
                    if bad_req_hits >= 2:
                        return [], "bad_request_400"
                    continue
                if "404" in msg or "NOT_FOUND" in msg or "API_KEY_INVALID" in msg or "403" in msg or "PERMISSION_DENIED" in msg:
                    with self._lock:
                        self.dead_slots.add((ki, model_name))
                elif "429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg or "UNAVAILABLE" in msg:
                    with self._lock:
                        self.cooldown_until[(ki, model_name)] = time.time() + 45
                else:
                    print(f"  [k{ki+1}/{model_name} err] {msg[:100]}", flush=True)
                    with self._lock:
                        self.cooldown_until[(ki, model_name)] = time.time() + 20
        return [], "rate_limited"


def process_one_video(vid: str, title: str, duration_s: int, db: TursoHTTP, pool: GeminiYTUrlPool, local_only: bool = False):
    t0 = time.time()
    if _STOP_EVENT.is_set():
        return (vid, "stopped", _STOP_REASON, 0.0)

    os.makedirs(DONE_CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(DONE_CACHE_DIR, f"{vid}.json")

    if os.path.exists(cache_file):
        try:
            cached = json.load(open(cache_file, encoding="utf-8"))
            rows = [tuple(x) for x in cached.get("rows", [])]
            if rows:
                save_video_transcript(db, vid, rows)
                os.remove(cache_file)
                return (vid, "ok", f"synced from cache ({len(rows)} segs)", time.time() - t0)
        except Exception as e:
            return (vid, "failed", f"cache sync err: {str(e)[:90]}", time.time() - t0)

    if duration_s <= 0:
        return (vid, "skipped", "duration=0", time.time() - t0)

    ranges = []
    pos = 0
    while pos < duration_s:
        rem = duration_s - pos
        # Merge short trailing tail (< 45s) into the previous chunk so fps=0.05 never triggers 400 INVALID_ARGUMENT
        if ranges and rem < 45:
            prev_s, _ = ranges[-1]
            ranges[-1] = (prev_s, duration_s)
            break
        end_s = min(duration_s, pos + CHUNK_SECONDS)
        if end_s - pos >= 20 or not ranges:
            ranges.append((pos, end_s))
        pos += CHUNK_SECONDS

    def _do_chunk(c_idx, start_s, end_s):
        items, used = pool.transcribe_yt_chunk(vid, title, start_s, end_s, c_idx, len(ranges))
        if not items:
            return ([], used, False)
        c_rows = []
        chunk_len = end_s - start_s
        for it in items:
            if not isinstance(it, dict):
                continue
            txt = str(it.get("t") or it.get("text") or "").strip()
            if not txt:
                continue
            raw_s = it.get("s", it.get("start", 0))
            try:
                local_s = float(raw_s)
            except Exception:
                local_s = 0.0
            local_s = max(0.0, min(local_s, chunk_len + 30.0))
            abs_s = round(start_s + local_s, 2)
            c_rows.append((abs_s, fmt_ts(abs_s), txt, normalize_thai(txt)))
        return (c_rows, used, True)

    rows = []
    used_models = set()
    failed_chunks = 0
    last_err = ""
    with ThreadPoolExecutor(max_workers=min(2, len(ranges))) as cpool:
        cfuts = [cpool.submit(_do_chunk, i, s, e) for i, (s, e) in enumerate(ranges)]
        for cf in cfuts:
            c_rows, used, ok_c = cf.result()
            if not ok_c:
                failed_chunks += 1
                last_err = used
            else:
                rows.extend(c_rows)
                used_models.add(used)

    if last_err == "yt_unavailable":
        _record_skipped_id(vid, "gemini_yt_unavailable")
        return (vid, "skipped", "yt_unavailable", time.time() - t0)
    if last_err == "all_dead":
        return (vid, "all_dead", "All Gemini (key, model) slots are dead", time.time() - t0)
    if last_err == "stopped":
        return (vid, "stopped", _STOP_REASON, time.time() - t0)
    # Only abort on real rate_limited; if just 1 chunk hit bad_request_400 on a multi-chunk clip, keep the rest!
    if failed_chunks > 0 and (last_err != "bad_request_400" or failed_chunks > max(1, len(ranges) // 4)):
        return (vid, "rate_limited", f"{failed_chunks}/{len(ranges)} chunks failed ({last_err})", time.time() - t0)
    if not rows:
        return (vid, "failed", "0 transcript lines returned", time.time() - t0)

    rows.sort(key=lambda x: x[0])
    with open(cache_file, "w", encoding="utf-8") as cf:
        json.dump({"video_id": vid, "title": title, "rows": rows}, cf, ensure_ascii=False)

    if local_only:
        return (vid, "ok", f"{len(ranges)} chunks, {len(rows)} segs ({','.join(sorted(used_models)[:2])}) [Local-only]", time.time() - t0)

    try:
        save_video_transcript(db, vid, rows)
        try:
            os.remove(cache_file)
        except Exception:
            pass
        return (vid, "ok", f"{len(ranges)} chunks, {len(rows)} segs ({','.join(sorted(used_models)[:2])}) [Turso]", time.time() - t0)
    except Exception:
        return (vid, "ok", f"{len(ranges)} chunks, {len(rows)} segs ({','.join(sorted(used_models)[:2])}) [Cached locally]", time.time() - t0)


def main():
    parser = argparse.ArgumentParser(description="Official Gemini YouTube-URL Re-Transcription (Zero cookies/yt-dlp/ffmpeg)")
    parser.add_argument("--workers", type=int, default=4, help="Parallel video workers (default: 4)")
    parser.add_argument("--limit", type=int, default=0, help="Max videos this run (0 = unlimited)")
    parser.add_argument("--reverse", action="store_true", help="Process oldest videos first")
    parser.add_argument("--video-id", type=str, default="", help="Transcribe a single video_id")
    parser.add_argument("--local-only", action="store_true", help="Save transcripts locally only (0 Turso writes)")
    parser.add_argument("--channel-cache", type=str, default="", help="Optional path to channel_videos_*.json.gz for another channel")
    args = parser.parse_args()

    db = TursoHTTP()
    if args.channel_cache:
        import gzip
        with gzip.open(args.channel_cache, "rt", encoding="utf-8") as cf:
            all_vids = [(v["id"], v.get("title", v["id"])) for v in json.load(cf) if v.get("id")]
    else:
        all_vids = load_channel_videos()
    title_map = dict(all_vids)
    dur_cache = load_duration_cache()

    if args.video_id:
        todo_raw = [(args.video_id, title_map.get(args.video_id, args.video_id))]
    else:
        rs = db.exec(["SELECT video_id FROM retranscribe_audit WHERE status = 'done' AND reason LIKE 'gemini_audio%'"])[0]["response"]["result"]["rows"]
        done_ids = {r[0]["value"] for r in rs}
        cached_ids = {os.path.splitext(fn)[0] for fn in os.listdir(DONE_CACHE_DIR) if fn.endswith(".json")} if os.path.isdir(DONE_CACHE_DIR) else set()
        skipped_ids = _load_skipped_ids()
        todo_raw = [(vid, title) for vid, title in all_vids if vid not in done_ids and vid not in cached_ids and vid not in skipped_ids]
        if args.reverse:
            todo_raw = list(reversed(todo_raw))
        print(f"[GeminiYTUrl] Done(Turso)={len(done_ids)} | Cached(Local)={len(cached_ids)} | Skipped={len(skipped_ids)} | Total={len(all_vids)} | Candidates={len(todo_raw)}", flush=True)

    # Fetch exact durations & filter private/deleted via official YouTube Data API v3
    dur_cache, newly_skipped = fetch_missing_durations([v for v, _ in todo_raw], dur_cache)
    todo = []
    for vid, title in todo_raw:
        if vid in newly_skipped:
            continue
        info = dur_cache.get(vid, {})
        dur_s = int(info.get("dur") or 0)
        st = info.get("status", "")
        if st == "public" and dur_s > 0:
            todo.append((vid, title, dur_s))

    if args.limit > 0:
        todo = todo[: args.limit]
    print(f"[GeminiYTUrl] Public playable queued={len(todo)} | Workers={args.workers} | Chunk={CHUNK_SECONDS}s | fps=0.05 LOW", flush=True)
    if not todo:
        print("[GeminiYTUrl] Nothing queued!", flush=True)
        return

    pool = GeminiYTUrlPool(load_gemini_keys())
    ok = 0
    failed = 0
    rate_limited = 0
    skipped = 0
    consec_dead_or_rl = 0
    t_all = time.time()

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        fut_map = {ex.submit(process_one_video, vid, title, dur_s, db, pool, args.local_only): (vid, title) for vid, title, dur_s in todo}
        for idx, fut in enumerate(as_completed(fut_map), 1):
            vid, title = fut_map[fut]
            v, status, detail, elapsed = fut.result()
            if status == "ok":
                ok += 1
                consec_dead_or_rl = 0
                rate_hr = ok / max(1e-4, (time.time() - t_all) / 3600.0)
                print(f"[{idx}/{len(todo)}] OK ({elapsed:.1f}s) {v} | {detail} | {rate_hr:.1f} vids/hr | {title[:45]}", flush=True)
            elif status == "skipped":
                skipped += 1
                print(f"[{idx}/{len(todo)}] SKIP ({elapsed:.1f}s) {v} | {detail}", flush=True)
            elif status in ("rate_limited", "all_dead"):
                rate_limited += 1
                consec_dead_or_rl += 1
                print(f"[{idx}/{len(todo)}] {status.upper()} ({elapsed:.1f}s) {v} | {detail}", flush=True)
                if consec_dead_or_rl >= 4:
                    _trigger_stop(f"Gemini quota exhausted ({consec_dead_or_rl} consecutive {status}). Stopping cleanly until daily reset (15:00 Bangkok).")
            elif status == "stopped":
                pass
            else:
                failed += 1
                print(f"[{idx}/{len(todo)}] FAIL ({elapsed:.1f}s) {v} | {detail}", flush=True)
            if _STOP_EVENT.is_set():
                for pending_f in fut_map:
                    pending_f.cancel()
                break

    print(f"[GeminiYTUrl FINISHED] OK={ok} | Skip={skipped} | RL={rate_limited} | Fail={failed} | Elapsed={(time.time()-t_all)/60:.1f}m", flush=True)
    if _STOP_EVENT.is_set():
        print(f"[GeminiYTUrl STOPPED EARLY] {_STOP_REASON}", flush=True)
        sys.exit(2)


if __name__ == "__main__":
    main()
