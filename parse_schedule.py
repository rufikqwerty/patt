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
from playwright.sync_api import sync_playwright
from pypdf import PdfReader

SCHEDULE_PAGE_URL = "https://patt.karelia.ru/students/schedule/"
TARGET_GROUP = "2МЭ"
OUTPUT_PATH = "docs/schedule.json"
DEFAULT_GEMINI_API_KEY = ""


def get_gemini_api_key() -> str:
    env_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key
    return DEFAULT_GEMINI_API_KEY.strip()


def fetch_rendered_page() -> tuple[str, dict[str, str], str]:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            locale="ru-RU",
        )
        page = context.new_page()
        page.goto(SCHEDULE_PAGE_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass

        html = page.content()
        final_url = page.url
        cookies = {c["name"]: c["value"] for c in context.cookies()}
        browser.close()
    return html, cookies, final_url


def resolve_pdf_from_viewer(viewer_url: str, cookies: dict[str, str]) -> str:
    if ".pdf" in viewer_url.lower():
        return viewer_url

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": SCHEDULE_PAGE_URL,
    }
    resp = requests.get(viewer_url, headers=headers, cookies=cookies, timeout=30)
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


def find_building3_pdf_url(cookies_out: dict[str, str]) -> str:
    html, cookies, final_url = fetch_rendered_page()
    cookies_out.clear()
    cookies_out.update(cookies)

    print("Final URL:", final_url, "| HTML length:", len(html))
    soup = BeautifulSoup(html, "html.parser")

    candidates = []
    for heading in soup.find_all(["h1", "h2", "h3", "h4"]):
        h_text = " ".join(heading.get_text(" ", strip=True).split()).lower()
        if "учебный корпус № 3" in h_text or "корпус № 3" in h_text or "ленинградская, 11" in h_text:
            container = heading.find_parent("div", class_=re.compile(r"\brow\b")) or heading.parent
            if not container:
                continue
            for a in container.find_all("a", attrs={"sf-src": True}):
                sf_src = a.get("sf-src", "").strip()
                label = " ".join(a.get_text(" ", strip=True).split())
                if sf_src:
                    candidates.append((label, urljoin(final_url, sf_src)))

    if not candidates:
        for a in soup.find_all("a", attrs={"sf-src": True}):
            sf_src = a.get("sf-src", "").strip()
            label = " ".join(a.get_text(" ", strip=True).split())
            if sf_src:
                candidates.append((label, urljoin(final_url, sf_src)))

    print("Найдено ссылок sf-src:", len(candidates))
    for label, u in candidates:
        print(f" - '{label}' -> {u}")

    if not candidates:
        raise RuntimeError("После рендера страницы ссылки sf-src не найдены.")

    chosen_label, chosen_viewer_url = candidates[0]
    for label, u in candidates:
        if "измен" in label.lower() or "распис" in label.lower():
            chosen_label, chosen_viewer_url = label, u
            break

    print(f"Выбрано: '{chosen_label}' -> {chosen_viewer_url}")
    return resolve_pdf_from_viewer(chosen_viewer_url, cookies)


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


def get_candidate_models(api_key: str) -> list[str]:
    preferred = [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-2.0-flash-001",
        "gemini-flash-latest",
    ]
    discovered: list[str] = []
    try:
        resp = requests.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}",
            timeout=20,
        )
        print("ListModels статус:", resp.status_code)
        if resp.ok:
            for m in resp.json().get("models", []):
                name = m.get("name", "")
                methods = m.get("supportedGenerationMethods", [])
                if "generateContent" in methods and name.startswith("models/"):
                    short_name = name.replace("models/", "", 1)
                    if "flash" in short_name and "embedding" not in short_name:
                        discovered.append(short_name)
            print("Доступные flash-модели:", discovered[:10])
    except Exception as exc:
        print("Не удалось получить список моделей:", exc)

    ordered: list[str] = []
    for name in preferred + discovered:
        if name not in ordered:
            ordered.append(name)
    return ordered


def parse_with_gemini_vision(pdf_bytes: bytes, target_group: str) -> dict | None:
    api_key = get_gemini_api_key()
    if not api_key:
        print("API-ключ Gemini не задан — пропускаю Vision.")
        return None

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    parts = [
        {
            "text": (
                f"Извлеки из этого PDF расписания для 3 корпуса данные в строгом JSON.\n"
                f"1) 'date_or_day': точная дата и день недели из шапки расписания (например '11.12 ПЯТНИЦА').\n"
                f"2) 'bells': объект {{'1': '08:30-09:50', ...}} по расписанию звонков.\n"
                f"3) 'lessons': массив пар для группы '{target_group}' "
                f"(элемент: {{'pair': 1, 'subject': '...', 'teacher': '...', 'room': '...'}}; "
                f"если пары нет — subject: 'Нет пары').\n"
                f"Отвечай ТОЛЬКО валидным JSON."
            )
        }
    ]

    for page in doc:
        pix = page.get_pixmap(dpi=150)
        b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        parts.append({"inline_data": {"mime_type": "image/png", "data": b64}})

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json"},
    }

    for model_name in get_candidate_models(api_key):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        try:
            r = requests.post(url, json=payload, timeout=90)
            print(f"Модель {model_name}: статус {r.status_code}")
            if not r.ok:
                print(f"Ответ {model_name}: {r.text[:300]}")
                continue
            raw_text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw_text)
            parsed["parser_mode"] = f"gemini_vision:{model_name}"
            return parsed
        except Exception as exc:
            print(f"Ошибка при вызове {model_name}: {exc}")

    return None


def main() -> None:
    cookies: dict[str, str] = {}
    pdf_url = find_building3_pdf_url(cookies)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": SCHEDULE_PAGE_URL,
    }
    pdf_resp = requests.get(pdf_url, headers=headers, cookies=cookies, timeout=30)
    pdf_resp.raise_for_status()
    pdf_bytes = pdf_resp.content

    data = parse_with_gemini_vision(pdf_bytes, TARGET_GROUP)
    if data is None:
        text = extract_pdf_text(pdf_bytes)
        data = {
            "date_or_day": extract_day_and_date(text),
            "bells": parse_bells_from_text(text),
            "lessons": parse_group_from_text(text, TARGET_GROUP),
            "parser_mode": "text_fallback",
        }

    data["source_pdf"] = pdf_url
    data["group"] = TARGET_GROUP
    data["updated_at_msk"] = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d %H:%M:%S")

    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
