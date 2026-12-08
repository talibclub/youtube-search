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
from backend.utils.llm import generate_completion


BOOK_POLISH_AND_QA_PROMPT = """คุณคือบรรณาธิการหนังสือและผู้ตรวจความถูกต้องด้านอิสลามศึกษามืออาชีพ
หน้าที่ของคุณมี 2 อย่างในคราวเดียว:
1. ตรวจสอบความถูกต้องของข้อความถอดเสียง (CC) จากการบรรยายศาสนาอิสลามภาษาไทย-อาหรับ และแก้ไขคำที่ระบบถอดเสียงเพี้ยน (เช่น ชื่อท่านนบี, ชื่อเศาะฮาบะฮ์, คำศัพท์ฟิกฮ์/อะกีดะฮ์ เช่น อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, เตาฮีด, บิดอะฮ์, มุซัยลิมะฮ์ ฯลฯ) ให้ถูกต้องตามบริบทและหลักวิชาการ
2. เรียบเรียงเป็นต้นฉบับหนังสือภาษาไทยที่สละสลวย เป็นระบบ และพร้อมนำไปจัดเล่มหรือให้ผู้ดูแลตรวจคำขั้นสุดท้าย

แนวทางการเรียบเรียง:
- ตั้งชื่อบท (# ชื่อบท) และแบ่งหัวข้อย่อย (## หัวข้อย่อย) ตามลำดับเนื้อหา
- แปลงภาษาพูดเป็นภาษาเขียนที่สุภาพ อ่านลื่นไหล ตัดคำสร้อย/คำซ้ำ แต่คงความหมายและหลักฐานศาสนาครบถ้วน 100%
- หากมีการยกอายะฮ์อัลกุรอาน หะดีษ หรือคำกล่าวอุลามาอ์ ให้จัดวางให้อ่านเด่นชัด (ใช้ > หรือย่อหน้าแยก)
- ปิดท้ายด้วยหัวข้อ '## สรุปประเด็นสำคัญ' 3-5 ข้อ
- ปิดท้ายสุดด้วยหัวข้อ '## หมายเหตุการตรวจคำ (AI QA)' ระบุสั้นๆ 1-3 บรรทัดว่าต้นฉบับเสียงชัดเจนดี หรือมีจุด/คำไหนที่ CC เดิมเพี้ยนมากและควรให้คนช่วยเช็กซ้ำ (ถ้าชัดดีทั้งหมดให้ระบุว่า "ต้นฉบับชัดเจน ผ่านเกณฑ์พร้อมจัดเล่ม")
ห้ามแต่งเติมหลักการศาสนาที่ไม่มีในเนื้อหาบรรยายเด็ดขาด"""


def process_one_video(vid: str, title: str):
    """Fetch transcript, polish + QA verify with Gemini, and save to Turso book_drafts."""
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
        if len(full_text) > 45000:
            full_text = full_text[:45000]

        draft = generate_completion(
            [
                {"role": "system", "content": BOOK_POLISH_AND_QA_PROMPT},
                {"role": "user", "content": f"ชื่อคลิป: {title}\n\nข้อความถอดเสียงต้นฉบับ:\n{full_text}"},
            ],
            temperature=0.2,
            stream=False,
        )

        if not draft or len(draft.strip()) < 80:
            return (vid, "failed", "empty LLM output", time.time() - t0)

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
    parser.add_argument("--workers", type=int, default=4, help="Number of parallel workers (default: 4)")
    args = parser.parse_args()

    print(f"[auto_polish] Checking channel {args.channel} (workers={args.workers})...")
    yt = YouTubeClient(api_key=Config.YOUTUBE_API_KEY)
    videos = yt.fetch_channel_videos(args.channel, limit=5000)
    title_map = {v["id"]: v.get("title", v["id"]) for v in videos}

    stats = get_db_stats(force_refresh=True)
    transcribed_ids = stats.get("transcribed_ids") or []
    if not transcribed_ids:
        print("[auto_polish] No transcribed videos found in DB.")
        return

    polished_ids = get_polished_draft_ids()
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

    targets = ordered_candidates[: args.limit] if args.limit > 0 else ordered_candidates
    print(f"[auto_polish] Found {len(ordered_candidates)} unpolished videos. Processing {len(targets)} with {args.workers} parallel workers...")

    success = 0
    skipped = 0
    failed = 0
    t_start = time.time()

    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 6))) as pool:
        future_map = {
            pool.submit(process_one_video, vid, title_map.get(vid, vid)): vid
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
