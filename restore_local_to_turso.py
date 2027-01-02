"""
Resumable restore of local SQLite backup `backend/cache/turso_full_backup.db` -> new Turso Cloud DB.
Restores:
  1. Schema (transcribed_videos, book_drafts, transcripts, transcripts_fts, transcript_embeddings + indexes)
  2. transcribed_videos (2,544 rows)
  3. book_drafts (1,459 rows)
  4. transcripts + transcripts_fts (1,841,129 rows, resumable)
  5. transcript_embeddings (110,862 rows, with float8 DiskANN idx_embeddings active so all vectors are indexed!)
"""
import os
import sys
import time
import base64
import sqlite3
import requests

SRC_DB = r"backend\cache\turso_full_backup.db"
NEW_URL = os.environ["NEW_TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
NEW_HDRS = {
    "Authorization": "Bearer " + os.environ["NEW_TURSO_AUTH_TOKEN"],
    "Content-Type": "application/json",
}

SESSION = requests.Session()
SESSION.headers.update(NEW_HDRS)


def arg_val(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": "1" if v else "0"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    if isinstance(v, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(v)).decode("ascii")}
    return {"type": "text", "value": str(v)}


def turso_exec(stmts, timeout=90):
    reqs = []
    for s in stmts:
        if isinstance(s, tuple):
            sql, args = s
            reqs.append({"type": "execute", "stmt": {"sql": sql, "args": [arg_val(a) for a in args]}})
        else:
            reqs.append({"type": "execute", "stmt": {"sql": s}})
    reqs.append({"type": "close"})

    for attempt in range(6):
        try:
            r = SESSION.post(NEW_URL, json={"requests": reqs}, timeout=timeout)
            r.raise_for_status()
            results = r.json()["results"]
            err = next((x for x in results if x.get("type") == "error"), None)
            if not err:
                return results
            print(f"  [WARN] Turso error (attempt {attempt+1}): {str(err.get('error'))[:140]}")
        except Exception as e:
            print(f"  [RETRY {attempt+1}] {str(e)[:120]}")
        time.sleep(2 * (attempt + 1))
    raise RuntimeError("Turso batch failed after 6 attempts")


def main():
    conn = sqlite3.connect(SRC_DB)
    c = conn.cursor()

    # 1. Schema
    print("[1/5] Creating schema on new Turso DB...")
    turso_exec([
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
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""",
        "CREATE TABLE IF NOT EXISTS transcript_embeddings (video_id TEXT, start_time REAL, embedding F32_BLOB(1024))",
        "CREATE INDEX IF NOT EXISTS idx_emb_video_id ON transcript_embeddings(video_id)",
    ])
    print("  Schema ready!")

    # 2. transcribed_videos
    t0 = time.time()
    vids = [r[0] for r in c.execute("SELECT video_id FROM transcribed_videos").fetchall()]
    for i in range(0, len(vids), 500):
        chunk = vids[i : i + 500]
        ph = ",".join(["(?)"] * len(chunk))
        turso_exec([(f"INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES {ph}", chunk)])
    print(f"[2/5] transcribed_videos: {len(vids)} rows in {time.time()-t0:.1f}s")

    # 3. book_drafts
    t0 = time.time()
    bds = c.execute("SELECT video_id, title, style, draft_text, status, updated_at FROM book_drafts").fetchall()
    for i in range(0, len(bds), 15):
        chunk = bds[i : i + 15]
        ph = ",".join(["(?,?,?,?,?,?)"] * len(chunk))
        params = [x for row in chunk for x in row]
        turso_exec([(f"INSERT OR REPLACE INTO book_drafts (video_id, title, style, draft_text, status, updated_at) VALUES {ph}", params)])
    print(f"[3/5] book_drafts: {len(bds)} rows in {time.time()-t0:.1f}s")

    # 4. transcripts + transcripts_fts (resumable via row count)
    t0 = time.time()
    r_cnt = turso_exec(["SELECT COUNT(*) FROM transcripts"])[0]["response"]["result"]["rows"][0][0]["value"]
    already_tr = int(r_cnt)
    total_tr = c.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
    print(f"[4/5] transcripts + FTS: already={already_tr:,} / total={total_tr:,}")
    if already_tr < total_tr:
        cur_id = 0
        if already_tr > 0:
            row_id_res = c.execute("SELECT id FROM transcripts ORDER BY id ASC LIMIT 1 OFFSET ?", (already_tr - 1,)).fetchone()
            cur_id = row_id_res[0] if row_id_res else 0
        done = already_tr
        batch_size = 500
        while True:
            rows = c.execute(
                "SELECT id, video_id, start_time, timestamp, text, norm_text, speaker FROM transcripts WHERE id > ? ORDER BY id ASC LIMIT ?",
                (cur_id, batch_size),
            ).fetchall()
            if not rows:
                break
            cur_id = rows[-1][0]
            ph_t = ",".join(["(?,?,?,?,?,?)"] * len(rows))
            params_t = [x for r in rows for x in r[1:]]
            ph_f = ",".join(["(?,?,?,?,?)"] * len(rows))
            params_f = [x for r in rows for x in (r[1], r[2], r[3], r[4], r[5])]
            turso_exec([
                (f"INSERT INTO transcripts (video_id, start_time, timestamp, text, norm_text, speaker) VALUES {ph_t}", params_t),
                (f"INSERT INTO transcripts_fts (video_id, start_time, timestamp, text, norm_text) VALUES {ph_f}", params_f),
            ])
            done += len(rows)
            if done % 25000 < batch_size or done >= total_tr:
                rate = (done - already_tr) / max(1e-3, time.time() - t0)
                eta = (total_tr - done) / max(1e-3, rate) / 60.0
                print(f"  transcripts+FTS: {done:,}/{total_tr:,} ({done*100.0/total_tr:.1f}%) | {rate:.0f} rows/s | ETA={eta:.1f}m")
    print(f"[4/5] transcripts + FTS COMPLETE in {(time.time()-t0)/60:.1f}m!")

    # 5. Create float8 DiskANN index BEFORE inserting embeddings so every vector is indexed natively!
    print("[5/5] Ensuring float8 DiskANN idx_embeddings and uploading remaining videos safely by video_id...")
    turso_exec([
        "CREATE INDEX IF NOT EXISTS idx_embeddings ON transcript_embeddings (libsql_vector_idx(embedding, 'metric=cosine', 'compress_neighbors=float8'))"
    ])
    t0 = time.time()
    done_vids = {
        r[0]["value"]
        for r in turso_exec(["SELECT DISTINCT video_id FROM transcript_embeddings"])[0]["response"]["result"]["rows"]
    }
    local_vids = [r[0] for r in c.execute("SELECT DISTINCT video_id FROM transcript_embeddings ORDER BY id ASC").fetchall()]
    todo_vids = [v for v in local_vids if v not in done_vids]
    print(f"  embeddings: already_videos={len(done_vids):,} | todo_videos={len(todo_vids):,} / local_total={len(local_vids):,}")
    uploaded_vecs = 0
    for idx_v, vid in enumerate(todo_vids, 1):
        rows = c.execute(
            "SELECT video_id, start_time, embedding FROM transcript_embeddings WHERE video_id = ? ORDER BY start_time ASC",
            (vid,),
        ).fetchall()
        for k in range(0, len(rows), 50):
            chunk = rows[k : k + 50]
            ph = ",".join(["(?,?,?)"] * len(chunk))
            params = [x for r in chunk for x in r]
            turso_exec([(f"INSERT INTO transcript_embeddings (video_id, start_time, embedding) VALUES {ph}", params)], timeout=120)
            uploaded_vecs += len(chunk)
        if idx_v <= 5 or idx_v % 20 == 0 or idx_v == len(todo_vids):
            rate_v = idx_v / max(1e-3, (time.time() - t0) / 60.0)
            eta_m = (len(todo_vids) - idx_v) / max(1e-3, rate_v)
            print(f"  embeddings+index: [{idx_v}/{len(todo_vids)}] {vid} (+{len(rows)} vecs, total_uploaded={uploaded_vecs:,}) | {rate_v:.1f} vids/min | ETA={eta_m:.0f}m")
        time.sleep(0.1)

    conn.close()
    print("RESTORE TO NEW TURSO DB 100% COMPLETE!")


if __name__ == "__main__":
    main()
