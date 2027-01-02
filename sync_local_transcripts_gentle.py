"""
One-shot gentle syncer for `backend/cache/gemini_audio_done/*.json` -> Turso Cloud DB.
- Tracks EXACT `rows_read` and `rows_written` on every batch.
- Never touches `transcripts_fts` per video (avoids 1.7M-row full scan).
- Marks `qa_repaired=true` files directly as done in `repaired_videos`.
- Removes local JSON only after Turso confirms commit.
"""
import argparse
import glob
import json
import os
import sys
import time
import requests
from dotenv import load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

load_dotenv(".env")
DONE_CACHE_DIR = os.path.join("backend", "cache", "gemini_audio_done")


def _arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": "1" if v else "0"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def exec_stmts(sess, url, stmts, timeout=45):
    reqs = [{"type": "execute", "stmt": {"sql": s, "args": [_arg(a) for a in p]}} for s, p in stmts] + [{"type": "close"}]
    for attempt in range(5):
        try:
            r = sess.post(url, json={"requests": reqs}, timeout=timeout)
            r.raise_for_status()
            res = r.json()["results"][:-1]
            errs = [x for x in res if x.get("type") != "ok"]
            if errs:
                raise RuntimeError(str(errs[0])[:160])
            rw = sum(int(x["response"]["result"].get("rows_written") or 0) for x in res)
            rr = sum(int(x["response"]["result"].get("rows_read") or 0) for x in res)
            return rw, rr
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sleep", type=float, default=0.6, help="Pause between HTTP batches")
    parser.add_argument("--chunk-size", type=int, default=60, help="Transcript rows per batch")
    args = parser.parse_args()

    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    hdr = {"Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"], "Content-Type": "application/json"}
    sess = requests.Session()
    sess.headers.update(hdr)

    files = sorted(glob.glob(os.path.join(DONE_CACHE_DIR, "*.json")))
    print(f"[GentleTxSync] Queued={len(files)} videos | chunk={args.chunk_size} | sleep={args.sleep}s", flush=True)
    if not files:
        return

    tot_rw = 0
    tot_rr = 0
    ok = 0
    t0 = time.time()

    for idx, fp in enumerate(files, 1):
        vid = os.path.splitext(os.path.basename(fp))[0]
        try:
            d = json.load(open(fp, encoding="utf-8"))
            rows = d.get("rows", [])
            qa_done = bool(d.get("qa_repaired"))
            if not rows:
                os.remove(fp)
                continue

            rw, rr = exec_stmts(sess, url, [("DELETE FROM transcripts WHERE video_id = ?", [vid])])
            tot_rw += rw
            tot_rr += rr

            for i in range(0, len(rows), args.chunk_size):
                chunk = rows[i : i + args.chunk_size]
                stmts = [
                    (
                        "INSERT INTO transcripts (video_id, start_time, timestamp, text, norm_text) VALUES (?, ?, ?, ?, ?)",
                        [vid, r[0], r[1], r[2], r[3]],
                    )
                    for r in chunk
                ]
                rw, rr = exec_stmts(sess, url, stmts)
                tot_rw += rw
                tot_rr += rr
                time.sleep(args.sleep)

            meta_stmts = [
                ("INSERT OR IGNORE INTO transcribed_videos (video_id) VALUES (?)", [vid]),
                (
                    "INSERT INTO retranscribe_audit (video_id, status, reason, updated_at) "
                    "VALUES (?, 'done', 'gemini_audio_v1', CURRENT_TIMESTAMP) "
                    "ON CONFLICT(video_id) DO UPDATE SET status='done', reason='gemini_audio_v1', updated_at=CURRENT_TIMESTAMP",
                    [vid],
                ),
            ]
            if qa_done:
                meta_stmts.append((
                    "INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed, repaired_at) VALUES (?, 0, CURRENT_TIMESTAMP)",
                    [vid],
                ))
            rw, rr = exec_stmts(sess, url, meta_stmts)
            tot_rw += rw
            tot_rr += rr

            os.remove(fp)
            ok += 1
            if ok <= 5 or ok % 25 == 0 or idx == len(files):
                print(
                    f"[GentleTxSync] [{ok}/{len(files)}] {vid} ({len(rows)} segs) "
                    f"| rw_total={tot_rw:,} | rr_total={tot_rr:,} | {(time.time()-t0)/60:.1f}m",
                    flush=True,
                )
        except Exception as e:
            print(f"[GentleTxSync] ERR {vid}: {str(e)[:120]} -> sleep 5s", flush=True)
            time.sleep(5)

    print(
        f"[GentleTxSync DONE] synced={ok}/{len(files)} | total_rw={tot_rw:,} | total_rr={tot_rr:,} "
        f"| elapsed={(time.time()-t0)/60:.1f}m",
        flush=True,
    )


if __name__ == "__main__":
    main()
