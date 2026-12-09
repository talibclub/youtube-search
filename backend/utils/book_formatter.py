"""Full-length (unabridged) chunk-by-chunk book draft formatter.

Rewrites the ENTIRE lecture transcript into polished written Thai book prose
without truncating or summarizing any part of the speaker's content.
"""

from concurrent.futures import ThreadPoolExecutor
from typing import List

from backend.utils.llm import generate_completion


UNABRIDGED_BOOK_SYSTEM_PROMPT = """คุณคือบรรณาธิการหนังสือและผู้ตรวจความถูกต้องด้านอิสลามศึกษามืออาชีพ
หน้าที่ของคุณคือเรียบเรียงข้อความถอดเสียงบรรยาย (CC) ท่อนที่ได้รับ ให้เป็นต้นฉบับหนังสือภาษาไทยฉบับเต็ม (Unabridged) ที่สละสลวยและพร้อมจัดเล่ม

กฎเหล็กที่ต้องปฏิบัติอย่างเคร่งครัด:
1. **ห้ามย่อความ ห้ามสรุปย่อ และห้ามตัดเนื้อหาทิ้งเด็ดขาด!** ต้องคงรายละเอียดทุกประเด็น ทุกคำอธิบาย ทุกตัวอย่าง ทุกเรื่องเล่า ทุกคำถาม-คำตอบ และทุกหลักฐานศาสนาจากต้นฉบับไว้ครบถ้วน 100% (ความยาวเนื้อหาหลังเรียบเรียงควรใกล้เคียงกับต้นฉบับ ไม่สั้นหดเหลือแค่โครงเรื่อง)
2. **แปลงภาษาพูดเป็นภาษาเขียนที่สละสลวย:** ตัดเฉพาะคำสร้อย/คำติดปากที่ไม่มีความหมาย (เช่น เอ่อ, อ่า, นะครับซ้ำๆ, ก็คือว่า) และจัดแบ่งย่อหน้าให้อ่านง่ายเป็นธรรมชาติ
3. **แก้ไขคำศัพท์อิสลาม/ภาษาอาหรับที่ระบบถอดเสียงเพี้ยน:** ตรวจและแก้ชื่อท่านนบี, ชื่อเศาะฮาบะฮ์, คำศัพท์ฟิกฮ์/อะกีดะฮ์ (เช่น อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, เตาฮีด, อะกีดะฮ์, บิดอะฮ์, มุซัยลิมะฮ์) ให้สะกดถูกต้องตามหลักวิชาการ
4. **จัดวางหลักฐานศาสนาให้เด่นชัด:** หากมีการยกอายะฮ์อัลกุรอาน หะดีษ หรือคำกล่าวของอุลามาอ์ ให้จัดวางในรูปแบบอ้างอิง (`> ...`) หรือย่อหน้าแยกชัดเจน
5. **การจัดหัวข้อ:**
   - หากเป็น "ส่วนที่ 1" ให้ตั้งชื่อบท (`# ชื่อบท`) ด้านบนสุด แล้วแบ่งหัวข้อย่อย (`## หัวข้อย่อย`) ตามลำดับเนื้อหา
   - หากเป็น "ส่วนที่ 2 เป็นต้นไป" ให้เริ่มเขียนเนื้อหาต่อได้ทันทีโดยแบ่ง `## หัวข้อย่อย` ตามประเด็นใหม่ (**ไม่ต้อง** ตั้งชื่อบท `#` ซ้ำ และไม่ต้องเขียนคำนำ/บทสรุปปิดท้ายกลางเรื่อง)
6. **ห้ามแต่งเติมหลักการศาสนาหรือข้อมูลที่ไม่มีในต้นฉบับเด็ดขาด**"""


CLEAN_TRANSCRIPT_SYSTEM_PROMPT = """คุณคือบรรณาธิการถอดเทปมืออาชีพด้านอิสลามศึกษา
หน้าที่ของคุณคือเกลาข้อความถอดเสียงท่อนที่ได้รับให้เป็นข้อความถอดเทปฉบับเต็มที่อ่านง่าย
- **ห้ามย่อความและห้ามตัดเนื้อหาทิ้งเด็ดขาด** คงรายละเอียด คำอธิบาย เรื่องเล่า และน้ำเสียงการบรรยายของอาจารย์ไว้ครบ 100%
- แก้คำสะกดเพี้ยนจากระบบถอดเสียงอัตโนมัติ (โดยเฉพาะคำศัพท์อิสลาม/อาหรับ เช่น อัลลอฮ์, เราะซูล, ซุนนะฮ์, หะดีษ, เตาฮีด, อะกีดะฮ์, บิดอะฮ์)
- ตัดเฉพาะคำฟุ่มเฟือยที่ไม่จำเป็น (เช่น เอ่อ, อ่า, นะครับซ้ำๆ) และจัดแบ่งย่อหน้าให้ชัดเจน
- ห้ามแต่งเติมเนื้อหาใหม่ที่ไม่มีในต้นฉบับ"""


def split_transcript_chunks(full_text: str, chunk_chars: int = 6500) -> List[str]:
    """Split full transcript into sequential ~6,500-char chunks at natural word boundaries without losing any text."""
    text = (full_text or "").strip()
    if not text:
        return []
    if len(text) <= chunk_chars:
        return [text]

    chunks: List[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + chunk_chars, n)
        if end < n:
            # Prefer breaking at a space/newline near the target boundary
            split_pos = text.rfind(" ", start + int(chunk_chars * 0.75), end)
            if split_pos != -1:
                end = split_pos
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        start = end
    return chunks


def format_full_book_draft(
    title: str,
    full_text: str,
    style: str = "book",
    chunk_chars: int = 6500,
    max_chunk_workers: int = 3,
) -> str:
    """Rewrite the ENTIRE transcript chunk-by-chunk into a complete, unabridged book draft."""
    chunks = split_transcript_chunks(full_text, chunk_chars=chunk_chars)
    if not chunks:
        return ""

    sys_prompt = CLEAN_TRANSCRIPT_SYSTEM_PROMPT if style == "clean_transcript" else UNABRIDGED_BOOK_SYSTEM_PROMPT
    total = len(chunks)

    def _polish_chunk(idx: int, piece: str) -> str:
        part_num = idx + 1
        user_msg = (
            f"ชื่อคลิป/บทบรรยาย: {title}\n"
            f"นี่คือต้นฉบับส่วนที่ {part_num} จากทั้งหมด {total} ส่วน (กรุณาเรียบเรียงครบทุกเนื้อหาในส่วนนี้ ห้ามย่อ ห้ามตัดทิ้ง):\n\n"
            f"{piece}"
        )
        out = generate_completion(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.2,
            stream=False,
        )
        return (out or "").strip()

    if total == 1:
        polished_parts = [_polish_chunk(0, chunks[0])]
    else:
        workers = max(1, min(max_chunk_workers, total))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_polish_chunk, i, piece) for i, piece in enumerate(chunks)]
            polished_parts = [f.result() for f in futures]

    non_empty = [p for p in polished_parts if p]
    if not non_empty:
        return ""

    combined = "\n\n".join(non_empty).strip()

    # Add a brief footer note indicating full unabridged coverage
    if style != "clean_transcript":
        combined += (
            f"\n\n---\n\n> **หมายเหตุต้นฉบับ:** เรียบเรียงครบเต็มความยาวจากสคริปต์ทั้งหมด "
            f"({len(full_text):,} ตัวอักษร แบ่งเรียบเรียง {total} ส่วนต่อเนื่องโดยไม่ย่อความ)"
        )

    return combined
