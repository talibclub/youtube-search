# คู่มือทำงานต่อบนโน้ตบุ๊กที่บ้าน (Home Laptop Handoff Guide)

ไฟล์นี้สรุปสถานะล่าสุดและคำสั่งพร้อมใช้งานสำหรับ **โน้ตบุ๊กที่บ้าน** (สามารถเปิดอ่านเอง หรือสั่ง AI Agent บนโน้ตบุ๊กที่บ้านว่า **"อ่าน `HOME_LAPTOP_HANDOFF.md` แล้วช่วยทำต่อให้หน่อย"** ได้เลยครับ)

---

## 1. สถาปัตยกรรม 3 เครื่องช่วยกันรัน (ไม่มีทางชนกัน 100%)

ทุกเครื่องเชื่อมเข้า **Turso Cloud DB ก้อนเดียวกัน** (อัปเดตขึ้นเว็บ https://assabiqoon-youtube-search.vercel.app/ แบบเรียลไทม์):

| เครื่อง / ระบบ | หน้าที่หลัก | ทิศทางลำดับคลิป |
| :--- | :--- | :--- |
| **คอมที่ทำงาน (Work PC)** | ถอดเสียง CC ออโต้ (`AssabiqoonAutoTranscribe` ทุก 1 ชม.) | คลิปใหม่ → เก่า (Default) |
| **โน้ตบุ๊กที่บ้าน (Home Laptop)** | ทำ Vector Embeddings + ถอดเสียง CC + เกลาหนังสือฉบับเต็ม (`run_home_laptop.ps1`) | **คลิปเก่า → ใหม่ (`--reverse`)** |
| **GitHub Actions (Cloud 24/7)** | ซิงค์คลิป → ซ่อมคำผิด → ทำ Vector → เกลาหนังสือ (`.github/workflows/transcribe-cc.yml`) | ทุกชั่วโมง นาทีที่ `:17` |

---

## 2. วิธีตั้งค่าบนโน้ตบุ๊กที่บ้าน (ทำครั้งเดียว ~2 นาที)

1. **ดึงโค้ดล่าสุดจาก GitHub:**
   ```powershell
   git pull origin main
   ```
2. **ตรวจสอบไฟล์ `.env` ในโฟลเดอร์โปรเจกต์:**
   - ต้องมี `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `GROQ_API_KEY`, `GEMINI_API_KEY` (ก๊อปปี้จากเครื่องที่ทำงานมาวางได้เลย)
   - **ทิปเร่งสปีด x2–x4:** ใน `.env` ของโน้ตบุ๊กที่บ้าน สามารถเพิ่มบรรทัด `GEMINI_API_KEYS=key1,key2,key3,key4` (คีย์ฟรีจาก [Google AI Studio](https://aistudio.google.com/apikey) คนละบัญชี คั่นด้วย `,`) เพื่อรันสร้าง Vector Embeddings แบบขนานหลายคีย์พร้อมกัน
3. **ติดตั้งแพ็กเกจ (ถ้ายังไม่ได้อัปเดต):**
   ```powershell
   pip install -r backend/requirements.txt
   ```
   *(ถ้ายังไม่มี `ffmpeg` สำหรับถอดเสียง ให้รัน `winget install Gyan.FFmpeg`)*

---

## 3. คำสั่งรันงานบนโน้ตบุ๊กที่บ้าน

### ก. รันทีเดียวครบชุด (Vector → ถอดเสียง CC → เกลาหนังสือ) แบบย้อนหลัง (`--reverse`)
```powershell
powershell -ExecutionPolicy Bypass -File .\run_home_laptop.ps1
```
*(ดู Log การทำงานได้ที่ `backend\cache\home_laptop.log`)*

### ข. รันแยกเฉพาะงานที่ต้องการ
- **เน้นทำ Vector Embeddings อย่างเดียว (ค้นหาแม่นยำก่อน):**
  ```powershell
  python -u generate_embeddings_backfill.py --reverse --limit-videos 150
  ```
- **เน้นถอดเสียง CC อย่างเดียว (เน็ตบ้านไม่ต้องใช้ cookies):**
  ```powershell
  python -u generate_ai_cc_dashboard.py --no-cookies --reverse --limit 60
  ```
- **เน้นเกลาหนังสือฉบับเต็ม (Chunk-by-chunk ไม่ย่อความ):**
  ```powershell
  python -u auto_polish_drafts.py --limit 30 --workers 2
  ```

### ค. ตั้ง Task Scheduler ให้โน้ตบุ๊กที่บ้านรันออโต้ทุก 1 ชม. (เหมือนเครื่องที่ทำงาน)
รันคำสั่งนี้ใน PowerShell ครั้งเดียว (ในโฟลเดอร์โปรเจกต์):
```powershell
$repo = (Get-Location).Path
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$repo\run_home_laptop.ps1`"" -WorkingDirectory $repo
$trigger1 = New-ScheduledTaskTrigger -AtLogOn
$trigger2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "AssabiqoonHomeLaptopWorker" -Action $action -Trigger @($trigger1, $trigger2) -Settings $settings -Force
```

---

## 4. สำหรับ AI Agent บนโน้ตบุ๊กที่บ้าน: แนวทางทำงานเนื้อหา (เรียบเรียงหนังสือ + ตรวจ Shamela)

หากผู้ใช้สั่งให้ AI Agent บนโน้ตบุ๊กที่บ้านช่วย **เรียบเรียงบทหนังสือฉบับเต็ม (Unabridged) และตรวจสอบตัวบทจาก Al-Maktaba Al-Shamela** ต่อจากเครื่องที่ทำงาน ให้ยึดหลักการต่อไปนี้:

1. **ความถูกต้องของข้อมูลคืออันดับแรก:**
   - ห้ามย่อความหรือตัดทอนเนื้อหาสำคัญของคลิป (ต้องเป็นฉบับเต็มแบบหนังสืออ่านยาวที่เรียบเรียงจากสคริปต์ทั้งหมด แก้คำผิดจากการถอดเสียง Whisper และใช้คำศัพท์ศาสนาอาหรับ-ไทยที่ถูกต้อง)
   - ทุกอายะฮ์อัลกุรอาน หะดีษ หรือคำกล่าวของบรรดาอิมาม/สะลัฟ ให้ตรวจสอบผ่าน **Al-Maktaba Al-Shamela MCP (`shamela_find`)** และแนบลิงก์อ้างอิง `citation.markdown` จริงเท่านั้น (ห้ามแต่งเลขหน้าหรือสำนวนหะดีษเอง)
   - บันทึกเข้าตาราง `book_drafts` ใน Turso Cloud DB ด้วยฟังก์ชัน `save_book_draft(...)` ใน `backend/utils/search_db.py` โดยตั้ง `status="reviewed"` (แสดงป้าย `ตรวจคำแล้ว ✓` บนหน้าเว็บ)
2. **กฎสำคัญของ Turso DB:**
   - **ห้าม** รัน `DELETE FROM transcript_embeddings` เปล่า ๆ ขณะมี index `idx_embeddings` (ต้อง drop/recreate index หากล้างตาราง) และต้องใช้ `vector32(?)` เสมอ
   - เรียก `client.close()` ใน `finally` ทุกครั้งเพื่อไม่ให้เกิด `SQLITE_BUSY`
3. **11 บทที่ทำเสร็จและบันทึก `status="reviewed"` ใน Turso DB แล้ว (ไม่ต้องทำซ้ำ):**
   - `5IkdnCgYjPU` — ประโยชน์จากซูเราะฮ์ อัล-ฟาติฮะฮ์ ตอนที่ 2
   - `0NGucvZHGRQ` — หลักศรัทธาอิสลามสำหรับมุสลิม ตอนที่ 63 (คุณลักษณะพระหัตถ์)
   - `OV65km9LgtU` — คำสั่งเสียของท่านอิหม่ามอิบนุกุดามะฮ์ ตอนที่ 19
   - `er9-RdvZlaI` — ชีวประวัติท่านเราะซูลﷺ ตอนที่ 10 (ปีแห่งความโศกเศร้า & ฏออิฟ)
   - `uvxt4HvViI8` — คำสั่งเสียของท่านอิหม่ามอิบนุกุดามะฮ์ ตอนที่ 18
   - `FpAvj56Zhnc` — พิสูจน์การมีอยู่จริงของพระเจ้า อย่างเป็นรูปธรรม (ม.รังสิต)
   - `DSUrJ39Bl6U` — หลักศรัทธาอิสลามสำหรับมุสลิม ตอนที่ 64 (การเสด็จมาและเสด็จลงมา)
   - `KFGoW-Xe8pM` — ประโยชน์จากซูเราะฮ์ อัล-ฟาติฮะฮ์ ตอนที่ 1
   - `Isloa1JTLNw` — อันนะศีฮะฮ์อัซซะละฟียะฮฺ ครั้งที่ 6 (ดร.อามีน ลอนา)
   - `ScejEgaW0_g` — ใคร่ครวญชีวิตที่ผ่านมา และนึกถึงหนทางที่จะไปต่อ (มศว ประสานมิตร)
   - `Bl7GSp25vqE` — มัจญ์ลิซชัยค์อาศิม อัลก็อรยูตีย์ 6/12/69

*(เช็กยอดล่าสุดได้ทุกเมื่อด้วยการ query `SELECT status, COUNT(*) FROM book_drafts GROUP BY status` และเลือกคลิปที่ยังเป็น `draft` หรือยังไม่มีใน `book_drafts` มาเรียบเรียงต่อได้เลยครับ)*
