import asyncio
from collections import deque
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
import pyperclip
import websockets

LOGS_DIR = Path(r"C:\Users\Alexander\Documents\EVE\logs\Chatlogs")
LOG_LINE_RE = re.compile(r"\[\s*(\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2})\s*\]\s*(.+?)\s*>\s*(.+)")
CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
LETTER_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ]")
EVE_URL_RE = re.compile(r"<url=[^>]+>(.*?)</url>", re.IGNORECASE)

# Паттерны спама для канала Local (отсеиваются ДО обращения к API перевода)
LOCAL_SPAM_RE = re.compile(
    r"("
    r"hyper\s*net|hyper\s*grid|cheapest\s+nodes?|buy\s+a\s+ticket|pop\s+it|"
    r"<url=contract:|"
    r"\b(wtb|wts|wtt|courier)\b|"
    r"\b\d+/(8|16|48|512)\b|"  # Слоты HyperNet (4/8, 9/16, 10/16 и т.д.)
    r"[-=*]{6,}"               # Спам-разделители вида -------- или ********
    r")",
    re.IGNORECASE
)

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
    r"\bperch\b": "перч (спот над гайкой/станцией)",
    r"\bcombat probes\b": "комбат-пробки",
}

CONNECTED_CLIENTS = set()
SEEN_MESSAGES = deque(maxlen=300)
RECENT_LOCAL_SPAM_CHECK = {}  # (pilot, clean_text) -> timestamp
TRANSLATION_CACHE = {}

RATE_LOCK = threading.Lock()
LAST_REQUEST_TIME = 0.0
MIN_REQUEST_INTERVAL = 0.5

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}


def is_local_spam(channel_name: str, pilot: str, raw_msg: str) -> bool:
    if channel_name.lower() != "local":
        return False

    # 1. Проверка на HyperNet, контракты и торговые шаблоны
    if LOCAL_SPAM_RE.search(raw_msg):
        return True

    # 2. Антифлуд: если пилот повторяет одно и то же сообщение в Local чаще раза в 5 минут
    normalized = EVE_URL_RE.sub(r"\1", raw_msg).strip().lower()
    now = time.monotonic()
    key = (pilot.lower(), normalized)
    last_seen = RECENT_LOCAL_SPAM_CHECK.get(key)
    RECENT_LOCAL_SPAM_CHECK[key] = now

    # Подчищаем старые записи, чтобы словарь не рос
    if len(RECENT_LOCAL_SPAM_CHECK) > 500:
        cutoff = now - 300
        for k, ts in list(RECENT_LOCAL_SPAM_CHECK.items()):
            if ts < cutoff:
                del RECENT_LOCAL_SPAM_CHECK[k]

    if last_seen is not None and (now - last_seen) < 300:
        return True

    return False


def wait_rate_limit():
    global LAST_REQUEST_TIME
    with RATE_LOCK:
        now = time.monotonic()
        elapsed = now - LAST_REQUEST_TIME
        if elapsed < MIN_REQUEST_INTERVAL:
            time.sleep(MIN_REQUEST_INTERVAL - elapsed)
        LAST_REQUEST_TIME = time.monotonic()


def http_get_json(url: str, timeout: float = 5.0):
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def translate_via_google_gtx(text: str, src: str, tgt: str) -> str | None:
    q = urllib.parse.quote(text)
    url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl={src}&tl={tgt}&dt=t&q={q}"
    data = http_get_json(url)
    if data and isinstance(data, list) and data[0]:
        return "".join(part[0] for part in data[0] if part and part[0])
    return None


def translate_via_mymemory(text: str, src: str, tgt: str) -> str | None:
    q = urllib.parse.quote(text)
    url = f"https://api.mymemory.translated.net/get?q={q}&langpair={src}|{tgt}&de=eve.chat.translator@example.com"
    data = http_get_json(url)
    if data and data.get("responseStatus") == 200:
        translated = data.get("responseData", {}).get("translatedText")
        if translated and "MYMEMORY WARNING" not in translated.upper():
            return translated
    return None


def translate_via_lingva(text: str, src: str, tgt: str) -> str | None:
    q = urllib.parse.quote(text)
    mirrors = [
        f"https://lingva.ml/api/v1/{src}/{tgt}/{q}",
        f"https://lingva.thedaviddelta.com/api/v1/{src}/{tgt}/{q}",
    ]
    for url in mirrors:
        try:
            data = http_get_json(url, timeout=4.0)
            if data and data.get("translation"):
                return data["translation"]
        except Exception:
            continue
    return None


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

    stripped_check = re.sub(r"EVETAG\d+END", "", protected_text).strip().lower()
    if not LETTER_RE.search(stripped_check) or stripped_check in SKIP_TRANSLATE_SET:
        return clean_original, clean_original, direction

    cache_key = (direction, clean_original.lower())
    if cache_key in TRANSLATION_CACHE:
        return TRANSLATION_CACHE[cache_key], clean_original, direction

    text_for_api = apply_eve_slang(protected_text) if direction == "en_to_ru" else protected_text
    src_lang, tgt_lang = ("ru", "en") if direction == "ru_to_en" else ("en", "ru")

    result = None
    providers = [
        ("Google GTX", translate_via_google_gtx),
        ("MyMemory", translate_via_mymemory),
        ("Lingva", translate_via_lingva),
    ]

    for name, func in providers:
        wait_rate_limit()
        try:
            result = func(text_for_api, src_lang, tgt_lang)
            if result:
                break
        except Exception as e:
            print(f"[{name}] недоступен: {e}")

    if not result:
        return f"[Ошибка сети / API] {clean_original}", clean_original, direction

    final_text = restore_eve_tags(result, tags)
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

                                # Отсекаем житовский спам до запроса в API
                                if is_local_spam(channel_name, pilot, msg):
                                    continue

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