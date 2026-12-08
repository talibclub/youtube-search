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

# Patterns that strongly indicate Whisper Thai+Arabic hallucination
CORRUPTION_PATTERNS = [
    re.compile(r"[\u0E00-\u0E7F][\u0600-\u06FF]|[\u0600-\u06FF][\u0E00-\u0E7F]"),  # Arabic glued to Thai
    re.compile(r"([ก-ฮ])\1{2,}"),                                                   # 3+ identical Thai consonants e.g. กกก
    re.compile(r"[\u0E00-\u0E7F][A-Za-z]{1,2}[\u0E00-\u0E7F]"),                     # Stray Latin inside Thai word
]


def is_corrupted_text(text: str) -> bool:
    if not text:
        return False
    return any(p.search(text) for p in CORRUPTION_PATTERNS)


def find_corrupted_videos(limit: int = 50):
    """Query Turso for video_ids that contain corrupted transcript lines."""
    client = get_db_client()
    try:
        # Fast SQL pre-filter for common hallucination markers, then exact regex check in Python
        rs = client.execute(
            """
            SELECT DISTINCT video_id
            FROM transcripts
            WHERE text LIKE '%กกก%'
               OR text LIKE '%คคค%'
               OR text LIKE '%ตตต%'
               OR text LIKE '%ف%'
               OR text LIKE '%ل%'
               OR text LIKE '%م%'
               OR text LIKE '%ن%'
            LIMIT ?
            """,
            [limit * 3],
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
    parser = argparse.ArgumentParser(description="Repair corrupted Whisper transcripts in Turso DB using Gemini.")
    parser.add_argument("--limit", type=int, default=20, help="Max number of corrupted videos to repair per run")
    parser.add_argument("--dry-run", action="store_true", help="Only list corrupted videos without modifying DB")
    args = parser.parse_args()

    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not gemini_key and not args.dry_run:
        print("Error: GEMINI_API_KEY is required in .env")
        sys.exit(1)

    print(f"Scanning Turso for corrupted transcripts (limit={args.limit})...")
    corrupted = find_corrupted_videos(limit=args.limit)
    print(f"Found {len(corrupted)} video(s) with corrupted segments.")

    if not corrupted:
        return

    gemini_client = genai.Client(api_key=gemini_key) if not args.dry_run else None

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

        # Only send corrupted segments (+ 1 neighbor on each side for context) to Gemini — 50x faster!
        target_indices = set()
        for i, seg in enumerate(transcript):
            if is_corrupted_text(seg["text"]):
                for j in range(max(0, i - 1), min(len(transcript), i + 2)):
                    target_indices.add(j)

        sorted_idx = sorted(target_indices)
        subset = [transcript[i] for i in sorted_idx]
        cleaned_subset = proofread_transcript_with_gemini(subset, gemini_client, batch_size=80)
        cleaned = [dict(seg) for seg in transcript]
        for pos, orig_idx in enumerate(sorted_idx):
            cleaned[orig_idx]["text"] = cleaned_subset[pos]["text"]

        save_transcript_to_sqlite(vid, cleaned)
        remaining = sum(1 for s in cleaned if is_corrupted_text(s["text"]))
        print(f"  Repaired ({len(sorted_idx)}/{len(transcript)} segs checked) and saved! Remaining corrupted lines: {remaining}")


if __name__ == "__main__":
    main()
