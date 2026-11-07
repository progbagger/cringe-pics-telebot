import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from itertools import count
from typing import Any

import aiohttp

from cringe_pics_telebot.repositories.media_storage.models import (
    DestinationExistsError as YandexDestinationExistsError,
)
from cringe_pics_telebot.repositories.media_storage.models import (
    DownloadedFile,
    Image,
)
from cringe_pics_telebot.repositories.media_storage.models import (
    DownloadTooLargeError as YandexDownloadTooLargeError,
)
from cringe_pics_telebot.repositories.media_storage.models import (
    StorageOperationFailedError as YandexOperationFailedError,
)


class YandexS3Client:
    """Клиент для загрузки файлов с Яндекс.Диска"""

    _session: aiohttp.ClientSession

    YANDEX_DISK_API_BASE_URL = "https://cloud-api.yandex.net/v1/disk/"
    YANDEX_DISK_DOWNLOAD_BASE_URL = "https://downloader.dst.yandex.ru/disk/"

    def __init__(self, token: str, *, api_base_url: str | None = None, fetch_size: int = 1_000) -> None:
        """Создаёт клиент с заданным токеном приложения.

        Args:
            token (str): Токен приложения
        """

        self._token = token
        self._api_base_url = api_base_url or self.YANDEX_DISK_API_BASE_URL

        self.fetch_size = fetch_size

    async def __aenter__(self) -> YandexS3Client:
        async with AsyncExitStack() as stack:
            self._session = await stack.enter_async_context(
                aiohttp.ClientSession(
                    raise_for_status=True,
                    headers={"Authorization": f"OAuth {self._token}"},
                    timeout=aiohttp.ClientTimeout(total=60),
                )
            )
            self._exit_stack = stack.pop_all()

        self._download_session: aiohttp.ClientSession | None = None

        return self

    async def __aexit__(self, *args: Any, **kwargs: Any) -> None:
        await self._exit_stack.__aexit__(*args, **kwargs)

    async def get_namespace(self) -> str:
        async with self._session.get(
            self._create_url("/resources", base_url=self._api_base_url),
            params={"path": "app:/", "fields": "resource_id"},
        ) as response:
            resource_id = (await response.json()).get("resource_id")
        if not isinstance(resource_id, str) or not resource_id:
            raise YandexOperationFailedError("Yandex application root has no resource_id")

        return f"yandex:{hashlib.sha256(resource_id.encode()).hexdigest()}"

    @classmethod
    def _create_url(cls, path: str, *, base_url: str | None = None) -> str:
        """Создаёт URL для обращения в API Яндекс.Диска.

        Args:
            path (str): Конечный путь, который нужно присоединить к базовому пути API Яндекс.Диска
            base_url (str | None, optional): Если базовый путь другой (например, при скачивании объекта).

        Returns:
            str: Полный путь для обращения в API Яндекс.Диска
        """

        return f"{(base_url or cls.YANDEX_DISK_API_BASE_URL).rstrip('/')}/{path.lstrip('/')}"

    @staticmethod
    def _get_path_with_app(path: str) -> str:
        """Делает путь к объекту пригодным для папки приложения.

        Args:
            path (str): Путь к объекту на диске

        Returns:
            str: Путь с префиксом `app:/`
        """

        return f"app:/{path.lstrip('/')}"

    async def list_dir(self, path: str = "/") -> AsyncGenerator[Image]:
        """Перечисляет изображения в папке по указанному пути.

        Args:
            path (str, optional): Путь до папки. Defaults to "/".

        Returns:
            AsyncGenerator[Image]: Асинхронный генератор изображений в папке
        """

        for i in count(0, self.fetch_size):
            async with self._session.get(
                self._create_url("/resources", base_url=self._api_base_url),
                params={
                    "path": self._get_path_with_app(path or ""),
                    "limit": self.fetch_size,
                    "offset": i,
                },
            ) as response:
                items_count = 0
                j = await response.json()
                for item in j["_embedded"]["items"]:
                    image_path: str = item["path"]

                    # возвращаются пути вида
                    # disk:/Приложения/Название приложения/путь
                    # нас же интересует только путь, поэтому убираем префикс
                    image_path = image_path.split("/", 3)[-1]

                    try:
                        mime_type: str | None = item["mime_type"]
                    except KeyError:
                        mime_type = None

                    if mime_type is not None and mime_type.startswith(("image/", "video/")):
                        modified_at = datetime.fromisoformat(item["modified"])
                        yield Image(
                            name=image_path.split("/", 4)[-1],
                            mime_type=mime_type,
                            path=image_path,
                            source_revision=resource_revision(item),
                            size=item["size"],
                            modified_at=modified_at,
                            content_sha256=content_sha256(item.get("sha256")),
                        )

                    items_count += 1

            if items_count < self.fetch_size:
                break

    async def get_download_url(self, path: str, dir: str | None = None) -> str:
        """Получает временную ссылку для скачивания файла.

        Args:
            path (str): Путь к файлу, ссылку на который нужно получить
            dir (str | None, optional): Если путь неполный, можно присоединить к нему папку, указав этот параметр

        Returns:
            str: Временная ссылка для скачивания файла
        """

        if dir is not None:
            path = f"{dir.lstrip('/')}/{path.lstrip('/')}"

        async with self._session.get(
            self._create_url("/resources/download", base_url=self._api_base_url),
            params={"path": self._get_path_with_app(path), "fields": "href"},
        ) as response:
            return (await response.json())["href"]

    async def download_file(
        self,
        *,
        path: str,
        max_bytes: int,
        timeout: timedelta,
        expected_revision: str | None = None,
    ) -> DownloadedFile:
        if max_bytes <= 0:
            raise ValueError("Yandex download byte limit must be positive")
        if timeout.total_seconds() <= 0:
            raise ValueError("Yandex download timeout must be positive")

        async with asyncio.timeout(timeout.total_seconds()):
            if expected_revision is not None:
                await self._check_revision(path, expected_revision)
            url = await self.get_download_url(path)
            if self._download_session is None:
                self._download_session = await self._exit_stack.enter_async_context(
                    aiohttp.ClientSession(raise_for_status=True)
                )

            async with self._download_session.get(url) as response:
                if response.content_length is not None and response.content_length > max_bytes:
                    raise YandexDownloadTooLargeError(
                        f"Yandex download exceeds byte limit: {response.content_length} > {max_bytes}"
                    )

                content = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(content) + len(chunk) > max_bytes:
                        raise YandexDownloadTooLargeError(
                            f"Yandex download exceeds byte limit while streaming: > {max_bytes}"
                        )
                    content.extend(chunk)

                if expected_revision is not None:
                    await self._check_revision(path, expected_revision)
                return DownloadedFile(
                    content=bytes(content),
                    content_type=response.headers.get("Content-Type"),
                )

    async def _check_revision(self, path: str, expected_revision: str) -> None:
        async with self._session.get(
            self._create_url("/resources", base_url=self._api_base_url),
            params={"path": self._get_path_with_app(path), "fields": "sha256,md5,size,modified"},
        ) as response:
            revision = resource_revision(await response.json())
        if revision != expected_revision:
            raise YandexOperationFailedError("Media source changed during download")

    async def create_directory(self, path: str) -> None:
        async with self._session.put(
            self._create_url("/resources", base_url=self._api_base_url),
            params={"path": self._get_path_with_app(path)},
            raise_for_status=False,
        ) as response:
            if response.status in {201, 409}:
                return

            response.raise_for_status()
            raise YandexOperationFailedError(f"Yandex directory creation returned status {response.status}")

    async def move_resource(
        self,
        *,
        source_path: str,
        destination_path: str,
        expected_revision: str | None = None,
        operation_timeout: timedelta = timedelta(minutes=1),
        poll_interval: float = 0.5,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if operation_timeout.total_seconds() <= 0:
            raise ValueError("Yandex move operation timeout must be positive")
        if poll_interval < 0:
            raise ValueError("Yandex move poll interval must not be negative")

        if expected_revision is not None:
            await self._check_revision(source_path, expected_revision)

        async with self._session.post(
            self._create_url("/resources/move", base_url=self._api_base_url),
            params={
                "from": self._get_path_with_app(source_path),
                "path": self._get_path_with_app(destination_path),
                "overwrite": "false",
            },
            raise_for_status=False,
        ) as response:
            if response.status == 201:
                return
            if response.status == 409:
                raise YandexDestinationExistsError(destination_path)
            if response.status != 202:
                response.raise_for_status()
                raise YandexOperationFailedError(f"Yandex move returned status {response.status}")

            operation_url = (await response.json())["href"]

        async with asyncio.timeout(operation_timeout.total_seconds()):
            await self._wait_for_operation(
                operation_url,
                poll_interval=poll_interval,
                sleep=sleep,
            )

    async def _wait_for_operation(
        self,
        operation_url: str,
        *,
        poll_interval: float,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        while True:
            async with self._session.get(operation_url) as response:
                payload = await response.json()

            status = payload.get("status")
            if status == "success":
                return
            if status == "failed":
                raise YandexOperationFailedError("Yandex move operation failed")
            if status != "in-progress":
                raise YandexOperationFailedError("Yandex move operation returned unknown status")

            await sleep(poll_interval)


def resource_revision(resource: dict[str, Any]) -> str:
    for algorithm in ("sha256", "md5"):
        if digest := resource.get(algorithm):
            return f"{algorithm}:{str(digest).casefold()}"

    metadata = {
        "modified": resource.get("modified"),
        "size": resource.get("size"),
    }
    if None in metadata.values():
        raise ValueError("Yandex resource has no hash or complete size/modified metadata")

    payload = json.dumps(metadata, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return f"metadata-sha256:{hashlib.sha256(payload.encode()).hexdigest()}"


def content_sha256(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdefABCDEF" for char in value):
        return value.lower()
    return None
