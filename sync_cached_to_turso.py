"""
Gentle single-threaded background syncer: pushes any locally cached Gemini Audio
transcripts (`backend/cache/gemini_audio_done/*.json`) up to Turso Cloud DB one
by one with a 60s timeout so it never fights the main transcriber.
"""
import os
import sys
import glob
import json
import time
from dotenv import load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

load_dotenv(".env")

from retranscribe_gemini_audio import TursoHTTP, DONE_CACHE_DIR


def save_gentle(db: TursoHTTP, vid: str, rows: list):
    db.exec([
        ("DELETE FROM transcripts WHERE video_id = ?", [vid]),
        ("DELETE FROM transcripts_fts WHERE video_id = ?", [vid]),
    ], timeout=60, max_tries=3)
    for i in range(0, len(rows), 50):
        chunk = rows[i : i + 50]
        stmts = []
        for st, ts, txt, ntxt in chunk:
            stmts.append((
                "INSERT INTO transcripts (video_id, start_time, timestamp, text, norm_text) VALUES (?, ?, ?, ?, ?)",
                [vid, st, ts, txt, ntxt],
            ))
            stmts.append((
                "INSERT INTO transcripts_fts (video_id, start_time, timestamp, text, norm_text) VALUES (?, ?, ?, ?, ?)",
                [vid, st, ts, txt, ntxt],
            ))
        db.exec(stmts, timeout=60, max_tries=3)
    db.exec([
        ("INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES (?)", [vid]),
        ("DELETE FROM repaired_videos WHERE video_id = ?", [vid]),
        (
            "INSERT INTO retranscribe_audit (video_id, status, reason, updated_at) VALUES (?, 'done', 'gemini_audio_v1', CURRENT_TIMESTAMP) "
            "ON CONFLICT(video_id) DO UPDATE SET status='done', reason='gemini_audio_v1', updated_at=CURRENT_TIMESTAMP",
            [vid],
        ),
    ], timeout=60, max_tries=3)


def main():
    db = TursoHTTP()
    synced_total = 0
    while True:
        files = sorted(glob.glob(os.path.join(DONE_CACHE_DIR, "*.json")))
        if not files:
            time.sleep(60)
            continue
        for fp in files:
            vid = os.path.splitext(os.path.basename(fp))[0]
            try:
                d = json.load(open(fp, encoding="utf-8"))
                rows = [tuple(x) for x in d.get("rows", [])]
                if not rows:
                    os.remove(fp)
                    continue
                save_gentle(db, vid, rows)
                os.remove(fp)
                synced_total += 1
                print(f"[Sync] OK #{synced_total}: {vid} ({len(rows)} segs) | remaining={len(glob.glob(os.path.join(DONE_CACHE_DIR, '*.json')))}", flush=True)
                time.sleep(2)
            except Exception as e:
                print(f"[Sync] Retry later {vid}: {str(e)[:90]}", flush=True)
                time.sleep(10)
        time.sleep(30)


if __name__ == "__main__":
    main()
