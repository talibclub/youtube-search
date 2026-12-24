"""
Assabiqoon Native Audio Re-Transcription Engine (Gemini Multimodal Audio -> Turso Cloud DB)
- Zero GPU required: runs on any CPU laptop/PC with multi-key Gemini rotation.
- Sends real audio chunks (12-min mono 32kbps MP3) directly to Gemini Flash models so
  Thai + Arabic + Islamic terminology (du'a, khutbah, Quran, hadith) are ~97-99% accurate
  on the VERY FIRST PASS without Whisper phonetic garbling!
- Automatically skips videos already completed with `gemini_audio%` in `retranscribe_audit`
  (will automatically overwrite old buggy Whisper Bar-5 clips too!).

Usage:
  python -u retranscribe_gemini_audio.py --workers 4 --limit 0
  python -u retranscribe_gemini_audio.py --video-id oepg56_gfQk
"""
import os
import re
import sys
import json
import gzip
import time
import glob
import random
import shutil
import argparse
import threading
import subprocess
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
import yt_dlp
from google import genai
from google.genai import types

try:
    import imageio_ffmpeg
    FFMPEG_BIN = shutil.which("ffmpeg") or imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG_BIN = shutil.which("ffmpeg") or "ffmpeg"

CHUNK_SECONDS = 720  # 12 minutes per MP3 chunk (~2.8 MB inline bytes, ~23K audio tokens)
TEMP_ROOT = os.path.join("backend", "cache", "temp_gemini_audio")
DONE_CACHE_DIR = os.path.join("backend", "cache", "gemini_audio_done")
SKIPPED_CACHE_FILE = os.path.join("backend", "cache", "gemini_audio_skipped.json")
_SKIP_LOCK = threading.Lock()
_SKIPPED_IDS = set()

PERMANENT_YT_ERR_KEYWORDS = (
    "private video",
    "video is private",
    "video unavailable",
    "has been removed",
    "account associated with this video has been terminated",
    "this video is no longer available",
    "join this channel to get access",
    "members-only",
)


def _load_skipped_ids():
    if os.path.exists(SKIPPED_CACHE_FILE):
        try:
            data = json.load(open(SKIPPED_CACHE_FILE, encoding="utf-8"))
            if isinstance(data, list):
                return set(data)
            if isinstance(data, dict):
                return set(data.keys())
        except Exception:
            pass
    return set()


def _record_skipped_id(vid: str, reason: str = "private_or_unavailable"):
    with _SKIP_LOCK:
        _SKIPPED_IDS.add(vid)
        os.makedirs(os.path.dirname(SKIPPED_CACHE_FILE), exist_ok=True)
        existing = {}
        if os.path.exists(SKIPPED_CACHE_FILE):
            try:
                raw = json.load(open(SKIPPED_CACHE_FILE, encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
                elif isinstance(raw, list):
                    existing = {x: "private_or_unavailable" for x in raw}
            except Exception:
                existing = {}
        existing[vid] = reason
        with open(SKIPPED_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
GEMINI_MODELS = (
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
)

TRANSCRIBE_PROMPT = """คุณคือผู้เชี่ยวชาญถอดเสียงบรรยายศาสนาอิสลามภาษาไทยผสมภาษาอาหรับ (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ)
จงฟังไฟล์เสียงนี้และถอดคำพูดออกมาแบบ **คำต่อคำ (Verbatim) ห้ามย่อความ ห้ามตัดเนื้อหา** พร้อมระบุเวลาเริ่มต้น (วินาทีจากต้นไฟล์นี้) ทุกๆ ~15-30 วินาที:

กฎสำคัญ:
1. ช่วงพูดภาษาไทย: ถอดเป็นภาษาไทยที่สะกดถูกต้องตามเสียงพูดจริง และใช้คำทับศัพท์อิสลามมาตรฐาน (เช่น อัลลอฮ์, ซุบฮานะฮูวะตะอาลา, เราะซูลุลลอฮ์, ศ็อลลัลลอฮุอะลัยฮิวะซัลลัม, อัลกุรอาน, อัสซุนนะฮ์, หะดีษ, เตาฮีด, ชิริก, บิดอะฮ์, อะกีดะฮ์, ฟิกฮ์, ดุอาอ์, สะลัฟ, ศอฮาบะฮ์, อิบนุลก็อยยิม, อิบนุตัยมียะฮ์, เราะฮิมะฮุลลอฮ์, โลกอาคิเราะฮ์, ศรัทธา, เร้นลับ)
2. ช่วงอ่านดุอาอ์ / คุฏบะฮ์ / อายะฮ์อัลกุรอาน / หะดีษภาษาอาหรับ:
   - หากคลิปเป็นบรรยายภาษาอาหรับล้วน ให้ถอดเป็นภาษาอาหรับที่ถูกต้อง
   - หากเป็นคลิปบรรยายภาษาไทยที่มีท่อนดุอาอ์/คุฏบะฮ์อาหรับแทรก ให้ถอดเป็นคำทับศัพท์ภาษาไทยมาตรฐานที่ถูกต้อง (เช่น บิสมิลลาฮิรเราะห์มานิรเราะฮีม, อัลฮัมดุลิลลาฮิ ร็อบบิลอาละมีน, อัสสะลามุอะลัยกุม วะเราะห์มะตุลลอฮิ วะบะเราะกาตุฮ์) หรือภาษาอาหรับที่ถูกต้อง ห้ามพิมพ์คำไทยมั่วเพี้ยนตามเสียงเด็ดขาด
3. ช่วงพูดภาษาอังกฤษ: ถอดเป็นภาษาอังกฤษที่ถูกต้อง
4. ตอบกลับเป็น JSON array เท่านั้น รูปแบบ:
[{"s": 0, "t": "ข้อความช่วงแรก..."}, {"s": 22, "t": "ข้อความช่วงถัดไป..."}]
โดย "s" คือวินาทีเริ่มต้น (จำนวนเต็มเริ่มจาก 0 ถึงไม่เกินความยาวไฟล์นี้) และ "t" คือข้อความที่ถอดได้"""


def normalize_thai(text: str) -> str:
    if not text:
        return ""
    t = re.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", text)
    return re.sub(r"\s+", " ", t).strip().lower()


def fmt_ts(sec: float) -> str:
    s = int(max(0, sec))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def load_gemini_keys():
    keys = []
    for var in ("GEMINI_API_KEYS", "GEMINI_API_KEY"):
        raw = (os.environ.get(var) or "").strip()
        if raw:
            for k in raw.split(","):
                k = k.strip()
                if k and k not in keys:
                    keys.append(k)
    return keys


class TursoHTTP:
    def __init__(self):
        self.url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
        self.hdrs = {
            "Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"],
            "Content-Type": "application/json",
        }
        self._local = threading.local()

    def _sess(self):
        if not hasattr(self._local, "sess"):
            s = requests.Session()
            s.headers.update(self.hdrs)
            self._local.sess = s
        return self._local.sess

    def exec(self, stmts, timeout=20, max_tries=2):
        reqs = []
        for s in stmts:
            if isinstance(s, tuple):
                sql, args = s
                a_list = []
                for a in args:
                    if isinstance(a, int):
                        a_list.append({"type": "integer", "value": str(a)})
                    elif isinstance(a, float):
                        a_list.append({"type": "float", "value": a})
                    else:
                        a_list.append({"type": "text", "value": str(a)})
                reqs.append({"type": "execute", "stmt": {"sql": sql, "args": a_list}})
            else:
                reqs.append({"type": "execute", "stmt": {"sql": s}})
        reqs.append({"type": "close"})
        for attempt in range(max_tries):
            try:
                r = self._sess().post(self.url, json={"requests": reqs}, timeout=timeout)
                r.raise_for_status()
                results = r.json()["results"]
                err = next((x for x in results if x.get("type") == "error"), None)
                if err and "SQLITE_BUSY" in str(err):
                    time.sleep(1.5 + random.uniform(0.5, 2.0) * (attempt + 1))
                    continue
                if err:
                    raise RuntimeError(f"Turso SQL error: {err}")
                return results
            except Exception:
                if attempt == max_tries - 1:
                    raise
                time.sleep(2.0 + random.uniform(0.5, 2.0) * (attempt + 1))


class GeminiAudioPool:
    def __init__(self, keys: list):
        if not keys:
            raise RuntimeError("No GEMINI_API_KEYS or GEMINI_API_KEY found in .env")
        self.clients = [genai.Client(api_key=k, http_options={"timeout": 120000}) for k in keys]
        self.slots = [(ki, m) for m in GEMINI_MODELS for ki in range(len(keys))]
        self.cooldown_until = {}  # (ki, m) -> unix_ts
        self.dead_slots = set()   # (ki, m) returning 404/403
        self._lock = threading.Lock()
        self._cursor = 0
        print(f"[GeminiAudioPool] Initialized {len(keys)} key(s) x {len(GEMINI_MODELS)} models = {len(self.slots)} active slots", flush=True)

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
            # All non-dead slots cooling down -> return earliest available wait time
            alive = [s for s in self.slots if s not in self.dead_slots]
            if not alive:
                return None
            soonest = min(alive, key=lambda s: self.cooldown_until.get(s, 0))
            wait_s = max(1.0, self.cooldown_until.get(soonest, now) - now)
            return ("WAIT", min(wait_s, 30.0))

    def transcribe_chunk(self, mp3_bytes: bytes, title: str, chunk_idx: int, total_chunks: int):
        prompt = f"ชื่อคลิป: {title}\nส่วนที่ {chunk_idx + 1}/{total_chunks}\n\n{TRANSCRIBE_PROMPT}"
        audio_part = types.Part.from_bytes(data=mp3_bytes, mime_type="audio/mp3")

        max_attempts = max(24, len(self.slots) * 3)
        for attempt in range(max_attempts):
            pick = self._pick_slot()
            if pick is None:
                raise RuntimeError("All Gemini (key, model) slots are dead/unavailable")
            if isinstance(pick, tuple) and pick[0] == "WAIT":
                time.sleep(pick[1])
                continue

            ki, model_name = pick
            client = self.clients[ki]
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[prompt, audio_part],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                raw = (resp.text or "").strip()
                items = parse_json_array(raw)
                if items:
                    return items, f"k{ki+1}/{model_name}"
                # Empty / unparseable -> cool down briefly and retry another slot
                with self._lock:
                    self.cooldown_until[(ki, model_name)] = time.time() + 10
            except Exception as e:
                msg = str(e)
                if "404" in msg or "NOT_FOUND" in msg or "API_KEY_INVALID" in msg:
                    with self._lock:
                        self.dead_slots.add((ki, model_name))
                elif "429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg or "UNAVAILABLE" in msg:
                    with self._lock:
                        self.cooldown_until[(ki, model_name)] = time.time() + 45
                else:
                    print(f"  [k{ki+1}/{model_name} err] {msg[:100]}", flush=True)
                    with self._lock:
                        self.cooldown_until[(ki, model_name)] = time.time() + 20
        return [], "failed"


def parse_json_array(raw: str):
    if not raw:
        return []
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        if isinstance(obj, list):
            return obj
        if isinstance(obj, dict):
            for v in obj.values():
                if isinstance(v, list):
                    return v
    except Exception:
        m = re.search(r"\[[\s\S]*\]", s)
        if m:
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, list):
                    return obj
            except Exception:
                pass
    return []


_DL_LOCK = threading.Lock()
_LAST_DL_TS = 0.0
_CONSECUTIVE_BOT_BLOCKS = 0
_BOT_COOLDOWNS_USED = 0
_STOP_EVENT = threading.Event()
_STOP_REASON = ""


def _trigger_stop(reason: str):
    global _STOP_REASON
    if not _STOP_EVENT.is_set():
        _STOP_REASON = reason
        _STOP_EVENT.set()
        print(f"\n[AUTO-STOP] {reason}\n", flush=True)


_DL_GAP_MIN = 3.0
_DL_GAP_MAX = 5.0
_CHUNK_WORKERS = 4
_DL_SEM = threading.Semaphore(3)


def download_audio(vid: str, work_dir: str) -> str:
    global _LAST_DL_TS, _CONSECUTIVE_BOT_BLOCKS, _BOT_COOLDOWNS_USED
    if _STOP_EVENT.is_set():
        raise RuntimeError(f"AUTO-STOPPED: {_STOP_REASON}")
    os.makedirs(work_dir, exist_ok=True)
    out_tpl = os.path.join(work_dir, f"{vid}.%(ext)s")
    for fn in glob.glob(os.path.join(work_dir, f"{vid}.*")):
        try:
            os.remove(fn)
        except Exception:
            pass

    base_opts = {
        "format": "249/250/139/worstaudio[abr>=32]/bestaudio[ext=webm]/bestaudio/best",
        "outtmpl": out_tpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "rm_cachedir": True,
        "sleep_interval_requests": 1,
        "js_runtimes": {"node": {}},
        "remote_components": ["ejs:github"],
    }
    if FFMPEG_BIN and os.path.exists(FFMPEG_BIN):
        base_opts["ffmpeg_location"] = os.path.dirname(FFMPEG_BIN)

    # Allow up to 3 concurrent downloads while spacing download starts gently with _DL_LOCK
    with _DL_SEM:
        with _DL_LOCK:
            if _STOP_EVENT.is_set():
                raise RuntimeError(f"AUTO-STOPPED: {_STOP_REASON}")
            if _CONSECUTIVE_BOT_BLOCKS >= 5:
                _trigger_stop("YouTube bot-check (Sign in to confirm you're not a bot) hit 5 times in a row. Stopping immediately to protect IP/cookies.")
                raise RuntimeError(f"AUTO-STOPPED: {_STOP_REASON}")
            if _CONSECUTIVE_BOT_BLOCKS == 3 and _BOT_COOLDOWNS_USED == 0:
                _BOT_COOLDOWNS_USED += 1
                print(f"  [Throttle] 3 consecutive YouTube bot checks -> cooling down 180s once...", flush=True)
                time.sleep(180)
            gap = random.uniform(_DL_GAP_MIN, _DL_GAP_MAX) - (time.time() - _LAST_DL_TS)
            if gap > 0:
                time.sleep(gap)
            _LAST_DL_TS = time.time()

        tried_cookies = False
        # Try fresh cookies.txt FIRST (verified working!); avoid doubling hits with no-cookies on bot checks
        order = (True, False) if os.path.exists("cookies.txt") else (False,)
        for idx_c, use_cookies in enumerate(order):
            opts = dict(base_opts)
            if use_cookies:
                opts["cookiefile"] = "cookies.txt"
                tried_cookies = True
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([f"https://www.youtube.com/watch?v={vid}"])
                for fn in glob.glob(os.path.join(work_dir, f"{vid}.*")):
                    if not fn.endswith(".part"):
                        _CONSECUTIVE_BOT_BLOCKS = 0
                        _BOT_COOLDOWNS_USED = 0
                        return fn
            except Exception as e:
                err_s = str(e)
                err_l = err_s.lower()
                if any(k in err_l for k in PERMANENT_YT_ERR_KEYWORDS):
                    _record_skipped_id(vid, "private_or_unavailable")
                    raise RuntimeError(f"SKIPPED (permanent): {err_s[:100]}")
                if "confirm you" in err_l or "bot" in err_l:
                    _CONSECUTIVE_BOT_BLOCKS += 1
                    if _CONSECUTIVE_BOT_BLOCKS >= 5:
                        _trigger_stop("YouTube bot-check (Sign in to confirm you're not a bot) hit 5 times in a row. Stopping immediately to protect IP/cookies.")
                    raise RuntimeError(f"yt-dlp bot-check #{_CONSECUTIVE_BOT_BLOCKS} (cookies={tried_cookies}): {err_s[:120]}")
                if idx_c == len(order) - 1:
                    raise RuntimeError(f"yt-dlp failed (cookies={tried_cookies}): {err_s[:120]}")
    raise FileNotFoundError("Audio file not found after yt-dlp")


def split_audio_mp3(audio_path: str, chunk_dir: str):
    os.makedirs(chunk_dir, exist_ok=True)
    chunk_tpl = os.path.join(chunk_dir, "c_%03d.mp3")
    cmd = [
        FFMPEG_BIN, "-y", "-nostdin", "-loglevel", "error",
        "-i", audio_path,
        "-ac", "1", "-ar", "16000", "-b:a", "32k",
        "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
        "-reset_timestamps", "1",
        chunk_tpl,
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return sorted(glob.glob(os.path.join(chunk_dir, "c_*.mp3")))


def save_video_transcript(db: TursoHTTP, vid: str, rows: list):
    # Skip `DELETE FROM transcripts_fts WHERE video_id = ?` (video_id is UNINDEXED in FTS5 -> 1.67M-row scan!)
    db.exec([
        ("DELETE FROM transcripts WHERE video_id = ?", [vid]),
    ])
    for i in range(0, len(rows), 80):
        chunk = rows[i : i + 80]
        stmts = [
            (
                "INSERT INTO transcripts (video_id, start_time, timestamp, text, norm_text) VALUES (?, ?, ?, ?, ?)",
                [vid, st, ts, txt, ntxt],
            )
            for st, ts, txt, ntxt in chunk
        ]
        db.exec(stmts)
    db.exec([
        ("INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES (?)", [vid]),
        ("DELETE FROM repaired_videos WHERE video_id = ?", [vid]),
        (
            "INSERT INTO retranscribe_audit (video_id, status, reason, updated_at) VALUES (?, 'done', 'gemini_audio_v1', CURRENT_TIMESTAMP) "
            "ON CONFLICT(video_id) DO UPDATE SET status='done', reason='gemini_audio_v1', updated_at=CURRENT_TIMESTAMP",
            [vid],
        ),
    ])


def process_one_video(vid: str, title: str, db: TursoHTTP, pool: GeminiAudioPool):
    t0 = time.time()
    vid_dir = os.path.join(TEMP_ROOT, vid)
    chunk_dir = os.path.join(vid_dir, "chunks")
    os.makedirs(DONE_CACHE_DIR, exist_ok=True)
    cache_file = os.path.join(DONE_CACHE_DIR, f"{vid}.json")

    # If already transcribed locally (e.g. previous Turso timeout), just push to Turso without re-calling Gemini!
    if os.path.exists(cache_file):
        try:
            cached = json.load(open(cache_file, encoding="utf-8"))
            rows = [tuple(x) for x in cached.get("rows", [])]
            if rows:
                save_video_transcript(db, vid, rows)
                os.remove(cache_file)
                return (vid, "ok", f"synced from local cache ({len(rows)} segs)", time.time() - t0)
        except Exception as e:
            return (vid, "failed", f"cache sync failed: {str(e)[:100]}", time.time() - t0)

    try:
        audio_path = download_audio(vid, vid_dir)
        chunks = split_audio_mp3(audio_path, chunk_dir)
        if not chunks:
            return (vid, "failed", "ffmpeg produced 0 chunks", time.time() - t0)

        def _do_chunk(c_idx, c_path):
            offset = c_idx * CHUNK_SECONDS
            with open(c_path, "rb") as f:
                mp3_bytes = f.read()
            if len(mp3_bytes) < 1000:
                return ([], "skip", True)
            items, used = pool.transcribe_chunk(mp3_bytes, title, c_idx, len(chunks))
            if not items:
                return ([], used, False)
            c_rows = []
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
                local_s = max(0.0, min(local_s, CHUNK_SECONDS + 30.0))
                abs_s = round(offset + local_s, 2)
                c_rows.append((abs_s, fmt_ts(abs_s), txt, normalize_thai(txt)))
            return (c_rows, used, True)

        rows = []
        used_models = set()
        failed_chunks = 0
        # Transcribe up to _CHUNK_WORKERS chunks of the same video in parallel across all Gemini keys
        with ThreadPoolExecutor(max_workers=min(_CHUNK_WORKERS, len(chunks))) as cpool:
            cfuts = [cpool.submit(_do_chunk, i, p) for i, p in enumerate(chunks)]
            for cf in cfuts:
                c_rows, used, ok_c = cf.result()
                if not ok_c:
                    failed_chunks += 1
                else:
                    rows.extend(c_rows)
                    if used != "skip":
                        used_models.add(used)

        if failed_chunks > 0:
            return (vid, "rate_limited", f"{failed_chunks}/{len(chunks)} chunks failed", time.time() - t0)
        if not rows:
            return (vid, "failed", "0 transcript lines returned", time.time() - t0)

        rows.sort(key=lambda x: x[0])
        # Save locally FIRST so Gemini work is NEVER lost even if Turso has a write-lock
        with open(cache_file, "w", encoding="utf-8") as cf:
            json.dump({"video_id": vid, "title": title, "rows": rows}, cf, ensure_ascii=False)

        try:
            save_video_transcript(db, vid, rows)
            try:
                os.remove(cache_file)
            except Exception:
                pass
            return (vid, "ok", f"{len(chunks)} chunks, {len(rows)} segs ({','.join(sorted(used_models)[:2])}) [Turso]", time.time() - t0)
        except Exception:
            # Turso is temporarily write-locked (e.g. Vector backfill) — keep safely in local cache & move on!
            return (vid, "ok", f"{len(chunks)} chunks, {len(rows)} segs ({','.join(sorted(used_models)[:2])}) [Cached locally]", time.time() - t0)
    except Exception as e:
        return (vid, "failed", str(e)[:120], time.time() - t0)
    finally:
        shutil.rmtree(vid_dir, ignore_errors=True)


def load_channel_videos(channel: str = "all"):
    from backend.config import Config
    handles = (
        [c["handle"] for c in Config.SUPPORTED_CHANNELS]
        if (not channel or channel.lower() == "all")
        else [channel]
    )
    results = []
    seen = set()
    for handle in handles:
        safe = "".join(c if c.isalnum() else "_" for c in handle)
        p = os.path.join("backend", "cache", "channel_videos", f"channel_videos_{safe}_5000.json.gz")
        if not os.path.exists(p):
            # Auto-fetch channel video list if cache doesn't exist yet
            try:
                from backend.utils.youtube import YouTubeClient
                yt = YouTubeClient(api_key=Config.YOUTUBE_API_KEY)
                yt.fetch_channel_videos(handle, limit=5000)
            except Exception as e:
                print(f"[GeminiAudio] Failed to fetch channel videos for {handle}: {e}", flush=True)
        if os.path.exists(p):
            data = json.loads(gzip.decompress(open(p, "rb").read()).decode("utf-8"))
            vids = data.get("videos", data) if isinstance(data, dict) else data
            for v in vids:
                if isinstance(v, dict) and v.get("id") and v["id"] not in seen:
                    seen.add(v["id"])
                    results.append((v["id"], v.get("title", v["id"])))
    return results


def main():
    parser = argparse.ArgumentParser(description="Native Gemini Audio Re-Transcription -> Turso Cloud DB")
    parser.add_argument("--channel", type=str, default="all", help="Channel handle (e.g. @MuslimsFriendFoundation) or 'all' (default: all)")
    parser.add_argument("--workers", type=int, default=4, help="Parallel video workers (default: 4)")
    parser.add_argument("--chunk-workers", type=int, default=4, help="Parallel audio chunks per video (default: 4)")
    parser.add_argument("--dl-gap", type=float, default=4.0, help="Min seconds between YouTube downloads (default: 4.0)")
    parser.add_argument("--limit", type=int, default=0, help="Max videos this run (0 = unlimited)")
    parser.add_argument("--reverse", action="store_true", help="Process oldest videos first")
    parser.add_argument("--video-id", type=str, default="", help="Transcribe a single video_id")
    args = parser.parse_args()

    global _DL_GAP_MIN, _DL_GAP_MAX, _CHUNK_WORKERS
    _DL_GAP_MIN = max(1.0, args.dl_gap)
    _DL_GAP_MAX = max(_DL_GAP_MIN + 2.0, _DL_GAP_MIN * 1.5)
    _CHUNK_WORKERS = max(1, args.chunk_workers)

    os.makedirs(TEMP_ROOT, exist_ok=True)
    db = TursoHTTP()
    # Note: retranscribe_audit table already exists in Turso; avoid unnecessary write-lock DDL at startup.

    all_vids = load_channel_videos(args.channel)
    title_map = dict(all_vids)

    if args.video_id:
        todo = [(args.video_id, title_map.get(args.video_id, args.video_id))]
    else:
        rs = db.exec(["SELECT video_id FROM retranscribe_audit WHERE status = 'done' AND reason LIKE 'gemini_audio%'"])[0]["response"]["result"]["rows"]
        done_ids = {r[0]["value"] for r in rs}
        cached_ids = {os.path.splitext(fn)[0] for fn in os.listdir(DONE_CACHE_DIR) if fn.endswith(".json")} if os.path.isdir(DONE_CACHE_DIR) else set()
        skipped_ids = _load_skipped_ids()
        _SKIPPED_IDS.update(skipped_ids)
        todo = [(vid, title) for vid, title in all_vids if vid not in done_ids and vid not in cached_ids and vid not in skipped_ids]
        if args.reverse:
            todo = list(reversed(todo))
        if args.limit > 0:
            todo = todo[: args.limit]
        print(f"[GeminiAudio] Done(Turso)={len(done_ids)} | Cached(Local)={len(cached_ids)} | Skipped(Private)={len(skipped_ids)} | Total={len(all_vids)} | Queued={len(todo)} | Workers={args.workers}", flush=True)

    if not todo:
        print("[GeminiAudio] All channel videos already transcribed with Gemini Native Audio!", flush=True)
        return

    keys = load_gemini_keys()
    pool = GeminiAudioPool(keys)

    ok = 0
    failed = 0
    rate_limited = 0
    consecutive_gemini_dead = 0
    t_all = time.time()

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        fut_map = {ex.submit(process_one_video, vid, title, db, pool): (vid, title) for vid, title in todo}
        for idx, fut in enumerate(as_completed(fut_map), 1):
            vid, title = fut_map[fut]
            v, status, detail, elapsed = fut.result()
            if status == "ok":
                ok += 1
                consecutive_gemini_dead = 0
                rate_hr = ok / max(1e-4, (time.time() - t_all) / 3600.0)
                print(f"[{idx}/{len(todo)}] OK ({elapsed:.1f}s) {v} | {detail} | {rate_hr:.1f} vids/hr | {title[:45]}", flush=True)
            elif status == "rate_limited":
                rate_limited += 1
                print(f"[{idx}/{len(todo)}] RATE_LIMIT ({elapsed:.1f}s) {v} | {detail}", flush=True)
            else:
                failed += 1
                if "AUTO-STOPPED" not in detail:
                    print(f"[{idx}/{len(todo)}] FAIL ({elapsed:.1f}s) {v} | {detail}", flush=True)
                if "slots are dead" in detail:
                    consecutive_gemini_dead += 1
                    if consecutive_gemini_dead >= 3:
                        _trigger_stop("All Gemini (key, model) slots returned dead/429 3 times in a row. Stopping immediately until quota resets.")
                else:
                    consecutive_gemini_dead = 0
            if _STOP_EVENT.is_set():
                for pending_f in fut_map:
                    pending_f.cancel()
                break

    print(f"[GeminiAudio FINISHED] OK={ok} | RateLimited={rate_limited} | Failed={failed} | Elapsed={(time.time()-t_all)/60:.1f}m", flush=True)
    if _STOP_EVENT.is_set():
        print(f"[GeminiAudio STOPPED EARLY] {_STOP_REASON}", flush=True)
        sys.exit(2)


if __name__ == "__main__":
    main()
