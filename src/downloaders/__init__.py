import logging

from src.downloaders.base import BaseDownloader
from src.downloaders.tiktok import TikTokDownloader
from src.downloaders.yandex_music import YandexMusicDownloader
from src.downloaders.ytdlp import YtDlpDownloader
from src.utils import SERVICE_DOMAINS, match_service

logger = logging.getLogger(__name__)

_tiktok = TikTokDownloader()
_ytdlp_video = YtDlpDownloader()
_ytdlp_audio = YtDlpDownloader(media_type="audio")
_yandex_music = YandexMusicDownloader()

_DOWNLOADERS: dict[str, BaseDownloader] = {
    "tiktok": _tiktok,
    "instagram": _ytdlp_video,
    "youtube": _ytdlp_video,
    "twitter": _ytdlp_video,
    "reddit": _ytdlp_video,
    "facebook": _ytdlp_video,
    "pinterest": _ytdlp_video,
    "vimeo": _ytdlp_video,
    "vk": _ytdlp_video,
    # Музыка: тот же yt-dlp, но в аудиоформате (bestaudio) - видео не тянем.
    "youtube_music": _ytdlp_audio,
    "soundcloud": _ytdlp_audio,
    "bandcamp": _ytdlp_audio,
    "audius": _ytdlp_audio,
    "mixcloud": _ytdlp_audio,
    "yandex_music": _yandex_music,
}

# Сервисы, которые распознаны, но скачать нечем: бот отвечает понятной причиной
# вместо «не удалось получить видео».
UNSUPPORTED_SERVICES: dict[str, str] = {
    "vk_audio": (
        "Музыку из ВКонтакте бот не скачивает: сервис отдаёт её только по токену "
        "аккаунта, публичного API для этого нет.\n\n"
        "Пришли ссылку на видео (vk.com/video...) - его бот скачает."
    ),
}

SERVICE_DOWNLOADERS: list[tuple[str, BaseDownloader, list[str]]] = [
    (name, _DOWNLOADERS[name], domains) for name, domains in SERVICE_DOMAINS.items()
]


def detect_service(url: str) -> str | None:
    return match_service(url)


def get_downloader(url: str):
    name = match_service(url)
    if name and name in _DOWNLOADERS:
        logger.info(f"Matched: {name}")
        return _DOWNLOADERS[name], name
    if name:
        logger.info(f"Matched but unsupported: {name}")
    return None, None


def unsupported_reason(url: str) -> str | None:
    """Причина отказа для распознанного, но неподдерживаемого сервиса."""
    return UNSUPPORTED_SERVICES.get(match_service(url) or "")


def close_all():
    # Несколько сервисов делят один экземпляр yt-dlp - закрываем каждый один раз.
    for downloader in {id(d): d for d in _DOWNLOADERS.values()}.values():
        downloader.close()
