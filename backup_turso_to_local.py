"""
Resumable, quota-safe full backup of Turso Cloud DB -> local SQLite file `backend/cache/turso_full_backup.db`.
Copies: transcribed_videos, book_drafts, transcripts, transcript_embeddings (total ~1.8M rows_read).
"""
import os
import sys
import time
import base64
import sqlite3
import requests
from dotenv import load_dotenv

load_dotenv(".env")

URL = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
HDRS = {
    "Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"],
    "Content-Type": "application/json",
}
OUT_DB = r"backend\cache\turso_full_backup.db"


def turso_query(sql, args=None, timeout=60):
    stmt = {"sql": sql}
    if args:
        stmt["args"] = args
    for attempt in range(5):
        try:
            r = requests.post(URL, headers=HDRS, json={"requests": [{"type": "execute", "stmt": stmt}, {"type": "close"}]}, timeout=timeout)
            r.raise_for_status()
            res = r.json()["results"][0]
            if res.get("type") == "ok":
                return res["response"]["result"]
            print(f"  [WARN] SQL error: {res.get('error')} (attempt {attempt+1})")
        except Exception as e:
            print(f"  [RETRY {attempt+1}] {str(e)[:100]}")
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Failed query after 5 attempts: {sql[:100]}")


def decode_cell(cell):
    t = cell.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(cell["value"])
    if t == "float":
        return float(cell["value"])
    if t == "blob":
        s = cell["base64"]
        return base64.b64decode(s + "=" * (-len(s) % 4))
    return cell.get("value")


def main():
    os.makedirs(os.path.dirname(OUT_DB), exist_ok=True)
    conn = sqlite3.connect(OUT_DB)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    c = conn.cursor()

    c.executescript("""
        CREATE TABLE IF NOT EXISTS transcribed_videos (video_id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS book_drafts (
            video_id TEXT PRIMARY KEY,
            title TEXT,
            style TEXT DEFAULT 'book',
            draft_text TEXT,
            status TEXT DEFAULT 'draft',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS transcripts (
            id INTEGER PRIMARY KEY,
            video_id TEXT,
            start_time REAL,
            timestamp TEXT,
            text TEXT,
            norm_text TEXT,
            speaker TEXT
        );
        CREATE TABLE IF NOT EXISTS transcript_embeddings (
            id INTEGER PRIMARY KEY,
            video_id TEXT,
            start_time REAL,
            embedding BLOB
        );
    """)
    conn.commit()

    # 1. transcribed_videos
    t0 = time.time()
    res = turso_query("SELECT video_id FROM transcribed_videos")
    rows = [(decode_cell(r[0]),) for r in res["rows"]]
    c.executemany("INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES (?)", rows)
    conn.commit()
    print(f"[1/4] transcribed_videos: {len(rows)} rows in {time.time()-t0:.1f}s")

    # 2. book_drafts (skip if already backed up)
    existing_bd = c.execute("SELECT COUNT(*) FROM book_drafts").fetchone()[0]
    if existing_bd >= 1450:
        print(f"[2/4] book_drafts: already backed up ({existing_bd} rows), skipping")
    else:
        t0 = time.time()
        max_bd = decode_cell(turso_query("SELECT COALESCE(MAX(rowid), 0) FROM book_drafts")["rows"][0][0])
        cur = 0
        total_bd = 0
        while cur < max_bd:
            res = turso_query(
                "SELECT rowid, video_id, title, style, draft_text, status, updated_at FROM book_drafts WHERE rowid > ? ORDER BY rowid ASC LIMIT 100",
                [{"type": "integer", "value": str(cur)}],
            )
            if not res["rows"]:
                break
            batch = []
            for r in res["rows"]:
                cur = decode_cell(r[0])
                batch.append(tuple(decode_cell(x) for x in r[1:]))
            c.executemany(
                "INSERT OR REPLACE INTO book_drafts (video_id, title, style, draft_text, status, updated_at) VALUES (?,?,?,?,?,?)",
                batch,
            )
            conn.commit()
            total_bd += len(batch)
        print(f"[2/4] book_drafts: {total_bd} rows in {time.time()-t0:.1f}s")

    # 3. transcripts (resumable by rowid)
    t0 = time.time()
    cur = c.execute("SELECT COALESCE(MAX(id), 0) FROM transcripts").fetchone()[0]
    max_tr = decode_cell(turso_query("SELECT COALESCE(MAX(rowid), 0) FROM transcripts")["rows"][0][0])
    print(f"[3/4] transcripts: resuming from rowid {cur} -> {max_tr}")
    copied_tr = 0
    while cur < max_tr:
        res = turso_query(
            "SELECT rowid, video_id, start_time, timestamp, text, norm_text, speaker FROM transcripts WHERE rowid > ? ORDER BY rowid ASC LIMIT 4000",
            [{"type": "integer", "value": str(cur)}],
        )
        if not res["rows"]:
            break
        batch = [tuple(decode_cell(x) for x in r) for r in res["rows"]]
        cur = batch[-1][0]
        c.executemany(
            "INSERT OR IGNORE INTO transcripts (id, video_id, start_time, timestamp, text, norm_text, speaker) VALUES (?,?,?,?,?,?,?)",
            batch,
        )
        conn.commit()
        copied_tr += len(batch)
        if copied_tr % 80000 < 4000 or cur >= max_tr:
            print(f"  transcripts: {cur:,}/{max_tr:,} ({cur*100.0/max(1,max_tr):.1f}%) in {time.time()-t0:.1f}s")

    # 4. transcript_embeddings (resumable by rowid)
    t0 = time.time()
    cur = c.execute("SELECT COALESCE(MAX(id), 0) FROM transcript_embeddings").fetchone()[0]
    max_em = decode_cell(turso_query("SELECT COALESCE(MAX(rowid), 0) FROM transcript_embeddings")["rows"][0][0])
    print(f"[4/4] transcript_embeddings: resuming from rowid {cur} -> {max_em}")
    copied_em = 0
    while cur < max_em:
        res = turso_query(
            "SELECT rowid, video_id, start_time, embedding FROM transcript_embeddings WHERE rowid > ? ORDER BY rowid ASC LIMIT 400",
            [{"type": "integer", "value": str(cur)}],
        )
        if not res["rows"]:
            break
        batch = [tuple(decode_cell(x) for x in r) for r in res["rows"]]
        cur = batch[-1][0]
        c.executemany(
            "INSERT OR IGNORE INTO transcript_embeddings (id, video_id, start_time, embedding) VALUES (?,?,?,?)",
            batch,
        )
        conn.commit()
        copied_em += len(batch)
        if copied_em % 8000 < 400 or cur >= max_em:
            print(f"  embeddings: {cur:,}/{max_em:,} ({cur*100.0/max(1,max_em):.1f}%) in {time.time()-t0:.1f}s")

    conn.close()
    sz_mb = os.path.getsize(OUT_DB) / (1024 * 1024)
    print(f"BACKUP COMPLETE! {OUT_DB} ({sz_mb:.1f} MB)")


if __name__ == "__main__":
    main()
