import re
import os
import requests
import json
import logging
from typing import List, Dict, Any, Optional
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

def normalize_text(text: str) -> str:
    """
    Robust Thai/Arabic normalization for phonetic consistency in religious terms.
    Strips tone marks, normalizes consonants and vowels, and prepares text for fuzzy search.
    """
    text = text.lower().strip()
    
    # Strip silent ending consonants representing Arabic breath/glottal stop (หฺ, ฮฺ, ห์, ฮ์, อ์, อฺ) before stripping tone/silent marks:
    text = re.sub(r"[หฮอ][์ฺ]", "", text)
    
    # Strip common Thai tone marks, silent marks, and vocalization aids:
    # ่ (่), ้ (้), ๊ (๊), ๋ (๋), ์ (การันต์), ฺ (พินทุ), ํ (นิคหิต), ๎ (ยามักการ), ็ (ไม้ไต่คู้)
    text = re.sub(r"[\u0e48-\u0e4b\u0e4c\u0e3a\u0e4d\u0e4e\u0e47]", "", text)
    
    # Consolidate homophones/consonants typical in Arabic transcriptions to Thai:
    # ศ, ษ, ซ -> ส
    text = text.replace("ศ", "ส").replace("ษ", "ส").replace("ซ", "ส")
    # ฑ, ฒ, ท, ธ, ถ, ฐ -> ท
    text = text.replace("ฑ", "ท").replace("ฒ", "ท").replace("ธ", "ท").replace("ถ", "ท").replace("ฐ", "ท")
    # ณ -> น
    text = text.replace("ณ", "น")
    # ภ -> พ
    text = text.replace("ภ", "พ")
    # ฬ -> ล
    text = text.replace("ฬ", "ล")
    # ญ -> ย
    text = text.replace("ญ", "ย")
    
    # Consolidate common vowel variations in transcriptions of "Allah" & Arabic particles:
    # เลาะฮ์ / เลาะฮฺ / ลอฮ์ / ลอฮฺ -> ลอ
    text = re.sub(r"เลาะ", "ลอ", text)
    text = re.sub(r"ลอฮ", "ลอ", text)
    text = re.sub(r"ลอห", "ลอ", text)
    
    # Strip any ending 'ห' or 'อ' that represents silent breath at the end of Arabic words
    text = re.sub(r"([ก-ฮ])ห\b", r"\1", text)
    
    # Strip Arabic diacritics (Tashkeel)
    text = re.sub(r"[\u064b-\u065f\u0670]", "", text)
    
    # Normalize Arabic variations
    text = text.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    text = text.replace("ة", "ه")
    text = text.replace("ى", "ي")
    # Strip Kashida/Tatweel
    text = text.replace("ـ", "")

    # Keep Thai characters, English letters, numbers, and Arabic characters
    text = re.sub(r"[^\u0e00-\u0e7fa-zA-Z0-9\u0600-\u06ff\s]", "", text)    
    # Collapse multiple spaces
    text = re.sub(r"\s+", " ", text)
    return text.strip()

ISLAMIC_SYNONYMS = {
    "น้ำละหมาด": ["น้ำละหมาด", "อาบน้ำละหมาด", "วุฎูอ์", "วุฏู", "วุดู", "وضوء", "الوضوء", "wudu", "wudhu"],
    "ละหมาด": ["ละหมาด", "ซอลาต", "ศอลาต", "นมาซ", "صلاة", "الصلاة", "solah", "salah", "salat", "namaz"],
    "อิบาดะฮ์": ["อิบาดะฮ์", "อิบาดะห์", "อิบาดะฮฺ", "อิบาดะ", "عبادة", "العبادة", "ibadah", "worship"],
    "อัลลอฮ์": ["อัลลอฮ์", "อัลลอฮฺ", "อัลเลาะฮ์", "อัลเลาะฮฺ", "الله", "allah"],
    "ดุอาอ์": ["ดุอาอ์", "ดุอา", "ดุอาอฺ", "ดุอาห์", "دعاء", "الدعاء", "dua", "duas"],
    "ซิกิร": ["ซิกิร", "ซิกรุลลอฮ์", "ซิเกร", "ซิกิรฺ", "ذكر", "الذكر", "dhikr", "zikr"],
    "ซุนนะฮ์": ["ซุนนะฮ์", "ซุนนะห์", "ซุนนะฮฺ", "สุนนะฮ์", "สุนนะ", "สุนัต", "سنة", "السنة", "sunnah"],
    "หะดีษ": ["หะดีษ", "ฮะดีษ", "ฮะดีส", "หะดีส", "حديث", "الحديث", "hadith"],
    "สะลัฟ": ["สะลัฟ", "สลัฟ", "สะลัฟศอลิห์", "ซะละฟี", "สะละฟี", "سلف", "السلف", "سلفي", "salaf", "salafi"],
    "อุลามาอ์": ["อุลามาอ์", "อุลามา", "อูลามะ", "อุลามาอฺ", "علماء", "العلماء", "ulama", "scholars"],
    "มุฮัมมัด": ["มุฮัมมัด", "โมฮัมหมัด", "มูฮัมหมัด", "محمد", "muhammad"],
    "สวรรค์": ["สวรรค์", "ญันนะฮ์", "ญันนะห์", "ญันนะฮฺ", "جنة", "الجنة", "jannah"],
    "นรก": ["นรก", "ญะฮันนัม", "ญะฮันนัม", "جهنم", "النار", "jahannam"],
    "เตาฮีด": ["เตาฮีด", "ตอฮีด", "เตาฮีต", "توحيد", "التوحيد", "tawhid", "tauheed"],
    "ชิริก": ["ชิริก", "ชริก", "ชีริก", "شرك", "الشرك", "shirk"],
    "บิดอะฮ์": ["บิดอะฮ์", "บิดอะห์", "บิดอะ", "บิดอะฮฺ", "بدعة", "البدعة", "bidah"],
    "อะกีดะฮ์": ["อะกีดะฮ์", "อากีดะฮ์", "อะกีดะห์", "อะกีดะ", "عقيدة", "العقيدة", "aqidah", "aqeedah"],
    "ฟิกฮ์": ["ฟิกฮ์", "ฟิกห์", "ฟิกฮฺ", "فقه", "الفقه", "fiqh"],
    "อัลกุรอาน": ["อัลกุรอาน", "กุรอาน", "อัลกรุอาน", "กรุอาน", "قرآن", "القرآن", "quran"],
    "ศอฮาบะฮ์": ["ศอฮาบะฮ์", "ซอฮาบะฮ์", "ซอฮาบะห์", "ศอฮาบะห์", "صحابة", "الصحابة", "sahabah"],
    "หะลาล": ["หะลาล", "ฮะลาล", "ฮาลาล", "حلال", "الحلال", "halal"],
    "หะรอม": ["หะรอม", "ฮะรอม", "ฮารอม", "حرام", "الحرام", "haram"],
    "ซะกาต": ["ซะกาต", "ซะกาด", "ซากาต", "زكاة", "الزكاة", "zakat"],
    "รอมฎอน": ["รอมฎอน", "รอมฏอน", "รอมดอน", "رمضان", "ramadan"],
    "ถือศีลอด": ["ถือศีลอด", "ศิยาม", "ซิยาม", "صيام", "الصيام", "صوم", "sawm", "siyam"],
    "ฮัจญ์": ["ฮัจญ์", "หัจญ์", "ฮัจย์", "حج", "الحج", "hajj"],
    "อุมเราะฮ์": ["อุมเราะฮ์", "อุมเราะห์", "อุมเราะ", "عمرة", "العمرة", "umrah"],
    "เตาบะฮ์": ["เตาบะฮ์", "เตาบะห์", "เตาบัต", "توبة", "التوبة", "tawbah"],
    "ริซกี": ["ริซกี", "ริสกี", "ริซกีย์", "رزق", "الرزق", "rizq"],
    "ตะวักกุล": ["ตะวักกุล", "ตาวักกุล", "توكل", "التوكل", "tawakkul"],
    "อิคลาศ": ["อิคลาศ", "อิคลาส", "إخلاص", "الإخلاص", "ikhlas"],
    "ตักวา": ["ตักวา", "ตักวอ", "تقوى", "التقوى", "taqwa"],
    "อีหม่าน": ["อีหม่าน", "อีมาน", "ความศรัทธา", "إيمان", "الإيمان", "iman"],
    "ญิฮาด": ["ญิฮาด", "จีฮาด", "จิฮาด", "جهاد", "الجهاد", "jihad"],
    "ดัจญาล": ["ดัจญาล", "ดัจจาล", "دجال", "الدجال", "dajjal"],
    "วันกิยามะฮ์": ["วันกิยามะฮ์", "กิยามะฮ์", "กิยามะห์", "قيامة", "القيامة", "qiyamah"],
    "นบี": ["นบี", "นะบี", "นบีมุฮัมมัด", "نبي", "النبي", "nabi"],
    "เราะซูล": ["เราะซูล", "รอซูล", "ร่อซูล", "رسول", "الرسول", "rasul"],
    "ชัยคฺ": ["ชัยคฺ", "ชัยค์", "เชค", "เช็ค", "شيخ", "الشيخ", "shaykh", "sheikh"],
    "ตัฟซีร": ["ตัฟซีร", "ตัฟสีร", "تفسير", "التفسير", "tafsir"],
    "หุก่ม": ["หุก่ม", "ฮุก่ม", "ฮุกุม", "حكم", "الحكم", "hukm"],
    "ฟัตวา": ["ฟัตวา", "ฟัตวอ", "فتوى", "الفتوى", "fatwa"],
    "ญิน": ["ญิน", "ยิน", "จิน", "جن", "الجن", "jinn"],
    "ชัยฏอน": ["ชัยฏอน", "ไชยฏอน", "ชัยตอน", "شيطان", "الشيطان", "shaytan"],
    "มลาอิกะฮ์": ["มลาอิกะฮ์", "มะลาอิกะฮ์", "มลาอิกะห์", "ملائكة", "الملائكة", "malaikah"],
    "กะบะฮ์": ["กะบะฮ์", "กะอฺบะฮ์", "กิบละฮ์", "كعبة", "الكعبة", "kaaba"],
    "ริบาอ์": ["ริบาอ์", "ริบา", "รีบา", "ดอกเบี้ย", "الربا", "ربا", "riba", "interest"],
    "มุอามะลาต": ["มุอามะลาต", "มุอามาลัต", "ธุรกรรมการเงิน", "ธุรกรรม", "การเงิน", "المعاملات", "معاملات", "muamalat"],
    "ซินา": ["ซินา", "ซีนา", "ประเวณี", "الزنا", "زنا", "zina"],
    "นิกาหฺ": ["นิกาหฺ", "นิกะฮ์", "นิกะห์", "แต่งงาน", "النكاح", "نكاح", "nikah"],
    "ฏอหาก": ["ฏอลาก", "ตอลาก", "หย่า", "หย่าร้าง", "الطلاق", "طلاق", "talaq"],
    "อิจญ์มาอ์": ["อิจญ์มาอ์", "อิจมาอ์", "มติเอกฉันท์", "الإجماع", "إجماع", "ijma"],
    "กิยาส": ["กิยาส", "กียาส", "เทียบเคียง", "القياس", "قياس", "qiyas"],
    "ซูฟี": ["ซูฟี", "ซูฟีย์", "สูฟี", "สูฟีย์", "ซูฟีเยาะห์", "ตะเศาวุฟ", "ตะซอวุฟ", "ตอริกัต", "الصوفية", "صوفية", "التصوف", "sufi"],
    "อิบนุตัยมียะฮ์": ["อิบนุตัยมียะฮ์", "อิบนุตัยมียะห์", "อิบนุไตมียะฮ์", "อิบนุไตมียะห์", "อิบนุตัยมียะ", "ชัยคุลอิสลาม", "ابن تيمية"],
    "มัซฮับ": ["มัซฮับ", "มัสฮับ", "สำนักคิด", "المذهب", "مذهب", "madhhab"],
    "อุลามาอ์": ["อุลามาอ์", "อุละมาอ์", "อุลามะฮ์", "นักวิชาการ", "ผู้รู้", "العلماء", "علماء", "ulama"],
}


def has_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06ff]", text))


def get_arabic_al_variants(query: str) -> List[str]:
    """Generate Arabic variants with/without definite article 'ال' and without diacritics."""
    cleaned = normalize_text(query)
    variants = [query.strip()]
    if cleaned and cleaned != query.strip():
        variants.append(cleaned)
    if has_arabic(cleaned):
        tokens = cleaned.split()
        toggled = []
        for tok in tokens:
            if tok.startswith("ال") and len(tok) > 3:
                toggled.append(tok[2:])
            elif len(tok) > 2:
                toggled.append("ال" + tok)
            else:
                toggled.append(tok)
        alt = " ".join(toggled)
        if alt and alt not in variants:
            variants.append(alt)
    return variants


def get_local_synonyms(query: str, include_english: bool = True) -> List[str]:
    norm_q = normalize_text(query)
    results = list(get_arabic_al_variants(query))
    # Deduplicate by raw lowercase text (NOT normalize_text!) so distinct Thai consonant spellings
    # like หะดีษ vs หะดีส, ซูฟี vs สูฟี, ซุนนะฮ์ vs ซุนนะห์ are ALL preserved for Gemini norm_text FTS5!
    seen_raw = {r.strip().lower() for r in results if r and r.strip()}

    for key, synonyms in ISLAMIC_SYNONYMS.items():
        syn_norms = {normalize_text(s) for s in synonyms if normalize_text(s)}
        if norm_q in syn_norms or norm_q == normalize_text(key):
            for s in synonyms:
                if not include_english and re.fullmatch(r"[a-zA-Z0-9\s\-]+", s):
                    continue
                sr = s.strip().lower()
                if sr and sr not in seen_raw:
                    seen_raw.add(sr)
                    results.append(s)
    return results


def expand_query_ai(query: str, api_key: str) -> List[str]:
    if not api_key:
        return [query]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    headers = {"Content-Type": "application/json"}
    prompt = f"""You are an Islamic scholar and multilingual linguistics expert specializing in Thai, Arabic, and English transliterations.
Expand the search query "{query}" into its EXACT cross-script equivalents and common spelling variations used in Thai Islamic lecture transcripts.
RULES:
1. If the query is in Arabic script (e.g. "التوحيد" or "التسلسل"), include the Arabic word without diacritics (with and without "ال") AND the most common Thai phonetic transliterations (e.g. "เตาฮีด", "ตอฮีด" or "ตะซาซุล", "ตาซาซุล").
2. If the query is in Thai (e.g. "บิดอะฮ์" or "ตะซาซุล"), include common Thai spelling variations AND the exact Arabic script (without diacritics, with and without "ال").
3. ONLY output terms that mean EXACTLY the same word/phrase. Do NOT add unrelated concepts or broad words.
4. Return ONLY a raw JSON list of strings (maximum 8 terms, including the original query). No markdown or extra text.
Example 1: "التوحيد" -> ["التوحيد", "توحيد", "เตาฮีด", "ตอฮีด", "เตาฮีต", "tawhid"]
Example 2: "บิดอะฮ์" -> ["บิดอะฮ์", "บิดอะห์", "บิดอะ", "بدعة", "البدعة", "bidah"]"""
    data = {
        "contents": [
            {
                "parts": [
                    {"text": prompt}
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json"
        }
    }
    try:
        r = requests.post(url, headers=headers, json=data, timeout=5)
        if r.status_code == 200:
            res_json = r.json()
            text = res_json["candidates"][0]["content"]["parts"][0]["text"].strip()
            if text.startswith("```"):
                text = re.sub(r"^```json\s*|```$", "", text, flags=re.MULTILINE)
            terms = json.loads(text)
            if isinstance(terms, list):
                if query not in terms:
                    terms.insert(0, query)
                return [str(t).strip() for t in terms if t]
    except Exception as e:
        logger.error(f"Error expanding query via Gemini: {e}")
    return [query]

def expand_query(query: str, api_key: Optional[str] = None) -> List[str]:
    terms = get_local_synonyms(query)
    if api_key:
        ai_terms = expand_query_ai(query, api_key)
        seen = set()
        merged = []
        for t in terms + ai_terms:
            t_norm = normalize_text(t)
            if t_norm and t_norm not in seen:
                seen.add(t_norm)
                merged.append(t)
        return merged
    return terms


def _gemini_json_call(prompt: str, api_key: str, timeout: int = 8, temperature: float = 0.2):
    """Call Gemini REST JSON endpoint fast (at most 2 attempts) so Vercel never stalls."""
    keys = [k.strip() for k in (os.environ.get("GEMINI_API_KEYS") or "").split(",") if k.strip()]
    if api_key and api_key not in keys:
        keys.insert(0, api_key)
    if not keys:
        return None
    attempts = [
        ("gemini-3.5-flash-lite", keys[0]),
        ("gemini-3.1-flash-lite-preview", keys[1] if len(keys) > 1 else keys[0]),
    ]
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": temperature,
        },
    }
    for m, k in attempts:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key={k}"
        try:
            r = requests.post(url, headers={"Content-Type": "application/json"}, json=payload, timeout=timeout)
            if r.status_code == 200:
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text.startswith("```"):
                    text = re.sub(r"^```json\s*|```$", "", text, flags=re.MULTILINE).strip()
                return json.loads(text)
        except Exception as e:
            logger.warning(f"Gemini JSON call failed ({m}): {str(e)[:100]}")
    return None


def analyze_vague_query_ai(query: str, api_key: str) -> Dict[str, Any]:
    """
    Use Gemini to understand a vague/descriptive Thai or Arabic memory query:
    - Extracts speaker name(s) if mentioned (e.g., "อาจารย์อามีน", "อาจารย์ชารีฟ" -> ["อามีน", "ชารีฟ"])
    - Extracts title/metadata keywords (venues, universities, events, book/series names, main topics)
    - Resolves forgotten Islamic historical names/terms (e.g., "ผู้ที่อ้างตัวเป็นนบีหลังนบีเสีย" -> "มุซัยลิมะฮ์")
    - Generates likely Thai/Arabic transcript phrases including common auto-CC phonetic spellings
    - Returns a brief Thai explanation (ai_hint) for the user
    """
    fallback = {
        "speaker_keywords": [],
        "title_keywords": [query],
        "resolved_terms": [query],
        "search_phrases": [query],
        "hyde_quotes": [query],
        "refine_suggestions": [],
        "ai_hint": f"กำลังค้นหาคลิปและเนื้อหาที่เกี่ยวข้องกับ \"{query}\"",
    }
    if not api_key:
        return fallback

    prompt = f"""คุณคือผู้เชี่ยวชาญด้านอิสลามศึกษา ประวัติศาสตร์อิสลาม และระบบค้นหาคลิปและซับไตเติ้ล YouTube ภาษาไทย-อาหรับ
ผู้ใช้พิมพ์คำค้นหาแบบคร่าวๆ จากความทรงจำ (อาจตามหาคลิปจากชื่อวิทยากร/สถานที่/งานบรรยาย หรือตามหาเรื่องที่พูดในคลิป และผู้ใช้อาจจำรายละเอียดบางจุดคลาดเคลื่อน เช่น ตัวเลข สถานที่ วิทยาเขต ชื่อเฉพาะ หรือตัวอย่างประกอบ):
"{query}"

จงวิเคราะห์คำค้นหานี้แล้วตอบกลับเป็น JSON Object ที่มีโครงสร้างดังนี้เท่านั้น:
{{
  "speaker_keywords": ["ชื่ออาจารย์หรือวิทยากรทุกคนที่ผู้ใช้ระบุ (สั้นๆ เช่น 'อามีน', 'ชารีฟ', 'ยูนุส', 'ฟารีด') หรือ [] ถ้าไม่ได้ระบุ"],
  "title_keywords": [
    "คำสั้นๆ ที่น่าจะปรากฏในชื่อคลิป YouTube เช่น สถานที่/มหาวิทยาลัยทั้งชื่อย่อและชื่อเต็ม (เช่น 'ม.อ.', 'สงขลานครินทร์', 'PSU', 'ปัตตานี', 'หาดใหญ่', 'KMUTT'), ชื่องาน/ซีรีส์/หนังสือ, หรือหัวข้อหลัก สูงสุด 8 คำ"
  ],
  "resolved_terms": ["ชื่อเฉพาะ/คำศัพท์อิสลามที่ผู้ใช้กำลังนึกถึง ทั้งภาษาไทยและอาหรับ (สูงสุด 5 คำ)"],
  "search_phrases": [
    "คำหรือวลีสั้นๆ 1-2 คำ ที่น่าจะปรากฏจริงในซับไตเติ้ล โดยตัดตัวเลขหรือสถานที่ที่อาจจำผิดออก เน้นคำแก่นเรื่องและคำที่อาจารย์มักใช้พูดจริง (เช่น 'เขียนหนังสือ', 'เล่มจบ', 'ดอกเบี้ย', 'การเงิน', 'มุซัยลิมะฮ์') และหากผู้ใช้พิมพ์ชื่อหนังสือหรือศัพท์ภาษาอาหรับ (เช่น 'อัฎเฎาะบะกอตอัชชัรรอนี') ให้ใส่ทั้งคำสะกดไทยที่อาจเพี้ยนในซับไตเติ้ล (เช่น 'ตะบะกอต', 'ชัรรอนี', 'ชะรอนี') และหัวข้อหลักของหนังสือ/ผู้แต่งนั้นด้วย (เช่น 'หนังสือ', 'ซูฟี', 'ซูฟีย์', 'ตะเศาวุฟ') สูงสุด 10 วลี"
  ],
  "hyde_quotes": [
    "ประโยคภาษาพูดสมมติแบบที่อาจารย์น่าจะพูดจริงในคลิปบรรยาย (2-3 ประโยคคนละมุม) โดยตัดตัวเลขเป๊ะๆ หรือชื่อสถานที่ที่ผู้ใช้อาจจำผิดออก แล้วขยายแก่นเรื่อง/คำที่เกี่ยวข้อง (เช่น ถ้าผู้ใช้จำว่า '40 เล่ม ฟิกฮ์การเงิน บิตคอยน์' ให้แต่งประโยคภาษาพูดเช่น 'มีเชคผู้รู้ท่านหนึ่งเขียนหนังสือคนเดียวหลายสิบเล่มจบเรื่องดอกเบี้ยและการเงิน' และ 'เรื่องดอกเบี้ยและการเงินเป็นฟิตนะห์ที่ใหญ่หลวงมากในยุคปัจจุบัน')"
  ],
  "refine_suggestions": [
    "คำใบ้สั้นๆ 3-4 แง่มุมที่ต่างกัน (ไม่เกิน 4 คำต่ออัน) เพื่อช่วยผู้ใช้ทวนความจำว่าคลิปที่หาอยู่ในมุมไหน (เช่น ถ้าถามเรื่อง 'หนังสือแนวทางซูฟีย์' -> ['อัซซัมซะมีย์', 'อัชชัรรอนี / ตอริกัต', 'อิมามอัลฆอซาลี', 'ชิริก / ความงมงาย'])"
  ],
  "ai_hint": "สรุปสั้นๆ 1 ประโยคภาษาไทยว่า AI เข้าใจว่าผู้ใช้กำลังหาคลิปหรือเรื่องอะไร"
}}

กฎสำคัญ:
- ห้ามใส่คำกว้างๆ ลอยๆ เดี่ยวๆ เช่น 'อิสลาม', 'ศาสนา', 'อาจารย์', 'บรรยาย', 'พูดเรื่อง', 'จำได้ว่า', 'ผู้', 'คน', 'การ', 'ความ', 'เรื่อง', 'คลิป', 'วิดีโอ', 'หนังสือ', 'ตำรา', 'แนวทาง', 'หลักการ', 'ประวัติศาสตร์' เป็นคำเดี่ยวใน search_phrases เด็ดขาด! ถ้าจะใช้คำอย่าง 'หนังสือ' หรือ 'แนวทาง' ต้องจับคู่กับแก่นเรื่องเสมอ เช่น 'หนังสือ ซูฟี', 'แนวทาง ซูฟี', 'ตำรา ซูฟีย์'
- ห้ามแต่งเติมหัวข้อที่ผู้ใช้ไม่ได้ถาม (เช่น ถ้าผู้ใช้ถามเรื่อง 'ซูฟีย์' ห้ามเปลี่ยนไปเป็น 'การขัดเกลาจิตใจ/ตัซกียะฮ์' หรือ 'อะกีดะฮ์ทั่วไป') ให้ยึดติดกับแก่นเรื่องที่ผู้ใช้ถามจริงๆ เท่านั้น!
- สำคัญมาก: หากผู้ใช้ใช้ศัพท์อาหรับ/ฟิกฮ์/อะกีดะฮ์ (เช่น 'กิยาส', 'ตะเศาวุฟ', 'บิดอะฮ์', 'อิจญ์มาอ์', 'อิบนุตัยมียะฮ์') ให้แปลและใส่ **คำพูดภาษาไทยที่อาจารย์มักใช้จริง** ไว้ด้วยเสมอในทั้ง search_phrases และ hyde_quotes (เช่น 'กิยาส' -> 'เทียบเคียง', 'อิบนุตัยมียะฮ์' -> 'อิบนุตัยมียะฮ์' และ 'ชัยคุลอิสลาม', 'ดูเดือนในเดือนนอก' -> 'เดือนใน', 'เดือนนอก', 'เวลาละหมาด')
- ถ้าผู้ใช้ระบุสถานที่หรือมหาวิทยาลัย ให้ใส่ทั้งชื่อย่อและชื่อเต็ม/ชื่อภาษาอังกฤษใน title_keywords (เช่น 'ม.อ.ปัตตานี' -> ['ม.อ.', 'สงขลานครินทร์', 'PSU', 'ปัตตานี'])
- ใน hyde_quotes ให้เขียนเป็นภาษาพูดบรรยายศาสนาภาษาไทยที่เป็นธรรมชาติ 2-3 ประโยค ครอบคลุมทั้งแก่นเรื่องหลักและคำพ้อง/หัวข้อใกล้เคียง เพื่อให้ค้นหาด้วย Vector เจอแม้ผู้ใช้จำรายละเอียดปลีกย่อยผิด
- ตอบเป็น Raw JSON เท่านั้น ห้ามมีข้อความอื่น"""

    try:
        parsed = _gemini_json_call(prompt, api_key, timeout=10, temperature=0.25)
        if isinstance(parsed, dict):
            hyde = [str(x).strip() for x in parsed.get("hyde_quotes", []) if str(x).strip()][:3]
            return {
                "speaker_keywords": [str(x).strip() for x in parsed.get("speaker_keywords", []) if str(x).strip()],
                "title_keywords": [str(x).strip() for x in parsed.get("title_keywords", []) if str(x).strip()][:10],
                "resolved_terms": [str(x).strip() for x in parsed.get("resolved_terms", []) if str(x).strip()],
                "search_phrases": [str(x).strip() for x in parsed.get("search_phrases", []) if str(x).strip()],
                "hyde_quotes": hyde or [query],
                "refine_suggestions": [str(x).strip() for x in parsed.get("refine_suggestions", []) if str(x).strip()][:4],
                "ai_hint": str(parsed.get("ai_hint", "")).strip() or fallback["ai_hint"],
            }
    except Exception as e:
        logger.error(f"analyze_vague_query_ai failed: {e}")
    return fallback


def search_video_titles(
    video_meta_map: Dict[str, Dict[str, Any]],
    query: str,
    speaker_keywords: List[str] = None,
    title_keywords: List[str] = None,
    video_ids: List[str] = None,
    limit: int = 15,
) -> List[Dict[str, Any]]:
    """
    Search channel video titles/metadata directly so users can find specific videos
    by speakers, venues/universities, events, or title keywords even without transcript hits.
    """
    if not video_meta_map:
        return []

    def _clean_for_title(s: str) -> str:
        t = normalize_text(s)
        return re.sub(r"[\-_/|,()\[\]【】@\"'“”‘’]+", " ", t)

    def _compact(s: str) -> str:
        return re.sub(r"[\s\.]+", "", _clean_for_title(s))

    def _kw_matches_title(raw_kw: str, title_raw_lower: str, title_clean: str, title_compact: str) -> bool:
        kw_raw_lower = raw_kw.strip().lower()
        kw_compact = _compact(raw_kw)
        if not kw_compact or len(kw_compact) < 2:
            return False
        # Dotted abbreviations like "ม.อ." must match with the dot intact in the raw title
        # so they never falsely match substrings like "ความอ่อนแอ" or "เสงี่ยม อ.อามีน"
        if "." in kw_raw_lower:
            dotted_core = kw_raw_lower.strip(".")
            if dotted_core and dotted_core in title_raw_lower:
                return True
            return False
        # Short Latin abbreviations (e.g. "psu", "kmutt") -> word boundary match
        if kw_compact.isascii() and len(kw_compact) <= 5:
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw_compact)}(?![a-z0-9])", title_clean))
        # Short Thai terms (2-3 chars) -> require match in space-preserving cleaned title
        if len(kw_compact) <= 3:
            return kw_compact in title_clean
        return kw_compact in title_compact

    stop_words = {
        "อาจารย์", "อ", "ดร", "เชค", "บรรยาย", "คลิป", "วิดีโอ", "เรื่อง", "ที่", "กับ",
        "ของ", "และ", "ใน", "การ", "ความ", "จำได้ว่า", "อยากหา", "หาคลิป", "อิสลาม", "ศาสนา",
    }

    norm_speakers = []
    seen_sp = set()
    for s in (speaker_keywords or []):
        cs = _compact(s)
        if cs and len(cs) >= 2 and cs not in stop_words and cs not in seen_sp:
            seen_sp.add(cs)
            norm_speakers.append(s.strip())

    norm_title_kws = []
    seen_kw = set(seen_sp)
    for kw in (title_keywords or []):
        ck = _compact(kw)
        if ck and len(ck) >= 2 and ck not in stop_words and ck not in seen_kw:
            seen_kw.add(ck)
            norm_title_kws.append(kw.strip())

    # Also extract fallback tokens directly from the raw query in case AI didn't run or missed a word
    raw_compact = _compact(query)
    for tok in re.split(r"[\s,/|@]+", query.strip()):
        ct = _compact(tok)
        if len(ct) >= 2 and ct not in stop_words and ct not in seen_kw and len(norm_title_kws) < 12:
            seen_kw.add(ct)
            norm_title_kws.append(tok.strip())

    vid_set = set(video_ids) if video_ids else None
    scored = []

    for vid, meta in video_meta_map.items():
        if vid_set is not None and vid not in vid_set:
            continue
        title = meta.get("title") or ""
        desc = meta.get("description") or ""
        combined_meta = f"{title} {desc}".strip()
        if not combined_meta:
            continue
        title_raw_lower = combined_meta.lower()
        title_clean = _clean_for_title(combined_meta)
        title_compact = _compact(combined_meta)
        if not title_compact:
            continue

        matched_speakers = [sp for sp in norm_speakers if _kw_matches_title(sp, title_raw_lower, title_clean, title_compact)]
        matched_kws = [kw for kw in norm_title_kws if _kw_matches_title(kw, title_raw_lower, title_clean, title_compact)]
        exact_full = bool(raw_compact and len(raw_compact) >= 3 and raw_compact in title_compact)

        if not matched_speakers and not matched_kws and not exact_full:
            continue

        # Require meaningful specificity when only 1 speaker matched without any topic/venue keyword
        # unless user only asked for a single speaker or matched multiple speakers
        score = 0.0
        if exact_full:
            score += 95.0

        # Speaker scoring: huge boost when ALL mentioned speakers appear together in the title
        if norm_speakers:
            sp_ratio = len(matched_speakers) / len(norm_speakers)
            score += len(matched_speakers) * 24.0
            if len(norm_speakers) >= 2 and len(matched_speakers) == len(norm_speakers):
                score += 35.0  # Co-lecture match (e.g. both Amin AND Sharif)
            elif sp_ratio == 1.0 and matched_kws:
                score += 18.0

        # Title/venue/event/topic keyword scoring
        if matched_kws:
            score += min(60.0, len(matched_kws) * 22.0)
            if len(matched_kws) >= 2:
                score += 12.0

        # Cross-category bonus: both speaker AND venue/topic matched in title
        if matched_speakers and matched_kws:
            score += 20.0

        # Avoid flooding with generic single-speaker videos when user also specified a venue/topic
        if norm_title_kws and not matched_kws and len(matched_speakers) < max(2, len(norm_speakers)) and not exact_full:
            score *= 0.45

        if score >= 20.0:
            scored.append({
                "video_id": vid,
                "title": title,
                "thumbnail": meta.get("thumbnail") or f"https://img.youtube.com/vi/{vid}/mqdefault.jpg",
                "title_score": round(min(100.0, score), 1),
                "matched_speakers": matched_speakers,
                "matched_keywords": matched_kws,
                "all_speakers_matched": bool(norm_speakers and len(matched_speakers) == len(norm_speakers)),
            })

    scored.sort(key=lambda x: (-x["title_score"], -len(x["matched_speakers"]), -len(x["matched_keywords"])))
    return scored[:limit]


def split_thai_compound_query(query: str) -> List[str]:
    """
    Split unspaced Thai compound queries (e.g. 'หนังสือแนวทางซูฟีย์' -> ['หนังสือ', 'แนวทาง', 'ซูฟีย์'])
    using known Thai + Islamic root vocabulary so FTS5 & keyword search don't require exact contiguous phrasing.
    """
    q = (query or "").strip()
    if not q:
        return []

    # Longest-first vocabulary of common Thai & Islamic terms
    vocab = sorted(
        [
            "มหาวิทยาลัยสงขลานครินทร์", "อาบน้ำละหมาด", "การอาบน้ำละหมาด", "อัลกุรอาน", "กุรอาน",
            "ซุนนะฮ์", "ซุนนะห์", "ซุนนะ", "บิดอะฮ์", "บิดอะห์", "บิดอะ", "อะกีดะฮ์", "อะกีดะห์", "อะกีดะ",
            "เศาะหาบะฮ์", "ซอฮาบะฮ์", "ซอฮาบะห์", "ญะมาอะฮ์", "ญะมาอะห์", "ชะรีอะฮ์", "ชะรีอะห์",
            "ตะเศาวุฟ", "ตะซอวุฟ", "เตาฮีด", "ชิริก", "ชีอะฮ์", "ชีอะห์", "ชีอะ", "คอวาริจ",
            "อะชาอิเราะฮ์", "อะชาอิเราะห์", "มาตุรีดียะฮ์", "มุอ์ตะซิละฮ์", "อิควาน", "สลัฟ", "ซะละฟี", "ซาลาฟี",
            "ซูฟีย์", "ซูฟี", "ตอริกัต", "ฏอรีเกาะฮ์", "ฟิกฮ์", "ฟิกห์", "หะดีษ", "ฮะดีษ", "หะดีส",
            "ตัฟซีร", "ตัฟสีร", "ดุอาอ์", "ดุอา", "ละหมาด", "ถือศีลอด", "ซะกาต", "ฮัจญ์", "อุมเราะฮ์",
            "นิกาหฺ", "นิกะฮ์", "แต่งงาน", "หย่าร้าง", "มรดก", "ดอกเบี้ย", "ริบา", "การเงิน", "ธุรกิจ",
            "กิยามะฮ์", "วันกิยามะฮ์", "สวรรค์", "นรก", "กุโบร์", "ญิน", "ชัยฏอน", "ไสยศาสตร์", "ตะกรุด",
            "หนังสือ", "ตำรา", "กิตาบ", "แนวทาง", "หลักการ", "หลักศรัทธา", "ความศรัทธา", "อีหม่าน", "อิสลาม",
            "ความหลงผิด", "หลงผิด", "ตักฟีร", "ฮุก่ม", "ฟัตวา", "อุละมาอ์", "อุลามาอ์", "ปราชญ์", "อิมาม",
            "ชัยค์", "เชค", "อาจารย์", "อามีน", "ชารีฟ", "นบี", "เราะซูล", "รอซูล", "อัลลอฮ์", "อัลลอฮ",
            "ประวัติศาสตร์", "สงคราม", "การเมือง", "รัฐศาสตร์", "เยาวชน", "นักศึกษา", "ครอบครัว", "มารยาท",
            "มุนาฟิก", "กาเฟร", "มุสลิม", "ผู้ศรัทธา", "บรรยาย", "อธิบาย", "ตอบโต้", "วิจารณ์", "รีวิว",
        ],
        key=len,
        reverse=True,
    )

    tokens = []
    for part in re.split(r"\s+", q):
        if not part:
            continue
        i = 0
        n = len(part)
        buf = ""
        while i < n:
            matched = None
            for w in vocab:
                if part.startswith(w, i):
                    matched = w
                    break
            if matched:
                if buf.strip():
                    tokens.append(buf.strip())
                    buf = ""
                tokens.append(matched)
                i += len(matched)
            else:
                buf += part[i]
                i += 1
        if buf.strip():
            tokens.append(buf.strip())

    # Deduplicate while preserving order; drop single-char noise
    out = []
    seen = set()
    for t in tokens:
        if len(t) >= 2 and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def recommend_search_mode(query: str, current_mode: str, result_count: int) -> Dict[str, Optional[str]]:
    """
    Analyze the query shape/intent (zero-latency rule-based) to recommend the best
    fallback search mode when the current mode returns 0 (or too few) results.
    Returns {"suggested_mode": "exact"|"smart"|"ai"|None, "suggested_reason": str|None}.
    """
    q = (query or "").strip()
    mode = (current_mode or "exact").lower()
    if not q or result_count > 0:
        return {"suggested_mode": None, "suggested_reason": None}

    q_lower = q.lower()
    words = [w for w in re.split(r"\s+", q) if w]

    # Signals that the user is describing a video/memory/story rather than a short topic keyword
    speaker_signals = ("อาจารย์", "อ.", "เชค", "ดร.", "วิทยากร", "บรรยายคู่", "คู่กับ", "บรรยายกับ", "พูดกับ")
    venue_signals = ("ม.อ.", "มหาวิทยาลัย", "มัสยิด", "ปัตตานี", "หาดใหญ่", "วิทยาเขต", "kmutt", "psu", " ณ ", " ที่ ")
    memory_signals = (
        "จำได้ว่า", "จำได้คร่าว", "คลิปไหน", "ตอนไหน", "วิดีโอไหน", "บรรยายของ", "บรรยายเรื่อง",
        "เรื่องที่", "ผู้ที่", "คนที่", "เคยพูด", "พูดถึง", "เล่าเรื่อง", "ทำไม", "ยังไง", "อย่างไร", "คืออะไร",
    )

    has_speaker = any(sig in q_lower for sig in speaker_signals)
    has_venue = any(sig in q_lower for sig in venue_signals) or bool(re.search(r"ที่[\u0e00-\u0e7f]+", q))
    has_memory = any(sig in q_lower for sig in memory_signals)
    is_long_sentence = len(q) >= 24 or len(words) >= 4

    needs_ai = has_speaker or has_venue or has_memory or is_long_sentence

    if mode == "exact":
        if needs_ai:
            if has_speaker or has_venue:
                reason = "คำค้นหานี้ระบุวิทยากร/สถานที่หรือลักษณะคลิป แนะนำให้ลองค้นในโหมด \"จำได้คร่าวๆ (AI)\""
            else:
                reason = "คำค้นหานี้เป็นประโยคบรรยายหรือเล่าความทรงจำ แนะนำให้ลองค้นในโหมด \"จำได้คร่าวๆ (AI)\""
            return {"suggested_mode": "ai", "suggested_reason": reason}
        return {
            "suggested_mode": "smart",
            "suggested_reason": "คำค้นหานี้เป็นคำหรือหัวข้อสั้นๆ แนะนำให้ลองค้นแบบ \"จำหัวข้อได้ / รวมคำพ้อง\" เพื่อหาคำสะกดหรือความหมายใกล้เคียง",
        }

    if mode == "smart":
        return {
            "suggested_mode": "ai",
            "suggested_reason": "ยังไม่พบในโหมดนี้ แนะนำให้ลองค้นในโหมด \"จำได้คร่าวๆ (AI)\" เพื่อให้ AI ช่วยวิเคราะห์ชื่อคลิปและเนื้อหา",
        }

    # mode == "ai" with 0 results
    if not needs_ai and len(q) <= 20:
        return {
            "suggested_mode": "smart",
            "suggested_reason": "คำค้นหานี้เป็นคำสั้นๆ ลองค้นในโหมด \"จำหัวข้อได้ / รวมคำพ้อง\" หรือพิมพ์สั้นลงอีกเล็กน้อย",
        }
    return {"suggested_mode": None, "suggested_reason": None}


def rerank_candidates_ai(query: str, candidates: List[Dict[str, Any]], api_key: str, context_map: Dict[tuple, str] = None) -> Dict[str, Dict[str, Any]]:
    """
    Use Gemini to verify and rerank top candidate videos against the user's vague description.
    Evaluates BOTH video title/speaker/venue/event matches AND surrounding ±35s transcript context.
    Returns a map: video_id -> {"relevance": 0..100, "reason": "short Thai reason"}.
    """
    if not api_key or not candidates:
        return {}

    summary_lines = []
    for c in candidates[:18]:
        vid = c["video_id"]
        title = c.get("title") or vid
        snip_parts = []
        for m in c.get("matches", [])[:3]:
            ctx_txt = (context_map or {}).get((vid, m.get("start"))) or m.get("text", "")
            snip_parts.append(f"[{m.get('timestamp', '')}] {ctx_txt[:360]}")
        snippets = " | ".join(snip_parts) if snip_parts else "(ค้นเจอจากชื่อคลิป/วิทยากร/สถานที่ ไม่มีจุดสคริปต์เฉพาะ)"
        matched_terms = c.get("matched_title_terms") or []
        title_note = f" | title_hits: {', '.join(matched_terms)}" if matched_terms else ""
        desc_snip = (c.get("description") or "")[:140]
        desc_note = f" | info: {desc_snip}" if desc_snip else ""
        summary_lines.append(f"- id: {vid} | title: {title}{desc_note}{title_note} | snippets: {snippets}")

    prompt = f"""ผู้ใช้กำลังตามหาคลิปวิดีโอจากความทรงจำคร่าวๆ นี้:
"{query}"

นี่คือรายการคลิปที่ระบบค้นหามาได้ ทั้งจากชื่อคลิป/วิทยากร/สถานที่ และจากข้อความในสคริปต์:
{chr(10).join(summary_lines)}

กฎการคัดเลือกสำคัญ:
- ผู้ใช้อาจกำลังหา "ตัวคลิปวิดีโอ" จากชื่อวิทยากร (เช่น บรรยายร่วมกัน 2 ท่าน), สถานที่/มหาวิทยาลัย/งานบรรยาย, หรือชื่อเรื่อง แม้ไม่มี snippets สคริปต์ก็ให้คัดเลือกและให้คะแนนสูงได้ถ้าชื่อคลิป/วิทยากร/สถานที่ตรงหรือใกล้เคียงมาก
- ผู้ใช้อาจจำรายละเอียดปลีกย่อยคลาดเคลื่อนได้ (เช่น จำวิทยาเขตผิดจาก ม.อ.หาดใหญ่ เป็น ม.อ.ปัตตานี, จำตัวเลขผิดจาก 22 เล่มเป็น 40 เล่ม, หรือจำสถานที่/หัวข้อใกล้เคียง)
- ให้โฟกัสที่ "ตัวคลิป/วิทยากร/สถานที่/แก่นเรื่อง" ที่ตรงกับความทรงจำของผู้ใช้มากที่สุด และถ้าในคลิปมีรายละเอียดต่างจากที่ผู้ใช้จำ (เช่น เป็น ม.อ.หาดใหญ่ หรือเป็น @KMUTT แทน ม.อ.ปัตตานี) ให้ระบุบอกอย่างชัดเจนใน reason
- ข้อห้ามสำคัญ:
  1. ห้ามให้คะแนนสูง (>65) กับคลิปที่พูดถึง "แนวทางหรือกลุ่มอื่น" แทนแก่นเรื่องหลักที่ผู้ใช้ถาม (เช่น ถ้าผู้ใช้ถามเรื่อง "ซูฟีย์/ตะเศาวุฟ" ห้ามดันคลิปที่สอนเรื่อง "ซะละฟีย์/ชีอะฮ์/อิควาน" ขึ้นมาเป็นอันดับ 1 เพียงเพราะตรงชื่อวิทยากรหรือคำว่า "หนังสือ" — คลิปอันดับต้นๆ ต้องมีคำหรือเนื้อหาเกี่ยวกับแก่นเรื่องหลักนั้นจริงๆ ใน snippets!)
  2. ห้ามเปลี่ยนหรือลดความเฉพาะเจาะจงของแก่นคำถามใน reason (เช่น ห้ามเปลี่ยนคำว่า "แนวทางของซูฟีย์" เป็น "แนวทางศาสนา")
  3. ให้คะแนนสูงกว่าชัดเจนแก่คลิปที่ประเด็นสำคัญทั้งสองอย่าง (เช่น "แนะนำหนังสือ" + "ซูฟีย์") อยู่ใกล้กันในเวลาเดียวกัน/ย่อหน้าเดียวกัน และลดคะแนนคลิปที่คำค้นอยู่ห่างกันคนละช่วงเวลา (> 5 นาที)
- คัดเลือกและให้คะแนนเฉพาะคลิปที่เกี่ยวข้อง (0-100 คะแนน) พร้อมอธิบายสั้นๆ 1 ประโยคว่าตรงกับที่หาอย่างไร

ตอบเป็น JSON Array เท่านั้น:
[
  {{"video_id": "...", "relevance": 95, "reason": "อธิบายสั้นๆ ภาษาไทยว่าคลิปนี้ตรงกับที่หาอย่างไร (จากชื่อคลิป/วิทยากร/สถานที่ หรือเนื้อหาที่พูด)"}}
]
เรียงจากคะแนนมากไปน้อย ตัดคลิปที่ไม่เกี่ยวออก (คะแนนต่ำกว่า 40 ไม่ต้องส่งกลับมา)"""

    try:
        items = _gemini_json_call(prompt, api_key, timeout=12, temperature=0.1)
        if isinstance(items, list):
            out = {}
            for it in items:
                vid = it.get("video_id")
                if vid:
                    out[vid] = {
                        "relevance": float(it.get("relevance", 70)),
                        "reason": str(it.get("reason", "")).strip(),
                    }
            return out
    except Exception as e:
        logger.error(f"rerank_candidates_ai failed: {e}")
    return {}

def check_and_convert_milliseconds(transcript: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Detects if the transcript segment timestamps are in milliseconds and converts them to seconds.
    Also validates None/NaN/Null values to prevent crashes.
    """
    if not transcript:
        return transcript

    is_ms = False
    starts = []
    durations = []
    
    for item in transcript:
        try:
            start_val = item.get("start")
            if start_val is not None:
                starts.append(float(start_val))
        except (ValueError, TypeError):
            pass
        try:
            dur_val = item.get("duration")
            if dur_val is not None:
                durations.append(float(dur_val))
        except (ValueError, TypeError):
            pass

    if starts:
        max_start = max(starts)
        if max_start > 86400:  # More than 24 hours
            is_ms = True
        
    if durations and not is_ms:
        max_duration = max(durations)
        if max_duration > 120:  # Subtitle segment longer than 2 minutes
            is_ms = True

    # Fallback to check if any of the first 10 items have starts > 1000
    if not is_ms and starts:
        for val in starts[:10]:
            if val > 1000:
                is_ms = True
                break

    for item in transcript:
        try:
            start_val = item.get("start")
            start = float(start_val) if start_val is not None else 0.0
            if start != start:  # NaN check
                start = 0.0
        except (ValueError, TypeError):
            start = 0.0

        try:
            dur_val = item.get("duration")
            duration = float(dur_val) if dur_val is not None else 0.0
            if duration != duration:  # NaN check
                duration = 0.0
        except (ValueError, TypeError):
            duration = 0.0

        if is_ms:
            start = start / 1000.0
            duration = duration / 1000.0

        item["start"] = round(start, 2)
        item["duration"] = round(duration, 2)

    return transcript

def search_transcript(transcript: List[Dict[str, Any]], query: Any, threshold: float = 80.0) -> List[Dict[str, Any]]:
    """
    Searches the transcript for the given query (string or list of query terms).
    Supports Exact Match, Partial Match, and Fuzzy Match.
    """
    if not query or not transcript:
        return []

    if isinstance(query, str):
        query_terms = [query]
    else:
        query_terms = query

    # Ensure transcript timestamps are in seconds and validated
    transcript = check_and_convert_milliseconds(transcript)
    results = []

    for i, item in enumerate(transcript):
        original_text = item.get("text", "")
        # Use precomputed norm_text if available, else compute on the fly
        norm_text = item.get("norm_text")
        if not norm_text:
            norm_text = normalize_text(original_text)
            
        if not norm_text:
            continue
            
        # To catch phrases split across subtitle lines, combine with next line
        next_text = ""
        if i + 1 < len(transcript):
            next_item = transcript[i+1]
            next_text = next_item.get("norm_text") or normalize_text(next_item.get("text", ""))
                
        searchable_text = norm_text + " " + next_text
            
        is_match = False
        match_type = None
        score = 0.0

        for q_term in query_terms:
            norm_query = normalize_text(q_term)
            if not norm_query:
                continue

            # Prevent matching very short subtitle segments (like "ฮ") against long queries
            if len(searchable_text) < len(norm_query) * 0.6:
                continue

            # 1. Exact Match / Substring Match (Case-Insensitive normalized)
            if norm_query in searchable_text:
                is_match = True
                match_type = "exact" if norm_query == norm_text else "partial"
                score = 100.0
                break
            else:
                # 2. Fuzzy Match using partial ratio
                term_score = fuzz.partial_ratio(norm_query, searchable_text)
                if term_score >= threshold:
                    is_match = True
                    match_type = "fuzzy"
                    score = term_score
                    break

        if is_match:
            start_time = item["start"]
            duration = item["duration"]
            results.append({
                "text": original_text,
                "start": start_time,
                "end": round(start_time + duration, 2),
                "timestamp": format_timestamp(start_time),
                "score": round(score, 1),
                "match_type": match_type
            })

    return results

def format_timestamp(seconds: float) -> str:
    """Formats seconds into HH:MM:SS or MM:SS."""
    seconds_int = int(round(seconds))
    hours = seconds_int // 3600
    minutes = (seconds_int % 3600) // 60
    secs = seconds_int % 60
    
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"
