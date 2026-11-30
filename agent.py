import asyncio
from collections import deque
import json
import os
import re
import threading
import time
from pathlib import Path
import pyperclip
import websockets
from deep_translator import GoogleTranslator, MyMemoryTranslator

LOGS_DIR = Path(r"C:\Users\Alexander\Documents\EVE\logs\Chatlogs")
LOG_LINE_RE = re.compile(r"\[\s*(\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2})\s*\]\s*(.+?)\s*>\s*(.+)")
CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
LETTER_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ]")
EVE_URL_RE = re.compile(r"<url=[^>]+>(.*?)</url>", re.IGNORECASE)

# Сообщения, которые не требуют обращения к серверам перевода
SKIP_TRANSLATE_SET = {
    "o7", "07", "gf", "gg", "x", "+", "-", "?", "!", "ok", "ty", "thx", "np",
    "lol", "lmao", "brb", "afk", "wtb", "wts", "wtt", "fc", "dd", "logi"
}

EVE_SLANG_EN_RU = {
    r"\bpoint(ed|s)?\b": "поинт",
    r"\bscram(med|s)?\b": "скребок",
    r"\bweb(bed|s)?\b": "сетка",
    r"\bneut(ed|s|ing)?\b": "нейтрик",
    r"\bcyno\b": "цина",
    r"\bbubble(s)?\b": "бубль",
    r"\bgate is red\b": "гайка красная (не прыгать)",
    r"\bgate is green\b": "гайка зелёная (можно прыгать)",
    r"\balign(ed|ing)?\b": "разгон",
    r"\blogi(s)?\b": "логисты",
    r"\bblob\b": "блоб (большой флот)",
    r"\bgank(ed|ers)?\b": "ганк",
    r"\bpod(ded)?\b": "капсула (под)",
    r"\bcloaky\b": "клочник",
    r"\blocal spike\b": "резкий скачок локала",
    r"\bprimary\b": "праймари (основная цель)",
    r"\bsecondary\b": "секондари (вторая цель)",
    r"\boverheat\b": "перегрев",
    r"\bcap(acitor)?\b": "капа",
}

CONNECTED_CLIENTS = set()
SEEN_MESSAGES = deque(maxlen=300)
TRANSLATION_CACHE = {}

# Потокобезопасный ограничитель частоты запросов (не чаще 1 запроса в 0.85 сек)
RATE_LOCK = threading.Lock()
LAST_REQUEST_TIME = 0.0
MIN_REQUEST_INTERVAL = 0.85

google_to_ru = GoogleTranslator(source="auto", target="ru")
google_to_en = GoogleTranslator(source="auto", target="en")
backup_en_ru = MyMemoryTranslator(source="en-GB", target="ru-RU")
backup_ru_en = MyMemoryTranslator(source="ru-RU", target="en-GB")


def wait_rate_limit():
    global LAST_REQUEST_TIME
    with RATE_LOCK:
        now = time.monotonic()
        elapsed = now - LAST_REQUEST_TIME
        if elapsed < MIN_REQUEST_INTERVAL:
            time.sleep(MIN_REQUEST_INTERVAL - elapsed)
        LAST_REQUEST_TIME = time.monotonic()


def protect_eve_tags(text: str) -> tuple[str, list[str]]:
    protected_items = []

    def replacer(match):
        label = match.group(1)
        token = f"EVETAG{len(protected_items)}END"
        protected_items.append(label)
        return token

    clean_text = EVE_URL_RE.sub(replacer, text)
    return clean_text, protected_items


def restore_eve_tags(text: str, protected_items: list[str]) -> str:
    for idx, label in enumerate(protected_items):
        token = f"EVETAG{idx}END"
        text = re.sub(re.escape(token), f"[{label}]", text, flags=re.IGNORECASE)
    return text


def apply_eve_slang(text: str) -> str:
    for pattern, replacement in EVE_SLANG_EN_RU.items():
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
    return text


def detect_direction(text: str) -> str:
    return "ru_to_en" if CYRILLIC_RE.search(text) else "en_to_ru"


def translate_auto(raw_text: str) -> tuple[str, str, str]:
    protected_text, tags = protect_eve_tags(raw_text)
    clean_original = restore_eve_tags(protected_text, tags)
    direction = detect_direction(protected_text)

    # Не тратим лимит запросов на цифры, смайлы, "o7", "gf", "+" и т.п.
    stripped_check = re.sub(r"EVETAG\d+END", "", protected_text).strip().lower()
    if not LETTER_RE.search(stripped_check) or stripped_check in SKIP_TRANSLATE_SET:
        return clean_original, clean_original, direction

    cache_key = (direction, clean_original.lower())
    if cache_key in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_key], clean_original, direction

    text_for_api = apply_eve_slang(protected_text) if direction == "en_to_ru" else protected_text

    result = None
    # 1. Пробуем Google с соблюдением очереди и одной повторной попыткой при паузе
    for attempt in range(2):
        wait_rate_limit()
        try:
            if direction == "en_to_ru":
                result = google_to_ru.translate(text_for_api)
            else:
                result = google_to_en.translate(text_for_api)
            if result:
                break
        except Exception:
            time.sleep(2.0 * (attempt + 1))

    # 2. Если Google временно недоступен — пробуем MyMemory с паузой
    if not result:
        wait_rate_limit()
        try:
            if direction == "en_to_ru":
                result = backup_en_ru.translate(text_for_api)
            else:
                result = backup_ru_en.translate(text_for_api)
        except Exception:
            return f"[Пауза лимита API] {clean_original}", clean_original, direction

    final_text = restore_eve_tags(result or text_for_api, tags)
    TRANSLATION_CACHE[cache_key] = final_text
    return final_text, clean_original, direction


def decode_eve_bytes(raw_bytes: bytes) -> str:
    if len(raw_bytes) % 2 != 0:
        raw_bytes = raw_bytes[:-1]
    text = raw_bytes.decode("utf-16-le", errors="ignore")
    if "\x00" in text:
        text = text.replace("\x00", "")
    return text


async def broadcast(payload: dict):
    if CONNECTED_CLIENTS:
        message = json.dumps(payload, ensure_ascii=False)
        await asyncio.gather(*(client.send(message) for client in CONNECTED_CLIENTS))


async def watch_chatlogs():
    file_offsets = {}

    while True:
        if LOGS_DIR.exists():
            all_files = sorted(
                LOGS_DIR.glob("*.txt"),
                key=lambda f: f.stat().st_mtime,
                reverse=True
            )[:100]

            for filepath in all_files:
                try:
                    size = filepath.stat().st_size
                    even_size = size - (size % 2)

                    if filepath not in file_offsets:
                        file_offsets[filepath] = even_size
                        continue

                    if even_size > file_offsets[filepath]:
                        bytes_to_read = even_size - file_offsets[filepath]
                        with open(filepath, "rb") as f:
                            f.seek(file_offsets[filepath])
                            raw_bytes = f.read(bytes_to_read)
                            file_offsets[filepath] = f.tell()

                        text_chunk = decode_eve_bytes(raw_bytes)
                        channel_name = filepath.stem.split("_")[0]

                        for line in text_chunk.splitlines():
                            clean_line = line.strip().lstrip("\ufeff")
                            if not clean_line:
                                continue

                            match = LOG_LINE_RE.search(clean_line)
                            if match:
                                timestamp, pilot, msg = match.groups()
                                pilot = pilot.strip()
                                msg = msg.strip()

                                if pilot == "EVE System":
                                    continue

                                msg_key = (channel_name, timestamp, pilot, msg)
                                if msg_key in SEEN_MESSAGES:
                                    continue
                                SEEN_MESSAGES.append(msg_key)

                                translated, clean_orig, direction = await asyncio.to_thread(
                                    translate_auto, msg
                                )
                                lang_badge = "RU → EN" if direction == "ru_to_en" else "EN → RU"
                                print(f"[{channel_name} | {lang_badge}] {pilot}: {clean_orig} -> {translated}")

                                await broadcast({
                                    "type": "incoming",
                                    "channel": channel_name,
                                    "time": timestamp.split(" ")[1],
                                    "pilot": pilot,
                                    "original": clean_orig,
                                    "translated": translated,
                                    "direction": lang_badge
                                })
                except Exception as e:
                    print(f"Ошибка чтения {filepath.name}: {e}")

        await asyncio.sleep(0.4)


async def ws_handler(websocket):
    CONNECTED_CLIENTS.add(websocket)
    print("Веб-интерфейс подключён")
    try:
        async for raw_msg in websocket:
            data = json.loads(raw_msg)

            if data.get("type") == "shutdown":
                print("Получена команда остановки из веб-интерфейса. Завершение работы...")
                await websocket.send(json.dumps({"type": "stopped"}, ensure_ascii=False))
                await asyncio.sleep(0.2)
                os._exit(0)

            if data.get("type") == "outgoing":
                input_text = data.get("text", "").strip()
                if input_text:
                    translated_text, clean_orig, direction = await asyncio.to_thread(
                        translate_auto, input_text
                    )
                    pyperclip.copy(translated_text)
                    lang_badge = "RU → EN" if direction == "ru_to_en" else "EN → RU"

                    await websocket.send(json.dumps({
                        "type": "outgoing_ready",
                        "original": clean_orig,
                        "translated": translated_text,
                        "direction": lang_badge
                    }, ensure_ascii=False))
    finally:
        CONNECTED_CLIENTS.discard(websocket)
        print("Веб-интерфейс отключён")


async def main():
    print(f"Мониторинг логов: {LOGS_DIR}")
    server = await websockets.serve(ws_handler, "127.0.0.1", 8765)
    await asyncio.gather(server.wait_closed(), watch_chatlogs())


if __name__ == "__main__":
    asyncio.run(main())