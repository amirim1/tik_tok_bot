import hashlib
import logging
import re
from urllib.parse import urlparse

import requests

from src.config import DOWNLOAD_TIMEOUT, YANDEX_MUSIC_TOKEN
from src.downloaders.base import BaseDownloader, MediaUnavailable, remaining_seconds

logger = logging.getLogger(__name__)

API_BASE = "https://api.music.yandex.net"
# Секрет из клиента Яндекс Музыки: ключ для mp3-ссылки = md5(это + путь[1:] + подпись).
DOWNLOAD_KEY_SALT = "XGRlBW9FXlekgbPrRHuSiA"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

ALBUM_MESSAGE = (
    "Это ссылка на альбом или плейлист. Открой трек и пришли ссылку вида "
    "music.yandex.ru/album/<альбом>/track/<трек>."
)
PREVIEW_MESSAGE = (
    "Яндекс Музыка отдаёт этот трек только 30-секундным фрагментом: для полного "
    "трека нужен токен аккаунта. Добавь YANDEX_MUSIC_TOKEN в .env на телефоне."
)
NO_TOKEN_HINT = " (полный трек - с токеном YANDEX_MUSIC_TOKEN)"


class YandexMusicDownloader(BaseDownloader):
    """Треки Яндекс Музыки.

    Без токена публичный API отдаёт только 30-секундный превью (поле preview=true
    в download-info), поэтому такой файл помечается is_preview и пользователь
    получает честное предупреждение. С токеном аккаунта - полный трек.
    """

    def __init__(self, token: str | None = None):
        self.token = (token if token is not None else YANDEX_MUSIC_TOKEN) or None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        if self.token:
            self.session.headers["Authorization"] = f"OAuth {self.token}"

    def get_media(self, url: str, deadline: float | None = None) -> dict | None:
        remaining = remaining_seconds(deadline)
        timeout = min(DOWNLOAD_TIMEOUT, remaining) if remaining is not None else DOWNLOAD_TIMEOUT
        track_id, album_id = self._parse_track_url(url)
        if track_id is None:
            raise MediaUnavailable(ALBUM_MESSAGE)

        try:
            track = self._get_track(track_id, timeout)
            if not track:
                return None
            info = self._get_download_info(track_id, timeout)
            if not info:
                return None
            media_url = self._build_mp3_url(info, timeout)
            if not media_url:
                return None
        except MediaUnavailable:
            raise
        except requests.exceptions.RequestException as e:
            logger.warning(f"Yandex Music request failed for {url}: {e}")
            return None
        except (KeyError, TypeError, ValueError) as e:
            logger.warning(f"Yandex Music unexpected payload for {url}: {e}")
            return None

        artists = [a.get("name") for a in track.get("artists") or [] if a.get("name")]
        albums = track.get("albums") or [{}]
        cover = albums[0].get("coverUri")
        return {
            "media_url": media_url,
            "media_type": "audio",
            "author": ", ".join(artists) or "Unknown",
            "performer": ", ".join(artists) or "Unknown",
            "title": track.get("title") or "",
            "description": f"{', '.join(artists)} - {track.get('title') or ''}".strip(" -"),
            "duration": (track.get("durationMs") or 0) // 1000 or None,
            "thumbnail": self._cover_url(cover),
            "is_preview": bool(info.get("preview")),
            "http_headers": {"User-Agent": USER_AGENT},
            "cookies": {},
        }

    @staticmethod
    def _parse_track_url(url: str) -> tuple[str | None, str | None]:
        """(track_id, album_id) из /album/<a>/track/<t>; для альбома track_id = None."""
        parsed = urlparse(url if "://" in url else "https://" + url)
        match = re.search(r"/album/(\d+)/track/(\d+)", parsed.path)
        if match:
            return match.group(2), match.group(1)
        return None, None

    @staticmethod
    def _cover_url(cover_uri: str | None) -> str | None:
        if not cover_uri:
            return None
        uri = cover_uri.replace("%%", "400x400")
        return uri if uri.startswith("http") else f"https://{uri}"

    def _get_track(self, track_id: str, timeout: float) -> dict | None:
        r = self.session.get(f"{API_BASE}/tracks/{track_id}", timeout=timeout)
        r.raise_for_status()
        result = r.json().get("result") or []
        if not result:
            logger.warning(f"Yandex Music returned no track {track_id}")
            return None
        return result[0]

    def _get_download_info(self, track_id: str, timeout: float) -> dict | None:
        r = self.session.get(f"{API_BASE}/tracks/{track_id}/download-info", timeout=timeout)
        r.raise_for_status()
        result = r.json().get("result") or []
        if not result:
            logger.warning(f"Yandex Music returned no download-info for {track_id}")
            return None
        # Без токена сервис может не отдать ни одного варианта - это и есть
        # «полный трек недоступен», а не сетевая ошибка.
        mp3 = [i for i in result if i.get("codec") == "mp3"] or result
        return mp3[0]

    def _build_mp3_url(self, info: dict, timeout: float) -> str | None:
        """downloadInfoUrl отдаёт XML с host/path/ts/s; из них собирается прямая ссылка."""
        info_url = info.get("downloadInfoUrl")
        if not info_url:
            return None
        r = self.session.get(info_url, timeout=timeout)
        r.raise_for_status()
        xml = r.text
        host = self._xml_field(xml, "host")
        path = self._xml_field(xml, "path")
        signature = self._xml_field(xml, "s")
        timestamp = self._xml_field(xml, "ts")
        if not all((host, path, signature, timestamp)):
            logger.warning("Yandex Music download-info XML is incomplete")
            return None
        key = hashlib.md5((DOWNLOAD_KEY_SALT + path[1:] + signature).encode()).hexdigest()
        return f"https://{host}/get-mp3/{key}/{timestamp}{path}"

    @staticmethod
    def _xml_field(xml: str, tag: str) -> str | None:
        match = re.search(rf"<{tag}>(.*?)</{tag}>", xml)
        return match.group(1) if match else None

    def close(self):
        self.session.close()
