"""
Ultra-safe, rate-limited syncer for `backend/cache/local_book_drafts/*.json` -> Turso `book_drafts`.
Tracks EXACT `rows_read` and `rows_written` returned by Turso on every single statement
and stops immediately if either safety budget is reached.
"""
import argparse
import json
import os
import sys
import time
import requests
from dotenv import load_dotenv

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

load_dotenv(".env")
DRAFTS_DIR = os.path.join("backend", "cache", "local_book_drafts")
SYNCED_LOG = os.path.join("backend", "cache", "synced_book_drafts_v2.json")


def load_synced() -> set:
    if os.path.exists(SYNCED_LOG):
        try:
            return set(json.load(open(SYNCED_LOG, encoding="utf-8")))
        except Exception:
            return set()
    return set()


def save_synced(synced: set) -> None:
    with open(SYNCED_LOG, "w", encoding="utf-8") as f:
        json.dump(sorted(synced), f, ensure_ascii=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=5, help="Drafts per HTTP request (small to avoid spikes)")
    parser.add_argument("--sleep", type=float, default=1.2, help="Seconds to sleep between batches")
    parser.add_argument("--max-rows-written", type=int, default=5000, help="Hard safety stop for rows_written")
    parser.add_argument("--max-rows-read", type=int, default=20000, help="Hard safety stop for rows_read")
    args = parser.parse_args()

    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    hdr = {"Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"], "Content-Type": "application/json"}
    sess = requests.Session()
    sess.headers.update(hdr)

    synced = load_synced()
    files = sorted(fn for fn in os.listdir(DRAFTS_DIR) if fn.endswith(".json"))
    todo = [fn for fn in files if os.path.splitext(fn)[0] not in synced]
    print(
        f"[GentleSync] Total local={len(files)} | Already synced={len(synced)} | Queued={len(todo)} "
        f"| batch={args.batch_size} | sleep={args.sleep}s | cap_rw={args.max_rows_written:,} | cap_rr={args.max_rows_read:,}",
        flush=True,
    )
    if not todo:
        print("[GentleSync] Nothing to sync!", flush=True)
        return

    tot_rw = 0
    tot_rr = 0
    ok = 0
    t0 = time.time()

    for i in range(0, len(todo), args.batch_size):
        chunk = todo[i : i + args.batch_size]
        reqs = []
        vids = []
        for fn in chunk:
            fp = os.path.join(DRAFTS_DIR, fn)
            try:
                data = json.load(open(fp, encoding="utf-8"))
            except Exception:
                continue
            vid = data.get("video_id") or os.path.splitext(fn)[0]
            title = str(data.get("title") or vid)
            style = str(data.get("style") or "book")
            draft_text = str(data.get("draft_text") or "")
            status = str(data.get("status") or "draft")
            if len(draft_text) < 80:
                continue
            reqs.append({
                "type": "execute",
                "stmt": {
                    "sql": (
                        "INSERT OR REPLACE INTO book_drafts "
                        "(video_id, title, style, draft_text, status, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)"
                    ),
                    "args": [
                        {"type": "text", "value": vid},
                        {"type": "text", "value": title},
                        {"type": "text", "value": style},
                        {"type": "text", "value": draft_text},
                        {"type": "text", "value": status},
                    ],
                },
            })
            vids.append(vid)

        if not reqs:
            continue
        reqs.append({"type": "close"})

        try:
            r = sess.post(url, json={"requests": reqs}, timeout=60)
            r.raise_for_status()
            results = r.json()["results"][:-1]
            errs = [x for x in results if x.get("type") != "ok"]
            if errs:
                print(f"[GentleSync] ERR batch {i}: {str(errs[0])[:160]} -> sleeping 10s", flush=True)
                time.sleep(10)
                continue
            rw = sum(int(x["response"]["result"].get("rows_written") or 0) for x in results)
            rr = sum(int(x["response"]["result"].get("rows_read") or 0) for x in results)
            tot_rw += rw
            tot_rr += rr
            for v in vids:
                synced.add(v)
            ok += len(vids)
            save_synced(synced)

            if ok <= 10 or ok % 100 < args.batch_size or i + args.batch_size >= len(todo):
                print(
                    f"[GentleSync] [{ok}/{len(todo)}] rw_total={tot_rw:,}/{args.max_rows_written:,} "
                    f"| rr_total={tot_rr:,}/{args.max_rows_read:,} | {(time.time()-t0)/60:.1f}m",
                    flush=True,
                )

            if tot_rw >= args.max_rows_written or tot_rr >= args.max_rows_read:
                print(f"[GentleSync SAFETY STOP] Reached budget! rw={tot_rw:,} rr={tot_rr:,}", flush=True)
                break
        except Exception as e:
            print(f"[GentleSync] RETRY batch {i}: {str(e)[:120]} -> sleeping 8s", flush=True)
            time.sleep(8)
            continue

        time.sleep(args.sleep)

    print(f"[GentleSync DONE] synced={ok:,} | total_rw={tot_rw:,} | total_rr={tot_rr:,} | elapsed={(time.time()-t0)/60:.1f}m", flush=True)


if __name__ == "__main__":
    main()
