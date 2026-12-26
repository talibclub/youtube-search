"""
QA-repair all locally cached Gemini transcripts in `backend/cache/gemini_audio_done/*.json`
in-place using `clean_corrupted_transcripts.py` (exact dict + MultiKeyProofreader).
100% local: 0 Turso Row Reads and 0 Turso Row Writes!
"""
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from clean_corrupted_transcripts import (
    AI_CORRUPTION_RE,
    MultiKeyProofreader,
    apply_exact_dict,
    normalize_thai,
)

DONE_DIR = os.path.join("backend", "cache", "gemini_audio_done")


def repair_local_file(fp: str, proofreader: MultiKeyProofreader):
    data = json.load(open(fp, encoding="utf-8"))
    if data.get("qa_repaired"):
        return (os.path.basename(fp), 0, len(data.get("rows", [])), "already_qa")

    rows = data.get("rows", [])
    if not rows:
        return (os.path.basename(fp), 0, 0, "empty")

    # row format: [start_time, timestamp, text, norm_text]
    dict_fixed = 0
    working = []
    for r in rows:
        st, ts, txt = r[0], r[1], r[2] or ""
        d_txt = apply_exact_dict(txt)
        if d_txt != txt:
            dict_fixed += 1
        working.append([st, ts, d_txt, normalize_thai(d_txt)])

    bad_idx = [i for i, r in enumerate(working) if AI_CORRUPTION_RE.search(r[2])]
    ai_fixed = 0
    chunks_failed = 0

    if bad_idx:
        target_idx = sorted({j for i in bad_idx for j in range(max(0, i - 1), min(len(working), i + 2))})
        chunks, cur_chunk, cur_chars = [], [], 0
        for orig in target_idx:
            ll = len(working[orig][2])
            if cur_chunk and (len(cur_chunk) >= 25 or cur_chars + ll > 5000):
                chunks.append(cur_chunk)
                cur_chunk, cur_chars = [], 0
            cur_chunk.append(orig)
            cur_chars += ll
        if cur_chunk:
            chunks.append(cur_chunk)

        for chunk_idx in chunks:
            lines_map = {str(pos): working[orig][2] for pos, orig in enumerate(chunk_idx)}
            fixed_map = proofreader.proofread_lines(lines_map)
            if not fixed_map:
                chunks_failed += 1
                continue
            for pos, orig in enumerate(chunk_idx):
                new_txt = (fixed_map.get(str(pos)) or "").strip()
                old_txt = working[orig][2]
                if new_txt and len(old_txt) > 80 and len(new_txt) < len(old_txt) * 0.35 and "[ช่วงอ่านดุอาอ์/เสียงไม่ชัด]" not in new_txt:
                    continue
                if new_txt and new_txt != old_txt:
                    working[orig][2] = new_txt
                    working[orig][3] = normalize_thai(new_txt)
                    ai_fixed += 1

    data["rows"] = working
    if chunks_failed == 0:
        data["qa_repaired"] = True
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)

    tot = dict_fixed + ai_fixed
    return (data.get("video_id", os.path.basename(fp)), tot, len(rows), "fixed" if tot > 0 else "clean")


def main():
    files = sorted(os.path.join(DONE_DIR, fn) for fn in os.listdir(DONE_DIR) if fn.endswith(".json"))
    print(f"[LocalQA] Found {len(files)} local cached transcripts in {DONE_DIR} (0 Turso reads/writes)", flush=True)
    proofreader = MultiKeyProofreader()
    t0 = time.time()
    tot_lines = 0
    done = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(repair_local_file, fp, proofreader): fp for fp in files}
        for i, fut in enumerate(as_completed(futs), 1):
            vid, n_fix, n_tot, st = fut.result()
            tot_lines += n_fix
            done += 1
            if i <= 5 or i % 25 == 0 or i == len(files):
                print(f"[{i}/{len(files)}] {st.upper()} {vid}: {n_fix}/{n_tot} lines | total_fixed={tot_lines:,} ({(time.time()-t0)/60:.1f}m)", flush=True)
    print(f"[LocalQA FINISHED] {done}/{len(files)} files checked | {tot_lines:,} lines repaired in {(time.time()-t0)/60:.1f} min!", flush=True)


if __name__ == "__main__":
    main()
