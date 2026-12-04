import logging
import os
import shutil
from pathlib import Path

from dotenv import load_dotenv

# Каталог проекта (рядом с main.py): файлы состояния больше не зависят от cwd запуска.
BASE_DIR = Path(__file__).resolve().parent.parent


def _state_path(env_name: str, default_name: str) -> Path:
    """Путь файла состояния. Переменная окружения приоритетна; относительный путь
    (в т.ч. из .env) считается от каталога проекта, абсолютный берётся как есть."""
    value = os.getenv(env_name)
    path = Path(value) if value else Path(default_name)
    return path if path.is_absolute() else BASE_DIR / path


load_dotenv(override=True)

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FILE = _state_path("LOG_FILE", "bot.log")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
# pyTelegramBotAPI вешает на свой логгер отдельный StreamHandler в stderr поверх
# нашего root-хендлера: каждая ошибка поллинга попадала в лог дважды (в Termux
# stdout и stderr перенаправлены в один файл). Оставляем только root-хендлеры.
for _handler in logging.getLogger("TeleBot").handlers[:]:
    logging.getLogger("TeleBot").removeHandler(_handler)
logger = logging.getLogger(__name__)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN or TOKEN == "your_bot_token_here":
    logger.error("TELEGRAM_BOT_TOKEN not set!")
    exit(1)

# Адрес Bot API. Пусто - облачный https://api.telegram.org (лимит отправки 50 МБ).
# Иначе - базовый URL локального Bot API server, напр. http://127.0.0.1:8081.
# Локальный сервер, запущенный с --local, поднимает лимит отправки до 2000 МБ.
TELEGRAM_API_URL = os.getenv("TELEGRAM_API_URL", "").strip().rstrip("/")

TEMP_DIR = _state_path("TEMP_DIR", "temp_videos")
TEMP_DIR.mkdir(exist_ok=True)

MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "100"))
MAX_FILE_SIZE = MAX_FILE_SIZE_MB * 1024 * 1024

RATE_LIMIT_CALLS = int(os.getenv("RATE_LIMIT_CALLS", "5"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "60"))
RATE_LIMIT_FILE = _state_path("RATE_LIMIT_FILE", "rate_limit.json")

ALLOWED_USERS_RAW = os.getenv("ALLOWED_USERS", "")
ALLOWED_USERS = [int(x.strip()) for x in ALLOWED_USERS_RAW.split(",") if x.strip()] if ALLOWED_USERS_RAW else []

ADMIN_USER_ID_RAW = os.getenv("ADMIN_USER_ID", "").strip()
if not ADMIN_USER_ID_RAW.isdigit():
    logger.error("ADMIN_USER_ID must be set to a numeric Telegram user ID")
    exit(1)
ADMIN_USER_ID = int(ADMIN_USER_ID_RAW)

ALLOWED_USERS_FILE = _state_path("ALLOWED_USERS_FILE", "allowed_users.json")

DOWNLOAD_TIMEOUT = int(os.getenv("DOWNLOAD_TIMEOUT", "30"))
MAX_DOWNLOAD_RETRIES = int(os.getenv("MAX_DOWNLOAD_RETRIES", "2"))
# Общий дедлайн на получение прямой ссылки (все попытки всех источников, сек).
GET_VIDEO_DEADLINE = int(os.getenv("GET_VIDEO_DEADLINE", "120"))

# Токен аккаунта Яндекс Музыки (OAuth). Необязателен: без него сервис отдаёт
# только 30-секундный превью, и бот честно об этом предупреждает. Секрет -
# задавать только в .env на телефоне, никогда в Git.
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "").strip()

# Максимальный размер аудиофайла в MB: трек в 320 kbps длиной 10 минут - это ~24 МБ,
# поэтому отдельный (меньший) лимит ограничивает отправку send_audio.
MAX_AUDIO_SIZE_MB = int(os.getenv("MAX_AUDIO_SIZE_MB", "50"))
MAX_AUDIO_SIZE = MAX_AUDIO_SIZE_MB * 1024 * 1024

# Разрешить DNS-ответ целиком из 198.18.0.0/15 (FakeIP прозрачного прокси, напр.
# маршрутизатора с fake-ip DNS). По умолчанию выключено: в обычной сети такие адреса
# закрыты. Включать только там, где бот работает за таким прокси.
SSRF_ALLOW_FAKEIP = os.getenv("SSRF_ALLOW_FAKEIP", "0").strip().lower() in ("1", "true", "yes")


def migrate_legacy_state() -> int:
    """До v0.4.3 файлы состояния лежали в cwd запуска, а не в каталоге проекта
    (на Termux - в $HOME). Копируем их в новое место, старые не трогаем.
    Считаем эффективный новый путь, а не «задана ли переменная»: .env обычно
    содержит относительное значение из .env.example (rate_limit.json), и оно
    теперь тоже указывает в каталог проекта."""
    migrated = 0
    for env_name, default_name in (
        ("RATE_LIMIT_FILE", "rate_limit.json"),
        ("ALLOWED_USERS_FILE", "allowed_users.json"),
    ):
        new_path = _state_path(env_name, default_name)
        old_path = Path.cwd() / default_name
        # Другое имя файла в переменной - другое хранилище, старый файл не трогаем.
        if new_path.name != default_name:
            continue
        if new_path == old_path or new_path.exists() or not old_path.is_file():
            continue
        try:
            shutil.copy2(old_path, new_path)
        except OSError as e:
            logger.error(f"Failed to migrate {old_path} to {new_path}: {e}")
            continue
        migrated += 1
        logger.info(f"State file migrated: {old_path} -> {new_path}")
    return migrated


migrate_legacy_state()
