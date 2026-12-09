import argparse
import json
import os
import sys
import time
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
    parser.add_argument("--limit-videos", type=int, default=100, help="Maximum videos to process in this run.")
    parser.add_argument("--embed-batch-size", type=int, default=25, help="Paragraphs per Gemini batchEmbedContents request.")
    parser.add_argument("--insert-batch-size", type=int, default=50, help="Embeddings per DB insert batch.")
    parser.add_argument("--window-seconds", type=float, default=45.0, help="Seconds per semantic paragraph window.")
    parser.add_argument("--sleep", type=float, default=0.7, help="Seconds to pause between Gemini calls.")
    args = parser.parse_args()

    api_key = os.environ.get("GEMINI_API_KEY")
    db_url = os.environ.get("TURSO_DATABASE_URL")
    if not api_key:
        console.print("[bold red]❌ GEMINI_API_KEY is missing in .env[/bold red]")
        sys.exit(1)
    if not db_url or "turso.io" not in db_url:
        console.print("[bold red]❌ TURSO_DATABASE_URL must point to Turso for vector embeddings.[/bold red]")
        sys.exit(1)

    console.print(Panel("[bold cyan]🚀 Assabiqoon Semantic Embeddings (Google Gemini - Free 1024-dim)[/bold cyan]\n"
                        "[dim]Grouping transcripts into ~45s semantic paragraphs and generating vector embeddings...[/dim]",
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
    video_ids = video_ids[:args.limit_videos]

    if not video_ids:
        console.print("[bold green]✨ All videos have embeddings! Nothing to do.[/bold green]")
        return

    console.print(f"[bold yellow]Found {len(video_ids)} videos to embed![/bold yellow]\n")
    
    success = 0
    failed = 0
    start_time = time.time()

    # Suppress ALL loggers during progress to prevent stderr corruption
    logging.disable(logging.CRITICAL)

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TimeRemainingColumn(),
        console=console,
        transient=False,
        redirect_stdout=False,
        redirect_stderr=False,
    ) as progress:
        
        overall_task = progress.add_task("[bold cyan]Overall Progress", total=len(video_ids))
        status_task = progress.add_task("[yellow]Initializing...[/yellow]", total=None)
        
        for index, video_id in enumerate(video_ids, start=1):
            raw_rows = fetch_transcript_rows(client, video_id)
            rows = group_rows_into_windows(raw_rows, window_seconds=args.window_seconds)
            texts = [row["text"] or "" for row in rows]
            embeddings = []
            
            if not texts:
                progress.update(overall_task, advance=1)
                continue

            video_title = fetch_video_title(client, video_id)
            short_title = video_title[:40] + "..." if len(video_title) > 40 else video_title
            progress.update(status_task, description=f"[yellow]🎬 {index}/{len(video_ids)}: {short_title} ({len(texts)} windows)[/yellow]")

            is_success = True
            for start in range(0, len(texts), args.embed_batch_size):
                batch_texts = texts[start:start + args.embed_batch_size]
                batch_embeddings = generate_embeddings_gemini(batch_texts, api_key, task_type="RETRIEVAL_DOCUMENT")
                
                if not batch_embeddings:
                    progress.update(status_task, description=f"[red]❌ {video_id} Failed (Got {len(embeddings)}/{len(texts)})[/red]")
                    is_success = False
                    break
                    
                embeddings.extend(batch_embeddings)
                done_pct = len(embeddings) * 100 // len(texts)
                progress.update(status_task, description=f"[cyan]Embedding {short_title}... {done_pct}%[/cyan]")
                time.sleep(args.sleep)

            if len(embeddings) == len(rows):
                progress.update(status_task, description=f"[green]💾 Saving {video_id}...[/green]")
                try:
                    save_embeddings(client, video_id, rows, embeddings, args.insert_batch_size)
                    done.add(video_id)
                    checkpoint["done_video_ids"] = sorted(done)
                    checkpoint["last_video_id"] = video_id
                    checkpoint["updated_at"] = time.time()
                    save_checkpoint(checkpoint)
                    success += 1
                    progress.update(status_task, description=f"[bold green]✅ {video_id} Complete![/bold green]")
                except Exception as save_err:
                    failed += 1
                    progress.update(status_task, description=f"[bold red]❌ {video_id} Save Err: {str(save_err)[:40]}[/bold red]")
            else:
                failed += 1
                progress.update(status_task, description=f"[bold red]❌ {video_id} Failed (Got {len(embeddings)}/{len(rows)})[/bold red]")

            progress.update(overall_task, advance=1)
            time.sleep(1)

    # Re-enable loggers after progress is done
    logging.disable(logging.NOTSET)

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
