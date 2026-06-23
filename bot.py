"""
Username Finder Bot — всё в одном файле.

Изменения по сравнению с разбитой на модули версией:
1. ИСПРАВЛЕН рендер баннеров:
   - раньше при отсутствии DejaVuSans.ttf в системе Pillow откатывался на
     ImageFont.load_default() — это крошечный нерастягиваемый битмап-шрифт,
     который при отрисовке на большом изображении превращается в "кубики"/мусор.
     Теперь шрифт ищется по расширенному списку путей, а если не найден —
     используется bundled-фоллбэк через load_default(size=...) (Pillow >= 10.1),
     либо явная ошибка с понятным сообщением, а не "кубики".
   - раньше высота холста (H) была захардкожена (620px), и если строк в баннере
     было больше, чем рассчитано — панели наезжали друг на друга, текст вылезал
     за края и масштаб "расползался". Теперь высота считается ДИНАМИЧЕСКИ
     под количество строк, баннер всегда читаем независимо от контента.

2. Бот теперь САМ ищет свободные юзернеймы:
   - При выборе "5/6/7 Букв" бот генерирует случайные кандидаты нужной длины
     и проверяет их через getChat (один запрос — один кандидат, с задержкой
     между запросами, чтобы не получить flood-ban от Telegram), и присылает
     пользователю список найденных свободных ников.
   - "Поиск по слову" теперь тоже сам подбирает доступные варианты на основе
     слова (само слово + слово с цифрами/подчёркиванием), а не просто проверяет
     один введённый пользователем ник.

Запуск:
    pip install -r requirements.txt   (aiogram, pillow)
    export BOT_TOKEN="..."
    python3 bot.py
"""

import asyncio
import io
import json
import logging
import os
import random
import re
import string
import threading
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, BufferedInputFile, ReplyKeyboardMarkup, KeyboardButton, \
    ReplyKeyboardRemove, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

# =====================================================================================
# CONFIG
# =====================================================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError(
        "Переменная окружения BOT_TOKEN не задана. "
        "Укажи её в Railway: Settings → Variables → BOT_TOKEN."
    )

SUPPORT_CONTACTS = ["@HEPATOB", "@qqqqrent"]

# Числовые ID админов (Bot API не резолвит @username в ID, если человек не писал боту)
# Числовые ID админов (Bot API не резолвит @username в ID, если человек не писал боту)
ADMIN_IDS = [
    761515964,  # @HEPATOB
    # 987654321,  # @qqqqrent — впиши реальный ID, когда он напишет боту /start
]

DEFAULT_FREE_SEARCHES = 10
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "users.json")

# Сколько свободных ников пытаемся найти за один клик и сколько максимум попыток делаем
AUTOSEARCH_TARGET_FOUND = 3
AUTOSEARCH_MAX_ATTEMPTS = 40
AUTOSEARCH_DELAY_SECONDS = 0.8  # пауза между запросами, чтобы не словить FloodWait


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# =====================================================================================
# DATABASE (простая JSON "база")
# =====================================================================================

_lock = threading.Lock()


def _ensure_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    if not os.path.exists(DB_PATH):
        with open(DB_PATH, "w", encoding="utf-8") as f:
            json.dump({}, f)


def _load():
    _ensure_db()
    with open(DB_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _save(data):
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_user(user_id: int, username: str | None = None, full_name: str = ""):
    with _lock:
        data = _load()
        uid = str(user_id)
        if uid not in data:
            data[uid] = {
                "username": username or "—",
                "full_name": full_name,
                "searches_left": DEFAULT_FREE_SEARCHES,
                "premium": False,
                "premium_until": None,
                "registered_at": datetime.utcnow().isoformat(),
            }
            _save(data)
        else:
            if username:
                data[uid]["username"] = username
            data[uid]["full_name"] = full_name or data[uid].get("full_name", "")
            _check_premium_expiry(data[uid])
            _save(data)
        return data[uid]


def _check_premium_expiry(user: dict):
    until = user.get("premium_until")
    if until and user.get("premium"):
        try:
            if datetime.fromisoformat(until) < datetime.utcnow():
                user["premium"] = False
                user["premium_until"] = None
        except ValueError:
            pass


def find_user_by_username(username: str):
    username = username.lstrip("@").lower()
    with _lock:
        data = _load()
        for uid, user in data.items():
            stored = (user.get("username") or "").lower()
            if stored == username:
                return int(uid), user
        return None


def decrement_search(user_id: int) -> bool:
    with _lock:
        data = _load()
        uid = str(user_id)
        if uid not in data:
            return False
        user = data[uid]
        _check_premium_expiry(user)
        if user.get("premium"):
            _save(data)
            return True
        if user.get("searches_left", 0) <= 0:
            return False
        user["searches_left"] -= 1
        _save(data)
        return True


def grant_premium_days(user_id: int, days: int):
    with _lock:
        data = _load()
        uid = str(user_id)
        if uid not in data:
            return None
        user = data[uid]
        _check_premium_expiry(user)

        now = datetime.utcnow()
        current_until = user.get("premium_until")
        base = now
        if user.get("premium") and current_until:
            try:
                stored_until = datetime.fromisoformat(current_until)
                if stored_until > now:
                    base = stored_until
            except ValueError:
                pass

        new_until = base + timedelta(days=days)
        user["premium"] = True
        user["premium_until"] = new_until.isoformat()
        _save(data)
        return user


def add_searches(user_id: int, amount: int):
    with _lock:
        data = _load()
        uid = str(user_id)
        if uid not in data:
            return None
        data[uid]["searches_left"] = data[uid].get("searches_left", 0) + amount
        _save(data)
        return data[uid]


# =====================================================================================
# BANNERS (PNG через Pillow) — ИСПРАВЛЕНО: динамическая высота + надёжная загрузка шрифта
# =====================================================================================

BG_TOP = (18, 18, 28)
BG_BOTTOM = (28, 18, 46)
ACCENT_SOFT = (90, 200, 255)
WHITE = (240, 240, 245)
GRAY = (160, 160, 175)
GREEN = (90, 230, 150)
RED = (255, 100, 100)

W = 1000  # ширина фиксирована, высота теперь считается динамически

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}

# Расширенный список путей — на разных дистрибутивах/системах шрифт лежит по-разному
_FONT_PATHS_REGULAR = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "C:\\Windows\\Fonts\\arial.ttf",
]
_FONT_PATHS_BOLD = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:\\Windows\\Fonts\\arialbd.ttf",
]


def _font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    """
    Надёжная загрузка шрифта нужного размера.
    Раньше при отсутствии файла шрифта тут тихо подставлялся load_default() —
    битмап-шрифт фиксированного крошечного размера, который на большом холсте
    выглядит как "кубики"/нечитаемый мусор. Теперь:
      1) пробуем все известные пути к TrueType-шрифту нужного размера;
      2) если ничего не найдено — пробуем load_default(size=...) (Pillow>=10.1),
         который умеет масштабироваться;
      3) и только если совсем ничего не вышло — берём обычный load_default(),
         но хотя бы предупреждаем в логах, что текст может выглядеть плохо.
    """
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]

    paths = _FONT_PATHS_BOLD if bold else _FONT_PATHS_REGULAR
    for path in paths:
        try:
            font = ImageFont.truetype(path, size)
            _FONT_CACHE[key] = font
            return font
        except Exception:
            continue

    # Pillow 10.1+ умеет масштабировать дефолтный шрифт
    try:
        font = ImageFont.load_default(size=size)
        _FONT_CACHE[key] = font
        return font
    except TypeError:
        pass

    log.warning(
        "Не найден ни один TrueType-шрифт на диске — текст на баннерах будет "
        "мелким/нечитаемым. Установи пакет fonts-dejavu-core: "
        "apt-get install -y fonts-dejavu-core"
    )
    font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _gradient_bg(height: int) -> Image.Image:
    img = Image.new("RGB", (W, height), BG_TOP)
    draw = ImageDraw.Draw(img)
    for y in range(height):
        t = y / height
        r = int(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t)
        g = int(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t)
        b = int(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))
    return img


def _rounded_panel(img: Image.Image, xy, radius=18, fill=(255, 255, 255, 30)):
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.rounded_rectangle(xy, radius=radius, fill=fill)
    composited = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    img.paste(composited)


def _card_banner(title: str, rows: list[tuple[str, str, tuple]], subtitle: str | None = None) -> bytes:
    """
    Общий шаблон карточки. Высота холста теперь считается под фактическое
    количество строк, поэтому панели никогда не наезжают друг на друга и не
    обрезаются — независимо от того, сколько строк передано.
    """
    row_h = 100
    top_offset = 130 + (60 if subtitle else 30)
    bottom_margin = 90
    H = top_offset + row_h * len(rows) + bottom_margin
    H = max(H, 360)

    img = _gradient_bg(H)
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.ellipse([W - 260, -80, W + 60, 220], fill=(124, 92, 255, 40))
    odraw.ellipse([-100, H - 200, 220, H + 100], fill=(90, 200, 255, 30))
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(img)

    title_font = _font(46, bold=True)
    sub_font = _font(24)
    label_font = _font(26)
    value_font = _font(30, bold=True)
    small_font = _font(22)

    draw.text((50, 40), title, font=title_font, fill=WHITE)
    draw.line([(50, 105), (W - 50, 105)], fill=(255, 255, 255, 40), width=2)

    y = 130
    if subtitle:
        draw.text((50, y), subtitle, font=sub_font, fill=GRAY)
        y += 60
    else:
        y += 30

    for label, value, color in rows:
        _rounded_panel(img, (50, y, W - 50, y + 80), radius=18)
        draw.text((80, y + 14), label, font=label_font, fill=GRAY)
        draw.text((80, y + 44), value, font=value_font, fill=color)
        y += row_h

    draw.text((50, H - 50), "Username Finder Bot", font=small_font, fill=(255, 255, 255, 90))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


def build_profile_banner(username: str, user_id: int, searches_left: int, premium: bool, premium_until: str | None = None) -> bytes:
    premium_value = "Не активен"
    if premium:
        premium_value = f"до {premium_until}" if premium_until else "Активен"

    rows = [
        ("Никнейм", f"@{username}" if username and username != "—" else "не указан", WHITE),
        ("ID", str(user_id), WHITE),
        ("Осталось запросов", str(searches_left) if not premium else "безлимит", WHITE),
        ("Премиум", premium_value, GREEN if premium else RED),
    ]
    return _card_banner("ПРОФИЛЬ", rows)


def build_support_banner(contacts: list[str]) -> bytes:
    row_h = 120
    H = 220 + row_h * len(contacts) + 90
    H = max(H, 360)

    img = _gradient_bg(H)
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.ellipse([-150, -150, 250, 250], fill=(90, 200, 255, 35))
    odraw.ellipse([W - 300, H - 300, W + 100, H + 100], fill=(124, 92, 255, 40))
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(img)

    title_font = _font(46, bold=True)
    sub_font = _font(24)
    contact_font = _font(34, bold=True)
    small_font = _font(22)

    draw.text((50, 40), "ПОДДЕРЖКА", font=title_font, fill=WHITE)
    draw.line([(50, 105), (W - 50, 105)], fill=(255, 255, 255, 40), width=2)
    draw.text((50, 130), "Если возник вопрос или проблема — напишите нам:", font=sub_font, fill=GRAY)

    y = 220
    for contact in contacts:
        _rounded_panel(img, (50, y, W - 50, y + 90), radius=20)
        draw.text((80, y + 28), contact, font=contact_font, fill=ACCENT_SOFT)
        y += row_h

    draw.text((50, H - 50), "Username Finder Bot", font=small_font, fill=(255, 255, 255, 90))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


def build_admin_menu_banner() -> bytes:
    rows = [
        ("Раздел", "Выдача премиума и запросов", ACCENT_SOFT),
        ("Доступ", "Только администраторы", GREEN),
    ]
    return _card_banner("АДМИН-ПАНЕЛЬ", rows, subtitle="Выбери, что хочешь выдать пользователю:")


def build_grant_result_banner(kind: str, username: str, user_id: int, amount, new_state: str) -> bytes:
    title = "ПРЕМИУМ ВЫДАН" if kind == "premium" else "ЗАПРОСЫ ВЫДАНЫ"
    amount_label = "Срок" if kind == "premium" else "Добавлено"
    amount_value = f"{amount} дней" if kind == "premium" else f"+{amount} запросов"

    rows = [
        ("Пользователь", f"@{username}", WHITE),
        ("ID", str(user_id), WHITE),
        (amount_label, amount_value, ACCENT_SOFT),
        ("Текущий статус", new_state, GREEN),
    ]
    return _card_banner(title, rows)


def build_autosearch_banner(length: int, found: list[str]) -> bytes:
    rows = [(f"Найден #{i+1}", f"@{name}", GREEN) for i, name in enumerate(found)] or [("Результат", "Ничего не найдено", RED)]
    return _card_banner(f"СВОБОДНЫЕ НИКИ ({length} симв.)", rows, subtitle="Бот сам проверил случайные варианты:")


# =====================================================================================
# KEYBOARDS
# =====================================================================================

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="👤 Профиль"), KeyboardButton(text="🔍 Поиск")],
        [KeyboardButton(text="🛟 Поддержка")],
    ],
    resize_keyboard=True,
)

SEARCH_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="5 Букв"), KeyboardButton(text="6 Букв"), KeyboardButton(text="7 Букв")],
        [KeyboardButton(text="🔠 Поиск по частице")],
        [KeyboardButton(text="⬅️ Назад")],
    ],
    resize_keyboard=True,
)

ADMIN_GIVE_MENU = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(text="⭐ Премиум", callback_data="give_premium"),
            InlineKeyboardButton(text="🔍 Запросы", callback_data="give_searches"),
        ]
    ]
)

BUY_PREMIUM_MENU = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="⭐ Купить премиум", url="https://t.me/HEPATOB")]
    ]
)

REMOVE = ReplyKeyboardRemove()


# =====================================================================================
# BOT
# =====================================================================================

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


class SearchStates(StatesGroup):
    waiting_for_particle = State()


class AdminStates(StatesGroup):
    waiting_for_premium_input = State()
    waiting_for_searches_input = State()


async def _telegram_username_available(username: str) -> bool | None:
    """
    Проверка занятости через Bot API getChat.
    Если чат найден — занят, если ошибка "chat not found" — свободен.
    """
    try:
        await bot.get_chat(f"@{username}")
        return False  # нашли — занят
    except TelegramBadRequest as e:
        if "chat not found" in str(e).lower() or "username not occupied" in str(e).lower():
            return True  # не нашли — свободен
        return None
    except Exception as e:
        log.warning("Error checking username %s: %s", username, e)
        return None


# Согласные и гласные для генерации произносимых сочетаний по паттерну
# согласная-гласная (CV-CV-CV...) — даёт огромное количество уникальных,
# но при этом читаемых вариантов, а не 30 одних и тех же словарных слов,
# которые на Telegram давно заняты.
_CONSONANTS = list("bcdfgklmnprstvz")
_VOWELS = list("aeiou")

# Несколько готовых "брендовых" слов — используются редко, как разбавка
_PRETTY_WORDS = [
    "shadow", "phantom", "blaze", "raven", "viper", "cobra",
    "crystal", "silver", "golden", "swift", "rapid", "stellar",
]


def _build_pretty_candidate(length: int) -> str:
    """
    Генерирует произносимый юзернейм нужной длины. Паттерн гласная/согласная
    НЕ жёстко чередуется (CVCVC), а выбирается случайно с запретом трёх
    одинаковых типов подряд (чтобы оставалось читаемо) — это даёт намного
    больше уникальных комбинаций, что критично для коротких (5 симв.) ников,
    где строгое чередование даёт слишком маленькое пространство вариантов
    и почти всё там уже занято.
    """
    if length >= 6 and random.random() < 0.1:
        same_len = [w for w in _PRETTY_WORDS if len(w) == length]
        if same_len:
            return random.choice(same_len)

    chars = []
    last_two_types = []  # 'c' или 'v', чтобы не было 3+ одинаковых подряд
    for _ in range(length):
        if len(last_two_types) >= 2 and last_two_types[-1] == last_two_types[-2]:
            # третий подряд того же типа запрещаем — выбираем противоположный
            t = "v" if last_two_types[-1] == "c" else "c"
        else:
            t = random.choice(["c", "v"])
        pool = _CONSONANTS if t == "c" else _VOWELS
        chars.append(random.choice(pool))
        last_two_types.append(t)

    return "".join(chars)[:length]



def _build_particle_candidate(particle: str) -> str:
    """
    Собирает красивый короткий юзернейм с заданной частицей.
    Итоговая длина: 5-10 символов (не длиннее), только буквы.
    Частица ставится в начало или конец; приставка/суффикс — осмысленный слог,
    а не рандомный набор букв.
    """
    particle = particle.lower()
    p_len = len(particle)

    # Если сама частица уже 5+ символов — возвращаем её саму как один из вариантов
    # (будет проверена как есть), а в других вызовах добавим короткий аффикс.
    target_total = random.randint(max(5, p_len), min(10, p_len + 5))
    budget = target_total - p_len

    if budget <= 0:
        # Частица уже длинная — возвращаем её саму
        return particle[:10]

    # Набор коротких осмысленных слогов для аффиксов
    NICE_AFFIXES = [
        "x", "v", "z",
        "ex", "ox", "ix",
        "ka", "ko", "ke",
        "la", "le", "li",
        "ma", "me", "mo",
        "ra", "re", "ri", "ro",
        "ta", "te", "to",
        "na", "ne", "no",
        "va", "vi", "vo",
        "ya", "yo",
        "aka", "elo", "ovi",
        "ika", "oke", "aro",
    ]
    # Фильтруем: аффикс должен точно влезать в бюджет
    fitting = [a for a in NICE_AFFIXES if len(a) == budget]
    if not fitting:
        # Если точного совпадения нет — берём любой не длиннее budget и урезаем
        fitting = [a for a in NICE_AFFIXES if len(a) <= budget]
    if not fitting:
        fitting = ["x"]

    affix = random.choice(fitting)

    position = random.choice(["prefix", "suffix"])
    if position == "prefix":
        result = affix + particle
    else:
        result = particle + affix

    return result[:10]


PARTICLE_SEARCH_TARGET_FOUND = 5
PARTICLE_SEARCH_MAX_ATTEMPTS = 60


def _random_candidate(length: int) -> str:
    """Красивый юзернейм нужной длины: только буквы, без цифр и подчёркиваний."""
    return _build_pretty_candidate(max(length, 5))





async def _autosearch(candidates: list[str], target_found: int, max_attempts: int) -> list[str]:
    found: list[str] = []
    attempts = 0
    for candidate in candidates:
        if len(found) >= target_found or attempts >= max_attempts:
            break
        attempts += 1
        available = await _telegram_username_available(candidate)
        if available:
            found.append(candidate)
        await asyncio.sleep(AUTOSEARCH_DELAY_SECONDS)
    return found


# ---------------------- /start ----------------------

@dp.message(CommandStart())
async def cmd_start(message: Message):
    user = message.from_user
    get_user(user.id, username=user.username, full_name=user.full_name)
    log.info("Пользователь @%s (ID: %s) написал /start.", user.username, user.id)
    await message.answer(
        f"Привет, {user.full_name}! 👋\n\n"
        "Я бот для проверки занятости юзернеймов в Telegram.\n"
        "Выбери действие на клавиатуре ниже:",
        reply_markup=MAIN_MENU,
    )


# ---------------------- Профиль ----------------------

@dp.message(F.text == "👤 Профиль")
async def show_profile(message: Message):
    user = message.from_user
    data = get_user(user.id, username=user.username, full_name=user.full_name)

    premium = data.get("premium", False)
    premium_until_raw = data.get("premium_until")
    premium_until_fmt = None
    if premium and premium_until_raw:
        try:
            premium_until_fmt = datetime.fromisoformat(premium_until_raw).strftime("%d.%m.%Y")
        except ValueError:
            premium_until_fmt = None

    banner = build_profile_banner(
        username=data.get("username", "—"),
        user_id=user.id,
        searches_left=data.get("searches_left", 0),
        premium=premium,
        premium_until=premium_until_fmt,
    )

    premium_line = "❌ не активен"
    if premium:
        premium_line = f"✅ активен (до {premium_until_fmt})" if premium_until_fmt else "✅ активен"

    caption = (
        "<b>👤 Твой профиль</b>\n\n"
        f"Никнейм: @{data.get('username', '—')}\n"
        f"ID: <code>{user.id}</code>\n"
        f"Осталось запросов: <b>{'∞' if premium else data.get('searches_left', 0)}</b>\n"
        f"Премиум: {premium_line}"
    )

    await message.answer_photo(
        BufferedInputFile(banner, filename="profile.png"),
        caption=caption,
        reply_markup=BUY_PREMIUM_MENU,
    )
    await message.answer("Главное меню:", reply_markup=MAIN_MENU)


# ---------------------- Поддержка ----------------------

@dp.message(F.text == "🛟 Поддержка")
async def show_support(message: Message):
    banner = build_support_banner(SUPPORT_CONTACTS)
    contacts_text = " | ".join(SUPPORT_CONTACTS)
    await message.answer_photo(
        BufferedInputFile(banner, filename="support.png"),
        caption=f"<b>🛟 Поддержка</b>\n\nСвяжись с нами: {contacts_text}",
        reply_markup=MAIN_MENU,
    )


# ---------------------- Поиск: меню ----------------------

@dp.message(F.text == "🔍 Поиск")
async def search_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "🔍 <b>Вы перешли в режим поиска юзернеймов</b>\n\n"
        "Выбери длину — бот сам подберёт и проверит случайные свободные ники, "
        "либо выбери «Поиск по частице», чтобы найти ник с нужным словом:",
        reply_markup=SEARCH_MENU,
    )


@dp.message(F.text == "⬅️ Назад")
async def search_back(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Главное меню:", reply_markup=MAIN_MENU)


# ---------------------- Поиск: бот сам подбирает по длине ----------------------

@dp.message(F.text.in_({"5 Букв", "6 Букв", "7 Букв"}))
async def search_by_length(message: Message, state: FSMContext):
    user = message.from_user
    length = int(message.text.split()[0])

    # 5 символов — минимально разрешённая длина у Telegram, там разобрано почти
    # всё, поэтому для неё нужно заметно больше попыток, чем для 6-7 символов.
    max_attempts = 90 if length == 5 else AUTOSEARCH_MAX_ATTEMPTS

    if not decrement_search(user.id):
        await message.answer(
            "🚫 У тебя закончились запросы на поиск.\n"
            "Оформи премиум или дождись пополнения лимита.",
            reply_markup=SEARCH_MENU,
        )
        return

    status_msg = await message.answer(
        f"🔎 Подбираю и проверяю случайные ники из <b>{length} символов</b>... "
        "это может занять до минуты для 5 символов.",
        reply_markup=SEARCH_MENU,
    )

    candidates_raw = [_random_candidate(length) for _ in range(max_attempts)]
    seen = set()
    candidates = []
    for c in candidates_raw:
        if c not in seen:
            seen.add(c)
            candidates.append(c)
    found = await _autosearch(candidates, AUTOSEARCH_TARGET_FOUND, max_attempts)

    banner = build_autosearch_banner(length, found)
    caption = (
        f"✅ Проверено вариантов: до {max_attempts}.\n"
        + ("\n".join(f"• @{n}" for n in found) if found else "Свободных вариантов не найдено, попробуй ещё раз.")
    )
    await message.answer_photo(
        BufferedInputFile(banner, filename="autosearch.png"),
        caption=caption,
        reply_markup=SEARCH_MENU,
    )



# ---------------------- Поиск по частице ----------------------

@dp.message(F.text == "🔠 Поиск по частице")
async def search_by_particle(message: Message, state: FSMContext):
    await state.set_state(SearchStates.waiting_for_particle)
    await message.answer(
        "Режим: поиск по частице.\n\n"
        "Пришли частицу (без @), которая должна входить в ник — например "
        "<code>boss</code>. Бот сам составит варианты с этой частицей "
        "(в начале/середине/конце) и пришлёт до 5 свободных.",
        reply_markup=SEARCH_MENU,
    )


@dp.message(SearchStates.waiting_for_particle)
async def process_particle_search(message: Message, state: FSMContext):
    user = message.from_user
    particle = message.text.strip().lstrip("@").lower()

    if not particle.isalpha() or not (2 <= len(particle) <= 28):
        await message.answer(
            "⚠️ Частица должна быть от 2 до 28 символов, только буквы (без цифр/_).\n"
            "Попробуй ещё раз."
        )
        return

    if not decrement_search(user.id):
        await message.answer(
            "🚫 У тебя закончились запросы на поиск.\n"
            "Оформи премиум или дождись пополнения лимита.",
            reply_markup=SEARCH_MENU,
        )
        await state.clear()
        return

    await state.clear()
    await message.answer(f"🔎 Подбираю ники с частицей «{particle}»... это может занять до минуты.")

    candidates_raw = [_build_particle_candidate(particle) for _ in range(PARTICLE_SEARCH_MAX_ATTEMPTS)]
    seen = set()
    candidates = []
    for c in candidates_raw:
        if c not in seen and len(c) >= 5:
            seen.add(c)
            candidates.append(c)

    found = await _autosearch(candidates, PARTICLE_SEARCH_TARGET_FOUND, PARTICLE_SEARCH_MAX_ATTEMPTS)

    if found:
        text = f"✅ Свободные варианты с «{particle}»:\n" + "\n".join(f"• @{n}" for n in found)
    else:
        text = f"❌ Не удалось найти свободные варианты с «{particle}» за {PARTICLE_SEARCH_MAX_ATTEMPTS} попыток. Попробуй другую частицу."

    await message.answer(text, reply_markup=SEARCH_MENU)


# ---------------------- Админ: /give ----------------------

@dp.message(Command("give"))
async def cmd_give(message: Message, state: FSMContext):
    user = message.from_user
    if not is_admin(user.id):
        await message.answer("⛔ У тебя нет доступа к этой команде.")
        return

    await state.clear()
    banner = build_admin_menu_banner()
    await message.answer_photo(
        BufferedInputFile(banner, filename="admin_menu.png"),
        caption="<b>🛠 Админ-панель</b>\n\nВыбери, что хочешь выдать пользователю:",
        reply_markup=ADMIN_GIVE_MENU,
    )


@dp.callback_query(F.data == "give_premium")
async def cb_give_premium(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_premium_input)
    await callback.message.answer(
        "⭐ <b>Выдача премиума</b>\n\n"
        "Отправь в формате:\n"
        "<code>@username количество_дней</code>\n\n"
        "Например: <code>@cooluser 30</code>"
    )
    await callback.answer()


@dp.callback_query(F.data == "give_searches")
async def cb_give_searches(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_searches_input)
    await callback.message.answer(
        "🔍 <b>Выдача запросов на поиск</b>\n\n"
        "Отправь в формате:\n"
        "<code>@username количество_запросов</code>\n\n"
        "Например: <code>@cooluser 50</code>"
    )
    await callback.answer()


_GIVE_PATTERN = re.compile(r"^@?(\w{5,32})\s+(\d+)$")


@dp.message(AdminStates.waiting_for_premium_input)
async def process_give_premium(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return

    match = _GIVE_PATTERN.match(message.text.strip())
    if not match:
        await message.answer("⚠️ Неверный формат. Пришли так: <code>@username количество_дней</code>")
        return

    username, days_str = match.group(1), match.group(2)
    days = int(days_str)
    if days <= 0 or days > 3650:
        await message.answer("⚠️ Количество дней должно быть от 1 до 3650.")
        return

    found = find_user_by_username(username)
    if not found:
        await message.answer(
            f"⚠️ Пользователь @{username} не найден в базе.\n"
            "Он должен хотя бы раз написать боту /start, чтобы появиться в базе."
        )
        await state.clear()
        return

    target_id, _ = found
    updated = grant_premium_days(target_id, days)
    await state.clear()

    until_fmt = "—"
    if updated and updated.get("premium_until"):
        until_fmt = datetime.fromisoformat(updated["premium_until"]).strftime("%d.%m.%Y")

    banner = build_grant_result_banner(kind="premium", username=username, user_id=target_id, amount=days, new_state=f"до {until_fmt}")
    await message.answer_photo(
        BufferedInputFile(banner, filename="grant_premium.png"),
        caption=f"✅ Премиум на <b>{days}</b> дней выдан пользователю @{username} (до {until_fmt}).",
        reply_markup=ADMIN_GIVE_MENU,
    )

    try:
        await bot.send_message(target_id, f"🎉 Тебе выдан премиум на <b>{days}</b> дней (до {until_fmt})!")
    except Exception as e:
        log.warning("Не удалось уведомить пользователя %s о премиуме: %s", target_id, e)


@dp.message(AdminStates.waiting_for_searches_input)
async def process_give_searches(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await state.clear()
        return

    match = _GIVE_PATTERN.match(message.text.strip())
    if not match:
        await message.answer("⚠️ Неверный формат. Пришли так: <code>@username количество_запросов</code>")
        return

    username, amount_str = match.group(1), match.group(2)
    amount = int(amount_str)
    if amount <= 0 or amount > 100000:
        await message.answer("⚠️ Количество запросов должно быть от 1 до 100000.")
        return

    found = find_user_by_username(username)
    if not found:
        await message.answer(
            f"⚠️ Пользователь @{username} не найден в базе.\n"
            "Он должен хотя бы раз написать боту /start, чтобы появиться в базе."
        )
        await state.clear()
        return

    target_id, _ = found
    updated = add_searches(target_id, amount)
    await state.clear()

    total_left = updated.get("searches_left", 0) if updated else amount

    banner = build_grant_result_banner(kind="searches", username=username, user_id=target_id, amount=amount, new_state=f"{total_left} запросов")
    await message.answer_photo(
        BufferedInputFile(banner, filename="grant_searches.png"),
        caption=f"✅ Пользователю @{username} добавлено <b>{amount}</b> запросов (всего: {total_left}).",
        reply_markup=ADMIN_GIVE_MENU,
    )

    try:
        await bot.send_message(target_id, f"🎉 Тебе добавлено <b>{amount}</b> запросов на поиск! Текущий остаток: {total_left}.")
    except Exception as e:
        log.warning("Не удалось уведомить пользователя %s о запросах: %s", target_id, e)


# ---------------------- Запуск ----------------------

async def main():
    log.info("Бот запускается...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
