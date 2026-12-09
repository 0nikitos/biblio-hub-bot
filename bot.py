import os
import io
import json
import httpx
import hashlib
import hmac
import asyncio
from urllib.parse import parse_qsl
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, BufferedInputFile, InlineKeyboardButton, WebAppInfo
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# ---------- КОНФИГ ----------
BOT_TOKEN    = os.getenv("BOT_TOKEN", "")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GIST_ID      = os.getenv("GIST_ID", "")
ADMIN_ID     = int(os.getenv("ADMIN_ID", "0"))
ADMIN_PIN    = os.getenv("ADMIN_PIN", "")
PORT         = int(os.getenv("PORT", "8080"))
WEBAPP_URL   = os.getenv("WEBAPP_URL", "")

GIST_FILENAME = "champions.json"
GIST_API = f"https://api.github.com/gists/{GIST_ID}"
GH_HEADERS = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}

TELEGRAPH_UPLOAD = "https://telegra.ph/upload?source=bugtracker"
MAX_IMAGE_BYTES = 5 * 1024 * 1024

FACTIONS = ["High Elves","Banner Lords","Sacred Order","Barbarians","Ogryn Tribes",
            "Lizardmen","Skinwalkers","Orcs","Demonspawn","Undead Hordes",
            "Dark Elves","Knight Revenant","Shadowkin","Dwarves"]
FACTIONS_RU = {
    "High Elves":"Высшие эльфы","Banner Lords":"Лорды знамён","Sacred Order":"Священный орден",
    "Barbarians":"Варвары","Ogryn Tribes":"Племена огринов","Lizardmen":"Ящеролюды",
    "Skinwalkers":"Скиноходы","Orcs":"Орки","Demonspawn":"Порождения демонов",
    "Undead Hordes":"Орды нежити","Dark Elves":"Тёмные эльфы","Knight Revenant":"Рыцари-призраки",
    "Shadowkin":"Теневики","Dwarves":"Гномы"
}
ELEMENTS = ["Magic","Force","Spirit","Void"]
ELEMENTS_RU = {"Magic":"Магия","Force":"Сила","Spirit":"Дух","Void":"Пустота"}

PAGE_SIZE = 10

dp = Dispatcher()

class AddChamp(StatesGroup):
    name = State(); faction = State(); element = State()
    emoji = State(); build = State(); build_desc = State(); confirm = State()

class EditChamp(StatesGroup):
    list = State(); menu = State()
    name = State(); faction = State(); element = State()
    emoji = State(); build = State(); buildDesc = State()
    confirmDelete = State()

# ============================================================
#  GIST
# ============================================================
async def gist_read() -> list:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(GIST_API, headers=GH_HEADERS)
        r.raise_for_status()
        content = r.json()["files"].get(GIST_FILENAME, {}).get("content", "[]")
        try:
            arr = json.loads(content)
            return arr if isinstance(arr, list) else []
        except Exception:
            return []

async def gist_write(champs: list):
    body = {"files": {GIST_FILENAME: {"content": json.dumps(champs, ensure_ascii=False, indent=2)}}}
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.patch(GIST_API, headers=GH_HEADERS, json=body)
        r.raise_for_status()

async def get_champ(champ_id: int):
    for c in await gist_read():
        if c.get("id") == champ_id:
            return c
    return None

async def update_champ_field(champ_id: int, field: str, value) -> bool:
    champs = await gist_read()
    found = False
    for c in champs:
        if c.get("id") == champ_id:
            c[field] = value
            found = True
            break
    if found:
        await gist_write(champs)
    return found

# ============================================================
#  ИЗОБРАЖЕНИЯ
# ============================================================
async def upload_image(image_bytes: bytes) -> str:
    # ... проверки размера и формата (как в Шаге 1) ...

    # Сначала пробуем Telegra.ph
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            files = {"file": ("file", image_bytes, mime)}
            r = await client.post(TELEGRAPH_UPLOAD, files=files)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list) and data and "src" in data[0]:
                return "https://telegra.ph" + data[0]["src"]
    except Exception:
        pass  # Если Telegra.ph не сработал, идём дальше

    # Запасной вариант — catbox.moe
    async with httpx.AsyncClient(timeout=30) as client:
        files = {"fileToUpload": ("image.jpg", image_bytes, mime)}
        data = {"reqtype": "fileupload"}
        r = await client.post("https://catbox.moe/user/api.php", data=data, files=files)
        r.raise_for_status()
        return r.text.strip()  # catbox возвращает прямую ссылку текстом

async def download_telegram_photo(message: Message, bot: Bot) -> bytes:
    photo = message.photo[-1]
    file = await bot.get_file(photo.file_id)
    buf = io.BytesIO()
    await bot.download_file(file.file_path, buf)
    return buf.getvalue()

# ============================================================
#  КЛАВИАТУРЫ
# ============================================================
def kb_factions():
    b = InlineKeyboardBuilder()
    for f in FACTIONS: b.button(text=FACTIONS_RU[f], callback_data=f"frac:{f}")
    b.adjust(2); return b.as_markup()

def kb_elements():
    b = InlineKeyboardBuilder()
    for e in ELEMENTS: b.button(text=ELEMENTS_RU[e], callback_data=f"el:{e}")
    b.adjust(2); return b.as_markup()

def kb_skip(field):
    b = InlineKeyboardBuilder()
    b.button(text="⏭ Пропустить", callback_data=f"skip:{field}")
    return b.as_markup()

def kb_confirm():
    b = InlineKeyboardBuilder()
    b.button(text="✅ Сохранить", callback_data="save:yes")
    b.button(text="❌ Отмена", callback_data="save:no")
    b.adjust(1); return b.as_markup()

def kb_edit_skip(field):
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Очистить", callback_data=f"edit_clear:{field}")
    b.button(text="◀ Назад", callback_data="edit_back")
    b.adjust(2); return b.as_markup()

def is_admin(src) -> bool:
    return src.from_user.id == ADMIN_ID

async def deny(target):
    if isinstance(target, Message): await target.answer("⛔ Доступ только для администратора.")
    else: await target.answer("⛔ Доступ только для администратора.", show_alert=True)

# ============================================================
#  КОМАНДЫ БОТА
# ============================================================
@dp.message(Command("start"))
async def cmd_start(m: Message):
    text = "👋 Привет!\n\n"
    if is_admin(m):
        text += (
            "Управление:\n"
            "/add — добавить чемпиона (можно с фото)\n"
            "/edit — редактировать (кнопки или имя текстом)\n"
            "/list — список\n"
            "/export — скачать JSON\n"
            "/help — помощь\n\n"
            "📱 Mini App: см. кнопку ниже."
        )
    else:
        text += "📱 Откройте Библиотеку кнопкой ниже."

    b = InlineKeyboardBuilder()
    if WEBAPP_URL:
        b.button(text="📚 Открыть Библиотеку", web_app=WebAppInfo(url=WEBAPP_URL))
    await m.answer(text, reply_markup=b.as_markup() if WEBAPP_URL else None)

@dp.message(Command("help"))
async def cmd_help(m: Message):
    if not is_admin(m):
        return await m.answer("Этот бот открывает Mini App. Нажмите кнопку в /start.")
    await m.answer(
        "Добавление: /add\n"
        "Редактирование: /edit (кнопки) или /edit <имя>\n"
        "Список: /list\n"
        "Бэкап: /export\n\n"
        "Сохранения из Mini App идут через API бота — Gist обновляется сразу."
    )

# ================= ADD =================
@dp.message(Command("add"))
async def cmd_add(m: Message, state: FSMContext):
    if not is_admin(m): return await deny(m)
    await state.set_state(AddChamp.name)
    await m.answer("Шаг 1/6. Имя чемпиона:")

@dp.message(AddChamp.name, F.text)
async def s_name(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if not name: return await m.answer("Имя не может быть пустым:")
    await state.update_data(name=name)
    await state.set_state(AddChamp.faction)
    await m.answer("Шаг 2/6. Фракция:", reply_markup=kb_factions())

@dp.callback_query(AddChamp.faction, F.data.startswith("frac:"))
async def s_frac(cb: CallbackQuery, state: FSMContext):
    frac = cb.data.split(":",1)[1]
    await state.update_data(frac=frac)
    await state.set_state(AddChamp.element)
    await cb.message.edit_text(f"Фракция: {FACTIONS_RU[frac]}\n\nШаг 3/6. Стихия:", reply_markup=kb_elements())
    await cb.answer()

@dp.callback_query(AddChamp.element, F.data.startswith("el:"))
async def s_el(cb: CallbackQuery, state: FSMContext):
    el = cb.data.split(":",1)[1]
    await state.update_data(el=el)
    await state.set_state(AddChamp.emoji)
    await cb.message.edit_text(
        f"Стихия: {ELEMENTS_RU[el]}\n\n"
        "Шаг 4/6. Отправьте эмодзи (🗡️), фото портрета или пропустите:",
        reply_markup=kb_skip("emoji")
    )
    await cb.answer()

@dp.callback_query(AddChamp.emoji, F.data.startswith("skip:"))
async def s_emoji_skip(cb: CallbackQuery, state: FSMContext):
    await state.update_data(emoji="🗡️", portraitUrl="")
    await state.set_state(AddChamp.build)
    await cb.message.edit_text(
        "Шаг 5/6. Отправьте фото сборки или вставьте URL:",
        reply_markup=kb_skip("build")
    )
    await cb.answer()

@dp.message(AddChamp.emoji, F.photo)
async def s_emoji_photo(m: Message, state: FSMContext, bot: Bot):
    await m.answer("⏳ Загружаю портрет...")
    try:
        img = await download_telegram_photo(m, bot)
        url = await upload_image(img)
        await state.update_data(emoji="🖼️", portraitUrl=url)
        await state.set_state(AddChamp.build)
        await m.answer(f"✅ {url}\n\nШаг 5/6. Фото сборки или URL:", reply_markup=kb_skip("build"))
    except Exception as e:
        await m.answer(f"❌ {e}\n\nОтправьте эмодзи текстом или пропустите:", reply_markup=kb_skip("emoji"))

@dp.message(AddChamp.emoji, F.text)
async def s_emoji_text(m: Message, state: FSMContext):
    emoji = (m.text or "🗡️").strip()[:4] or "🗡️"
    await state.update_data(emoji=emoji, portraitUrl="")
    await state.set_state(AddChamp.build)
    await m.answer("Шаг 5/6. Фото сборки или URL:", reply_markup=kb_skip("build"))

@dp.callback_query(AddChamp.build, F.data.startswith("skip:"))
async def s_build_skip(cb: CallbackQuery, state: FSMContext):
    await state.update_data(build_url="")
    await state.set_state(AddChamp.build_desc)
    await cb.message.edit_text("Шаг 6/6. Описание сборки:", reply_markup=kb_skip("build_desc"))
    await cb.answer()

@dp.message(AddChamp.build, F.photo)
async def s_build_photo(m: Message, state: FSMContext, bot: Bot):
    await m.answer("⏳ Загружаю сборку...")
    try:
        img = await download_telegram_photo(m, bot)
        url = await upload_image(img)
        await state.update_data(build_url=url)
        await state.set_state(AddChamp.build_desc)
        await m.answer(f"✅ {url}\n\nШаг 6/6. Описание сборки:", reply_markup=kb_skip("build_desc"))
    except Exception as e:
        await m.answer(f"❌ {e}\n\nВставьте URL или пропустите:", reply_markup=kb_skip("build_desc"))

@dp.message(AddChamp.build, F.text)
async def s_build_text(m: Message, state: FSMContext):
    url = (m.text or "").strip()
    if url and not (url.startswith("http://") or url.startswith("https://")):
        return await m.answer("URL должен начинаться с http:// или https://:")
    await state.update_data(build_url=url)
    await state.set_state(AddChamp.build_desc)
    await m.answer("Шаг 6/6. Описание сборки:", reply_markup=kb_skip("build_desc"))

@dp.callback_query(AddChamp.build_desc, F.data.startswith("skip:"))
async def s_desc_skip(cb: CallbackQuery, state: FSMContext):
    await state.update_data(build_desc="")
    await show_add_confirm(cb, state); await cb.answer()

@dp.message(AddChamp.build_desc, F.text)
async def s_desc_text(m: Message, state: FSMContext):
    await state.update_data(build_desc=(m.text or "").strip())
    await show_add_confirm(m, state)

async def show_add_confirm(target, state: FSMContext):
    d = await state.get_data()
    await state.set_state(AddChamp.confirm)
    portrait = "🖼️ " + d["portraitUrl"] if d.get("portraitUrl") else "эмодзи " + d.get("emoji","🗡️")
    text = (
        "Проверьте:\n\n"
        f"👤 {d['name']}\n"
        f"🏰 {FACTIONS_RU[d['frac']]}\n"
        f"🔮 {ELEMENTS_RU[d['el']]}\n"
        f"🖼️ {portrait}\n"
        f"🏗️ {d.get('build_url') or '—'}\n"
        f"📝 {d.get('build_desc') or '—'}\n\nСохранить?"
    )
    if isinstance(target, Message): await target.answer(text, reply_markup=kb_confirm())
    else: await target.message.edit_text(text, reply_markup=kb_confirm())

@dp.callback_query(AddChamp.confirm, F.data.startswith("save:"))
async def s_save(cb: CallbackQuery, state: FSMContext):
    if cb.data == "save:no":
        await state.clear(); await cb.message.edit_text("Отменено."); return await cb.answer()
    d = await state.get_data()
    await cb.message.edit_text("⏳ Сохраняю в Gist..."); await cb.answer()
    try:
        champs = await gist_read()
        new_id = max([c.get("id",0) for c in champs], default=0) + 1
        champs.append({
            "id": new_id, "name": d["name"], "el": d["el"], "frac": d["frac"],
            "role": "Attack", "emoji": d.get("emoji","🗡️"),
            "portraitUrl": d.get("portraitUrl",""), "desc": "",
            "base": {"HP":10000,"ATK":1000,"DEF":1000,"SPD":100,"ACC":0,"RES":20,"CDMG":50},
            "skills": [],
            "buildUrl": d.get("build_url",""), "buildDesc": d.get("build_desc","")
        })
        await gist_write(champs)
        await cb.message.edit_text(f"✅ «{d['name']}» добавлен (id {new_id}).")
    except Exception as e:
        await cb.message.edit_text(f"❌ Ошибка: {e}")
    finally:
        await state.clear()

# ================= EDIT =================
@dp.message(Command("edit"))
async def cmd_edit(m: Message, state: FSMContext, command: CommandObject):
    if not is_admin(m): return await deny(m)

    if command.args:
        query = command.args.strip().lower()
        champs = await gist_read()
        matches = [c for c in champs if query in c["name"].lower()]
        if len(matches) == 1:
            await state.update_data(edit_id=matches[0]["id"])
            await state.set_state(EditChamp.menu)
            await show_edit_menu(m, matches[0]["id"])
            return
        elif len(matches) > 1:
            await state.set_state(EditChamp.list)
            await show_filtered_champs(m, matches, command.args.strip())
            return
        else:
            await m.answer(f"По запросу «{command.args}» ничего не найдено. Показываю всех.")

    await state.set_state(EditChamp.list)
    await state.update_data(edit_id=None)
    await show_champ_list(m, 0)

async def show_champ_list(target, page: int = 0):
    champs = await gist_read()
    if not champs:
        if isinstance(target, Message): await target.answer("Список пуст. Добавьте: /add")
        else: await target.message.edit_text("Список пуст.")
        return

    total = len(champs)
    total_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    end = min(start + PAGE_SIZE, total)
    page_champs = champs[start:end]

    b = InlineKeyboardBuilder()
    for c in page_champs:
        emoji = c.get("emoji") or "❓"
        b.button(text=f"{emoji} {c['name']}", callback_data=f"edit_champ:{c['id']}")
    b.adjust(2)

    nav = []
    if page > 0: nav.append(InlineKeyboardButton(text="◀", callback_data=f"edit_page:{page-1}"))
    nav.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1: nav.append(InlineKeyboardButton(text="▶", callback_data=f"edit_page:{page+1}"))
    if nav: b.row(*nav)

    text = (
        f"📋 <b>Чемпионы ({total})</b>\n"
        "Тапните кнопку или <b>введите имя</b> в чат для поиска:"
    )
    if isinstance(target, Message):
        await target.answer(text, reply_markup=b.as_markup(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=b.as_markup(), parse_mode="HTML")
        await target.answer()

async def show_filtered_champs(target, matches, query):
    b = InlineKeyboardBuilder()
    for c in matches:
        emoji = c.get("emoji") or "❓"
        b.button(text=f"{emoji} {c['name']}", callback_data=f"edit_champ:{c['id']}")
    b.adjust(2)
    b.row(InlineKeyboardButton(text="◀ Все чемпионы", callback_data="edit_page:0"))

    text = f"🔍 Найдено <b>{len(matches)}</b> по «{query}»:"
    if isinstance(target, Message):
        await target.answer(text, reply_markup=b.as_markup(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=b.as_markup(), parse_mode="HTML")
        await target.answer()

@dp.message(EditChamp.list, F.text)
async def edit_list_search(m: Message, state: FSMContext):
    query = (m.text or "").strip()
    if not query:
        return await m.answer("Введите имя чемпиона или выберите кнопкой.")

    champs = await gist_read()
    q = query.lower()
    matches = [c for c in champs if q in c["name"].lower()]

    if not matches:
        return await m.answer(
            f"Ничего не найдено по «{query}».\n"
            "Попробуйте другое имя или /edit — покажет полный список."
        )

    if len(matches) == 1:
        await state.update_data(edit_id=matches[0]["id"])
        await state.set_state(EditChamp.menu)
        await show_edit_menu(m, matches[0]["id"])
        return

    await show_filtered_champs(m, matches, query)

@dp.message(EditChamp.menu, F.text)
async def edit_menu_hint(m: Message, state: FSMContext):
    await m.answer(
        "Выберите поле кнопкой ниже.\n"
        "Чтобы сменить чемпиона — /edit или /edit <имя>."
    )

@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery): await cb.answer()

@dp.callback_query(F.data.startswith("edit_page:"))
async def cb_edit_page(cb: CallbackQuery, state: FSMContext):
    page = int(cb.data.split(":")[1])
    await state.set_state(EditChamp.list)
    await show_champ_list(cb, page)

@dp.callback_query(F.data.startswith("edit_champ:"))
async def cb_edit_champ(cb: CallbackQuery, state: FSMContext):
    champ_id = int(cb.data.split(":")[1])
    await state.update_data(edit_id=champ_id)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(cb, champ_id)

async def show_edit_menu(target, champ_id: int):
    champ = await get_champ(champ_id)
    if not champ:
        if isinstance(target, Message): await target.answer("Чемпион не найден.")
        else: await target.answer("Чемпион не найден.", show_alert=True)
        return

    portrait = "🖼️ фото" if champ.get("portraitUrl") else f"эмодзи {champ.get('emoji','?')}"
    build = "🖼️ фото" if champ.get("buildUrl") else "—"

    text = (
        f"✏️ <b>{champ['name']}</b>\n\n"
        f"Имя: {champ['name']}\n"
        f"Фракция: {FACTIONS_RU.get(champ['frac'], champ['frac'])}\n"
        f"Стихия: {ELEMENTS_RU.get(champ['el'], champ['el'])}\n"
        f"Портрет: {portrait}\n"
        f"Сборка: {build}\n"
        f"Описание сборки: {champ.get('buildDesc') or '—'}"
    )

    b = InlineKeyboardBuilder()
    b.button(text="✏️ Имя", callback_data="edit_field:name")
    b.button(text="🏰 Фракция", callback_data="edit_field:faction")
    b.button(text="🔮 Стихия", callback_data="edit_field:element")
    b.button(text="🖼️ Портрет", callback_data="edit_field:emoji")
    b.button(text="🏗️ Сборка", callback_data="edit_field:build")
    b.button(text="📝 Описание сборки", callback_data="edit_field:buildDesc")
    b.button(text="🗑 Удалить", callback_data="edit_field:delete")
    b.button(text="◀ К списку", callback_data="edit_back")
    b.adjust(2, 2, 2, 1, 1)

    if isinstance(target, Message):
        await target.answer(text, reply_markup=b.as_markup(), parse_mode="HTML")
    else:
        await target.message.edit_text(text, reply_markup=b.as_markup(), parse_mode="HTML")
        await target.answer()

@dp.callback_query(F.data.startswith("edit_field:"))
async def cb_edit_field(cb: CallbackQuery, state: FSMContext):
    field = cb.data.split(":",1)[1]
    data = await state.get_data()
    champ_id = data.get("edit_id")
    if not champ_id:
        return await cb.answer("Ошибка: чемпион не выбран", show_alert=True)

    if field == "name":
        await state.set_state(EditChamp.name)
        await cb.message.edit_text("Введите новое имя:", reply_markup=kb_edit_skip("name"))
    elif field == "faction":
        await state.set_state(EditChamp.faction)
        await cb.message.edit_text("Выберите фракцию:", reply_markup=kb_factions())
    elif field == "element":
        await state.set_state(EditChamp.element)
        await cb.message.edit_text("Выберите стихию:", reply_markup=kb_elements())
    elif field == "emoji":
        await state.set_state(EditChamp.emoji)
        await cb.message.edit_text(
            "Отправьте эмодзи, фото портрета или очистите:",
            reply_markup=kb_edit_skip("emoji")
        )
    elif field == "build":
        await state.set_state(EditChamp.build)
        await cb.message.edit_text(
            "Отправьте фото сборки, URL или очистите:",
            reply_markup=kb_edit_skip("build")
        )
    elif field == "buildDesc":
        await state.set_state(EditChamp.buildDesc)
        await cb.message.edit_text("Введите описание сборки:", reply_markup=kb_edit_skip("buildDesc"))
    elif field == "delete":
        await state.set_state(EditChamp.confirmDelete)
        b = InlineKeyboardBuilder()
        b.button(text="🗑 Да, удалить", callback_data="delete_confirm:yes")
        b.button(text="◀ Отмена", callback_data="edit_back")
        b.adjust(1)
        await cb.message.edit_text(
            "Удалить этого чемпиона? Это необратимо.",
            reply_markup=b.as_markup()
        )
    await cb.answer()

@dp.message(EditChamp.name, F.text)
async def edit_name(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if not name: return await m.answer("Имя не может быть пустым:")
    data = await state.get_data()
    await update_champ_field(data["edit_id"], "name", name)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(m, data["edit_id"])

@dp.callback_query(EditChamp.faction, F.data.startswith("frac:"))
async def edit_faction(cb: CallbackQuery, state: FSMContext):
    frac = cb.data.split(":",1)[1]
    data = await state.get_data()
    await update_champ_field(data["edit_id"], "frac", frac)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(cb, data["edit_id"])

@dp.callback_query(EditChamp.element, F.data.startswith("el:"))
async def edit_element(cb: CallbackQuery, state: FSMContext):
    el = cb.data.split(":",1)[1]
    data = await state.get_data()
    await update_champ_field(data["edit_id"], "el", el)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(cb, data["edit_id"])

@dp.message(EditChamp.emoji, F.photo)
async def edit_emoji_photo(m: Message, state: FSMContext, bot: Bot):
    await m.answer("⏳ Загружаю...")
    try:
        img = await download_telegram_photo(m, bot)
        url = await upload_image(img)
        data = await state.get_data()
        await update_champ_field(data["edit_id"], "portraitUrl", url)
        await update_champ_field(data["edit_id"], "emoji", "🖼️")
        await state.set_state(EditChamp.menu)
        await show_edit_menu(m, data["edit_id"])
    except Exception as e:
        await m.answer(f"❌ {e}", reply_markup=kb_edit_skip("emoji"))

@dp.message(EditChamp.emoji, F.text)
async def edit_emoji_text(m: Message, state: FSMContext):
    emoji = (m.text or "🗡️").strip()[:4] or "🗡️"
    data = await state.get_data()
    await update_champ_field(data["edit_id"], "emoji", emoji)
    await update_champ_field(data["edit_id"], "portraitUrl", "")
    await state.set_state(EditChamp.menu)
    await show_edit_menu(m, data["edit_id"])

@dp.message(EditChamp.build, F.photo)
async def edit_build_photo(m: Message, state: FSMContext, bot: Bot):
    await m.answer("⏳ Загружаю...")
    try:
        img = await download_telegram_photo(m, bot)
        url = await upload_image(img)
        data = await state.get_data()
        await update_champ_field(data["edit_id"], "buildUrl", url)
        await state.set_state(EditChamp.menu)
        await show_edit_menu(m, data["edit_id"])
    except Exception as e:
        await m.answer(f"❌ {e}", reply_markup=kb_edit_skip("build"))

@dp.message(EditChamp.build, F.text)
async def edit_build_text(m: Message, state: FSMContext):
    url = (m.text or "").strip()
    if url and not (url.startswith("http://") or url.startswith("https://")):
        return await m.answer("URL должен начинаться с http:// или https://:")
    data = await state.get_data()
    await update_champ_field(data["edit_id"], "buildUrl", url)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(m, data["edit_id"])

@dp.message(EditChamp.buildDesc, F.text)
async def edit_buildDesc(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    data = await state.get_data()
    await update_champ_field(data["edit_id"], "buildDesc", text)
    await state.set_state(EditChamp.menu)
    await show_edit_menu(m, data["edit_id"])

@dp.callback_query(F.data.startswith("edit_clear:"))
async def cb_edit_clear(cb: CallbackQuery, state: FSMContext):
    field = cb.data.split(":",1)[1]
    data = await state.get_data()
    champ_id = data.get("edit_id")
    if not champ_id:
        return await cb.answer("Ошибка", show_alert=True)

    if field == "emoji":
        await update_champ_field(champ_id, "portraitUrl", "")
        await update_champ_field(champ_id, "emoji", "🗡️")
    elif field == "build":
        await update_champ_field(champ_id, "buildUrl", "")
    elif field == "buildDesc":
        await update_champ_field(champ_id, "buildDesc", "")

    await state.set_state(EditChamp.menu)
    await show_edit_menu(cb, champ_id)

@dp.callback_query(F.data == "edit_back")
async def cb_edit_back(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if data.get("edit_id"):
        await state.set_state(EditChamp.menu)
        await show_edit_menu(cb, data["edit_id"])
    else:
        await state.set_state(EditChamp.list)
        await show_champ_list(cb, 0)

@dp.callback_query(EditChamp.confirmDelete, F.data == "delete_confirm:yes")
async def cb_delete_yes(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    champ_id = data.get("edit_id")
    champs = await gist_read()
    before = len(champs)
    champs = [c for c in champs if c.get("id") != champ_id]
    if len(champs) < before:
        await gist_write(champs)
        await cb.message.edit_text("✅ Чемпион удалён.")
    else:
        await cb.message.edit_text("❌ Чемпион не найден.")
    await state.update_data(edit_id=None)
    await state.set_state(EditChamp.list)
    await cb.answer()

# ================= LIST / EXPORT =================
@dp.message(Command("list"))
async def cmd_list(m: Message):
    if not is_admin(m): return await deny(m)
    try:
        champs = await gist_read()
        if not champs: return await m.answer("Список пуст.")
        lines = [f"`{c['id']}` — {c['name']}" for c in champs[-30:]]
        await m.answer("Последние:\n\n" + "\n".join(lines) + f"\n\nВсего: {len(champs)}", parse_mode="Markdown")
    except Exception as e:
        await m.answer(f"❌ {e}")

@dp.message(Command("export"))
async def cmd_export(m: Message):
    if not is_admin(m): return await deny(m)
    try:
        champs = await gist_read()
        content = json.dumps(champs, ensure_ascii=False, indent=2).encode("utf-8")
        await m.answer_document(BufferedInputFile(content, filename="champions.json"),
                                caption=f"Экспорт: {len(champs)} чемпионов")
    except Exception as e:
        await m.answer(f"❌ {e}")

# ============================================================
#  API ДЛЯ MINI APP
# ============================================================
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type, X-Init-Data, X-Admin-Pin",
    "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
    "Access-Control-Max-Age": "3600",
}

def json_ok(data=None):
    return web.json_response({"ok": True, **(data or {})}, headers=CORS)

def json_err(msg, status=400):
    return web.json_response({"ok": False, "error": msg}, status=status, headers=CORS)

def verify_init_data(init_data: str, bot_token: str):
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", "")
        if not received_hash:
            return False, 0
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return False, 0
        user = json.loads(parsed.get("user", "{}"))
        return True, user.get("id", 0)
    except Exception:
        return False, 0

async def handle_api_save(request: web.Request):
    if request.method == "OPTIONS":
        return web.Response(headers=CORS)
    if request.method != "POST":
        return json_err("method not allowed", 405)

    init_data = request.headers.get("X-Init-Data", "")
    pin = request.headers.get("X-Admin-Pin", "")
    authorized = False

    if init_data:
        ok, uid = verify_init_data(init_data, BOT_TOKEN)
        if ok and uid == ADMIN_ID:
            authorized = True

    if not authorized and pin and ADMIN_PIN and hmac.compare_digest(pin, ADMIN_PIN):
        authorized = True

    if not authorized:
        return json_err("unauthorized", 403)

    try:
        payload = await request.json()
    except Exception:
        return json_err("invalid json", 400)

    action = payload.get("action")

    try:
        champs = await gist_read()

        if action == "upsert":
            champ = payload.get("champion", {})
            if not champ.get("name"):
                return json_err("name required")
            cid = champ.get("id")
            idx = next((i for i, c in enumerate(champs) if c.get("id") == cid), -1)
            if idx >= 0:
                champs[idx] = champ
            else:
                champ["id"] = max([c.get("id", 0) for c in champs], default=0) + 1
                champs.append(champ)
        elif action == "delete":
            cid = payload.get("id")
            champs = [c for c in champs if c.get("id") != cid]
        elif action == "replace":
            arr = payload.get("champions", [])
            if not isinstance(arr, list):
                return json_err("array required")
            champs = arr
        else:
            return json_err("unknown action")

        await gist_write(champs)
        return json_ok({"champions": champs})
    except Exception as e:
        return json_err(str(e), 500)

async def handle_api_health(request: web.Request):
    if request.method == "OPTIONS":
        return web.Response(headers=CORS)
    return json_ok({"service": "biblio-bot-api"})

async def start_api_server():
    app = web.Application()
    app.router.add_route("*", "/api/save", handle_api_save)
    app.router.add_route("*", "/api/health", handle_api_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"✅ API server on port {PORT}")

# ============================================================
#  СТАРТ
# ============================================================
async def main():
    if not all([BOT_TOKEN, GITHUB_TOKEN, GIST_ID, ADMIN_ID]):
        raise SystemExit("Заполните BOT_TOKEN, GITHUB_TOKEN, GIST_ID, ADMIN_ID")
    bot = Bot(token=BOT_TOKEN)
    await start_api_server()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())