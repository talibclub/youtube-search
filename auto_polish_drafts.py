import os
import sys
import json
import time
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

load_dotenv()
sys.path.append(os.path.dirname(__file__))

from backend.config import Config
from backend.utils.youtube import YouTubeClient
from backend.utils.search_db import (
    get_db_stats,
    get_polished_draft_ids,
    fetch_full_transcript,
    save_book_draft,
)
from backend.utils.book_formatter import format_full_book_draft


LOCAL_DRAFTS_DIR = os.path.join("backend", "cache", "local_book_drafts")


def process_one_video(vid: str, title: str, local_only: bool = False):
    """Fetch transcript, polish + QA verify with Gemini, and save to local cache or Turso book_drafts."""
    t0 = time.time()
    try:
        transcript = fetch_full_transcript(vid)
        if not transcript:
            return (vid, "skipped", "empty transcript", 0.0)

        full_text = " ".join(
            [(line.get("text") or "").strip() for line in transcript if (line.get("text") or "").strip()]
        )
        if len(full_text) < 100:
            return (vid, "skipped", f"too short ({len(full_text)} chars)", time.time() - t0)

        # Rewrite the ENTIRE transcript chunk-by-chunk (no truncation, no summarizing)
        draft = format_full_book_draft(
            title=title,
            full_text=full_text,
            style="book",
            chunk_chars=9500,
            max_chunk_workers=4,
        )

        if not draft or len(draft.strip()) < 80:
            return (vid, "failed", "empty LLM output", time.time() - t0)

        if local_only:
            os.makedirs(LOCAL_DRAFTS_DIR, exist_ok=True)
            with open(os.path.join(LOCAL_DRAFTS_DIR, f"{vid}.json"), "w", encoding="utf-8") as lf:
                json.dump(
                    {"video_id": vid, "title": title, "style": "book", "status": "draft", "draft_text": draft.strip()},
                    lf,
                    ensure_ascii=False,
                )
            return (vid, "ok", f"{len(draft)} chars [Local-only]", time.time() - t0)

        # Mark as 'draft' (AI polished & QA-checked, ready for optional human spot-check)
        saved = save_book_draft(vid, title, draft.strip(), style="book", status="draft")
        if saved:
            return (vid, "ok", f"{len(draft)} chars", time.time() - t0)
        return (vid, "failed", "DB save failed", time.time() - t0)
    except Exception as e:
        return (vid, "failed", str(e)[:120], time.time() - t0)


def main():
    parser = argparse.ArgumentParser(description="Parallel auto-polish & QA-verify transcripts into book drafts.")
    parser.add_argument("--channel", default="@AssabiqoonPublisher")
    parser.add_argument("--limit", type=int, default=40, help="Max videos to polish per run (0 = unlimited)")
    parser.add_argument("--workers", type=int, default=2, help="Number of parallel video workers (default: 2)")
    parser.add_argument("--reverse", action="store_true", help="Polish oldest videos first so 2 machines never collide")
    parser.add_argument("--only-bar5-done", action="store_true", help="Only polish videos already marked 'done' in retranscribe_audit (Bar 5 pipeline)")
    parser.add_argument("--local-only", action="store_true", help="Save v2 book drafts locally in backend/cache/local_book_drafts/ (0 Turso writes)")
    parser.add_argument("--v2-fresh", action="store_true", help="Re-polish ALL videos from scratch (ignoring pre-2026-12-26 Whisper drafts)")
    args = parser.parse_args()

    print(f"[auto_polish] Checking channel {args.channel} (workers={args.workers})...")
    yt = YouTubeClient(api_key=Config.YOUTUBE_API_KEY)
    videos = yt.fetch_channel_videos(args.channel, limit=5000)
    title_map = {v["id"]: v.get("title", v["id"]) for v in videos}

    stats = get_db_stats(force_refresh=True)
    if args.only_bar5_done:
        bar5_ids = stats.get("retranscribe_done_ids") or []
        repaired_set = set(stats.get("repaired_ids") or [])
        transcribed_ids = [vid for vid in bar5_ids if vid in repaired_set]
        if not transcribed_ids:
            print("[auto_polish] No Bar-5 + AI-repaired videos ready yet. Waiting for Whisper Bar 5 -> Full-Pass Repair.")
            return
    else:
        transcribed_ids = stats.get("transcribed_ids") or []
        if not transcribed_ids:
            print("[auto_polish] No transcribed videos found in DB.")
            return

    if args.v2_fresh:
        polished_ids = set(stats.get("book_draft_ids") or [])
    else:
        polished_ids = get_polished_draft_ids()
    if args.local_only and os.path.isdir(LOCAL_DRAFTS_DIR):
        polished_ids |= {os.path.splitext(fn)[0] for fn in os.listdir(LOCAL_DRAFTS_DIR) if fn.endswith(".json")}
    transcribed_set = set(transcribed_ids)

    # Prioritize newest channel videos first
    ordered_candidates = [v["id"] for v in videos if v["id"] in transcribed_set and v["id"] not in polished_ids]
    seen = set(ordered_candidates)
    for vid in transcribed_ids:
        if vid not in polished_ids and vid not in seen:
            ordered_candidates.append(vid)

    if not ordered_candidates:
        print("[auto_polish] All transcribed videos already have polished & QA-checked drafts!")
        return

    if args.reverse:
        ordered_candidates = list(reversed(ordered_candidates))

    targets = ordered_candidates[: args.limit] if args.limit > 0 else ordered_candidates
    print(f"[auto_polish] Found {len(ordered_candidates)} unpolished videos. Processing {len(targets)} with {args.workers} parallel workers...")

    success = 0
    skipped = 0
    failed = 0
    t_start = time.time()

    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 6))) as pool:
        future_map = {
            pool.submit(process_one_video, vid, title_map.get(vid, vid), args.local_only): vid
            for vid in targets
        }
        completed = 0
        for fut in as_completed(future_map):
            completed += 1
            vid, status, detail, elapsed = fut.result()
            title = title_map.get(vid, vid)[:60]
            if status == "ok":
                success += 1
                print(f"[{completed}/{len(targets)}] OK ({elapsed:.1f}s) {title} -> {detail}")
            elif status == "skipped":
                skipped += 1
                print(f"[{completed}/{len(targets)}] SKIP {title} -> {detail}")
            else:
                failed += 1
                print(f"[{completed}/{len(targets)}] FAIL {title} -> {detail}")

    print(f"[auto_polish] Finished in {time.time()-t_start:.1f}s | OK={success}, Skipped={skipped}, Failed={failed}")


if __name__ == "__main__":
    main()
