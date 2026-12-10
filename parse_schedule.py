import base64
import json
import os
import re
from datetime import datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import fitz
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

SCHEDULE_PAGE_URL = "https://patt.karelia.ru/students/schedule/"
TARGET_GROUP = "2МЭ"
OUTPUT_PATH = "docs/schedule.json"


def resolve_pdf_from_viewer(viewer_url: str, headers: dict) -> str:
    if ".pdf" in viewer_url.lower():
        return viewer_url

    resp = requests.get(viewer_url, headers=headers, timeout=30)
    resp.raise_for_status()

    m = re.search(r"https?://[^\s\"'<>]+\.pdf|/[^\s\"'<>]+\.pdf", resp.text, flags=re.IGNORECASE)
    if m:
        return urljoin(resp.url, m.group(0))

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup.find_all(["a", "iframe", "embed", "object"]):
        for attr in ("href", "src", "data-src", "data-url"):
            val = tag.get(attr)
            if val and ".pdf" in str(val).lower():
                return urljoin(resp.url, str(val))

    raise RuntimeError(f"Не удалось извлечь прямой PDF из просмотрщика: {viewer_url}")


def find_building3_pdf_url() -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": SCHEDULE_PAGE_URL,
    }
    resp = requests.get(SCHEDULE_PAGE_URL, headers=headers, timeout=30)
    html = resp.text
    print("Status:", resp.status_code, "Final URL:", resp.url, "Length:", len(html))
    print("Содержит 'pdf.viewer':", "pdf.viewer" in html)
    print("Содержит '3 корпус' или 'корпус № 3':", ("3 корпус" in html.lower() or "корпус № 3" in html.lower()))
    print("Начало HTML:\n", html[:1200])

    # Пробуем вытащить любой pdf.viewer или .pdf прямо регуляркой из сырого HTML
    matches = re.findall(
        r"/simai\.data/modal/pdf\.viewer\.php\?[^\"'\s<>]+|https?://[^\"'\s<>]+\.pdf|/upload/[^\"'\s<>]+\.pdf",
        html,
        flags=re.IGNORECASE,
    )
    print("Совпадений в сыром HTML:", len(matches))
    for m in matches[:20]:
        print(" -", m)

    if matches:
        chosen = urljoin(resp.url, matches[0])
        return resolve_pdf_from_viewer(chosen, headers)

    raise RuntimeError("Сайт вернул HTML без ссылок на расписание.")


def normalize_time_range(raw: str) -> str | None:
    cleaned = raw.replace(".", ":").replace("–", "-").replace("—", "-")
    m = re.search(r"(\d{1,2}:\d{2})\s*[- ]?\s*(\d{1,2}:\d{2})", cleaned)
    if not m:
        return None

    def pad(t: str) -> str:
        h, mins = t.split(":")
        return f"{int(h):02d}:{mins}"

    return f"{pad(m.group(1))}-{pad(m.group(2))}"


def parse_bells_from_text(text: str) -> dict[str, str]:
    bells: dict[str, str] = {}
    cleaned = re.sub(r"[ \t]+", " ", text)
    for m in re.finditer(
        r"([1-8])\s*пара[^0-9\n]{0,20}(\d{1,2}[.:]\d{2}\s*[-–— ]?\s*\d{1,2}[.:]\d{2})",
        cleaned,
        flags=re.IGNORECASE,
    ):
        num = m.group(1)
        rng = normalize_time_range(m.group(2))
        if rng:
            bells[num] = rng
    return bells


def extract_day_and_date(text: str) -> str:
    days = re.findall(
        r"\b(ПОНЕДЕЛЬНИК|ВТОРНИК|СРЕДА|ЧЕТВЕРГ|ПЯТНИЦА|СУББОТА)\b",
        text,
        flags=re.IGNORECASE,
    )
    dates = re.findall(r"\b\d{2}\.\d{2}(?:\.\d{4})?\b", text)
    parts = []
    if dates:
        parts.append(dates[-1])
    if days:
        parts.append(days[0].upper())
    return " ".join(parts)


def parse_group_from_text(text: str, target_group: str) -> list[dict]:
    pattern = re.compile(r"\b2\s*МЭ\b", flags=re.IGNORECASE)
    match = pattern.search(text)
    if not match:
        return []

    chunk = text[match.start() : match.start() + 1400]
    stop = re.search(
        r"\b(?:[1-4]\s*(?:TM|ТМ|ЭЛ|ЭСИР|МЭ|OHC|ККМ)|Утверждаю)\b",
        chunk[10:],
        flags=re.IGNORECASE,
    )
    if stop:
        chunk = chunk[: 10 + stop.start()]

    lines = [re.sub(r"\s+", " ", ln).strip() for ln in chunk.splitlines() if ln.strip()]
    lessons = []
    for p in range(1, 7):
        lessons.append({"pair": p, "subject": "", "teacher": "", "room": ""})

    current_pair = None
    for ln in lines:
        if re.fullmatch(r"[1-6]\.?", ln):
            current_pair = int(ln.rstrip("."))
            continue
        if current_pair is not None:
            room_m = re.fullmatch(r"(?:\d{2,3}[Лл]?|Спортзал|Акт\.?\s*зал)", ln, flags=re.IGNORECASE)
            teacher_m = re.fullmatch(r"[А-ЯЁA-Z][а-яёa-z]+\s+[А-ЯЁA-Z]\.[А-ЯЁA-Z]\.?", ln)
            item = lessons[current_pair - 1]
            if room_m and not item["room"]:
                item["room"] = ln
            elif teacher_m and not item["teacher"]:
                item["teacher"] = ln
            elif ln.lower() == "нет" and not item["subject"]:
                item["subject"] = "Нет пары"
            else:
                item["subject"] = (item["subject"] + " " + ln).strip()

    result = []
    for item in lessons:
        if item["subject"] or item["teacher"] or item["room"]:
            if not item["subject"]:
                item["subject"] = "Нет пары"
            result.append(item)
    return result


def extract_pdf_text(pdf_bytes: bytes) -> str:
    tmp_file = "/tmp/schedule.pdf"
    with open(tmp_file, "wb") as f:
        f.write(pdf_bytes)
    reader = PdfReader(tmp_file)
    return "\n".join((page.extract_text() or "") for page in reader.pages).strip()


def parse_with_gemini_vision(pdf_bytes: bytes, target_group: str) -> dict:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Нужен Vision-разбор, но GEMINI_API_KEY не задан в Secrets репозитория.")

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    parts = [
        {
            "text": (
                f"Извлеки из этого PDF расписания для 3 корпуса данные в строгом JSON.\n"
                f"1) 'date_or_day': дата и/или день недели.\n"
                f"2) 'bells': объект {{'1': '08:30-09:50', ...}} по расписанию звонков.\n"
                f"3) 'lessons': массив пар для группы '{target_group}' "
                f"(элемент: {{'pair': 1, 'subject': '...', 'teacher': '...', 'room': '...'}}; "
                f"если пары нет — subject: 'Нет пары').\n"
                f"Отвечай ТОЛЬКО валидным JSON."
            )
        }
    ]

    for page in doc:
        pix = page.get_pixmap(dpi=180)
        b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        parts.append({"inline_data": {"mime_type": "image/png", "data": b64}})

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    r = requests.post(url, json=payload, timeout=90)
    r.raise_for_status()
    raw_text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(raw_text)


def main() -> None:
    pdf_url = find_building3_pdf_url()
    pdf_resp = requests.get(pdf_url, timeout=30)
    pdf_resp.raise_for_status()
    pdf_bytes = pdf_resp.content

    text = extract_pdf_text(pdf_bytes)
    bells = parse_bells_from_text(text)
    lessons = parse_group_from_text(text, TARGET_GROUP)

    if len(text) < 80 or not bells or not lessons:
        data = parse_with_gemini_vision(pdf_bytes, TARGET_GROUP)
    else:
        data = {
            "date_or_day": extract_day_and_date(text),
            "bells": bells,
            "lessons": lessons,
            "parser_mode": "text",
        }

    data["source_pdf"] = pdf_url
    data["group"] = TARGET_GROUP
    data["updated_at_msk"] = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d %H:%M:%S")

    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
