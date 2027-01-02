"""
Fast resumable uploader: Turso `transcript_embeddings_staging` (146,360 x 1024-dim F32_BLOB)
-> Pinecone Serverless Index (`assabiqoon-vectors`, cosine 1024-dim).

Uses pure REST API (no extra SDK required) with parallel upsert workers.
"""
import argparse
import base64
import json
import os
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from dotenv import load_dotenv

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

load_dotenv(".env")
CKPT = Path("backend/cache/pinecone_upload_ckpt.json")


def turso_fetch_batch(session, turso_url, turso_hdrs, lo, hi):
    sql = (
        f"SELECT rowid, video_id, start_time, embedding "
        f"FROM transcript_embeddings_staging WHERE rowid BETWEEN {lo} AND {hi}"
    )
    r = session.post(
        turso_url,
        headers=turso_hdrs,
        json={"requests": [{"type": "execute", "stmt": {"sql": sql}}, {"type": "close"}]},
        timeout=90,
    )
    r.raise_for_status()
    res = r.json()["results"][0]
    if res.get("type") != "ok":
        raise RuntimeError(res.get("error"))
    out = []
    for row in res["response"]["result"]["rows"]:
        rowid = int(row[0]["value"])
        vid = row[1]["value"]
        st = float(row[2]["value"])
        blob_b64 = row[3]["base64"]
        raw = base64.b64decode(blob_b64 + "=" * (-len(blob_b64) % 4))
        if len(raw) != 4096:
            continue
        vec = [round(x, 5) for x in struct.unpack("<1024f", raw)]
        out.append({
            "id": f"{vid}_{rowid}",
            "values": vec,
            "metadata": {"v": vid, "s": round(st, 2)},
        })
    return out


def pinecone_upsert_chunk(pc_host, pc_key, vectors):
    url = f"{pc_host.rstrip('/')}/vectors/upsert"
    hdrs = {
        "Api-Key": pc_key,
        "Content-Type": "application/json",
        "X-Pinecone-API-Version": "2025-01",
    }
    for attempt in range(5):
        try:
            r = requests.post(url, headers=hdrs, json={"vectors": vectors}, timeout=60)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            return len(vectors)
        except Exception as e:
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch-size", type=int, default=400)
    parser.add_argument("--upsert-size", type=int, default=100)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--start-rowid", type=int, default=0)
    args = parser.parse_args()

    pc_host = os.environ.get("PINECONE_HOST", "").strip()
    pc_key = os.environ.get("PINECONE_API_KEY", "").strip()
    if not pc_host or not pc_key:
        print("ERROR: PINECONE_HOST and PINECONE_API_KEY must be set in .env", flush=True)
        sys.exit(1)

    turso_url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    turso_hdrs = {
        "Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"],
        "Content-Type": "application/json",
    }

    sess = requests.Session()
    r = sess.post(
        turso_url,
        headers=turso_hdrs,
        json={"requests": [{"type": "execute", "stmt": {"sql": "SELECT MAX(rowid) FROM transcript_embeddings_staging"}}, {"type": "close"}]},
        timeout=30,
    )
    r.raise_for_status()
    max_rowid = int(r.json()["results"][0]["response"]["result"]["rows"][0][0]["value"])

    cur = args.start_rowid
    if cur <= 0:
        if CKPT.exists():
            cur = int(json.loads(CKPT.read_text(encoding="utf-8")).get("next_rowid", 1))
        else:
            cur = 1

    print(f"[pinecone-upload] max_rowid={max_rowid:,} | start={cur:,} | fetch={args.fetch_size} | upsert={args.upsert_size} | workers={args.workers}", flush=True)
    t_all = time.time()
    uploaded = 0
    step = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while cur <= max_rowid:
            hi = min(cur + args.fetch_size - 1, max_rowid)
            t0 = time.time()
            vecs = turso_fetch_batch(sess, turso_url, turso_hdrs, cur, hi)
            if vecs:
                chunks = [vecs[i:i + args.upsert_size] for i in range(0, len(vecs), args.upsert_size)]
                futs = [pool.submit(pinecone_upsert_chunk, pc_host, pc_key, ch) for ch in chunks]
                for f in as_completed(futs):
                    uploaded += f.result()

            cur = hi + 1
            step += 1
            CKPT.parent.mkdir(parents=True, exist_ok=True)
            CKPT.write_text(json.dumps({"next_rowid": cur, "max_rowid": max_rowid}), encoding="utf-8")

            if step <= 3 or step % 5 == 0 or cur > max_rowid:
                dt = time.time() - t0
                rate = uploaded / max(1e-3, time.time() - t_all)
                eta_min = (max_rowid - hi) / max(1e-3, rate) / 60.0
                pct = min(100.0, hi / max_rowid * 100.0)
                print(
                    f"[{pct:5.1f}%] rowid..{hi:,}/{max_rowid:,} | +{len(vecs)} in {dt:.1f}s | "
                    f"rate={rate:.0f} vecs/s | total={uploaded:,} | ETA={eta_min:.1f}m",
                    flush=True,
                )

    print(f"[DONE] Uploaded {uploaded:,} vectors to Pinecone in {(time.time()-t_all)/60:.1f} min!", flush=True)


if __name__ == "__main__":
    main()
