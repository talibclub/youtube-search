"""
Scan Turso `transcripts` for Whisper hallucination artifacts (mixed Arabic/Latin glued to Thai,
repeated consonant glitches like 'กกก', etc.) and repair them using Gemini Proofread
while preserving exact timestamps.

Usage:
  python clean_corrupted_transcripts.py --dry-run
  python clean_corrupted_transcripts.py --limit 20
"""
import os
import re
import sys
import argparse
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from google import genai
from backend.utils.search_db import get_db_client
from backend.utils.youtube import save_transcript_to_sqlite
from generate_ai_cc_dashboard import proofread_transcript_with_gemini

# Patterns that strongly indicate Whisper / YouTube Auto-CC Thai+Arabic mishearings or hallucinations
CORRUPTION_PATTERNS = [
    re.compile(r"[\u0E00-\u0E7F][\u0600-\u06FF]|[\u0600-\u06FF][\u0E00-\u0E7F]"),  # Arabic glued to Thai
    re.compile(r"([ก-ฮ])\1{2,}"),                                                   # 3+ identical Thai consonants e.g. กกก
    re.compile(r"[\u0E00-\u0E7F][A-Za-z]{1,2}[\u0E00-\u0E7F]"),                     # Stray Latin inside Thai word
    # Common garbled Arabic dua / Islamic transliteration artifacts from YouTube CC & Whisper
    re.compile(
        r"(อัลลอฮีด|รับบิชรฮี|ซอดฤี|ยักษ์\s*กอหู|เกาหู\s*ลี|อัลลอฮุม\s*อาภิน|"
        r"วันลุน|อุกวะดัง|มิลลิซาณี|ยะยักษิริ|วะยักษิริ|"
        r"ซุลลัลลอ|ศ็อลลัลลอฮุอะลัย|บิสมิลลาฮิรเราะฮ์มาน|อัลฮัมดุลิลลาฮิร็อบบิล|"
        r"อัลเลาะห์|เตาฮีต|ชีริก|บิดอะ\s|มุสลีม|อิสสลาม|นบีมูฮัมหมัด|ซอฮาบะฮฺ|"
        r"อินชาอัลลอ|มาชาอัลลอ|อัสสลามุ|วะอะลัยกุมุส|ซุบฮานัลลอ)"
    ),
]

SQL_CORRUPTION_MARKERS = [
    "%กกก%", "%คคค%", "%ตตต%", "%ف%", "%ل%", "%م%", "%ن%",
    "%อัลลอฮีด%", "%รับบิชรฮี%", "%ซอดฤี%", "%กอหู%", "%เกาหู%",
    "%อาภิน%", "%วันลุน%", "%อุกวะดัง%", "%มิลลิซาณี%",
    "%อัลเลาะห์%", "%เตาฮีต%", "%ชีริก%", "%มุสลีม%", "%อิสสลาม%",
]


def is_corrupted_text(text: str) -> bool:
    if not text:
        return False
    return any(p.search(text) for p in CORRUPTION_PATTERNS)


def proofread_batch_with_fallback(subset, gemini_client):
    """Proofread segments using Gemini first, falling back to DeepSeek if Gemini quota is exhausted."""
    if gemini_client is not None:
        try:
            return proofread_transcript_with_gemini(subset, gemini_client, batch_size=80)
        except Exception as e:
            print(f"  [Fallback] Gemini proofread error ({str(e)[:80]}), trying DeepSeek...")

    deepseek_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not deepseek_key:
        return subset

    import json as _json
    import requests as _req

    out = [dict(seg) for seg in subset]
    chunk_size = 50
    for i in range(0, len(out), chunk_size):
        chunk = out[i : i + chunk_size]
        numbered = "\n".join(f"{idx}: {s['text']}" for idx, s in enumerate(chunk))
        prompt = (
            "คุณคือผู้เชี่ยวชาญตรวจแก้คำบรรยายบรรยายศาสนาอิสลามภาษาไทย (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ)\n"
            "จงแก้เฉพาะคำที่ถอดเสียงเพี้ยน (โดยเฉพาะดุอาอ์และศัพท์อาหรับทับศัพท์ เช่น 'รับบิชรฮี ซอดฤี... ยักษ์ กอหู เกาหู ลี อัลลอฮุม อาภิน' -> 'เราะบบิชเราะฮ์ลี ศ็อดรี วะยัสซิรลี อัมรี วะฮ์ลุล อุกดะตัม มิลลิซานี ยัฟเกาะฮู เกาลี อัลลอฮุมมะ อามีน')\n"
            "ห้ามตัดทอน ห้ามย่อความ ห้ามเปลี่ยนจำนวนบรรทัด และตอบกลับเป็น JSON object รูปแบบ {\"0\": \"ข้อความที่แก้แล้ว\", ...} เท่านั้น:\n\n"
            + numbered
        )
        try:
            resp = _req.post(
                "https://api.deepseek.com/chat/completions",
                headers={
                    "Authorization": f"Bearer {deepseek_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [{"role": "user", "content": prompt}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.1,
                },
                timeout=60,
            )
            if resp.status_code == 200:
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = _json.loads(content)
                for idx_str, fixed_txt in parsed.items():
                    if idx_str.isdigit():
                        k = int(idx_str)
                        if 0 <= k < len(chunk) and isinstance(fixed_txt, str) and fixed_txt.strip():
                            chunk[k]["text"] = fixed_txt.strip()
        except Exception as de:
            print(f"  [DeepSeek] chunk error: {str(de)[:80]}")
    return out


def find_corrupted_videos(limit: int = 50, video_id: str = ""):
    """Query Turso for video_ids that contain corrupted transcript lines."""
    client = get_db_client()
    try:
        if video_id:
            seg_rs = client.execute(
                "SELECT start_time, text, speaker FROM transcripts WHERE video_id = ? ORDER BY start_time ASC",
                [video_id],
            )
            bad_lines = [row[1] for row in seg_rs.rows if is_corrupted_text(row[1])]
            return [(video_id, seg_rs.rows, bad_lines or [r[1] for r in seg_rs.rows[:1]])] if seg_rs.rows else []

        where_clause = " OR ".join(["text LIKE ?"] * len(SQL_CORRUPTION_MARKERS))
        rs = client.execute(
            f"SELECT DISTINCT video_id FROM transcripts WHERE {where_clause} LIMIT ?",
            SQL_CORRUPTION_MARKERS + [limit * 3],
        )
        candidate_ids = [row[0] for row in rs.rows]

        corrupted = []
        for vid in candidate_ids:
            seg_rs = client.execute(
                "SELECT start_time, text, speaker FROM transcripts WHERE video_id = ? ORDER BY start_time ASC",
                [vid],
            )
            bad_lines = [row[1] for row in seg_rs.rows if is_corrupted_text(row[1])]
            if bad_lines:
                corrupted.append((vid, seg_rs.rows, bad_lines))
                if len(corrupted) >= limit:
                    break
        return corrupted
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description="Repair corrupted Whisper/CC transcripts in Turso DB using Gemini/DeepSeek.")
    parser.add_argument("--limit", type=int, default=20, help="Max number of corrupted videos to repair per run")
    parser.add_argument("--video-id", type=str, default="", help="Repair one specific video_id")
    parser.add_argument("--full", action="store_true", help="Proofread ALL segments of matched videos instead of only flagged lines")
    parser.add_argument("--dry-run", action="store_true", help="Only list corrupted videos without modifying DB")
    args = parser.parse_args()

    gemini_key = os.environ.get("GEMINI_API_KEY")
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY")
    if not gemini_key and not deepseek_key and not args.dry_run:
        print("Error: GEMINI_API_KEY or DEEPSEEK_API_KEY is required in .env")
        sys.exit(1)

    print(f"Scanning Turso for corrupted transcripts (limit={args.limit}, video_id={args.video_id or 'auto'})...")
    corrupted = find_corrupted_videos(limit=args.limit, video_id=args.video_id)
    print(f"Found {len(corrupted)} video(s) with corrupted segments.")

    if not corrupted:
        return

    gemini_client = genai.Client(api_key=gemini_key) if (gemini_key and not args.dry_run) else None

    for idx, (vid, rows, bad_lines) in enumerate(corrupted, 1):
        print(f"\n[{idx}/{len(corrupted)}] Video: {vid} ({len(rows)} segs, {len(bad_lines)} corrupted)")
        print(f"  Sample bad line: {bad_lines[0][:100]}")

        if args.dry_run:
            continue

        transcript = [
            {
                "start": float(r[0]),
                "text": r[1],
                "speaker": r[2],
            }
            for r in rows
        ]

        if args.full:
            sorted_idx = list(range(len(transcript)))
        else:
            # Only send corrupted segments (+ 1 neighbor on each side for context) — 50x faster!
            target_indices = set()
            for i, seg in enumerate(transcript):
                if is_corrupted_text(seg["text"]):
                    for j in range(max(0, i - 1), min(len(transcript), i + 2)):
                        target_indices.add(j)
            sorted_idx = sorted(target_indices)

        subset = [transcript[i] for i in sorted_idx]
        cleaned_subset = proofread_batch_with_fallback(subset, gemini_client)
        cleaned = [dict(seg) for seg in transcript]
        for pos, orig_idx in enumerate(sorted_idx):
            cleaned[orig_idx]["text"] = cleaned_subset[pos]["text"]

        save_transcript_to_sqlite(vid, cleaned)
        remaining = sum(1 for s in cleaned if is_corrupted_text(s["text"]))
        print(f"  Repaired ({len(sorted_idx)}/{len(transcript)} segs checked) and saved! Remaining corrupted lines: {remaining}")


if __name__ == "__main__":
    main()
