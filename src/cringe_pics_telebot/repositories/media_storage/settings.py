import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from cringe_pics_telebot.repositories.s3.client import S3Storage
from cringe_pics_telebot.repositories.s3.settings import S3Settings, load_s3_settings
from cringe_pics_telebot.repositories.yandex.yandex import YandexS3Client

from .connection import StorageFactory


@dataclass(frozen=True, slots=True)
class YandexSettings:
    token: str = field(repr=False)
    api_base_url: str | None = None
    provider: Literal["yandex"] = field(default="yandex", init=False)


type MediaStorageSettings = YandexSettings | S3Settings


def load_media_storage_settings(environ: Mapping[str, str] | None = None) -> MediaStorageSettings:
    env = os.environ if environ is None else environ
    provider = env.get("MEDIA_STORAGE_PROVIDER", "yandex")
    match provider:
        case "s3":
            return load_s3_settings(env)
        case "yandex":
            token = env.get("YANDEX_DISK_TOKEN")
            if not token:
                raise ValueError("YANDEX_DISK_TOKEN is required for yandex media storage")

            return YandexSettings(token=token, api_base_url=env.get("YANDEX_DISK_API_BASE_URL"))
        case _:
            raise ValueError("MEDIA_STORAGE_PROVIDER must be yandex or s3")


def storage_factory(settings: MediaStorageSettings) -> StorageFactory:
    match settings:
        case S3Settings():
            return lambda: S3Storage(settings)
        case YandexSettings():
            return lambda: YandexS3Client(settings.token, api_base_url=settings.api_base_url)
