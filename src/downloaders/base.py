import time
from abc import ABC, abstractmethod

# Попытку не начинаем, если до дедлайна осталось меньше: запрос всё равно не успеет.
MIN_ATTEMPT_SECONDS = 5


def remaining_seconds(deadline: float | None) -> float | None:
    """Остаток до дедлайна (time.monotonic) или None, если дедлайн не задан.
    TimeoutError - начинать попытку уже поздно."""
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining < MIN_ATTEMPT_SECONDS:
        raise TimeoutError("get_media deadline exceeded")
    return remaining


class MediaUnavailable(Exception):
    """Сервис распознан, но файл получить нельзя. Текст показывается пользователю
    как есть - в нём причина (нужен токен, ссылка на альбом вместо трека и т.п.)."""


class BaseDownloader(ABC):
    @abstractmethod
    def get_media(self, url: str, deadline: float | None = None) -> dict | None:
        """Прямая ссылка на медиафайл и метаданные для отправки.

        deadline - общий дедлайн (time.monotonic) на все попытки; TimeoutError, если
        время вышло. Ключи результата: media_url, media_type ("video"/"audio"),
        author, description, http_headers, cookies; для аудио ещё title, performer,
        duration; is_preview=True, если сервис отдал только фрагмент трека.
        """
        ...

    def close(self):  # noqa: B027 - опциональный метод
        pass
