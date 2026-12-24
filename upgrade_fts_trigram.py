"""
Zero-downtime upgrade of Turso `transcripts_fts` to SQLite FTS5 `tokenize='trigram'`
(solves Thai zero-space substring matching natively in C!).

Builds into `transcripts_fts_tri` in safe 50k-rowid batches (resumable via checkpoint),
then swaps `transcripts_fts_tri` -> `transcripts_fts` only after 100% completion.
"""
import json
import os
import sys
import time
from pathlib import Path
import requests
from dotenv import load_dotenv

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

load_dotenv(".env")
CKPT = Path("backend/cache/fts_trigram_ckpt.json")


def q1(url, hdr, sql, timeout=240):
    for attempt in range(25):
        t0 = time.time()
        try:
            r = requests.post(
                url,
                headers=hdr,
                json={"requests": [{"type": "execute", "stmt": {"sql": sql}}, {"type": "close"}]},
                timeout=timeout,
            )
            r.raise_for_status()
            res = r.json()["results"][0]
            if res.get("type") == "error":
                msg = str(res.get("error"))
                if "SQLITE_BUSY" in msg or "locked" in msg.lower():
                    print(f"  [BUSY #{attempt+1}] sleep 10s...", flush=True)
                    time.sleep(10)
                    continue
                raise RuntimeError(res)
            return res["response"]["result"], time.time() - t0
        except requests.exceptions.ReadTimeout:
            print(f"  [TIMEOUT #{attempt+1}] sleep 10s...", flush=True)
            time.sleep(10)
    raise RuntimeError(f"Failed after retries: {sql[:80]}")


def main():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    hdr = {"Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"], "Content-Type": "application/json"}

    max_tr = int(q1(url, hdr, "SELECT MAX(rowid) FROM transcripts")[0]["rows"][0][0]["value"])
    q1(
        url,
        hdr,
        "CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts_tri USING fts5("
        "video_id UNINDEXED, start_time UNINDEXED, timestamp UNINDEXED, text UNINDEXED, norm_text, tokenize='trigram')",
    )

    cur = 1
    if CKPT.exists():
        cur = int(json.loads(CKPT.read_text(encoding="utf-8")).get("next_rowid", 1))

    batch = 10000
    total_inserted = 0
    t_all = time.time()
    print(f"[fts-trigram] max_rowid={max_tr:,} | start={cur:,} | batch={batch:,}", flush=True)

    while cur <= max_tr:
        hi = min(cur + batch - 1, max_tr)
        res, dt = q1(
            url,
            hdr,
            f"INSERT INTO transcripts_fts_tri (video_id, start_time, timestamp, text, norm_text) "
            f"SELECT video_id, start_time, timestamp, text, norm_text FROM transcripts WHERE rowid BETWEEN {cur} AND {hi}",
            timeout=240,
        )
        aff = int(res.get("affected_row_count") or 0)
        total_inserted += aff
        cur = hi + 1
        CKPT.parent.mkdir(parents=True, exist_ok=True)
        CKPT.write_text(json.dumps({"next_rowid": cur, "max_rowid": max_tr}), encoding="utf-8")
        pct = min(100.0, hi / max_tr * 100.0)
        print(f"[{pct:5.1f}%] rowid..{hi:,}/{max_tr:,} | +{aff:,} in {dt:.1f}s | total={total_inserted:,}", flush=True)

    print("[fts-trigram] Swapping transcripts_fts_tri -> transcripts_fts...", flush=True)
    q1(url, hdr, "DROP TABLE IF EXISTS transcripts_fts", timeout=300)
    q1(url, hdr, "ALTER TABLE transcripts_fts_tri RENAME TO transcripts_fts", timeout=60)
    if CKPT.exists():
        CKPT.unlink()

    # Verify zero-space Thai substring search!
    res_test, dt_t = q1(url, hdr, "SELECT video_id, timestamp, substr(text,1,70) FROM transcripts_fts WHERE transcripts_fts MATCH '\"การเงิน\"' LIMIT 3")
    print(f"[DONE] Trigram FTS5 live! Total elapsed={(time.time()-t_all)/60:.1f}m | Test hit ({dt_t:.2f}s): {res_test['rows']}", flush=True)


if __name__ == "__main__":
    main()
