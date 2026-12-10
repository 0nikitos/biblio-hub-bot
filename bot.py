"""Biblio Bot — Telegram-бот и HTTP-API для Mini App «Biblio Hub».

Хранилище: GitHub Gist (champions.json и admins.json).
Транспорт: long polling (aiogram) + aiohttp на том же event loop.

Переменные окружения — см. .env.example и README.md.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from collections import defaultdict
from urllib.parse import parse_qsl, urlparse

import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    Message,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ---------- КОНФИГ ----------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GIST_ID = os.getenv("GIST_ID", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
ADMIN_PIN = os.getenv("ADMIN_PIN", "").strip()
PORT = int(os.getenv("PORT", "8080") or 8080)
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

GIST_FILENAME = "champions.json"
GIST_GUIDES_FILENAME = "guides.json"
ADMINS_FILENAME = "admins.json"
GIST_API = f"https://api.github.com/gists/{GIST_ID}"
GH_HEADERS = {
    "Authorization": f"token {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
}

MAX_CHAMPIONS = 2000
MAX_GIST_BYTES = 900 * 1024
MAX_NAME = 120
MAX_TEXT = 2000
MAX_URL = 2000
MAX_SKILLS = 30

TOKEN_TTL = 8 * 3600  # срок жизни админ-токена, сек

FACTIONS = [
    "Баннереты", "Высшие эльфы", "Священный орден", "Варвары",
    "Племена огринов", "Ящеролюды", "Оборотни", "Орки", "Демоны",
    "Орды нежити", "Темные эльфы", "Отступники", "Дворфы",
    "Воины сумрака", "Духи леса", "Аргониты",
]
FACTIONS_RU = {faction: faction for faction in FACTIONS}
LEGACY_FACTION_NAMES = {
    "Banner Lords": "Баннереты",
    "High Elves": "Высшие эльфы",
    "Sacred Order": "Священный орден",
    "Barbarians": "Варвары",
    "Ogryn Tribes": "Племена огринов",
    "Lizardmen": "Ящеролюды",
    "Skinwalkers": "Оборотни",
    "Orcs": "Орки",
    "Demonspawn": "Демоны",
    "Undead Hordes": "Орды нежити",
    "Dark Elves": "Темные эльфы",
    "Knight Revenant": "Отступники",
    "Shadowkin": "Воины сумрака",
    "Dwarves": "Дворфы",
}

ELEMENTS = ["Magic", "Force", "Spirit", "Void"]
ELEMENTS_RU = {"Magic": "Магия", "Force": "Сила", "Spirit": "Дух", "Void": "Пустота"}
ROLES = ["Attack", "Defense", "HP", "Support"]
BASE_STATS = ("HP", "ATK", "DEF", "SPD", "ACC", "RES", "CDMG")

PAGE_SIZE = 10

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("biblio")

dp = Dispatcher()
_admin_ids: set[int] = {ADMIN_ID} if ADMIN_ID else set()


class AddChamp(StatesGroup):
    name = State()
    faction = State()
    element = State()
    emoji = State()
    build = State()
    build_desc = State()
    confirm = State()


class EditChamp(StatesGroup):
    list = State()
    menu = State()
    name = State()
    faction = State()
    element = State()
    emoji = State()
    build = State()
    buildDesc = State()
    confirmDelete = State()


# ============================================================
#  ВАЛИДАЦИЯ И НОРМАЛИЗАЦИЯ
# ============================================================
def _as_text(value, limit: int) -> str:
    if value is None:
        return ""
    return str(value).replace("\x00", "").strip()[:limit]


def _as_int(value, default: int = 0, lo: int = 0, hi: int = 10 ** 9) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, number))


def _as_url(value) -> str:
    text = _as_text(value, MAX_URL)
    if not text:
        return ""
    lowered = text.lower()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return ""
    return text


FILE_ID_RE = re.compile(r"^[A-Za-z0-9_\-=.]{5,512}$")


def _as_file_id(value) -> str:
    """file_id Telegram — только base64url-подобные символы."""
    text = _as_text(value, 300)
    return text if FILE_ID_RE.fullmatch(text) else ""


def sanitize_champion(raw) -> dict | None:
    """Приводит запись к известной схеме. Возвращает None, если данных нет."""
    if not isinstance(raw, dict):
        return None

    name = _as_text(raw.get("name"), MAX_NAME)
    if not name:
        return None

    element = _as_text(raw.get("el"), 32)
    if element not in ELEMENTS:
        element = ELEMENTS[0]

    faction = _as_text(raw.get("frac"), 64)
    faction = LEGACY_FACTION_NAMES.get(faction, faction)
    if faction not in FACTIONS:
        faction = FACTIONS[0]

    role = _as_text(raw.get("role"), 32)
    if role not in ROLES:
        role = ROLES[0]

    base_raw = raw.get("base") if isinstance(raw.get("base"), dict) else {}
    base = {key: _as_int(base_raw.get(key), 0, 0, 10 ** 7) for key in BASE_STATS}

    skills = []
    raw_skills = raw.get("skills")
    if isinstance(raw_skills, list):
        for item in raw_skills:
            if not isinstance(item, dict):
                continue
            skill_name = _as_text(item.get("name"), MAX_NAME)
            if not skill_name:
                continue
            skills.append({
                "name": skill_name,
                "mult": _as_text(item.get("mult"), 64),
                "desc": _as_text(item.get("desc"), MAX_TEXT),
            })
            if len(skills) >= MAX_SKILLS:
                break

    return {
        "id": _as_int(raw.get("id"), 0, 0, 10 ** 9),
        "name": name,
        "el": element,
        "frac": faction,
        "role": role,
        "emoji": _as_text(raw.get("emoji"), 8),
        "portraitUrl": _as_url(raw.get("portraitUrl")),
        "portraitFileId": _as_file_id(raw.get("portraitFileId")),
        "desc": _as_text(raw.get("desc"), MAX_TEXT),
        "base": base,
        "skills": skills,
        "buildUrl": _as_url(raw.get("buildUrl")),
        "buildFileId": _as_file_id(raw.get("buildFileId")),
        "buildDesc": _as_text(raw.get("buildDesc"), MAX_TEXT),
    }


def normalize_champions(items) -> list:
    """Чистит список, выдаёт уникальные id, отбрасывает мусор."""
    if not isinstance(items, list):
        return []
    result: list = []
    used: set[int] = set()
    next_id = 1
    for raw in items[:MAX_CHAMPIONS]:
        champion = sanitize_champion(raw)
        if champion is None:
            continue
        champ_id = champion["id"]
        if champ_id and champ_id not in used:
            used.add(champ_id)
        else:
            while next_id in used:
                next_id += 1
            champ_id = next_id
            champion["id"] = champ_id
            used.add(champ_id)
        result.append(champion)
    return result


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


# ============================================================
#  GIST
# ============================================================
_gist_lock = asyncio.Lock()


async def gist_read() -> list:
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(GIST_API, headers=GH_HEADERS)
        response.raise_for_status()
        files = response.json().get("files") or {}
        content = (files.get(GIST_FILENAME) or {}).get("content") or "[]"
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        log.error("Gist содержит невалидный JSON, считаю список пустым")
        return []
    return normalize_champions(data) if isinstance(data, list) else []


async def gist_write(champions: list) -> None:
    payload = json.dumps(champions, ensure_ascii=False, indent=2)
    size = len(payload.encode("utf-8"))
    if size > MAX_GIST_BYTES:
        raise ValueError(f"Слишком большой объём данных: {size} байт (лимит {MAX_GIST_BYTES})")
    body = {"files": {GIST_FILENAME: {"content": payload}}}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.patch(GIST_API, headers=GH_HEADERS, json=body)
        response.raise_for_status()


async def gist_guides_read() -> list:
    """Читает список гайдов из отдельного файла guides.json в GitHub Gist."""
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(GIST_API, headers=GH_HEADERS)
        response.raise_for_status()
        files = response.json().get("files") or {}
        content = (files.get(GIST_GUIDES_FILENAME) or {}).get("content") or "[]"
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        log.error("Gist содержит невалидный JSON в %s", GIST_GUIDES_FILENAME)
        raise ValueError(f"Некорректный JSON в {GIST_GUIDES_FILENAME}")
    if not isinstance(data, list):
        raise ValueError(f"Файл {GIST_GUIDES_FILENAME} должен содержать JSON-массив")
    return [item for item in data if isinstance(item, dict)]


async def gist_guides_write(guides: list) -> None:
    """Сохраняет список гайдов в отдельный файл Gist, не затрагивая чемпионов."""
    if not isinstance(guides, list):
        raise ValueError("Список гайдов должен быть массивом")
    payload = json.dumps(guides, ensure_ascii=False, indent=2)
    size = len(payload.encode("utf-8"))
    if size > MAX_GIST_BYTES:
        raise ValueError(f"Слишком большой объём гайдов: {size} байт (лимит {MAX_GIST_BYTES})")
    body = {"files": {GIST_GUIDES_FILENAME: {"content": payload}}}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.patch(GIST_API, headers=GH_HEADERS, json=body)
        response.raise_for_status()


async def gist_admins_read() -> set[int]:
    """Читает дополнительные ID администраторов; главный ADMIN_ID всегда включён."""
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(GIST_API, headers=GH_HEADERS)
        response.raise_for_status()
        files = response.json().get("files") or {}
        content = (files.get(ADMINS_FILENAME) or {}).get("content")
    if not content:
        return {ADMIN_ID} if ADMIN_ID else set()
    try:
        raw_ids = json.loads(content)
    except json.JSONDecodeError:
        log.error("Gist содержит невалидный %s; оставляю только ADMIN_ID", ADMINS_FILENAME)
        return {ADMIN_ID} if ADMIN_ID else set()
    if not isinstance(raw_ids, list):
        log.error("Файл %s должен содержать JSON-массив; оставляю только ADMIN_ID", ADMINS_FILENAME)
        return {ADMIN_ID} if ADMIN_ID else set()
    result = {ADMIN_ID} if ADMIN_ID else set()
    for value in raw_ids:
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            continue
        if user_id > 0:
            result.add(user_id)
    return result


async def gist_admins_write(admin_ids: set[int]) -> None:
    payload = json.dumps(sorted(admin_ids), ensure_ascii=False, indent=2)
    body = {"files": {ADMINS_FILENAME: {"content": payload}}}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.patch(GIST_API, headers=GH_HEADERS, json=body)
        response.raise_for_status()


_admins_lock = asyncio.Lock()


async def change_admin_id(user_id: int, add: bool) -> tuple[bool, set[int]]:
    """Атомарно меняет список и сохраняет его в Gist до обновления памяти."""
    global _admin_ids
    async with _admins_lock:
        admin_ids = await gist_admins_read()
        if add:
            changed = user_id not in admin_ids
            admin_ids.add(user_id)
        else:
            if user_id == ADMIN_ID:
                raise ValueError("Нельзя удалить главного администратора ADMIN_ID")
            changed = user_id in admin_ids
            admin_ids.discard(user_id)
        await gist_admins_write(admin_ids)
        _admin_ids = admin_ids
        return changed, set(admin_ids)


async def gist_mutate(mutator) -> list:
    """read → изменить → write под блокировкой: без потерянных обновлений."""
    async with _gist_lock:
        champions = await gist_read()
        result = mutator(champions)
        if isinstance(result, list):
            champions = result
        champions = normalize_champions(champions)
        await gist_write(champions)
        return champions


async def get_champ(champ_id: int):
    for champion in await gist_read():
        if champion.get("id") == champ_id:
            return champion
    return None


async def update_champ_fields(champ_id: int, **fields) -> bool:
    """Обновляет несколько полей одной записью (один read + один write)."""
    found = False

    def mutate(champions):
        nonlocal found
        for champion in champions:
            if champion.get("id") == champ_id:
                champion.update(fields)
                found = True
                break
        return champions

    await gist_mutate(mutate)
    return found


# ============================================================
#  ИЗОБРАЖЕНИЯ
# ============================================================
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"GIF87a", "gif", "image/gif"),
    (b"GIF89a", "gif", "image/gif"),
)


def guess_image_type(data: bytes) -> tuple[str, str]:
    """Определяет расширение и MIME по сигнатуре (без imghdr, удалённого в 3.13)."""
    for signature, extension, mime in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return extension, mime
    if len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return "jpg", "image/jpeg"


_bot_instance: Bot | None = None

_image_cache: dict[str, tuple[bytes, str]] = {}
_IMAGE_CACHE_MAX = 32
_IMAGE_CACHE_BYTES = 32 * 1024 * 1024
_IMAGE_CACHE_ITEM_MAX = 4 * 1024 * 1024


def remember_image(file_id: str, data: bytes, mime: str) -> None:
    if len(data) > _IMAGE_CACHE_ITEM_MAX:
        return
    total = sum(len(item[0]) for item in _image_cache.values())
    while _image_cache and (len(_image_cache) >= _IMAGE_CACHE_MAX
                            or total + len(data) > _IMAGE_CACHE_BYTES):
        oldest = next(iter(_image_cache))
        total -= len(_image_cache.pop(oldest)[0])
    _image_cache[file_id] = (data, mime)


_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp")


def _image_file_id(message: Message) -> str:
    """file_id фото или картинки, отправленной файлом."""
    if message.photo:
        return message.photo[-1].file_id
    document = message.document
    if not document:
        return ""
    mime = (document.mime_type or "").lower()
    name = (document.file_name or "").lower()
    if mime.startswith("image/") or name.endswith(_IMAGE_EXTENSIONS):
        return document.file_id
    return ""


def has_photo_or_document(message: Message) -> bool:
    """Фильтр шагов, где бот ждёт портрет или картинку сборки."""
    return bool(_image_file_id(message))


def image_failure_text(error: Exception) -> str:
    lowered = str(error).lower()
    if "too big" in lowered or "too large" in lowered:
        return (
            "❌ Telegram не отдаёт файл больше 20 МБ. "
            "Отправьте сжатое фото: в меню вложения выключите «Отправить как файл»."
        )
    return f"❌ Не удалось получить изображение от Telegram: {error}"


async def accept_incoming_image(message: Message, reply_markup=None) -> str:
    """Проверяет вложение и забирает байты у Telegram. Пустая строка — уже ответили об ошибке."""
    file_id = _as_file_id(_image_file_id(message))
    if not file_id:
        await message.answer(
            "❌ Нужно фото или файл JPEG, PNG, WEBP или GIF.",
            reply_markup=reply_markup,
        )
        return ""
    try:
        await load_image(file_id)
    except Exception as error:  # noqa: BLE001 — показываем админу причину отказа Telegram
        log.warning("Не удалось прочитать изображение: %s", error)
        await message.answer(image_failure_text(error), reply_markup=reply_markup)
        return ""
    return file_id


async def load_image(file_id: str) -> tuple[bytes, str]:
    """Достаёт картинку из Telegram по file_id (с кэшем в памяти).

    Внешний хостинг не используется: catbox.moe блокирует загрузки
    с дата-центровых IP, поэтому файлы живут в Telegram.
    """
    cached = _image_cache.get(file_id)
    if cached is not None:
        return cached
    if _bot_instance is None:
        raise RuntimeError("Бот не запущен")
    file = await _bot_instance.get_file(file_id)
    if not file.file_path:
        raise RuntimeError("Telegram не вернул путь к файлу")
    buffer = await _bot_instance.download_file(file.file_path)
    data = buffer.getvalue() if hasattr(buffer, "getvalue") else bytes(buffer)
    if not data:
        raise RuntimeError("Пустой файл")
    mime = guess_image_type(data)[1]
    remember_image(file_id, data, mime)
    return data, mime


# ============================================================
#  КЛАВИАТУРЫ
# ============================================================
def kb_factions():
    builder = InlineKeyboardBuilder()
    for faction in FACTIONS:
        builder.button(text=FACTIONS_RU[faction], callback_data=f"frac:{faction}")
    builder.adjust(2)
    return builder.as_markup()


def kb_elements():
    builder = InlineKeyboardBuilder()
    for element in ELEMENTS:
        builder.button(text=ELEMENTS_RU[element], callback_data=f"el:{element}")
    builder.adjust(2)
    return builder.as_markup()


def kb_skip(field):
    builder = InlineKeyboardBuilder()
    builder.button(text="⏭ Пропустить", callback_data=f"skip:{field}")
    return builder.as_markup()


def kb_confirm():
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Сохранить", callback_data="save:yes")
    builder.button(text="❌ Отмена", callback_data="save:no")
    builder.adjust(1)
    return builder.as_markup()


def kb_edit_skip(field):
    builder = InlineKeyboardBuilder()
    builder.button(text="🗑 Очистить", callback_data=f"edit_clear:{field}")
    builder.button(text="◀ Назад", callback_data="edit_back")
    builder.adjust(2)
    return builder.as_markup()


def is_admin(source) -> bool:
    user = getattr(source, "from_user", None)
    return bool(user and user.id in _admin_ids)


async def deny(target):
    if isinstance(target, Message):
        await target.answer("⛔ Доступ только для администратора.")
    else:
        await target.answer("⛔ Доступ только для администратора.", show_alert=True)
    return None


async def not_a_command(message: Message) -> bool:
    """Фильтр для текстовых шагов FSM: команды не должны попадать в состояние."""
    return not (message.text or "").startswith("/")


# ============================================================
#  КОМАНДЫ БОТА
# ============================================================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    text = "👋 Привет!\n\n"
    if is_admin(message):
        text += (
            "Управление:\n"
            "/add — добавить чемпиона (можно с фото)\n"
            "/edit — редактировать (кнопки или имя текстом)\n"
            "/list — список\n"
            "/export — скачать JSON\n"
            "/cancel — выйти из диалога\n"
            "/help — помощь\n\n"
            "📱 Mini App: см. кнопку ниже."
        )
        if is_owner(message):
            text += "\n\n/admins — список администраторов\n/addadmin <ID> — добавить\n/deladmin <ID> — удалить"
    else:
        text += "📱 Откройте Библиотеку кнопкой ниже."

    builder = InlineKeyboardBuilder()
    if WEBAPP_URL:
        builder.button(text="📚 Открыть Библиотеку", web_app=WebAppInfo(url=WEBAPP_URL))
    await message.answer(text, reply_markup=builder.as_markup() if WEBAPP_URL else None)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    if not is_admin(message):
        return await message.answer("Этот бот открывает Mini App. Нажмите кнопку в /start.")
    await message.answer(
        "Добавление: /add\n"
        "Редактирование: /edit (кнопки) или /edit <имя>\n"
        "Список: /list\n"
        "Бэкап: /export\n"
        "Выход из диалога: /cancel\n\n"
        "Управление администраторами (только ADMIN_ID): /addadmin <Telegram ID>, "
        "/deladmin <Telegram ID>, /admins\n\n"
        "Сохранения из Mini App идут через API бота — Gist обновляется сразу."
    )


def is_owner(source) -> bool:
    user = getattr(source, "from_user", None)
    return bool(user and ADMIN_ID and user.id == ADMIN_ID)


def parse_admin_id(args: str | None) -> int | None:
    try:
        user_id = int((args or "").strip())
    except ValueError:
        return None
    return user_id if 0 < user_id < 2**63 else None


@dp.message(Command("addadmin"))
async def cmd_add_admin(message: Message, command: CommandObject):
    if not is_owner(message):
        return await message.answer("⛔ Добавлять администраторов может только главный администратор.")
    user_id = parse_admin_id(command.args)
    if user_id is None:
        return await message.answer("Использование: /addadmin <Telegram ID>\nУзнать ID можно через @userinfobot.")
    try:
        changed, _ = await change_admin_id(user_id, add=True)
    except Exception as error:  # noqa: BLE001
        log.exception("Не удалось добавить администратора")
        return await message.answer(f"❌ Не удалось сохранить список в Gist: {error}")
    if changed:
        await message.answer(f"✅ Пользователь {user_id} добавлен в администраторы.")
    else:
        await message.answer(f"Пользователь {user_id} уже является администратором.")


@dp.message(Command("deladmin"))
async def cmd_del_admin(message: Message, command: CommandObject):
    if not is_owner(message):
        return await message.answer("⛔ Удалять администраторов может только главный администратор.")
    user_id = parse_admin_id(command.args)
    if user_id is None:
        return await message.answer("Использование: /deladmin <Telegram ID>")
    try:
        changed, _ = await change_admin_id(user_id, add=False)
    except ValueError as error:
        return await message.answer(f"⛔ {error}")
    except Exception as error:  # noqa: BLE001
        log.exception("Не удалось удалить администратора")
        return await message.answer(f"❌ Не удалось сохранить список в Gist: {error}")
    if changed:
        await message.answer(f"✅ Пользователь {user_id} удалён из администраторов.")
    else:
        await message.answer(f"Пользователь {user_id} не найден в списке администраторов.")


@dp.message(Command("admins"))
async def cmd_admins(message: Message):
    if not is_owner(message):
        return await message.answer("⛔ Список администраторов доступен только главному администратору.")
    try:
        admin_ids = await gist_admins_read()
    except Exception as error:  # noqa: BLE001
        log.exception("Не удалось прочитать список администраторов")
        return await message.answer(f"❌ Не удалось прочитать список из Gist: {error}")
    await message.answer("Администраторы:\n" + "\n".join(str(user_id) for user_id in sorted(admin_ids)))


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    current = await state.get_state()
    await state.clear()
    if not is_admin(message):
        return await message.answer("Нечего отменять.")
    if current is None:
        return await message.answer("Нечего отменять.")
    await message.answer("Отменено. Диалог закрыт.")


# ================= ADD =================
@dp.message(Command("add"))
async def cmd_add(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    await state.clear()
    await state.set_state(AddChamp.name)
    await message.answer("Шаг 1/6. Имя чемпиона (или /cancel для выхода):")


@dp.message(AddChamp.name, F.text, not_a_command)
async def s_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name:
        return await message.answer("Имя не может быть пустым:")
    await state.update_data(name=name[:MAX_NAME])
    await state.set_state(AddChamp.faction)
    await message.answer("Шаг 2/6. Фракция:", reply_markup=kb_factions())


@dp.callback_query(AddChamp.faction, F.data.startswith("frac:"))
async def s_frac(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    faction = (callback.data or "").split(":", 1)[1]
    if faction not in FACTIONS:
        return await callback.answer("Неизвестная фракция", show_alert=True)
    await state.update_data(frac=faction)
    await state.set_state(AddChamp.element)
    await callback.message.edit_text(
        f"Фракция: {FACTIONS_RU[faction]}\n\nШаг 3/6. Стихия:",
        reply_markup=kb_elements(),
    )
    await callback.answer()


@dp.callback_query(AddChamp.element, F.data.startswith("el:"))
async def s_el(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    element = (callback.data or "").split(":", 1)[1]
    if element not in ELEMENTS:
        return await callback.answer("Неизвестная стихия", show_alert=True)
    await state.update_data(el=element)
    await state.set_state(AddChamp.emoji)
    await callback.message.edit_text(
        f"Стихия: {ELEMENTS_RU[element]}\n\n"
        "Шаг 4/6. Отправьте эмодзи (🗡️), фото портрета или пропустите:",
        reply_markup=kb_skip("emoji"),
    )
    await callback.answer()


@dp.callback_query(AddChamp.emoji, F.data.startswith("skip:"))
async def s_emoji_skip(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    await state.update_data(emoji="🗡️", portraitUrl="", portraitFileId="")
    await state.set_state(AddChamp.build)
    await callback.message.edit_text(
        "Шаг 5/6. Отправьте фото сборки или вставьте URL:",
        reply_markup=kb_skip("build"),
    )
    await callback.answer()


@dp.message(AddChamp.emoji, has_photo_or_document)
async def s_emoji_photo(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    file_id = await accept_incoming_image(message, kb_skip("emoji"))
    if not file_id:
        return
    await state.update_data(emoji="🖼️", portraitFileId=file_id, portraitUrl="")
    await state.set_state(AddChamp.build)
    await message.answer(
        "✅ Портрет сохранён.\n\nШаг 5/6. Фото сборки или URL:",
        reply_markup=kb_skip("build"),
    )


@dp.message(AddChamp.emoji, F.text, not_a_command)
async def s_emoji_text(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    emoji = (message.text or "🗡️").strip()[:4] or "🗡️"
    await state.update_data(emoji=emoji, portraitUrl="", portraitFileId="")
    await state.set_state(AddChamp.build)
    await message.answer("Шаг 5/6. Фото сборки или URL:", reply_markup=kb_skip("build"))


@dp.callback_query(AddChamp.build, F.data.startswith("skip:"))
async def s_build_skip(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    await state.update_data(build_url="", buildFileId="")
    await state.set_state(AddChamp.build_desc)
    await callback.message.edit_text("Шаг 6/6. Описание сборки:", reply_markup=kb_skip("build_desc"))
    await callback.answer()


@dp.message(AddChamp.build, has_photo_or_document)
async def s_build_photo(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    file_id = await accept_incoming_image(message, kb_skip("build"))
    if not file_id:
        return
    await state.update_data(build_url="", buildFileId=file_id)
    await state.set_state(AddChamp.build_desc)
    await message.answer(
        "✅ Сборка сохранена.\n\nШаг 6/6. Описание сборки:",
        reply_markup=kb_skip("build_desc"),
    )


@dp.message(AddChamp.build, F.text, not_a_command)
async def s_build_text(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    url = (message.text or "").strip()
    if url and not (url.startswith("http://") or url.startswith("https://")):
        return await message.answer("URL должен начинаться с http:// или https://:")
    await state.update_data(build_url=url[:MAX_URL], buildFileId="")
    await state.set_state(AddChamp.build_desc)
    await message.answer("Шаг 6/6. Описание сборки:", reply_markup=kb_skip("build_desc"))


@dp.callback_query(AddChamp.build_desc, F.data.startswith("skip:"))
async def s_desc_skip(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    await state.update_data(build_desc="")
    await show_add_confirm(callback, state)
    await callback.answer()


@dp.message(AddChamp.build_desc, F.text, not_a_command)
async def s_desc_text(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    await state.update_data(build_desc=(message.text or "").strip()[:MAX_TEXT])
    await show_add_confirm(message, state)


async def show_add_confirm(target, state: FSMContext):
    data = await state.get_data()
    await state.set_state(AddChamp.confirm)
    if data.get("portraitUrl"):
        portrait = data["portraitUrl"]
    elif data.get("portraitFileId"):
        portrait = "фото из Telegram"
    else:
        portrait = "эмодзи " + data.get("emoji", "🗡️")
    build = data.get("build_url") or ("фото из Telegram" if data.get("buildFileId") else "—")
    text = (
        "Проверьте:\n\n"
        f"👤 {esc(data.get('name'))}\n"
        f"🏰 {esc(FACTIONS_RU.get(data.get('frac'), data.get('frac')))}\n"
        f"🔮 {esc(ELEMENTS_RU.get(data.get('el'), data.get('el')))}\n"
        f"🖼️ {esc(portrait)}\n"
        f"🏗️ {esc(build)}\n"
        f"📝 {esc(data.get('build_desc') or '—')}\n\nСохранить?"
    )
    if isinstance(target, Message):
        await target.answer(text, reply_markup=kb_confirm(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=kb_confirm(), parse_mode="HTML")


@dp.callback_query(AddChamp.confirm, F.data.startswith("save:"))
async def s_save(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    if callback.data == "save:no":
        await state.clear()
        await callback.message.edit_text("Отменено.")
        return await callback.answer()

    data = await state.get_data()
    await callback.message.edit_text("⏳ Сохраняю в Gist...")
    await callback.answer()

    created: dict = {}

    def mutate(champions):
        champion = sanitize_champion({
            "name": data.get("name"),
            "el": data.get("el"),
            "frac": data.get("frac"),
            "role": "Attack",
            "emoji": data.get("emoji", "🗡️"),
            "portraitUrl": data.get("portraitUrl", ""),
            "portraitFileId": data.get("portraitFileId", ""),
            "desc": "",
            "base": {"HP": 10000, "ATK": 1000, "DEF": 1000, "SPD": 100,
                     "ACC": 0, "RES": 20, "CDMG": 50},
            "skills": [],
            "buildUrl": data.get("build_url", ""),
            "buildFileId": data.get("buildFileId", ""),
            "buildDesc": data.get("build_desc", ""),
        })
        if champion is None:
            raise ValueError("Некорректные данные чемпиона")
        champion["id"] = max((c.get("id", 0) for c in champions), default=0) + 1
        champions.append(champion)
        created.update(champion)
        return champions

    try:
        await gist_mutate(mutate)
        await callback.message.edit_text(f"✅ «{data.get('name')}» добавлен (id {created.get('id')}).")
    except Exception as error:  # noqa: BLE001
        log.exception("Ошибка сохранения чемпиона")
        await callback.message.edit_text(f"❌ Ошибка: {error}")
    finally:
        await state.clear()


# ================= EDIT =================
@dp.message(Command("edit"))
async def cmd_edit(message: Message, state: FSMContext, command: CommandObject):
    if not is_admin(message):
        return await deny(message)
    await state.clear()

    if command.args:
        query = command.args.strip().lower()
        champions = await gist_read()
        matches = [c for c in champions if query in str(c.get("name", "")).lower()]
        if len(matches) == 1:
            await state.update_data(edit_id=matches[0]["id"])
            await state.set_state(EditChamp.menu)
            await show_edit_menu(message, matches[0]["id"])
            return
        if len(matches) > 1:
            await state.set_state(EditChamp.list)
            await show_filtered_champs(message, matches, command.args.strip())
            return
        await message.answer(f"По запросу «{command.args}» ничего не найдено. Показываю всех.")

    await state.set_state(EditChamp.list)
    await state.update_data(edit_id=None)
    await show_champ_list(message, 0)


async def show_champ_list(target, page: int = 0):
    champions = await gist_read()
    if not champions:
        if isinstance(target, Message):
            await target.answer("Список пуст. Добавьте: /add")
        else:
            await target.message.edit_text("Список пуст.")
            await target.answer()
        return

    total = len(champions)
    total_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    page_champions = champions[start:start + PAGE_SIZE]

    builder = InlineKeyboardBuilder()
    for champion in page_champions:
        emoji = champion.get("emoji") or "❓"
        builder.button(text=f"{emoji} {champion['name']}", callback_data=f"edit_champ:{champion['id']}")
    builder.adjust(2)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀", callback_data=f"edit_page:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="▶", callback_data=f"edit_page:{page + 1}"))
    if nav:
        builder.row(*nav)

    text = (
        f"📋 <b>Чемпионы ({total})</b>\n"
        "Тапните кнопку или <b>введите имя</b> в чат для поиска:"
    )
    if isinstance(target, Message):
        await target.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=builder.as_markup(), parse_mode="HTML")
        await target.answer()


async def show_filtered_champs(target, matches, query):
    builder = InlineKeyboardBuilder()
    for champion in matches:
        emoji = champion.get("emoji") or "❓"
        builder.button(text=f"{emoji} {champion['name']}", callback_data=f"edit_champ:{champion['id']}")
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text="◀ Все чемпионы", callback_data="edit_page:0"))

    text = f"🔍 Найдено <b>{len(matches)}</b> по «{esc(query)}»:"
    if isinstance(target, Message):
        await target.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=builder.as_markup(), parse_mode="HTML")
        await target.answer()


@dp.message(EditChamp.list, F.text, not_a_command)
async def edit_list_search(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    query = (message.text or "").strip()
    if not query:
        return await message.answer("Введите имя чемпиона или выберите кнопкой.")

    champions = await gist_read()
    lowered = query.lower()
    matches = [c for c in champions if lowered in str(c.get("name", "")).lower()]

    if not matches:
        return await message.answer(
            f"Ничего не найдено по «{query}».\n"
            "Попробуйте другое имя или /edit — покажет полный список."
        )

    if len(matches) == 1:
        await state.update_data(edit_id=matches[0]["id"])
        await state.set_state(EditChamp.menu)
        await show_edit_menu(message, matches[0]["id"])
        return

    await show_filtered_champs(message, matches, query)


@dp.message(EditChamp.menu, F.text, not_a_command)
async def edit_menu_hint(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    await message.answer(
        "Выберите поле кнопкой ниже.\n"
        "Чтобы сменить чемпиона — /edit или /edit <имя>."
    )


@dp.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data.startswith("edit_page:"))
async def cb_edit_page(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    try:
        page = int((callback.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        return await callback.answer("Некорректная страница", show_alert=True)
    await state.set_state(EditChamp.list)
    await show_champ_list(callback, page)


@dp.callback_query(F.data.startswith("edit_champ:"))
async def cb_edit_champ(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    try:
        champ_id = int((callback.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        return await callback.answer("Некорректный id", show_alert=True)
    await state.update_data(edit_id=champ_id)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(callback, champ_id)


async def show_edit_menu(target, champ_id: int):
    champion = await get_champ(champ_id)
    if not champion:
        if isinstance(target, Message):
            await target.answer("Чемпион не найден.")
        else:
            await target.answer("Чемпион не найден.", show_alert=True)
        return

    if champion.get("portraitUrl") or champion.get("portraitFileId"):
        portrait = "🖼️ фото"
    else:
        portrait = f"эмодзи {champion.get('emoji', '?')}"
    build = "🖼️ фото" if (champion.get("buildUrl") or champion.get("buildFileId")) else "—"

    text = (
        f"✏️ <b>{esc(champion.get('name'))}</b>\n\n"
        f"Имя: {esc(champion.get('name'))}\n"
        f"Фракция: {esc(FACTIONS_RU.get(champion.get('frac'), champion.get('frac')))}\n"
        f"Стихия: {esc(ELEMENTS_RU.get(champion.get('el'), champion.get('el')))}\n"
        f"Портрет: {esc(portrait)}\n"
        f"Сборка: {esc(build)}\n"
        f"Описание сборки: {esc(champion.get('buildDesc') or '—')}"
    )

    builder = InlineKeyboardBuilder()
    builder.button(text="✏️ Имя", callback_data="edit_field:name")
    builder.button(text="🏰 Фракция", callback_data="edit_field:faction")
    builder.button(text="🔮 Стихия", callback_data="edit_field:element")
    builder.button(text="🖼️ Портрет", callback_data="edit_field:emoji")
    builder.button(text="🏗️ Сборка", callback_data="edit_field:build")
    builder.button(text="📝 Описание сборки", callback_data="edit_field:buildDesc")
    builder.button(text="🗑 Удалить", callback_data="edit_field:delete")
    builder.button(text="◀ К списку", callback_data="edit_back")
    builder.adjust(2, 2, 2, 1, 1)

    if isinstance(target, Message):
        await target.answer(text, reply_markup=builder.as_markup(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=builder.as_markup(), parse_mode="HTML")
        await target.answer()


@dp.callback_query(F.data.startswith("edit_field:"))
async def cb_edit_field(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    field = (callback.data or "").split(":", 1)[1]
    data = await state.get_data()
    champ_id = data.get("edit_id")
    if not champ_id:
        return await callback.answer("Ошибка: чемпион не выбран", show_alert=True)

    if field == "name":
        await state.set_state(EditChamp.name)
        await callback.message.edit_text("Введите новое имя:", reply_markup=kb_edit_skip("name"))
    elif field == "faction":
        await state.set_state(EditChamp.faction)
        await callback.message.edit_text("Выберите фракцию:", reply_markup=kb_factions())
    elif field == "element":
        await state.set_state(EditChamp.element)
        await callback.message.edit_text("Выберите стихию:", reply_markup=kb_elements())
    elif field == "emoji":
        await state.set_state(EditChamp.emoji)
        await callback.message.edit_text(
            "Отправьте эмодзи, фото портрета или очистите:",
            reply_markup=kb_edit_skip("emoji"),
        )
    elif field == "build":
        await state.set_state(EditChamp.build)
        await callback.message.edit_text(
            "Отправьте фото сборки, URL или очистите:",
            reply_markup=kb_edit_skip("build"),
        )
    elif field == "buildDesc":
        await state.set_state(EditChamp.buildDesc)
        await callback.message.edit_text("Введите описание сборки:", reply_markup=kb_edit_skip("buildDesc"))
    elif field == "delete":
        await state.set_state(EditChamp.confirmDelete)
        builder = InlineKeyboardBuilder()
        builder.button(text="🗑 Да, удалить", callback_data="delete_confirm:yes")
        builder.button(text="◀ Отмена", callback_data="edit_back")
        builder.adjust(1)
        await callback.message.edit_text(
            "Удалить этого чемпиона? Это необратимо.",
            reply_markup=builder.as_markup(),
        )
    await callback.answer()


@dp.message(EditChamp.name, F.text, not_a_command)
async def edit_name(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    name = (message.text or "").strip()
    if not name:
        return await message.answer("Имя не может быть пустым:")
    data = await state.get_data()
    await update_champ_fields(data["edit_id"], name=name[:MAX_NAME])
    await state.set_state(EditChamp.menu)
    await show_edit_menu(message, data["edit_id"])


@dp.callback_query(EditChamp.faction, F.data.startswith("frac:"))
async def edit_faction(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    faction = (callback.data or "").split(":", 1)[1]
    if faction not in FACTIONS:
        return await callback.answer("Неизвестная фракция", show_alert=True)
    data = await state.get_data()
    await update_champ_fields(data["edit_id"], frac=faction)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(callback, data["edit_id"])


@dp.callback_query(EditChamp.element, F.data.startswith("el:"))
async def edit_element(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    element = (callback.data or "").split(":", 1)[1]
    if element not in ELEMENTS:
        return await callback.answer("Неизвестная стихия", show_alert=True)
    data = await state.get_data()
    await update_champ_fields(data["edit_id"], el=element)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(callback, data["edit_id"])


@dp.message(EditChamp.emoji, has_photo_or_document)
async def edit_emoji_photo(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    file_id = await accept_incoming_image(message, kb_edit_skip("emoji"))
    if not file_id:
        return
    data = await state.get_data()
    try:
        await update_champ_fields(data["edit_id"], portraitFileId=file_id,
                                  portraitUrl="", emoji="🖼️")
    except Exception as error:  # noqa: BLE001
        log.exception("Не удалось сохранить портрет")
        return await message.answer(f"❌ Не сохранилось: {error}", reply_markup=kb_edit_skip("emoji"))
    await state.set_state(EditChamp.menu)
    await show_edit_menu(message, data["edit_id"])


@dp.message(EditChamp.emoji, F.text, not_a_command)
async def edit_emoji_text(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    emoji = (message.text or "🗡️").strip()[:4] or "🗡️"
    data = await state.get_data()
    await update_champ_fields(data["edit_id"], emoji=emoji, portraitUrl="", portraitFileId="")
    await state.set_state(EditChamp.menu)
    await show_edit_menu(message, data["edit_id"])


@dp.message(EditChamp.build, has_photo_or_document)
async def edit_build_photo(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    file_id = await accept_incoming_image(message, kb_edit_skip("build"))
    if not file_id:
        return
    data = await state.get_data()
    try:
        await update_champ_fields(data["edit_id"], buildFileId=file_id, buildUrl="")
    except Exception as error:  # noqa: BLE001
        log.exception("Не удалось сохранить сборку")
        return await message.answer(f"❌ Не сохранилось: {error}", reply_markup=kb_edit_skip("build"))
    await state.set_state(EditChamp.menu)
    await show_edit_menu(message, data["edit_id"])


@dp.message(EditChamp.build, F.text, not_a_command)
async def edit_build_text(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    url = (message.text or "").strip()
    if url and not (url.startswith("http://") or url.startswith("https://")):
        return await message.answer("URL должен начинаться с http:// или https://:")
    data = await state.get_data()
    await update_champ_fields(data["edit_id"], buildUrl=url[:MAX_URL], buildFileId="")
    await state.set_state(EditChamp.menu)
    await show_edit_menu(message, data["edit_id"])


@dp.message(EditChamp.buildDesc, F.text, not_a_command)
async def edit_build_desc(message: Message, state: FSMContext):
    if not is_admin(message):
        return await deny(message)
    data = await state.get_data()
    await update_champ_fields(data["edit_id"], buildDesc=(message.text or "").strip()[:MAX_TEXT])
    await state.set_state(EditChamp.menu)
    await show_edit_menu(message, data["edit_id"])


@dp.callback_query(F.data.startswith("edit_clear:"))
async def cb_edit_clear(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    field = (callback.data or "").split(":", 1)[1]
    data = await state.get_data()
    champ_id = data.get("edit_id")
    if not champ_id:
        return await callback.answer("Ошибка", show_alert=True)

    if field == "emoji":
        await update_champ_fields(champ_id, portraitUrl="", portraitFileId="", emoji="🗡️")
    elif field == "build":
        await update_champ_fields(champ_id, buildUrl="", buildFileId="")
    elif field == "buildDesc":
        await update_champ_fields(champ_id, buildDesc="")

    await state.set_state(EditChamp.menu)
    await show_edit_menu(callback, champ_id)


@dp.callback_query(F.data == "edit_back")
async def cb_edit_back(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    data = await state.get_data()
    if data.get("edit_id"):
        await state.set_state(EditChamp.menu)
        await show_edit_menu(callback, data["edit_id"])
    else:
        await state.set_state(EditChamp.list)
        await show_champ_list(callback, 0)


@dp.callback_query(EditChamp.confirmDelete, F.data == "delete_confirm:yes")
async def cb_delete_yes(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback):
        return await deny(callback)
    data = await state.get_data()
    champ_id = data.get("edit_id")
    if not champ_id:
        await callback.answer("Ошибка: чемпион не выбран", show_alert=True)
        return
    removed = {"ok": False}

    def mutate(items):
        kept = [c for c in items if c.get("id") != champ_id]
        removed["ok"] = len(kept) != len(items)
        return kept

    await gist_mutate(mutate)
    await callback.message.edit_text("✅ Чемпион удалён." if removed["ok"] else "❌ Чемпион не найден.")
    await state.update_data(edit_id=None)
    await state.set_state(EditChamp.list)
    await callback.answer()


# ================= LIST / EXPORT =================
@dp.message(has_photo_or_document)
async def photo_wrong_step(message: Message):
    """Фото вне шага портрета/сборки раньше просто пропадало."""
    if not is_admin(message):
        return
    await message.answer(
        "Сейчас фото некуда сохранить.\n"
        "В /add оно принимается на шаге портрета и на шаге сборки.\n"
        "В /edit откройте чемпиона и нажмите «Портрет» или «Сборка»."
    )


@dp.message(Command("list"))
async def cmd_list(message: Message):
    if not is_admin(message):
        return await deny(message)
    try:
        champions = await gist_read()
        if not champions:
            return await message.answer("Список пуст.")
        lines = [f"{esc(c.get('id'))} — {esc(c.get('name'))}" for c in champions[-30:]]
        await message.answer(
            "Последние:\n\n" + "\n".join(lines) + f"\n\nВсего: {len(champions)}",
            parse_mode="HTML",
        )
    except Exception as error:  # noqa: BLE001
        log.exception("Ошибка /list")
        await message.answer(f"❌ {error}")


@dp.message(Command("export"))
async def cmd_export(message: Message):
    if not is_admin(message):
        return await deny(message)
    try:
        champions = await gist_read()
        content = json.dumps(champions, ensure_ascii=False, indent=2).encode("utf-8")
        await message.answer_document(
            BufferedInputFile(content, filename="champions.json"),
            caption=f"Экспорт: {len(champions)} чемпионов",
        )
    except Exception as error:  # noqa: BLE001
        log.exception("Ошибка /export")
        await message.answer(f"❌ {error}")


# ============================================================
#  API ДЛЯ MINI APP
# ============================================================
def _build_allowed_origins() -> list:
    raw = os.getenv("ALLOWED_ORIGINS", "")
    origins = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    if WEBAPP_URL:
        parsed = urlparse(WEBAPP_URL)
        if parsed.scheme and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if origin not in origins:
                origins.append(origin)
    return origins


ALLOWED_ORIGINS = _build_allowed_origins()


def _origin_allowed(origin: str) -> bool:
    if not origin:
        return True  # не браузерный клиент (curl, бот)
    if "*" in ALLOWED_ORIGINS:
        return True
    return origin.rstrip("/") in ALLOWED_ORIGINS


def cors_headers(request: web.Request) -> dict:
    headers = {
        "Vary": "Origin",
        "Access-Control-Allow-Headers": "Content-Type, X-Init-Data, X-Admin-Token, X-Admin-Pin",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Max-Age": "600",
    }
    origin = request.headers.get("Origin", "")
    if origin and _origin_allowed(origin):
        headers["Access-Control-Allow-Origin"] = origin
    return headers


def json_ok(request: web.Request, data: dict | None = None, status: int = 200):
    return web.json_response({"ok": True, **(data or {})}, status=status, headers=cors_headers(request))


def json_err(request: web.Request, message: str, status: int = 400):
    return web.json_response({"ok": False, "error": message}, status=status, headers=cors_headers(request))


def preflight(request: web.Request):
    return web.Response(status=204, headers=cors_headers(request))


# ---------- авторизация ----------
def _token_secret() -> bytes:
    seed = (ADMIN_PIN or BOT_TOKEN or "insecure-seed").encode()
    return hashlib.sha256(b"biblio-admin-token:" + seed).digest()


def issue_token(user_id: int) -> str:
    expires = int(time.time()) + TOKEN_TTL
    payload = f"{int(user_id)}.{expires}"
    signature = hmac.new(_token_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def check_token(token: str) -> int | None:
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(_token_secret(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[2]):
        return None
    try:
        user_id = int(parts[0])
        if user_id > 0 and int(parts[1]) > int(time.time()):
            return user_id
        return None
    except ValueError:
        return None


def verify_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> tuple[bool, int]:
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", "")
        if not received_hash or not bot_token:
            return False, 0
        data_check = "\n".join(f"{key}={value}" for key, value in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return False, 0

        # auth_date обязателен: отсутствие даты не должно обходить проверку срока.
        auth_date_raw = parsed.get("auth_date")
        if not auth_date_raw:
            return False, 0
        auth_date = int(auth_date_raw)
        now = int(time.time())

        # Допускаем небольшой clock skew, но не дату из будущего.
        if auth_date > now + 60:
            log.warning("Отклонён initData с будущим auth_date=%s", auth_date)
            return False, 0
        if now - auth_date > max_age:
            log.warning("Отклонены устаревшие initData (auth_date=%s)", auth_date)
            return False, 0

        user = json.loads(parsed.get("user", "{}"))
        if not isinstance(user, dict):
            return False, 0
        user_id = int(user.get("id", 0) or 0)
        if user_id <= 0:
            return False, 0
        return True, user_id
    except Exception:  # noqa: BLE001 — любая ошибка разбора = отказ
        return False, 0


_attempts: dict[str, list] = defaultdict(list)
ATTEMPT_LIMIT = 20
ATTEMPT_WINDOW = 60


def rate_limited(request: web.Request) -> bool:
    # Не доверяем X-Forwarded-For: клиент может подставить любой IP.
    # За прокси здесь будет IP самого прокси; настройте доверенную обработку
    # forwarded-заголовков на уровне инфраструктуры, если нужен лимит по клиентам.
    ip = request.remote or "unknown"
    now = time.monotonic()
    attempts = [ts for ts in _attempts[ip] if now - ts < ATTEMPT_WINDOW]
    _attempts[ip] = attempts
    if len(attempts) >= ATTEMPT_LIMIT:
        return True
    attempts.append(now)
    return False


async def authorize(request: web.Request, allow_pin: bool) -> tuple[bool, int]:
    init_data = request.headers.get("X-Init-Data", "")
    if init_data:
        ok, user_id = verify_init_data(init_data, BOT_TOKEN)
        if ok and user_id in _admin_ids:
            return True, user_id

    token = request.headers.get("X-Admin-Token", "")
    token_user_id = check_token(token)
    if token_user_id is not None and token_user_id in _admin_ids:
        return True, token_user_id

    if allow_pin:
        pin = request.headers.get("X-Admin-Pin", "")
        if pin and ADMIN_PIN and hmac.compare_digest(pin, ADMIN_PIN):
            return True, ADMIN_ID

    return False, 0


async def handle_api_auth(request: web.Request):
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)
    if request.method != "POST":
        return json_err(request, "method not allowed", 405)
    if rate_limited(request):
        return json_err(request, "too many attempts", 429)

    allowed, user_id = await authorize(request, allow_pin=True)
    if not allowed:
        return json_err(request, "unauthorized", 403)

    token = issue_token(user_id)
    return json_ok(request, {"token": token, "expires": int(time.time()) + TOKEN_TTL})


async def handle_api_champions(request: web.Request):
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)
    if request.method != "GET":
        return json_err(request, "method not allowed", 405)
    try:
        champions = normalize_champions(await gist_read())
    except Exception:  # noqa: BLE001
        log.exception("Не удалось прочитать Gist")
        return json_err(request, "storage unavailable", 502)
    response = json_ok(request, {"champions": champions})
    response.headers["Cache-Control"] = "no-store"
    return response


async def handle_api_save(request: web.Request):
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)
    if request.method != "POST":
        return json_err(request, "method not allowed", 405)
    if rate_limited(request):
        return json_err(request, "too many requests", 429)

    allowed, _ = await authorize(request, allow_pin=False)
    if not allowed:
        return json_err(request, "unauthorized", 403)

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return json_err(request, "invalid json", 400)
    if not isinstance(payload, dict):
        return json_err(request, "invalid payload", 400)

    action = payload.get("action")
    created_id = None

    try:
        if action == "upsert":
            champion = sanitize_champion(payload.get("champion"))
            if champion is None:
                return json_err(request, "name required")

            def mutate(items):
                nonlocal created_id
                existing = next(
                    (i for i, item in enumerate(items) if item.get("id") == champion.get("id") and champion.get("id")),
                    -1,
                )
                if existing >= 0:
                    champion["id"] = items[existing]["id"]
                    items[existing] = champion
                else:
                    champion["id"] = max((c.get("id", 0) for c in items), default=0) + 1
                    items.append(champion)
                created_id = champion["id"]
                return items

            champions = await gist_mutate(mutate)

        elif action == "delete":
            try:
                champ_id = int(payload.get("id"))
            except (TypeError, ValueError):
                return json_err(request, "id required")
            champions = await gist_mutate(lambda items: [c for c in items if c.get("id") != champ_id])

        elif action == "replace":
            incoming = payload.get("champions")
            if not isinstance(incoming, list):
                return json_err(request, "array required")
            if len(incoming) > MAX_CHAMPIONS:
                return json_err(request, f"too many champions (max {MAX_CHAMPIONS})", 413)
            # Не заменяем рабочую базу частично очищенным импортом.
            invalid_indexes = [
                index + 1
                for index, item in enumerate(incoming)
                if sanitize_champion(item) is None
            ]
            if invalid_indexes:
                preview = ", ".join(str(index) for index in invalid_indexes[:20])
                suffix = "…" if len(invalid_indexes) > 20 else ""
                return json_err(
                    request,
                    f"import contains invalid records at positions: {preview}{suffix}",
                    400,
                )
            clean = normalize_champions(incoming)
            if len(clean) != len(incoming):
                return json_err(request, "import validation failed; no data was changed", 400)
            champions = await gist_mutate(lambda items: clean)

        else:
            return json_err(request, "unknown action")

        return json_ok(request, {"champions": champions, "id": created_id})
    except ValueError as error:
        return json_err(request, str(error), 413)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка сохранения через API")
        return json_err(request, "storage error", 500)


async def handle_api_guides(request: web.Request):
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)
    if request.method != "GET":
        return json_err(request, "method not allowed", 405)
    try:
        guides = await gist_guides_read()
    except Exception:  # noqa: BLE001
        log.exception("Не удалось прочитать Gist с гайдами")
        return json_err(request, "storage unavailable", 502)
    response = json_ok(request, {"guides": guides})
    response.headers["Cache-Control"] = "no-store"
    return response


async def handle_api_save_guide(request: web.Request):
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)
    if request.method != "POST":
        return json_err(request, "method not allowed", 405)
    if rate_limited(request):
        return json_err(request, "too many requests", 429)

    allowed, _ = await authorize(request, allow_pin=False)
    if not allowed:
        return json_err(request, "unauthorized", 403)

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return json_err(request, "invalid json", 400)
    if not isinstance(payload, dict):
        return json_err(request, "invalid payload", 400)

    action = payload.get("action")
    created_id = None

    try:
        guides = await gist_guides_read()

        if action == "upsert":
            guide = payload.get("guide")
            if not isinstance(guide, dict) or not guide.get("title"):
                return json_err(request, "title required")

            guide = dict(guide)
            gid = guide.get("id")
            idx = next((i for i, g in enumerate(guides) if g.get("id") == gid and gid), -1)
            if idx >= 0:
                guide["id"] = guides[idx]["id"]
                guides[idx] = guide
            else:
                numeric_ids = [g.get("id", 0) for g in guides if isinstance(g.get("id", 0), int)]
                guide["id"] = max(numeric_ids, default=0) + 1
                guides.append(guide)
            created_id = guide["id"]

        elif action == "delete":
            try:
                gid = int(payload.get("id"))
            except (TypeError, ValueError):
                return json_err(request, "id required")
            guides = [g for g in guides if g.get("id") != gid]

        else:
            return json_err(request, "unknown action")

        await gist_guides_write(guides)
        return json_ok(request, {"guides": guides, "id": created_id})
    except Exception:  # noqa: BLE001
        log.exception("Ошибка сохранения гайда через API")
        return json_err(request, "storage error", 500)


async def handle_api_upload(request: web.Request):
    """Загружает картинку для гайда в Telegram и возвращает Telegram file_id."""
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)
    if request.method != "POST":
        return json_err(request, "method not allowed", 405)
    if rate_limited(request):
        return json_err(request, "too many requests", 429)

    allowed, _ = await authorize(request, allow_pin=True)
    if not allowed:
        return json_err(request, "unauthorized", 403)

    try:
        post = await request.post()
        file_field = post.get("file")
        if not file_field or not hasattr(file_field, "file"):
            return json_err(request, "no file")

        data = file_field.file.read()
        if not data:
            return json_err(request, "empty file")

        if _bot_instance is None:
            return json_err(request, "bot unavailable", 503)

        file_id = None
        try:
            msg = await _bot_instance.send_photo(
                chat_id=ADMIN_ID,
                photo=BufferedInputFile(data, filename="guide_image.jpg"),
                caption="Картинка для гайда",
            )
            file_id = msg.photo[-1].file_id
        except Exception as error:  # noqa: BLE001
            if "PHOTO_INVALID_DIMENSIONS" in str(error) or "Bad Request" in str(error):
                log.warning("Фото не подошло по размерам, отправляю как документ.")
                msg = await _bot_instance.send_document(
                    chat_id=ADMIN_ID,
                    document=BufferedInputFile(data, filename="guide_image.jpg"),
                    caption="📖 Картинка для гайда (файлом)",
                )
                file_id = msg.document.file_id
            else:
                raise

        return json_ok(request, {"file_id": file_id})
    except Exception as error:  # noqa: BLE001
        log.exception("Ошибка загрузки изображения для гайда")
        return json_err(request, str(error), 500)


_health_cache = {"checked_at": 0.0, "ok": False}


async def handle_api_health(request: web.Request):
    if not _origin_allowed(request.headers.get("Origin", "")):
        return json_err(request, "origin not allowed", 403)
    if request.method == "OPTIONS":
        return preflight(request)

    now = time.monotonic()
    if now - _health_cache["checked_at"] > 60:
        try:
            await gist_read()
            _health_cache["ok"] = True
        except Exception:  # noqa: BLE001
            _health_cache["ok"] = False
        _health_cache["checked_at"] = now

    return json_ok(request, {
        "service": "biblio-bot-api",
        "storage": "ok" if _health_cache["ok"] else "unavailable",
        "bot": "admin" if ADMIN_ID else "misconfigured",
    })


async def handle_api_image(request: web.Request):
    """Отдаёт картинку, сохранённую в Telegram (file_id чемпиона)."""
    if request.method == "OPTIONS":
        return preflight(request)
    file_id = request.match_info.get("file_id", "")
    if not FILE_ID_RE.fullmatch(file_id):
        return web.Response(status=400, text="bad file id")
    try:
        data, mime = await load_image(file_id)
    except Exception:  # noqa: BLE001 — файл мог быть удалён или бот недоступен
        log.warning("Не удалось отдать изображение %s", file_id[:24])
        return web.Response(status=404, text="image not found")
    return web.Response(
        body=data,
        content_type=mime,
        headers={
            "Cache-Control": "public, max-age=604800",
            "Access-Control-Allow-Origin": "*",
        },
    )


async def start_api_server():
    app = web.Application(client_max_size=1024 * 1024)
    app.router.add_route("*", "/api/auth", handle_api_auth)
    app.router.add_route("*", "/api/champions", handle_api_champions)
    app.router.add_route("*", "/api/image/{file_id}", handle_api_image)
    app.router.add_route("*", "/api/save", handle_api_save)
    app.router.add_route("*", "/api/guides", handle_api_guides)
    app.router.add_route("*", "/api/save-guide", handle_api_save_guide)
    app.router.add_route("*", "/api/upload", handle_api_upload)
    app.router.add_route("*", "/api/health", handle_api_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("API server on port %s", PORT)
    if not ALLOWED_ORIGINS:
        log.warning(
            "ALLOWED_ORIGINS не задан и WEBAPP_URL пуст: браузерные запросы с Origin будут отклоняться. "
            "Задайте ALLOWED_ORIGINS (например, https://your-name.github.io)."
        )


# ============================================================
#  СТАРТ
# ============================================================
async def main():
    global _bot_instance, _admin_ids
    missing = [
        name for name, value in (
            ("BOT_TOKEN", BOT_TOKEN),
            ("GITHUB_TOKEN", GITHUB_TOKEN),
            ("GIST_ID", GIST_ID),
            ("ADMIN_ID", ADMIN_ID),
        ) if not value
    ]
    if missing:
        raise SystemExit("Заполните переменные окружения: " + ", ".join(missing))
    if not ADMIN_PIN:
        log.warning("ADMIN_PIN не задан: вход в админку возможен только из Telegram.")

    bot = Bot(token=BOT_TOKEN)
    _bot_instance = bot
    try:
        _admin_ids = await gist_admins_read()
        log.info("Загружены администраторы: %s", len(_admin_ids))
    except Exception:
        _admin_ids = {ADMIN_ID} if ADMIN_ID else set()
        log.exception("Не удалось загрузить список администраторов; доступ оставлен только ADMIN_ID")
    await start_api_server()
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        _bot_instance = None
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
