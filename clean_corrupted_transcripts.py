"""
Scan Turso `transcripts` for Whisper / YouTube Auto-CC Thai+Arabic mishearings & hallucinations
and repair them in-place using quota-safe per-rowid UPDATE (zero 1.67M FTS full-table DELETEs!),
while recording every checked/repaired video in `repaired_videos` (shown on Dashboard bar #4).

Supports multi-key rotation for maximum speed:
  - GEMINI_API_KEYS=key1,key2,key3,key4,key5 (or GEMINI_API_KEY)
  - GROQ_API_KEYS=gsk_1,gsk_2,... (or GROQ_API_KEY)
  - DEEPSEEK_API_KEY (optional extra fallback)

Usage:
  python -u clean_corrupted_transcripts.py --limit 300
  python -u clean_corrupted_transcripts.py --limit 300 --reverse
  python -u clean_corrupted_transcripts.py --video-id Y9-TK0A6Egk --full
"""
import os
import re
import sys
import json
import time
import argparse
import requests
from dotenv import load_dotenv

load_dotenv()

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from google import genai

CORRUPTION_RE = re.compile(
    r"([\u0E00-\u0E7F][\u0600-\u06FF]|[\u0600-\u06FF][\u0E00-\u0E7F]|"
    r"([ก-ฮ])\2{2,}|"
    r"[\u0E00-\u0E7F][A-Za-z]{1,2}[\u0E00-\u0E7F]|"
    r"อัลลอฮีด|รับบิชรฮี|ซอดฤี|ยักษ์\s*กอหู|เกาหู\s*ลี|อัลลอฮุม\s*อาภิน|"
    r"วันลุน|อุกวะดัง|มิลลิซาณี|ยะยักษิริ|วะยักษิริ|"
    r"ซุลลัลลอ|อัลเลาะห์|เตาฮีต|ชีริก|มุสลีม|อิสสลาม)"
)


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
        self.sess = requests.Session()
        self.sess.headers.update({
            "Authorization": "Bearer " + os.environ["TURSO_AUTH_TOKEN"],
            "Content-Type": "application/json",
        })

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
        for attempt in range(4):
            try:
                r = self.sess.post(self.url, json={"requests": reqs}, timeout=timeout)
                r.raise_for_status()
                return r.json()["results"]
            except Exception as e:
                if attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))


class MultiKeyProofreader:
    def __init__(self):
        self.gemini_keys = load_key_pool("GEMINI_API_KEYS", "GEMINI_API_KEY")
        self.groq_keys = load_key_pool("GROQ_API_KEYS", "GROQ_API_KEY")
        self.deepseek_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        self.gemini_clients = [genai.Client(api_key=k) for k in self.gemini_keys]
        self.g_idx = 0
        self.q_idx = 0
        print(f"[Proofreader] Key pools loaded: Gemini={len(self.gemini_keys)} keys | Groq={len(self.groq_keys)} keys | DeepSeek={'yes' if self.deepseek_key else 'no'}")

    def proofread_lines(self, lines_map: dict) -> dict:
        numbered = "\n".join(f"{k}: {v}" for k, v in lines_map.items())
        prompt = (
            "คุณคือผู้เชี่ยวชาญตรวจแก้สคริปต์บรรยายศาสนาอิสลามภาษาไทย (แนวทางอะฮ์ลุสซุนนะฮ์ วัลญะมาอะฮ์ / สะลัฟ)\n"
            "จงแก้เฉพาะคำที่ถอดเสียงเพี้ยนจาก Whisper / YouTube CC ให้ตรงกับคำบรรยายจริง โดยเฉพาะดุอาอ์และศัพท์อาหรับทับศัพท์ "
            "(เช่น 'รับบิชรฮี ซอดฤี วะยักษิริ อัมฤี วันลุน อุกวะดังต่ำ มิลลิซาณี ยักษ์ กอหู เกาหู ลี อัลลอฮุม อาภิน' -> "
            "'เราะบบิชเราะฮ์ลี ศ็อดรี วะยัสซิรลี อัมรี วะฮ์ลุล อุกดะตัม มิลลิซานี ยัฟเกาะฮู เกาลี อัลลอฮุมมะ อามีน', "
            "'อัลลอฮีด' -> 'อัลลอฮุมมะ' หรือ 'เตาฮีด' ตามบริบท, 'เตาฮีต' -> 'เตาฮีด', 'ชีริก' -> 'ชิริก')\n"
            "ห้ามย่อความ ห้ามตัดประโยค และตอบกลับเป็น JSON object รูปแบบ {\"0\": \"ข้อความที่แก้แล้ว\", ...} เท่านั้น:\n\n"
            + numbered
        )

        # 1. Try Gemini key pool (round-robin)
        for _ in range(len(self.gemini_clients)):
            client = self.gemini_clients[self.g_idx % len(self.gemini_clients)]
            self.g_idx += 1
            for gm in ("gemini-flash-latest", "gemini-2.5-flash", "gemini-2.0-flash"):
                try:
                    resp = client.models.generate_content(
                        model=gm,
                        contents=prompt,
                        config={"response_mime_type": "application/json", "temperature": 0.1},
                    )
                    return json.loads(resp.text)
                except Exception as e:
                    msg = str(e)
                    if "429" in msg or "404" in msg or "RESOURCE_EXHAUSTED" in msg:
                        continue
                    print(f"  [Gemini {gm}] {msg[:80]}")

        # 2. Try Groq key pool (free, ultra-fast qwen/qwen3.8-27b -> openai/gpt-oss-120b)
        for _ in range(len(self.groq_keys)):
            gkey = self.groq_keys[self.q_idx % len(self.groq_keys)]
            self.q_idx += 1
            for qm in ("qwen/qwen3.8-27b", "openai/gpt-oss-120b"):
                try:
                    resp = requests.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {gkey}", "Content-Type": "application/json"},
                        json={
                            "model": qm,
                            "messages": [{"role": "user", "content": prompt}],
                            "response_format": {"type": "json_object"},
                            "temperature": 0.1,
                        },
                        timeout=60,
                    )
                    if resp.status_code == 200:
                        return json.loads(resp.json()["choices"][0]["message"]["content"])
                    if resp.status_code not in (404, 429):
                        print(f"  [Groq {qm} HTTP {resp.status_code}] {resp.text[:90]}")
                except Exception as ge:
                    print(f"  [Groq {qm} err] {str(ge)[:80]}")

        # 3. Optional DeepSeek fallback
        if self.deepseek_key:
            try:
                resp = requests.post(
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
                    return json.loads(resp.json()["choices"][0]["message"]["content"])
            except Exception as de:
                print(f"  [DeepSeek err] {str(de)[:80]}")

        return {}


def main():
    parser = argparse.ArgumentParser(description="Multi-key quota-safe transcript repair in Turso DB.")
    parser.add_argument("--limit", type=int, default=150, help="Max videos to repair per run")
    parser.add_argument("--video-id", type=str, default="", help="Repair one specific video_id")
    parser.add_argument("--reverse", action="store_true", help="Scan from oldest/end first (for Home Laptop)")
    parser.add_argument("--full", action="store_true", help="Proofread ALL lines of matched video")
    parser.add_argument("--dry-run", action="store_true", help="Only scan without modifying DB")
    args = parser.parse_args()

    db = TursoHTTP()
    db.exec([
        "CREATE TABLE IF NOT EXISTS repaired_videos (video_id TEXT PRIMARY KEY, lines_fixed INTEGER DEFAULT 0, repaired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    ])

    if args.video_id:
        todo_vids = [args.video_id]
    else:
        done_rep = {r[0]["value"] for r in db.exec(["SELECT video_id FROM repaired_videos"])[0]["response"]["result"]["rows"]}
        all_vids = [r[0]["value"] for r in db.exec(["SELECT video_id FROM transcribed_videos"])[0]["response"]["result"]["rows"]]
        ordered = list(reversed(all_vids)) if args.reverse else all_vids
        todo_vids = [v for v in ordered if v not in done_rep]
        print(f"Total CC videos={len(all_vids)} | Already QA-checked={len(done_rep)} | Remaining={len(todo_vids)} (limit={args.limit})")

    proofreader = None if args.dry_run else MultiKeyProofreader()
    repaired_vids = 0
    total_lines_fixed = 0
    t_all = time.time()

    for vid in todo_vids:
        if repaired_vids >= args.limit:
            break
        rs = db.exec([("SELECT rowid, text FROM transcripts WHERE video_id = ? ORDER BY start_time ASC", [vid])])[0]["response"]["result"]["rows"]
        segs = [(int(r[0]["value"]), r[1]["value"] or "") for r in rs]
        if not segs:
            continue

        bad_idx = list(range(len(segs))) if args.full else [i for i, (_, txt) in enumerate(segs) if CORRUPTION_RE.search(txt)]
        if not bad_idx:
            if not args.dry_run:
                db.exec([("INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed) VALUES (?, ?)", [vid, 0])])
            continue

        if args.dry_run:
            print(f"[DRY-RUN] {vid}: {len(bad_idx)}/{len(segs)} bad lines | sample: {segs[bad_idx[0]][1][:80]}")
            repaired_vids += 1
            continue

        target_idx = bad_idx if args.full else sorted({j for i in bad_idx for j in range(max(0, i - 1), min(len(segs), i + 2))})
        updates = []
        any_api_ok = False
        for k in range(0, len(target_idx), 50):
            chunk_idx = target_idx[k : k + 50]
            lines_map = {str(pos): segs[orig][1] for pos, orig in enumerate(chunk_idx)}
            fixed_map = proofreader.proofread_lines(lines_map)
            if fixed_map:
                any_api_ok = True
            for pos, orig in enumerate(chunk_idx):
                new_txt = (fixed_map.get(str(pos)) or "").strip()
                old_rowid, old_txt = segs[orig]
                if new_txt and new_txt != old_txt:
                    updates.append((
                        "UPDATE transcripts SET text = ?, norm_text = ? WHERE rowid = ?",
                        [new_txt, normalize_thai(new_txt), old_rowid],
                    ))

        if updates:
            for u in range(0, len(updates), 50):
                db.exec(updates[u : u + 50])
            db.exec([("INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed) VALUES (?, ?)", [vid, len(updates)])])
            repaired_vids += 1
            total_lines_fixed += len(updates)
            print(f"[{repaired_vids}/{args.limit}] Fixed {vid}: {len(updates)}/{len(segs)} lines | total_fixed={total_lines_fixed} ({(time.time()-t_all)/60:.1f}m)")
        elif any_api_ok:
            db.exec([("INSERT OR REPLACE INTO repaired_videos (video_id, lines_fixed) VALUES (?, ?)", [vid, 0])])
        else:
            print(f"  [SKIP-NOT-MARKED] {vid}: all AI providers failed/rate-limited; leaving unchecked for retry.")

    print(f"FINISHED! Repaired {repaired_vids} videos ({total_lines_fixed} lines) in {(time.time()-t_all)/60:.1f} min")


if __name__ == "__main__":
    main()
