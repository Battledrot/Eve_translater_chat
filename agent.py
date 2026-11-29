import asyncio
from collections import deque
import json
import re
import time
from pathlib import Path
import pyperclip
import websockets
from deep_translator import GoogleTranslator, MyMemoryTranslator

LOGS_DIR = Path(r"C:\Users\Alexander\Documents\EVE\logs\Chatlogs")
LOG_LINE_RE = re.compile(r"\[\s*(\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2})\s*\]\s*(.+?)\s*>\s*(.+)")
CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")

CONNECTED_CLIENTS = set()
SEEN_MESSAGES = deque(maxlen=200)
TRANSLATION_CACHE = {}

google_to_ru = GoogleTranslator(source="auto", target="ru")
google_to_en = GoogleTranslator(source="auto", target="en")
backup_en_ru = MyMemoryTranslator(source="en-GB", target="ru-RU")
backup_ru_en = MyMemoryTranslator(source="ru-RU", target="en-GB")


def detect_direction(text: str) -> str:
    """Если в тексте есть русские буквы — переводим на английский, иначе — на русский."""
    return "ru_to_en" if CYRILLIC_RE.search(text) else "en_to_ru"


def translate_auto(text: str) -> tuple[str, str]:
    """Возвращает кортеж (переведённый_текст, направление)."""
    direction = detect_direction(text)
    cache_key = (direction, text.lower())

    if cache_key in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_key], direction

    time.sleep(0.25)

    try:
        if direction == "en_to_ru":
            result = google_to_ru.translate(text)
        else:
            result = google_to_en.translate(text)
    except Exception:
        try:
            if direction == "en_to_ru":
                result = backup_en_ru.translate(text)
            else:
                result = backup_ru_en.translate(text)
        except Exception as e2:
            return f"[Серверы перевода временно заняты: {e2}] {text}", direction

    if result:
        TRANSLATION_CACHE[cache_key] = result
        return result, direction
    return text, direction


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

                                translated, direction = await asyncio.to_thread(
                                    translate_auto, msg
                                )
                                lang_badge = "RU → EN" if direction == "ru_to_en" else "EN → RU"
                                print(f"[{channel_name} | {lang_badge}] {pilot}: {msg} -> {translated}")

                                await broadcast({
                                    "type": "incoming",
                                    "channel": channel_name,
                                    "time": timestamp.split(" ")[1],
                                    "pilot": pilot,
                                    "original": msg,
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
            if data.get("type") == "outgoing":
                input_text = data.get("text", "").strip()
                if input_text:
                    translated_text, direction = await asyncio.to_thread(
                        translate_auto, input_text
                    )
                    pyperclip.copy(translated_text)
                    lang_badge = "RU → EN" if direction == "ru_to_en" else "EN → RU"

                    await websocket.send(json.dumps({
                        "type": "outgoing_ready",
                        "original": input_text,
                        "translated": translated_text,
                        "direction": lang_badge
                    }, ensure_ascii=False))
    finally:
        CONNECTED_CLIENTS.remove(websocket)
        print("Веб-интерфейс отключён")


async def main():
    print(f"Мониторинг логов: {LOGS_DIR}")
    server = await websockets.serve(ws_handler, "127.0.0.1", 8765)
    await asyncio.gather(server.wait_closed(), watch_chatlogs())


if __name__ == "__main__":
    asyncio.run(main())