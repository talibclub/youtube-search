"""
Gentle backfill for the ~421 transcribed videos missing from Pinecone (`embedded_videos`).
- Uses Cloudflare Workers AI `@cf/baai/bge-m3` (1024-dim, free 10k neurons/day).
- Upserts directly to Pinecone Serverless WITH `ts` + `txt` metadata (hits fast-path!).
- Marks `embedded_videos` in Turso (1 Row Write per video = ~421 writes total!).
- Never touches Turso `transcript_embeddings` or `transcripts_fts`.
"""
import argparse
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


def turso_exec(sess, url, sql, params=None, timeout=45):
    stmt = {"sql": sql}
    if params:
        args = []
        for p in params:
            if p is None:
                args.append({"type": "null"})
            elif isinstance(p, int):
                args.append({"type": "integer", "value": str(p)})
            else:
                args.append({"type": "text", "value": str(p)})
        stmt["args"] = args
    r = sess.post(url, json={"requests": [{"type": "execute", "stmt": stmt}, {"type": "close"}]}, timeout=timeout)
    r.raise_for_status()
    res = r.json()["results"][0]
    if res.get("type") != "ok":
        raise RuntimeError(str(res.get("error"))[:160])
    return res["response"]["result"]


def group_rows(rows, window_seconds=90.0, max_chars=1800):
    grouped, cur_start, cur_ts, cur_texts, cur_len = [], None, None, [], 0
    for st, ts, txt in rows:
        t = (txt or "").strip()
        if not t:
            continue
        if cur_texts and ((st - cur_start) >= window_seconds or (cur_len + len(t)) > max_chars):
            grouped.append((cur_start, cur_ts, " ".join(cur_texts)))
            cur_start, cur_ts, cur_texts, cur_len = st, ts, [t], len(t)
        else:
            if not cur_texts:
                cur_start, cur_ts = st, ts
            cur_texts.append(t)
            cur_len += len(t) + 1
    if cur_texts:
        grouped.append((cur_start, cur_ts, " ".join(cur_texts)))
    return grouped


def _clean_text(t, max_len=1200):
    s = (t or "").replace("\x00", " ").strip()
    s = "".join(ch for ch in s if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    if len(s) > max_len:
        s = s[:max_len]
    return s or " "


def _cf_post_batch(cf_url, cf_hdr, batch, attempts=4):
    last_err = None
    for attempt in range(attempts):
        try:
            r = requests.post(cf_url, headers=cf_hdr, json={"text": batch}, timeout=35)
            if r.status_code == 429 or r.status_code >= 500:
                last_err = RuntimeError(f"CF HTTP {r.status_code}: {r.text[:160]}")
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            data = (r.json().get("result") or {}).get("data") or []
            if len(data) != len(batch):
                raise RuntimeError(f"CF returned {len(data)}/{len(batch)}")
            return data
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:
                raise
            last_err = e
            if attempt == attempts - 1:
                raise
            time.sleep(2 * (attempt + 1))
        except Exception as e:
            last_err = e
            if attempt == attempts - 1:
                raise
            time.sleep(2 * (attempt + 1))
    raise last_err or RuntimeError("CF embed failed after retries")


def cf_embed_batch(cf_url, cf_hdr, texts, batch_size=8, max_len=1200):
    vecs = []
    for i in range(0, len(texts), batch_size):
        batch = [_clean_text(t, max_len=max_len) for t in texts[i : i + batch_size]]
        try:
            data = _cf_post_batch(cf_url, cf_hdr, batch)
            vecs.extend(data)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 400 and len(batch) > 1:
                # Fallback: retry each item individually with shorter text
                for t in batch:
                    vecs.extend(_cf_post_batch(cf_url, cf_hdr, [_clean_text(t, max_len=800)], attempts=3))
            else:
                raise
    if len(vecs) != len(texts):
        raise RuntimeError(f"Total CF vectors mismatch: {len(vecs)}/{len(texts)}")
    return vecs


def pinecone_upsert(pc_host, pc_key, vectors, chunk_size=50):
    url = f"{pc_host.rstrip('/')}/vectors/upsert"
    hdr = {"Api-Key": pc_key, "Content-Type": "application/json", "X-Pinecone-API-Version": "2025-01"}
    for i in range(0, len(vectors), chunk_size):
        ch = vectors[i : i + chunk_size]
        last_err = None
        for attempt in range(4):
            try:
                r = requests.post(url, headers=hdr, json={"vectors": ch}, timeout=60)
                if r.status_code == 429 or r.status_code >= 500:
                    last_err = RuntimeError(f"Pinecone HTTP {r.status_code}: {r.text[:160]}")
                    time.sleep(2 * (attempt + 1))
                    continue
                r.raise_for_status()
                last_err = None
                break
            except Exception as e:
                last_err = e
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))
        if last_err is not None:
            raise last_err


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only", type=str, default="", help="Comma-separated video_ids to embed/retry")
    parser.add_argument("--batch-size", type=int, default=8)
    args = parser.parse_args()

    turso_url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    sess = requests.Session()
    sess.headers.update({"Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"], "Content-Type": "application/json"})

    pc_host = os.environ["PINECONE_HOST"].strip()
    pc_key = os.environ["PINECONE_API_KEY"].strip()
    cf_acc = os.environ["CLOUDFLARE_ACCOUNT_ID"].strip()
    cf_tok = os.environ["CLOUDFLARE_API_TOKEN"].strip()
    cf_url = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/baai/bge-m3"
    cf_hdr = {"Authorization": f"Bearer {cf_tok}", "Content-Type": "application/json"}

    tx_ids = {r[0]["value"] for r in turso_exec(sess, turso_url, "SELECT video_id FROM transcribed_videos")["rows"]}
    emb_ids = {r[0]["value"] for r in turso_exec(sess, turso_url, "SELECT video_id FROM embedded_videos")["rows"]}
    if args.only.strip():
        todo = [v.strip() for v in args.only.split(",") if v.strip()]
    else:
        todo = sorted(tx_ids - emb_ids)
    if args.limit > 0:
        todo = todo[: args.limit]
    print(f"[PineconeBackfill] Total transcribed={len(tx_ids)} | Already embedded={len(emb_ids)} | Queued={len(todo)}", flush=True)
    if not todo:
        return

    ok = 0
    empty = 0
    failed = 0
    consec_fail = 0
    tot_vecs = 0
    t0 = time.time()

    for idx, vid in enumerate(todo, 1):
        try:
            rs = turso_exec(
                sess,
                turso_url,
                "SELECT start_time, timestamp, text FROM transcripts WHERE video_id = ? ORDER BY start_time ASC",
                [vid],
            )
            rows = [(float(r[0]["value"]), r[1]["value"] or "0:00", r[2]["value"] or "") for r in rs["rows"]]
            windows = group_rows(rows)
            if not windows:
                turso_exec(sess, turso_url, "INSERT OR IGNORE INTO embedded_videos (video_id) VALUES (?)", [vid])
                empty += 1
                continue

            texts = [w[2] for w in windows]
            vecs = cf_embed_batch(cf_url, cf_hdr, texts, batch_size=args.batch_size)

            pc_vecs = []
            for wi, ((st, ts, txt), vec) in enumerate(zip(windows, vecs)):
                pc_vecs.append({
                    "id": f"{vid}_w{wi}_{int(st)}",
                    "values": [round(float(x), 5) for x in vec],
                    "metadata": {"v": vid, "s": round(st, 2), "ts": ts, "txt": txt[:260]},
                })
            if not pc_vecs:
                raise RuntimeError("No vectors built for non-empty video")

            pinecone_upsert(pc_host, pc_key, pc_vecs, chunk_size=50)
            turso_exec(sess, turso_url, "INSERT OR IGNORE INTO embedded_videos (video_id) VALUES (?)", [vid])

            ok += 1
            tot_vecs += len(pc_vecs)
            consec_fail = 0
            if ok <= 5 or ok % 15 == 0 or idx == len(todo):
                print(
                    f"[PineconeBackfill] [{idx}/{len(todo)}] OK {vid} ({len(pc_vecs)} vecs) "
                    f"| total_vecs={tot_vecs:,} | {(time.time()-t0)/60:.1f}m",
                    flush=True,
                )
            time.sleep(0.25)
        except Exception as e:
            failed += 1
            consec_fail += 1
            print(f"[PineconeBackfill] [{idx}/{len(todo)}] ERR {vid}: {str(e)[:120]}", flush=True)
            if consec_fail >= 5:
                print("[PineconeBackfill SAFETY STOP] 5 consecutive errors (Cloudflare daily quota may be exhausted).", flush=True)
                break
            time.sleep(2)

    print(
        f"[PineconeBackfill DONE] OK={ok} | Empty={empty} | Failed={failed} "
        f"| total_vecs={tot_vecs:,} | elapsed={(time.time()-t0)/60:.1f}m",
        flush=True,
    )


if __name__ == "__main__":
    main()
