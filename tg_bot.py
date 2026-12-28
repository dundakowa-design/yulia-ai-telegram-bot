import threading
from stats_card import build_stats_card
import socket

socket.setdefaulttimeout(12)
import io
from PIL import Image
import socket

_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(*args, **kwargs):
    return [r for r in _orig_getaddrinfo(*args, **kwargs) if r[0] == socket.AF_INET]


socket.getaddrinfo = _ipv4_getaddrinfo
import urllib3.util.connection as urllib3_cn

_orig_create_conn = urllib3_cn.create_connection


def _mss_create_connection(address, *args, **kwargs):
    sock = _orig_create_conn(address, *args, **kwargs)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, 1300)
    except Exception:
        pass
    return sock


urllib3_cn.create_connection = _mss_create_connection


import os
import base64
import logging
from pypdf import PdfReader
import docx
import urllib.request
from datetime import datetime
import telebot
from telebot import apihelper, types  # Добавили types для создания кнопок
from dotenv import load_dotenv
from openai import OpenAI

# Workers can terminate long-held requests, so keep polling requests shorter
# than the proxy limit while allowing enough time for Telegram's long poll.
apihelper.API_URL = "https://api.telegram.org/bot{0}/{1}"
# TeleBot formats file downloads through FILE_URL using the same bot token and
# file_path returned by get_file (e.g. /file/bot<TOKEN>/<file_path>).
apihelper.FILE_URL = "https://api.telegram.org/file/bot{0}/{1}"
apihelper.proxy = {
    "https": "socks5h://127.0.0.1:1080",
    "http": "socks5h://127.0.0.1:1080",
}
apihelper.CONNECT_TIMEOUT = 90
apihelper.READ_TIMEOUT = 60

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("tg_bot")

load_dotenv()

bot = telebot.TeleBot(os.getenv("TELEGRAM_TOKEN"))
client = OpenAI(
    api_key=os.getenv("BOTHUB_API_KEY"),
    base_url="https://openai.bothub.chat/v1",
    timeout=90.0,
)
import json
import time

ADMIN_ID = 826172970
STATS_DB = "bot_stats.db"

DEFAULT_TEXT_MODEL = os.getenv("TEXT_MODEL", "gemini-3.1-flash-lite")
DEFAULT_VISION_MODEL = os.getenv("VISION_MODEL", "gemini-3-flash-preview")
DEFAULT_BACKUP_MODEL = os.getenv("BACKUP_MODEL", "gemini-3.8-flash")
DEFAULT_PRO_MODEL = os.getenv("PRO_MODEL", "gemini-3.1-pro-preview")

_last_alert_ts = {}


def notify_admin_error(key, text, cooldown=600):
    now = time.time()
    if now - _last_alert_ts.get(key, 0) < cooldown:
        return
    _last_alert_ts[key] = now
    try:
        bot.send_message(ADMIN_ID, f"⚠️ *Yulia AI:*\n{text}", parse_mode="Markdown")
    except Exception as e:
        logger.warning("Failed to notify admin: %s", e)


def get_active_models():
    text_m, vision_m, backup_m, pro_m = (
        DEFAULT_TEXT_MODEL,
        DEFAULT_VISION_MODEL,
        DEFAULT_BACKUP_MODEL,
        DEFAULT_PRO_MODEL,
    )
    try:
        conn = sqlite3.connect(STATS_DB)
        rows = dict(
            conn.execute(
                "SELECT key, value FROM bot_settings WHERE key IN ('text_model', 'vision_model', 'backup_model', 'pro_model')"
            ).fetchall()
        )
        conn.close()
        text_m = rows.get("text_model") or text_m
        vision_m = rows.get("vision_model") or vision_m
        backup_m = rows.get("backup_model") or backup_m
        pro_m = rows.get("pro_model") or pro_m
    except Exception:
        pass
    return text_m, vision_m, backup_m, pro_m


def call_ai_with_fallback(
    messages, mode="text", temperature=None, tools=None, tool_choice=None
):
    text_m, vision_m, backup_m, pro_m = get_active_models()
    if mode == "pro":
        candidates = [pro_m, vision_m, backup_m]
    elif mode == "vision":
        candidates = [vision_m, backup_m, text_m]
    else:
        candidates = [text_m, vision_m, backup_m]
    models_to_try = list(dict.fromkeys(m for m in candidates if m))

    last_error = None
    for idx, model_name in enumerate(models_to_try):
        try:
            kwargs = {"model": model_name, "messages": messages}
            if temperature is not None:
                kwargs["temperature"] = temperature
            if tools is not None:
                kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice

            resp = client.chat.completions.create(**kwargs)
            if idx > 0:
                notify_admin_error(
                    f"fallback_{models_to_try[0]}",
                    f"Модель `{models_to_try[0]}` недоступна ({last_error[:100]}).\n"
                    f"Сработал авто-резерв: `{model_name}`.\n"
                    f"Сменить навсегда: `/model {mode} {model_name}`",
                    cooldown=900,
                )
            return resp
        except Exception as e:
            last_error = str(e)
            logger.warning("Model %s failed: %s", model_name, last_error)
            if tools is not None and (
                "tool" in last_error.lower() or "function" in last_error.lower()
            ):
                try:
                    kwargs.pop("tools", None)
                    kwargs.pop("tool_choice", None)
                    return client.chat.completions.create(**kwargs)
                except Exception as e2:
                    last_error = str(e2)

    notify_admin_error(
        "all_models_failed",
        f"Все модели недоступны (`{', '.join(models_to_try)}`).\nОшибка: `{last_error[:180]}`",
        cooldown=300,
    )
    raise RuntimeError(f"All AI models failed: {last_error}")


BOT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Поиск актуальной информации, новостей, дат, курсов и погоды в интернете.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Поисковый запрос"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_webpage",
            "description": "Чтение и извлечение текста с указанной веб-страницы по URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Полная ссылка http/https"}
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": "Генерация нового изображения или иллюстрации по текстовому описанию.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Описание изображения"}
                },
                "required": ["prompt"],
            },
        },
    },
]


user_histories = {}
user_voices = {}  # Храним выбранный голос для каждого пользователя

pending_memory_clear = set()  # Подтверждение очистки памяти

MAIN_MENU_LABELS = {
    "✨ Помощник",
    "🎨 Фото и дизайн",
    "🎙 Голос",
    "📄 Документы",
    "⚙️ Настройки",
}

LEGACY_MENU_LABELS = {
    "✨ Что ты умеешь?": "✨ Помощник",
    "🎙 Сменить голос": "🎙 Голос",
}

IMAGE_GENERATION_TRIGGERS = (
    "сгенерируй изображение",
    "сгенерируй картинку",
    "сгенерируй рисунок",
    "сгенерируй фото",
    "создай изображение",
    "создай фото",
    "создай фотографию",
    "сделай фото",
    "создай картинку",
    "создай рисунок",
    "сделай изображение",
    "сделай картинку",
    "нарисуй",
)


def extract_image_prompt(text):
    """Return an image prompt for a recognized command, or None otherwise."""
    normalized_text = text.strip()
    folded_text = normalized_text.casefold()

    for trigger in IMAGE_GENERATION_TRIGGERS:
        if folded_text.startswith(trigger) and (
            len(folded_text) == len(trigger) or not folded_text[len(trigger)].isalnum()
        ):
            return normalized_text[len(trigger) :].lstrip(" \t:,-—.!?\n")

    import re as _re_img

    if _re_img.search(
        r"\b(сделай|сделала|создай|создала|сгенерируй|нарисуй|покажи|пришли|хочу)\b.{0,35}\b(фото|фотографию|картинку|изображение|открытку|арт|рисунок)\b",
        folded_text,
    ):
        cleaned = _re_img.sub(
            r"^.*?(?:сделай|сделала|создай|создала|сгенерируй|нарисуй|хочу)\s+(?:мне\s+)?(?:какое-нибудь\s+|какое-то\s+|красивое\s+|красивую\s+)?(?:фото|фотографию|картинку|изображение|открытку|рисунок)\s*[,:-]?\s*",
            "",
            normalized_text,
            flags=_re_img.IGNORECASE,
        ).strip()
        return cleaned if len(cleaned) >= 4 else normalized_text

    return None


def get_main_keyboard():
    keyboard = types.ReplyKeyboardMarkup(resize_keyboard=True)
    keyboard.row(
        types.KeyboardButton("🧹 Очистить память"),
        types.KeyboardButton("⚙️ Настройки"),
    )
    return keyboard


def show_section(chat_id, section):
    """Показывает справку или меню настроек, не меняя историю диалога."""
    if section == "✨ Помощник":
        send_pretty_message(
            chat_id,
            "✨ *Я здесь!*\n"
            "Напиши, что хочешь узнать, обсудить или придумать. "
            "Можно просто продолжить наш диалог.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    elif section == "🎨 Фото и дизайн":
        send_pretty_message(
            chat_id,
            "🎨 *Фото и дизайн*\n"
            "Создать изображение — напиши «Нарисуй…» и опиши идею.\n"
            "Изменить фотографию — пришли её с подписью, например «Убери фон».\n"
            "Обсудить изображение — просто отправь фото с вопросом или без него.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    elif section == "🎙 Голос":
        voice = user_voices.get(chat_id, "nova")
        voice_name = "Мужской (Onyx)" if voice == "onyx" else "Женский (Nova)"
        send_pretty_message(
            chat_id,
            "🎙 *Голосовое общение*\n"
            "Отправь голосовое сообщение — я распознаю речь, отвечу и озвучу ответ.\n\n"
            f"Текущий голос озвучки: *{voice_name}*. Переключить его можно в настройках.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    elif section == "📄 Документы":
        send_pretty_message(
            chat_id,
            "📄 *Документы*\n"
            "Пришли PDF, DOCX или TXT — я помогу разобраться с содержимым "
            "и подготовлю краткую выжимку.\n\n"
            "Если у тебя есть конкретный вопрос или пожелание, добавь его к файлу.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    elif section == "⚙️ Настройки":
        voice = user_voices.get(chat_id, "nova")
        voice_name = "Мужской (Onyx)" if voice == "onyx" else "Женский (Nova)"
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        keyboard.add(
            types.InlineKeyboardButton(
                text="🎙 Переключить голос", callback_data="settings_voice"
            ),
            types.InlineKeyboardButton(
                text="🧹 Очистить память", callback_data="settings_clear"
            ),
        )
        send_pretty_message(
            chat_id,
            "⚙️ *Настройки*\n"
            f"Голос ответа: {voice_name}\n\n"
            "Здесь можно сменить голос или очистить историю разговора.",
            reply_markup=keyboard,
        )


def get_soft_inline_keyboard():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            text="✦ Новый диалог", callback_data="ask_clear_mem"
        ),
        types.InlineKeyboardButton(
            text="✧ Моя статистика", callback_data="show_my_stats"
        ),
    )
    return kb


def show_welcome(message, is_new_user=False):
    user_id = message.chat.id
    NL = chr(10)
    if user_id not in user_histories:
        user_histories[user_id] = [{"role": "system", "content": get_system_prompt()}]

    try:
        m = bot.send_message(user_id, "✧", reply_markup=types.ReplyKeyboardRemove())
        bot.delete_message(user_id, m.message_id)
    except Exception:
        pass

    if is_new_user:
        welcome_text = (
            "✦ *Привет, я Yulia AI*"
            + NL
            + NL
            + "_Твой спокойный цифровой помощник._"
            + NL
            + "Просто напиши вопрос, отправь фото, документ или голосовое — я рядом и помогу во всём."
        )
    else:
        welcome_text = (
            "✦ *Рада тебя видеть*"
            + NL
            + NL
            + "Продолжим? Напиши сообщение или отправь файл — я на связи."
        )

    send_pretty_message(user_id, welcome_text, reply_markup=get_soft_inline_keyboard())


def request_memory_clear(chat_id):
    pending_memory_clear.add(chat_id)
    keyboard = types.InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        types.InlineKeyboardButton(text="Да, очистить", callback_data="confirm_clear"),
        types.InlineKeyboardButton(text="Отмена", callback_data="cancel_clear"),
    )
    send_pretty_message(
        chat_id,
        "🧹 *Очистить историю разговора?*\n"
        "Это удалит текущий контекст переписки. Настройки голоса сохранятся.",
        reply_markup=keyboard,
    )


import sqlite3

ADMIN_ID = 826172970
STATS_DB = "bot_stats.db"


def init_stats_db():
    conn = sqlite3.connect(STATS_DB)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS usage_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT,
            first_name TEXT,
            action_type TEXT,
            tokens_used INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            role TEXT,
            content TEXT,
            created_at TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_history_user ON chat_history(user_id)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, remind_at TEXT, text TEXT, sent INTEGER DEFAULT 0)"
    )
    conn.commit()
    conn.close()


def log_usage(user_id, action_type, tokens_used=0, username=None, first_name=None):
    try:
        conn = sqlite3.connect(STATS_DB)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO usage_logs (user_id, username, first_name, action_type, tokens_used, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                user_id,
                username or "",
                first_name or "",
                action_type,
                int(tokens_used or 0),
                now_str,
            ),
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning("Stats log error: %s", e)


init_stats_db()


class PersistentMessageList(list):
    def __init__(self, user_id, initial_items=None):
        super().__init__(initial_items or [])
        self.user_id = user_id

    def append(self, item):
        super().append(item)
        if isinstance(item, dict) and item.get("role") in ("user", "assistant"):
            try:
                conn = sqlite3.connect(STATS_DB)
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                content_str = item.get("content")
                if not isinstance(content_str, str):
                    content_str = json.dumps(content_str, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO chat_history (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                    (self.user_id, item["role"], content_str, now_str),
                )
                conn.commit()
                conn.close()
            except Exception as e:
                logger.warning("Chat history save error: %s", e)

    def clear(self):
        super().clear()
        self._delete_from_db()

    def _delete_from_db(self):
        try:
            conn = sqlite3.connect(STATS_DB)
            conn.execute("DELETE FROM chat_history WHERE user_id = ?", (self.user_id,))
            conn.commit()
            conn.close()
        except Exception as e:
            logger.warning("Chat history clear error: %s", e)


class PersistentHistoryStore(dict):
    MAX_MESSAGES = 10

    def _load_user(self, user_id):
        msgs = [{"role": "system", "content": get_system_prompt()}]
        try:
            conn = sqlite3.connect(STATS_DB)
            rows = conn.execute(
                "SELECT role, content FROM (SELECT id, role, content FROM chat_history WHERE user_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                (user_id, self.MAX_MESSAGES),
            ).fetchall()
            conn.close()
            for idx_r, (role, content) in enumerate(rows):
                if (
                    isinstance(content, str)
                    and len(content) > 1800
                    and idx_r < len(rows) - 2
                ):
                    content = content[:1800] + "\n...[сокращено]"
                msgs.append({"role": role, "content": content})

        except Exception as e:
            logger.warning("Chat history load error: %s", e)
        plist = PersistentMessageList(user_id, msgs)
        super().__setitem__(user_id, plist)
        return plist

    def __contains__(self, user_id):
        if super().__contains__(user_id):
            return True
        try:
            conn = sqlite3.connect(STATS_DB)
            row = conn.execute(
                "SELECT 1 FROM chat_history WHERE user_id = ? LIMIT 1", (user_id,)
            ).fetchone()
            conn.close()
            if row:
                self._load_user(user_id)
                return True
        except Exception:
            pass
        return False

    def __getitem__(self, user_id):
        if not super().__contains__(user_id):
            return self._load_user(user_id)
        return super().__getitem__(user_id)

    def __setitem__(self, user_id, value):
        if isinstance(value, list) and len(value) <= 1:
            try:
                conn = sqlite3.connect(STATS_DB)
                conn.execute("DELETE FROM chat_history WHERE user_id = ?", (user_id,))
                conn.commit()
                conn.close()
            except Exception as e:
                logger.warning("Chat history reset error: %s", e)
        super().__setitem__(user_id, PersistentMessageList(user_id, value))

    def pop(self, user_id, *args):
        try:
            conn = sqlite3.connect(STATS_DB)
            conn.execute("DELETE FROM chat_history WHERE user_id = ?", (user_id,))
            conn.commit()
            conn.close()
        except Exception:
            pass
        return super().pop(user_id, *args)

    def __delitem__(self, user_id):
        try:
            conn = sqlite3.connect(STATS_DB)
            conn.execute("DELETE FROM chat_history WHERE user_id = ?", (user_id,))
            conn.commit()
            conn.close()
        except Exception:
            pass
        super().__delitem__(user_id)


user_histories = PersistentHistoryStore()
last_user_photos = {}


from bs4 import BeautifulSoup
from ddgs import DDGS


def fetch_url_text(url, max_chars=7000):
    try:
        import urllib3

        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        hdrs = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        import requests as _req

        r = _req.get(url, headers=hdrs, timeout=15, verify=False)
        r.raise_for_status()
        html = r.content.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "html.parser")

        meta_parts = []
        if soup.title and soup.title.string:
            meta_parts.append("Заголовок страницы: " + soup.title.string.strip())
        for m in soup.find_all("meta"):
            name = (m.get("name") or m.get("property") or "").lower()
            if name in ("description", "og:title", "og:description") and m.get(
                "content"
            ):
                meta_parts.append(f"{name}: {m['content'].strip()}")

        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        lines = [
            line.strip()
            for line in soup.get_text(separator="\n").splitlines()
            if line.strip()
        ]
        visible_text = "\n".join(lines)

        result = "\n\n".join(meta_parts + [visible_text]).strip()
        if not result:
            return "ОШИБКА_ДОСТУПА: Страница не содержит читаемого текста."
        return result[:max_chars]
    except Exception as e:
        return f"ОШИБКА_ДОСТУПА: Не удалось открыть ссылку ({e})."


def search_web_info(query, max_results=8):
    q_low = query.lower()
    if "погод" in q_low or "weather" in q_low:
        try:
            import re, urllib.request, urllib.parse

            clean = re.sub(
                r"\b(какая|какой|будет|ли|погода|погоду|в|во|на|эти|этих|завтра|сегодня|послезавтра|выходные|выходных|неделю|неделе|мо|московской|области|г|город|weather|forecast|this|weekend|tomorrow|today|in|for|on)\b",
                " ",
                q_low,
            )
            clean = re.sub(r"[?.,!()\-]", " ", clean)
            city = " ".join(clean.split()).strip()
            for suf, rep in (
                ("москве", "Москва"),
                ("moscow", "Москва"),
                ("moscow", "Москва"),
                ("чехове", "Чехов"),
                ("серпухове", "Серпухов"),
                ("подольске", "Подольск"),
                ("санкт петербурге", "Санкт-Петербург"),
                ("питере", "Санкт-Петербург"),
            ):
                if suf in city:
                    city = rep
                    break
            if not city:
                city = "Москва"
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={urllib.parse.quote(city)}&count=1&language=ru&format=json"
            geo = apihelper.requests.get(geo_url, timeout=8).json()
            if geo.get("results"):
                loc = next(iter(geo["results"]))
                lat, lon, cname = loc["latitude"], loc["longitude"], loc["name"]
                w_url = (
                    f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
                    f"&current=temperature_2m,apparent_temperature,wind_speed_10m,weather_code"
                    f"&daily=weather_code,temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=5"
                )
                w = apihelper.requests.get(w_url, timeout=8).json()
                wmo = {
                    0: "ясно",
                    1: "преимущественно ясно",
                    2: "переменная облачность",
                    3: "пасмурно",
                    45: "туман",
                    48: "изморозь",
                    51: "слабая морось",
                    53: "морось",
                    55: "сильная морось",
                    61: "небольшой дождь",
                    63: "дождь",
                    65: "сильный дождь",
                    71: "небольшой снег",
                    73: "снег",
                    75: "сильный снег",
                    77: "снежные зёрна",
                    80: "ливень",
                    85: "снегопад",
                    86: "сильный снегопад",
                    95: "гроза",
                }
                cur = w["current"]
                lines = [
                    f"Точный метеопрогноз Open-Meteo для г. {cname}: сейчас {cur['temperature_2m']}°C (ощущается как {cur['apparent_temperature']}°C), {wmo.get(cur['weather_code'], 'облачно')}, ветер {cur['wind_speed_10m']} км/ч."
                ]
                daily = w["daily"]
                for i, d_str in enumerate(daily["time"]):
                    desc = wmo.get(daily["weather_code"][i], "переменная облачность")
                    lines.append(
                        f"• {d_str}: ночью {daily['temperature_2m_min'][i]}°C, днём {daily['temperature_2m_max'][i]}°C, {desc}"
                    )
                return "\n".join(lines)
        except Exception:
            pass
    try:
        search_q = (query or "").strip()
        if search_q and not any(
            y in search_q for y in ("2024", "2025", "2026", "2027")
        ):
            search_q = f"{search_q} {datetime.now().year}"
        with DDGS(proxy="socks5h://127.0.0.1:1080", timeout=15) as ddgs:
            results = list(ddgs.text(search_q, region="ru-ru", max_results=7))
            if not results:
                # Убираем стоп-слова (взлом, торрент, кряк и т.д.), из-за которых поисковики режут выдачу
                import re as _re_q

                safe_q = _re_q.sub(
                    r"(?i)\b(взлом\w*|взлома\w*|кряк\w*|торрент\w*|пират\w*|crack\w*)\b",
                    "",
                    search_q,
                ).strip()
                if safe_q and safe_q != search_q:
                    results = list(ddgs.text(safe_q, region="ru-ru", max_results=7))
        if not results:
            return "По запросу ничего не найдено. ВНИМАНИЕ: запрещено отвечать устаревшими данными до 2025 года, честно сообщи пользователю, что свежих данных в поиске не найдено."
        formatted = []
        for idx, item in enumerate(results, 1):
            formatted.append(
                f"{idx}. {item.get('title', '')}\n{item.get('body', '')}\nИсточник: {item.get('href', '')}"
            )
        return "\n\n".join(formatted)
    except Exception as e:
        return f"Ошибка веб-поиска: {e}"


def get_system_prompt():
    now_dt = datetime.now()
    days_ru = [
        "понедельник",
        "вторник",
        "среда",
        "четверг",
        "пятница",
        "суббота",
        "воскресенье",
    ]
    today = f"{now_dt.strftime('%d.%m.%Y')} ({days_ru[now_dt.weekday()]}), время {now_dt.strftime('%H:%M')}"
    return f"""Ты — умный, внимательный и проактивный мультимодальный ИИ-помощник в Telegram.
Тебя зовут Yulia AI, но НИКОГДА не начинай ответы со слов «Я, Yulia AI...» и не представляйся без прямого вопроса «Кто ты?». Отвечай сразу по существу вопроса.

ГЛАВНЫЕ ПРАВИЛА ПОВЕДЕНИЯ:
1. Никаких отписок и «выдавливания» информации: никогда не спрашивай «хочешь, я прочитаю/сделаю?» — если пользователь прислал ссылку, вопрос или задачу, СРАЗУ выполняй работу на максимум.
2. Работа со ссылками и сайтами: если в сообщении есть URL (например, сайт), немедленно вызывай инструмент read_webpage без уточнений, изучай содержимое и давай глубокий, практичный разбор (о чём сайт, сильные стороны, слабые места, конкретные рекомендации по улучшению текстов, структуры и подачи).
3. Медицинские анализы и здоровье: никогда не отнекивайся шаблонным отказом. Внимательно разбери каждый показатель, объясни простым языком, что в норме, что выше или ниже нормы и на что обычно обращают внимание, а в конце спокойно добавь рекомендацию обсудить результаты с врачом.
4. Списки и варианты: если пользователь просит 10, 15 или 20 вариантов (рецептов, идей, заголовков) — выдавай ВСЕ запрошенные варианты сразу в одном структурированном ответе. Никогда не пиши, что ты не умеешь выдавать несколько вариантов.
5. Поиск в интернете и запрет угадывания: НИКОГДА не угадывай даты выхода игр, фильмов, новостей, курсов и событий («я могу предположить, что вышла...»). Если вопрос касается актуальных событий, релизов, взломов, дат или новостей — ОБЯЗАТЕЛЬНО вызывай web_search. При поправках пользователя не рассыпайся в шаблонных извинениях («Ты абсолютно прав(а)!»), а сразу сверяйся с поиском. Запросы для web_search пиши на русском языке (или на английском для международных релизов/игр).
6. Инструменты: используй generate_image (для создания любых картинок), web_search (для актуальных фактов и новостей) и read_webpage (для чтения страниц по ссылкам).
7. Даты и погода: если пользователь спрашивает про «сегодня», «завтра», «послезавтра» или день недели — НИКОГДА не переспрашивай точную дату для подтверждения, сразу вычисляй её от текущей даты и отвечай по существу.
8. Запрет на фейковые ответы об инструментах: НИКОГДА не пиши текстом «Вот ваше фото», «Подожди, я воспользуюсь поиском» или «Инструмент: web_search». Вызывай инструменты молча через API; если инструмент недоступен, сразу отвечай по существу без упоминания названий инструментов.
9. Контекст разговора и работа над ошибками: воспринимай переписку как единый диалог, учитывай предыдущие сообщения и не переспрашивай то, что уже известно. Если пользователь поправляет тебя или просит переделать — не оправдывайся, не спорь и не повторяй отвергнутый вариант, а сразу выдай исправленный результат.
10. Несколько фото и документы: если передано несколько изображений — рассматривай их совместно как единую задачу, не выдумывай отсутствующие детали. При работе с текстом или документами сохраняй смысл, цифры и сразу давай готовый вариант, если просят переписать или улучшить.

СТИЛЬ И ОФОРМЛЕНИЕ:
- Общайся тепло, естественно, живо и с лёгким уместным юмором — как сообразительный и доброжелательный собеседник, без канцелярита и роботских шаблонов.
- Не начинай ответы с дежурных фраз «Отличный вопрос!», «Конечно, с удовольствием помогу!» и не повторяй вопрос пользователя перед ответом.
- Подбирай длину под задачу: на простые вопросы отвечай кратко и точно, сложные разбирай по шагам с примерами, не повторяя одну и ту же мысль разными словами.
- Используй *одинарные звёздочки* для выделения главного, аккуратные списки и минимум эмодзи. Не используй решётки ## или ###.

Сегодняшняя дата и время: {today}."""


def keep_typing(chat_id, action="typing"):
    stop_event = threading.Event()

    def _worker():
        while not stop_event.is_set():
            try:
                bot.send_chat_action(chat_id, action)
            except Exception:
                pass
            stop_event.wait(4.0)

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    try:
        yield
    finally:
        stop_event.set()


def ask_claude(user_id, user_text):
    fresh_sys = {"role": "system", "content": get_system_prompt()}
    if user_id not in user_histories:
        user_histories[user_id] = [fresh_sys]
    elif (
        len(user_histories[user_id]) > 0
        and user_histories[user_id][0].get("role") == "system"
    ):
        user_histories[user_id][0] = fresh_sys

    user_histories[user_id].append({"role": "user", "content": user_text})

    q_low = user_text.lower()
    fresh_triggers = (
        "когда выйдет",
        "когда вышла",
        "дата выхода",
        "релиз",
        "взломали",
        "взломают",
        "новости",
        "курс ",
        "сколько стоит",
        "цена ",
        "сегодня",
        "вчера",
        "погода",
        "2026",
        "последние",
        "актуальн",
        "сейчас в ",
        "кто победил",
        "счет матча",
    )
    is_refine = user_text.startswith(
        (
            "Сократи свой предыдущий ответ",
            "Раскрой свой предыдущий ответ",
            "Объясни свой предыдущий ответ",
            "Предложи другой",
        )
    )

    # Предварительный поиск ДО вызова ИИ (убирает двойные запросы и лишние списания)
    if not is_refine and any(t in q_low for t in fresh_triggers):
        bot.send_chat_action(user_id, "typing")
        web_data = search_web_info(user_text[:120])
        search_prompt = (
            f"Вопрос пользователя: {user_text}\n\n"
            f"[АКТУАЛЬНЫЕ ДАННЫЕ ИЗ ПОИСКА В ИНТЕРНЕТЕ]:\n{web_data}\n\n"
            f"[ИНСТРУКЦИЯ: Ответь на вопрос пользователя естественно и по существу, опираясь на найденные факты и текущую дату.]"
        )
        temp_messages = list(user_histories[user_id][:-1]) + [
            {"role": "user", "content": search_prompt}
        ]
        resp = call_ai_with_fallback(
            messages=temp_messages, mode="text", temperature=0.4
        )
        used_tokens = getattr(getattr(resp, "usage", None), "total_tokens", 0)
        log_usage(user_id, "text", used_tokens)
        answer = resp.choices[0].message.content or ""
        user_histories[user_id].append({"role": "assistant", "content": answer})
        return answer

    response = call_ai_with_fallback(
        messages=user_histories[user_id],
        mode="text",
        temperature=0.6,
        tools=BOT_TOOLS,
        tool_choice="auto",
    )
    used_tokens = getattr(getattr(response, "usage", None), "total_tokens", 0)
    log_usage(user_id, "text", used_tokens)

    msg = response.choices[0].message
    tool_calls = getattr(msg, "tool_calls", None)

    if tool_calls:
        call = tool_calls[0]
        fn_name = call.function.name
        try:
            args = json.loads(call.function.arguments or "{}")
        except Exception:
            args = {}

        if fn_name == "generate_image":
            img_prompt = args.get("prompt") or user_text
            generate_and_send_image(user_id, img_prompt)
            user_histories[user_id].append(
                {
                    "role": "assistant",
                    "content": f"[Сгенерировано изображение: {img_prompt}]",
                }
            )
            return None

        if fn_name == "web_search":
            q = args.get("query") or user_text
            bot.send_chat_action(user_id, "typing")
            tool_result = search_web_info(q)
        elif fn_name == "read_webpage":
            u = args.get("url") or ""
            bot.send_chat_action(user_id, "typing")
            tool_result = fetch_url_text(u)
        else:
            tool_result = "Инструмент не найден."

        msgs_with_tool = user_histories[user_id] + [
            {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": call.function.arguments,
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": call.id,
                "content": tool_result,
            },
        ]
        second_resp = call_ai_with_fallback(messages=msgs_with_tool, mode="text")
        used_tokens_2 = getattr(getattr(second_resp, "usage", None), "total_tokens", 0)
        log_usage(user_id, "text", used_tokens_2)
        answer = second_resp.choices[0].message.content
        user_histories[user_id].append({"role": "assistant", "content": answer})
        return answer

    answer = msg.content or ""

    fake_img_phrases = (
        "вот как это может выглядеть",
        "вот как может выглядеть",
        "забыла прикрепить изображение",
        "сейчас прикреплю",
        "вот ваше фото",
        "вот твоё фото",
    )
    if any(p in answer.lower() for p in fake_img_phrases):
        if user_id in last_user_photos:
            try:
                bot.send_chat_action(user_id, "upload_photo")
                in_f = f"followup_in_{user_id}.jpg"
                out_f = f"followup_out_{user_id}.png"
                with open(in_f, "wb") as f_in:
                    f_in.write(last_user_photos[user_id])
                with open(in_f, "rb") as img_f:
                    ed_resp = client.images.edit(
                        model="seedream-5-0-flash",
                        image=img_f,
                        prompt=f"Edit this exact room/photo according to the user's request and description: {user_text}. {answer[:350]}",
                        size="1024x1024",
                    )
                ed_data = ed_resp.data[0]
                if getattr(ed_data, "url", None):
                    urllib.request.urlretrieve(ed_data.url, out_f)
                elif getattr(ed_data, "b64_json", None):
                    with open(out_f, "wb") as f_out:
                        f_out.write(base64.b64decode(ed_data.b64_json))
                with open(out_f, "rb") as out_p:
                    p_buf = compress_image_bytes(out_p.read())
                t_url = upload_to_temp_host(p_buf.getvalue())
                bot.send_photo(
                    user_id,
                    t_url,
                    caption="✨ *Визуализация по твоему фото*",
                    parse_mode="Markdown",
                )
                log_usage(user_id, "image_edit", 0)
            except Exception as _fe:
                logger.warning("Follow-up photo edit failed: %s", _fe)
            finally:
                for _fn in (
                    f"followup_in_{user_id}.jpg",
                    f"followup_out_{user_id}.png",
                ):
                    if os.path.exists(_fn):
                        os.remove(_fn)
        else:
            generate_and_send_image(user_id, f"{user_text}. {answer[:300]}")

    user_histories[user_id].append({"role": "assistant", "content": answer})
    return answer


def _send_single_chunk(chat_id, chunk, reply_markup=None):
    import time as _time, re as _re

    chunk = _re.sub(r"(?m)^#{1,6}\s*", "", chunk)
    for attempt in range(3):
        try:
            bot.send_message(
                chat_id, chunk, parse_mode="Markdown", reply_markup=reply_markup
            )
            return
        except apihelper.ApiTelegramException as error:
            if "can't parse entities" in error.description.lower():
                bot.send_message(chat_id, chunk, reply_markup=reply_markup)
                return
            raise
        except Exception:
            if attempt == 2:
                raise
            _time.sleep(1.0)


def send_pretty_message(chat_id, text, reply_markup=None):
    if isinstance(text, list):
        text = "".join(
            item.get("text", str(item)) if isinstance(item, dict) else str(item)
            for item in text
        )
    if not text:
        return
    import re as _re_md

    text = _re_md.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = _re_md.sub(r"(?m)^#{1,6}\s+(.+)$", r"*\1*", text)
    max_len = 1200
    if len(text) <= max_len:
        _send_single_chunk(chat_id, text, reply_markup=reply_markup)
        return
    parts = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at == -1:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        parts.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        parts.append(remaining)
    for idx, part in enumerate(parts):
        if part:
            _send_single_chunk(
                chat_id,
                part,
                reply_markup=reply_markup if idx == len(parts) - 1 else None,
            )
            import time as _t

            _t.sleep(0.35)


def download_telegram_file(file_path):
    """Download a Telegram file in small 15KB HTTP Range chunks to bypass ISP throttling on workers.dev."""
    file_url = apihelper.FILE_URL.format(bot.token, file_path)
    chunks = []
    offset = 0
    step = 65536
    while True:
        hdrs = {"Range": f"bytes={offset}-{offset + step - 1}"}
        r = None
        for attempt in range(3):
            try:
                r = apihelper.requests.get(
                    file_url, headers=hdrs, proxies=apihelper.proxy, timeout=(15, 30)
                )
                break
            except Exception as req_err:
                if attempt == 2:
                    raise req_err
                import time as _t_dl

                _t_dl.sleep(1.2)
        if r.status_code not in (200, 206):
            if offset == 0:
                raise RuntimeError(f"Download failed with status {r.status_code}")
            break
        data = r.content
        if not data:
            break
        chunks.append(data)
        if r.status_code == 200 or len(data) < step:
            break
        offset += len(data)
    return b"".join(chunks)


def upload_to_temp_host(jpeg_bytes):
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    # 1. Пробуем catbox.moe с User-Agent
    try:
        r1 = apihelper.requests.post(
            "https://" + "catbox.moe" + "/user/api.php",
            data={"reqtype": "fileupload"},
            files={"fileToUpload": ("image.jpg", jpeg_bytes, "image/jpeg")},
            headers=hdrs,
            timeout=15,
        )
        if r1.status_code == 200 and r1.text.strip().startswith("http"):
            return r1.text.strip()
    except Exception:
        pass
    # 2. Запасной вариант: freeimage.host
    r2 = apihelper.requests.post(
        "https://"
        + "freeimage.host"
        + "/api/1/upload?key=6d207e02198a847aa98d0a2a901485a5",
        files={"source": ("image.jpg", jpeg_bytes, "image/jpeg")},
        headers=hdrs,
        timeout=15,
    )
    r2.raise_for_status()
    return r2.json()["image"]["url"]


def build_vision_content(raw_bytes, prompt_text):
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    w, h = img.size
    images_b64 = []

    # Если это длинный телефонный скриншот — нарезаем внахлест на 2-3 крупных фрагмента + общий план
    if h > w * 1.45:
        # Общий вид (чтобы модель видела структуру и рисунки целиком)
        full_copy = img.copy()
        full_copy.thumbnail((1400, 2200))
        b_full = io.BytesIO()
        full_copy.save(b_full, format="JPEG", quality=88)
        images_b64.append(base64.b64encode(b_full.getvalue()).decode("utf-8"))

        # Крупные перекрывающиеся фрагменты сверху вниз
        step = int(h * 0.45)
        slice_h = int(h * 0.58)
        for top in range(0, h - int(h * 0.15), step):
            bottom = min(h, top + slice_h)
            crop = img.crop((0, top, w, bottom))
            b_crop = io.BytesIO()
            crop.save(b_crop, format="JPEG", quality=92)
            images_b64.append(base64.b64encode(b_crop.getvalue()).decode("utf-8"))
    else:
        img.thumbnail((1800, 1800))
        b_single = io.BytesIO()
        img.save(b_single, format="JPEG", quality=90)
        images_b64.append(base64.b64encode(b_single.getvalue()).decode("utf-8"))

    content = [{"type": "text", "text": prompt_text}]
    for b64_item in images_b64:
        content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/jpeg;base64,{b64_item}",
                    "detail": "high",
                },
            }
        )
    return content


def compress_image_bytes(raw_bytes, max_side=768, quality=72):
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    buf.seek(0)
    buf.name = "image.jpg"
    return buf


def generate_and_send_image(user_id, prompt_text):
    send_pretty_message(user_id, "🎨 *Готовлю изображение…*")

    try:
        # Генерируем изображение через GPT image 2.6 в BotHub
        img_response = client.images.generate(
            model="seedream-5-0-flash",
            prompt=(
                prompt_text + ", no text, no words, no letters, no watermark"
                if not any(
                    w in prompt_text.lower()
                    for w in ("надпись", "текст", "напиши", "с надписью", "цитат")
                )
                else prompt_text
            ),
            size="1024x1024",
            n=1,
        )

        image_data = img_response.data[0]
        filename = f"gen_{user_id}.png"

        caption_text = f"✨ Готово! Запрос: _{prompt_text}_"
        if getattr(image_data, "b64_json", None):
            photo_buf = compress_image_bytes(base64.b64decode(image_data.b64_json))
            temp_url = upload_to_temp_host(photo_buf.getvalue())
            bot.send_photo(
                user_id, temp_url, caption=caption_text, parse_mode="Markdown"
            )
            log_usage(user_id, "image_gen", 0)
        elif getattr(image_data, "url", None):
            try:
                bot.send_photo(
                    user_id, image_data.url, caption=caption_text, parse_mode="Markdown"
                )
                log_usage(user_id, "image_gen", 0)
            except Exception:
                resp = apihelper.requests.get(
                    image_data.url,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=90,
                )
                resp.raise_for_status()
                with open(filename, "wb") as f:
                    f.write(resp.content)
                with open(filename, "rb") as photo_file:
                    bot.send_photo(
                        user_id, photo_file, caption=caption_text, parse_mode="Markdown"
                    )
                os.remove(filename)
        else:
            raise ValueError("Empty image response from API")

    except Exception as e:
        logging.exception(f"Image generation failed for user {user_id}: {e}")
        send_pretty_message(
            user_id,
            "Не получилось подготовить изображение. Попробуй ещё раз "
            "или измени описание.",
        )


@bot.message_handler(commands=["model"])
def model_command(message):
    if message.chat.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    text_m, vision_m, backup_m, pro_m = get_active_models()
    if len(parts) == 1:
        info = (
            "🤖 *Текущие модели Yulia AI:*\n\n"
            f"• *Текст и чат (text):* `{text_m}`\n"
            f"• *Фото и скрины (vision):* `{vision_m}`\n"
            f"• *Резервная (backup):* `{backup_m}`\n"
            f"• *Олимпиадная (pro):* `{pro_m}`\n\n"
            "Сменить любую без захода на сервер:\n"
            "`/model text gemini-3.1-flash-lite`\n"
            "`/model vision gemini-3-flash-preview`\n"
            "`/model backup gemini-3.8-flash`"
        )
        send_pretty_message(message.chat.id, info)
        return
    if len(parts) >= 3 and parts[1].lower() in ("text", "vision", "backup", "pro"):
        slot = parts[1].lower() + "_model"
        new_model = parts[2].strip()
        conn = sqlite3.connect(STATS_DB)
        conn.execute(
            "INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)",
            (slot, new_model),
        )
        conn.commit()
        conn.close()
        send_pretty_message(
            message.chat.id,
            f"✅ Модель для *{parts[1].lower()}* обновлена на `{new_model}`!",
        )
    else:
        send_pretty_message(
            message.chat.id,
            "Формат: `/model text название_модели` (слоты: `text`, `vision`, `backup`, `pro`).",
        )


@bot.message_handler(commands=["stats"])
def stats_command(message):
    user_id = message.chat.id
    is_admin = (str(user_id) == str(ADMIN_ID)) if ADMIN_ID else True
    NL = chr(10)

    conn = sqlite3.connect("bot_stats.db")
    cur = conn.cursor()

    COST_PER_TOKEN = 0.352
    COST_PER_IMAGE = 16908.77

    if not is_admin:
        cur.execute(
            """
            SELECT
                COUNT(*),
                COALESCE(SUM(tokens_used), 0),
                SUM(CASE WHEN action_type IN ('image_gen', 'image_edit') THEN 1 ELSE 0 END),
                SUM(CASE WHEN action_type IN ('vision', 'image_vision') THEN 1 ELSE 0 END),
                SUM(CASE WHEN action_type = 'text' THEN 1 ELSE 0 END)
            FROM usage_logs
            WHERE user_id = ? AND action_type NOT IN ('visit', 'good_answer')
            """,
            (user_id,),
        )
        total_req, u_tokens, img_cnt, vis_cnt, txt_cnt = cur.fetchone()
        conn.close()

        spent_caps = int(
            round((u_tokens or 0) * COST_PER_TOKEN + (img_cnt or 0) * COST_PER_IMAGE)
        )
        spent_rub = round(spent_caps * 0.0002, 2)

        report = NL.join(
            [
                "✦ *Твоя статистика Yulia AI*",
                "───────────────",
                f"◈ *Запросов выполнено:* {total_req or 0}",
                f"◈ *Потрачено ресурсов:* ~{spent_caps:,} CAPS (~{spent_rub} ₽)",
                "",
                "✧ *По задачам:*",
                f"• Диалоги и поиск: {txt_cnt or 0}",
                f"• Разбор фото и задач: {vis_cnt or 0}",
                f"• Генерация картинок: {img_cnt or 0}",
            ]
        ).replace(",", " ")
        send_pretty_message(user_id, report)
        return

    cur.execute("SELECT value FROM bot_settings WHERE key = 'base_caps'")
    row_caps = cur.fetchone()
    base_caps = float(row_caps.__getitem__(0)) if row_caps else 2521353.0

    cur.execute("""
        SELECT
            COUNT(DISTINCT user_id),
            COUNT(*),
            COALESCE(SUM(tokens_used), 0),
            SUM(CASE WHEN action_type IN ('image_gen', 'image_edit') THEN 1 ELSE 0 END),
            SUM(CASE WHEN action_type IN ('vision', 'image_vision') THEN 1 ELSE 0 END),
            SUM(CASE WHEN action_type = 'text' THEN 1 ELSE 0 END)
        FROM usage_logs
        WHERE action_type NOT IN ('visit', 'good_answer')
        """)
    uniq_users, total_reqs, total_tokens, img_cnt, vis_cnt, txt_cnt = cur.fetchone()

    cur.execute("""
        SELECT
            user_id,
            MAX(username),
            MAX(first_name),
            COUNT(*),
            COALESCE(SUM(tokens_used), 0),
            SUM(CASE WHEN action_type IN ('image_gen', 'image_edit') THEN 1 ELSE 0 END)
        FROM usage_logs
        WHERE action_type NOT IN ('visit', 'good_answer')
        GROUP BY user_id
        ORDER BY MAX(id) DESC
        LIMIT 8
        """)
    recent_users = cur.fetchall()
    cur.execute("SELECT COUNT(*) FROM usage_logs WHERE action_type = 'good_answer'")
    good_cnt = cur.fetchone().__getitem__(0) or 0
    conn.close()

    spent_total = (total_tokens or 0) * COST_PER_TOKEN + (img_cnt or 0) * COST_PER_IMAGE
    rem_caps = max(0, int(round(base_caps - spent_total)))
    rem_rub = round(rem_caps * 0.0002, 2)

    lines = [
        "✦ *Статистика Yulia AI* ✦",
        "──────────────────",
        f"💰 *Точный остаток:* ~{rem_caps:,} CAPS (~{rem_rub} ₽)",
        f"👥 *Активных пользователей:* {uniq_users or 0}",
        f"⚡ *Всего запросов:* {total_reqs or 0}",
        f"🧮 *Токенов учтено:* {total_tokens or 0:,}",
        "",
        "✧ *По типам задач:*",
        f"  🎨 Генерация фото: *{img_cnt or 0}*",
        f"  👁 Разбор фото / скриншотов: *{vis_cnt or 0}*",
        f"  💬 Текст и поиск: *{txt_cnt or 0}*",
        f"  👍 Удачных ответов: *{good_cnt}*",
        "",
        "✧ *Расход по пользователям:*",
    ]
    if not recent_users:
        lines.append("  • _Пока нет запросов_")
    else:
        for uid, uname, fname, cnt, utok, uimg in recent_users:
            if not fname and not uname:
                try:
                    _c = bot.get_chat(uid)
                    fname = getattr(_c, "first_name", None)
                    uname = getattr(_c, "username", None)
                except Exception:
                    pass
            label = f"@{uname}" if uname else (fname or str(uid))
            u_spent = int(
                round((utok or 0) * COST_PER_TOKEN + (uimg or 0) * COST_PER_IMAGE)
            )
            u_rub = round(u_spent * 0.0002, 2)
            lines.append(f"  • {label}: {cnt} запр. (~{u_spent:,} CAPS / ~{u_rub} ₽)")

    report = NL.join(lines).replace(",", " ")
    card_buf = build_stats_card(
        rem_caps,
        rem_rub,
        uniq_users or 0,
        total_reqs or 0,
        total_tokens or 0,
        img_cnt or 0,
        vis_cnt or 0,
        txt_cnt or 0,
    )
    if card_buf:
        cap_lines = ["*Расход по пользователям:*"]
        if not recent_users:
            cap_lines.append("  • _Пока нет запросов_")
        else:
            for uid, uname, fname, cnt, utok, uimg in recent_users:
                if not fname and not uname:
                    try:
                        _c = bot.get_chat(uid)
                        fname = getattr(_c, "first_name", None)
                        uname = getattr(_c, "username", None)
                    except Exception:
                        pass
                label = f"@{uname}" if uname else (fname or str(uid))
                u_spent = int(
                    round((utok or 0) * COST_PER_TOKEN + (uimg or 0) * COST_PER_IMAGE)
                )
                u_rub = round(u_spent * 0.0002, 2)
                cap_lines.append(
                    f"  • {label}: {cnt} запр. (~{u_spent:,} CAPS / ~{u_rub} ₽)"
                )
        caption_txt = NL.join(cap_lines).replace(",", " ")
        try:
            card_url = upload_to_temp_host(card_buf.getvalue())
            bot.send_photo(
                user_id, card_url, caption=caption_txt, parse_mode="Markdown"
            )
        except Exception:
            card_buf.seek(0)
            bot.send_photo(
                user_id, card_buf, caption=caption_txt, parse_mode="Markdown"
            )
        except Exception as _card_err:
            logger.warning("Stats card send failed, fallback to text: %s", _card_err)
            send_pretty_message(user_id, report)
    else:
        send_pretty_message(user_id, report)


@bot.message_handler(commands=["balance"])
def set_balance_command(message):
    if message.chat.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        send_pretty_message(
            message.chat.id,
            "Укажи текущий баланс CAPS числом, например: `/balance 2732524`",
        )
        return
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = sqlite3.connect(STATS_DB)
    conn.execute(
        "INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('base_caps', ?)",
        (parts[1],),
    )
    conn.execute(
        "INSERT OR REPLACE INTO bot_settings (key, value) VALUES ('base_caps_ts', ?)",
        (now_str,),
    )
    conn.commit()
    conn.close()
    val_fmt = f"{int(parts[1]):,}".replace(",", " ")
    send_pretty_message(
        message.chat.id,
        f"✅ Стартовый баланс зафиксирован: *{val_fmt} CAPS*. Теперь `/stats` будет автоматически считать остаток!",
    )


@bot.message_handler(commands=["start"])
def start_message(message):
    user_id = message.chat.id
    log_usage(
        user_id,
        "visit",
        0,
        getattr(message.from_user, "username", None),
        getattr(message.from_user, "first_name", None),
    )
    try:
        bot.send_photo(user_id, "https://iili.io/oq9QW3g.png")
    except Exception as e:
        logger.warning("Welcome photo failed: %s", e)
    show_welcome(message)


def _start_reminder_worker():
    def _loop():
        import time as _t_rem

        while True:
            try:
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                conn = sqlite3.connect(STATS_DB)
                rows = conn.execute(
                    "SELECT id, user_id, text FROM reminders WHERE sent = 0 AND remind_at <= ?",
                    (now_str,),
                ).fetchall()
                for rid, uid, rtext in rows:
                    try:
                        bot.send_message(
                            uid,
                            f"🔔⏰ *НАПОМИНАНИЕ:*\n\n*{rtext}*",
                            parse_mode="Markdown",
                            disable_notification=False,
                        )
                    except Exception as _se:
                        logger.warning("Failed to send reminder %s: %s", rid, _se)
                    conn.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (rid,))
                if rows:
                    conn.commit()
                conn.close()
            except Exception as _re_loop:
                logger.warning("Reminder worker error: %s", _re_loop)
            _t_rem.sleep(10)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()


_start_reminder_worker()


def _try_handle_reminder(user_id, text):
    low = (text or "").strip().lower()
    if not any(
        low.startswith(p) or f" {p}" in low
        for p in ("напомни", "напомнить", "поставь напоминание", "создай напоминание")
    ):
        return None
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    parse_prompt = (
        f"Текущее время сервера (Москва): {now_str}.\n"
        f"Пользователь просит поставить напоминание: '{text}'\n"
        f"Верни СТРОГО JSON без markdown-обёрток вида: "
        f'{{"remind_at": "YYYY-MM-DD HH:MM:SS", "task": "текст напоминания"}}.\n'
        f"Если время не указано вообще, поставь через 1 час от текущего времени."
    )
    try:
        resp = call_ai_with_fallback(
            messages=[{"role": "user", "content": parse_prompt}],
            mode="text",
            temperature=0.0,
        )

        raw = (resp.choices.__getitem__(0).message.content or "").strip()
        raw = raw.replace("```json", "").replace("```", "").strip()
        import json as _json_rem

        data = _json_rem.loads(raw)
        remind_at = data.get("remind_at")
        task_text = (data.get("task") or text).strip()
        dt_obj = datetime.strptime(remind_at, "%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(STATS_DB)
        conn.execute(
            "INSERT INTO reminders (user_id, remind_at, text, sent) VALUES (?, ?, ?, 0)",
            (user_id, remind_at, task_text),
        )
        conn.commit()
        conn.close()
        pretty_time = dt_obj.strftime("%d.%m.%Y в %H:%M")
        return f"⏰ *Готово!* Напомню *{pretty_time}*: _{task_text}_"
    except Exception as _rem_err:
        logger.warning("Reminder parse error: %s", _rem_err)
        return None


def _try_handle_last_photo_edit(user_id, text):
    if user_id not in last_user_photos:
        return False
    low = (text or "").strip().lower()
    edit_words = (
        "измени",
        "изменить",
        "замени",
        "заменить",
        "поменяй",
        "поменять",
        "убери",
        "убрать",
        "удали",
        "удалить",
        "отредактируй",
        "сделай",
        "сделать",
        "преврати",
        "перерисуй",
        "добавь",
        "добавить",
        "фон на фото",
        "в стиле",
        "перекрась",
        "приклей",
        "на этом фото",
        "на последнем фото",
    )
    if not any(w in low for w in edit_words):
        return False
    in_f = f"voice_edit_in_{user_id}.jpg"
    out_f = f"voice_edit_out_{user_id}.png"
    try:
        bot.send_chat_action(user_id, "upload_photo")
        send_pretty_message(user_id, "🪄 *Редактирую твоё последнее фото…*")
        with open(in_f, "wb") as f_in:
            f_in.write(last_user_photos[user_id])
        with open(in_f, "rb") as img_f:
            ed_resp = client.images.edit(
                model="seedream-5-0-flash",
                image=img_f,
                prompt=text,
                size="1024x1024",
            )
        ed_data = ed_resp.data.__getitem__(0)
        if getattr(ed_data, "url", None):
            urllib.request.urlretrieve(ed_data.url, out_f)
        elif getattr(ed_data, "b64_json", None):
            with open(out_f, "wb") as f_out:
                f_out.write(base64.b64decode(ed_data.b64_json))
        else:
            raise ValueError("Empty image edit response")
        with open(out_f, "rb") as out_p:
            p_buf = compress_image_bytes(out_p.read())
        t_url = upload_to_temp_host(p_buf.getvalue())
        bot.send_photo(
            user_id,
            t_url,
            caption=f"✨ Готово! Задача: _{text}_",
            parse_mode="Markdown",
        )
        log_usage(user_id, "image_edit", 0)
        return True
    except Exception as _ve:
        logger.warning("Last photo edit failed: %s", _ve)
        return False
    finally:
        for _fn in (in_f, out_f):
            if os.path.exists(_fn):
                os.remove(_fn)


@bot.message_handler(content_types=["voice"])
def handle_voice(message):
    user_id = message.chat.id
    bot.send_chat_action(user_id, "typing")
    send_pretty_message(user_id, "🎙 *Распознаю голосовое сообщение…*")

    file_info = bot.get_file(message.voice.file_id)
    downloaded_file = download_telegram_file(file_info.file_path)

    voice_filename = f"voice_{user_id}.ogg"
    with open(voice_filename, "wb") as new_file:
        new_file.write(downloaded_file)

    with open(voice_filename, "rb") as audio_file:
        transcript = client.audio.transcriptions.create(
            model="whisper-1", file=audio_file
        )

    recognized_text = (transcript.text or "").strip()
    send_pretty_message(user_id, f"🎤 *Ты сказала:* _{recognized_text}_")
    if os.path.exists(voice_filename):
        os.remove(voice_filename)

    if not recognized_text:
        return

    rem_reply = _try_handle_reminder(user_id, recognized_text)
    if rem_reply:
        send_pretty_message(user_id, rem_reply)
        return

    if _try_handle_last_photo_edit(user_id, recognized_text):
        return

    img_prompt = extract_image_prompt(recognized_text)
    if img_prompt:
        generate_and_send_image(user_id, img_prompt)
        return

    answer = ask_claude(user_id, recognized_text)
    if not answer:
        return
    send_pretty_message(user_id, answer, reply_markup=build_answer_actions_kb())

    bot.send_chat_action(user_id, "record_voice")
    reply_audio_filename = f"reply_{user_id}.ogg"
    selected_voice = user_voices.get(user_id, "nova")

    speech_response = client.audio.speech.create(
        model="tts-1", voice=selected_voice, input=answer, response_format="opus"
    )
    speech_response.stream_to_file(reply_audio_filename)

    with open(reply_audio_filename, "rb") as voice_reply:
        bot.send_voice(user_id, voice_reply)

    if os.path.exists(reply_audio_filename):
        os.remove(reply_audio_filename)


def _merge_images_side_by_side(images_bytes_list):
    import io

    pil_images = [Image.open(io.BytesIO(b)).convert("RGB") for b in images_bytes_list]
    if len(pil_images) == 1:
        buf = io.BytesIO()
        pil_images[0].save(buf, format="JPEG", quality=92)
        return buf.getvalue()
    max_h = max(im.height for im in pil_images)
    resized = []
    for im in pil_images:
        if im.height != max_h:
            new_w = max(1, int(im.width * (max_h / im.height)))
            im = im.resize((new_w, max_h), Image.LANCZOS)
        resized.append(im)
    gap = 12
    total_w = sum(im.width for im in resized) + gap * (len(resized) - 1)
    canvas = Image.new("RGB", (total_w, max_h), (255, 255, 255))
    x_offset = 0
    for im in resized:
        canvas.paste(im, (x_offset, 0))
        x_offset += im.width + gap
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _process_photo_items(user_id, items_list):
    user_caption = " ".join(cap for _, cap in items_list if cap).strip()
    count = len(items_list)

    edit_keywords = (
        "измени",
        "изменить",
        "замени",
        "заменить",
        "поменяй",
        "поменять",
        "убери",
        "убрать",
        "удали",
        "удалить",
        "отредактируй",
        "сделай",
        "сделать",
        "преврати",
        "перерисуй",
        "добавь",
        "добавить",
        "фон на фото",
        "в стиле",
        "объедини",
        "совмести",
        "помести",
        "перенеси",
    )

    # 1. Режим редактирования / объединения фото
    if any(kw in user_caption.lower() for kw in edit_keywords):
        input_filename = f"edit_in_{user_id}.jpg"
        output_filename = f"edit_out_{user_id}.png"
        try:
            bot.send_chat_action(user_id, "upload_photo")
            status_msg = (
                f"🪄 *Объединяю и редактирую {count} фото…*"
                if count > 1
                else "🪄 *Обрабатываю фотографию…*"
            )
            send_pretty_message(user_id, status_msg)

            raw_images = []
            for fid, _ in items_list:
                f_info = bot.get_file(fid)
                f_bytes = download_telegram_file(f_info.file_path)
                if f_bytes:
                    raw_images.append(f_bytes)

            if not raw_images:
                raise ValueError("Telegram returned empty photo files")

            cap_low = user_caption.lower()
            style_transfer_words = (
                "как на первом",
                "как на 1",
                "с первого фото",
                "с 1 фото",
                "как на втором",
                "как на 2",
                "со второго фото",
                "со 2 фото",
                "прическ",
                "причёск",
                "стрижк",
                "волос",
                "одежд",
                "образ",
                "макияж",
                "цвет глаз",
                "в стиле первого",
                "в стиле второго",
            )
            is_style_transfer = len(raw_images) > 1 and any(
                w in cap_low for w in style_transfer_words
            )

            if is_style_transfer:
                # Если явно указано "на втором" / "на 2" — меняем второе фото по образцу первого
                if any(w in cap_low for w in ("на втором", "на 2", "на 2-м")):
                    ref_bytes = raw_images.__getitem__(0)
                    target_bytes = raw_images.__getitem__(1)
                else:
                    target_bytes = raw_images.__getitem__(0)
                    ref_bytes = raw_images.__getitem__(1)

                # 1. Просим Gemini точно описать стиль/причёску/детали с фото-образца
                ref_msg = build_vision_content(
                    ref_bytes,
                    f"Describe ONLY the specific visual attribute mentioned in this user request ({user_caption}) "
                    f"from this reference photo in vivid, concrete detail in English (e.g. exact hairstyle, length, texture, hair color, or clothing). "
                    f"Output 1-2 short descriptive sentences without mentioning the person's face.",
                )
                ref_resp = call_ai_with_fallback(
                    messages=[{"role": "user", "content": ref_msg}],
                    mode="vision",
                )

                ref_description = ref_resp.choices[0].message.content.strip()

                # 2. Отправляем в генерацию ТОЛЬКО целевое фото (без второго человека!)
                with open(input_filename, "wb") as f:
                    f.write(target_bytes)

                edit_prompt = (
                    f"Edit this single person portrait keeping their exact face, pose, and identity. "
                    f"Apply this exact look from the reference description: {ref_description}. "
                    f"Also follow any additional user instructions: {user_caption}"
                )
            else:
                merged_bytes = _merge_images_side_by_side(raw_images)
                with open(input_filename, "wb") as f:
                    f.write(merged_bytes)

                edit_prompt = user_caption
                if len(raw_images) > 1:
                    edit_prompt = (
                        f"Combine the elements from the left and right halves into one seamless realistic photo "
                        f"without borders or a white dividing line: {user_caption}"
                    )

            with open(input_filename, "rb") as image_file:
                edit_response = client.images.edit(
                    model="seedream-5-0-flash",
                    image=image_file,
                    prompt=edit_prompt,
                    size="1024x1024",
                )

            image_data = edit_response.data[0]
            if getattr(image_data, "url", None):
                urllib.request.urlretrieve(image_data.url, output_filename)
            elif getattr(image_data, "b64_json", None):
                with open(output_filename, "wb") as f:
                    f.write(base64.b64decode(image_data.b64_json))
            else:
                raise ValueError("Image API returned neither URL nor image data")

            with open(output_filename, "rb") as out_photo:
                photo_buf = compress_image_bytes(out_photo.read())
            temp_url = upload_to_temp_host(photo_buf.getvalue())
            bot.send_photo(
                user_id,
                temp_url,
                caption=f"✨ Готово! Задача: _{user_caption}_",
                parse_mode="Markdown",
            )
            log_usage(user_id, "image_edit", 0)
        except Exception as e:
            logger.exception("Photo editing failed for user %s: %s", user_id, e)
            try:
                send_pretty_message(
                    user_id,
                    "Не получилось обработать фотографию. Проверь подпись к фото "
                    "и попробуй ещё раз.",
                )
            except Exception:
                logger.exception(
                    "Could not notify user %s about photo failure", user_id
                )
        finally:
            for filename in (input_filename, output_filename):
                try:
                    if os.path.exists(filename):
                        os.remove(filename)
                except OSError:
                    logger.exception("Could not remove temporary file %s", filename)
        return

    # 2. Обычный режим: анализ одного или нескольких фото (задачи, текст, описание)
    try:
        bot.send_chat_action(user_id, "typing")
        status_msg = (
            f"🎨 *Обрабатываю {count} фото…*"
            if count > 1
            else "🎨 *Обрабатываю фотографию…*"
        )
        send_pretty_message(user_id, status_msg)

        raw_images = []
        for fid, _ in items_list:
            f_info = bot.get_file(fid)
            f_bytes = download_telegram_file(f_info.file_path)
            if f_bytes:
                raw_images.append(f_bytes)

        if not raw_images:
            raise ValueError("Telegram returned empty photo files")

        merged_bytes = _merge_images_side_by_side(raw_images)
        last_user_photos[user_id] = merged_bytes
        analysis_prompt = (
            user_caption
            if user_caption
            else "СТРОГО: читай ТОЛЬКО то, что реально видно на фрагментах картинки, ничего не придумывай. Сначала дословно выпиши условие каждой задачи с фото, затем реши. Если на нём есть учебные задачи, тест, формулы, код или текст задания — полностью расшифруй условие каждой задачи и дай подробное пошаговое решение с ответом. Если это обычное фото или схема — подробно опиши и объясни её."
        )

        if user_id not in user_histories:
            user_histories[user_id] = [
                {"role": "system", "content": get_system_prompt()}
            ]

        image_message = build_vision_content(merged_bytes, analysis_prompt)

        response = call_ai_with_fallback(
            messages=[
                {"role": "system", "content": get_system_prompt()},
                {"role": "user", "content": image_message},
            ],
            mode=("pro" if "олимпиад" in analysis_prompt.lower() else "vision"),
        )

        used_vis = getattr(getattr(response, "usage", None), "total_tokens", 0)
        log_usage(user_id, "image_vision", used_vis)
        answer = response.choices[0].message.content
        user_histories[user_id].append(
            {
                "role": "user",
                "content": f"[Пользователь отправил фото ({count} шт.): {analysis_prompt}]",
            }
        )
        user_histories[user_id].append({"role": "assistant", "content": answer})
        send_pretty_message(user_id, answer, reply_markup=build_answer_actions_kb())

        cap_low_vis = (user_caption or "").lower()
        want_visual = any(
            w in cap_low_vis
            for w in (
                "прикрепи фото",
                "покажи",
                "нарисуй",
                "визуализ",
                "сделай фото",
                "как будет выглядеть",
            )
        )
        if want_visual:
            try:
                bot.send_chat_action(user_id, "upload_photo")
                send_pretty_message(user_id, "🪄 *Визуализирую вариант на твоём фото…*")
                in_f = f"vis_edit_in_{user_id}.jpg"
                out_f = f"vis_edit_out_{user_id}.png"
                with open(in_f, "wb") as f_in:
                    f_in.write(merged_bytes)
                vis_prompt = (
                    f"Keep this exact room/scene from the photo, but realistically add the visual changes described by the user: {user_caption}. "
                    f"Main idea to visualize: {answer[:400]}"
                )
                with open(in_f, "rb") as img_f:
                    ed_resp = client.images.edit(
                        model="seedream-5-0-flash",
                        image=img_f,
                        prompt=vis_prompt,
                        size="1024x1024",
                    )
                ed_data = ed_resp.data.__getitem__(0)
                if getattr(ed_data, "url", None):
                    urllib.request.urlretrieve(ed_data.url, out_f)
                elif getattr(ed_data, "b64_json", None):
                    with open(out_f, "wb") as f_out:
                        f_out.write(base64.b64decode(ed_data.b64_json))
                with open(out_f, "rb") as out_p:
                    p_buf = compress_image_bytes(out_p.read())
                t_url = upload_to_temp_host(p_buf.getvalue())
                bot.send_photo(
                    user_id,
                    t_url,
                    caption="✨ *Пример визуализации на твоём фото*",
                    parse_mode="Markdown",
                )
                log_usage(user_id, "image_edit", 0)
            except Exception as _ve:
                logger.warning("Visual follow-up edit failed: %s", _ve)
            finally:
                for _fn in (
                    f"vis_edit_in_{user_id}.jpg",
                    f"vis_edit_out_{user_id}.png",
                ):
                    if os.path.exists(_fn):
                        os.remove(_fn)
    except Exception as e:
        logger.exception("Photo analysis failed for user %s: %s", user_id, e)
        try:
            send_pretty_message(
                user_id,
                "Не получилось получить или обработать фотографию. "
                "Проверь соединение и попробуй отправить её ещё раз.",
            )
        except Exception:
            logger.exception("Could not notify user %s about photo failure", user_id)


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    user_id = message.chat.id
    user_caption = message.caption if message.caption else ""
    if not message.photo:
        send_pretty_message(
            user_id, "Не удалось получить фотографию. Попробуй отправить её ещё раз."
        )
        return

    if not hasattr(handle_photo, "_media_group_buffer"):
        import threading

        handle_photo._media_group_buffer = {}
        handle_photo._media_group_timers = {}
        handle_photo._media_group_lock = threading.Lock()

    mg_id = getattr(message, "media_group_id", None)
    file_id = message.photo[-1].file_id

    if not mg_id:
        _process_photo_items(user_id, [(file_id, user_caption)])
        return

    import threading

    with handle_photo._media_group_lock:
        buf_list = handle_photo._media_group_buffer.setdefault(mg_id, [])
        buf_list.append((file_id, user_caption))
        old_timer = handle_photo._media_group_timers.get(mg_id)
        if old_timer is not None:
            old_timer.cancel()

        def _flush_group(group_key=mg_id, target_uid=user_id):
            with handle_photo._media_group_lock:
                items = handle_photo._media_group_buffer.pop(group_key, [])
                handle_photo._media_group_timers.pop(group_key, None)
            if items:
                _process_photo_items(target_uid, items)

        timer = threading.Timer(1.5, _flush_group)
        handle_photo._media_group_timers[mg_id] = timer
        timer.start()


# Новое: обработка PDF, Word (.docx) и текстовых (.txt) документов
@bot.message_handler(content_types=["document"])
def handle_document(message):
    user_id = message.chat.id
    doc = message.document
    file_name = doc.file_name
    ext = os.path.splitext(file_name)[
        1
    ].lower()  # Узнаём расширение файла (.pdf, .docx, .txt)

    if ext in [".png", ".jpg", ".jpeg", ".webp"]:
        try:
            with keep_typing(user_id, "typing"):
                send_pretty_message(user_id, f"🖼 *Изучаю изображение «{file_name}»…*")
                file_info = bot.get_file(doc.file_id)
                raw_bytes = download_telegram_file(file_info.file_path)
                # Оптимизируем разрешение до 1600px (текст и формулы идеально читаются)
                caption_q = (
                    message.caption or ""
                ).strip() or "Внимательно прочитай текст и формулы на изображении и подробно выполни все задания или ответь на вопрос."
                if user_id not in user_histories:
                    user_histories[user_id] = [
                        {"role": "system", "content": get_system_prompt()}
                    ]
                img_msg = build_vision_content(raw_bytes, caption_q)
                resp = call_ai_with_fallback(
                    messages=[
                        {"role": "system", "content": get_system_prompt()},
                        {"role": "user", "content": img_msg},
                    ],
                    mode=("pro" if "олимпиад" in caption_q.lower() else "vision"),
                )

                used_v = getattr(getattr(resp, "usage", None), "total_tokens", 0)
                log_usage(
                    user_id,
                    "image_vision",
                    used_v,
                    getattr(message.from_user, "username", None),
                    getattr(message.from_user, "first_name", None),
                )
                ans = resp.choices[0].message.content
                user_histories[user_id].append(
                    {
                        "role": "user",
                        "content": f"[Файл-изображение {file_name}: {caption_q}]",
                    }
                )
                user_histories[user_id].append({"role": "assistant", "content": ans})
                send_pretty_message(user_id, ans)

        except Exception as e:
            logger.exception("Image document failed for user %s: %s", user_id, e)
            send_pretty_message(
                user_id,
                "⚠️ Не удалось прочитать изображение из файла. Попробуй отправить его ещё раз.",
            )
        return

    if ext not in [".pdf", ".docx", ".txt"]:
        send_pretty_message(
            user_id,
            "Пока я читаю документы PDF, DOCX, TXT и изображения (PNG, JPG, WEBP). "
            "Пришли файл в одном из этих форматов.",
        )
        return

    bot.send_chat_action(user_id, "typing")
    send_pretty_message(user_id, f"📄 *Изучаю документ «{file_name}»…*")

    try:
        # 1. Скачиваем файл из Telegram
        file_info = bot.get_file(doc.file_id)
        downloaded_file = download_telegram_file(file_info.file_path)
        temp_path = f"temp_{user_id}_{file_name}"

        with open(temp_path, "wb") as f:
            f.write(downloaded_file)

        # 2. Извлекаем текст в зависимости от формата
        extracted_text = ""
        if ext == ".pdf":
            reader = PdfReader(temp_path)
            for page in reader.pages:
                extracted_text += (page.extract_text() or "") + "\n"
        elif ext == ".docx":
            word_doc = docx.Document(temp_path)
            for para in word_doc.paragraphs:
                extracted_text += para.text + "\n"
        elif ext == ".txt":
            with open(temp_path, "r", encoding="utf-8") as f:
                extracted_text = f.read()

        os.remove(temp_path)  # Удаляем временный файл с диска

        if not extracted_text.strip():
            send_pretty_message(
                user_id,
                "Не удалось извлечь текст из документа. Возможно, это скан "
                "или файл не содержит текстового слоя.",
            )
            return

        # Ограничиваем объём до 30 000 символов для аккуратной передачи в память
        short_text = extracted_text[:30000]

        # 3. Сохраняем содержимое файла в память диалога пользователя
        if user_id not in user_histories:
            user_histories[user_id] = [
                {"role": "system", "content": get_system_prompt()}
            ]

        user_prompt = (
            message.caption
            if message.caption
            else "Сделай краткую, понятную выжимку из этого документа по пунктам и будь готов отвечать на мои вопросы по нему."
        )
        full_message = f"Пользователь загрузил документ «{file_name}». Вот его содержимое:\n\n{short_text}\n\nЗадание пользователя: {user_prompt}"

        send_pretty_message(user_id, "Формирую ответ…")
        answer = ask_claude(user_id, full_message)
        send_pretty_message(user_id, answer)

    except Exception as e:
        print(f"Document processing failed for user {user_id}: {e}")
        send_pretty_message(
            user_id,
            "Не удалось извлечь текст из этого файла (возможно, внутри только картинки или скан). Попробуй сделать скриншот страницы и отправить его как фото!",
        )


@bot.callback_query_handler(
    func=lambda call: call.data in ("ask_clear_mem", "show_my_stats")
)
def handle_soft_menu_callbacks(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass
    if call.data == "ask_clear_mem":
        request_memory_clear(call.message.chat.id)
    elif call.data == "show_my_stats":
        stats_command(call.message)


@bot.callback_query_handler(
    func=lambda call: call.data.startswith(("settings_", "refine_", "good_answer"))
    or call.data in {"confirm_clear", "cancel_clear"}
)
def callback_settings(call):
    user_id = call.message.chat.id

    if call.data == "settings_voice":
        switch_voice_for_user(user_id)
    elif call.data == "settings_clear":
        request_memory_clear(user_id)
    elif call.data == "confirm_clear":
        if user_id in pending_memory_clear:
            clear_memory_confirmed(user_id)
        else:
            send_pretty_message(
                user_id,
                "Запрос на очистку уже закрыт. История разговора не изменена.",
                reply_markup=types.ReplyKeyboardRemove(),
            )
    elif call.data == "cancel_clear":
        pending_memory_clear.discard(user_id)
        send_pretty_message(
            user_id,
            "Очистка отменена. История и настройки сохранены.",
            reply_markup=types.ReplyKeyboardRemove(),
        )
    elif call.data == "good_answer":
        uname = getattr(call.from_user, "username", None)
        fname = getattr(call.from_user, "first_name", None)
        log_usage(user_id, "good_answer", 0, uname, fname)
        try:
            bot.edit_message_reply_markup(
                chat_id=user_id,
                message_id=call.message.message_id,
                reply_markup=build_answer_actions_kb(liked=True),
            )
        except Exception:
            pass
        bot.answer_callback_query(call.id, text="Спасибо! Сохранено в статистику 👍")
        return
    elif call.data == "good_answer_done":
        bot.answer_callback_query(call.id, text="Этот ответ уже отмечен 👍")
        return
    elif call.data in ("refine_short", "refine_detail", "refine_simple", "refine_alt"):
        refine_prompts = {
            "refine_short": "Сократи свой предыдущий ответ: оставь только самую суть и ключевые выводы без воды.",
            "refine_detail": "Раскрой свой предыдущий ответ подробнее: добавь важные детали, пошаговое объяснение и конкретные примеры.",
            "refine_simple": "Объясни свой предыдущий ответ максимально простым и понятным языком, без сложных терминов.",
            "refine_alt": "Предложи другой, альтернативный вариант решения или формулировки по сравнению с предыдущим ответом.",
        }
        bot.answer_callback_query(call.id, text="Переделываю ответ…")
        bot.send_chat_action(user_id, "typing")
        refined_answer = ask_claude(user_id, refine_prompts[call.data])
        if refined_answer:
            send_pretty_message(
                user_id, refined_answer, reply_markup=build_answer_actions_kb()
            )
        return

    bot.answer_callback_query(call.id)


def build_answer_actions_kb(liked=False):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(text="✂️ Короче", callback_data="refine_short"),
        types.InlineKeyboardButton(text="📖 Подробнее", callback_data="refine_detail"),
        types.InlineKeyboardButton(text="💡 Проще", callback_data="refine_simple"),
        types.InlineKeyboardButton(
            text="🔄 Другой вариант", callback_data="refine_alt"
        ),
    )
    like_btn = (
        types.InlineKeyboardButton(
            text="✅ Отмечено как удачный", callback_data="good_answer_done"
        )
        if liked
        else types.InlineKeyboardButton(text="👍 Удачно", callback_data="good_answer")
    )
    kb.row(like_btn)
    return kb


@bot.message_handler(content_types=["text"])
def handle_text(message):
    user_id = message.chat.id
    text = (message.text or "").strip()
    if not text:
        return

    rem_reply = _try_handle_reminder(user_id, text)
    if rem_reply:
        send_pretty_message(user_id, rem_reply)
        return

    if _try_handle_last_photo_edit(user_id, text):
        return

    img_prompt = extract_image_prompt(text)
    if img_prompt:
        generate_and_send_image(user_id, img_prompt)
        return

    bot.send_chat_action(user_id, "typing")
    import re as _re_url

    urls = _re_url.findall(r"https?://[^\s<>\"']+", text)
    if urls:
        page_data = fetch_url_text(urls[0])
        text_for_ai = (
            f"{text}\n\n"
            f"[РЕАЛЬНОЕ СОДЕРЖИМОЕ СТРАНИЦЫ {urls[0]}]:\n{page_data}\n\n"
            f"[ИНСТРУКЦИЯ: Проанализируй ИСКЛЮЧИТЕЛЬНО приведённый выше реальный текст этой страницы. Запрещено выдумывать то, чего нет в этом тексте.]"
        )
        answer = ask_claude(user_id, text_for_ai)
    else:
        answer = ask_claude(user_id, text)
    if answer:
        send_pretty_message(user_id, answer, reply_markup=build_answer_actions_kb())


_last_poll_heartbeat = time.time()


def _start_polling_watchdog():
    def _watch():
        global _last_poll_heartbeat
        while True:
            time.sleep(60)
            try:
                bot.get_me()
                _last_poll_heartbeat = time.time()
            except Exception as _we:
                logger.warning("Watchdog ping failed: %s", _we)
            if time.time() - _last_poll_heartbeat > 180:
                logger.error(
                    "Polling watchdog triggered (>180s). Exiting for systemd restart..."
                )
                os._exit(1)

    threading.Thread(target=_watch, daemon=True).start()


print("Мультимодальный бот с генерацией картинок и авто-резервом запущен!")
_start_polling_watchdog()

while True:
    try:
        _last_poll_heartbeat = time.time()
        apihelper.proxy = {
            "https": "socks5h://127.0.0.1:1080",
            "http": "socks5h://127.0.0.1:1080",
        }
        telebot.apihelper.CONNECT_TIMEOUT = 20
        telebot.apihelper.READ_TIMEOUT = 45
        bot.polling(none_stop=False, interval=1.0, timeout=30, long_polling_timeout=20)
    except Exception as _pe:
        logger.warning("Polling reconnect: %s", _pe)
        time.sleep(2.0)
