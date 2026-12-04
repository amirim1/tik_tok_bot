import logging

import yt_dlp

from src.config import DOWNLOAD_TIMEOUT, MAX_DOWNLOAD_RETRIES, MAX_FILE_SIZE
from src.downloaders.base import BaseDownloader, MediaUnavailable, remaining_seconds

logger = logging.getLogger(__name__)

# Контейнеры, которые бот умеет отправить как видео/аудио (проверяются ещё раз
# по содержимому файла в utils.detect_video_container/detect_audio_container).
VIDEO_EXTS = ('mp4', 'mov', 'webm', 'mkv')
AUDIO_EXTS = ('m4a', 'mp3', 'opus', 'ogg', 'webm', 'flac', 'aac')

PLAYLIST_MESSAGE = (
    "Это плейлист или альбом целиком. Пришли ссылку на отдельный трек - "
    "так бот отправит файл в чат."
)


class YtDlpDownloader(BaseDownloader):
    def __init__(self, media_type: str = "video"):
        self.media_type = media_type
        if media_type == "audio":
            # bestaudio без merge_output_format: склеивать нечего, нужен один
            # аудиопоток. m4a впереди mp3 - его Telegram показывает с обложкой
            # и корректной длительностью без перекодирования.
            self._opts = {
                'format': f'bestaudio[filesize<{MAX_FILE_SIZE}]/bestaudio/best',
                'format_sort': ['proto:https', 'ext:m4a:mp3:opus'],
            }
        else:
            # Только одиночные (muxed) форматы: бот скачивает один прямой URL,
            # поэтому split-форматы (bestvideo+bestaudio) дали бы видео без звука.
            self._opts = {
                'format': f'b[filesize<{MAX_FILE_SIZE}]/b',
                'format_sort': ['proto:https', 'ext:mp4:m4a'],
                # Если yt-dlp пришлось склеивать потоки, результат - mp4, а не webm/mkv.
                'merge_output_format': 'mp4',
            }
        # Ограничиваем сетевые ожидания: без этого yt-dlp повторяет запрос
        # по умолчанию (10 retries, extractor_retries=3) без общего таймаута.
        self._opts.update({
            'socket_timeout': DOWNLOAD_TIMEOUT,
            'retries': MAX_DOWNLOAD_RETRIES,
            'extractor_retries': MAX_DOWNLOAD_RETRIES,
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'no_color': True,
        })

    def get_media(self, url: str, deadline: float | None = None) -> dict | None:
        # Сокет-таймаут не длиннее остатка до дедлайна: последняя попытка не
        # уходит за общий лимит. Общего таймаута на extract_info в yt-dlp нет.
        # Остаток считаем до try: TimeoutError не должен гаситься как ошибка yt-dlp.
        remaining = remaining_seconds(deadline)
        opts = dict(self._opts)
        if remaining is not None:
            opts['socket_timeout'] = min(DOWNLOAD_TIMEOUT, remaining)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)

            if not info:
                logger.warning(f"yt-dlp returned no info for: {url}")
                return None

            if info.get('entries') is not None and not info.get('url'):
                # Плейлист/альбом: бот отправляет один файл, а не пачку.
                logger.info(f"yt-dlp returned a playlist for: {url}")
                raise MediaUnavailable(PLAYLIST_MESSAGE)

            if info.get('url'):
                media_url = info['url']
            elif info.get('formats'):
                media_url = self._pick_format(info['formats'])
                if not media_url:
                    logger.warning(f"No downloadable URL found for: {url}")
                    return None
            else:
                logger.warning(f"No downloadable URL found for: {url}")
                return None

            result = {
                "media_url": media_url,
                "media_type": self.media_type,
                "author": info.get('uploader') or info.get('channel') or info.get('creator') or "Unknown",
                "description": info.get('description') or info.get('title') or "",
                # Some CDNs (notably TikTok) require the cookies and browser
                # headers collected during extraction to authorize the media URL.
                "http_headers": info.get('http_headers') or {},
                "cookies": {cookie.name: cookie.value for cookie in ydl.cookiejar},
            }
            if self.media_type == "audio":
                result.update({
                    "title": info.get('track') or info.get('title') or "",
                    "performer": (
                        info.get('artist') or info.get('creator') or info.get('uploader') or "Unknown"
                    ),
                    "duration": int(info['duration']) if info.get('duration') else None,
                })
            return result

        except MediaUnavailable:
            raise
        except yt_dlp.utils.DownloadError as e:
            logger.warning(f"yt-dlp error for {url}: {e}")
        except Exception as e:
            logger.error(f"yt-dlp unexpected error: {e}", exc_info=True)
        return None

    def _pick_format(self, formats: list) -> str | None:
        """Самый крупный подходящий поток. Для видео - только видеоконтейнеры,
        для аудио - только аудиокодек (иначе прилетит видео без звука или наоборот)."""
        if self.media_type == "audio":
            candidates = [
                f for f in formats
                if f.get('url') and f.get('ext') in AUDIO_EXTS and f.get('acodec') not in (None, 'none')
            ]
        else:
            candidates = [
                f for f in formats
                if f.get('url') and f.get('ext') in VIDEO_EXTS and f.get('vcodec') not in (None, 'none')
            ]
        if not candidates:
            candidates = [f for f in formats if f.get('url')]
        if not candidates:
            return None
        best = max(candidates, key=lambda f: f.get('filesize') or f.get('filesize_approx') or 0)
        return best['url']

    def close(self):
        pass
