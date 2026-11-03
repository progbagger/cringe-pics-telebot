import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from .connection import StorageFactory


@dataclass(frozen=True, slots=True)
class MediaStorageSettings:
    token: str = field(repr=False)
    api_base_url: str | None = None
    provider: str = "yandex"


def load_media_storage_settings(environ: Mapping[str, str] | None = None) -> MediaStorageSettings:
    env = os.environ if environ is None else environ
    if env.get("MEDIA_STORAGE_PROVIDER", "yandex") != "yandex":
        raise ValueError("MEDIA_STORAGE_PROVIDER must be yandex")
    token = env.get("YANDEX_DISK_TOKEN")
    if not token:
        raise ValueError("YANDEX_DISK_TOKEN is required for yandex media storage")

    return MediaStorageSettings(token=token, api_base_url=env.get("YANDEX_DISK_API_BASE_URL"))


def storage_factory(settings: MediaStorageSettings) -> StorageFactory:
    from cringe_pics_telebot.repositories.yandex.yandex import YandexS3Client

    return lambda: YandexS3Client(settings.token, api_base_url=settings.api_base_url)
