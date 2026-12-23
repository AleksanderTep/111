import logging
import random
import os
import time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ConversationHandler, ContextTypes, filters,
)
from excel_report import build_coupons_xlsx
from config import (BOT_TOKEN, USERS_FILE, COUPONS_FILE, CODE_TTL,
                    NOTIFY_TELEGRAM_IDS, ALLOWED_EMAIL_DOMAIN, REPORTS_DIR)
#from config import BOT_TOKEN, USERS_FILE, COUPONS_FILE, CODE_TTL, NOTIFY_TELEGRAM_IDS, ALLOWED_EMAIL_DOMAIN
from storage import UsersStorage, CouponsStorage
from email_sender import send_code
from coupon import render_coupon
from datetime import datetime
from storage import LOCAL_TZ

DEBUG_PRINT_CODE = True  # в проде False

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    #level=logging.DEBUG,
    level=logging.INFO,
)
log = logging.getLogger(__name__)

users_db = UsersStorage(USERS_FILE)
coupons_db = CouponsStorage(COUPONS_FILE)

# Состояния диалога регистрации
WAIT_EMAIL, WAIT_CODE, WAIT_REPORT_MONTH, WAIT_COUPON_CONFIRM = range(4)


# ---------- Клавиатуры ----------
def kb_register():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 Зарегистрироваться", callback_data="register")]
    ])


def kb_create_coupon():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎟 Создать купон", callback_data="create_coupon")]
    ])


def kb_admin_panel():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎟 Создать купон", callback_data="create_coupon")],
        [InlineKeyboardButton("📊 Получить отчёт", callback_data="report")],
        [InlineKeyboardButton("📥 Отчёт в Excel", callback_data="report_excel")],
    ])

def kb_confirm_coupon():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Да, выдать", callback_data="coupon_confirm_yes"),
            InlineKeyboardButton("❌ Нет",        callback_data="coupon_confirm_no"),
        ]
    ])

# ---------- /start ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id = update.effective_user.id
    user = users_db.get_by_tg(tg_id)

    if user:
        kb = kb_admin_panel() if user["role"] == "admin" else kb_create_coupon()
        await update.message.reply_text(
            #f"Здравствуйте, {user['email']}!\nВаша роль: {user['role']}",
            f"Здравствуйте, {user['email']}!",
            reply_markup=kb,
        )
        return ConversationHandler.END

    await update.message.reply_text(
        "Вы не зарегистрированы. Нажмите кнопку ниже, чтобы зарегистрироваться.",
        reply_markup=kb_register(),
    )
    return ConversationHandler.END

# ---------- /report ----------
async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = users_db.get_by_tg(update.effective_user.id)
    if not user or user["role"] != "admin":
        await update.message.reply_text("⛔ Недостаточно прав.")
        return ConversationHandler.END
    await update.message.reply_text("Отчёт за какой месяц? Введите номер месяца (1–12):")
    return WAIT_REPORT_MONTH

# ---------- Регистрация ----------
async def register_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Введите ваш email:")
    return WAIT_EMAIL


async def got_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email = update.message.text.strip().lower()

    # 1) Базовая валидация формата
    if "@" not in email or "." not in email.split("@")[-1]:
        await update.message.reply_text("Похоже, это не email. Попробуйте снова:")
        return WAIT_EMAIL

    # 2) Проверка домена
    domain = email.split("@")[-1]
    if domain != ALLOWED_EMAIL_DOMAIN.lower():
        await update.message.reply_text(
            f"Регистрация доступна только для почты @{ALLOWED_EMAIL_DOMAIN}.\n"
            f"Введите email с доменом @{ALLOWED_EMAIL_DOMAIN}:"
        )
        return WAIT_EMAIL

    # 3) Проверка, что email ещё не привязан к другому Telegram-аккаунту
    if users_db.get_by_email(email):
        await update.message.reply_text(
            "Этот email уже привязан к другому Telegram-аккаунту.\nВведите другой email:"
        )
        return WAIT_EMAIL

    code = f"{random.randint(0, 999999):06d}"
    context.user_data["pending_email"] = email
    context.user_data["pending_code"] = code
    context.user_data["code_ts"] = time.time()

    try:
        if DEBUG_PRINT_CODE:
            log.info("DEBUG код для %s: %s", email, code)
        send_code(email, code)
    except Exception as e:
        log.exception("Ошибка отправки письма: %s", e)
        await update.message.reply_text(
            "Не удалось отправить письмо. Проверьте email или попробуйте позже.\n"
            "Введите email снова:"
        )
        return WAIT_EMAIL

    await update.message.reply_text(
        f"Код подтверждения отправлен на {email}.\nВведите код из письма:"
    )
    return WAIT_CODE


async def got_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    entered = update.message.text.strip()
    expected = context.user_data.get("pending_code")
    ts = context.user_data.get("code_ts", 0)

    if time.time() - ts > CODE_TTL:
        await update.message.reply_text("Код истёк. Начните заново командой /start")
        context.user_data.clear()
        return ConversationHandler.END

    if entered != expected:
        await update.message.reply_text("Неверный код. Попробуйте ещё раз или /start для отмены:")
        return WAIT_CODE

    email = context.user_data["pending_email"]
    tg_id = update.effective_user.id

    users_db.add_user(tg_id, email, role="user")
    context.user_data.clear()

    await update.message.reply_text(
        f"✅ Регистрация завершена!\nEmail: {email}\nРоль: user",
        reply_markup=kb_create_coupon(),
    )
    return ConversationHandler.END


# ---------- Создание купона ----------
async def _issue_coupon(context: ContextTypes.DEFAULT_TYPE, user, chat_id: int):
    """Генерирует купон, отправляет картинку и уведомляет админов."""
    number = coupons_db.next_number()

    try:
        path = render_coupon(number)
        record = coupons_db.finalize_number(number, user["telegram_id"], user["email"])
    except Exception as e:
        log.exception("Ошибка выдачи купона %s: %s", number, e)
        coupons_db.release_number(number)
        await context.bot.send_message(
            chat_id=chat_id,
            text="Не удалось создать купон, попробуйте позже.",
        )
        return

    with open(path, "rb") as photo:
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=f"🎟 Ваш купон № <b>{number}</b>\nВладелец: {user['email']}",
            parse_mode="HTML",
        )

    kb = kb_admin_panel() if user["role"] == "admin" else kb_create_coupon()
    await context.bot.send_message(
        chat_id=chat_id,
        text="Можете создать ещё купон:",
        reply_markup=kb,
    )

    await notify_admins_about_coupon(
        context,
        number=record["number"],
        owner_email=record["email"],
        owner_tg_id=record["telegram_id"],
        issued_at=record["issued_at"],
    )

async def create_coupon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    tg_id = query.from_user.id
    user = users_db.get_by_tg(tg_id)
    if not user:
        await query.edit_message_text(
            "Вы не зарегистрированы.",
            reply_markup=kb_register(),
        )
        return

    # === Проверка: сегодня уже выдавал купон? ===
    if coupons_db.has_today(tg_id):
        await query.edit_message_text(
            "Вы сегодня уже выпускали купон. Создать ещё один?",
            reply_markup=kb_confirm_coupon(),
        )
        return WAIT_COUPON_CONFIRM

    # Иначе сразу выдаём
    await _issue_coupon(context, user, chat_id=query.message.chat_id)

async def coupon_confirm_yes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = users_db.get_by_tg(query.from_user.id)
    if not user:
        await query.edit_message_text("Вы не зарегистрированы.",
                                      reply_markup=kb_register())
        return ConversationHandler.END

    await query.edit_message_text("Хорошо, выдаю купон…")
    await _issue_coupon(context, user, chat_id=query.message.chat_id)
    return ConversationHandler.END


async def coupon_confirm_no(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Ок, купон не создаём.")
    return ConversationHandler.END

# ---------- /mycoupons  ----------
async def my_coupons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tg_id = update.effective_user.id
    coupons = coupons_db.list_for_user(tg_id)
    if not coupons:
        await update.message.reply_text("У вас пока нет купонов.")
        return
    lines = [f"• {c['number']} — {c['issued_at']}" for c in coupons]
    await update.message.reply_text("Ваши купоны:\n" + "\n".join(lines))


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Отменено. /start для начала.")
    return ConversationHandler.END

async def report_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = users_db.get_by_tg(query.from_user.id)
    if not user or user["role"] != "admin":
        await query.edit_message_text("⛔ Недостаточно прав.")
        return ConversationHandler.END

    await query.edit_message_text(
        "Отчёт за какой месяц? Введите номер месяца (1–12):"
    )
    return WAIT_REPORT_MONTH


async def got_report_month(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = users_db.get_by_tg(update.effective_user.id)
    if not user or user["role"] != "admin":
        await update.message.reply_text("⛔ Недостаточно прав.")
        return ConversationHandler.END

    text = update.message.text.strip()
    if not text.isdigit() or not (1 <= int(text) <= 12):
        await update.message.reply_text(
            "Введите корректный номер месяца от 1 до 12 (или /cancel для отмены):"
        )
        return WAIT_REPORT_MONTH

    month = int(text)
    coupons = coupons_db.list_for_month(month)

    if not coupons:
        await update.message.reply_text(
            f"За месяц {month:02d} купоны не выдавались.",
            reply_markup=kb_admin_panel(),
        )
        return ConversationHandler.END

    # Формируем отчёт
    lines = [f"📊 Отчёт за месяц {month:02d} (всего: {len(coupons)}):"]
    for c in coupons:
        status = c.get("status", "issued")
        mark = "🔥" if status == "used" else "🟢"
        lines.append(f"{mark} {c['number']} | {c['email']} | {c['issued_at']} | {status}")
    report = "\n".join(lines)

    # Telegram ограничивает сообщение ~4096 символами — разбиваем при необходимости
    for chunk_start in range(0, len(report), 4000):
        await update.message.reply_text(
            report[chunk_start:chunk_start + 4000],
            reply_markup=kb_admin_panel() if chunk_start + 4000 >= len(report) else None,
        )

    return ConversationHandler.END

# ---------- Отправка уведомления о выданном купоне ----------
async def notify_admins_about_coupon(context: ContextTypes.DEFAULT_TYPE,
                                     number: str,
                                     owner_email: str,
                                     owner_tg_id: int,
                                     issued_at: str):
    """Рассылает уведомление о новом купоне списку ID из config."""
    if not NOTIFY_TELEGRAM_IDS:
        return

    text = (
        "🆕 Выдан новый купон\n"
        f"№ <b>{number}</b>\n"
        f"Владелец: {owner_email}\n"
        f"Время: {issued_at}\n"
        f"Статус: issued"
    )

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔥 Погасить купон", callback_data=f"use_coupon:{number}")]
    ])

    for tg_id in NOTIFY_TELEGRAM_IDS:
        try:
            await context.bot.send_message(
                chat_id=tg_id,
                text=text,
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception as e:
            log.warning("Не удалось уведомить %s: %s", tg_id, e)

# ---------- гашение купонов
async def use_coupon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    # Права: только те, кто в NOTIFY_TELEGRAM_IDS (или admin из базы)
    user_tg = query.from_user.id
    db_user = users_db.get_by_tg(user_tg)
    is_notifier = user_tg in NOTIFY_TELEGRAM_IDS
    is_admin = bool(db_user and db_user.get("role") == "admin")
    if not (is_notifier or is_admin):
        await query.answer("⛔ Недостаточно прав", show_alert=True)
        return

    # Парсим номер из callback_data
    # Формат: "use_coupon:NUMBER"
    try:
        _, number = query.data.split(":", 1)
    except ValueError:
        await query.answer("Некорректные данные кнопки", show_alert=True)
        return

    result = coupons_db.mark_used(number)

    if result == "not_found":
        await query.answer("Купон не найден", show_alert=True)
        return
    if result == "already":
        await query.answer("Купон уже погашен", show_alert=True)
        # Обновляем текст сообщения, чтобы статус отражал реальность
        await _refresh_coupon_message(query, number, status="used",
                                      note="⚠️ Купон уже был погашен ранее")
        return

    # result == "ok"
    await query.answer("✅ Купон погашен")
    await _refresh_coupon_message(query, number, status="used",
                                  note="✅ Купон погашен")


async def _refresh_coupon_message(query, number: str, status: str, note: str):
    """Обновляет исходное сообщение: убирает кнопку и меняет статус."""
    try:
        original = query.message.text_html or query.message.text or ""
        # Подменяем строку статуса
        lines = []
        for line in original.split("\n"):
            if line.startswith("Статус:"):
                lines.append(f"Статус: <b>{status}</b>")
            else:
                lines.append(line)
        lines.append(note)
        new_text = "\n".join(lines)

        await query.edit_message_text(
            text=new_text,
            parse_mode="HTML",
            reply_markup=None,   # кнопку убираем
        )
    except Exception as e:
        log.warning("Не удалось обновить сообщение купона %s: %s", number, e)

# ---------- Отправка отчета в xlsx ----------
async def report_excel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = users_db.get_by_tg(query.from_user.id)
    if not user or user["role"] != "admin":
        await query.edit_message_text("⛔ Недостаточно прав.")
        return

    coupons = coupons_db.list_all()
    if not coupons:
        await query.edit_message_text(
            "Купонов пока нет.",
            reply_markup=kb_admin_panel(),
        )
        return

    await query.edit_message_text("Готовлю файл…")

    timestamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
    filename = f"coupons_{timestamp}.xlsx"
    path = os.path.join(REPORTS_DIR, filename)

    try:
        build_coupons_xlsx(coupons, path)
    except Exception as e:
        log.exception("Ошибка генерации xlsx: %s", e)
        await query.message.reply_text(
            "Не удалось сформировать файл, попробуйте позже.",
            reply_markup=kb_admin_panel(),
        )
        return

    with open(path, "rb") as f:
        await query.message.reply_document(
            document=f,
            filename=filename,
            caption=f"📥 Все купоны: {len(coupons)} шт.",
        )

    # Уборка: удаляем файл с диска после отправки
    try:
        os.remove(path)
    except OSError:
        pass

    await query.message.reply_text(
        "Готово.",
        reply_markup=kb_admin_panel(),
    )

def main():
    app = Application.builder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(register_click, pattern="^register$"),
            CallbackQueryHandler(report_click, pattern="^report$"),
            CallbackQueryHandler(create_coupon, pattern="^create_coupon$"),
        ],
        states={
            WAIT_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_email)],
            WAIT_CODE: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_code)],
            WAIT_REPORT_MONTH: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_report_month)],
            WAIT_COUPON_CONFIRM: [
                CallbackQueryHandler(coupon_confirm_yes, pattern="^coupon_confirm_yes$"),
                CallbackQueryHandler(coupon_confirm_no, pattern="^coupon_confirm_no$"),
            ],
        },
        fallbacks=[
            CommandHandler("start", start),
            CommandHandler("cancel", cancel),
        ],
        per_message=False,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("mycoupons", my_coupons))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CallbackQueryHandler(report_excel, pattern="^report_excel$"))
    app.add_handler(CallbackQueryHandler(use_coupon, pattern=r"^use_coupon:"))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(create_coupon, pattern="^create_coupon$"))

    log.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
