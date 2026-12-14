"""
Audit all transcribed videos in Turso Cloud DB (`vmafia`) to detect transcripts that are
severely garbled, hallucinated (Whisper repetition loops), empty/truncated, or Arabic-only
videos mistakenly forced into Thai gibberish.

Outputs:
  - backend/cache/retranscribe_queue.json (sorted by severity)
Optional:
  - --unmark-repaired : removes flagged video_ids from `repaired_videos` so they do not
    falsely display "แก้คำผิดแล้ว" until re-transcribed from actual audio.

Usage:
  python -u audit_gibberish_transcripts.py
  python -u audit_gibberish_transcripts.py --unmark-repaired
"""
import os
import re
import sys
import json
import gzip
import time
import argparse
import requests
from collections import Counter
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# High-signal Thai gibberish / impossible cluster patterns from YouTube Auto-CC or Whisper forced-Thai on Arabic
IMPOSSIBLE_THAI_RE = re.compile(
    r"([ก-ฮ])\1{2,}|"                         # Triple Thai consonants e.g. กกก
    r"[\u0E00-\u0E7F][\u0600-\u06FF]|"        # Thai directly touching Arabic
    r"[\u0600-\u06FF][\u0E00-\u0E7F]|"        # Arabic directly touching Thai
    r"[\u0E31\u0E34-\u0E3A]{2,}|"             # Stacked Thai vowels
    r"[\u0E48-\u0E4B]{2,}|"                   # Stacked Thai tone marks
    r"[ฤฦ][\u0E31\u0E34-\u0E3A]|"             # Vowel on ฤ/ฦ e.g. ซอดฤี
    r"[\u0E00-\u0E7F][A-Za-z]{1,2}[\u0E00-\u0E7F]"  # Stray 1-2 Latin chars inside Thai
)

# Common Thai function / Islamic lecture words expected in real Thai lectures
COMMON_THAI_WORDS = [
    "ที่", "และ", "ใน", "ของ", "ไม่", "เป็น", "จะ", "ได้", "มี", "ว่า",
    "กับ", "ก็", "ให้", "การ", "คน", "เรา", "เขา", "นี้", "นั้น", "แต่",
    "หรือ", "ถ้า", "เพราะ", "อัลลอ", "นบี", "ท่าน", "ครับ", "นะ", "คือ", "มัน",
    "ไป", "มา", "อยู่", "แล้ว", "ต้อง", "ทำ", "พูด", "บอก", "เรื่อง", "ความ",
]

NON_THAI_TITLE_RE = re.compile(r"\[?\s*arabic[\s\-/]*(eng|english)?\s*\]?|อาหรับล้วน|english\s+only", re.IGNORECASE)


def turso_pipeline(url, hdrs, stmts, timeout=60):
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
                        else {"type": "text", "value": str(a)}
                        for a in args
                    ],
                },
            })
        else:
            reqs.append({"type": "execute", "stmt": {"sql": s}})
    reqs.append({"type": "close"})
    r = requests.post(url, headers=hdrs, json={"requests": reqs}, timeout=timeout)
    r.raise_for_status()
    return r.json()["results"]


def load_video_titles():
    titles = {}
    cache_dir = os.path.join("backend", "cache", "channel_videos")
    if not os.path.isdir(cache_dir):
        return titles
    for fn in os.listdir(cache_dir):
        if not fn.endswith(".json.gz"):
            continue
        try:
            with gzip.open(os.path.join(cache_dir, fn), "rt", encoding="utf-8") as f:
                data = json.load(f)
                vids = data.get("videos", data) if isinstance(data, dict) else data
                for v in vids:
                    if isinstance(v, dict) and v.get("id"):
                        titles[v["id"]] = v.get("title", "")
        except Exception:
            pass
    return titles


def score_sample(vid: str, title: str, lines: list):
    reasons = []
    severity = 0

    clean_lines = [ln.strip() for ln in lines if ln and ln.strip()]
    if len(clean_lines) < 3:
        reasons.append(f"too_few_segments ({len(clean_lines)})")
        severity += 80
        return severity, reasons

    full_text = " ".join(clean_lines)
    total_chars = len(full_text)
    if total_chars < 60:
        reasons.append(f"too_short ({total_chars} chars)")
        severity += 70

    # 1. Whisper repetition / hallucination loop check
    norm_lines = [re.sub(r"\s+", " ", ln.lower()).strip() for ln in clean_lines if len(ln.strip()) >= 8]
    if norm_lines:
        counts = Counter(norm_lines)
        top_line, top_cnt = counts.most_common(1)[0]
        if top_cnt >= 4 or (len(norm_lines) >= 6 and (top_cnt / len(norm_lines)) >= 0.4):
            reasons.append(f"whisper_loop ({top_cnt}/{len(norm_lines)} identical: '{top_line[:35]}')")
            severity += 75

    # Consecutive duplicate check
    consec = 1
    max_consec = 1
    for i in range(1, len(norm_lines)):
        if norm_lines[i] == norm_lines[i - 1]:
            consec += 1
            max_consec = max(max_consec, consec)
        else:
            consec = 1
    if max_consec >= 3:
        reasons.append(f"consecutive_loop ({max_consec}x)")
        severity += 50

    # 2. Thai vs Arabic/Latin ratio & forced-Thai on Arabic-Eng videos
    thai_chars = len(re.findall(r"[\u0E00-\u0E7F]", full_text))
    thai_ratio = thai_chars / max(1, total_chars)
    if NON_THAI_TITLE_RE.search(title or "") and thai_ratio > 0.55:
        reasons.append(f"forced_thai_on_arabic_title (thai={thai_ratio:.0%})")
        severity += 85

    # 3. Impossible Thai clusters / script-mixing density
    bad_hits = len(IMPOSSIBLE_THAI_RE.findall(full_text))
    if bad_hits >= 5 and (bad_hits / max(1, len(clean_lines))) >= 0.25:
        reasons.append(f"heavy_script_corruption ({bad_hits} hits in {len(clean_lines)} lines)")
        severity += min(65, 25 + bad_hits * 3)

    # 4. Low common-Thai-word density (strong indicator of gibberish syllables like "มาไฮฮิดโมโห โอสมาฮริกิตาฮิดไอแรง")
    if thai_chars >= 250:
        common_hits = sum(full_text.count(w) for w in COMMON_THAI_WORDS)
        hits_per_100 = (common_hits / thai_chars) * 100.0
        if hits_per_100 < 2.2:
            reasons.append(f"low_thai_coherence (score={hits_per_100:.2f}/100)")
            severity += 65
        elif hits_per_100 < 3.2 and bad_hits >= 2:
            reasons.append(f"weak_thai_coherence+corruption (score={hits_per_100:.2f}/100, hits={bad_hits})")
            severity += 45

    return severity, reasons


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=40)
    parser.add_argument("--sample-lines", type=int, default=20)
    parser.add_argument("--min-severity", type=int, default=55)
    parser.add_argument("--unmark-repaired", action="store_true", help="Remove flagged videos from repaired_videos")
    parser.add_argument("--output", default=os.path.join("backend", "cache", "retranscribe_queue.json"))
    args = parser.parse_args()

    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    hdrs = {
        "Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"],
        "Content-Type": "application/json",
    }

    titles = load_video_titles()
    res = turso_pipeline(url, hdrs, ["SELECT video_id FROM transcribed_videos"])
    vids = [r[0]["value"] for r in res[0]["response"]["result"]["rows"]]
    print(f"Auditing {len(vids)} transcribed videos (sample={args.sample_lines} lines/video)...")

    flagged = []
    t0 = time.time()
    for i in range(0, len(vids), args.batch_size):
        batch = vids[i:i + args.batch_size]
        stmts = [
            ("SELECT text FROM transcripts WHERE video_id = ? ORDER BY start_time ASC LIMIT ?", [vid, args.sample_lines])
            for vid in batch
        ]
        try:
            results = turso_pipeline(url, hdrs, stmts, timeout=60)
        except Exception as e:
            print(f"  Batch {i} error: {str(e)[:100]} (retrying once)")
            time.sleep(2)
            results = turso_pipeline(url, hdrs, stmts, timeout=60)

        for vid, r in zip(batch, results):
            if r.get("type") != "ok":
                continue
            rows = r["response"]["result"].get("rows", [])
            lines = [row[0].get("value", "") if row and row[0].get("type") != "null" else "" for row in rows]
            title = titles.get(vid, "")
            sev, reasons = score_sample(vid, title, lines)
            if sev >= args.min_severity:
                flagged.append({
                    "video_id": vid,
                    "title": title,
                    "severity": sev,
                    "reasons": reasons,
                    "sample": " | ".join(lines[:3])[:220],
                })

        done_n = min(i + args.batch_size, len(vids))
        if done_n % 400 == 0 or done_n == len(vids):
            print(f"  Scanned {done_n}/{len(vids)} | Flagged={len(flagged)} ({time.time()-t0:.1f}s)")

    flagged.sort(key=lambda x: x["severity"], reverse=True)
    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump({
            "scanned_total": len(vids),
            "flagged_count": len(flagged),
            "min_severity": args.min_severity,
            "items": flagged,
        }, f, ensure_ascii=False, indent=2)

    print(f"\nDONE! Flagged {len(flagged)}/{len(vids)} videos -> {args.output}")
    if flagged:
        print("\nTop 10 most severe:")
        for item in flagged[:10]:
            print(f"  [{item['severity']}] {item['video_id']} | {item['title'][:50]} | {', '.join(item['reasons'])}")
            print(f"       sample: {item['sample'][:120]}")

    if args.unmark_repaired and flagged:
        print(f"\nUnmarking {len(flagged)} flagged videos from repaired_videos...")
        for i in range(0, len(flagged), 50):
            chunk = flagged[i:i + 50]
            stmts = [("DELETE FROM repaired_videos WHERE video_id = ?", [x["video_id"]]) for x in chunk]
            turso_pipeline(url, hdrs, stmts, timeout=60)
        print("Unmarked successfully.")


if __name__ == "__main__":
    main()
