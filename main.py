import io
import re
import signal
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urljoin

import requests
import telebot
from telebot import apihelper

import src
from src.config import (
    ADMIN_USER_ID,
    DOWNLOAD_TIMEOUT,
    GET_VIDEO_DEADLINE,
    MAX_AUDIO_SIZE,
    MAX_AUDIO_SIZE_MB,
    MAX_FILE_SIZE,
    MAX_FILE_SIZE_MB,
    RATE_LIMIT_CALLS,
    RATE_LIMIT_WINDOW,
    TELEGRAM_API_URL,
    TEMP_DIR,
    TOKEN,
    logger,
)
from src.downloaders import close_all, get_downloader, unsupported_reason
from src.downloaders.base import MediaUnavailable
from src.utils import (
    check_access,
    cleanup_old_files,
    detect_audio_container,
    detect_video_container,
    extract_url,
    get_video_metadata,
    grant_access,
    is_admin,
    is_safe_video_url,
    list_allowed_users,
    make_video_thumbnail,
    rate_limit,
    revoke_access,
)

if TELEGRAM_API_URL:
    # Локальный Bot API server (обычно http://127.0.0.1:8081, режим --local).
    # pyTelegramBotAPI собирает URL из шаблонов apihelper, поэтому переключаем их
    # до создания TeleBot. FILE_URL нужен для getFile (мы им не пользуемся, но
    # держим согласованным, иначе один запрос ушёл бы в облако).
    apihelper.API_URL = f"{TELEGRAM_API_URL}/bot{{0}}/{{1}}"
    apihelper.FILE_URL = f"{TELEGRAM_API_URL}/file/bot{{0}}/{{1}}"
    logger.info(f"Using local Bot API server: {TELEGRAM_API_URL}")

bot = telebot.TeleBot(TOKEN)

# Устанавливается при SIGTERM: новые запросы не принимаются, рабочие потоки
# дозавершают текущие загрузки (см. _wait_workers).
_shutting_down = threading.Event()

SUPPORTED_SERVICES = [
    "TikTok", "Instagram (Reels, посты)", "YouTube / YouTube Shorts",
    "Twitter / X", "Reddit", "Facebook", "Pinterest", "Vimeo", "VK (видео)",
    "YouTube Music", "SoundCloud", "Bandcamp", "Audius", "Mixcloud", "Яндекс Музыка",
]

HELP_TEXT = (
    "*Как пользоваться*\n"
    "Пришли ссылку на видео или трек (TikTok, YouTube, SoundCloud, Яндекс Музыка…) - "
    "просто вставь её в чат.\n\n"
    "*Ограничения:*\n"
    f"• Лимит: {RATE_LIMIT_CALLS} запросов за {RATE_LIMIT_WINDOW} с\n"
    f"• Максимальный размер файла: {MAX_FILE_SIZE_MB} МБ\n"
    "• Контент должен быть публичным\n\n"
    "*Музыка:*\n"
    "Яндекс Музыка без токена отдаёт только 30-секундный фрагмент трека.\n\n"
    "*Для админа:*\n"
    "/access add|remove|list - управление доступом"
)


def safe_edit(chat_id, message_id, text, **kwargs):
    """Редактирование статус-сообщения без падения, если оно уже удалено/не изменилось."""
    try:
        bot.edit_message_text(text, chat_id, message_id, **kwargs)
    except telebot.apihelper.ApiTelegramException as e:
        logger.debug(f"edit_message_text ignored: {e}")


def build_start_text() -> str:
    """Стартовая карточка /start; используется и для кнопки «Назад»."""
    services_list = "\n".join(f"• {s}" for s in SUPPORTED_SERVICES)
    return (
        "*Привет! Я бот для скачивания видео и музыки*\n\n"
        "Просто отправь ссылку — я скачаю файл для тебя.\n\n"
        "*Поддерживаемые платформы:*\n"
        f"{services_list}\n\n"
        f"*Максимальный размер:* {MAX_FILE_SIZE_MB}MB\n"
        "*Только для личного использования*"
    )


def start_markup() -> telebot.types.InlineKeyboardMarkup:
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(
        telebot.types.InlineKeyboardButton("Список сервисов", callback_data="services"),
        telebot.types.InlineKeyboardButton("Помощь", callback_data="help"),
    )
    return markup


def back_markup() -> telebot.types.InlineKeyboardMarkup:
    markup = telebot.types.InlineKeyboardMarkup()
    markup.add(telebot.types.InlineKeyboardButton("◀️ Назад", callback_data="back"))
    return markup


@bot.message_handler(commands=['start'])
def start(message):
    if not check_access(message.from_user.id):
        bot.reply_to(message, "У вас нет доступа к этому боту.")
        return

    bot.send_message(
        message.chat.id,
        build_start_text(),
        parse_mode='Markdown',
        reply_markup=start_markup(),
    )


@bot.message_handler(commands=['help'])
def help_command(message):
    if not check_access(message.from_user.id):
        bot.reply_to(message, "У вас нет доступа к этому боту.")
        return
    bot.send_message(message.chat.id, HELP_TEXT, parse_mode='Markdown')


def format_whitelist_user(user_id: int) -> str:
    """Форматирует запись whitelist с данными, доступными боту в Telegram."""
    try:
        chat = bot.get_chat(user_id)
    except Exception as e:
        logger.debug(f"Unable to resolve Telegram profile for {user_id}: {e}")
        return str(user_id)

    username = getattr(chat, "username", None)
    if username:
        return f"{user_id} — @{username}"

    display_name = " ".join(
        part for part in (getattr(chat, "first_name", None), getattr(chat, "last_name", None)) if part
    )
    return f"{user_id} — {display_name}" if display_name else str(user_id)


@bot.message_handler(commands=['access'])
def access_command(message):
    """Управление whitelist: /access add|remove <telegram_user_id>, /access list."""
    if not is_admin(message.from_user.id):
        bot.reply_to(message, "Эта команда доступна только администратору.")
        return

    parts = (message.text or "").split()
    if len(parts) == 2 and parts[1].lower() == "list":
        allowed_users = list_allowed_users()
        users = "\n".join(format_whitelist_user(user_id) for user_id in allowed_users)
        bot.reply_to(message, f"Whitelist ({len(allowed_users)}):\n{users}")
        return

    if len(parts) != 3 or parts[1].lower() not in {"add", "remove"}:
        bot.reply_to(
            message,
            "Использование:\n"
            "/access add <telegram_user_id>\n"
            "/access remove <telegram_user_id>\n"
            "/access list",
        )
        return

    action, user_id_raw = parts[1].lower(), parts[2]
    try:
        user_id = int(user_id_raw)
    except ValueError:
        bot.reply_to(message, "Telegram user ID должен быть числом.")
        return
    if user_id <= 0:
        bot.reply_to(message, "Telegram user ID должен быть положительным числом.")
        return

    if action == "add":
        if grant_access(user_id):
            bot.reply_to(message, f"Доступ для {user_id} добавлен.")
        else:
            bot.reply_to(message, f"У {user_id} уже есть доступ.")
        return

    if user_id == ADMIN_USER_ID:
        bot.reply_to(message, "Нельзя удалить администратора из whitelist.")
    elif revoke_access(user_id):
        bot.reply_to(message, f"Доступ для {user_id} удалён.")
    else:
        bot.reply_to(message, f"У {user_id} нет доступа.")


@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    if not check_access(call.from_user.id):
        bot.answer_callback_query(call.id, "У вас нет доступа к этому боту.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    if call.data == "services":
        services_list = "\n".join(f"• {s}" for s in SUPPORTED_SERVICES)
        safe_edit(
            call.message.chat.id, call.message.message_id,
            "*Поддерживаемые платформы:*\n"
            f"{services_list}",
            parse_mode='Markdown',
            reply_markup=back_markup(),
        )
    elif call.data == "help":
        safe_edit(
            call.message.chat.id, call.message.message_id,
            HELP_TEXT,
            parse_mode='Markdown',
            reply_markup=back_markup(),
        )
    elif call.data == "back":
        safe_edit(
            call.message.chat.id, call.message.message_id,
            build_start_text(),
            parse_mode='Markdown',
            reply_markup=start_markup(),
        )


def require_access(bot_instance):
    """Проверка доступа. Внешний декоратор: срабатывает ДО расхода лимита."""

    def decorator(func):
        @wraps(func)
        def wrapper(message, *args, **kwargs):
            user = message.from_user
            if user is None or not check_access(user.id):
                bot_instance.reply_to(message, "У вас нет доступа к этому боту.")
                return
            if _shutting_down.is_set():
                bot_instance.reply_to(message, "Бот перезапускается. Повторите запрос через минуту.")
                return
            return func(message, *args, **kwargs)

        return wrapper

    return decorator


def _build_caption(media_info: dict, is_audio: bool) -> str:
    desc = media_info.get('description', '') or ''
    if is_audio:
        cap = f"Исполнитель: {media_info.get('performer') or media_info.get('author') or 'unknown'}\n"
        title = media_info.get('title') or ''
        if title:
            cap += f"Трек: {title}\n"
    else:
        cap = f"Автор: @{media_info.get('author', 'unknown')}\n"
    if desc:
        if len(desc) > 150:
            desc = desc[:150] + "…"
        cap += f"{desc}\n"
    if media_info.get("is_preview"):
        cap += "\n⚠️ Это 30-секундный фрагмент: для полного трека нужен токен Яндекс Музыки.\n"
    cap += "\nСкачано через Downloader Bot"
    return cap


def _send_video(message, media_path, media_info: dict) -> None:
    # Локальный Bot API server не определяет метаданные сам (см. utils):
    # без duration/width/height видео приходит в чат с 0:00 и без обложки.
    metadata = get_video_metadata(media_path)
    kwargs = {
        "caption": _build_caption(media_info, is_audio=False),
        "supports_streaming": True,
        "timeout": 60,
    }
    if metadata.get("duration"):
        kwargs["duration"] = int(metadata["duration"])
    if metadata.get("width") and metadata.get("height"):
        kwargs["width"] = int(metadata["width"])
        kwargs["height"] = int(metadata["height"])
    thumbnail = make_video_thumbnail(media_path)
    if thumbnail:
        kwargs["thumbnail"] = telebot.types.InputFile(io.BytesIO(thumbnail), file_name="thumbnail.jpg")
    with open(media_path, 'rb') as vf:
        bot.send_video(message.chat.id, vf, **kwargs)


def _send_audio(message, media_path, media_info: dict) -> None:
    kwargs = {
        "caption": _build_caption(media_info, is_audio=True),
        "performer": (media_info.get("performer") or media_info.get("author") or "Unknown")[:64],
        "title": (media_info.get("title") or media_info.get("description") or "Track")[:64],
        "timeout": 60,
    }
    if media_info.get("duration"):
        kwargs["duration"] = int(media_info["duration"])
    with open(media_path, 'rb') as af:
        bot.send_audio(message.chat.id, af, **kwargs)


@bot.message_handler(func=lambda m: True)
@require_access(bot)
@rate_limit(bot)
def handle_video_request(message):
    if not message.text:
        return

    # Берём первый URL из текста: TikTok присылает ссылку с подписью
    # («🎵 оригинальный звук - … https://www.tiktok.com/…»), вся строка
    # в качестве URL не проходила проверку домена. Без http(s)-ссылки остаётся
    # прежний случай - ссылка без схемы (tiktok.com/...).
    url = extract_url(message.text) or message.text.strip().split(maxsplit=1)[0]
    if "://" not in url and "." not in url[:30]:
        bot.reply_to(
            message,
            "Пришли ссылку на видео или трек (TikTok, YouTube, SoundCloud…) - "
            "просто вставь её в чат",
        )
        return

    downloader, service_name = get_downloader(url)
    if not downloader:
        reason = unsupported_reason(url)
        if reason:
            bot.reply_to(message, reason)
            return
        bot.reply_to(
            message,
            "Эта платформа пока не поддерживается.\n\n"
            "Поддерживаемые платформы:\n" +
            "\n".join(f"• {s}" for s in SUPPORTED_SERVICES),
        )
        return

    status_msg = bot.reply_to(message, "⏳ Обрабатываю…")
    media_path = None

    try:
        logger.info(f"Request from {message.from_user.id} [{service_name}]: {url}")
        media_info = downloader.get_media(url, deadline=time.monotonic() + GET_VIDEO_DEADLINE)

        if not media_info or not is_safe_video_url(media_info.get("media_url")):
            safe_edit(
                message.chat.id, status_msg.message_id,
                "Не удалось получить файл.\n\n"
                "Возможные причины:\n"
                "• Материал недоступен или удалён\n"
                "• Материал приватный\n"
                "• Временные проблемы с сервисом",
            )
            return

        is_audio = media_info.get("media_type") == "audio"
        size_limit = MAX_AUDIO_SIZE if is_audio else MAX_FILE_SIZE
        size_limit_mb = MAX_AUDIO_SIZE_MB if is_audio else MAX_FILE_SIZE_MB
        kind = "Трек" if is_audio else "Видео"

        safe_edit(
            message.chat.id, status_msg.message_id,
            "⬇️ Загружаю…",
        )

        media_url = media_info["media_url"]
        # Редиректы проходим вручную: allow_redirects=False не даёт requests
        # увести скачивание на внутренний адрес в обход is_safe_video_url (SSRF).
        redirects_left = 2
        while True:
            vr = requests.get(
                media_url,
                headers=media_info.get("http_headers"),
                cookies=media_info.get("cookies"),
                stream=True,
                timeout=DOWNLOAD_TIMEOUT,
                allow_redirects=False,
            )
            if vr.status_code not in (301, 302, 303, 307, 308) or redirects_left == 0:
                break
            next_url = urljoin(media_url, vr.headers.get("Location") or "")
            vr.close()
            if not is_safe_video_url(next_url):
                safe_edit(
                    message.chat.id, status_msg.message_id,
                    "Не удалось получить файл.\n\n"
                    "Возможные причины:\n"
                    "• Материал недоступен или удалён\n"
                    "• Материал приватный\n"
                    "• Временные проблемы с сервисом",
                )
                return
            redirects_left -= 1
            media_url = next_url

        vr.raise_for_status()

        cl = vr.headers.get('content-length')
        if cl and int(cl) > size_limit:
            safe_edit(
                message.chat.id, status_msg.message_id,
                f"{kind} слишком {'большой' if is_audio else 'большое'} "
                f"({int(cl) // (1024 * 1024)}MB). Максимум: {size_limit_mb}MB",
            )
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        author = re.sub(r"[^\w-]", "", str(media_info.get("author") or "unknown"))[:40] or "unknown"
        media_path = TEMP_DIR / f"{author}-{message.message_id}-{timestamp}.{'m4a' if is_audio else 'mp4'}"

        downloaded = 0
        next_progress = 5 * 1024 * 1024
        with open(media_path, 'wb') as f:
            for chunk in vr.iter_content(1024 * 1024):
                if _shutting_down.is_set():
                    raise ShutdownRequested
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if downloaded > size_limit:
                        media_path.unlink(missing_ok=True)
                        media_path = None
                        safe_edit(
                            message.chat.id, status_msg.message_id,
                            f"{kind} превышает {size_limit_mb}MB",
                        )
                        return

                    if downloaded >= next_progress:
                        safe_edit(
                            message.chat.id, status_msg.message_id,
                            f"⬇️ Загружаю… {downloaded // (1024 * 1024)} МБ",
                        )
                        next_progress += 5 * 1024 * 1024

        # Контейнер по содержимому: сервисы отдают разное, а Telegram определяет
        # тип файла по расширению, которое мы ставим уже после проверки.
        container = detect_audio_container(media_path) if is_audio else detect_video_container(media_path)
        if container is None:
            media_path.unlink(missing_ok=True)
            media_path = None
            safe_edit(
                message.chat.id, status_msg.message_id,
                "Получен некорректный файл. Попробуйте другую ссылку.",
            )
            return
        expected_suffix = f".{container}"
        if media_path.suffix != expected_suffix:
            renamed_path = media_path.with_suffix(expected_suffix)
            media_path.rename(renamed_path)
            media_path = renamed_path

        safe_edit(
            message.chat.id, status_msg.message_id,
            "📤 Отправляю…",
        )

        if is_audio:
            _send_audio(message, media_path, media_info)
        else:
            _send_video(message, media_path, media_info)

        try:
            bot.delete_message(message.chat.id, status_msg.message_id)
        except Exception:
            pass

        logger.info(f"{'Audio' if is_audio else 'Video'} sent to {message.from_user.id}")

    except MediaUnavailable as e:
        logger.info(f"Media unavailable for {url}: {e}")
        safe_edit(message.chat.id, status_msg.message_id, str(e))
    except ShutdownRequested:
        logger.info(f"Download aborted by shutdown: {url}")
    except TimeoutError:
        logger.warning(f"get_media deadline exceeded ({GET_VIDEO_DEADLINE}s): {url}")
        safe_edit(
            message.chat.id, status_msg.message_id,
            f"Превышено время получения ссылки ({GET_VIDEO_DEADLINE} с). Попробуйте ещё раз.",
        )
    except requests.exceptions.Timeout:
        logger.error(f"Timeout: {url}")
        safe_edit(message.chat.id, status_msg.message_id, "Превышено время ожидания.")
    except requests.exceptions.RequestException as e:
        logger.error(f"Download error: {e}")
        safe_edit(message.chat.id, status_msg.message_id, "Ошибка загрузки. Попробуйте другую ссылку.")
    except telebot.apihelper.ApiTelegramException as e:
        logger.error(f"Telegram API error: {e}")
        safe_edit(
            message.chat.id, status_msg.message_id,
            "Ошибка отправки. Возможно, файл слишком большой.",
        )
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        safe_edit(message.chat.id, status_msg.message_id, "Произошла ошибка.")
    finally:
        if media_path and media_path.exists():
            try:
                media_path.unlink()
            except Exception as e:
                logger.error(f"Error deleting {media_path}: {e}")
        cleanup_old_files()


PULSE_FILE = Path.home() / "agent-bot" / "pulse" / "tiktok"

# Сколько ждать рабочие потоки после SIGTERM: они обрабатывают по одной загрузке,
# больше - сторож успеет поднять второй процесс раньше, чем завершится этот.
SHUTDOWN_GRACE_SECONDS = 10


class ShutdownRequested(Exception):
    """Загрузка прервана по SIGTERM (см. _request_shutdown)."""


def _workers_busy(pool) -> bool:
    """Есть задача в очереди или поток выполняет задачу. У простаивающего потока
    done_event не установлен, поэтому «занят» = задача получена и не завершена."""
    if pool.tasks.qsize() > 0:
        return True
    return any(w.received_task_event.is_set() and not w.done_event.is_set() for w in pool.workers)


def _wait_workers(timeout: float = SHUTDOWN_GRACE_SECONDS) -> bool:
    """Ждёт, пока рабочие потоки обработают уже принятые сообщения.
    True - все завершились; False - вышли по таймауту, потоки оборвутся с процессом."""
    pool = bot.worker_pool
    deadline = time.monotonic() + timeout
    while _workers_busy(pool):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def _pulse_loop(interval=60):
    """Пульс-файл для сторожа v5 (mtime): infinity_polling блокирует, поэтому
    трогаем файл отдельным daemon-потоком - процесс жив, значит и пульс жив."""
    while True:
        try:
            PULSE_FILE.parent.mkdir(parents=True, exist_ok=True)
            PULSE_FILE.touch()
        except OSError:
            pass  # сторож решает по pgrep, как раньше
        time.sleep(interval)


def _request_shutdown(signum, frame):
    logger.info(f"Received signal {signum}, shutting down...")
    raise KeyboardInterrupt


def main():
    logger.info("=" * 50)
    logger.info(f"Starting Downloader Bot v{src.__version__}")
    logger.info(f"Temp dir: {TEMP_DIR.absolute()}")
    logger.info(f"Max file size: {MAX_FILE_SIZE_MB}MB")
    logger.info(f"Access whitelist enabled; administrator: {ADMIN_USER_ID}")
    logger.info(f"Services: {', '.join(SUPPORTED_SERVICES)}")
    logger.info("=" * 50)

    try:
        me = bot.get_me()
        logger.info(f"Bot authorized as @{me.username} (ID: {me.id})")
    except Exception as e:
        logger.error(f"Bot authorization failed: {e}")
        return

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    cleanup_old_files(max_age_minutes=1)

    threading.Thread(target=_pulse_loop, daemon=True).start()

    try:
        logger.info("Bot is polling...")
        bot.infinity_polling(timeout=60, long_polling_timeout=30)
    except KeyboardInterrupt:
        logger.info("Shutdown signal received")
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
    finally:
        logger.info("Shutting down...")
        _shutting_down.set()
        if bot.worker_pool and not _wait_workers():
            logger.warning(f"Workers did not finish in {SHUTDOWN_GRACE_SECONDS}s, exiting anyway")
        close_all()
        cleanup_old_files(max_age_minutes=0)
        logger.info("Bot stopped")


if __name__ == '__main__':
    main()
