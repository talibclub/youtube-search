"""
Assabiqoon Bar 5 — Native Multilingual Audio Transcription via Gemini 2.5 Flash (`retranscribe_gemini_audio.py`)

Directly transcribes YouTube lecture audio (Thai + Arabic + English) using Gemini 2.5 Flash Native Audio:
- Understands Arabic Khutbah, Quranic verses, Hadith, and Thai Islamic explanations in the SAME sentence
- Zero Whisper gibberish (no forced-Thai on Arabic, no id/ms hallucinations, no repetition loops)
- Splits audio into 10-minute 32kbps MP3 chunks (~2.3 MB) sent inline via `types.Part.from_bytes`
- Multi-key round-robin across `GEMINI_API_KEYS` (supports mixing Free Tier keys + Free Trial / Paid keys!)
- Atomic Turso HTTP `/v2/pipeline` writes (idempotent DELETE-before-INSERT retry -> ZERO duplicate rows,
  ZERO 1.67M-row FTS5 full-table scan locks!)
- Automatically updates Bar 5 (`retranscribe_audit = 'done'`), `transcribed_videos`, and resets stale
  non-reviewed `book_drafts` & `repaired_videos` for each re-transcribed clip.

Usage:
  python -u retranscribe_gemini_audio.py --limit 200 --workers 3
  python -u retranscribe_gemini_audio.py --reverse --limit 200 --workers 3
  python -u retranscribe_gemini_audio.py --video-id DSUrJ39Bl6U,KbX1QRAmPoY
"""
import os
import re
import sys
import glob
import gzip
import json
import time
import random
import argparse
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import requests
import yt_dlp
import imageio_ffmpeg
from google import genai
from google.genai import types

CHUNK_SECONDS = 600  # 10-minute MP3 chunks (~2.3 MB each)

FOREIGN_AUDIO_RE = re.compile(
    r"ตอบโดย\s*(ชัยค์|เชค)|ชัยค์อุษมาน|เชคอุษมาน|อัลเคาะมีส|【มีซับไทย】|【ซับไทย】|"
    r"\[?\s*arabic[\s\-/]*(eng|english)?\s*\]?|อาหรับล้วน|english\s+only|ดร\.ซากิร|zakir\s+naik|ดร\.ซามี",
    re.IGNORECASE,
)
THAI_SPEAKER_RE = re.compile(
    r"อ\.\s*[ก-ฮ]|อาจารย์|ฟารีด|ชารีฟ|อามีน|มุสตอฟา|อาลี|ยะห์ยา|คอลิด|อับดุลฮากีม|ซิดดีก|มุรีด|ริฎอ",
    re.IGNORECASE,
)

THAI_PROMPT = (
    "คุณคือผู้เชี่ยวชาญถอดเสียงบรรยายศาสนาอิสลามภาษาไทย (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ)\n"
    "จงถอดเสียงจากไฟล์เสียงนี้แบบคำต่อคำ (Verbatim) ครบถ้วน 100% ห้ามย่อความ ห้ามตัดประโยคทิ้ง\n"
    "กติกา:\n"
    "1. ใส่เวลาเริ่มต้นทุกประโยคในรูปแบบ [MM:SS] ข้อความ (เริ่มจาก 00:00 ของไฟล์เสียงท่อนนี้)\n"
    "2. เขียนภาษาไทยให้ถูกต้องตามหลักภาษาไทยและใช้การทับศัพท์ศาสนาอิสลามมาตรฐาน "
    "(เช่น อัลลอฮ์ ซุบฮานะฮูวะตะอาลา, อัลกุรอาน, ซุนนะฮ์, หะดีษ, อะกีดะฮ์, เตาฮีด, ชิริก, บิดอะฮ์, ฟิกฮ์, ดุอาอ์, อินชาอัลลอฮ์, บิสมิลลาฮิรเราะห์มานิรเราะฮีม)\n"
    "3. หากมีช่วงที่ผู้บรรยายอ่านคุฏบะฮ์ ดุอาอ์ หรืออายะฮ์เป็นภาษาอาหรับ ให้ถอดเป็นคำทับศัพท์ไทยที่ถูกต้องหรือภาษาอาหรับตรงตามเสียงจริง ห้ามเดาคำมั่ว\n"
    "4. ตอบเฉพาะบรรทัด [MM:SS] ข้อความ เท่านั้น ห้ามอธิบายเพิ่มเติม"
)

FOREIGN_PROMPT = (
    "คุณคือผู้เชี่ยวชาญถอดเสียงและแปลบรรยายศาสนาอิสลาม (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ) จากเสียงภาษาอาหรับหรืออังกฤษเป็นภาษาไทย\n"
    "จงถอดเสียงและแปลครบทุกประโยค 100% ห้ามย่อความ ห้ามตัดประโยคทิ้ง\n"
    "กติกา:\n"
    "1. ใส่เวลาเริ่มต้นทุกประโยคในรูปแบบ [MM:SS] ข้อความภาษาไทย (เริ่มจาก 00:00 ของไฟล์เสียงท่อนนี้)\n"
    "2. แปลเป็นภาษาไทยที่ชัดเจน ตรงตามความหมายต้นฉบับ ใช้ศัพท์ศาสนาอิสลามมาตรฐาน (อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, เตาฮีด, ดุอาอ์, ฟิกฮ์)\n"
    "3. หากมีอายะฮ์อัลกุรอานหรือตัวบทสำคัญ สามารถใส่คำแปลไทยตรงตามเสียงจริง\n"
    "4. ตอบเฉพาะบรรทัด [MM:SS] ข้อความ เท่านั้น ห้ามอธิบายเพิ่มเติม"
)


def normalize_text(text: str) -> str:
    if not text:
        return ""
    t = re.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", text)
    return re.sub(r"\s+", " ", t).strip().lower()


def fmt_ts(sec: float) -> str:
    s = int(max(0, sec))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def parse_timestamped_lines(raw_text: str, offset_sec: float, max_chunk_sec: float):
    rows = []
    last_st = 0.0
    line_re = re.compile(r"^\s*[\[\(]?(\d{1,2}):(\d{2})(?::(\d{2}))?[\]\)]?\s*[-–:]?\s*(.+?)\s*$")
    for raw_line in (raw_text or "").splitlines():
        m = line_re.match(raw_line)
        if not m:
            continue
        a, b, c, txt = m.group(1), m.group(2), m.group(3), m.group(4).strip()
        if not txt:
            continue
        if c is not None:
            local_sec = int(a) * 3600 + int(b) * 60 + int(c)
        else:
            local_sec = int(a) * 60 + int(b)
        if local_sec > max_chunk_sec + 30:
            local_sec = last_st
        last_st = local_sec
        abs_sec = round(float(local_sec) + offset_sec, 2)
        if rows and rows[-1][2] == txt and abs(rows[-1][0] - abs_sec) < 3.0:
            continue
        rows.append((abs_sec, fmt_ts(abs_sec), txt, normalize_text(txt)))
    return rows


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

    def exec(self, stmts, timeout=35, max_tries=6):
        reqs = []
        for s in stmts:
            if isinstance(s, tuple):
                sql, args = s
                reqs.append({
                    "type": "execute",
                    "stmt": {
                        "sql": sql,
                        "args": [
                            {"type": "integer", "value": str(a)} if isinstance(a, int)
                            else {"type": "float", "value": float(a)} if isinstance(a, float)
                            else {"type": "text", "value": str(a)}
                            for a in args
                        ],
                    },
                })
            else:
                reqs.append({"type": "execute", "stmt": {"sql": s}})
        reqs.append({"type": "close"})
        for attempt in range(max_tries):
            try:
                r = self._sess().post(self.url, json={"requests": reqs}, timeout=timeout)
                r.raise_for_status()
                return r.json()["results"]
            except Exception:
                if attempt == max_tries - 1:
                    raise
                time.sleep(1.5 + random.uniform(0.5, 2.0) * (attempt + 1))

    def save_video_transcript_idempotent(self, vid: str, rows: list, tag: str):
        """Idempotent replace: if any batch fails, restarts from DELETE so duplicate rows are impossible."""
        for attempt in range(4):
            try:
                self.exec([("DELETE FROM transcripts WHERE video_id = ?", [vid])])
                for i in range(0, len(rows), 120):
                    chunk = rows[i:i + 120]
                    stmts = [
                        (
                            "INSERT INTO transcripts (video_id, start_time, timestamp, text, norm_text) VALUES (?, ?, ?, ?, ?)",
                            [vid, st, ts, txt, ntxt],
                        )
                        for st, ts, txt, ntxt in chunk
                    ]
                    self.exec(stmts)
                self.exec([
                    ("INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES (?)", [vid]),
                    ("DELETE FROM repaired_videos WHERE video_id = ?", [vid]),
                    ("DELETE FROM book_drafts WHERE video_id = ? AND status != 'reviewed'", [vid]),
                    (
                        "INSERT INTO retranscribe_audit (video_id, status, reason, updated_at) VALUES (?, 'done', ?, CURRENT_TIMESTAMP) "
                        "ON CONFLICT(video_id) DO UPDATE SET status='done', reason=excluded.reason, updated_at=CURRENT_TIMESTAMP",
                        [vid, tag],
                    ),
                ])
                return
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(2.0 * (attempt + 1))


class GeminiKeyPool:
    def __init__(self):
        keys = []
        raw_multi = (os.environ.get("GEMINI_API_KEYS") or "").strip()
        if raw_multi:
            keys.extend([k.strip() for k in raw_multi.split(",") if k.strip()])
        single = (os.environ.get("GEMINI_API_KEY") or "").strip()
        if single and single not in keys:
            keys.append(single)
        if not keys:
            raise RuntimeError("No GEMINI_API_KEYS or GEMINI_API_KEY found in .env")
        self.keys = keys
        self.clients = [genai.Client(api_key=k) for k in keys]
        self.cooldown_until = [0.0] * len(keys)
        self.idx = 0
        self.lock = threading.Lock()
        print(f"[GeminiAudio] Loaded {len(self.keys)} Gemini API key(s)")

    def _pick_client(self):
        while True:
            now = time.time()
            with self.lock:
                n = len(self.clients)
                for _ in range(n):
                    i = self.idx % n
                    self.idx += 1
                    if self.cooldown_until[i] <= now:
                        return i, self.clients[i]
                soonest = min(self.cooldown_until)
            wait = max(1.0, soonest - time.time())
            time.sleep(min(wait, 15.0))

    def transcribe_chunk(self, mp3_bytes: bytes, prompt: str, model_name: str = "gemini-2.5-flash") -> str:
        last_err = None
        for attempt in range(len(self.clients) * 2 + 2):
            key_i, client = self._pick_client()
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=mp3_bytes, mime_type="audio/mp3"),
                        prompt,
                    ],
                    config=types.GenerateContentConfig(temperature=0.1),
                )
                txt = (getattr(resp, "text", None) or "").strip()
                if txt:
                    return txt
                raise RuntimeError("Empty Gemini response")
            except Exception as e:
                last_err = e
                msg = str(e)
                if "429" in msg or "RESOURCE_EXHAUSTED" in msg:
                    with self.lock:
                        self.cooldown_until[key_i] = time.time() + 35.0
                elif "503" in msg or "UNAVAILABLE" in msg or "500" in msg:
                    time.sleep(3.0)
                else:
                    time.sleep(2.0)
        raise RuntimeError(f"All Gemini keys failed: {str(last_err)[:140]}")


class _SilentLogger:
    def debug(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def load_channel_videos():
    cache_dir = os.path.join("backend", "cache", "channel_videos")
    best = []
    if os.path.isdir(cache_dir):
        for fn in os.listdir(cache_dir):
            if fn.endswith(".json.gz"):
                try:
                    with gzip.open(os.path.join(cache_dir, fn), "rt", encoding="utf-8") as f:
                        data = json.load(f)
                        vids = data.get("videos", data) if isinstance(data, dict) else data
                        parsed = [(v["id"], v.get("title", v["id"])) for v in vids if isinstance(v, dict) and v.get("id")]
                        if len(parsed) > len(best):
                            best = parsed
                except Exception:
                    pass
    return best


def download_and_split_mp3(vid: str, work_dir: str):
    os.makedirs(work_dir, exist_ok=True)
    raw_tpl = os.path.join(work_dir, f"{vid}.%(ext)s")
    ydl_opts = {
        "format": "251/bestaudio[ext=webm]/bestaudio/best",
        "outtmpl": raw_tpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "js_runtimes": {"node": {}},
        "rm_cachedir": True,
        "logger": _SilentLogger(),
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([f"https://www.youtube.com/watch?v={vid}"])

    raw_file = None
    for fn in os.listdir(work_dir):
        if fn.startswith(vid + ".") and not fn.startswith("c_"):
            raw_file = os.path.join(work_dir, fn)
            break
    if not raw_file:
        raise FileNotFoundError("Downloaded audio not found")

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    chunk_tpl = os.path.join(work_dir, "c_%03d.mp3")
    subprocess.run(
        [
            ffmpeg, "-y", "-nostdin", "-i", raw_file,
            "-ac", "1", "-ar", "16000", "-b:a", "32k",
            "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
            "-reset_timestamps", "1", chunk_tpl,
        ],
        capture_output=True, check=True,
    )
    try:
        os.remove(raw_file)
    except Exception:
        pass
    return sorted(glob.glob(os.path.join(work_dir, "c_*.mp3")))


def process_one_video(vid: str, title: str, db: TursoHTTP, pool: GeminiKeyPool, model_name: str):
    t0 = time.time()
    work_dir = os.path.join("backend", "cache", "temp_gemini_audio", vid)
    try:
        chunks = download_and_split_mp3(vid, work_dir)
        if not chunks:
            raise RuntimeError("No MP3 chunks produced")
        is_foreign = bool(FOREIGN_AUDIO_RE.search(title or "") and not THAI_SPEAKER_RE.search(title or ""))
        prompt = FOREIGN_PROMPT if is_foreign else THAI_PROMPT

        all_rows = []
        for c_idx, c_path in enumerate(chunks):
            with open(c_path, "rb") as f:
                mp3_bytes = f.read()
            raw_text = pool.transcribe_chunk(mp3_bytes, prompt, model_name=model_name)
            parsed = parse_timestamped_lines(raw_text, offset_sec=c_idx * CHUNK_SECONDS, max_chunk_sec=CHUNK_SECONDS)
            all_rows.extend(parsed)
            try:
                os.remove(c_path)
            except Exception:
                pass

        if not all_rows:
            raise RuntimeError("Parsed 0 timestamped lines from Gemini output")

        tag = "gemini_2.5_flash_ar_th" if is_foreign else "gemini_2.5_flash_th"
        db.save_video_transcript_idempotent(vid, all_rows, tag=tag)
        return vid, "ok", f"{len(all_rows)} lines ({len(chunks)} chunks) in {time.time()-t0:.1f}s [{tag}]"
    except Exception as e:
        return vid, "err", str(e)[:140]
    finally:
        if os.path.isdir(work_dir):
            for fn in os.listdir(work_dir):
                try:
                    os.remove(os.path.join(work_dir, fn))
                except Exception:
                    pass
            try:
                os.rmdir(work_dir)
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="Native multilingual audio transcription via Gemini 2.5 Flash -> Turso DB (Bar 5)")
    parser.add_argument("--limit", type=int, default=100, help="Max videos to process per run (0 = unlimited)")
    parser.add_argument("--workers", type=int, default=3, help="Parallel video workers (default: 3)")
    parser.add_argument("--reverse", action="store_true", help="Oldest videos first (for zero-collision multi-PC)")
    parser.add_argument("--video-id", default="", help="Comma-separated specific video IDs")
    parser.add_argument("--model", default="gemini-2.5-flash", help="Gemini model name (default: gemini-2.5-flash)")
    args = parser.parse_args()

    db = TursoHTTP()
    pool = GeminiKeyPool()

    if args.video_id:
        title_map = dict(load_channel_videos())
        todo = [(v.strip(), title_map.get(v.strip(), v.strip())) for v in args.video_id.split(",") if v.strip()]
    else:
        all_vids = load_channel_videos()
        if not all_vids:
            rs = db.exec(["SELECT video_id FROM transcribed_videos"])[0]["response"]["result"]["rows"]
            all_vids = [(r[0]["value"], r[0]["value"]) for r in rs]
        done_rs = db.exec(["SELECT video_id FROM retranscribe_audit WHERE status = 'done' AND reason LIKE 'gemini_%'"])[0]["response"]["result"]["rows"]
        done_ids = {r[0]["value"] for r in done_rs}
        todo = [(vid, title) for vid, title in all_vids if vid not in done_ids]
        if args.reverse:
            todo = list(reversed(todo))
        if args.limit > 0:
            todo = todo[: args.limit]
        print(f"Bar 5 (Gemini Audio): Done={len(done_ids)} | Total={len(all_vids)} | Queued={len(todo)} (workers={args.workers})")

    if not todo:
        print("All videos already completed!")
        return

    ok, err = 0, 0
    t_all = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(process_one_video, vid, title, db, pool, args.model): (vid, title) for vid, title in todo}
        for i, fut in enumerate(as_completed(futs), 1):
            vid, title = futs[fut]
            _, status, detail = fut.result()
            if status == "ok":
                ok += 1
                rate = ok / max(1e-4, (time.time() - t_all) / 3600.0)
                print(f"[{i}/{len(todo)}] OK {vid} | {detail} | speed={rate:.1f} vids/hr | {title[:45]}")
            else:
                err += 1
                print(f"[{i}/{len(todo)}] ERR {vid}: {detail}")

    print(f"FINISHED! OK={ok}, ERR={err}, Elapsed={(time.time()-t_all)/60:.1f} min")


if __name__ == "__main__":
    main()
