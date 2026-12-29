import logging
import secrets
import os
import time
import re
import shutil
from uuid import uuid4

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

from excel_report import build_coupons_xlsx
from config import (
    BOT_TOKEN,
    USERS_FILE,
    COUPONS_FILE,
    CODE_TTL,
    NOTIFY_TELEGRAM_IDS,
    ALLOWED_EMAIL_DOMAIN,
    REPORTS_DIR,
)

from storage import UsersStorage, CouponsStorage
from email_sender import send_code
from coupon import render_coupon
from datetime import datetime
from storage import LOCAL_TZ
from html import escape


DEBUG_PRINT_CODE = False  # В проде всегда False

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

log = logging.getLogger(__name__)

users_db = UsersStorage(USERS_FILE)
coupons_db = CouponsStorage(COUPONS_FILE)

# Состояния диалогов
WAIT_EMAIL, WAIT_CODE, WAIT_REPORT_MONTH = range(3)

# Постоянное меню: текст кнопки является входным сообщением.
BTN_CREATE = "🎟 Получить купон"
BTN_MY = "🎫 Мой купон"
BTN_REPORT = "📊 Получить отчёт"
BTN_EXCEL = "📥 Отчёт в Excel"

# Оригиналы изображений хранятся рядом с coupons.yml.
COUPON_IMAGES_DIR = os.path.join(
    os.path.dirname(os.path.abspath(COUPONS_FILE)),
    "coupon_images",
)


# ============================================================
# БЛОК 1 - КЛАВИАТУРЫ TELEGRAM
# ============================================================

# 1.1 - Кнопка регистрации.
def kb_register():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📝 Зарегистрироваться",
                callback_data="register"
            )
        ]
    ])


# 1.2 - Постоянное нижнее меню пользователя.
def kb_create_coupon():
    return ReplyKeyboardMarkup(
        [[BTN_CREATE, BTN_MY]],
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
    )


# 1.3 - Постоянное нижнее меню администратора.
def kb_admin_panel():
    return ReplyKeyboardMarkup(
        [
            [BTN_CREATE, BTN_MY],
            [BTN_REPORT, BTN_EXCEL],
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
    )


# 1.4 - Выбирает меню по фактической роли пользователя.
def kb_for_user(user):
    if user and user.get("role") == "admin":
        return kb_admin_panel()

    if user:
        return kb_create_coupon()

    return ReplyKeyboardRemove()


# 1.5 - Убирает старую клавиатуру и предлагает регистрацию.
async def show_registration(message):
    await message.reply_text(
        "Вы не зарегистрированы.",
        reply_markup=ReplyKeyboardRemove(),
    )
    await message.reply_text(
        "Нажмите кнопку ниже, чтобы зарегистрироваться.",
        reply_markup=kb_register(),
    )


# ============================================================
# БЛОК 2 - ЗАПУСК БОТА
# ============================================================

# 2 - Проверяет регистрацию и показывает соответствующее меню.
async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    # Персональные операции доступны только в личном чате.
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text(
            "Пожалуйста, откройте личный чат с ботом."
        )
        return ConversationHandler.END

    context.user_data.clear()

    user = users_db.get_by_tg(update.effective_user.id)

    if user:
        await update.effective_message.reply_text(
            f"Здравствуйте, {user['email']}!",
            reply_markup=kb_for_user(user),
        )
    else:
        await show_registration(update.effective_message)

    return ConversationHandler.END


# ============================================================
# БЛОК 6 - ОТЧЁТНОСТЬ: КОМАНДА /REPORT
# ============================================================

# 6.1 - Запрашивает месяц отчёта через команду /report.
async def report_cmd(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    # Команда и нижняя кнопка используют общий обработчик.
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text(
            "Отчёты доступны только в личном чате."
        )
        return ConversationHandler.END

    user = users_db.get_by_tg(update.effective_user.id)

    if not user or user["role"] != "admin":
        await update.effective_message.reply_text(
            "⛔ Недостаточно прав.",
            reply_markup=kb_for_user(user),
        )
        return ConversationHandler.END

    context.user_data.clear()

    await update.effective_message.reply_text(
        "Отчёт за какой месяц? Введите номер месяца (1–12):",
        reply_markup=ReplyKeyboardRemove(),
    )

    return WAIT_REPORT_MONTH


# ============================================================
# БЛОК 3 - РЕГИСТРАЦИЯ ПОЛЬЗОВАТЕЛЯ
# ============================================================

# 3.1 - Начинает регистрацию и запрашивает email.
async def register_click(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if update.effective_chat.type != "private":
        await query.answer(
            "Регистрация доступна только в личном чате.",
            show_alert=True,
        )
        return ConversationHandler.END

    await query.answer()

    user = users_db.get_by_tg(query.from_user.id)
    context.user_data.clear()

    # Не регистрируем повторно даже при нажатии старой кнопки.
    if user:
        await query.message.reply_text(
            f"Вы уже зарегистрированы.\nEmail: {user['email']}",
            reply_markup=kb_for_user(user),
        )
        return ConversationHandler.END

    # ReplyKeyboardRemove передаётся новым сообщением, не edit_message_text.
    await query.message.reply_text(
        "Введите ваш email:",
        reply_markup=ReplyKeyboardRemove(),
    )

    return WAIT_EMAIL


# 3.2 - Проверяет email и отправляет код подтверждения.
async def got_email(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    email = update.message.text.strip().lower()
    tg_id = update.effective_user.id

    # 1) Повторная проверка регистрации пользователя.
    user = users_db.get_by_tg(tg_id)

    if user:
        context.user_data.clear()

        kb = kb_for_user(user)

        await update.message.reply_text(
            "Вы уже зарегистрированы.",
            reply_markup=kb,
        )

        return ConversationHandler.END

    # 2) Базовая валидация формата.
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        await update.message.reply_text(
            "Похоже, это не email. Попробуйте снова:"
        )

        return WAIT_EMAIL

    # 3) Проверка домена.
    domain = email.split("@")[-1]

    if domain != ALLOWED_EMAIL_DOMAIN.lower():
        await update.message.reply_text(
            f"Регистрация доступна только "
            f"для почты @{ALLOWED_EMAIL_DOMAIN}.\n"
            f"Введите email с доменом "
            f"@{ALLOWED_EMAIL_DOMAIN}:"
        )

        return WAIT_EMAIL

    # 4) Проверка, что email ещё не привязан
    # к другому Telegram-аккаунту.
    if users_db.get_by_email(email):
        await update.message.reply_text(
            "Этот email уже привязан "
            "к другому Telegram-аккаунту.\n"
            "Введите другой email:"
        )

        return WAIT_EMAIL

    # 5) Создание и сохранение кода подтверждения.
    code = f"{secrets.randbelow(1000000):06d}"

    context.user_data["pending_email"] = email
    context.user_data["pending_code"] = code
    context.user_data["code_ts"] = time.time()

    try:
        if DEBUG_PRINT_CODE:
            log.info(
                "DEBUG код для %s: %s",
                email,
                code,
            )

        send_code(email, code)

    except Exception as e:
        log.exception(
            "Ошибка отправки письма: %s",
            e,
        )

        context.user_data.clear()

        await update.message.reply_text(
            "Не удалось отправить письмо. "
            "Проверьте email или попробуйте позже.\n"
            "Введите email снова:"
        )

        return WAIT_EMAIL

    await update.message.reply_text(
        f"Код подтверждения отправлен на {email}.\n"
        "Введите код из письма:"
    )

    return WAIT_CODE


# 3.3 - Проверяет код и сохраняет пользователя.
async def got_code(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    entered = update.message.text.strip()
    expected = context.user_data.get("pending_code")
    email = context.user_data.get("pending_email")
    ts = context.user_data.get("code_ts", 0)

    # 1) Проверка наличия данных регистрации.
    if not expected or not email:
        context.user_data.clear()

        await update.message.reply_text(
            "Регистрация не начата или была прервана.\n"
            "Введите /start."
        )

        return ConversationHandler.END

    # 2) Проверка срока действия кода.
    if time.time() - ts > CODE_TTL:
        context.user_data.clear()

        await update.message.reply_text(
            "Код истёк. Начните заново командой /start."
        )

        return ConversationHandler.END

    # 3) Проверка введённого кода.
    if entered != expected:
        await update.message.reply_text(
            "Неверный код. Попробуйте ещё раз "
            "или /start для отмены:"
        )

        return WAIT_CODE

    tg_id = update.effective_user.id

    # 4) Атомарная проверка уникальности
    # Telegram ID и email при сохранении.
    try:
        result = users_db.add_user_unique(
            tg_id,
            email,
            role="user",
        )

    except Exception:
        log.exception(
            "Ошибка сохранения пользователя"
        )

        context.user_data.clear()

        await update.message.reply_text(
            "Не удалось завершить регистрацию. "
            "Попробуйте позже через /start."
        )

        return ConversationHandler.END

    context.user_data.clear()

    if result == "tg_exists":
        user = users_db.get_by_tg(tg_id)

        kb = kb_for_user(user)

        await update.message.reply_text(
            "Вы уже зарегистрированы.",
            reply_markup=kb,
        )

        return ConversationHandler.END

    if result == "email_exists":
        await update.message.reply_text(
            "Этот email уже привязан "
            "к другому Telegram-аккаунту.\n"
            "Введите /start для повторной регистрации."
        )

        return ConversationHandler.END

    if result != "ok":
        log.error(
            "Неизвестный результат регистрации: %s",
            result,
        )

        await update.message.reply_text(
            "Не удалось завершить регистрацию. "
            "Попробуйте позже."
        )

        return ConversationHandler.END

    await update.message.reply_text(
        f"✅ Регистрация завершена!\n"
        f"Email: {email}\n"
        f"Роль: user",
        reply_markup=kb_create_coupon(),
    )

    return ConversationHandler.END


# ============================================================
# БЛОК 4 - ВЫДАЧА КУПОНОВ
# ============================================================

# 4.2 - Резервирует номер, создаёт и отправляет купон,
# уведомляет администраторов.
async def _issue_coupon(
    context: ContextTypes.DEFAULT_TYPE,
    user,
    chat_id: int,
):
    tg_id = user["telegram_id"]
    email = user["email"]
    issue_day = datetime.now(LOCAL_TZ).date()
    kb = kb_for_user(user)

    # 1) Атомарная проверка дневного лимита и резервирование.
    try:
        number = coupons_db.reserve_for_user(tg_id, email)

    except Exception:
        log.exception("Ошибка резервирования номера купона")
        await context.bot.send_message(
            chat_id=chat_id,
            text="Не удалось создать купон. Попробуйте позже.",
            reply_markup=kb,
        )
        return

    if number is None:
        await context.bot.send_message(
            chat_id=chat_id,
            text="⛔ Вы уже получали купон сегодня.\n"
                 "Откройте «Мой купон», чтобы посмотреть его.\n"
                 "Следующий купон будет доступен завтра.",
            reply_markup=kb,
        )
        return

    # 2) Сохраняем оригинальное изображение до оформления купона.
    image_filename = None

    try:
        path = render_coupon(number)
        image_filename = _archive_coupon_image(path)

        if datetime.now(LOCAL_TZ).date() != issue_day:
            raise RuntimeError("Дата изменилась во время создания купона")

        record = coupons_db.finalize_number(
            number,
            tg_id,
            email,
            image_filename=image_filename,
        )

    except Exception:
        log.exception("Ошибка выдачи купона %s", number)

        # Удаляем резерв, но никогда не уже оформленный купон.
        try:
            coupons_db.release_number(number)

            # Не удаляем изображение, если оформление уже сохранилось.
            if image_filename and coupons_db.get_by_number(number) is None:
                os.remove(os.path.join(COUPON_IMAGES_DIR, image_filename))

        except Exception:
            log.exception("Не удалось очистить резерв %s", number)

        await context.bot.send_message(
            chat_id=chat_id,
            text="Не удалось создать купон. Попробуйте позже.",
            reply_markup=kb,
        )
        return

    # 3) Отправляем уже оформленный купон из сохранённого оригинала.
    delivered = False

    try:
        await _send_saved_coupon(context, chat_id, record, kb)
        delivered = True

    except Exception:
        log.exception("Купон %s создан, но не отправлен", number)

    # 4) Уведомляем администраторов только при первой выдаче.
    await notify_admins_about_coupon(
        context,
        number=record["number"],
        owner_email=record["email"],
        owner_tg_id=record["telegram_id"],
        issued_at=record["issued_at"],
    )

    if delivered:
        message = (
            "✅ Купон успешно создан.\n"
            "Следующий купон будет доступен завтра."
        )
    else:
        message = (
            "Купон создан, но не удалось отправить изображение.\n"
            "Попробуйте открыть «Мой купон»."
        )

    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=message,
            reply_markup=kb,
        )
    except Exception:
        log.exception("Не удалось отправить сообщение о купоне %s", number)


# 4.1 - Получает купон по нижней или старой встроенной кнопке.
async def create_coupon(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if update.effective_chat.type != "private":
        if query:
            await query.answer(
                "Купоны доступны только в личном чате.",
                show_alert=True,
            )
        return ConversationHandler.END

    if query:
        await query.answer()

    context.user_data.clear()

    user = users_db.get_by_tg(update.effective_user.id)

    if not user:
        await show_registration(update.effective_message)
        return ConversationHandler.END

    # Единственная проверка перед выдачей выполняется атомарно
    # в reserve_for_user: по Telegram ID и нормализованному email.
    await _issue_coupon(
        context,
        user,
        chat_id=update.effective_chat.id,
    )

    return ConversationHandler.END


# 4.6 - Сохраняет оригинал изображения в постоянном каталоге.
def _archive_coupon_image(path):
    os.makedirs(COUPON_IMAGES_DIR, exist_ok=True)

    # UUID исключает перезапись фото даже после сброса номеров.
    suffix = os.path.splitext(os.fspath(path))[1].lower()

    if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        suffix = ".png"

    filename = uuid4().hex + suffix
    destination = os.path.join(COUPON_IMAGES_DIR, filename)
    temp_path = destination + ".tmp"

    try:
        shutil.copyfile(path, temp_path)
        os.replace(temp_path, destination)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    return filename


# 4.7 - Отправляет уже сохранённое изображение без новой генерации.
async def _send_saved_coupon(context, chat_id, record, kb):
    filename = record.get("image_filename", "")

    # Не разрешаем использовать произвольный путь из YAML.
    if not isinstance(filename, str) or not re.fullmatch(
        r"[0-9a-f]{32}\.(?:png|jpg|jpeg|webp)",
        filename,
    ):
        raise FileNotFoundError("Оригинал купона не сохранён")

    path = os.path.join(COUPON_IMAGES_DIR, filename)

    with open(path, "rb") as photo:
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=(
                f"🎟 Ваш купон № <b>{escape(str(record['number']))}</b>\n"
                f"Владелец: {escape(str(record['email']))}\n"
                f"Выдан: {escape(str(record['issued_at']))}"
            ),
            parse_mode="HTML",
            reply_markup=kb,
        )


# 4.3 - Обрабатывает устаревшую кнопку
# подтверждения повторной выдачи.
async def coupon_confirm_yes(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    # Старые кнопки не должны создавать новые купоны.
    await query.answer(
        "Повторная выдача купонов запрещена.",
        show_alert=True,
    )

    try:
        await query.edit_message_text(
            "Эта кнопка больше не действует.\n"
            "Для возврата в меню введите /start."
        )

    except Exception:
        log.warning(
            "Не удалось обновить устаревшую кнопку"
        )

    return ConversationHandler.END


# 4.4 - Обрабатывает устаревшую кнопку отмены.
async def coupon_confirm_no(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer(
        "Купон не создан."
    )

    try:
        await query.edit_message_text(
            "Купон не создан.\n"
            "Для возврата в меню введите /start."
        )

    except Exception:
        log.warning(
            "Не удалось обновить устаревшую кнопку отмены"
        )

    return ConversationHandler.END


# ============================================================
# БЛОК 5 - ПРОСМОТР КУПОНОВ
# ============================================================

# 5.1 - Показывает сегодняшний купон без повторной выдачи.
async def my_coupon(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if update.effective_chat.type != "private":
        return ConversationHandler.END

    context.user_data.clear()
    message = update.effective_message
    user = users_db.get_by_tg(update.effective_user.id)

    if not user:
        await show_registration(message)
        return ConversationHandler.END

    kb = kb_for_user(user)

    try:
        record = coupons_db.get_today_for_user(user["telegram_id"])
    except Exception:
        log.exception("Ошибка поиска сегодняшнего купона")
        await message.reply_text(
            "Не удалось получить информацию о купоне. Попробуйте позже.",
            reply_markup=kb,
        )
        return ConversationHandler.END

    if not record:
        await message.reply_text(
            "Сегодня у вас ещё нет выданного купона.",
            reply_markup=kb,
        )
        return ConversationHandler.END

    number = record["number"]
    status = record.get("status", "issued")

    # Погашенные, просроченные и незавершённые купоны не отправляем как действующие.
    if status != "issued":
        status_text = {
            "used": "уже погашен",
            "expired": "просрочен",
            "reserved": "ещё оформляется",
        }.get(status, "недоступен")

        await message.reply_text(
            f"Купон № {number} {status_text}.",
            reply_markup=kb,
        )
        return ConversationHandler.END

    try:
        await _send_saved_coupon(
            context,
            update.effective_chat.id,
            record,
            kb,
        )
    except FileNotFoundError:
        # Старые записи не содержат оригинала: не создаём другое изображение.
        await message.reply_text(
            f"Купон № {number} уже выдан.\n"
            f"Владелец: {record['email']}\n"
            f"Выдан: {record['issued_at']}\n"
            "Оригинал изображения недоступен. Обратитесь к администратору.",
            reply_markup=kb,
        )
    except Exception:
        log.exception("Ошибка повторной отправки купона %s", number)
        await message.reply_text(
            f"Купон № {number} уже выдан, но изображение не отправилось. "
            "Попробуйте позже.",
            reply_markup=kb,
        )

    return ConversationHandler.END


# 5.2 - Показывает историю купонов через прежнюю команду /mycoupons.
async def my_coupons(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    if update.effective_chat.type != "private":
        return ConversationHandler.END

    user = users_db.get_by_tg(update.effective_user.id)
    context.user_data.clear()

    if not user:
        await show_registration(update.effective_message)
        return ConversationHandler.END

    coupons = coupons_db.list_for_user(user["telegram_id"])
    kb = kb_for_user(user)

    if not coupons:
        await update.message.reply_text(
            "У вас пока нет купонов.",
            reply_markup=kb,
        )
        return ConversationHandler.END

    lines = [
        f"• {c['number']} — {c['issued_at']} ({c.get('status', 'issued')})"
        for c in coupons
    ]

    history = "Ваши купоны:\n" + "\n".join(lines)

    # Длинная история не должна превышать лимит Telegram.
    for offset in range(0, len(history), 3000):
        await update.message.reply_text(
            history[offset:offset + 3000],
            reply_markup=kb,
        )

    return ConversationHandler.END


# ============================================================
# БЛОК 8 - ОТМЕНА ДЕЙСТВИЯ
# ============================================================

# 8 - Отменяет текущий диалог и очищает временные данные.
async def cancel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    context.user_data.clear()

    if update.effective_chat.type != "private":
        return ConversationHandler.END

    user = users_db.get_by_tg(update.effective_user.id)

    await update.message.reply_text(
        "Отменено." if user else "Отменено. /start для начала.",
        reply_markup=kb_for_user(user),
    )

    return ConversationHandler.END


# ============================================================
# БЛОК 6 - ФОРМИРОВАНИЕ ТЕКСТОВЫХ ОТЧЁТОВ (ПРОДОЛЖЕНИЕ)
# ============================================================

# 6.2 - Запрашивает месяц отчёта по кнопке администратора.
async def report_click(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    # Старые кнопки отчётности продолжают работать.
    await update.callback_query.answer()
    return await report_cmd(update, context)


# 6.3 - Проверяет месяц и отправляет текстовый отчёт.
async def got_report_month(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    if update.effective_chat.type != "private":
        return ConversationHandler.END

    user = users_db.get_by_tg(
        update.effective_user.id
    )

    if not user or user["role"] != "admin":
        await update.message.reply_text(
            "⛔ Недостаточно прав.",
            reply_markup=kb_for_user(user),
        )

        return ConversationHandler.END

    text = update.message.text.strip()

    if not re.fullmatch(r"[0-9]{1,2}", text) or not 1 <= int(text) <= 12:
        await update.message.reply_text(
            "Введите корректный номер месяца "
            "от 1 до 12 (или /cancel для отмены):"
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

    # Формируем отчёт.
    lines = [
        f"📊 Отчёт за месяц {month:02d} "
        f"(всего: {len(coupons)}):"
    ]

    for c in coupons:
        status = c.get("status", "issued")
        mark = "🔥" if status == "used" else "🟢"

        lines.append(
            f"{mark} {c['number']} | "
            f"{c['email']} | "
            f"{c['issued_at']} | {status}"
        )

    report = "\n".join(lines)

    # Telegram ограничивает длину сообщения,
    # поэтому разбиваем отчёт на части.
    for chunk_start in range(0, len(report), 3000):
        await update.message.reply_text(
            report[chunk_start:chunk_start + 3000],
            reply_markup=(
                kb_admin_panel()
                if chunk_start + 3000 >= len(report)
                else None
            ),
        )

    return ConversationHandler.END


# ============================================================
# БЛОК 4 - УВЕДОМЛЕНИЕ АДМИНИСТРАТОРОВ (ПРОДОЛЖЕНИЕ)
# ============================================================

# 4.5 - Уведомляет администраторов после выдачи.
async def notify_admins_about_coupon(
    context: ContextTypes.DEFAULT_TYPE,
    number: str,
    owner_email: str,
    owner_tg_id: int,
    issued_at: str,
):
    """Рассылает уведомление о новом купоне."""

    if not NOTIFY_TELEGRAM_IDS:
        return

    text = (
        "🆕 Выдан новый купон\n"
        f"№ <b>{escape(str(number))}</b>\n"
        f"Владелец: {escape(owner_email)}\n"
        f"Время: {escape(str(issued_at))}\n"
        "Статус: issued"
    )

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🔥 Погасить купон",
                callback_data=f"use_coupon:{number}"
            )
        ]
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
            log.warning(
                "Не удалось уведомить %s: %s",
                tg_id,
                e,
            )


# ============================================================
# БЛОК 7 - ГАШЕНИЕ КУПОНОВ
# ============================================================

# 7.1 - Проверяет права и погашает купон через хранилище.
async def use_coupon(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    # 1) Проверка прав администратора
    # или получателя уведомлений.
    user_tg = query.from_user.id
    db_user = users_db.get_by_tg(user_tg)

    is_notifier = user_tg in NOTIFY_TELEGRAM_IDS

    is_admin = bool(
        db_user and db_user.get("role") == "admin"
    )

    if not (is_notifier or is_admin):
        await query.answer(
            "⛔ Недостаточно прав",
            show_alert=True,
        )

        return

    # 2) Получение номера из callback_data.
    # Формат: use_coupon:NUMBER.
    try:
        _, number = query.data.split(":", 1)

    except ValueError:
        await query.answer(
            "Некорректные данные кнопки",
            show_alert=True,
        )

        return

    # 3) Проверка и изменение статуса
    # купона на уровне хранилища.
    try:
        result = coupons_db.mark_used(number)

    except Exception:
        log.exception(
            "Ошибка погашения купона %s",
            number,
        )

        await query.answer(
            "Не удалось погасить купон. "
            "Попробуйте позже.",
            show_alert=True,
        )

        return

    # 4) Обработка результата погашения.
    if result == "not_found":
        await query.answer(
            "Купон не найден",
            show_alert=True,
        )

        return

    if result == "already":
        await query.answer(
            "Купон уже погашен",
            show_alert=True,
        )

        await _refresh_coupon_message(
            query,
            number,
            status="used",
            note="⚠️ Купон уже был погашен ранее",
        )

        return

    if result == "expired":
        await query.answer(
            "Срок действия купона истёк.",
            show_alert=True,
        )

        await _refresh_coupon_message(
            query,
            number,
            status="expired",
            note="⛔ Срок действия купона истёк",
        )

        return

    if result != "ok":
        log.error(
            "Неизвестный результат погашения: %s",
            result,
        )

        await query.answer(
            "Не удалось погасить купон.",
            show_alert=True,
        )

        return

    await query.answer(
        "✅ Купон погашен"
    )

    await _refresh_coupon_message(
        query,
        number,
        status="used",
        note="✅ Купон погашен",
    )


# 7.2 - Обновляет сообщение и убирает кнопку погашения.
async def _refresh_coupon_message(
    query,
    number: str,
    status: str,
    note: str,
):
    """Обновляет исходное сообщение о купоне."""

    try:
        original = (
            query.message.text_html
            or query.message.text
            or ""
        )

        # Подменяем строку статуса.
        lines = []

        for line in original.split("\n"):
            if line.startswith("Статус:"):
                lines.append(
                    f"Статус: <b>{status}</b>"
                )

            else:
                lines.append(line)

        lines.append(note)

        new_text = "\n".join(lines)

        await query.edit_message_text(
            text=new_text,
            parse_mode="HTML",
            reply_markup=None,
        )

    except Exception as e:
        log.warning(
            "Не удалось обновить сообщение купона %s: %s",
            number,
            e,
        )


# ============================================================
# БЛОК 6 - ФОРМИРОВАНИЕ EXCEL-ОТЧЁТОВ (ПРОДОЛЖЕНИЕ)
# ============================================================

# 6.4 - Формирует, отправляет и удаляет временный Excel-отчёт.
async def report_excel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query

    if update.effective_chat.type != "private":
        if query:
            await query.answer(
                "Отчёты доступны только в личном чате.",
                show_alert=True,
            )
        return ConversationHandler.END

    if query:
        await query.answer()

    message = update.effective_message
    user = users_db.get_by_tg(update.effective_user.id)

    # Проверяем права независимо от того, как запрошен отчёт.
    if not user or user["role"] != "admin":
        await message.reply_text(
            "⛔ Недостаточно прав.",
            reply_markup=kb_for_user(user),
        )
        return ConversationHandler.END

    context.user_data.clear()
    coupons = coupons_db.list_all()

    if not coupons:
        await message.reply_text(
            "Купонов пока нет.",
            reply_markup=kb_admin_panel(),
        )
        return ConversationHandler.END

    await message.reply_text("Готовлю файл…")

    timestamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
    filename = f"coupons_{timestamp}.xlsx"
    path = os.path.join(REPORTS_DIR, filename)

    try:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        # Не передаём служебное имя изображения в существующий отчёт.
        report_coupons = [
            {key: value for key, value in c.items() if key != "image_filename"}
            for c in coupons
        ]
        build_coupons_xlsx(report_coupons, path)

        with open(path, "rb") as f:
            await message.reply_document(
                document=f,
                filename=filename,
                caption=f"📥 Все купоны: {len(coupons)} шт.",
            )

    except Exception:
        log.exception("Ошибка формирования или отправки отчёта")
        await message.reply_text(
            "Не удалось отправить отчёт. Попробуйте позже.",
            reply_markup=kb_admin_panel(),
        )
        return ConversationHandler.END

    finally:
        # Временный файл удаляется и при ошибке отправки.
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                log.warning("Не удалось удалить временный отчёт")

    await message.reply_text(
        "Готово.",
        reply_markup=kb_admin_panel(),
    )

    return ConversationHandler.END


# ============================================================
# БЛОК 9 - НАСТРОЙКА И ЗАПУСК БОТА
# ============================================================

# 9 - Настраивает приложение, обработчики и запускает polling.
def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(False)
        .build()
    )

    # 1) Точные совпадения с текстом нижних кнопок.
    private = filters.ChatType.PRIVATE

    def button_filter(label):
        return private & filters.Regex(
            r"\A" + re.escape(label) + r"\Z"
        )

    create_filter = button_filter(BTN_CREATE)
    my_filter = button_filter(BTN_MY)
    report_filter = button_filter(BTN_REPORT)
    excel_filter = button_filter(BTN_EXCEL)
    menu_filter = create_filter | my_filter | report_filter | excel_filter

    # 2) Нижние кнопки не должны восприниматься как email, код или месяц.
    dialog_text = (
        private
        & filters.TEXT
        & ~filters.COMMAND
        & ~menu_filter
    )

    # Обработчики, которые завершают либо переключают активный диалог.
    menu_handlers = [
        MessageHandler(create_filter, create_coupon),
        MessageHandler(my_filter, my_coupon),
        MessageHandler(report_filter, report_cmd),
        MessageHandler(excel_filter, report_excel),
        CallbackQueryHandler(create_coupon, pattern="^create_coupon$"),
        CallbackQueryHandler(report_click, pattern="^report$"),
        CallbackQueryHandler(report_excel, pattern="^report_excel$"),
        CommandHandler("report", report_cmd),
        CommandHandler("mycoupon", my_coupon),
        CommandHandler("mycoupons", my_coupons),
    ]

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(register_click, pattern="^register$"),
            CallbackQueryHandler(report_click, pattern="^report$"),
            CommandHandler("report", report_cmd),
            MessageHandler(report_filter, report_cmd),
        ],
        states={
            WAIT_EMAIL: [MessageHandler(dialog_text, got_email)],
            WAIT_CODE: [MessageHandler(dialog_text, got_code)],
            WAIT_REPORT_MONTH: [MessageHandler(dialog_text, got_report_month)],
        },
        fallbacks=[
            CommandHandler("start", start),
            CommandHandler("cancel", cancel),
            *menu_handlers,
        ],
        per_message=False,
    )

    # 3) Сначала диалоги, затем общие команды и кнопки.
    app.add_handler(conv)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("mycoupon", my_coupon))
    app.add_handler(CommandHandler("mycoupons", my_coupons))

    app.add_handler(MessageHandler(create_filter, create_coupon))
    app.add_handler(MessageHandler(my_filter, my_coupon))
    app.add_handler(MessageHandler(excel_filter, report_excel))

    # 4) Совместимость с ранее отправленными inline-кнопками.
    app.add_handler(
        CallbackQueryHandler(create_coupon, pattern="^create_coupon$")
    )
    app.add_handler(
        CallbackQueryHandler(use_coupon, pattern=r"^use_coupon:")
    )
    app.add_handler(
        CallbackQueryHandler(coupon_confirm_yes, pattern="^coupon_confirm_yes$")
    )
    app.add_handler(
        CallbackQueryHandler(coupon_confirm_no, pattern="^coupon_confirm_no$")
    )
    app.add_handler(
        CallbackQueryHandler(report_excel, pattern="^report_excel$")
    )

    log.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
