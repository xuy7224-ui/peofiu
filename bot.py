import logging
import sqlite3
import html
from datetime import datetime

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from telegram.error import TelegramError

# ================== НАСТРОЙКИ ==================

BOT_TOKEN = "8368695770:AAGrToIf4nlWfH7U_lP3-yOcl7wmTWdwZaI"

# Числовой ID канала
CHANNEL_ID = -1003009758716
CHANNEL_INVITE_LINK = "https://t.me/+g1mm-WpU9owwMWJk"

DB_PATH = "anon_bot.db"

# ID админа
ADMIN_IDS = {7877092881}

# ===============================================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Глобальное соединение с SQLite
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row

# Память в процессе:
pending_questions: dict[int, int] = {}          # {sender_id: target_user_id} – пишет вопрос
pending_answers: dict[int, int] = {}            # {replier_id: question_id} – пишет ответ
pending_broadcast_admins: dict[int, bool] = {}  # {admin_id: True} – ждём текст рассылки


# ============ ИНИЦИАЛИЗАЦИЯ БД ============

def init_db():
    cur = conn.cursor()
    # Пользователи
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            deep_link_code TEXT UNIQUE,
            tos_accepted INTEGER DEFAULT 0,
            created_at TEXT
        );
        """
    )
    # Вопросы
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER,
            target_id INTEGER,
            question_text TEXT,
            answer_text TEXT,
            is_answered INTEGER DEFAULT 0,
            created_at TEXT,
            answered_at TEXT
        );
        """
    )
    # Все ответы
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS answers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER,
            replier_id INTEGER,
            answer_text TEXT,
            created_at TEXT
        );
        """
    )
    conn.commit()


# ============ ХЕЛПЕРЫ ПО БД ============

def base36encode(number: int) -> str:
    if number < 0:
        raise ValueError("number must be non-negative")
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    if number == 0:
        return "0"
    result = []
    while number:
        number, i = divmod(number, 36)
        result.append(alphabet[i])
    return "".join(reversed(result))


def get_user(user_id: int):
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    return cur.fetchone()


def create_or_update_user(tg_user) -> sqlite3.Row:
    cur = conn.cursor()
    row = get_user(tg_user.id)
    if row is None:
        deep_link_code = base36encode(tg_user.id)
        cur.execute(
            """
            INSERT INTO users (user_id, username, first_name, last_name, deep_link_code, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                tg_user.id,
                tg_user.username,
                tg_user.first_name,
                tg_user.last_name,
                deep_link_code,
                datetime.utcnow().isoformat(),
            ),
        )
        conn.commit()
        row = get_user(tg_user.id)
    else:
        cur.execute(
            """
            UPDATE users
            SET username = ?, first_name = ?, last_name = ?
            WHERE user_id = ?
            """,
            (tg_user.username, tg_user.first_name, tg_user.last_name, tg_user.id),
        )
        conn.commit()
        row = get_user(tg_user.id)
    return row


def set_tos_accepted(user_id: int):
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET tos_accepted = 1 WHERE user_id = ?",
        (user_id,),
    )
    conn.commit()


def get_user_by_code(code: str):
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM users WHERE deep_link_code = ?",
        (code,),
    )
    return cur.fetchone()


def save_question(sender_id: int, target_id: int, text: str) -> int:
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO questions (sender_id, target_id, question_text, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (sender_id, target_id, text, datetime.utcnow().isoformat()),
    )
    conn.commit()
    return cur.lastrowid


def save_answer(question_id: int, replier_id: int, answer_text: str):
    """Сохраняем ОТДЕЛЬНУЮ запись ответа и обновляем краткую инфу в questions."""
    now = datetime.utcnow().isoformat()
    cur = conn.cursor()
    # отдельная таблица answers
    cur.execute(
        """
        INSERT INTO answers (question_id, replier_id, answer_text, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (question_id, replier_id, answer_text, now),
    )
    # в таблице questions храним последний ответ и флаг
    cur.execute(
        """
        UPDATE questions
        SET answer_text = ?, is_answered = 1, answered_at = ?
        WHERE id = ?
        """,
        (answer_text, now, question_id),
    )
    conn.commit()


def get_question(question_id: int):
    cur = conn.cursor()
    cur.execute("SELECT * FROM questions WHERE id = ?", (question_id,))
    return cur.fetchone()


def get_recent_questions_for_user(user_id: int, limit: int = 10):
    """История входящих вопросов к пользователю для /profile."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, question_text, answer_text, is_answered, created_at, answered_at
        FROM questions
        WHERE target_id = ?
        ORDER BY datetime(created_at) DESC
        LIMIT ?
        """,
        (user_id, limit),
    )
    return cur.fetchall()


def get_answers_count_for_question(question_id: int) -> int:
    cur = conn.cursor()
    cur.execute(
        "SELECT COUNT(*) AS c FROM answers WHERE question_id = ?",
        (question_id,),
    )
    row = cur.fetchone()
    return row["c"] if row else 0


def get_recent_sent_questions_for_user(user_id: int, limit: int = 10):
    """История вопросов, которые пользователь отправил другим (/myquestions)."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT 
            q.id,
            q.question_text,
            q.is_answered,
            q.created_at,
            u.first_name AS target_first_name,
            u.username  AS target_username
        FROM questions q
        LEFT JOIN users u ON u.user_id = q.target_id
        WHERE q.sender_id = ?
        ORDER BY datetime(q.created_at) DESC
        LIMIT ?
        """,
        (user_id, limit),
    )
    return cur.fetchall()


# ============ ПРОВЕРКА ПОДПИСКИ ============

async def is_subscribed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user_id = update.effective_user.id
    try:
        member = await context.bot.get_chat_member(CHANNEL_ID, user_id)
    except TelegramError as e:
        logger.warning("Ошибка при проверке подписки: %s", e)
        return False

    if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        return False

    return True


async def ensure_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Вернёт True, если подписан. Если нет – покажет кнопки с проверкой."""
    if await is_subscribed(update, context):
        return True

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📢 Подписаться на канал", url=CHANNEL_INVITE_LINK
                )
            ],
            [
                InlineKeyboardButton(
                    "✅ Проверить подписку", callback_data="check_sub"
                )
            ],
        ]
    )
    await update.effective_message.reply_html(
        "🚫 <b>Доступ к боту ограничен.</b>\n\n"
        "Чтобы пользоваться ботом, нужно быть подписанным на наш канал | ссылка на сайт - jigudra.ru:",
        reply_markup=keyboard,
    )
    return False


# ============ ToS ============

TOS_TEXT = (
    "📜 <b>Условия использования (ToS)</b>\n\n"
    "<blockquote><b>1. ❌ отправляйте спам, угрозы и оскорбления.\n"
    "2. ⚖️ нарушайте законы вашей страны.\n"
    "3. 🚫 администрация может заблокировать доступ без объяснения причин.</b></blockquote>\n\n"
    "Нажимая <b>«Принимаю»</b>, вы соглашаетесь с этими условиями. Чтобы получить помощь по пользованию - /help | dev by @codespaster"
)


async def ensure_tos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    tg_user = update.effective_user
    row = create_or_update_user(tg_user)

    if row["tos_accepted"]:
        return True

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Принимаю", callback_data="tos_accept"),
                InlineKeyboardButton("❌ Не принимаю", callback_data="tos_decline"),
            ]
        ]
    )
    await update.effective_message.reply_html(TOS_TEXT, reply_markup=keyboard)
    return False


async def tos_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user

    if query.data == "tos_accept":
        set_tos_accepted(user.id)
        await query.edit_message_text(
            "✅ <b>Условия использования приняты.</b>\n\n"
            "Теперь можешь воспользоваться командой <b>/profile</b>, "
            "чтобы получить свою личную ссылку.",
            parse_mode="HTML",
        )
    elif query.data == "tos_decline":
        await query.edit_message_text(
            "❌ Вы отклонили условия использования.\n\n"
            "Бот не будет доступен.",
            parse_mode="HTML",
        )


# ============ КОМАНДЫ ОБЫЧНЫЕ ============

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_subscription(update, context):
        return

    user = update.effective_user
    text = update.message.text or ""
    parts = text.split(maxsplit=1)
    payload = None
    if len(parts) == 2:
        payload = parts[1].strip()

    row = create_or_update_user(user)
    if not row["tos_accepted"]:
        await ensure_tos(update, context)
        return

    if payload:
        await handle_start_with_payload(update, context, payload)
    else:
        await update.message.reply_html(
            "👋 <b>Привет!</b>\n\n"
            "Для подробной помощи - /help | сайт jigudra.ru.\n\n"
            "🧾 <b>Помощь:</b>\n"
            "• Получи свою личную ссылку командой <code>/profile</code>\n"
            "• Отправь эту ссылку друзьям\n"
            "• Они смогут задавать тебе вопросы <b>анонимно</b>\n\n"
            "<b>dev by @codespaster 😊</b>"
        )


async def handle_start_with_payload(
    update: Update, context: ContextTypes.DEFAULT_TYPE, payload: str
):
    user = update.effective_user

    if not payload.startswith("uid_"):
        await update.effective_message.reply_html(
            "⚠️ <b>Неверная или устаревшая ссылка.</b>\n"
            "Попросите у пользователя новую ссылку."
        )
        return

    code = payload[4:]
    target = get_user_by_code(code)
    if target is None:
        await update.effective_message.reply_html(
            "❓ <b>Пользователь не найден.</b>\n"
            "Возможно, он ещё не запускал бота."
        )
        return

    target_name = target["first_name"] or "пользователю"
    pending_questions[user.id] = target["user_id"]

    await update.effective_message.reply_html(
        f"✉️ Напишите сообщение, и я <b>анонимно</b> отправлю его пользователю "
        f"<b>{html.escape(target_name)}</b>.\n\n"
        "Чтобы отменить — отправьте <code>/cancel</code>."
    )


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_subscription(update, context):
        return
    if not await ensure_tos(update, context):
        return

    tg_user = update.effective_user
    row = get_user(tg_user.id)
    if row is None:
        row = create_or_update_user(tg_user)

    deep_code = row["deep_link_code"]
    bot_username = (await context.bot.get_me()).username

    link = f"https://t.me/{bot_username}?start=uid_{deep_code}"

    # История входящих вопросов/ответов
    questions = get_recent_questions_for_user(tg_user.id, limit=10)

    history_lines = []
    if questions:
        history_lines.append("🕘 <b>Последние вопросы к тебе:</b>\n")
        for q in questions:
            status = "✅" if q["is_answered"] else "⌛"
            q_text_raw = q["question_text"] or ""
            if len(q_text_raw) > 80:
                q_text_raw = q_text_raw[:77] + "..."
            q_text = html.escape(q_text_raw)

            line = f"{status} <code>Q#{q['id']}</code>: <i>{q_text}</i>"

            # инфа по ответам: количество + последний ответ (из questions.answer_text)
            answers_count = get_answers_count_for_question(q["id"])
            if answers_count > 0 and q["answer_text"]:
                a_text_raw = q["answer_text"]
                if len(a_text_raw) > 80:
                    a_text_raw = a_text_raw[:77] + "..."
                a_text = html.escape(a_text_raw)
                line += (
                    f"\n   ↪️ <b>ответов:</b> <code>{answers_count}</code>\n"
                    f"   💬 <i>{a_text}</i>"
                )

            history_lines.append(line)
    else:
        history_lines.append("Пока ещё нет вопросов 🙂")

    history_block = "\n".join(history_lines)

    caption = (
        "👤 <b>Твой профиль</b>\n\n"
        "🔗 <b>Личная ссылка для анонимных вопросов:</b>\n"
        f"<code>{html.escape(link)}</code>\n\n"
        f"{history_block}"
    )

    # Пытаемся отправить фото профиля, иначе – локальный profimg.jpg, иначе просто текст
    try:
        photos = await context.bot.get_user_profile_photos(tg_user.id, limit=1)
    except TelegramError as e:
        logger.warning("Ошибка получения фото профиля: %s", e)
        photos = None

    if photos and photos.total_count > 0 and photos.photos:
        largest_photo = photos.photos[0][-1]
        await update.message.reply_photo(
            photo=largest_photo.file_id,
            caption=caption,
            parse_mode="HTML",
        )
    else:
        try:
            with open("profimg.jpg", "rb") as f:
                await update.message.reply_photo(
                    photo=f,
                    caption=caption,
                    parse_mode="HTML",
                )
        except FileNotFoundError:
            await update.message.reply_html(caption)


async def myquestions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Какие вопросы отправлял сам пользователь другим."""
    if not await ensure_subscription(update, context):
        return
    if not await ensure_tos(update, context):
        return

    tg_user = update.effective_user
    rows = get_recent_sent_questions_for_user(tg_user.id, limit=10)

    if not rows:
        await update.message.reply_html(
            "📭 <b>Ты ещё не задавал анонимных вопросов.</b>\n\n"
            "Перейди по чьей-нибудь личной ссылке и напиши первый вопрос 😉"
        )
        return

    lines = ["📬 <b>Твои последние анонимные вопросы:</b>\n"]
    for q in rows:
        status = "✅" if q["is_answered"] else "⌛"
        q_text_raw = q["question_text"] or ""
        if len(q_text_raw) > 80:
            q_text_raw = q_text_raw[:77] + "..."
        q_text = html.escape(q_text_raw)

        # Кому задавал
        if q["target_first_name"]:
            to_whom = html.escape(q["target_first_name"])
        elif q["target_username"]:
            to_whom = "@" + html.escape(q["target_username"])
        else:
            to_whom = "неизвестному пользователю"

        line = (
            f"{status} <code>Q#{q['id']}</code> → <b>{to_whom}</b>\n"
            f"   💬 <i>{q_text}</i>"
        )
        lines.append(line)

    text = "\n".join(lines)
    await update.message.reply_html(text)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    canceled = False

    if user_id in pending_questions:
        pending_questions.pop(user_id, None)
        canceled = True
    if user_id in pending_answers:
        pending_answers.pop(user_id, None)
        canceled = True
    if user_id in pending_broadcast_admins:
        pending_broadcast_admins.pop(user_id, None)
        canceled = True

    if canceled:
        await update.message.reply_html("❎ <b>Текущий режим отменён.</b>")
    else:
        await update.message.reply_html("ℹ️ Сейчас нет активного режима.")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_html(
        "🆘 <b>Помощь</b>\n\n"
        "Доступные команды:\n"
        "• <code>/start</code> — запуск бота\n"
        "• <code>/profile</code> — твоя ссылка и входящие вопросы\n"
        "• <code>/myquestions</code> — вопросы, которые ты задавал другим\n"
        "• <code>/cancel</code> — отмена текущего режима (вопрос / ответ / рассылка)\n"
        "• <code>/help</code> — это сообщение\n"
        "• <code>/admin</code> — админ-панель (только для администратора)\n\n"
        "💡 <i>Чтобы задать кому-то анонимный вопрос, перейди по его личной ссылке из /profile.</i>"
    )


# ============ АДМИН-ПАНЕЛЬ ============

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_html("⛔ <b>Эта команда доступна только администратору.</b>")
        return

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Статистика", callback_data="admin_stats"),
            ],
            [
                InlineKeyboardButton("📨 Рассылка", callback_data="admin_broadcast"),
            ],
        ]
    )
    await update.message.reply_html("⚙️ <b>Админ-панель</b>:", reply_markup=keyboard)


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if not is_admin(user_id):
        await query.edit_message_text(
            "⛔ <b>Нет доступа.</b>",
            parse_mode="HTML",
        )
        return

    data = query.data

    if data == "admin_stats":
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) AS c FROM users")
        users_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM questions")
        questions_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM questions WHERE is_answered = 1")
        answered_count = cur.fetchone()["c"]

        text = (
            "📊 <b>Статистика</b>\n\n"
            f"👥 Пользователей: <b>{users_count}</b>\n"
            f"✉️ Вопросов всего: <b>{questions_count}</b>\n"
            f"✅ Вопросов с ответами: <b>{answered_count}</b>\n"
        )
        await query.edit_message_text(text, parse_mode="HTML")

    elif data == "admin_broadcast":
        pending_broadcast_admins[user_id] = True
        await query.edit_message_text(
            "📨 <b>Режим рассылки включён.</b>\n\n"
            "Отправьте <b>одним сообщением</b> текст рассылки, "
            "и я отправлю его всем пользователям бота.\n\n"
            "Чтобы отменить — используйте <code>/cancel</code>.",
            parse_mode="HTML",
        )


async def check_sub_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка нажатия кнопки 'Проверить подписку'."""
    query = update.callback_query
    user = query.from_user

    try:
        member = await context.bot.get_chat_member(CHANNEL_ID, user.id)
        if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
            text = "❌ Вы ещё НЕ подписаны на канал."
        else:
            text = "✅ Вы ПОДПИСАНЫ на канал. Спасибо! 🎉 Пропишите /start для продолжения"
    except TelegramError:
        text = "⚠️ Не удалось проверить подписку. Попробуйте позже."

    await query.answer(text, show_alert=True)


# ============ ОБРАБОТКА ТЕКСТА (Вопросы / Ответы / Рассылка) ============

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await ensure_subscription(update, context):
        return
    if not await ensure_tos(update, context):
        return

    user = update.effective_user
    user_id = user.id
    text = update.message.text

    # --- 1) Режим рассылки для админа ---
    if is_admin(user_id) and pending_broadcast_admins.get(user_id):
        pending_broadcast_admins.pop(user_id, None)
        await update.message.reply_html("📨 Начинаю рассылку...")

        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users")
        users = cur.fetchall()
        sent = 0
        failed = 0

        for row in users:
            uid = row["user_id"]
            try:
                await context.bot.send_message(chat_id=uid, text=text)
                sent += 1
            except TelegramError:
                failed += 1

        await update.message.reply_html(
            "✅ <b>Рассылка завершена.</b>\n"
            f"Успешно: <code>{sent}</code>\n"
            f"Ошибок: <code>{failed}</code>"
        )
        return

    # --- 2) Режим ответа на анонимный вопрос ---
    if user_id in pending_answers:
        question_id = pending_answers.pop(user_id)
        question = get_question(question_id)
        if question is None or question["target_id"] != user_id:
            await update.message.reply_html("⚠️ Этот вопрос больше недоступен.")
            return

        sender_id = question["sender_id"]
        try:
            await context.bot.send_message(
                chat_id=sender_id,
                text=(
                    "💬 Вам пришёл <b>анонимный ответ</b> на ваш вопрос:\n\n"
                    f"{html.escape(text)}"
                ),
                parse_mode="HTML",
            )
            save_answer(question_id, user_id, text)
            await update.message.reply_html("✅ <b>Ваш анонимный ответ отправлен!</b>")
        except TelegramError as e:
            logger.error("Ошибка при отправке анонимного ответа: %s", e)
            await update.message.reply_html(
                "❌ Не удалось отправить ответ пользователю.\n"
                "Возможно, он ещё не писал боту."
            )
        return

    # --- 3) Режим отправки анонимного вопроса ---
    if user_id in pending_questions:
        target_id = pending_questions.pop(user_id)
        question_text = text
        question_id = save_question(user_id, target_id, question_text)

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "💬 Ответить анонимно", callback_data=f"answer_{question_id}"
                    )
                ]
            ]
        )

        try:
            await context.bot.send_message(
                chat_id=target_id,
                text=(
                    "📩 Вам пришло <b>анонимное сообщение</b>:\n\n"
                    f"{html.escape(question_text)}"
                ),
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            await update.message.reply_html(
                "✅ <b>Ваше анонимное сообщение отправлено!</b>"
            )
        except TelegramError as e:
            logger.error("Ошибка при отправке анонимного сообщения: %s", e)
            await update.message.reply_html(
                "❌ Не удалось отправить сообщение пользователю.\n"
                "Возможно, он ещё не писал боту."
            )
        return

    # --- 4) Обычный текст вне режимов ---
    await update.message.reply_html(
        "🤖 Я бот для анонимных вопросов.\n\n"
        "• Получить свою ссылку: <code>/profile</code>\n"
        "• Посмотреть свои вопросы: <code>/myquestions</code>\n"
        "• Отменить текущий режим: <code>/cancel</code>\n"
        "• Помощь: <code>/help</code>"
    )


# ============ CALLBACK ДЛЯ КНОПКИ "Ответить анонимно" ============

async def answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    if not data.startswith("answer_"):
        return

    question_id = int(data.split("_", 1)[1])
    question = get_question(question_id)
    if question is None:
        await query.message.reply_html("⚠️ Этот вопрос больше не найден.")
        return

    if question["target_id"] != user_id:
        await query.message.reply_html("⛔ Вы не можете отвечать на этот вопрос.")
        return

    # Кнопку не убираем — можно отвечать сколько угодно раз
    pending_answers[user_id] = question_id
    await query.message.reply_html(
        "✍️ Напишите текст ответа, и я отправлю его <b>анонимно</b> автору вопроса.\n\n"
        "Чтобы отменить — используйте <code>/cancel</code>."
    )


# ============ MAIN ============

def main():
    init_db()

    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )

    # Команды
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("profile", profile))
    application.add_handler(CommandHandler("myquestions", myquestions))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CommandHandler("help", help_cmd))
    application.add_handler(CommandHandler("admin", admin))

    # Callback'и
    application.add_handler(CallbackQueryHandler(tos_callback, pattern=r"^tos_"))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^admin_"))
    application.add_handler(CallbackQueryHandler(answer_callback, pattern=r"^answer_"))
    application.add_handler(CallbackQueryHandler(check_sub_callback, pattern=r"^check_sub$"))

    # Любой текст, который не команда
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
