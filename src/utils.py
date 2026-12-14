import ipaddress
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

from src.config import (
    ADMIN_USER_ID,
    ALLOWED_USERS,
    ALLOWED_USERS_FILE,
    RATE_LIMIT_CALLS,
    RATE_LIMIT_FILE,
    RATE_LIMIT_WINDOW,
    SSRF_ALLOW_FAKEIP,
    TEMP_DIR,
)

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_user_requests = {}
_access_lock = threading.Lock()


def _load_requests() -> dict:
    try:
        with open(RATE_LIMIT_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_requests(data: dict):
    # Атомарная запись, как в _save_allowed_users: обрыв посреди записи
    # не оставлял бы битый JSON (и бот молча начинал лимит с нуля).
    path = Path(RATE_LIMIT_FILE)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temp_path.replace(path)
    except Exception as e:
        logger.error(f"Failed to save rate limit data: {e}")
        temp_path.unlink(missing_ok=True)


_user_requests.update(_load_requests())


def _default_allowed_users() -> set[int]:
    """Начальный whitelist: администратор и ID из переменной окружения."""
    return {ADMIN_USER_ID, *ALLOWED_USERS}


def _load_allowed_users() -> set[int]:
    path = Path(ALLOWED_USERS_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_allowed_users()
    except (OSError, json.JSONDecodeError) as e:
        logger.error(f"Failed to load access whitelist: {e}")
        return _default_allowed_users()

    if not isinstance(data, list):
        logger.error("Access whitelist must contain a JSON list of Telegram user IDs")
        return _default_allowed_users()

    users = {item for item in data if isinstance(item, int) and not isinstance(item, bool)}
    return users | {ADMIN_USER_ID}


def _save_allowed_users(users: set[int]) -> None:
    path = Path(ALLOWED_USERS_FILE)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path.write_text(json.dumps(sorted(users), indent=2), encoding="utf-8")
        temp_path.replace(path)
    except OSError as e:
        logger.error(f"Failed to save access whitelist: {e}")
        temp_path.unlink(missing_ok=True)
        raise


_allowed_user_ids = _load_allowed_users()


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_USER_ID


def list_allowed_users() -> list[int]:
    with _access_lock:
        return sorted(_allowed_user_ids)


def grant_access(user_id: int) -> bool:
    """Добавляет пользователя в whitelist. Возвращает False, если он уже есть."""
    with _access_lock:
        if user_id in _allowed_user_ids:
            return False
        _allowed_user_ids.add(user_id)
        _save_allowed_users(_allowed_user_ids)
        return True


def revoke_access(user_id: int) -> bool:
    """Удаляет пользователя из whitelist, но никогда не удаляет администратора."""
    if is_admin(user_id):
        return False
    with _access_lock:
        if user_id not in _allowed_user_ids:
            return False
        _allowed_user_ids.remove(user_id)
        _save_allowed_users(_allowed_user_ids)
        return True


def _prune_stale(now: float, window: int):
    """Удаляет протухшие записи всех пользователей, чтобы файл персистентности не рос бесконечно."""
    for uid in list(_user_requests):
        fresh = [t for t in _user_requests[uid] if now - t < window]
        if fresh:
            _user_requests[uid] = fresh
        else:
            del _user_requests[uid]


def rate_limit(bot_instance, max_calls=None, time_window=None):
    if max_calls is None:
        max_calls = RATE_LIMIT_CALLS
    if time_window is None:
        time_window = RATE_LIMIT_WINDOW

    def decorator(func):
        @wraps(func)
        def wrapper(message, *args, **kwargs):
            user_id = str(message.from_user.id)
            now = time.time()
            reply_text = None

            with _lock:
                _prune_stale(now, time_window)

                timestamps = _user_requests.get(user_id, [])
                if len(timestamps) >= max_calls:
                    # Ждём освобождения самого раннего запроса из окна: остаток
                    # считается от него, а не от фиксированных time_window секунд.
                    if timestamps:
                        retry_after = max(1, math.ceil(min(timestamps) + time_window - now))
                    else:
                        retry_after = time_window
                    reply_text = (
                        f"Превышен лимит ({max_calls} за {time_window} с). "
                        f"Попробуйте через {retry_after} сек."
                    )
                else:
                    _user_requests.setdefault(user_id, []).append(now)
                    _save_requests(_user_requests)

            # Сетевой вызов отправки — вне _lock: иначе при деградации сети
            # все обработчики встают в очередь на глобальную блокировку.
            if reply_text is not None:
                bot_instance.reply_to(message, reply_text)
                return

            return func(message, *args, **kwargs)
        return wrapper
    return decorator


# Единый реестр поддерживаемых доменов. Совпадение проверяется по hostname:
# hostname == domain или hostname.endswith("." + domain) — точечное совпадение
# вместо поиска подстроки, чтобы "notvk.com/video" не считался vk-ссылкой.
SERVICE_DOMAINS: dict[str, list[str]] = {
    "tiktok": ["tiktok.com"],
    "instagram": ["instagram.com", "instagr.am"],
    "youtube": ["youtube.com", "youtu.be"],
    "youtube_music": ["music.youtube.com"],
    "twitter": ["twitter.com", "x.com"],
    "reddit": ["reddit.com", "redd.it"],
    "facebook": ["facebook.com", "fb.watch", "fb.com"],
    "pinterest": ["pinterest.com", "pin.it"],
    "vimeo": ["vimeo.com"],
    "vk": ["vk.com"],
    "yandex_music": [
        "music.yandex.ru", "music.yandex.com", "music.yandex.kz",
        "music.yandex.ua", "music.yandex.by",
    ],
    "soundcloud": ["soundcloud.com", "soundcloud.app.goo.gl"],
    "bandcamp": ["bandcamp.com"],
    "audius": ["audius.co"],
    "mixcloud": ["mixcloud.com"],
}

# Если подходят несколько доменов, побеждает самый длинный: music.youtube.com -
# это youtube_music, а не youtube (порядок объявления тут не помогает, нужен
# именно выбор по длине домена).
_DOMAINS_BY_LENGTH = sorted(
    ((domain, name) for name, domains in SERVICE_DOMAINS.items() for domain in domains),
    key=lambda pair: -len(pair[0]),
)

# Музыка ВКонтакте: домен тот же, что у видео, различает путь.
VK_AUDIO_RE = re.compile(r"^/audio", re.IGNORECASE)


def extract_hostname(url) -> str | None:
    """Hostname ссылки; ссылкам без схемы подставляется https://."""
    if not url or not isinstance(url, str):
        return None
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        hostname = urlparse(candidate).hostname
    except ValueError:
        return None
    return hostname.lower() if hostname else None


def match_service(url) -> str | None:
    """Имя сервиса по ссылке или None, если домен не поддерживается."""
    hostname = extract_hostname(url)
    if not hostname:
        return None
    for domain, name in _DOMAINS_BY_LENGTH:
        if hostname == domain or hostname.endswith("." + domain):
            if name == "vk" and _is_vk_audio(url):
                return "vk_audio"
            return name
    return None


def _is_vk_audio(url) -> bool:
    """vk.com/audio-... - музыка, а не видео: у yt-dlp для неё нет экстрактора,
    и бот должен ответить понятным отказом, а не «не удалось получить видео»."""
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    try:
        return bool(VK_AUDIO_RE.match(urlparse(candidate).path or ""))
    except ValueError:
        return False


def validate_url(url: str) -> bool:
    return match_service(url) is not None


def check_access(user_id: int) -> bool:
    with _access_lock:
        return user_id in _allowed_user_ids


def detect_video_container(file_path) -> str | None:
    """Контейнер по содержимому файла: mp4 (ftyp), webm или mkv (EBML); None - не видео."""
    try:
        with open(file_path, 'rb') as f:
            header = f.read(4096)
    except Exception:
        return None
    if len(header) >= 12 and header[4:8] == b'ftyp':
        return 'mp4'
    if header[:4] == b'\x1aE\xdf\xa3':
        if b'webm' in header:
            return 'webm'
        if b'matroska' in header:
            return 'mkv'
    return None


def is_valid_mp4(file_path) -> bool:
    return detect_video_container(file_path) == "mp4"


# --- Метаданные видео ---------------------------------------------------------
# Локальный Bot API server (telegram-bot-api --local) не разбирает файл сам:
# в Client::get_input_video он берёт duration/width/height только из параметров
# запроса. Облачный api.telegram.org извлекал их сам, а локальный - нет, и
# видео уходило в чат с 0:00 и без обложки. Поэтому бот достаёт метаданные из
# файла сам: mp4 читаем напрямую (без внешних утилит), для остальных контейнеров
# пробуем ffprobe, обложку делает ffmpeg (если он есть в PATH).

def _iter_mp4_boxes(f, start: int, end: int):
    """Обходит ISO-BMFF боксы (ftyp/moov/trak/...) в диапазоне файла.

    Возвращает (тип, начало содержимого, конец содержимого). Битый/обрезанный
    бокс молча завершает обход: метаданные - необязательное украшение отправки.
    """
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            return
        size = int.from_bytes(header[:4], "big")
        box_type = header[4:8]
        header_size = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                return
            size = int.from_bytes(ext, "big")
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size:
            return
        yield box_type, pos + header_size, min(pos + size, end)
        pos += size


def _parse_mp4_mvhd(f, start: int) -> dict:
    """Длительность из mvhd: timescale и duration (units timescale)."""
    f.seek(start)
    head = f.read(4)
    if len(head) < 4:
        return {}
    version = head[0]
    if version == 1:
        f.seek(8 + 8, 1)  # creation, modification
        timescale = int.from_bytes(f.read(4), "big")
        duration = int.from_bytes(f.read(8), "big")
    else:
        f.seek(4 + 4, 1)
        timescale = int.from_bytes(f.read(4), "big")
        duration = int.from_bytes(f.read(4), "big")
        if duration == 0xFFFFFFFF:  # «длительность неизвестна»
            duration = 0
    if not timescale or not duration:
        return {}
    seconds = max(1, round(duration / timescale))
    return {"duration": seconds}


def _parse_mp4_tkhd(f, start: int) -> tuple[int, int]:
    """Ширина и высота из tkhd (16.16 fixed point). У аудио-трека обе нулевые."""
    f.seek(start)
    head = f.read(4)
    if len(head) < 4:
        return 0, 0
    version = head[0]
    # version+flags(4) + creation/modification/track_id/reserved/duration:
    # v0 - 20 байт, v1 - 32; затем reserved(8)+layer+alt_group+volume+reserved(8)=16,
    # матрица преобразования(36) - итого до ширины 72 (v0) или 84 (v1).
    fields_size = 32 if version == 1 else 20
    f.seek(start + 4 + fields_size + 16 + 36)
    raw = f.read(8)
    if len(raw) < 8:
        return 0, 0
    width = int.from_bytes(raw[:4], "big") >> 16
    height = int.from_bytes(raw[4:], "big") >> 16
    return width, height


def parse_mp4_metadata(file_path) -> dict:
    """duration/width/height из mp4 по содержимому (moov может быть в конце файла)."""
    meta: dict[str, int] = {}
    try:
        file_size = os.path.getsize(file_path)
        with open(file_path, 'rb') as f:
            moov = None
            for box_type, start, end in _iter_mp4_boxes(f, 0, file_size):
                if box_type == b'moov':
                    moov = (start, end)
                    break
            if moov is None:
                return meta
            for box_type, start, _ in _iter_mp4_boxes(f, *moov):
                if box_type == b'mvhd':
                    meta.update(_parse_mp4_mvhd(f, start))
                    break
            for box_type, start, end in _iter_mp4_boxes(f, *moov):
                if box_type != b'trak':
                    continue
                width = height = 0
                for sub_type, sub_start, _ in _iter_mp4_boxes(f, start, end):
                    if sub_type == b'tkhd':
                        width, height = _parse_mp4_tkhd(f, sub_start)
                        break
                if width and height:  # пропускаем аудио-дорожки с нулевыми размерами
                    meta["width"] = width
                    meta["height"] = height
                    break
    except (OSError, ValueError):
        return {}
    return meta


def _ffprobe_video_metadata(file_path) -> dict:
    """Последний шанс для webm/mkv (и нестандартных mp4): ffprobe из PATH."""
    exe = shutil.which("ffprobe")
    if not exe:
        return {}
    try:
        result = subprocess.run(
            [
                exe, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "format=duration:stream=width,height",
                "-of", "json", str(file_path),
            ],
            capture_output=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    try:
        data = json.loads(result.stdout.decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return {}
    meta: dict[str, int] = {}
    duration = (data.get("format") or {}).get("duration")
    if duration:
        try:
            meta["duration"] = max(1, round(float(duration)))
        except (TypeError, ValueError):
            pass
    streams = data.get("streams") or []
    if streams:
        width = streams[0].get("width") or 0
        height = streams[0].get("height") or 0
        if width and height:
            meta["width"] = int(width)
            meta["height"] = int(height)
    return meta


def get_video_metadata(file_path) -> dict:
    """duration/width/height видеофайла для send_video; отсутствующие ключи не включаются."""
    meta = parse_mp4_metadata(file_path)
    if not {"duration", "width", "height"} <= meta.keys():
        probe = _ffprobe_video_metadata(file_path)
        for key in ("duration", "width", "height"):
            if key not in meta and probe.get(key):
                meta[key] = probe[key]
    return meta


def make_video_thumbnail(file_path) -> bytes | None:
    """JPEG-обложка (первый кадр, до 320 px по ширине) через ffmpeg; None - нет ffmpeg/кадра."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    try:
        result = subprocess.run(
            [
                exe, "-v", "error", "-i", str(file_path),
                "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-",
            ],
            capture_output=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    data = result.stdout
    # Telegram требует JPEG не больше 200 КБ.
    if result.returncode != 0 or not data or len(data) > 200 * 1024:
        return None
    return data


# Сигнатуры аудиоконтейнеров по первым байтам: ID3-тег (mp3), кадр MPEG (mp3),
# ftyp (m4a/mp4-аудио), OggS (opus/ogg), fLaC, ADTS-кадр (aac).
def detect_audio_container(file_path) -> str | None:
    """Аудиоконтейнер по содержимому файла: mp3, m4a, ogg, opus, flac, aac; None - не аудио."""
    try:
        with open(file_path, 'rb') as f:
            header = f.read(4096)
    except Exception:
        return None
    if not header:
        return None
    if header[:3] == b'ID3':
        return 'mp3'
    if header[:4] == b'fLaC':
        return 'flac'
    if header[:4] == b'OggS':
        return 'opus' if b'OpusHead' in header else 'ogg'
    if len(header) >= 12 and header[4:8] == b'ftyp':
        return 'm4a'
    # Кадр MPEG audio: 11 единичных бит синхрослова.
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        # Слой 0 (биты 2-1) - это ADTS/AAC, у MPEG audio слои 1-3.
        return 'aac' if (header[1] & 0x06) == 0 else 'mp3'
    return None


def _is_forbidden_ip(ip) -> bool:
    """Адрес, закрытый для скачивания: приватная, служебная или локальная сеть."""
    return (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
    )


# 198.18.0.0/15 (benchmark) - диапазон FakeIP: прозрачный прокси (например,
# маршрутизатор с fake-ip DNS) отвечает таким адресом вместо настоящего и сам
# соединяется по имени хоста. Строго закрытый фильтр отклонял бы такие хосты,
# поэтому для сетей за таким прокси есть SSRF_ALLOW_FAKEIP=1 (по умолчанию выключено).
FAKEIP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_fakeip_answer(ips) -> bool:
    """DNS-ответ целиком лежит в FakeIP: имя резолвилось через прокси, а не в реальную сеть.

    Работает только при SSRF_ALLOW_FAKEIP=1 и лишь если В КАЖДОЙ записи ответа -
    FakeIP. Смешанный ответ (FakeIP + что-то ещё) и IP-литерал из этого диапазона
    в URL остаются запрещёнными: так внутренний адрес не спрятать.
    """
    return (
        SSRF_ALLOW_FAKEIP
        and bool(ips)
        and all(ipaddress.ip_address(a) in FAKEIP_NET for a in ips)
    )


def _resolve_host(host: str) -> list[str]:
    """Все IP хоста (IPv4 и IPv6). Вынесено отдельно, чтобы тесты подменяли резолвер."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def is_safe_video_url(url) -> bool:
    """video_url приходит из сторонних API — разрешаем только прямые http(s)-ссылки.

    Приватные, loopback- и link-local-адреса запрещены (SSRF). Хост резолвится:
    адрес запрещён, если ХОТЯ БЫ один из IP хоста закрытый (IPv4 и IPv6, включая
    IPv4-mapped IPv6). Ответ целиком из диапазона FakeIP допустим только при
    SSRF_ALLOW_FAKEIP=1 (сеть за прозрачным прокси). Остаточный риск: между этой проверкой и запросом DNS-ответ
    может измениться (DNS rebinding); соединение не закреплено за проверенным IP.
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    if hostname:
        # Хост с точкой на конце — тот же адрес ("192.168.1.1." == "192.168.1.1").
        host = hostname.rstrip(".")
        if host == "localhost" or host.endswith(".localhost"):
            return False
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            # Компактные IPv4-литералы ("127.1", "2130706433", "0x7f000001")
            # ipaddress не понимает, а inet_aton разбирает их в 4 байта.
            try:
                ip = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host)))
            except (OSError, ValueError):
                # Обычное DNS-имя. Неразрешающийся хост запрещаем: скачивание с
                # него всё равно невозможно, а fail-closed не открывает дыру.
                try:
                    addresses = _resolve_host(host)
                except (OSError, ValueError):
                    return False
                if _is_fakeip_answer(addresses):
                    return True
                return bool(addresses) and not any(_is_forbidden_ip(ipaddress.ip_address(a)) for a in addresses)
        return not _is_forbidden_ip(ip)
    return True


URL_RE = re.compile(r"https?://[^\s<>\"\]]+", re.IGNORECASE)


def extract_url(text) -> str | None:
    """Первый http(s)-URL из текста сообщения (до пробела или угловой скобки).

    Подпись после ссылки («ссылка 🎵 оригинальный звук - …») игнорируется.
    """
    if not text or not isinstance(text, str):
        return None
    match = URL_RE.search(text)
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?)>")


def cleanup_old_files(max_age_minutes: int = 5):
    try:
        now = time.time()
        cutoff = now - max_age_minutes * 60
        deleted = 0
        # До v0.4.3 temp_videos был относителен cwd запуска: подчищаем и старый.
        directories = {Path(TEMP_DIR), Path.cwd() / "temp_videos"}
        # mp3/m4a/ogg/flac/aac - музыка из музыкальных сервисов, не только видео.
        patterns = ("*.mp4", "*.webm", "*.mkv", "*.mp3", "*.m4a", "*.ogg", "*.opus", "*.flac", "*.aac")
        for directory in directories:
            for pattern in patterns:
                for fp in directory.glob(pattern):
                    try:
                        if fp.stat().st_mtime < cutoff:
                            fp.unlink()
                            deleted += 1
                    except Exception as e:
                        logger.error(f"Error deleting {fp}: {e}")
        if deleted:
            logger.info(f"Cleaned {deleted} old files")
    except Exception as e:
        logger.error(f"Cleanup error: {e}")
