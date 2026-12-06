"""
Telegram-бот для редактирования тегов аудио (название, исполнитель, обложка),
создания кружков/голосовых из видео и аудио, и постинга на канал пользователя.

Установка:
    pip install -r requirements.txt

Запуск:
    export BOT_TOKEN="твой_токен_от_BotFather"
    python bot.py

Токен получить у @BotFather в Telegram командой /newbot.
"""

import os
import asyncio
import logging
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    BotCommand,
    BotCommandScopeChat,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
    PicklePersistence,
)

from mutagen.id3 import ID3, TIT2, TPE1, APIC, ID3NoHeaderError
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image
import httpx
import imageio_ffmpeg
import asyncpg
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
AUDD_API_TOKEN = os.environ.get("AUDD_API_TOKEN", "")  # ключ с audd.io, для распознавания треков
ADMIN_ID = os.environ.get("ADMIN_ID", "")  # твой Telegram user id — для /broadcast
DATABASE_URL = os.environ.get("DATABASE_URL", "")  # строка подключения к Postgres (Neon и т.п.)
WORK_DIR = Path("bot_files")
WORK_DIR.mkdir(exist_ok=True)
PERSISTENCE_FILE = "bot_persistence.pkl"
VIDEO_NOTE_MAX_SECONDS = 60  # ограничение самого Telegram для кружков

# Состояния, которые бот ждёт от пользователя дальше
STATE_NONE = "none"
STATE_TITLE = "title"
STATE_ARTIST = "artist"
STATE_COVER = "cover"
STATE_SET_CHANNEL = "set_channel"
STATE_BROADCAST = "broadcast_wait"
STATE_TEMPLATE_NAME = "template_name"

db_pool = None  # пул соединений с базой, создаётся при старте, если задан DATABASE_URL


# ──────────────────────────── База данных ────────────────────────────

def clean_database_url(url: str) -> str:
    """Убирает из строки подключения параметры, которые asyncpg не понимает
    (например channel_binding из строки Neon) — иначе сервер их отвергает."""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit(parts._replace(query=urlencode(query)))


async def init_db():
    """Создаёт пул соединений и таблицы, если указана DATABASE_URL.
    Без неё бот работает как раньше, просто без надёжной памяти между перезапусками."""
    global db_pool
    if not DATABASE_URL:
        logger.info("DATABASE_URL не задан — привязки каналов и шаблоны не переживут перезапуск.")
        return
    db_pool = await asyncpg.create_pool(
        clean_database_url(DATABASE_URL),
        min_size=1,
        max_size=3,
        timeout=60,  # Neon может просыпаться несколько секунд
        statement_cache_size=0,  # совместимо с пулером Neon (pgbouncer)
    )
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                channel_title TEXT
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS templates (
                user_id BIGINT,
                name TEXT,
                title TEXT,
                artist TEXT,
                cover BYTEA,
                PRIMARY KEY (user_id, name)
            )
            """
        )
    logger.info("Подключение к базе данных установлено.")


async def db_remember_user(user_id: int):
    if not db_pool:
        return
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING",
            user_id,
        )


async def db_set_channel(user_id: int, channel_id: int, channel_title: str):
    if not db_pool:
        return
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, channel_id, channel_title)
            VALUES ($1, $2, $3)
            ON CONFLICT (user_id) DO UPDATE SET channel_id = $2, channel_title = $3
            """,
            user_id, channel_id, channel_title,
        )


async def db_get_channel(user_id: int):
    if not db_pool:
        return None
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT channel_id, channel_title FROM users WHERE user_id = $1", user_id
        )
    if row and row["channel_id"]:
        return row["channel_id"], row["channel_title"]
    return None


async def db_get_all_users():
    if not db_pool:
        return []
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users")
    return [r["user_id"] for r in rows]


async def db_save_template(user_id: int, name: str, title, artist, cover_bytes):
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO templates (user_id, name, title, artist, cover)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (user_id, name)
            DO UPDATE SET title = $3, artist = $4, cover = $5
            """,
            user_id, name, title, artist, cover_bytes,
        )


async def db_list_templates(user_id: int):
    if not db_pool:
        return []
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT name FROM templates WHERE user_id = $1 ORDER BY name", user_id
        )
    return [r["name"] for r in rows]


async def db_get_template(user_id: int, name: str):
    if not db_pool:
        return None
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT title, artist, cover FROM templates WHERE user_id = $1 AND name = $2",
            user_id, name,
        )
    if not row:
        return None
    return row["title"], row["artist"], row["cover"]


async def get_user_channel(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    """Канал пользователя: сперва из кэша в памяти (user_data), иначе из базы."""
    if "channel_id" in context.user_data:
        return context.user_data.get("channel_id"), context.user_data.get("channel_title")
    result = await db_get_channel(user_id)
    if result:
        context.user_data["channel_id"], context.user_data["channel_title"] = result
    return result or (None, None)


async def remember_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запоминает user_id — в памяти (на время работы процесса) и в базе
    (переживает перезапуск/сон), чтобы потом можно было сделать рассылку
    всем, кто хоть раз писал боту."""
    if not update.effective_user:
        return
    known = context.bot_data.setdefault("known_users", set())
    known.add(update.effective_user.id)
    try:
        await db_remember_user(update.effective_user.id)
    except Exception:
        logger.exception("Не удалось записать пользователя в базу")


# ──────────────────────────── Клавиатуры ────────────────────────────

def main_menu_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton("✏️ Название", callback_data="set_title"),
            InlineKeyboardButton("🎤 Исполнитель", callback_data="set_artist"),
        ],
        [InlineKeyboardButton("🖼 Обложка", callback_data="set_cover")],
    ]
    if AUDD_API_TOKEN:
        buttons.append(
            [InlineKeyboardButton("🔍 Определить трек по звуку", callback_data="recognize")]
        )
    buttons.append([InlineKeyboardButton("🎙 Сделать голосовым", callback_data="make_voice")])
    if db_pool:
        buttons.append(
            [InlineKeyboardButton("📄 Шаблоны", callback_data="show_templates")]
        )
        buttons.append(
            [InlineKeyboardButton("💾 Сохранить как шаблон", callback_data="save_template")]
        )
    buttons.append([InlineKeyboardButton("✅ Готово, отправить файл", callback_data="finish")])
    return InlineKeyboardMarkup(buttons)


def templates_keyboard(names: list, with_back: bool = False) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(f"📄 {name}", callback_data=f"use_template:{name}")]
        for name in names
    ]
    if with_back:
        buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="back_menu")])
    return InlineKeyboardMarkup(buttons)


# ──────────────────────────── Распознавание трека ────────────────────────────

async def recognize_track(file_path: str) -> dict | None:
    """Отправляет аудио в AudD.io и возвращает {'title':..., 'artist':...} или None."""
    if not AUDD_API_TOKEN:
        return None
    async with httpx.AsyncClient(timeout=30) as client:
        with open(file_path, "rb") as f:
            response = await client.post(
                "https://api.audd.io/",
                data={"api_token": AUDD_API_TOKEN, "return": ""},
                files={"file": f},
            )
    data = response.json()
    result = data.get("result")
    if not result:
        return None
    return {"title": result.get("title"), "artist": result.get("artist")}


# ──────────────────────────── Команды ────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await remember_user(update, context)
    await update.message.reply_text(
        "Привет! Пришли мне аудиофайл (mp3, flac или m4a) — помогу поменять "
        "название, исполнителя и обложку.\n\n"
        "Или пришли видео/кружок — сделаю из видео кружок, либо вытащу звук "
        "из видео или кружка отдельным файлом."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await remember_user(update, context)
    await update.message.reply_text(
        "Как пользоваться:\n"
        "1. Пришли аудиофайл (mp3, flac или m4a)\n"
        "2. Кнопками выбери, что поменять: название, исполнителя, обложку\n"
        "3. Пришли новое значение (текст или фото)\n"
        "4. Нажми «Готово» — получишь файл с новыми тегами\n"
        "Кнопка «Сделать голосовым» превратит аудио в голосовое сообщение.\n\n"
        "Пришли видео — предложу сделать кружок или вытащить из него звук "
        "(кружок — максимум 60 секунд, автоматически обрежется до квадрата).\n"
        "Пришли готовый кружок — сразу вытащу из него звук отдельным файлом.\n\n"
        "Шаблоны — сохрани часто используемые название/исполнителя/обложку "
        "кнопкой «Сохранить как шаблон», а потом применяй командой /templates.\n\n"
        "Чтобы можно было постить сразу на свой канал:\n"
        "/setchannel — привязать канал\n"
        "/mychannel — посмотреть, какой канал сейчас привязан\n\n"
        "/cancel — отменить текущую операцию"
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    had_file = "file_path" in context.user_data
    for key in (
        "file_path", "ext", "new_title", "new_artist", "cover_path",
        "state", "last_file_id", "last_title", "last_artist",
        "original_title", "original_artist", "video_path",
    ):
        context.user_data.pop(key, None)
    if had_file:
        await update.message.reply_text("Отменено. Можешь прислать новый файл.")
    else:
        await update.message.reply_text("Отменять нечего, но состояние на всякий случай сброшено.")


async def cmd_setchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["state"] = STATE_SET_CHANNEL
    await update.message.reply_text(
        "1. Добавь этого бота администратором в свой канал (с правом публикации постов)\n"
        "2. Перешли мне сюда любое сообщение из этого канала — я запомню его"
    )


async def cmd_mychannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, channel_title = await get_user_channel(update.effective_user.id, context)
    if channel_title:
        await update.message.reply_text(f"Привязан канал: {channel_title}")
    else:
        await update.message.reply_text(
            "Канал ещё не привязан. Используй /setchannel, чтобы привязать."
        )


async def cmd_templates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not db_pool:
        await update.message.reply_text(
            "Шаблоны работают только при подключённой базе данных (DATABASE_URL)."
        )
        return
    names = await db_list_templates(update.effective_user.id)
    if not names:
        await update.message.reply_text(
            "У тебя пока нет сохранённых шаблонов. Сохрани один кнопкой "
            "«💾 Сохранить как шаблон» во время редактирования файла."
        )
        return
    await update.message.reply_text(
        "Твои шаблоны — выбери, какой применить к текущему файлу:",
        reply_markup=templates_keyboard(names),
    )


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_ID or str(update.effective_user.id) != str(ADMIN_ID):
        return  # не админ — тихо игнорируем, чтобы не палить наличие команды

    text = update.message.text.partition(" ")[2].strip()
    if text:
        await run_broadcast(update, context, text)
        return

    context.user_data["state"] = STATE_BROADCAST
    await update.message.reply_text(
        "Напиши сообщение, которое разослать всем пользователям (или /cancel, чтобы отменить)."
    )


async def run_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    known_users = set(context.bot_data.get("known_users", set()))
    try:
        known_users |= set(await db_get_all_users())
    except Exception:
        logger.exception("Не удалось получить список пользователей из базы")
    if not known_users:
        await update.message.reply_text("Пока нет ни одного известного пользователя.")
        return

    sent, failed = 0, 0
    status = await update.message.reply_text(f"Рассылаю {len(known_users)} пользователям...")
    for user_id in list(known_users):
        try:
            await context.bot.send_message(chat_id=user_id, text=text)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)

    await status.edit_text(f"Готово: доставлено {sent}, не доставлено {failed}.")


async def handle_forwarded_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("state") != STATE_SET_CHANNEL:
        return

    origin = update.message.forward_origin
    if origin is None or origin.type != "channel":
        await update.message.reply_text(
            "Это не похоже на пересланное сообщение из канала. Попробуй ещё раз."
        )
        return

    chat = origin.chat

    try:
        member = await context.bot.get_chat_member(chat.id, context.bot.id)
        if member.status not in ("administrator", "creator"):
            raise ValueError("not admin")
    except Exception:
        await update.message.reply_text(
            "Не вижу бота среди администраторов этого канала. "
            "Добавь его туда с правом публикации и попробуй снова."
        )
        return

    context.user_data["channel_id"] = chat.id
    context.user_data["channel_title"] = chat.title
    context.user_data["state"] = STATE_NONE
    try:
        await db_set_channel(update.effective_user.id, chat.id, chat.title)
    except Exception:
        logger.exception("Не удалось сохранить канал в базу")
    await update.message.reply_text(f"Готово! Канал «{chat.title}» привязан ✅")


# ──────────────────────────── Приём аудио ────────────────────────────

async def handle_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await remember_user(update, context)
    audio = update.message.audio or update.message.document
    if audio is None:
        await update.message.reply_text("Не вижу аудиофайл, попробуй ещё раз.")
        return

    file_name = audio.file_name or f"{audio.file_unique_id}.mp3"
    ext = Path(file_name).suffix.lower()
    if ext not in (".mp3", ".flac", ".m4a", ".mp4"):
        await update.message.reply_text(
            "Пока поддерживаю только mp3, flac и m4a. Пришли файл в одном из этих форматов."
        )
        return

    user_dir = WORK_DIR / str(update.effective_user.id)
    user_dir.mkdir(exist_ok=True)
    local_path = user_dir / f"current{ext}"

    tg_file = await context.bot.get_file(audio.file_id)
    await tg_file.download_to_drive(custom_path=str(local_path))

    orig_title = None
    orig_artist = None
    if update.message.audio:
        orig_title = update.message.audio.title
        orig_artist = update.message.audio.performer

    context.user_data["file_path"] = str(local_path)
    context.user_data["ext"] = ext
    context.user_data["state"] = STATE_NONE
    context.user_data["new_title"] = None
    context.user_data["new_artist"] = None
    context.user_data["cover_path"] = None
    context.user_data["original_title"] = orig_title
    context.user_data["original_artist"] = orig_artist

    await update.message.reply_text(
        "Файл получен! Что меняем?", reply_markup=main_menu_keyboard()
    )


# ──────────────────────────── Кнопки ────────────────────────────

async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    no_file_ok = query.data in (
        "send_channel", "video_to_circle", "video_extract_audio",
    ) or query.data.startswith("use_template:")
    if "file_path" not in context.user_data and not no_file_ok:
        await query.edit_message_text("Сначала пришли аудиофайл командой /start.")
        return

    if query.data == "set_title":
        context.user_data["state"] = STATE_TITLE
        await query.edit_message_text("Пришли новое название трека текстом.")
    elif query.data == "set_artist":
        context.user_data["state"] = STATE_ARTIST
        await query.edit_message_text("Пришли имя исполнителя текстом.")
    elif query.data == "set_cover":
        context.user_data["state"] = STATE_COVER
        await query.edit_message_text("Пришли фото для обложки.")
    elif query.data == "finish":
        await apply_tags_and_send(update, context, query)
    elif query.data == "send_channel":
        await send_to_channel(update, context, query)
    elif query.data == "recognize":
        await handle_recognize(update, context, query)
    elif query.data == "make_voice":
        await handle_make_voice(update, context, query)
    elif query.data == "show_templates":
        await handle_show_templates(update, context, query)
    elif query.data == "back_menu":
        await query.edit_message_text("Что меняем?", reply_markup=main_menu_keyboard())
    elif query.data == "save_template":
        await handle_save_template_start(update, context, query)
    elif query.data.startswith("use_template:"):
        await handle_use_template(update, context, query)
    elif query.data in ("video_to_circle", "video_extract_audio"):
        await handle_video_choice(update, context, query)


async def handle_recognize(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    file_path = context.user_data.get("file_path")
    if not file_path or not os.path.exists(file_path):
        await query.edit_message_text("Файл не найден, пришли аудио заново.")
        return

    await query.edit_message_text("Слушаю трек, определяю...")
    try:
        result = await recognize_track(file_path)
    except Exception as e:
        logger.exception("Ошибка распознавания трека")
        await query.edit_message_text(
            f"Не получилось распознать трек: {e}", reply_markup=main_menu_keyboard()
        )
        return

    if not result:
        await query.edit_message_text(
            "Не удалось распознать этот трек. Можешь ввести название и исполнителя вручную.",
            reply_markup=main_menu_keyboard(),
        )
        return

    if result.get("title"):
        context.user_data["new_title"] = result["title"]
    if result.get("artist"):
        context.user_data["new_artist"] = result["artist"]

    await query.edit_message_text(
        f"Похоже, это:\n«{result.get('title')}» — {result.get('artist')}\n\n"
        "Уже подставил в название и исполнителя. Можешь поправить или нажать «Готово».",
        reply_markup=main_menu_keyboard(),
    )


# ──────────────────────────── Шаблоны ────────────────────────────

async def handle_show_templates(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    if not db_pool:
        await query.edit_message_text(
            "Шаблоны работают только при подключённой базе данных (DATABASE_URL).",
            reply_markup=main_menu_keyboard(),
        )
        return
    names = await db_list_templates(update.effective_user.id)
    if not names:
        await query.edit_message_text(
            "У тебя пока нет сохранённых шаблонов. Заполни название, исполнителя "
            "или обложку и нажми «💾 Сохранить как шаблон».",
            reply_markup=main_menu_keyboard(),
        )
        return
    await query.edit_message_text(
        "Выбери шаблон, который применить к этому файлу:",
        reply_markup=templates_keyboard(names, with_back=True),
    )


async def handle_save_template_start(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    if not db_pool:
        await query.edit_message_text(
            "Шаблоны работают только при подключённой базе данных (DATABASE_URL).",
            reply_markup=main_menu_keyboard(),
        )
        return
    context.user_data["state"] = STATE_TEMPLATE_NAME
    await query.edit_message_text(
        "Как назвать этот шаблон? (например: «Мой канал» или «Нашиды с подписью»)"
    )


async def save_template_finish(update: Update, context: ContextTypes.DEFAULT_TYPE, name: str):
    user_id = update.effective_user.id
    title = context.user_data.get("new_title")
    artist = context.user_data.get("new_artist")
    cover_path = context.user_data.get("cover_path")

    if not title and not artist and not cover_path:
        await update.message.reply_text(
            "Пока нечего сохранять — сначала укажи название, исполнителя или обложку.",
            reply_markup=main_menu_keyboard(),
        )
        return

    cover_bytes = None
    if cover_path and os.path.exists(cover_path):
        with open(cover_path, "rb") as f:
            cover_bytes = f.read()

    try:
        await db_save_template(user_id, name, title, artist, cover_bytes)
    except Exception as e:
        logger.exception("Не удалось сохранить шаблон")
        await update.message.reply_text(
            f"Не получилось сохранить шаблон: {e}", reply_markup=main_menu_keyboard()
        )
        return

    context.user_data["state"] = STATE_NONE
    await update.message.reply_text(
        f"Шаблон «{name}» сохранён ✅ Применить его позже можно командой /templates.",
        reply_markup=main_menu_keyboard(),
    )


async def handle_use_template(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    name = query.data.partition(":")[2]
    file_path = context.user_data.get("file_path")
    if not file_path or not os.path.exists(file_path):
        await query.edit_message_text(
            "Сначала пришли аудиофайл, к которому применить шаблон."
        )
        return

    template = await db_get_template(update.effective_user.id, name)
    if not template:
        await query.edit_message_text("Шаблон не найден — возможно, он был удалён.")
        return

    title, artist, cover_bytes = template
    if title:
        context.user_data["new_title"] = title
    if artist:
        context.user_data["new_artist"] = artist
    if cover_bytes:
        user_dir = WORK_DIR / str(update.effective_user.id)
        user_dir.mkdir(exist_ok=True)
        cover_path = user_dir / "cover.jpg"
        with open(cover_path, "wb") as f:
            f.write(cover_bytes)
        context.user_data["cover_path"] = str(cover_path)

    await query.edit_message_text(
        f"Применил шаблон «{name}». Можешь поправить что-то ещё или нажать «Готово».",
        reply_markup=main_menu_keyboard(),
    )


# ──────────────────────────── Видео / кружки ────────────────────────────

async def convert_to_voice(input_path: str) -> str:
    """Конвертирует аудио в формат Telegram-голосового (OGG/Opus, моно)."""
    output_path = str(Path(input_path).with_name("voice.ogg"))
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y", "-i", input_path,
        "-ac", "1",
        "-c:a", "libopus", "-b:a", "64k",
        output_path,
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(stderr.decode(errors="ignore")[-500:])
    return output_path


async def handle_make_voice(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    file_path = context.user_data.get("file_path")
    if not file_path or not os.path.exists(file_path):
        await query.edit_message_text("Файл не найден, пришли аудио заново.")
        return

    await query.edit_message_text("Делаю голосовое, подожди немного...")
    try:
        output_path = await convert_to_voice(file_path)
    except Exception as e:
        logger.exception("Ошибка конвертации в голосовое")
        await query.edit_message_text(
            f"Не получилось сделать голосовое: {e}", reply_markup=main_menu_keyboard()
        )
        return

    await query.edit_message_text("Готово! Отправляю голосовое...")
    with open(output_path, "rb") as f:
        await context.bot.send_voice(chat_id=update.effective_chat.id, voice=f)


async def convert_to_video_note(input_path: str) -> str:
    output_path = str(Path(input_path).with_name("video_note.mp4"))
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y", "-i", input_path,
        "-t", str(VIDEO_NOTE_MAX_SECONDS),
        "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=480:480",
        "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        output_path,
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(stderr.decode(errors="ignore")[-500:])
    return output_path


async def extract_audio(input_path: str) -> str:
    output_path = str(Path(input_path).with_name("extracted_audio.mp3"))
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y", "-i", input_path,
        "-vn",
        "-c:a", "libmp3lame", "-q:a", "2",
        output_path,
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(stderr.decode(errors="ignore")[-500:])
    return output_path


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await remember_user(update, context)
    video = update.message.video or update.message.document
    if video is None:
        return

    user_dir = WORK_DIR / str(update.effective_user.id)
    user_dir.mkdir(exist_ok=True)
    input_path = user_dir / "input_video.mp4"

    tg_file = await context.bot.get_file(video.file_id)
    await tg_file.download_to_drive(custom_path=str(input_path))
    context.user_data["video_path"] = str(input_path)

    await update.message.reply_text(
        "Видео получено! Что сделать?",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔵 Сделать кружок", callback_data="video_to_circle")],
                [InlineKeyboardButton("🎵 Извлечь аудио", callback_data="video_extract_audio")],
            ]
        ),
    )


async def handle_video_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await remember_user(update, context)
    video_note = update.message.video_note
    if video_note is None:
        return

    status = await update.message.reply_text("Извлекаю звук из кружка...")

    user_dir = WORK_DIR / str(update.effective_user.id)
    user_dir.mkdir(exist_ok=True)
    input_path = user_dir / "input_circle.mp4"

    tg_file = await context.bot.get_file(video_note.file_id)
    await tg_file.download_to_drive(custom_path=str(input_path))

    try:
        output_path = await extract_audio(str(input_path))
    except Exception as e:
        logger.exception("Ошибка извлечения звука из кружка")
        await status.edit_text(f"Не получилось извлечь звук: {e}")
        return

    await status.edit_text("Готово! Отправляю аудио...")
    with open(output_path, "rb") as f:
        await context.bot.send_audio(chat_id=update.effective_chat.id, audio=f, filename="audio.mp3")


async def handle_video_choice(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    input_path = context.user_data.get("video_path")
    if not input_path or not os.path.exists(input_path):
        await query.edit_message_text("Видео не найдено, пришли заново.")
        return

    if query.data == "video_to_circle":
        await query.edit_message_text("Делаю кружок, подожди немного...")
        try:
            output_path = await convert_to_video_note(input_path)
        except Exception as e:
            logger.exception("Ошибка конвертации видео в кружок")
            await query.edit_message_text(
                "Не получилось сделать кружок. Проверь, что видео не слишком "
                f"тяжёлое и в обычном формате.\n\nОшибка: {e}"
            )
            return
        await query.edit_message_text("Готово! Отправляю кружок...")
        with open(output_path, "rb") as f:
            await context.bot.send_video_note(chat_id=update.effective_chat.id, video_note=f)

    elif query.data == "video_extract_audio":
        await query.edit_message_text("Извлекаю звук из видео...")
        try:
            output_path = await extract_audio(input_path)
        except Exception as e:
            logger.exception("Ошибка извлечения звука из видео")
            await query.edit_message_text(f"Не получилось извлечь звук: {e}")
            return
        await query.edit_message_text("Готово! Отправляю аудио...")
        with open(output_path, "rb") as f:
            await context.bot.send_audio(
                chat_id=update.effective_chat.id, audio=f, filename="audio.mp3"
            )

    context.user_data.pop("video_path", None)


# ──────────────────────────── Текст / фото ────────────────────────────

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("state", STATE_NONE)

    if state == STATE_BROADCAST:
        context.user_data["state"] = STATE_NONE
        await run_broadcast(update, context, update.message.text)
        return

    if state == STATE_TEMPLATE_NAME:
        context.user_data["state"] = STATE_NONE
        await save_template_finish(update, context, update.message.text.strip())
        return

    if state == STATE_TITLE:
        context.user_data["new_title"] = update.message.text
        context.user_data["state"] = STATE_NONE
        await update.message.reply_text(
            f"Название сохранено: «{update.message.text}»", reply_markup=main_menu_keyboard()
        )
    elif state == STATE_ARTIST:
        context.user_data["new_artist"] = update.message.text
        context.user_data["state"] = STATE_NONE
        await update.message.reply_text(
            f"Исполнитель сохранён: «{update.message.text}»", reply_markup=main_menu_keyboard()
        )
    else:
        await update.message.reply_text(
            "Сначала пришли аудиофайл или выбери, что менять, кнопками ниже.",
            reply_markup=main_menu_keyboard() if "file_path" in context.user_data else None,
        )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("state", STATE_NONE)
    if state != STATE_COVER:
        await update.message.reply_text(
            "Если хочешь поменять обложку, сначала нажми кнопку «Обложка»."
        )
        return

    photo = update.message.photo[-1]
    tg_file = await context.bot.get_file(photo.file_id)

    user_dir = WORK_DIR / str(update.effective_user.id)
    cover_path = user_dir / "cover.jpg"
    await tg_file.download_to_drive(custom_path=str(cover_path))

    context.user_data["cover_path"] = str(cover_path)
    context.user_data["state"] = STATE_NONE
    await update.message.reply_text("Обложка сохранена.", reply_markup=main_menu_keyboard())


# ──────────────────────────── Теги аудио ────────────────────────────

def apply_mp3_tags(path: str, title, artist, cover_path):
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    if title:
        tags.delall("TIT2")
        tags.add(TIT2(encoding=3, text=title))
    if artist:
        tags.delall("TPE1")
        tags.add(TPE1(encoding=3, text=artist))
    if cover_path:
        tags.delall("APIC")
        with open(cover_path, "rb") as img:
            tags.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=img.read(),
                )
            )
    tags.save(path)


def apply_flac_tags(path: str, title, artist, cover_path):
    audio = FLAC(path)
    if title:
        audio["title"] = title
    if artist:
        audio["artist"] = artist
    if cover_path:
        audio.clear_pictures()
        pic = Picture()
        pic.type = 3
        pic.mime = "image/jpeg"
        with open(cover_path, "rb") as img:
            pic.data = img.read()
        audio.add_picture(pic)
    audio.save()


def apply_mp4_tags(path: str, title, artist, cover_path):
    audio = MP4(path)
    if title:
        audio["\xa9nam"] = [title]
    if artist:
        audio["\xa9ART"] = [artist]
    if cover_path:
        with open(cover_path, "rb") as img:
            audio["covr"] = [MP4Cover(img.read(), imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def make_thumbnail(cover_path: str) -> str:
    thumb_path = str(Path(cover_path).with_name("thumb.jpg"))
    with Image.open(cover_path) as img:
        img = img.convert("RGB")
        img.thumbnail((320, 320))
        img.save(thumb_path, "JPEG", quality=85)
    return thumb_path


async def send_to_channel(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    file_id = context.user_data.get("last_file_id")
    channel_id, _ = await get_user_channel(update.effective_user.id, context)

    if not file_id:
        await query.edit_message_text("Файл не найден, пришли аудио заново.")
        return
    if not channel_id:
        await query.edit_message_text(
            "У тебя ещё не привязан канал. Используй /setchannel, чтобы привязать его."
        )
        return

    try:
        await context.bot.send_audio(
            chat_id=channel_id,
            audio=file_id,
            title=context.user_data.get("last_title") or None,
            performer=context.user_data.get("last_artist") or None,
        )
        await query.edit_message_text("✅ Отправлено на твой канал!")
    except Exception as e:
        logger.exception("Ошибка при отправке в канал")
        await query.edit_message_text(
            f"Не получилось отправить в канал: {e}\n"
            "Проверь, что бот всё ещё администратор канала."
        )


async def apply_tags_and_send(update: Update, context: ContextTypes.DEFAULT_TYPE, query):
    file_path = context.user_data.get("file_path")
    ext = context.user_data.get("ext")
    cover_path = context.user_data.get("cover_path")

    title = context.user_data.get("new_title") or context.user_data.get("original_title")
    artist = context.user_data.get("new_artist") or context.user_data.get("original_artist")

    if not file_path or not os.path.exists(file_path):
        await query.edit_message_text("Файл не найден, пришли аудио заново.")
        return

    try:
        if ext == ".mp3":
            apply_mp3_tags(file_path, title, artist, cover_path)
        elif ext == ".flac":
            apply_flac_tags(file_path, title, artist, cover_path)
        elif ext in (".m4a", ".mp4"):
            apply_mp4_tags(file_path, title, artist, cover_path)
    except Exception as e:
        logger.exception("Ошибка при записи тегов")
        await query.edit_message_text(f"Не получилось изменить теги: {e}")
        return

    await query.edit_message_text("Готово! Отправляю файл...")

    thumb_path = None
    if cover_path and os.path.exists(cover_path):
        try:
            thumb_path = make_thumbnail(cover_path)
        except Exception:
            logger.exception("Не удалось сделать миниатюру обложки")

    with open(file_path, "rb") as f:
        thumb_file = open(thumb_path, "rb") if thumb_path else None
        try:
            sent_message = await context.bot.send_audio(
                chat_id=update.effective_chat.id,
                audio=f,
                title=title or None,
                performer=artist or None,
                filename=Path(file_path).name,
                thumbnail=thumb_file,
            )
        finally:
            if thumb_file:
                thumb_file.close()

    channel_id, _ = await get_user_channel(update.effective_user.id, context)
    if channel_id:
        context.user_data["last_file_id"] = sent_message.audio.file_id
        context.user_data["last_title"] = title
        context.user_data["last_artist"] = artist
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Запостить этот файл на твой канал?",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📢 Отправить на канал", callback_data="send_channel")]]
            ),
        )

    for key in (
        "file_path", "ext", "new_title", "new_artist", "cover_path", "state",
        "original_title", "original_artist",
    ):
        context.user_data.pop(key, None)


# ──────────────────────────── Запуск ────────────────────────────

async def setup_commands(application: Application):
    default_commands = [
        BotCommand("start", "Начать / отправить новый файл"),
        BotCommand("help", "Как пользоваться ботом"),
        BotCommand("cancel", "Отменить текущую операцию"),
        BotCommand("setchannel", "Привязать свой канал"),
        BotCommand("mychannel", "Какой канал привязан сейчас"),
        BotCommand("templates", "Применить сохранённый шаблон"),
    ]
    await application.bot.set_my_commands(default_commands)

    if ADMIN_ID:
        try:
            admin_chat_id = int(ADMIN_ID)
            await application.bot.set_my_commands(
                default_commands + [BotCommand("broadcast", "Разослать сообщение всем")],
                scope=BotCommandScopeChat(chat_id=admin_chat_id),
            )
        except Exception:
            logger.exception("Не удалось задать персональное меню команд для ADMIN_ID")


async def post_init(application: Application):
    """Подключает базу, обновляет меню команд и регистрирует вебхук.
    Если база недоступна, бот всё равно запускается — просто без неё."""
    try:
        await init_db()
    except Exception:
        logger.exception("Не удалось подключиться к базе данных — работаю без неё")

    try:
        await setup_commands(application)
    except Exception:
        logger.exception("Не удалось обновить меню команд")

    webhook_url = os.environ.get("WEBHOOK_URL", "").rstrip("/")
    if webhook_url:
        await application.bot.set_webhook(
            url=f"{webhook_url}/{BOT_TOKEN}",
            secret_token=os.environ.get("WEBHOOK_SECRET") or None,
        )


async def run_with_webhook(application: Application, port: int):
    """Свой маленький веб-сервер поверх вебхука: кроме приёма обновлений
    от Telegram, отвечает 'OK' на обычный запрос к корню сайта — это
    нужно, чтобы внешний пинг-сервис (UptimeRobot и т.п.) не получал 404
    и не давал Render усыплять бесплатный сервис."""
    secret = os.environ.get("WEBHOOK_SECRET") or None

    async def telegram_webhook(request: Request) -> Response:
        if secret and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
            return Response(status_code=401)
        data = await request.json()
        update = Update.de_json(data=data, bot=application.bot)
        await application.update_queue.put(update)
        return Response()

    async def health(_: Request) -> PlainTextResponse:
        return PlainTextResponse("OK")

    starlette_app = Starlette(
        routes=[
            Route(f"/{BOT_TOKEN}", telegram_webhook, methods=["POST"]),
            Route("/", health, methods=["GET"]),
            Route("/healthcheck", health, methods=["GET"]),
        ]
    )

    async with application:
        # post_init сам не вызывается, когда приложение запущено не через
        # run_polling/run_webhook, поэтому вызываем его вручную
        await post_init(application)
        await application.start()
        server = uvicorn.Server(
            uvicorn.Config(app=starlette_app, host="0.0.0.0", port=port, log_level="warning")
        )
        logger.info("Бот запущен через webhook (с health-check для пинг-сервиса)")
        await server.serve()
        await application.stop()


def main():
    if not BOT_TOKEN:
        raise SystemExit(
            "Не найден BOT_TOKEN. Установи переменную окружения BOT_TOKEN "
            "с токеном от @BotFather перед запуском."
        )

    persistence = PicklePersistence(filepath=PERSISTENCE_FILE)
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .persistence(persistence)
        .post_init(post_init)  # используется только в режиме polling
        .build()
    )

    # Бот реагирует только в личных сообщениях — чтобы не отвечать на
    # комментарии в привязанной к каналу группе обсуждений и подобное
    private = filters.ChatType.PRIVATE

    app.add_handler(CommandHandler("start", start, filters=private))
    app.add_handler(CommandHandler("help", help_command, filters=private))
    app.add_handler(CommandHandler("cancel", cmd_cancel, filters=private))
    app.add_handler(CommandHandler("setchannel", cmd_setchannel, filters=private))
    app.add_handler(CommandHandler("mychannel", cmd_mychannel, filters=private))
    app.add_handler(CommandHandler("templates", cmd_templates, filters=private))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast, filters=private))
    app.add_handler(MessageHandler(private & (filters.AUDIO | filters.Document.AUDIO), handle_audio))
    app.add_handler(MessageHandler(private & (filters.VIDEO | filters.Document.VIDEO), handle_video))
    app.add_handler(MessageHandler(private & filters.VIDEO_NOTE, handle_video_note))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler(private & filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(private & filters.FORWARDED, handle_forwarded_channel))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, handle_text))

    webhook_url = os.environ.get("WEBHOOK_URL", "").rstrip("/")
    if webhook_url:
        port = int(os.environ.get("PORT", 8080))
        asyncio.run(run_with_webhook(app, port))
    else:
        logger.info("Бот запущен через polling (WEBHOOK_URL не задан)...")
        app.run_polling()


if __name__ == "__main__":
    main()
