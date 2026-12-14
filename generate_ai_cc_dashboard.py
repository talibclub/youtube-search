import os
import re
import sys
import io
import time
import json
import logging
import subprocess
import argparse
import requests
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv

import yt_dlp
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeRemainingColumn
from rich.theme import Theme
from rich.table import Table


class _SilentLogger:
    """A silent logger for yt-dlp to prevent stderr output from corrupting Rich progress."""
    def debug(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass

# Force UTF-8 safely for Windows without breaking rich terminal detection
if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

load_dotenv()

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None

sys.path.append(os.path.dirname(__file__))
from backend.utils.db import DatabaseManager
from backend.config import Config

CACHE_DIR = Config.CACHE_DIR
STATUS_FILE = os.path.join(CACHE_DIR, "transcription_status.json")
QUALITY_REPORT_FILE = os.path.join(CACHE_DIR, "transcription_quality_report.json")
LAST_AUDIO_PROCESSING_INFO = {}

custom_theme = Theme({
    "info": "cyan",
    "warning": "yellow",
    "error": "bold red",
    "success": "bold green",
    "groq": "bold magenta",
    "gemini": "bold blue",
})
console = Console(theme=custom_theme, force_terminal=True, force_interactive=True, width=65)

# ══════════════════════════════════════════════════════════════
#  Helper Functions
# ══════════════════════════════════════════════════════════════

def update_status_file(status_data):
    os.makedirs(CACHE_DIR, exist_ok=True)
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(status_data, f, ensure_ascii=False)
    except:
        pass


def append_quality_report(entry):
    os.makedirs(CACHE_DIR, exist_ok=True)
    report = {"summary": {}, "items": []}
    if os.path.exists(QUALITY_REPORT_FILE):
        try:
            with open(QUALITY_REPORT_FILE, "r", encoding="utf-8") as f:
                report = json.load(f)
        except Exception:
            report = {"summary": {}, "items": []}

    items = [item for item in report.get("items", []) if item.get("video_id") != entry.get("video_id")]
    items.append(entry)
    summary = {
        "total_checked": len(items),
        "needs_review": sum(1 for item in items if item.get("needs_review")),
        "failed": sum(1 for item in items if item.get("status") == "failed"),
        "updated_at": time.time(),
    }
    report = {"summary": summary, "items": items[-5000:]}
    with open(QUALITY_REPORT_FILE, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


def assess_transcript_quality(video, transcript, audio_info, used_engine, status="success", error=None):
    flags = []
    transcript = transcript or []
    audio_info = audio_info or {}
    segment_count = len(transcript)
    text_lengths = [len((seg.get("text") or "").strip()) for seg in transcript]
    total_chars = sum(text_lengths)
    short_segments = sum(1 for n in text_lengths if n <= 3)
    short_ratio = (short_segments / segment_count) if segment_count else 1.0
    duration_seconds = audio_info.get("duration_seconds") or 0
    chars_per_minute = (total_chars / (duration_seconds / 60.0)) if duration_seconds else None
    segments_per_minute = (segment_count / (duration_seconds / 60.0)) if duration_seconds else None
    compression_ratio = audio_info.get("compression_ratio")

    if status != "success":
        flags.append("failed")
    if segment_count == 0:
        flags.append("empty_transcript")
    if compression_ratio is not None and compression_ratio < 0.35:
        flags.append("heavy_compression")
    if audio_info.get("target_bitrate_kbps") is not None and audio_info["target_bitrate_kbps"] <= 16:
        flags.append("minimum_bitrate")
    if duration_seconds and duration_seconds > 600 and segment_count < 20:
        flags.append("too_few_segments_for_duration")
    if chars_per_minute is not None and duration_seconds > 300 and chars_per_minute < 120:
        flags.append("low_text_density")
    if short_ratio > 0.2:
        flags.append("many_short_or_empty_segments")
    if used_engine == "Gemini":
        flags.append("used_fallback_engine")
    if error:
        flags.append("error_recorded")

    return {
        "video_id": video.get("id"),
        "title": video.get("title"),
        "status": status,
        "needs_review": bool(flags),
        "flags": flags,
        "engine": used_engine,
        "segment_count": segment_count,
        "total_chars": total_chars,
        "duration_seconds": round(duration_seconds, 2) if duration_seconds else None,
        "chars_per_minute": round(chars_per_minute, 1) if chars_per_minute is not None else None,
        "segments_per_minute": round(segments_per_minute, 1) if segments_per_minute is not None else None,
        "short_segment_ratio": round(short_ratio, 3),
        "audio": audio_info,
        "error": str(error) if error else None,
        "checked_at": time.time(),
    }

import imageio_ffmpeg

def compress_for_groq(audio_path, temp_dir):
    """Compress audio to fit under Groq's 25MB limit using embedded ffmpeg."""
    global LAST_AUDIO_PROCESSING_INFO
    import re
    file_size_mb = os.path.getsize(audio_path) / (1024 * 1024)
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    dur_proc = subprocess.run([ffmpeg_exe, "-i", audio_path], capture_output=True, text=True)
    dur_match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", dur_proc.stderr)
    total_seconds = 0
    if dur_match:
        hrs, mins, secs = float(dur_match.group(1)), float(dur_match.group(2)), float(dur_match.group(3))
        total_seconds = hrs * 3600 + mins * 60 + secs

    LAST_AUDIO_PROCESSING_INFO = {
        "original_path": audio_path,
        "original_size_mb": round(file_size_mb, 2),
        "duration_seconds": round(total_seconds, 2) if total_seconds else None,
        "compressed": False,
        "sent_size_mb": round(file_size_mb, 2),
        "compression_ratio": 1.0,
        "target_bitrate_kbps": None,
    }

    valid_exts = ['.flac', '.mp3', '.mp4', '.mpeg', '.mpga', '.m4a', '.ogg', '.wav', '.webm']
    ext = os.path.splitext(audio_path)[1].lower()
    if file_size_mb <= 24 and ext in valid_exts:
        return audio_path

    target_bitrate = "16k"
    if total_seconds > 0:
        bps = int((23 * 1024 * 1024 * 8) / total_seconds)
        bps = max(16000, min(64000, bps))
        target_bitrate = f"{bps // 1000}k"

    vid_name = os.path.splitext(os.path.basename(audio_path))[0]
    compressed_path = os.path.join(temp_dir, f"{vid_name}_compressed.m4a")

    result = subprocess.run(
        [ffmpeg_exe, "-y", "-i", audio_path,
         "-ac", "1", "-ar", "16000",
         "-b:a", target_bitrate,
         "-vn", compressed_path],
        capture_output=True, text=True, timeout=900
    )

    if result.returncode != 0:
        raise Exception(f"ffmpeg compression failed: {result.stderr[:200]}")

    new_size = os.path.getsize(compressed_path) / (1024 * 1024)
    LAST_AUDIO_PROCESSING_INFO.update({
        "compressed": True,
        "compressed_path": compressed_path,
        "sent_size_mb": round(new_size, 2),
        "compression_ratio": round(new_size / file_size_mb, 3) if file_size_mb else None,
        "target_bitrate_kbps": int(target_bitrate.replace("k", "")),
    })
    console.print(f"  [dim]Compressed {file_size_mb:.1f}MB -> {new_size:.1f}MB ({target_bitrate}bps mono 16kHz)[/dim]")

    return compressed_path

# ══════════════════════════════════════════════════════════════
#  🚀 Groq Whisper (Primary Engine)
# ══════════════════════════════════════════════════════════════

def transcribe_with_groq_direct(send_path, groq_api_key, progress=None, task_id=None, language="th"):
    """Core function to send a single audio file to Groq Whisper."""
    url = "https://api.groq.com/openai/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {groq_api_key}"}

    max_retries = 5
    for attempt in range(max_retries):
        try:
            with open(send_path, "rb") as f:
                filename = os.path.basename(send_path)
                ext = os.path.splitext(filename)[1].lower()
                mime = "audio/mp4" if ext in [".m4a", ".mp4"] else "audio/mpeg" if ext == ".mp3" else "audio/webm" if ext == ".webm" else "application/octet-stream"
                files = {"file": (filename, f, mime)}
                data = {
                    "model": "whisper-large-v3",
                    "response_format": "verbose_json",
                    "temperature": "0",
                }
                if language and language != "auto":
                    data["language"] = language
                if language == "th":
                    data["prompt"] = "การบรรยายศาสนาอิสลามภาษาไทยผสมคำศัพท์ภาษาอาหรับ เช่น อัลลอฮ์ เราะซูล ซุนนะฮ์ หะดีษ อะกีดะฮ์ เตาฮีด บิดอะฮ์ ฟิกฮ์ ดุอาอ์ สะลัฟ อัลกุรอาน ศอฮาบะฮ์ อิคลาศ รอมฎอน ละหมาด บิสมิลลาฮ์ บนู่อิสรออีล อิบนุตัยมียะฮ์"
                response = requests.post(url, headers=headers, files=files, data=data, timeout=300)

            if response.status_code == 200:
                break
            elif response.status_code == 429:
                wait = 30 * (attempt + 1)
                console.print(f"[warning]⏳ Groq rate limit. Waiting {wait}s (retry {attempt+1}/{max_retries})...[/warning]")
                time.sleep(wait)
            else:
                error_msg = response.json().get("error", {}).get("message", response.text[:300])
                raise Exception(f"Groq {response.status_code}: {error_msg}")
        except requests.exceptions.Timeout:
            console.print(f"[warning]⏳ Groq timeout. Retrying {attempt+1}/{max_retries}...[/warning]")
            time.sleep(10)
        except Exception as e:
            if attempt == max_retries - 1:
                raise e
            time.sleep(5)
    else:
        raise Exception("Groq max retries reached")

    result = response.json()
    segments = result.get("segments", [])

    transcript = []
    for seg in segments:
        text = seg.get("text", "").strip()
        if text:
            transcript.append({
                "text": text,
                "start": round(seg["start"], 2),
                "duration": round(seg["end"] - seg["start"], 2),
                "speaker": None
            })
    return transcript


def proofread_transcript_with_gemini(transcript, gemini_client, progress=None, task_id=None, batch_size=140, translate_to_thai=False):
    """Post-process raw Whisper Thai+Arabic transcript using Gemini to fix hallucinations,
    stray Arabic/Latin characters glued into Thai words, and repeated-character glitches
    (or translate foreign-language Arabic/English transcripts faithfully into Thai)
    while strictly preserving exact segment indices and timestamps.
    """
    if not transcript or not gemini_client or not types:
        return transcript

    cleaned = [dict(seg) for seg in transcript]
    proofread_models = ["gemini-2.5-flash-lite", "gemini-2.0-flash", "gemini-2.5-flash"]
    total_batches = (len(cleaned) + batch_size - 1) // batch_size

    def _proofread_batch(b_idx: int):
        start_i = b_idx * batch_size
        end_i = min(start_i + batch_size, len(cleaned))
        lines = [f"[{i}] {cleaned[i]['text']}" for i in range(start_i, end_i)]
        if translate_to_thai:
            prompt = (
                "คุณคือผู้เชี่ยวชาญแปลคำบรรยายศาสนาอิสลาม (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ) จากภาษาอาหรับหรืออังกฤษเป็นภาษาไทย\n"
                "กติกาสำคัญ:\n"
                "1. แปลทุกบรรทัดเป็นภาษาไทยที่ถูกต้อง ชัดเจน ตรงตามความหมายต้นฉบับ ห้ามแต่งเติมและห้ามย่อความ\n"
                "2. ใช้การทับศัพท์อิสลามมาตรฐาน เช่น อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, อะกีดะฮ์, เตาฮีด, บิดอะฮ์, ฟิกฮ์, สะลัฟ, ศอฮาบะฮ์, ดุอาอ์, กุนูต\n"
                "3. ห้ามรวมบรรทัดและห้ามตัดบรรทัดทิ้ง ต้องส่งคืนครบทุกหมายเลขในรูปแบบเดิมเป๊ะๆ คือ:\n"
                "[หมายเลข] ข้อความแปลภาษาไทย\n"
                "4. ตอบเฉพาะบรรทัด [หมายเลข] ข้อความ เท่านั้น ห้ามอธิบายเพิ่มเติม\n\n"
                + "\n".join(lines)
            )
        else:
            prompt = (
                "คุณคือผู้เชี่ยวชาญตรวจแก้คำบรรยาย (Subtitle Proofreader) ภาษาไทยสำหรับคลิปบรรยายศาสนาอิสลาม\n"
                "ข้อความด้านล่างถอดมาจากเสียงด้วย Whisper จึงอาจมีคำเพี้ยน ตัวอักษรอาหรับ/อังกฤษปนติดคำไทย "
                "(เช่น 'บนู่อิสรออีف' -> 'บนู่อิสรออีล', 'PH,') หรือพยัญชนะซ้ำหลอน (เช่น 'กลุ่มกกก', 'แตกเป็นเมรุกกิกกุมคีรกกกค์', 'แตกเยค' -> 'แตกแยก')\n"
                "กติกาสำคัญ:\n"
                "1. แก้เฉพาะคำผิด ตัวอักษรเพี้ยน อักษรอาหรับ/อังกฤษที่ปนผิดที่ และคำหลอนซ้ำ ให้เป็นภาษาไทยที่ถูกต้องตามบริบทอิสลาม\n"
                "2. ใช้การทับศัพท์อิสลามมาตรฐาน เช่น อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, อะกีดะฮ์, เตาฮีด, บิดอะฮ์, ฟิกฮ์, สะลัฟ, ศอฮาบะฮ์, บนู่อิสรออีล, อิบนุตัยมียะฮ์\n"
                "3. ห้ามย่อ ห้ามรวมบรรทัด และห้ามตัดบรรทัดทิ้ง ต้องส่งคืนครบทุกหมายเลขในรูปแบบเดิมเป๊ะๆ คือ:\n"
                "[หมายเลข] ข้อความที่แก้แล้ว\n"
                "4. ตอบเฉพาะบรรทัด [หมายเลข] ข้อความ เท่านั้น ห้ามอธิบายเพิ่มเติม\n\n"
                + "\n".join(lines)
            )

        resp_text = None
        for model_name in proofread_models:
            try:
                resp = gemini_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=0.1),
                )
                resp_text = (getattr(resp, "text", None) or "").strip()
                if resp_text:
                    break
            except Exception:
                continue

        updates = []
        if resp_text:
            for raw_line in resp_text.splitlines():
                m = re.match(r"^\s*\[(\d+)\]\s*(.+?)\s*$", raw_line)
                if m:
                    idx = int(m.group(1))
                    new_text = m.group(2).strip()
                    if start_i <= idx < end_i and new_text:
                        updates.append((idx, new_text))
        return updates

    done_batches = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        for updates in pool.map(_proofread_batch, range(total_batches)):
            for idx, new_text in updates:
                cleaned[idx]["text"] = new_text
            done_batches += 1
            if progress and task_id is not None:
                progress.update(task_id, description=f"[cyan]✨ Proofread {done_batches}/{total_batches}...[/cyan]")

    return cleaned

def transcribe_with_groq(audio_path, groq_api_key, temp_dir, progress=None, task_id=None, language="th"):
    """Primary: Transcribe using Groq Whisper.

    Short files are sent directly after light size checks. Long files are split first,
    then only oversized chunks are compressed. This preserves more speech detail than
    compressing an entire long video down to Groq's upload limit.
    """
    global LAST_AUDIO_PROCESSING_INFO
    import re
    import glob

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    dur_proc = subprocess.run([ffmpeg_exe, "-i", audio_path], capture_output=True, text=True)
    dur_match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", dur_proc.stderr)

    total_seconds = 0
    if dur_match:
        hrs, mins, secs = float(dur_match.group(1)), float(dur_match.group(2)), float(dur_match.group(3))
        total_seconds = hrs * 3600 + mins * 60 + secs

    if total_seconds < 1800:
        send_path = compress_for_groq(audio_path, temp_dir)
        if progress and task_id:
            progress.update(task_id, description="[groq]Transcribing...[/groq]")
        try:
            transcript = transcribe_with_groq_direct(send_path, groq_api_key, progress, task_id, language=language)
            if progress and task_id:
                progress.update(task_id, completed=100,
                                 description=f"[success]Groq Done ({len(transcript)} segs)[/success]")
            if send_path != audio_path and os.path.exists(send_path):
                try: os.remove(send_path)
                except: pass
            return transcript
        except Exception as e:
            if send_path != audio_path and os.path.exists(send_path):
                try: os.remove(send_path)
                except: pass
            raise e

    chunk_time = 1200
    vid_name = os.path.splitext(os.path.basename(audio_path))[0]
    source_ext = os.path.splitext(audio_path)[1] or ".m4a"
    chunk_pattern = os.path.join(temp_dir, f"chunk_{vid_name}_%03d{source_ext}")

    for old_chunk in glob.glob(os.path.join(temp_dir, f"chunk_{vid_name}_*")):
        try: os.remove(old_chunk)
        except: pass

    if progress and task_id:
        progress.update(task_id, description="[groq]Splitting audio...[/groq]")

    split_proc = subprocess.run([
        ffmpeg_exe, "-y", "-i", audio_path,
        "-f", "segment", "-segment_time", str(chunk_time),
        "-reset_timestamps", "1", "-c", "copy", chunk_pattern
    ], capture_output=True, text=True)

    if split_proc.returncode != 0:
        raise Exception(f"Failed to split audio: {split_proc.stderr[:200]}")

    chunks = sorted(glob.glob(os.path.join(temp_dir, f"chunk_{vid_name}_*{source_ext}")))
    if not chunks:
        raise Exception("No audio chunks generated")

    merged_transcript = []
    chunk_audio_infos = []
    try:
        for idx, chunk_path in enumerate(chunks):
            if progress and task_id:
                progress.update(task_id, description=f"[groq]Chunk {idx+1}/{len(chunks)}...[/groq]")

            send_chunk_path = compress_for_groq(chunk_path, temp_dir)
            chunk_audio_infos.append(dict(LAST_AUDIO_PROCESSING_INFO))
            chunk_transcript = transcribe_with_groq_direct(send_chunk_path, groq_api_key, progress, task_id, language=language)

            offset = idx * chunk_time
            for seg in chunk_transcript:
                seg["start"] = round(seg["start"] + offset, 2)
                merged_transcript.append(seg)

            if send_chunk_path != chunk_path and os.path.exists(send_chunk_path):
                try: os.remove(send_chunk_path)
                except: pass
            try: os.remove(chunk_path)
            except: pass
    finally:
        for chunk_path in chunks:
            if os.path.exists(chunk_path):
                try: os.remove(chunk_path)
                except: pass

    original_size_mb = os.path.getsize(audio_path) / (1024 * 1024) if os.path.exists(audio_path) else None
    sent_size_mb = sum(info.get("sent_size_mb") or 0 for info in chunk_audio_infos)
    compressed_chunks = sum(1 for info in chunk_audio_infos if info.get("compressed"))
    LAST_AUDIO_PROCESSING_INFO = {
        "original_path": audio_path,
        "original_size_mb": round(original_size_mb, 2) if original_size_mb is not None else None,
        "duration_seconds": round(total_seconds, 2) if total_seconds else None,
        "chunk_first": True,
        "chunk_count": len(chunks),
        "compressed_chunks": compressed_chunks,
        "sent_size_mb": round(sent_size_mb, 2),
        "compression_ratio": round(sent_size_mb / original_size_mb, 3) if original_size_mb else None,
        "chunks": chunk_audio_infos,
    }

    if progress and task_id:
        progress.update(task_id, completed=100,
                         description=f"[success]Groq Done ({len(merged_transcript)} segs)[/success]")

    return merged_transcript

def transcribe_with_gemini(audio_path, client, progress=None, task_id=None):
    """Fallback: Transcribe using Gemini 2.0 Flash."""
    if not client:
        raise Exception("Gemini client not available")

    if progress and task_id:
        progress.update(task_id, description="[gemini]☁️ Uploading...[/gemini]")

    myfile = client.files.upload(file=audio_path)

    prompt = """
    You are an expert bilingual Thai and Arabic Islamic lecture transcriptionist.
    Transcribe the following audio accurately, preserving Thai speech in Thai and Islamic/Arabic terms or Quranic verses accurately (either in clean Arabic script or standard Thai Islamic transliteration, e.g. อัลลอฮ์, ซุนนะฮ์, เตาฮีด, บิดอะฮ์, หะดีษ, อะกีดะฮ์).
    Return the transcription as a JSON array of objects.
    Each object MUST have:
    - "text": The spoken text (Thai + Arabic terms accurately preserved).
    - "start": The start time in seconds (float).
    - "duration": The duration of the text segment in seconds (float).
    - "speaker": The name or identity of the speaker, or null.
    IMPORTANT: Output ONLY the raw JSON array. Do not use markdown code blocks.
    """

    if progress and task_id:
        progress.update(task_id, description="[gemini]🤖 Transcribing...[/gemini]")

    max_retries = 10
    full_text = ""
    for attempt in range(max_retries):
        try:
            response_stream = client.models.generate_content_stream(
                model='gemini-2.0-flash',
                contents=[myfile, prompt],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.0
                )
            )

            full_text = ""
            chunks = 0
            for chunk in response_stream:
                if chunk.text:
                    full_text += chunk.text
                    chunks += 1
                    if progress and task_id:
                        progress.update(task_id,
                                        description=f"[gemini]🤖 Receiving... ({chunks})[/gemini]")
            break  # Success
        except Exception as e:
            error_str = str(e).lower()
            if "429" in error_str or "quota" in error_str or "rate" in error_str or "exhausted" in error_str:
                wait_time = 60 if attempt < 3 else 300
                console.print(f"[warning]⏳ Gemini rate limit. Waiting {wait_time}s (retry {attempt+1}/{max_retries})...[/warning]")
                time.sleep(wait_time)
            else:
                try:
                    client.files.delete(name=myfile.name)
                except:
                    pass
                raise
    else:
        try:
            client.files.delete(name=myfile.name)
        except:
            pass
        raise Exception("Gemini max retries reached")

    # Cleanup uploaded file
    try:
        client.files.delete(name=myfile.name)
    except:
        pass

    # Parse JSON
    text = full_text.strip()
    if text.startswith("```json"):
        text = text[7:]
    if text.endswith("```"):
        text = text[:-3]
    transcript = json.loads(text.strip())

    if progress and task_id:
        progress.update(task_id, completed=100,
                        description=f"[success]✅ Gemini Done ({len(transcript)} segs)[/success]")

    return transcript

# ══════════════════════════════════════════════════════════════
#  Video List
# ══════════════════════════════════════════════════════════════

def get_missing_videos(channel_name: str) -> list:
    from backend.utils.youtube import YouTubeClient
    youtube_client = YouTubeClient(api_key=Config.YOUTUBE_API_KEY)
    videos = youtube_client.fetch_channel_videos(channel_name, limit=5000)

    from backend.utils.search_db import get_db_stats
    stats = get_db_stats()
    transcribed_ids_raw = stats.get("transcribed_ids")
    # Safety: if DB returned None (error), abort to prevent re-processing everything
    if transcribed_ids_raw is None:
        console.print(f"[error]❌ Database error: {stats.get('error', 'unknown')}. Aborting to prevent duplicate processing.[/error]")
        sys.exit(1)
    transcribed_ids = set(transcribed_ids_raw)

    return [v for v in videos if v["id"] not in transcribed_ids]

# ══════════════════════════════════════════════════════════════
#  🎬 Main
# ══════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", default="@AssabiqoonPublisher")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--no-cookies", action="store_true", help="Ignore local cookies.txt (recommended for residential/home IP)")
    parser.add_argument("--reverse", action="store_true", help="Process videos in reverse order (oldest first) so 2 machines never collide")
    parser.add_argument("--video-id", default="", help="Comma-separated YouTube video IDs to transcribe/re-transcribe")
    parser.add_argument("--from-queue", default="", help="Path to retranscribe_queue.json generated by audit_gibberish_transcripts.py")
    parser.add_argument("--retranscribe-all", action="store_true", help="Re-transcribe all channel videos not yet marked 'done' in retranscribe_audit (Bar 5)")
    parser.add_argument("--auto-lang", action="store_true", help="Let Whisper auto-detect Thai/Arabic/English per chunk instead of forcing language='th'")
    parser.add_argument("--force", action="store_true", help="Force re-transcribe even if already in DB (resets stale QA/drafts)")
    args = parser.parse_args()

    groq_api_key = os.environ.get("GROQ_API_KEY")
    gemini_api_key = os.environ.get("GEMINI_API_KEY")

    gemini_client = None
    if gemini_api_key and genai:
        try:
            gemini_client = genai.Client(api_key=gemini_api_key)
        except:
            pass

    if not groq_api_key and not gemini_client:
        console.print("[error]❌ No AI API keys found! Set GROQ_API_KEY or GEMINI_API_KEY in .env[/error]")
        sys.exit(1)

    db_manager = DatabaseManager(Config.CACHE_DIR)

    # ── Header ──
    console.print(Panel.fit(
        "[bold cyan]🚀 Assabiqoon AI Transcription (Terminal)[/bold cyan]\n"
        "[dim]────────────────────────────────────────────────[/dim]\n"
        f" 🥇 [bold green]Primary:[/bold green]  {'Groq Whisper large-v3 + Gemini Proofread 🟢' if groq_api_key else '❌ Not configured'}\n"
        f"      🥈 [bold blue]Fallback:[/bold blue] {'Gemini 2.0 Flash 🔵' if gemini_client else '❌ Not configured'}\n"
        "[dim]────────────────────────────────────────────────[/dim]\n"
        "🎨 [bold yellow]ดูความคืบหน้าแบบการ์ตูนสดใสได้ที่:[/bold yellow] [bold underline white]http://localhost:5173[/bold underline white] ✨",
        title="🤖 AI Engines",
        border_style="blue"
    ))

    # ── Fetch videos ──
    with console.status("[cyan]📡 Fetching video list from YouTube...[/cyan]"):
        if args.video_id:
            target_ids = [x.strip() for x in args.video_id.split(",") if x.strip()]
            missing_videos = [{"id": vid, "title": f"Video {vid}"} for vid in target_ids]
        elif args.from_queue:
            with open(args.from_queue, "r", encoding="utf-8") as qf:
                qdata = json.load(qf)
            qitems = qdata.get("items", qdata) if isinstance(qdata, dict) else qdata
            missing_videos = [
                {"id": it["video_id"], "title": it.get("title") or f"Video {it['video_id']}"}
                for it in qitems if it.get("video_id")
            ]
        elif args.retranscribe_all:
            all_vids = get_channel_videos(args.channel, max_results=5000)
            stats_rt = get_db_stats()
            done_rt = set(stats_rt.get("retranscribe_done_ids") or [])
            missing_videos = [v for v in all_vids if v["id"] not in done_rt]
        else:
            missing_videos = get_missing_videos(args.channel)
        if args.reverse:
            missing_videos = list(reversed(missing_videos))
        if args.limit > 0:
            missing_videos = missing_videos[:args.limit]

    total = len(missing_videos)
    if total == 0:
        console.print("[success]🎉 No missing videos! All caught up![/success]")
        return

    console.print(f"\n[success]📋 Found {total} videos to transcribe![/success]\n")

    temp_audio_dir = os.path.join(Config.CACHE_DIR, "temp_audio")
    os.makedirs(temp_audio_dir, exist_ok=True)

    success_count = 0
    failed_count = 0
    groq_count = 0
    gemini_count = 0
    start_time = time.time()

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description:<20}"),
        BarColumn(complete_style="green", finished_style="bold green"),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeRemainingColumn(),
        console=console,
        redirect_stdout=True,
        redirect_stderr=True,
    )

    # Suppress ALL loggers during progress to prevent stderr corruption
    logging.disable(logging.CRITICAL)

    # Helper for background audio prefetching (eliminates download wait between videos with zero API/DB contention)
    def _download_audio_for_vid(vid_id: str):
        for ext in ['.m4a', '.webm', '.ogg', '.opus', '.mp3', '.mp4', '.mkv']:
            test_path = os.path.join(temp_audio_dir, f"{vid_id}{ext}")
            if os.path.exists(test_path) and os.path.getsize(test_path) > 100 * 1024:
                return test_path
        out_base = os.path.join(temp_audio_dir, f"{vid_id}.%(ext)s")
        opts = {
            'format': '251/bestaudio[ext=webm]/bestaudio/best',
            'outtmpl': out_base,
            'quiet': True,
            'no_warnings': True,
            'js_runtimes': {'node': {}},
            'rm_cachedir': True,
            'logger': _SilentLogger(),
        }
        if not args.no_cookies:
            for cname in ['cookies_new.txt', 'cookies.txt', 'youtube_cookies.txt']:
                p1 = os.path.join(os.getcwd(), cname)
                p2 = os.path.join(os.path.dirname(os.path.abspath(__file__)), cname)
                if os.path.exists(p1):
                    opts['cookiefile'] = p1
                    break
                elif os.path.exists(p2):
                    opts['cookiefile'] = p2
                    break
            if 'cookiefile' not in opts and os.environ.get('YT_DLP_COOKIES_BROWSER'):
                opts['cookiesfrombrowser'] = (os.environ.get('YT_DLP_COOKIES_BROWSER'), )
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={vid_id}"])
        for ext in ['.m4a', '.webm', '.ogg', '.opus', '.mp3', '.mp4', '.mkv']:
            test_path = os.path.join(temp_audio_dir, f"{vid_id}{ext}")
            if os.path.exists(test_path):
                return test_path
        raise FileNotFoundError("Could not locate downloaded audio file.")

    prefetch_pool = ThreadPoolExecutor(max_workers=2)
    prefetch_futures = {}
    for preload_v in missing_videos[:2]:
        prefetch_futures[preload_v["id"]] = prefetch_pool.submit(_download_audio_for_vid, preload_v["id"])

    with progress:
        main_task = progress.add_task("[bold cyan]Overall Progress[/bold cyan]", total=total)
        status_task = progress.add_task("[dim]Initializing...[/dim]", total=None)

        for i, video in enumerate(missing_videos, 1):
            # Queue prefetch for 2 videos ahead so download runs in parallel with AI transcription
            if i + 1 < total:
                next_vid = missing_videos[i + 1]["id"]
                if next_vid not in prefetch_futures:
                    prefetch_futures[next_vid] = prefetch_pool.submit(_download_audio_for_vid, next_vid)

            vid = video["id"]
            title = video["title"]
            audio_path = os.path.join(temp_audio_dir, f"{vid}.m4a")

            # Print current video info ABOVE the progress bar to avoid Thai text breaking terminal width calculations
            progress.console.print(f"\n[bold yellow]📺 {i}/{total}: {title}[/bold yellow]")
            
            # ── Step 1: Download Audio ──
            progress.update(status_task, description="[cyan]📥 DL...[/cyan]")

            def hook(d):
                if d['status'] == 'downloading':
                    import re
                    p_str = d.get('_percent_str', '0%').replace('%', '').strip()
                    p_str = re.sub(r'\x1b\[[0-9;]*m', '', p_str)
                    try:
                        pct = float(p_str)
                        progress.update(status_task, description=f"[cyan]📥 DL {pct:.0f}%[/cyan]")
                    except:
                        pass

            # Search for available cookies file (unless --no-cookies is set)
            cookies_file = None
            if not args.no_cookies:
                for name in ['cookies_new.txt', 'cookies.txt', 'youtube_cookies.txt']:
                    path_cwd = os.path.join(os.getcwd(), name)
                    path_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
                    if os.path.exists(path_cwd):
                        cookies_file = path_cwd
                        break
                    elif os.path.exists(path_script):
                        cookies_file = path_script
                        break

            # Choose best audio format (webm typically works even when m4a gets 403)
            _ydl_logger = _SilentLogger()
            ydl_opts = {
                'format': '251/bestaudio[ext=webm]/bestaudio/best',
                'outtmpl': audio_path.replace('.m4a', '.%(ext)s'),
                'quiet': True,
                'no_warnings': True,
                'progress_hooks': [hook],
                'js_runtimes': {'node': {}},  # ใช้ Node.js แก้ YouTube n challenge
                'rm_cachedir': True,  # Clear cache to fix 403 Forbidden
                'logger': _ydl_logger,  # Prevent yt-dlp stderr from corrupting Rich progress
            }
            if not args.no_cookies:
                if cookies_file:
                    ydl_opts['cookiefile'] = cookies_file
                elif os.environ.get('YT_DLP_COOKIES_BROWSER'):
                    ydl_opts['cookiesfrombrowser'] = (os.environ.get('YT_DLP_COOKIES_BROWSER'), )

            # Check prefetched audio future first (already downloaded in background!)
            dl_ok = False
            actual_audio_path = None
            pf = prefetch_futures.pop(vid, None)
            if pf is not None:
                try:
                    actual_audio_path = pf.result()
                except Exception:
                    actual_audio_path = None

            if not actual_audio_path:
                for ext in ['.m4a', '.webm', '.ogg', '.opus', '.mp3', '.mp4', '.mkv']:
                    test_path = os.path.join(temp_audio_dir, f"{vid}{ext}")
                    if os.path.exists(test_path) and os.path.getsize(test_path) > 100 * 1024:
                        actual_audio_path = test_path
                        break

            if actual_audio_path:
                file_mb = os.path.getsize(actual_audio_path) / (1024 * 1024)
                progress.update(status_task, description=f"[green]✅ Cached ({file_mb:.1f}MB)[/green]")
                progress.console.print(f"  [dim]📥 Audio cached ({file_mb:.1f}MB)[/dim]")
                dl_ok = True
                audio_path = actual_audio_path
            else:
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        ydl.download([f"https://www.youtube.com/watch?v={vid}"])
                    
                    # Find which file format was actually downloaded
                    for ext in ['.m4a', '.webm', '.ogg', '.opus', '.mp3', '.mp4', '.mkv']:
                        test_path = os.path.join(temp_audio_dir, f"{vid}{ext}")
                        if os.path.exists(test_path):
                            actual_audio_path = test_path
                            break
                    
                    if actual_audio_path:
                        progress.update(status_task, description="[green]✅ Downloaded[/green]")
                        progress.console.print("  [dim]📥 Audio downloaded[/dim]")
                        dl_ok = True
                        audio_path = actual_audio_path
                    else:
                        raise FileNotFoundError("Could not locate downloaded audio file with expected extension.")
                except Exception as e:
                    progress.update(status_task, description=f"[red]❌ DL Failed: {str(e)[:15]}[/red]")
                    progress.console.print(f"  [red]❌ DL Failed: {str(e)[:60]}[/red]")

            if not dl_ok:
                failed_count += 1
                progress.update(main_task, advance=1)
                continue

            # ── Step 2: Transcribe (Groq → Gemini fallback) ──
            progress.update(status_task, description="[magenta]🧠 AI (Groq)...[/magenta]")
            transcript = None
            used_engine = None
            quality_audio_info = {}

            # Try 1: Groq Whisper (fast, no daily limit)
            if groq_api_key:
                try:
                    t0 = time.time()
                    import re as _re_lang
                    _is_foreign = bool(
                        _re_lang.search(r"ตอบโดย\s*(ชัยค์|เชค)|ชัยค์อุษมาน|เชคอุษมาน|อัลเคาะมีส|【มีซับไทย】|【ซับไทย】|\[?\s*arabic[\s\-/]*(eng|english)?\s*\]?|อาหรับล้วน|english\s+only|ดร\.ซากิร|zakir\s+naik|ดร\.ซามี", title or "", _re_lang.IGNORECASE)
                        and not _re_lang.search(r"อ\.\s*[ก-ฮ]|อาจารย์|ฟารีด|ชารีฟ|อามีน|มุสตอฟา|อาลี|ยะห์ยา|คอลิด|อับดุลฮากีม|ซิดดีก|มุรีด|ริฎอ", title or "", _re_lang.IGNORECASE)
                    )
                    whisper_lang = "auto" if (args.auto_lang or args.retranscribe_all or _is_foreign) else "th"
                    transcript = transcribe_with_groq(audio_path, groq_api_key, temp_audio_dir, progress, status_task, language=whisper_lang)
                    elapsed = time.time() - t0
                    used_engine = "Groq"
                    quality_audio_info = dict(LAST_AUDIO_PROCESSING_INFO)
                    groq_count += 1
                    progress.update(status_task, description=f"[magenta]⚡ Groq ({elapsed:.1f}s)[/magenta]")
                except Exception as e:
                    progress.update(status_task, description="[yellow]⚠️ Groq failed, Gemini...[/yellow]")
                    progress.console.print(f"  [yellow]⚠️ Groq Error: {str(e)[:100]}[/yellow]")

            # Try 2: Gemini (fallback)
            if not transcript and gemini_client:
                try:
                    progress.update(status_task, description="[blue]🤖 Gemini fallback...[/blue]")
                    t0 = time.time()
                    transcript = transcribe_with_gemini(audio_path, gemini_client, progress, status_task)
                    elapsed = time.time() - t0
                    used_engine = "Gemini"
                    quality_audio_info = {"original_path": audio_path, "original_size_mb": round(os.path.getsize(audio_path) / (1024 * 1024), 2) if os.path.exists(audio_path) else None, "compressed": False}
                    gemini_count += 1
                    progress.update(status_task, description=f"[blue]🤖 Gemini ({elapsed:.1f}s)[/blue]")
                except Exception as e:
                    progress.update(status_task, description="[red]❌ Gemini failed[/red]")
                    progress.console.print(f"  [red]❌ Gemini Error: {str(e)[:100]}[/red]")

            if not transcript:
                progress.update(status_task, description="[red]❌ All engines failed[/red]")
                progress.console.print("  [red]❌ AI Transcription Failed (all engines)[/red]")
                append_quality_report(assess_transcript_quality(video, [], quality_audio_info, used_engine, status="failed", error="all_ai_engines_failed"))
                failed_count += 1
                progress.update(main_task, advance=1)
                # Cleanup audio
                if os.path.exists(audio_path):
                    try:
                        os.remove(audio_path)
                    except:
                        pass
                continue

            # ── Step 2.5: Gemini Proofread / Translate (clean Whisper typos / translate foreign audio) ──
            if transcript and used_engine == "Groq" and gemini_client:
                try:
                    transcript = proofread_transcript_with_gemini(
                        transcript,
                        gemini_client,
                        progress,
                        status_task,
                        translate_to_thai=_is_foreign,
                    )
                except Exception as pe:
                    progress.console.print(f"  [yellow]⚠️ Proofread skipped: {str(pe)[:80]}[/yellow]")

            # ── Step 3: Save to Database ──
            progress.update(status_task, description="[blue]💾 Saving...[/blue]")
            try:
                db_manager.set_document("transcripts", vid, transcript)
                from backend.utils.youtube import save_transcript_to_sqlite
                save_transcript_to_sqlite(vid, transcript)
                if args.force or args.video_id or args.from_queue or args.retranscribe_all:
                    try:
                        from backend.utils.search_db import get_db_client
                        c_reset = get_db_client()
                        c_reset.batch([
                            ("DELETE FROM repaired_videos WHERE video_id = ?", [vid]),
                            ("DELETE FROM book_drafts WHERE video_id = ? AND status != 'reviewed'", [vid]),
                            (
                                "INSERT INTO retranscribe_audit (video_id, status, reason, updated_at) VALUES (?, 'done', 'retranscribed', CURRENT_TIMESTAMP) "
                                "ON CONFLICT(video_id) DO UPDATE SET status='done', updated_at=CURRENT_TIMESTAMP",
                                [vid],
                            ),
                        ])
                        c_reset.close()
                    except Exception:
                        pass
                progress.update(status_task, description=f"[green]🎉 Saved ({used_engine})[/green]")
                progress.console.print(f"  [green]✅ Success ({used_engine})[/green]")

                quality_entry = assess_transcript_quality(video, transcript, quality_audio_info, used_engine)
                append_quality_report(quality_entry)

                success_count += 1
            except Exception as e:
                progress.update(status_task, description=f"[red]❌ Save failed: {str(e)[:15]}[/red]")
                progress.console.print(f"  [red]❌ Save to DB failed: {str(e)[:60]}[/red]")
                failed_count += 1

            # ── Cleanup ──
            if os.path.exists(audio_path):
                try:
                    os.remove(audio_path)
                except:
                    pass

            progress.update(main_task, advance=1)

            # Brief pause between videos (respect API)
            time.sleep(2)

    # Shutdown prefetch pool & re-enable loggers after progress is done
    prefetch_pool.shutdown(wait=False)
    logging.disable(logging.NOTSET)

    # ══════════════════════════════════════════════════════════
    #  📊 Final Summary
    # ══════════════════════════════════════════════════════════
    total_time = time.time() - start_time
    minutes = int(total_time // 60)
    seconds = int(total_time % 60)

    summary = Table(title="📊 Transcription Summary", show_header=True, header_style="bold cyan", border_style="cyan")
    summary.add_column("Metric", style="cyan")
    summary.add_column("Value", justify="right", style="bold green")
    summary.add_row("✅ Success", str(success_count))
    summary.add_row("❌ Failed", str(failed_count))
    summary.add_row("🚀 Via Groq Whisper", str(groq_count))
    summary.add_row("🤖 Via Gemini", str(gemini_count))
    summary.add_row("⏱️ Total Time", f"{minutes}m {seconds}s")
    console.print(summary)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[warning]🛑 Process stopped by user.[/warning]")
