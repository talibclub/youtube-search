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
    
    # Strip silent ending consonants representing Arabic breath (หฺ, ฮฺ, ห์, ฮ์) before stripping tone/silent marks:
    text = re.sub(r"[หฮ][์ฺ]", "", text)
    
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
    seen_norm = {normalize_text(r) for r in results if normalize_text(r)}

    for key, synonyms in ISLAMIC_SYNONYMS.items():
        syn_norms = {normalize_text(s) for s in synonyms if normalize_text(s)}
        if norm_q in syn_norms or norm_q == normalize_text(key):
            for s in synonyms:
                if not include_english and re.fullmatch(r"[a-zA-Z0-9\s\-]+", s):
                    continue
                sn = normalize_text(s)
                if sn and sn not in seen_norm:
                    seen_norm.add(sn)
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
    - Extracts speaker name(s) if mentioned (e.g., "อาจารย์อามีน" -> ["อามีน"])
    - Resolves forgotten Islamic historical names/terms (e.g., "ผู้ที่อ้างตัวเป็นนบีหลังนบีเสีย" -> "มุซัยลิมะฮ์")
    - Generates likely Thai/Arabic transcript phrases including common auto-CC phonetic spellings
    - Returns a brief Thai explanation (ai_hint) for the user
    """
    fallback = {
        "speaker_keywords": [],
        "resolved_terms": [query],
        "search_phrases": [query],
        "hyde_quotes": [query],
        "ai_hint": f"กำลังค้นหาเนื้อหาที่เกี่ยวข้องกับ \"{query}\"",
    }
    if not api_key:
        return fallback

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    prompt = f"""คุณคือผู้เชี่ยวชาญด้านอิสลามศึกษา ประวัติศาสตร์อิสลาม และระบบค้นหาซับไตเติ้ล YouTube ภาษาไทย-อาหรับ
ผู้ใช้พิมพ์คำค้นหาแบบคร่าวๆ จากความทรงจำ (ผู้ใช้อาจจำรายละเอียดบางจุดคลาดเคลื่อน เช่น ตัวเลข สถานที่ ชื่อเฉพาะ หรือตัวอย่างประกอบ):
"{query}"

จงวิเคราะห์คำค้นหานี้แล้วตอบกลับเป็น JSON Object ที่มีโครงสร้างดังนี้เท่านั้น:
{{
  "speaker_keywords": ["ชื่ออาจารย์หรือวิทยากรที่ผู้ใช้ระบุ (สั้นๆ เช่น 'อามีน', 'ชารีฟ', 'ยูนุส') หรือ [] ถ้าไม่ได้ระบุ"],
  "resolved_terms": ["ชื่อเฉพาะ/คำศัพท์อิสลามที่ผู้ใช้กำลังนึกถึง ทั้งภาษาไทยและอาหรับ (สูงสุด 5 คำ)"],
  "search_phrases": [
    "คำหรือวลีสั้นๆ 1-2 คำ ที่น่าจะปรากฏจริงในซับไตเติ้ล โดยตัดตัวเลขหรือสถานที่ที่อาจจำผิดออก เน้นคำแก่นเรื่องและคำที่อาจารย์มักใช้พูดจริง (เช่น 'เขียนหนังสือ', 'เล่มจบ', 'ดอกเบี้ย', 'การเงิน', 'มุซัยลิมะฮ์') สูงสุด 10 วลี"
  ],
  "hyde_quotes": [
    "ประโยคภาษาพูดสมมติแบบที่อาจารย์น่าจะพูดจริงในคลิปบรรยาย (2-3 ประโยคคนละมุม) โดยตัดตัวเลขเป๊ะๆ หรือชื่อสถานที่ที่ผู้ใช้อาจจำผิดออก แล้วขยายแก่นเรื่อง/คำที่เกี่ยวข้อง (เช่น ถ้าผู้ใช้จำว่า '40 เล่ม ฟิกฮ์การเงิน บิตคอยน์' ให้แต่งประโยคภาษาพูดเช่น 'มีเชคผู้รู้ท่านหนึ่งเขียนหนังสือคนเดียวหลายสิบเล่มจบเรื่องดอกเบี้ยและการเงิน' และ 'เรื่องดอกเบี้ยและการเงินเป็นฟิตนะห์ที่ใหญ่หลวงมากในยุคปัจจุบัน')"
  ],
  "ai_hint": "สรุปสั้นๆ 1 ประโยคภาษาไทยว่า AI เข้าใจว่าผู้ใช้กำลังหาเรื่องอะไร"
}}

กฎสำคัญ:
- ห้ามใส่คำกว้างๆ ลอยๆ เช่น 'อิสลาม', 'ศาสนา', 'อาจารย์', 'พูดเรื่อง', 'จำได้ว่า', 'ผู้', 'คน', 'การ', 'ความ', 'เรื่อง' ใน search_phrases
- ใน hyde_quotes ให้เขียนเป็นภาษาพูดบรรยายศาสนาภาษาไทยที่เป็นธรรมชาติ 2-3 ประโยค ครอบคลุมทั้งแก่นเรื่องหลักและคำพ้อง/หัวข้อใกล้เคียง (เช่น การเงิน <-> ดอกเบี้ย/ธุรกิจ) เพื่อให้ค้นหาด้วย Vector เจอแม้ผู้ใช้จำรายละเอียดปลีกย่อยผิด
- ตอบเป็น Raw JSON เท่านั้น ห้ามมีข้อความอื่น"""

    try:
        parsed = _gemini_json_call(prompt, api_key, timeout=10, temperature=0.25)
        if isinstance(parsed, dict):
            hyde = [str(x).strip() for x in parsed.get("hyde_quotes", []) if str(x).strip()][:3]
            return {
                "speaker_keywords": [str(x).strip() for x in parsed.get("speaker_keywords", []) if str(x).strip()],
                "resolved_terms": [str(x).strip() for x in parsed.get("resolved_terms", []) if str(x).strip()],
                "search_phrases": [str(x).strip() for x in parsed.get("search_phrases", []) if str(x).strip()],
                "hyde_quotes": hyde or [query],
                "ai_hint": str(parsed.get("ai_hint", "")).strip() or fallback["ai_hint"],
            }
    except Exception as e:
        logger.error(f"analyze_vague_query_ai failed: {e}")
    return fallback


def rerank_candidates_ai(query: str, candidates: List[Dict[str, Any]], api_key: str, context_map: Dict[tuple, str] = None) -> Dict[str, Dict[str, Any]]:
    """
    Use Gemini to verify and rerank top candidate videos against the user's vague description.
    Uses surrounding ±35s context when provided so multi-sentence stories are recognized accurately.
    Returns a map: video_id -> {"relevance": 0..100, "reason": "short Thai reason"}.
    """
    if not api_key or not candidates:
        return {}

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    summary_lines = []
    for c in candidates[:15]:
        vid = c["video_id"]
        title = c.get("title") or vid
        snip_parts = []
        for m in c.get("matches", [])[:2]:
            ctx_txt = (context_map or {}).get((vid, m.get("start"))) or m.get("text", "")
            snip_parts.append(f"[{m.get('timestamp', '')}] {ctx_txt[:320]}")
        snippets = " | ".join(snip_parts)
        summary_lines.append(f"- id: {vid} | title: {title} | snippets: {snippets}")

    prompt = f"""ผู้ใช้กำลังตามหาคลิปวิดีโอจากความทรงจำคร่าวๆ นี้:
"{query}"

นี่คือรายการคลิปที่ระบบค้นหามาได้พร้อมข้อความรอบๆ จุดที่พบ:
{chr(10).join(summary_lines)}

กฎการคัดเลือกสำคัญ:
- ผู้ใช้อาจจำรายละเอียดปลีกย่อยคลาดเคลื่อนได้ (เช่น จำตัวเลขผิดจาก 22 เล่มเป็น 40 เล่ม, จำสถานที่ผิด, หรือจำชื่อหัวข้อใกล้เคียงเช่น บิตคอยน์ vs ดอกเบี้ย/การเงิน)
- ให้โฟกัสที่ "แก่นเรื่อง / เหตุการณ์ / เนื้อหาหลัก" ที่ตรงกับความทรงจำของผู้ใช้ แม้รายละเอียดบางจุดจะต่างจากที่ผู้ใช้จำ
- คัดเลือกและให้คะแนนเฉพาะคลิปที่เกี่ยวข้อง (0-100 คะแนน) พร้อมอธิบายสั้นๆ 1 ประโยคว่าตรงประเด็นอย่างไร (ถ้ารายละเอียดในคลิปต่างจากที่ผู้ใช้จำ เช่น 22 เล่มแทน 40 เล่ม ให้ระบุด้วย)

ตอบเป็น JSON Array เท่านั้น:
[
  {{"video_id": "...", "relevance": 95, "reason": "อธิบายสั้นๆ ภาษาไทยว่าคลิปนี้พูดถึงเรื่องที่หาอย่างไร"}}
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
