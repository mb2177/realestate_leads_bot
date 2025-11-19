import logging
import os
import re
from datetime import datetime

from dotenv import load_dotenv
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import gspread
from google.oauth2.service_account import Credentials
from google.cloud import vision
from google.api_core import exceptions as google_exceptions

# ----- ЛОГИ -----
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ----- ENV -----
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
SPREADSHEET_NAME = os.getenv("SPREADSHEET_NAME", "RealEstate_Leads")
GOOGLE_SA_FILE = "service_account.json"
GOOGLE_SA_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")

# Если переменная с JSON есть (например, на Railway) — создаём файл на лету
if GOOGLE_SA_JSON and not os.path.exists(GOOGLE_SA_FILE):
    with open(GOOGLE_SA_FILE, "w") as f:
        f.write(GOOGLE_SA_JSON)


# ----- Google Sheets -----
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
creds = Credentials.from_service_account_file(GOOGLE_SA_FILE, scopes=SCOPES)
gc = gspread.authorize(creds)

sh = gc.open(SPREADSHEET_NAME)
leads_ws = sh.worksheet("Leads")
listings_ws = sh.worksheet("Listings")

# ----- Google Vision -----
vision_client = vision.ImageAnnotatorClient.from_service_account_file(GOOGLE_SA_FILE)


# ----- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ -----
def clean_phone(raw: str) -> str:
    """Оставляем только цифры, убираем +, пробелы, 00 в начале и т.п."""
    digits = re.sub(r"[^\d]", "", raw or "")
    if digits.startswith("00"):
        digits = digits[2:]
    return digits


def extract_phone_from_text(text: str | None) -> str | None:
    """Пробуем вытащить телефон из текста (например, со скрина через OCR)."""
    if not text:
        return None
    # Ищем паттерны вроде +971 50 123 4567 или 971501234567
    candidates = re.findall(r"\+?\d[\d\s\-\(\)]{7,}\d", text)
    if not candidates:
        return None
    # Берём первый подходящий
    for cand in candidates:
        clean = clean_phone(cand)
        if 8 <= len(clean) <= 15:
            return clean
    return None


def extract_pf_link(text: str | None) -> str | None:
    """Ищем первую ссылку propertyfinder в тексте."""
    if not text:
        return None
    urls = re.findall(r"https?://\S+", text)
    for url in urls:
        if "propertyfinder" in url:
            return url.strip(").,")
    return None


def external_id_from_pf_link(pf_link: str | None) -> str | None:
    """Достаём external_id из ссылки Property Finder."""
    if not pf_link:
        return None
    m = re.search(r"/(\d+)(?:/|$)", pf_link)
    if not m:
        return None
    return m.group(1)


def find_listing_by_external_id(external_id: str | None):
    """Ищем листинг в таблице Listings по external_id. Возвращаем dict или None."""
    if not external_id:
        return None
    rows = listings_ws.get_all_records()
    for row in rows:
        if str(row.get("external_id", "")).strip() == str(external_id).strip():
            return row
    return None


def get_listings_keyboard() -> InlineKeyboardMarkup:
    """Строим клавиатуру с листингами из таблицы Listings."""
    rows = listings_ws.get_all_records()
    keyboard: list[list[InlineKeyboardButton]] = []

    if not rows:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("Нет листингов в таблице", callback_data="listing_none")]]
        )

    for row in rows:
        listing_id = row.get("id")
        code = row.get("listing_code")
        if not listing_id or not code:
            continue
        keyboard.append(
            [InlineKeyboardButton(str(code), callback_data=f"listing_{listing_id}")]
        )

    return InlineKeyboardMarkup(keyboard)


def build_status_keyboard_for_row(
    row: int,
    hide_answer: bool = False,
    only_notes: bool = False,
) -> InlineKeyboardMarkup:
    """Строим клавиатуру статусов для конкретной строки лида."""
    if only_notes:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📝 Notes", callback_data=f"notes_{row}"
                    )
                ]
            ]
        )

    keyboard: list[list[InlineKeyboardButton]] = []

    # Блок "Есть ответ / Нет ответа"
    if not hide_answer:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "☎️ Есть ответ", callback_data=f"status_{row}_answered"
                ),
                InlineKeyboardButton(
                    "📵 Нет ответа", callback_data=f"status_{row}_no_answer"
                ),
            ]
        )

    # Блок "Viewing / Сделка"
    keyboard.append(
        [
            InlineKeyboardButton(
                "📅 Viewing назначен", callback_data=f"status_{row}_viewing"
            ),
            InlineKeyboardButton(
                "✅ Сделка закрыта", callback_data=f"status_{row}_deal_closed"
            ),
        ]
    )

    # Блок "Wrong number / Notes"
    keyboard.append(
        [
            InlineKeyboardButton(
                "❌ Неправильный номер", callback_data=f"status_{row}_wrong_number"
            ),
            InlineKeyboardButton(
                "📝 Notes", callback_data=f"notes_{row}"
            ),
        ]
    )

    return InlineKeyboardMarkup(keyboard)


async def ocr_text_from_photo(
    context: ContextTypes.DEFAULT_TYPE,
    file_id: str,
) -> str:
    """Качаем фото из Telegram и запускаем OCR через Google Vision.

    Если Vision недоступен (billing, права и т.п.), просто возвращаем пустую строку,
    чтобы бот продолжал работать в ручном режиме.
    """
    try:
        file = await context.bot.get_file(file_id)
        byte_arr = await file.download_as_bytearray()
        image = vision.Image(content=bytes(byte_arr))
        response = vision_client.text_detection(image=image)

        if response.error.message:
            logger.error("Vision API error: %s", response.error.message)
            return ""

        text = (response.full_text_annotation.text or "").strip()
        if text:
            logger.info("OCR text: %s", text[:200].replace("\n", " "))
        else:
            logger.info("OCR text: <empty>")
        return text

    except google_exceptions.PermissionDenied as e:
        logger.error("Vision PermissionDenied (скорее всего billing): %s", e)
        return ""
    except Exception as e:
        logger.exception("Ошибка OCR: %s", e)
        return ""


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Привет! 👋\n\n"
        "Кинь мне скрин / фото / текст с лида из WhatsApp.\n"
        "Я попробую достать номер и ссылку Property Finder прямо со скрина,\n"
        "определить листинг и сохраню всё в таблицу.\n"
        "Если что-то не получится, всегда можно ввести вручную."
    )


async def handle_lead_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Первое сообщение с лидом: фото или просто текст."""
    user_data = context.user_data
    user_data.clear()

    message = update.message
    ocr_text = ""
    pf_link = ""
    suggested_phone: str | None = None

    if message.photo:
        photo = message.photo[-1]
        file_id = photo.file_id
        user_data["screenshot_file_id"] = file_id

        ocr_text = await ocr_text_from_photo(context, file_id)
        user_data["ocr_text"] = ocr_text

        pf_link = extract_pf_link(ocr_text)
        suggested_phone = extract_phone_from_text(ocr_text)

        if message.caption:
            if not pf_link:
                pf_link = extract_pf_link(message.caption)
            if not suggested_phone:
                suggested_phone = extract_phone_from_text(message.caption)
    else:
        text = message.text or ""
        user_data["text_message"] = text
        pf_link = extract_pf_link(text)
        suggested_phone = extract_phone_from_text(text)

    if pf_link:
        user_data["pf_link"] = pf_link
        ext_id = external_id_from_pf_link(pf_link)
        user_data["pf_external_id"] = ext_id
        logger.info("Найдена PF ссылка: %s, external_id=%s", pf_link, ext_id)
    else:
        user_data["pf_link"] = ""
        user_data["pf_external_id"] = None

    # Если нашли номер со скрина — предлагаем его
    if suggested_phone:
        user_data["suggested_phone"] = suggested_phone
        user_data["stage"] = "await_phone_confirm"

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"✅ Да, использовать +{suggested_phone}",
                        callback_data="phone_use",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "✏️ Ввести другой номер",
                        callback_data="phone_change",
                    )
                ],
            ]
        )

        await message.reply_text(
            "Скрин получил ✅\n\n"
            f"Сквозь пиксели вижу такой номер:\n"
            f"+{suggested_phone}\n\n"
            "Используем его или введёшь другой?",
            reply_markup=keyboard,
        )
        return

    # Иначе просим номер вручную
    user_data["stage"] = "await_phone"
    await message.reply_text(
        "Ок ✅\n"
        "Теперь пришли, пожалуйста, номер клиента с кодом страны.\n"
        "Можешь просто скопировать его из WhatsApp."
    )


async def proceed_after_phone(
    send_func,
    user_data: dict,
    phone_clean: str,
):
    """Общая логика после того, как у нас есть номер."""
    wa_link = f"https://wa.me/{phone_clean}"
    user_data["phone"] = phone_clean
    user_data["wa_link"] = wa_link

    matched_row = None
    ext_id = user_data.get("pf_external_id")
    if ext_id:
        matched_row = find_listing_by_external_id(ext_id)

    if matched_row:
        listing_id = matched_row.get("id")
        code = matched_row.get("listing_code")
        project = matched_row.get("project", "")

        user_data["matched_listing_id"] = listing_id
        user_data["stage"] = "await_listing_confirm"

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Да", callback_data=f"listing_confirm_{listing_id}"
                    ),
                    InlineKeyboardButton(
                        "🔁 Выбрать другой", callback_data="listing_change"
                    ),
                ]
            ]
        )

        await send_func(
            f"Номер сохранён: +{phone_clean}\n"
            f"WhatsApp ссылка: {wa_link}\n\n"
            "По ссылке Property Finder нашёл такой листинг:\n"
            f"🏢 Проект: {project}\n"
            f"🏷 Листинг: {code}\n\n"
            "Это верно?",
            reply_markup=keyboard,
        )
        return

    # Если по PF не нашли — даём выбрать листинг вручную
    user_data["stage"] = "await_listing"
    await send_func(
        f"Номер сохранён: +{phone_clean}\n"
        f"WhatsApp ссылка: {wa_link}\n\n"
        "Теперь выбери листинг ⬇️",
        reply_markup=get_listings_keyboard(),
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка текста: либо номер, либо новый лид без фото, либо заметка."""
    user_data = context.user_data
    stage = user_data.get("stage")

    # 1) Режим заметок
    if stage == "await_note_text":
        row_idx = user_data.get("notes_row")
        if not row_idx:
            await update.message.reply_text(
                "Не понял, к какому лиду добавить заметку. Начни новый лид с /start."
            )
            user_data.clear()
            return

        note_text = (update.message.text or "").strip()
        if not note_text:
            await update.message.reply_text(
                "Заметка пустая. Напиши что-нибудь и отправь ещё раз."
            )
            return

        try:
            existing = leads_ws.cell(row_idx, 13).value or ""
        except Exception:
            existing = ""

        if existing:
            new_notes = existing + "\n" + note_text
        else:
            new_notes = note_text

        try:
            leads_ws.update_cell(row_idx, 13, new_notes)
            await update.message.reply_text("Заметка добавлена ✅")
        except Exception as e:
            logger.exception("Ошибка при записи заметки: %s", e)
            await update.message.reply_text(
                "Не удалось сохранить заметку в таблицу. Попробуй ещё раз позже."
            )

        user_data["stage"] = None
        user_data.pop("notes_row", None)
        return

    # 2) Ждём номер телефона
    if stage == "await_phone":
        raw_phone = update.message.text
        phone_clean = clean_phone(raw_phone)

        if not phone_clean:
            await update.message.reply_text(
                "Не смог распознать номер 😅 Попробуй ещё раз, только номер с кодом страны."
            )
            return

        await proceed_after_phone(update.message.reply_text, user_data, phone_clean)
        return

    # 3) Иначе считаем, что это новый лид с текстом
    return await handle_lead_start(update, context)


def save_lead_for_listing(user_data: dict, listing_id: str, username: str):
    """Сохраняем лид в таблицу Leads по выбранному listing_id.
    Возвращаем проект, листинг, телефон, wa_link и номер строки.
    """
    rows = listings_ws.get_all_records()
    listing_code = None
    project = ""
    for row in rows:
        if str(row.get("id")) == str(listing_id):
            listing_code = row.get("listing_code")
            project = row.get("project", "")
            break

    if not listing_code:
        raise ValueError("Листинг с таким id не найден")

    phone = user_data.get("phone", "")
    wa_link = user_data.get("wa_link", "")
    pf_link = user_data.get("pf_link", "")
    ts = datetime.utcnow().isoformat()

    # Находим номер строки для нового лида
    all_values = leads_ws.get_all_values()
    row_idx = len(all_values) + 1

    leads_ws.append_row(
        [
            ts,               # 1 timestamp
            "Telegram bot",   # 2 source
            "",               # 3 client name
            phone,            # 4 phone
            wa_link,          # 5 wa_link
            project,          # 6 project
            listing_code,     # 7 listing_code
            "not called",     # 8 contact status
            "Pending",        # 9 follow-up status
            "Not Applicable", # 10 viewing status
            "new",            # 11 deal status
            "",               # 12 next action date
            f"PF: {pf_link}", # 13 notes
        ]
    )

    return project, listing_code, phone, wa_link, row_idx


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обрабатываем все callback-и от кнопок."""
    query = update.callback_query
    await query.answer()
    user_data = context.user_data
    data = query.data

    # ----- Нет листингов -----
    if data == "listing_none":
        await query.edit_message_text(
            "В таблице Listings нет ни одного листинга. "
            "Добавь минимум одну строку и повтори попытку."
        )
        user_data.clear()
        return

    # ----- Подтверждение / смена номера -----
    if data == "phone_use":
        suggested = user_data.get("suggested_phone")
        if not suggested:
            await query.edit_message_text(
                "Не нашёл сохранённый номер. Пришли его вручную, пожалуйста."
            )
            user_data["stage"] = "await_phone"
            return

        await proceed_after_phone(query.edit_message_text, user_data, suggested)
        return

    if data == "phone_change":
        user_data["stage"] = "await_phone"
        await query.edit_message_text(
            "Ок, пришли, пожалуйста, номер клиента с кодом страны.\n"
            "Можешь просто скопировать его из WhatsApp."
        )
        return

    # ----- Notes -----
    if data.startswith("notes_"):
        _, row_str = data.split("notes_", 1)
        try:
            row_idx = int(row_str)
        except ValueError:
            await query.message.reply_text(
                "Не понял, к какому лиду добавить заметку. Попробуй ещё раз с /start."
            )
            return

        user_data["notes_row"] = row_idx
        user_data["stage"] = "await_note_text"
        await query.message.reply_text(
            "Напиши, пожалуйста, заметку для этого лида. Я добавлю её в колонку Notes."
        )
        return

    # ----- Статусы -----
    if data.startswith("status_"):
        # формат: status_{row}_{status_key}
        try:
            _, row_str, status_key = data.split("_", 2)
            row_idx = int(row_str)
        except ValueError:
            await query.message.reply_text(
                "Не понял статус. Попробуй ещё раз с /start."
            )
            return

        # Обновляем таблицу
        try:
            if status_key == "answered":
                leads_ws.update_cell(row_idx, 8, "answered")
            elif status_key == "no_answer":
                leads_ws.update_cell(row_idx, 8, "no answer")
            elif status_key == "wrong_number":
                leads_ws.update_cell(row_idx, 8, "wrong number")
            elif status_key == "viewing":
                leads_ws.update_cell(row_idx, 10, "scheduled")
            elif status_key == "deal_closed":
                leads_ws.update_cell(row_idx, 11, "closed")
        except Exception as e:
            logger.exception("Ошибка при обновлении статуса лида: %s", e)
            await query.message.reply_text(
                "Не удалось обновить статус в таблице. Попробуй ещё раз позже."
            )
            return

        # Решаем, какие кнопки показывать дальше
        try:
            contact_status = (leads_ws.cell(row_idx, 8).value or "").lower()
        except Exception:
            contact_status = ""

        only_notes = contact_status == "wrong number" or status_key == "deal_closed"
        hide_answer = contact_status in ("answered", "no answer", "wrong number")

        new_keyboard = build_status_keyboard_for_row(
            row=row_idx,
            hide_answer=hide_answer,
            only_notes=only_notes,
        )

        await query.edit_message_reply_markup(reply_markup=new_keyboard)
        return

    # ----- Подтверждение автоматически найденного листинга -----
    if data.startswith("listing_confirm_"):
        _, listing_id = data.split("listing_confirm_", 1)
        try:
            project, listing_code, phone, wa_link, row_idx = save_lead_for_listing(
                user_data,
                listing_id,
                query.from_user.username or "",
            )
        except Exception as e:
            logger.exception("Ошибка при сохранении лида (confirm): %s", e)
            await query.edit_message_text(
                "Что-то пошло не так при сохранении лида. Попробуй ещё раз с /start."
            )
            user_data.clear()
            return

        keyboard = build_status_keyboard_for_row(row=row_idx)

        await query.edit_message_text(
            "✅ Лид сохранён.\n\n"
            f"📱 Телефон: +{phone}\n"
            f"🏢 Проект: {project}\n"
            f"🏷 Листинг: {listing_code}\n"
            f"🔗 WhatsApp: {wa_link}",
            reply_markup=keyboard,
        )
        user_data.clear()
        return

    # ----- Смена листинга -----
    if data == "listing_change":
        user_data["stage"] = "await_listing"
        await query.edit_message_text(
            "Ок, выбери правильный листинг из списка ⬇️",
            reply_markup=get_listings_keyboard(),
        )
        return

    # ----- Выбор листинга из общего списка -----
    if data.startswith("listing_"):
        _, listing_id = data.split("listing_", 1)

        try:
            project, listing_code, phone, wa_link, row_idx = save_lead_for_listing(
                user_data,
                listing_id,
                query.from_user.username or "",
            )
        except Exception as e:
            logger.exception("Ошибка при сохранении лида (manual): %s", e)
            await query.edit_message_text(
                "Что-то пошло не так при сохранении лида. Попробуй ещё раз с /start."
            )
            user_data.clear()
            return

        keyboard = build_status_keyboard_for_row(row=row_idx)

        await query.edit_message_text(
            "✅ Лид сохранён.\n\n"
            f"📱 Телефон: +{phone}\n"
            f"🏢 Проект: {project}\n"
            f"🏷 Листинг: {listing_code}\n"
            f"🔗 WhatsApp: {wa_link}",
            reply_markup=keyboard,
        )
        user_data.clear()
        return


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN не задан в .env")

    application = Application.builder().token(TELEGRAM_TOKEN).build()

    application.add_handler(CommandHandler("start", start))

    application.add_handler(
        CallbackQueryHandler(
            handle_callback,
            pattern=r"^(listing_none|phone_use|phone_change|listing_change|listing_confirm_|listing_|status_|notes_)",
        )
    )

    application.add_handler(
        MessageHandler(filters.PHOTO, handle_lead_start)
    )

    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    application.run_polling()


if __name__ == "__main__":
    main()
