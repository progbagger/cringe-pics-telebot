import argparse
import asyncio
import base64
from datetime import UTC, datetime
from functools import cache
from hashlib import sha256
from io import BytesIO
from typing import Any

from aiohttp import web
from PIL import Image as PillowImage


@cache
def _default_media_bytes(name: str) -> bytes:
    seed = sha256(name.encode()).digest()
    pixels = bytearray()
    for index in range(32 * 32):
        pixels.extend(sha256(seed + index.to_bytes(2, "big")).digest()[:3])

    image = PillowImage.frombytes("RGB", (32, 32), bytes(pixels))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class FakeYandex:
    def __init__(self) -> None:
        self._requests: list[dict[str, Any]] = []
        self._directory_overrides: dict[str, list[dict[str, Any]]] = {}
        self._failed_directories: set[str] = set()
        self._downloads: dict[str, dict[str, Any]] = {}
        self._download_barriers: dict[str, asyncio.Event] = {}
        self._download_condition = asyncio.Condition()
        self._url_barriers: dict[str, asyncio.Event] = {}
        self._active_urls = 0
        self._max_active_urls = 0
        self._root_resource_id = "functional-root"

    async def healthcheck(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def list_requests(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "result": self._requests})

    async def reset(self, request: web.Request) -> web.Response:
        for barrier in self._download_barriers.values():
            barrier.set()
        self._download_barriers.clear()
        for barrier in self._url_barriers.values():
            barrier.set()
        self._url_barriers.clear()
        async with self._download_condition:
            await self._download_condition.wait_for(lambda: self._active_urls == 0)
        self._max_active_urls = 0
        self._requests.clear()
        self._directory_overrides.clear()
        self._failed_directories.clear()
        self._downloads.clear()
        self._root_resource_id = "functional-root"
        return web.json_response({"ok": True})

    async def configure_source(self, request: web.Request) -> web.Response:
        self._root_resource_id = (await request.json())["resource_id"]
        return web.json_response({"ok": True})

    async def configure_directory(self, request: web.Request) -> web.Response:
        payload = await request.json()
        directory = str(payload["directory"]).strip("/")
        if payload.get("fail", False):
            self._failed_directories.add(directory)
            self._directory_overrides.pop(directory, None)
        else:
            self._failed_directories.discard(directory)
            self._directory_overrides[directory] = list(payload.get("images", []))
        return web.json_response({"ok": True})

    async def directory_state(self, request: web.Request) -> web.Response:
        directory = request.query["directory"].strip("/")
        return web.json_response({"ok": True, "result": self._directory_overrides.get(directory, [])})

    async def configure_download(self, request: web.Request) -> web.Response:
        payload = await request.json()
        name = str(payload["name"])
        self._downloads[name] = payload
        barrier = self._download_barriers.setdefault(name, asyncio.Event())
        if payload.get("block", False):
            barrier.clear()
        else:
            barrier.set()

        return web.json_response({"ok": True})

    async def release_download(self, request: web.Request) -> web.Response:
        name = (await request.json())["name"]
        self._download_barriers[name].set()
        return web.json_response({"ok": True})

    async def wait_for_download(self, request: web.Request) -> web.Response:
        name = request.query["name"]
        async with asyncio.timeout(10), self._download_condition:
            await self._download_condition.wait_for(
                lambda: any(item["method"] == "download" and item["path"] == name for item in self._requests)
            )

        return web.json_response({"ok": True})

    async def resources(self, request: web.Request) -> web.Response:
        params = dict(request.query)
        if params.get("fields") == "resource_id":
            self._requests.append({"method": "resources/root", "params": params})
            return web.json_response({"resource_id": self._root_resource_id})
        if params.get("fields") == "sha256,md5,size,modified":
            self._requests.append({"method": "resources/metadata", "params": params})
            path = params["path"].removeprefix("app:/")
            directory, name = path.rsplit("/", 1)
            images = self._directory_overrides.get(directory, [{"name": name}])
            image = next((image for image in images if image["name"] == name), None)
            if image is None:
                raise web.HTTPNotFound()
            return web.json_response(self._resource(directory, image))
        self._requests.append({"method": "resources", "params": params})

        directory = params.get("path", "app:/functional").removeprefix("app:/").strip("/")
        if directory in self._failed_directories:
            raise web.HTTPServiceUnavailable(text="Functional Yandex listing failure")
        if directory in self._directory_overrides:
            items = [self._resource(directory, image) for image in self._directory_overrides[directory]]
        elif directory == "empty":
            items = []
        else:
            image_names = ["image.png", "second.png"] if directory == "day" else ["image.png"]
            items = [self._resource(directory, {"name": image_name}) for image_name in image_names]

        return web.json_response({"_embedded": {"items": items}})

    async def create_directory(self, request: web.Request) -> web.Response:
        params = dict(request.query)
        self._requests.append({"method": "resources/create", "params": params})
        directory = params["path"].removeprefix("app:/").strip("/")
        if directory in self._directory_overrides:
            return web.json_response({"error": "DiskPathPointsToExistentDirectoryError"}, status=409)

        self._directory_overrides[directory] = []
        return web.json_response({"path": params["path"]}, status=201)

    async def move_resource(self, request: web.Request) -> web.Response:
        params = dict(request.query)
        self._requests.append({"method": "resources/move", "params": params})

        source_path = params["from"].removeprefix("app:/").strip("/")
        destination_path = params["path"].removeprefix("app:/").strip("/")
        source_directory, source_name = source_path.rsplit("/", maxsplit=1)
        destination_directory, destination_name = destination_path.rsplit("/", maxsplit=1)
        source_images = self._directory_overrides.get(source_directory)
        if source_images is None:
            raise web.HTTPNotFound(text="Functional Yandex source directory not found")

        source_index = next(
            (index for index, image in enumerate(source_images) if str(image["name"]) == source_name),
            None,
        )
        if source_index is None:
            raise web.HTTPNotFound(text="Functional Yandex source resource not found")

        source_image = source_images[source_index]
        if move_status := source_image.get("move_status"):
            return web.json_response({"error": "FunctionalMoveFailure"}, status=int(move_status))

        destination_images = self._directory_overrides.setdefault(destination_directory, [])
        if any(str(image["name"]) == destination_name for image in destination_images):
            return web.json_response({"error": "DiskResourceAlreadyExistsError"}, status=409)

        moved_image = dict(source_image)
        moved_image["name"] = destination_name
        destination_images.append(moved_image)
        source_images.pop(source_index)
        return web.json_response({"path": params["path"]}, status=201)

    @staticmethod
    def _resource(directory: str, image: dict[str, Any]) -> dict[str, Any]:
        image_name = str(image["name"])
        return {
            "name": image_name,
            "mime_type": image.get("mime_type", "image/png"),
            "path": f"disk:/Приложения/cringe-pics-telebot/{directory}/{image_name}",
            "sha256": image.get("sha256", sha256(f"{directory}/{image_name}".encode()).hexdigest()),
            "size": image.get("size", len(_default_media_bytes(image_name))),
            "modified": image.get("modified", datetime(2026, 8, 19, tzinfo=UTC).isoformat()),
        }

    async def configure_url(self, request: web.Request) -> web.Response:
        payload = await request.json()
        barrier = self._url_barriers.setdefault(payload["path"], asyncio.Event())
        if payload.get("block", False):
            barrier.clear()
        else:
            barrier.set()
        return web.json_response({"ok": True})

    async def wait_for_urls(self, request: web.Request) -> web.Response:
        count = int(request.query.get("count", "1"))
        async with asyncio.timeout(10), self._download_condition:
            await self._download_condition.wait_for(
                lambda: sum(item["method"] == "resources/download" for item in self._requests) >= count
            )
        return web.json_response({"ok": True, "result": {"max_active": self._max_active_urls}})

    async def download_resource(self, request: web.Request) -> web.Response:
        params = dict(request.query)
        async with self._download_condition:
            self._requests.append({"method": "resources/download", "params": params})
            self._active_urls += 1
            self._max_active_urls = max(self._max_active_urls, self._active_urls)
            self._download_condition.notify_all()

        try:
            if barrier := self._url_barriers.get(params.get("path", "")):
                await barrier.wait()
            if "broken" in params.get("path", ""):
                raise web.HTTPServiceUnavailable(text="Functional Yandex failure")

            image_name = params.get("path", "image.png").rsplit("/", maxsplit=1)[-1]
            if status := self._downloads.get(image_name, {}).get("url_status"):
                return web.json_response({"error": "FunctionalDownloadUrlFailure"}, status=status)
            return web.json_response({"href": f"{request.scheme}://{request.host}/download/{image_name}"})
        finally:
            async with self._download_condition:
                self._active_urls -= 1
                self._download_condition.notify_all()

    async def download_file(self, request: web.Request) -> web.Response:
        name = request.match_info["path"]
        self._requests.append(
            {
                "method": "download",
                "path": name,
                "authorization": request.headers.get("Authorization"),
            }
        )

        async with self._download_condition:
            self._download_condition.notify_all()
        configured = self._downloads.get(name, {})
        if barrier := self._download_barriers.get(name):
            await barrier.wait()

        body = base64.b64decode(configured["content"]) if "content" in configured else _default_media_bytes(name)
        return web.Response(
            body=body,
            content_type=configured.get("content_type", "image/png"),
            status=configured.get("status", 200),
        )


def create_app() -> web.Application:
    fake = FakeYandex()
    app = web.Application()
    app.router.add_get("/healthz", fake.healthcheck)
    app.router.add_get("/test/requests", fake.list_requests)
    app.router.add_get("/test/directory", fake.directory_state)
    app.router.add_post("/test/reset", fake.reset)
    app.router.add_post("/test/source", fake.configure_source)
    app.router.add_post("/test/directory", fake.configure_directory)
    app.router.add_post("/test/download", fake.configure_download)
    app.router.add_post("/test/release-download", fake.release_download)
    app.router.add_get("/test/wait-download", fake.wait_for_download)
    app.router.add_post("/test/url", fake.configure_url)
    app.router.add_get("/test/wait-urls", fake.wait_for_urls)
    app.router.add_get("/v1/disk/resources", fake.resources)
    app.router.add_put("/v1/disk/resources", fake.create_directory)
    app.router.add_post("/v1/disk/resources/move", fake.move_resource)
    app.router.add_get("/v1/disk/resources/download", fake.download_resource)
    app.router.add_get("/download/{path:.*}", fake.download_file)
    return app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    web.run_app(create_app(), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
