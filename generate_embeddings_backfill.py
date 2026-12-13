import argparse
import json
import os
import sys
import time
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import libsql_client
from dotenv import load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TimeRemainingColumn
from rich.table import Table

# Force UTF-8 safely for Windows
if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from backend.config import Config
from backend.utils.search_db import ensure_tables, get_db_client
from backend.utils.youtube import generate_embeddings_gemini

import logging

load_dotenv()
console = Console()

CHECKPOINT_PATH = Path("backend/cache/embedding_backfill_checkpoint.json")


def load_checkpoint() -> dict:
    if CHECKPOINT_PATH.exists():
        try:
            return json.loads(CHECKPOINT_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_checkpoint(data: dict) -> None:
    CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKPOINT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_video_ids(client, limit: int) -> list[str]:
    # Fetch all from helper table (very fast) and we will filter in Python
    rs = client.execute("SELECT video_id FROM transcribed_videos")
    return [row[0] for row in rs.rows]


def fetch_transcript_rows(client, video_id: str) -> list[dict]:
    rs = client.execute(
        """
        SELECT start_time, text
        FROM transcripts
        WHERE video_id = ?
        ORDER BY start_time ASC
        """,
        [video_id],
    )
    return [{"start": row[0], "text": row[1]} for row in rs.rows]


def group_rows_into_windows(rows: list[dict], window_seconds: float = 45.0, max_chars: int = 1200) -> list[dict]:
    """Group short subtitle lines into ~45s semantic paragraphs while keeping anchor start_time for DB JOIN."""
    if not rows:
        return []
    grouped = []
    cur_start = rows[0]["start"]
    cur_texts = []
    cur_len = 0
    for r in rows:
        t = (r.get("text") or "").strip()
        if not t:
            continue
        st = r["start"]
        if cur_texts and ((st - cur_start) >= window_seconds or (cur_len + len(t)) > max_chars):
            grouped.append({"start": cur_start, "text": " ".join(cur_texts)})
            cur_start = st
            cur_texts = [t]
            cur_len = len(t)
        else:
            if not cur_texts:
                cur_start = st
            cur_texts.append(t)
            cur_len += len(t) + 1
    if cur_texts:
        grouped.append({"start": cur_start, "text": " ".join(cur_texts)})
    return grouped


# Global title map for fast lookups
_title_map = None

def fetch_video_title(client, video_id: str) -> str:
    global _title_map
    if _title_map is None:
        try:
            from backend.utils.youtube import YouTubeClient
            yt_client = YouTubeClient()
            # This will load from cache instantly if available
            videos = yt_client.fetch_channel_videos("@AssabiqoonPublisher", limit=5000)
            _title_map = {v["id"]: v["title"] for v in videos}
        except Exception:
            _title_map = {}

    title = _title_map.get(video_id)
    if title:
        if len(title) > 25:
            return title[:22] + "..."
        return title
        
    return video_id


def save_embeddings(client, video_id: str, rows: list[dict], embeddings: list[list[float]], batch_size: int) -> None:
    statements = [libsql_client.Statement("DELETE FROM transcript_embeddings WHERE video_id = ?", [video_id])]

    for i in range(0, len(rows), batch_size):
        chunk = rows[i:i + batch_size]
        chunk_embeddings = embeddings[i:i + batch_size]
        placeholders = []
        params = []

        for row, embedding in zip(chunk, chunk_embeddings):
            placeholders.append("(?, ?, vector32(?))")
            params.extend([video_id, row["start"], json.dumps(embedding)])

        if placeholders:
            sql = "INSERT INTO transcript_embeddings (video_id, start_time, embedding) VALUES "
            sql += ", ".join(placeholders)
            statements.append(libsql_client.Statement(sql, params))

    client.batch(statements)


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill free Gemini (1024-dim) embeddings for existing transcripts.")
    parser.add_argument("--limit-videos", type=int, default=45, help="Maximum videos to process in this run.")
    parser.add_argument("--embed-batch-size", type=int, default=25, help="Paragraphs per Gemini batchEmbedContents request.")
    parser.add_argument("--insert-batch-size", type=int, default=50, help="Embeddings per DB insert batch.")
    parser.add_argument("--window-seconds", type=float, default=90.0, help="Seconds per semantic paragraph window.")
    parser.add_argument("--sleep", type=float, default=0.3, help="Seconds to pause between videos.")
    parser.add_argument("--reverse", action="store_true", help="Process videos in reverse order so 2 machines never collide.")
    parser.add_argument("--engine", choices=["gemini", "bge-m3"], default="gemini", help="Embedding engine: gemini (API) or bge-m3 (free unlimited local ONNX CPU).")
    parser.add_argument("--shard", default="", help="Optional shard spec like '1/4' to split work cleanly across parallel cloud runners.")
    args = parser.parse_args()

    use_local_bge = (args.engine == "bge-m3")
    raw_multi = os.environ.get("GEMINI_API_KEYS", "")
    api_keys = [k.strip() for k in raw_multi.split(",") if k.strip()]
    primary_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if primary_key and primary_key not in api_keys:
        api_keys.insert(0, primary_key)

    db_url = os.environ.get("TURSO_DATABASE_URL")
    if not use_local_bge and not api_keys:
        console.print("[bold red]❌ GEMINI_API_KEY / GEMINI_API_KEYS is missing in .env[/bold red]")
        sys.exit(1)
    if not db_url or "turso.io" not in db_url:
        console.print("[bold red]❌ TURSO_DATABASE_URL must point to Turso for vector embeddings.[/bold red]")
        sys.exit(1)

    if use_local_bge:
        from backend.utils.bge_m3_local import embed_texts_bge_m3_local
        api_keys = ["LOCAL_BGE_M3"]
        console.print(Panel("[bold green]🚀 Assabiqoon Semantic Embeddings (Local ONNX BAAI/bge-m3 — 100% FREE & UNLIMITED!)[/bold green]\n"
                            "[dim]Running 1024-dim multilingual Thai+Arabic embeddings locally on CPU (compatible with Cloudflare @cf/baai/bge-m3)...[/dim]",
                            border_style="green"))
    else:
        console.print(Panel(f"[bold cyan]🚀 Assabiqoon Semantic Embeddings (Google Gemini - Free 1024-dim | {len(api_keys)} API key(s))[/bold cyan]\n"
                            "[dim]Grouping transcripts into ~90s semantic paragraphs and generating vector embeddings in parallel...[/dim]",
                            border_style="cyan"))

    client = get_db_client()
    ensure_tables(client)
    checkpoint = load_checkpoint()
    done = set(checkpoint.get("done_video_ids", []))
    try:
        rs_done = client.execute("SELECT DISTINCT video_id FROM transcript_embeddings")
        done.update(row[0] for row in rs_done.rows)
    except Exception:
        pass

    video_ids = [vid for vid in fetch_video_ids(client, args.limit_videos * 2) if vid not in done]
    if args.reverse:
        video_ids = list(reversed(video_ids))
    if args.shard and "/" in args.shard:
        try:
            s_idx, s_tot = [int(x.strip()) for x in args.shard.split("/", 1)]
            if 1 <= s_idx <= s_tot:
                video_ids = [vid for i, vid in enumerate(video_ids) if (i % s_tot) == (s_idx - 1)]
                console.print(f"[cyan]Shard {s_idx}/{s_tot}: assigned {len(video_ids)} unique videos[/cyan]")
        except Exception:
            pass
    video_ids = video_ids[:args.limit_videos]

    if not video_ids:
        console.print("[bold green]✨ All videos have embeddings! Nothing to do.[/bold green]")
        return

    console.print(f"[bold yellow]Found {len(video_ids)} videos to embed![/bold yellow]\n")
    
    success = 0
    failed = 0
    start_time = time.time()

    # Keep warnings visible so rate-limit/quota logs are never hidden
    logging.basicConfig(level=logging.WARNING, format="[%(levelname)s] %(message)s")

    # Pre-warm title map once before parallel workers start
    fetch_video_title(client, video_ids[0])

    work_q: queue.Queue = queue.Queue()
    for idx, vid in enumerate(video_ids, start=1):
        work_q.put((idx, vid))

    db_lock = threading.Lock()
    stats_lock = threading.Lock()
    total_vids = len(video_ids)

    def _worker(worker_idx: int, key: str):
        nonlocal success, failed
        worker_client = get_db_client()
        try:
            while True:
                try:
                    index, video_id = work_q.get_nowait()
                except queue.Empty:
                    return

                t_vid = time.time()
                raw_rows = fetch_transcript_rows(worker_client, video_id)
                rows = group_rows_into_windows(raw_rows, window_seconds=args.window_seconds, max_chars=1800)
                texts = [row["text"] or "" for row in rows]

                if not texts:
                    work_q.task_done()
                    continue

                video_title = fetch_video_title(worker_client, video_id)
                short_title = video_title[:45] + "..." if len(video_title) > 45 else video_title

                try:
                    if use_local_bge:
                        embeddings = embed_texts_bge_m3_local(texts, batch_size=8)
                    else:
                        embeddings = generate_embeddings_gemini(texts, key, task_type="RETRIEVAL_DOCUMENT")
                except RuntimeError as qe:
                    if "GEMINI_DAILY_QUOTA_EXHAUSTED" in str(qe):
                        print(f"[Key #{worker_idx}] Daily quota reached. Re-queuing {video_id} and retiring key.")
                        work_q.put((index, video_id))
                        work_q.task_done()
                        return
                    embeddings = []

                if len(embeddings) == len(rows):
                    try:
                        with db_lock:
                            save_embeddings(worker_client, video_id, rows, embeddings, args.insert_batch_size)
                            done.add(video_id)
                            checkpoint["done_video_ids"] = sorted(done)
                            checkpoint["last_video_id"] = video_id
                            checkpoint["updated_at"] = time.time()
                            save_checkpoint(checkpoint)
                        with stats_lock:
                            success += 1
                        print(f"[K{worker_idx} {index}/{total_vids}] OK ({time.time()-t_vid:.1f}s) {video_id} ({len(rows)} windows) | {short_title}")
                    except Exception as save_err:
                        with stats_lock:
                            failed += 1
                        print(f"[K{worker_idx} {index}/{total_vids}] SAVE_ERR {video_id}: {str(save_err)[:100]}")
                else:
                    with stats_lock:
                        failed += 1
                    print(f"[K{worker_idx} {index}/{total_vids}] FAIL ({time.time()-t_vid:.1f}s) {video_id} (got {len(embeddings)}/{len(rows)}) | {short_title}")

                work_q.task_done()
                time.sleep(args.sleep)
        finally:
            worker_client.close()

    with ThreadPoolExecutor(max_workers=len(api_keys)) as pool:
        futs = [pool.submit(_worker, i + 1, k) for i, k in enumerate(api_keys)]
        for f in futs:
            f.result()

    # Final Summary
    total_time = time.time() - start_time
    minutes = int(total_time // 60)
    seconds = int(total_time % 60)

    summary = Table(title="📊 Embedding Summary", show_header=True, header_style="bold cyan", border_style="cyan")
    summary.add_column("Metric", style="cyan")
    summary.add_column("Value", justify="right", style="bold green")
    summary.add_row("✅ Success", str(success))
    summary.add_row("❌ Failed", str(failed))
    summary.add_row("⏱️ Total Time", f"{minutes}m {seconds}s")
    console.print("\n")
    console.print(summary)
    client.close()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[warning]🛑 Process stopped by user.[/warning]")
