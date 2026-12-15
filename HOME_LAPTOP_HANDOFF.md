# คู่มือทำงานต่อบนโน้ตบุ๊กที่บ้าน (Home Laptop Handoff Guide — อัปเดตล่าสุด)

> **คำสั่งสำหรับ AI Agent (Antigravity) บนคอมที่บ้าน:**
> เมื่อผู้ใช้สั่งให้ช่วยรันงานต่อ ให้ทำตามขั้นตอนใน **"ส่วนที่ 1: Checklist อัตโนมัติสำหรับ Antigravity"** ทันทีโดยไม่ต้องถามซ้ำ (เว้นแต่ขาดไฟล์ `.env`)

---

## ส่วนที่ 1: Checklist อัตโนมัติสำหรับ Antigravity บนคอมที่บ้าน

ให้ Agent รันตามลำดับนี้เลย:

1. **เช็กไฟล์ `.env` ในโฟลเดอร์โปรเจกต์:**
   - ต้องชี้ไปที่ **Turso DB บัญชีใหม่ `vmafia`** (`TURSO_DATABASE_URL=https://youtube-search-db-vmafia.aws-ap-northeast-1.turso.io` + `TURSO_AUTH_TOKEN` ตัวใหม่จากเครื่องที่ทำงาน!)
   - **เร่งสปีดสูงสุด (Multi-Key Rotation):** ใส่คีย์หลายตัวคั่นด้วย `,` ใน `.env` ได้เลย:
     - `GEMINI_API_KEYS=key1,key2,key3,key4,key5` (5 คีย์ = เร็วขึ้น 5 เท่า!)
     - `GROQ_API_KEYS=gsk_key1,gsk_key2,gsk_key3` (คีย์ฟรีจาก https://console.groq.com/keys ช่วยซ่อมสคริปต์และถอดเสียงได้ไวสุดๆ!)
   - **ห้าม** พิมพ์ค่า Key/Token ออกมาในแชท
   - ถ้ายังไม่มีไฟล์ `.env` ตัวใหม่ (ที่ชี้ไป `vmafia`) ให้แจ้งผู้ใช้ให้นำไฟล์ `.env` จากคอมที่ทำงานมาวางก่อน

2. **อัปเดตแพ็กเกจสำคัญ (รันครั้งเดียว):**
   ```powershell
   pip install -U yt-dlp
   pip install -r backend/requirements.txt
   ```
   *(อัปเดต `yt-dlp` สำคัญมาก เพื่อไม่ให้ติด Error `Requested format is not available` เวลาโหลดเสียงจาก YouTube)*

3. **เช็กยอดล่าสุดจาก Turso Cloud DB (`vmafia`)** (ด้วย `get_db_stats()` จาก `backend.utils.search_db`) เพื่อรายงานผู้ใช้ว่าตอนนี้ CC / Book Drafts / AI Vector / Transcript QA ไปถึงไหนแล้ว

4. **รันงานหลัก 3 ตัวบนคอมที่บ้าน (วิ่งสวนทางกับคอมที่ทำงาน ไม่ชนกัน 100%):**
   - **งานที่ 1 — ถอดเสียง CC ด้วยเน็ตบ้าน (ไม่ต้องใช้ YouTube Cookies!):**
     ```powershell
     python -u generate_ai_cc_dashboard.py --no-cookies --reverse --limit 100
     ```
   - **งานที่ 2 — ตรวจซ่อมคำเพี้ยนในสคริปต์ทุกบรรทัด (Full-Pass ใช้ทั้งคีย์ Gemini + คีย์ Groq แบบคู่ขนาน 6 เธรด เร็วสุดๆ!):**
     ```powershell
     python -u clean_corrupted_transcripts.py --only-bar5-done --full --limit 800 --workers 6 --reverse
     ```
   - **งานที่ 3 — เกลาหนังสือฉบับเต็ม (Unabridged Chunk-by-chunk ไม่ย่อความ):**
     ```powershell
     python -u auto_polish_drafts.py --limit 150 --workers 4
     ```

5. **สำหรับ AI Vector (`BAAI/bge-m3` 1024-dim — ฟรีไม่จำกัด):**
   - **แนะนำที่สุด:** เปิดเบราว์เซอร์เข้า **Google Colab Free NVIDIA T4 GPU**:
     `https://colab.research.google.com/github/talibclub/youtube-search/blob/main/colab_bge_m3_gpu.ipynb`
     - ตั้ง `Runtime → Change runtime type → T4 GPU` → รัน Cell 1 และ Cell 2 (ใส่ `TURSO_DATABASE_URL` และ `TURSO_AUTH_TOKEN` จาก `.env`)
   - ⚠️ **กฎสำคัญมาก (ป้องกัน Turso DB ค้าง/Timeout):**
     - **ห้าม** รันตัวสร้าง Vector หลายเครื่องพร้อมกันเข้า Turso พร้อมๆ กัน (เช่น ห้ามรัน Colab T4 GPU + GitHub Actions 4 shards + Local CPU พร้อมกัน) เพราะ Turso SQLite มี Write Lock เดียวสำหรับ `libsql_vector_idx`
     - ให้รัน Vector **ทีละ 1 ตัวที่แรงที่สุด** (เช่น Google Colab T4 GPU ตัวเดียวจบ ~2,500 คลิปใน ~1–2 ชม.) หรือถ้าไม่ได้เปิด Colab ค่อยรันบนคอมที่บ้านแทนด้วยคำสั่ง:
       ```powershell
       python -u generate_embeddings_backfill.py --engine bge-m3 --reverse --limit-videos 300 --window-seconds 90
       ```
   - **ห้าม** กลับไปใช้ Gemini Embedding เด็ดขาด (ติดโควต้าฟรี 1,000 RPD และคนละมิติกับ `BAAI/bge-m3` ที่เว็บ Vercel ใช้ผ่าน Cloudflare Workers AI `@cf/baai/bge-m3`)

6. **ตั้งรันอัตโนมัติทุก 1 ชม. บนคอมที่บ้าน (ถ้าผู้ใช้ต้องการ):**
   ```powershell
   $repo = (Get-Location).Path
   $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$repo\run_home_laptop.ps1`"" -WorkingDirectory $repo
   $trigger1 = New-ScheduledTaskTrigger -AtLogOn
   $trigger2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Hours 1)
   $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
   Register-ScheduledTask -TaskName "AssabiqoonHomeLaptopWorker" -Action $action -Trigger @($trigger1, $trigger2) -Settings $settings -Force
   ```

---

## ส่วนที่ 2: สถาปัตยกรรมระบบปัจจุบัน (100% ฟรี ไม่ใช้บัตรเครดิต)

ทุกเครื่องเชื่อมเข้า **Turso Cloud DB ก้อนเดียวกัน** อัปเดตขึ้นเว็บ https://assabiqoon-youtube-search.vercel.app/ แบบเรียลไทม์:

| งาน | เครื่องมือ / โมเดล | สถานะ & เป้าหมาย |
| :--- | :--- | :--- |
| **1. ถอดเสียง CC** | `yt-dlp` (no cookies บนเน็ตบ้าน/ออฟฟิศ) + Groq Whisper + Gemini Proofread | เป้าหมายครบ `3,443 คลิป` (คอมที่ทำงานถอดใหม่→เก่า, คอมที่บ้านถอดเก่า→ใหม่ `--reverse`) |
| **2. ร่างหนังสือฉบับเต็ม** | `auto_polish_drafts.py` (Chunk-by-chunk 9,500 ตัวอักษร ไม่ย่อความ) + Shamela-verified `reviewed` | เป้าหมายครบทุกคลิปที่ถอดเสียงแล้ว |
| **3. AI Vector Search** | `BAAI/bge-m3` (1024-dim) + Cloudflare Workers AI `@cf/baai/bge-m3` (ตั้งค่า Env บน Vercel เรียบร้อยแล้ว) | ฟรีไม่จำกัด ไม่มีโควต้า 1,000 RPD — ใช้ Colab T4 GPU ปั่นจนครบ |

---

## ส่วนที่ 3: แนวทางสำหรับงานเกลาหนังสือคุณภาพสูง + ตรวจ Shamela (สำหรับ AI Agent)

หากผู้ใช้สั่งให้ช่วย **เรียบเรียงบทหนังสือฉบับเต็ม (Unabridged) และตรวจตัวบทจาก Al-Maktaba Al-Shamela**:
1. **ความถูกต้องของข้อมูลคืออันดับแรก:** ห้ามย่อความหรือตัดทอนเนื้อหาสำคัญของคลิป ต้องแก้คำผิดจาก Whisper และใช้ศัพท์ศาสนาอาหรับ-ไทยที่ถูกต้อง
2. ทุกอายะฮ์อัลกุรอาน หะดีษ หรือคำกล่าวของสะลัฟ ให้ตรวจผ่าน **Al-Maktaba Al-Shamela MCP (`shamela_find`)** และแนบลิงก์อ้างอิงจริงเท่านั้น (ห้ามแต่งเอง)
3. บันทึกเข้า `book_drafts` ด้วย `save_book_draft(...)` ใน `backend/utils/search_db.py` โดยตั้ง `status="reviewed"` (`ตรวจคำแล้ว ✓`)
4. **กฎ Turso DB:** ห้ามรัน `DELETE FROM transcript_embeddings` ขณะมี `idx_embeddings` และใช้ `vector32(?)` เสมอ
5. **กฎ Git Push:** บน Windows ให้ commit ในเครื่องแล้วให้ผู้ใช้กด **Push origin** ใน GitHub Desktop (หลีกเลี่ยง `git push` แบบ non-interactive ที่มักค้างบน Windows GCM)
