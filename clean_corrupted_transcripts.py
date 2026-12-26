"""
Ultra-fast, multi-key parallel transcript QA & repair on Turso Cloud (`vmafia`):
1. Optional `--sync-clean-and-dict`:
   - Uses local `backend/cache/turso_full_backup.db` (if present) to instantly identify all
     0-issue clean videos (591 videos -> marks `repaired_videos` in seconds without HTTP scanning!).
   - Deterministically fixes 100%-unambiguous transliteration typos (e.g. อัลเลาะห์->อัลลอฮ์,
     ชีริก->ชิริก, มุสลีม->มุสลิม, เตาฮีต->เตาฮีด, อิสสลาม->อิสลาม) on live Turso `transcripts`
     via per-rowid UPDATE (zero 1.67M FTS scans!), immediately completing spelling-only videos!
2. Parallel AI repair (`--workers 4..8`) for ONLY complex garbled lines (Thai+Arabic mixed,
   triple chars กกก, stray Latin, garbled duas) across:
   - GEMINI_API_KEYS=key1,key2,... (thread-safe round-robin)
   - GROQ_API_KEYS=gsk_1,gsk_2,... (uses working `qwen/qwen3.8-27b` + `openai/gpt-oss-120b` fallback)
   - DEEPSEEK_API_KEY (optional)

Usage:
  python -u clean_corrupted_transcripts.py --sync-clean-and-dict
  python -u clean_corrupted_transcripts.py --limit 500 --workers 4
  python -u clean_corrupted_transcripts.py --limit 500 --workers 6 --reverse
"""
import os
import re
import sys
import json
import time
import sqlite3
import argparse
import threading
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

from google import genai

# Complex Whisper/CC corruption requiring contextual AI repair
AI_CORRUPTION_RE = re.compile(
    r"([\u0E00-\u0E7F][\u0600-\u06FF]|[\u0600-\u06FF][\u0E00-\u0E7F]|"
    r"[\uAC00-\uD7AF\u4E00-\u9FFF\u0400-\u04FF]|"
    r"([ก-ฮ])\2{2,}|"
    r"[\u0E31\u0E34-\u0E3A]{2,}|[\u0E48-\u0E4B]{2,}|[ฤฦ][\u0E31\u0E34-\u0E3A]|"
    r"[\u0E00-\u0E7F][A-Za-z]+|[A-Za-z]+[\u0E00-\u0E7F]|"
    r"อัลลอฮีด|รับบิชรฮี|ซอดฤี|ยักษ์\s*กอหู|เกาหู\s*ลี|อัลลอฮุม\s*อาภิน|"
    r"วันลุน|อุกวะดัง|มิลลิซาณี|ยะยักษิริ|วะยักษิริ|ซุลลัลลอ|"
    r"อิมโฉน|กุรอาร์น|อัลลอฮอค์|อัสสามาราลีกุม|บิสมิลฮิ|อัลลักุรอัส)"
)

# 100%-unambiguous Islamic spelling fixes safe for deterministic dictionary pass
EXACT_DICT_RULES = [
    (re.compile(r"อัลเลาะห์"), "อัลลอฮ์"),
    (re.compile(r"ชีริก"), "ชิริก"),
    (re.compile(r"มุสลีม"), "มุสลิม"),
    (re.compile(r"อิสสลาม"), "อิสลาม"),
    (re.compile(r"เตาฮีต"), "เตาฮีด"),
    (re.compile(r"บิดอะ(?=\s|$)"), "บิดอะฮ์"),
]


def apply_exact_dict(text: str) -> str:
    if not text:
        return text
    out = text
    for rx, rep in EXACT_DICT_RULES:
        out = rx.sub(rep, out)
    return out


def needs_any_fix(text: str) -> bool:
    if not text:
        return False
    if AI_CORRUPTION_RE.search(text):
        return True
    return apply_exact_dict(text) != text


def normalize_thai(text: str) -> str:
    if not text:
        return ""
    t = re.sub(r"[\u0E31\u0E34-\u0E3A\u0E47-\u0E4E]", "", text)
    return re.sub(r"\s+", " ", t).strip().lower()


def load_key_pool(plural_var: str, single_var: str):
    keys = []
    raw_multi = (os.environ.get(plural_var) or "").strip()
    if raw_multi:
        keys.extend([k.strip() for k in raw_multi.split(",") if k.strip()])
    single = (os.environ.get(single_var) or "").strip()
    if single and single not in keys:
        keys.append(single)
    return keys


class TursoHTTP:
    def __init__(self):
        self.url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
        self.hdrs = {
            "Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"],
            "Content-Type": "application/json",
        }
        self._local = threading.local()

    def _sess(self):
        if not hasattr(self._local, "sess"):
            s = requests.Session()
            s.headers.update(self.hdrs)
            self._local.sess = s
        return self._local.sess

    def exec(self, stmts, timeout=60):
        reqs = []
        for s in stmts:
            if isinstance(s, tuple):
                sql, args = s
                reqs.append({
                    "type": "execute",
                    "stmt": {
                        "sql": sql,
                        "args": [
                            {"type": "integer", "value": str(a)} if isinstance(a, int) else {"type": "text", "value": str(a)}
                            for a in args
                        ],
                    },
                })
            else:
                reqs.append({"type": "execute", "stmt": {"sql": s}})
        reqs.append({"type": "close"})
        for attempt in range(5):
            try:
                r = self._sess().post(self.url, json={"requests": reqs}, timeout=timeout)
                r.raise_for_status()
                results = r.json()["results"]
                err = next((x for x in results if x.get("type") == "error"), None)
                if err and "SQLITE_BUSY" in str(err):
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return results
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(2 * (attempt + 1))


def extract_json_obj(raw: str) -> dict:
    if not raw:
        return {}
    s = raw.strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        m = re.search(r"\{[\s\S]*\}", s)
        if m:
            try:
                obj = json.loads(m.group(0))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                pass
    return {}


class MultiKeyProofreader:
    def __init__(self):
        self.gemini_keys = load_key_pool("GEMINI_API_KEYS", "GEMINI_API_KEY")
        self.groq_keys = load_key_pool("GROQ_API_KEYS", "GROQ_API_KEY")
        self.deepseek_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        self.gemini_clients = [genai.Client(api_key=k, http_options={"timeout": 60000}) for k in self.gemini_keys]
        self._lock = threading.Lock()
        self.g_idx = 0
        self.q_idx = 0
        self._local = threading.local()
        print(f"[Proofreader] Key pools: Gemini={len(self.gemini_keys)} | Groq={len(self.groq_keys)} | DeepSeek={'yes' if self.deepseek_key else 'no'}")

    def _next_gemini(self):
        with self._lock:
            c = self.gemini_clients[self.g_idx % len(self.gemini_clients)]
            self.g_idx += 1
            return c

    def _next_groq(self):
        with self._lock:
            k = self.groq_keys[self.q_idx % len(self.groq_keys)]
            self.q_idx += 1
            return k

    def _http(self):
        if not hasattr(self._local, "sess"):
            self._local.sess = requests.Session()
        return self._local.sess

    def proofread_lines(self, lines_map: dict) -> dict:
        numbered = "\n".join(f"{k}: {v}" for k, v in lines_map.items())
        prompt = (
            "คุณคือผู้เชี่ยวชาญตรวจแก้สคริปต์บรรยายศาสนาอิสลามภาษาไทย (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ)\n"
            "จงแก้คำที่ถอดเสียงเพี้ยนจาก Whisper ให้ถูกต้องตามคำบรรยายจริงทุกบรรทัด โดยคงลำดับและความหมายเดิมครบถ้วน:\n"
            "1) แก้คำไทยที่สะกดเพี้ยนตามเสียงทุกคำให้เป็นภาษาไทยที่ถูกต้องตามบริบท (เช่น ซีสี่->ซีรีส์, สัทธา/สัตธา->ศรัทธา, เล่นลับ->เร้นลับ, โลกอาเคราะห์->โลกอาคิเราะฮ์, ควังโง่เข่า->ความโง่เขลา, เป็อ->เป็น, ระบู่->ระบุ, เชื่อเห็น->ชี้ให้เห็น, อันดุแรง->อันรุนแรง, กลัวกับไปแล้ว->กล่าวกันไปแล้ว, คลิกดี->คิดดี, สงอภัย->ทรงอภัย, บรรณวิชาการ->นักวิชาการ)\n"
            "2) แก้ดุอาอ์และศัพท์อาหรับทับศัพท์ให้ตรงมาตรฐาน (เช่น อัลเลาะห์->อัลลอฮ์, สุภานะหูวะตาลา->ซุบฮานะฮูวะตะอาลา, ราภิมะฮูลล้า->เราะฮิมะฮุลลอฮ์, เตาฮีต->เตาฮีด, ชีริก->ชิริก, อิมโฉน->อีหม่าน, กุรอาร์น/อัลกุราฮ์->อัลกุรอาน, อสุนนะฮะ->อัสซุนนะฮ์, อิบนุกัย มัญเจาซียะ->อิบนุลก็อยยิม อัลเญาซียะฮ์, "
            "'รับบิชรฮี ซอดฤี วะยักษิริ อัมฤี วันลุน อุกวะดังต่ำ มิลลิซาณี ยักษ์ กอหู เกาหู ลี อัลลอฮุม อาภิน' -> 'เราะบบิชเราะฮ์ลี ศ็อดรี วะยัสซิรลี อัมรี วะฮ์ลุล อุกดะตัม มิลลิซานี ยัฟเกาะฮู เกาลี อัลลอฮุมมะ อามีน', "
            "บิสมิลลาฮิรรรภ์ ม่านิรธรรม->บิสมิลลาฮิรเราะห์มานิรเราะฮีม, อัสซามาริกุมว่ารحمตุลล๊อฮิ วอบริโรคาทุ->อัสสะลามุอะลัยกุม วะเราะห์มะตุลลอฮิ วะบะเราะกาตุฮ์)\n"
            "3) ลบอักษรอาหรับ/เกาหลี/จีน/อังกฤษที่หลุดปนผิดที่กลางคำไทย (เช่น อิسลาม->อิสลาม, 나가id, ไental) แต่หากบรรทัดนั้นเป็นภาษาอาหรับหรืออังกฤษล้วนที่ถูกต้องอยู่แล้วให้คงเดิม\n"
            "4) ห้ามลบหรือย่อประโยคบรรยายภาษาไทยที่ยังพออ่านจับใจความได้เด็ดขาด! ให้ใช้ '[ช่วงอ่านดุอาอ์/เสียงไม่ชัด]' เฉพาะท่อนที่เป็น Whisper วนพยางค์หลอนซ้ำๆ ไม่มีคำไทยที่มีความหมายเลย (เช่น 'โทษ โต โถ โจ โภ โน่ โล โห...') เท่านั้น\n"
            "5) ห้ามย่อความ ห้ามตัดประโยค และตอบกลับเป็น JSON object รูปแบบ {\"0\": \"ข้อความที่แก้แล้ว\", ...} ครบทุกหมายเลขเท่านั้น:\n\n"
            + numbered
        )

        # 1. Try Gemini pool (rotate across all active Flash + Flash-Lite models to maximize free RPD per key!)
        for _ in range(len(self.gemini_clients)):
            client = self._next_gemini()
            for gm in ("gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-flash-latest", "gemini-2.5-flash"):
                try:
                    resp = client.models.generate_content(
                        model=gm,
                        contents=prompt,
                        config={"response_mime_type": "application/json", "temperature": 0.1},
                    )
                    parsed = extract_json_obj(resp.text)
                    if parsed:
                        return parsed
                except Exception as e:
                    msg = str(e)
                    if any(x in msg for x in ("429", "404", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")):
                        continue
                    print(f"  [Gemini {gm}] {msg[:80]}")

        # 2. Try Groq pool (active free high-speed fallback models)
        for _ in range(len(self.groq_keys)):
            gkey = self._next_groq()
            for qm, use_rf in (("qwen/qwen3.8-27b", True), ("openai/gpt-oss-120b", False), ("openai/gpt-oss-20b", False)):
                try:
                    payload = {
                        "model": qm,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                    }
                    if use_rf:
                        payload["response_format"] = {"type": "json_object"}
                    resp = self._http().post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {gkey}", "Content-Type": "application/json"},
                        json=payload,
                        timeout=60,
                    )
                    if resp.status_code == 200:
                        parsed = extract_json_obj(resp.json()["choices"][0]["message"]["content"])
                        if parsed:
                            return parsed
                    elif resp.status_code not in (404, 429):
                        print(f"  [Groq {qm} HTTP {resp.status_code}] {resp.text[:90]}")
                except Exception as ge:
                    print(f"  [Groq {qm} err] {str(ge)[:80]}")

        # 3. Optional DeepSeek fallback
        if self.deepseek_key:
            try:
                resp = self._http().post(
                    "https://api.deepseek.com/chat/completions",
                    headers={"Authorization": f"Bearer {self.deepseek_key}", "Content-Type": "application/json"},
                    json={
                        "model": "deepseek-chat",
                        "messages": [{"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1,
                    },
                    timeout=60,
                )
                if resp.status_code == 200:
                    parsed = extract_json_obj(resp.json()["choices"][0]["message"]["content"])
                    if parsed:
                        return parsed
            except Exception as de:
                print(f"  [DeepSeek err] {str(de)[:80]}")

        return {}


def sync_clean_and_dict(db: TursoHTTP):
    """Instantly mark 0-issue clean videos + fix exact spelling typos on Turso using local backup index."""
    backup_path = os.path.join("backend", "cache", "turso_full_backup.db")
    if not os.path.exists(backup_path):
        print("No local backup DB found at", backup_path)
        return

    t0 = time.time()
    done_rep = {r[0]["value"] for r in db.exec(["SELECT video_id FROM repaired_videos"])[0]["response"]["result"]["rows"]}
    lconn = sqlite3.connect(backup_path)
    lc = lconn.cursor()
    all_local_vids = {r[0] for r in lc.execute("SELECT video_id FROM transcribed_videos").fetchall()}

    complex_vids = set()
    dict_only_vids = set()
    for vid, text in lc.execute("SELECT video_id, text FROM transcripts"):
        if not text:
            continue
        if AI_CORRUPTION_RE.search(text):
            complex_vids.add(vid)
        elif apply_exact_dict(text) != text:
            dict_only_vids.add(vid)

    dict_only_vids -= complex_vids
    clean_vids = sorted((all_local_vids - complex_vids - dict_only_vids) - done_rep)
    print(f"[FastSync] Clean (0 issues): {len(clean_vids)} | Dict-only spelling: {len(dict_only_vids)} | Complex AI: {len(complex_vids)}")

    # 1. Batch-mark all clean videos in repaired_videos
    for i in range(0, len(clean_vids), 200):
        chunk = clean_vids[i : i + 200]
        ph = ",".join(["(?, 0)"] * len(chunk))
        db.exec([(f"INSERT OR IGNORE INTO repaired_videos (video_id, lines_fixed) VALUES {ph}", chunk)])
    print(f"[FastSync] Marked {len(clean_vids)} clean videos in {time.time()-t0:.1f}s!")

    # 2. Apply deterministic spelling dictionary directly to live Turso for dict-only + complex videos
    target_dict_vids = sorted((dict_only_vids | complex_vids) - done_rep)
    total_dict_lines = 0
    done_dict_only = 0
    for idx, vid in enumerate(target_dict_vids, 1):
        rs = db.exec([("SELECT rowid, text FROM transcripts WHERE video_id = ?", [vid])])[0]["response"]["result"]["rows"]
        updates = []
        still_needs_ai = False
        for r in rs:
            rid = int(r[0]["value"])
            old_txt = r[1]["value"] or ""
            new_txt = apply_exact_dict(old_txt)
            if new_txt != old_txt:
                updates.append(("UPDATE transcripts SET text = ?, norm_text = ? WHERE rowid = ?", [new_txt, normalize_thai(new_txt), rid]))
            if AI_CORRUPTION_RE.search(new_txt):
                still_needs_ai = True
        for u in range(0, len(updates), 50):
            db.exec(updates[u : u + 50])
        total_dict_lines += len(updates)
        if not still_needs_ai:
            db.exec([("INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed) VALUES (?, ?)", [vid, len(updates)])])
            done_dict_only += 1
        if idx % 100 == 0 or idx == len(target_dict_vids):
            print(f"  [DictPass] {idx}/{len(target_dict_vids)} scanned | {total_dict_lines:,} exact spelling lines fixed | {done_dict_only} dict-only videos completed ({time.time()-t0:.1f}s)")
    lconn.close()
    print(f"[FastSync COMPLETE] Clean={len(clean_vids)} + DictOnly={done_dict_only} ({len(clean_vids)+done_dict_only} videos completed immediately!)")


LOCAL_REPAIR_DIR = os.path.join("backend", "cache", "local_repaired")


def process_one_video(vid: str, db: TursoHTTP, proofreader: MultiKeyProofreader, full_mode: bool, dry_run: bool, local_only: bool = False):
    rs = db.exec([("SELECT rowid, text FROM transcripts WHERE video_id = ? ORDER BY start_time ASC", [vid])])[0]["response"]["result"]["rows"]
    segs = [(int(r[0]["value"]), r[1]["value"] or "") for r in rs]
    if not segs:
        return (vid, 0, len(segs), "empty")

    # Apply exact dictionary fixes cleanly first
    dict_updates = []
    local_changes = []  # (rowid, new_txt, norm_txt)
    working_segs = []
    for rid, txt in segs:
        d_txt = apply_exact_dict(txt)
        if d_txt != txt:
            n_txt = normalize_thai(d_txt)
            dict_updates.append(("UPDATE transcripts SET text = ?, norm_text = ? WHERE rowid = ?", [d_txt, n_txt, rid]))
            local_changes.append((rid, d_txt, n_txt))
        working_segs.append((rid, d_txt))

    bad_idx = list(range(len(working_segs))) if full_mode else [i for i, (_, txt) in enumerate(working_segs) if AI_CORRUPTION_RE.search(txt)]
    if not bad_idx:
        if not dry_run:
            if local_only:
                os.makedirs(LOCAL_REPAIR_DIR, exist_ok=True)
                with open(os.path.join(LOCAL_REPAIR_DIR, f"{vid}.json"), "w", encoding="utf-8") as lf:
                    json.dump({"video_id": vid, "lines_fixed": len(local_changes), "updates": local_changes}, lf, ensure_ascii=False)
            else:
                for u in range(0, len(dict_updates), 50):
                    db.exec(dict_updates[u : u + 50])
                db.exec([("INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed) VALUES (?, ?)", [vid, len(dict_updates)])])
        return (vid, len(dict_updates), len(segs), "clean_or_dict")

    if dry_run:
        return (vid, len(bad_idx), len(segs), "dry_run")

    target_idx = bad_idx if full_mode else sorted({j for i in bad_idx for j in range(max(0, i - 1), min(len(working_segs), i + 2))})

    # Dynamic character-budget chunking (max 25 lines OR 5,000 chars) so both short 5s lines
    # and long 30s Batched-Whisper lines always fit safely inside 8K JSON output limits!
    chunks = []
    cur_chunk = []
    cur_chars = 0
    for orig in target_idx:
        line_len = len(working_segs[orig][1])
        if cur_chunk and (len(cur_chunk) >= 25 or cur_chars + line_len > 5000):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_chars = 0
        cur_chunk.append(orig)
        cur_chars += line_len
    if cur_chunk:
        chunks.append(cur_chunk)

    # Save deterministic dictionary fixes immediately (unless local_only)
    if dict_updates and not local_only:
        for u in range(0, len(dict_updates), 50):
            db.exec(dict_updates[u : u + 50])

    total_ai_fixed = 0
    chunks_ok = 0
    chunks_failed = 0
    for chunk_idx in chunks:
        lines_map = {str(pos): working_segs[orig][1] for pos, orig in enumerate(chunk_idx)}
        fixed_map = proofreader.proofread_lines(lines_map)
        if not fixed_map:
            chunks_failed += 1
            continue
        chunks_ok += 1
        chunk_updates = []
        for pos, orig in enumerate(chunk_idx):
            new_txt = (fixed_map.get(str(pos)) or "").strip()
            old_rowid, old_txt = working_segs[orig]
            # Safety guard: prevent lazy LLM truncation of valid Thai lines (unless replacing Whisper loop/garble)
            if new_txt and len(old_txt) > 80 and len(new_txt) < len(old_txt) * 0.35 and "[ช่วงอ่านดุอาอ์/เสียงไม่ชัด]" not in new_txt:
                continue
            if new_txt and new_txt != old_txt:
                n_txt = normalize_thai(new_txt)
                chunk_updates.append((
                    "UPDATE transcripts SET text = ?, norm_text = ? WHERE rowid = ?",
                    [new_txt, n_txt, old_rowid],
                ))
                local_changes.append((old_rowid, new_txt, n_txt))
        if chunk_updates:
            if not local_only:
                for u in range(0, len(chunk_updates), 50):
                    db.exec(chunk_updates[u : u + 50])
            total_ai_fixed += len(chunk_updates)

    total_fixed = len(dict_updates) + total_ai_fixed
    if chunks_ok > 0 and chunks_failed == 0:
        if local_only:
            os.makedirs(LOCAL_REPAIR_DIR, exist_ok=True)
            with open(os.path.join(LOCAL_REPAIR_DIR, f"{vid}.json"), "w", encoding="utf-8") as lf:
                json.dump({"video_id": vid, "lines_fixed": total_fixed, "updates": local_changes}, lf, ensure_ascii=False)
        else:
            db.exec([("INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed) VALUES (?, ?)", [vid, total_fixed])])
        return (vid, total_fixed, len(segs), "fixed" if total_fixed > 0 else "verified_ok")
    elif chunks_ok > 0:
        # Partial progress was saved to DB, but leave unchecked in repaired_videos so next run finishes remaining chunks
        return (vid, total_fixed, len(segs), "partial_rate_limit")
    else:
        return (vid, len(dict_updates), len(segs), "rate_limited")


def main():
    parser = argparse.ArgumentParser(description="Ultra-fast parallel multi-key transcript QA in Turso DB.")
    parser.add_argument("--limit", type=int, default=300, help="Max complex-garble videos to AI-repair per run")
    parser.add_argument("--workers", type=int, default=4, help="Parallel worker threads")
    parser.add_argument("--video-id", type=str, default="", help="Repair one specific video_id")
    parser.add_argument("--reverse", action="store_true", help="Scan from oldest/end first (for Home Laptop)")
    parser.add_argument("--full", action="store_true", help="Proofread ALL lines of matched video")
    parser.add_argument("--dry-run", action="store_true", help="Only scan without modifying DB")
    parser.add_argument("--only-bar5-done", action="store_true", help="Only QA videos already marked 'done' in retranscribe_audit (Bar 5 pipeline)")
    parser.add_argument("--sync-clean-and-dict", action="store_true", help="Mark 591 clean videos + fix 72k exact spelling typos via local backup index first")
    parser.add_argument("--local-only", action="store_true", help="Save repaired lines locally in backend/cache/local_repaired/ (0 Turso writes)")
    parser.add_argument("--recheck-before", type=str, default="", help="Only re-check videos in repaired_videos older than this timestamp (e.g. '2026-12-24 00:00:00')")
    args = parser.parse_args()

    db = TursoHTTP()
    if not args.local_only:
        db.exec([
            "CREATE TABLE IF NOT EXISTS repaired_videos (video_id TEXT PRIMARY KEY, lines_fixed INTEGER DEFAULT 0, repaired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        ])

    if args.sync_clean_and_dict and not args.local_only:
        sync_clean_and_dict(db)
        if args.limit == 0:
            return

    if args.video_id:
        todo_vids = [args.video_id]
    elif args.recheck_before:
        old_vids = [r[0]["value"] for r in db.exec([("SELECT video_id FROM repaired_videos WHERE repaired_at < ?", [args.recheck_before])])[0]["response"]["result"]["rows"]]
        local_done = {os.path.splitext(fn)[0] for fn in os.listdir(LOCAL_REPAIR_DIR) if fn.endswith(".json")} if os.path.isdir(LOCAL_REPAIR_DIR) else set()
        todo_vids = [v for v in old_vids if v not in local_done][: args.limit]
        print(f"Rechecking pre-{args.recheck_before} videos [LOCAL-ONLY]: Total={len(old_vids)} | Already local={len(local_done)} | Queued={len(todo_vids)} (workers={args.workers})")
    else:
        done_rep = {r[0]["value"] for r in db.exec(["SELECT video_id FROM repaired_videos"])[0]["response"]["result"]["rows"]}
        if args.local_only and os.path.isdir(LOCAL_REPAIR_DIR):
            done_rep |= {os.path.splitext(fn)[0] for fn in os.listdir(LOCAL_REPAIR_DIR) if fn.endswith(".json")}
        if args.only_bar5_done:
            all_vids = [r[0]["value"] for r in db.exec(["SELECT video_id FROM retranscribe_audit WHERE status = 'done'"])[0]["response"]["result"]["rows"]]
        else:
            all_vids = [r[0]["value"] for r in db.exec(["SELECT video_id FROM transcribed_videos"])[0]["response"]["result"]["rows"]]
        ordered = list(reversed(all_vids)) if args.reverse else all_vids
        todo_vids = [v for v in ordered if v not in done_rep][: args.limit]
        mode_tag = " [ONLY BAR5 DONE]" if args.only_bar5_done else ""
        loc_tag = " [LOCAL-ONLY 0-WRITES]" if args.local_only else ""
        print(f"Total Eligible={len(all_vids)}{mode_tag}{loc_tag} | Already QA-checked={len(done_rep)} | Batch queued={len(todo_vids)} (workers={args.workers})")

    proofreader = None if args.dry_run else MultiKeyProofreader()
    t_all = time.time()
    fixed_count = 0
    total_lines = 0

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(process_one_video, vid, db, proofreader, args.full, args.dry_run, args.local_only): vid for vid in todo_vids}
        for done_idx, fut in enumerate(as_completed(futures), 1):
            vid = futures[fut]
            try:
                v, n_lines, n_segs, status = fut.result()
                total_lines += n_lines
                if status in ("fixed", "clean_or_dict", "verified_ok"):
                    fixed_count += 1
                    print(f"[{done_idx}/{len(todo_vids)}] {status.upper()} {v}: {n_lines}/{n_segs} lines | total_lines={total_lines} ({(time.time()-t_all)/60:.1f}m)")
                elif status in ("rate_limited", "partial_rate_limit"):
                    print(f"[{done_idx}/{len(todo_vids)}] {status.upper()} {v} ({n_lines}/{n_segs} saved; left unchecked for retry)")
            except Exception as e:
                print(f"[{done_idx}/{len(todo_vids)}] ERR {vid}: {str(e)[:100]}")

    print(f"FINISHED! Completed={fixed_count}/{len(todo_vids)} videos ({total_lines:,} lines updated) in {(time.time()-t_all)/60:.1f} min")


if __name__ == "__main__":
    main()
