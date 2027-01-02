import argparse
import asyncio
import base64
import json
import time
from collections import deque
from typing import Any

from aiohttp import BodyPartReader, web


class FakeTelegram:
    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._updates: list[dict[str, Any]] = []
        self._requests: list[dict[str, Any]] = []
        self._blocked_methods: set[str] = set()
        self._forbidden_chat_ids: set[int] = set()
        self._invalid_file_ids: set[str] = set()
        self._media_response_types: dict[str, str] = {}
        self._media_errors: deque[dict[str, Any]] = deque()
        self._rate_limited_edit: str | None = None
        self._messages_with_reply_keyboard: set[tuple[int, int]] = set()
        self._get_chat_responses: dict[int, deque[dict[str, Any]]] = {}
        self._active_get_chat_requests = 0
        self._max_active_get_chat_requests = 0
        self._next_update_id = 1
        self._next_message_id = 1

    async def healthcheck(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def push_update(self, request: web.Request) -> web.Response:
        payload = await request.json()
        update_id = int(payload.pop("update_id", self._next_update_id))
        self._next_update_id = max(self._next_update_id, update_id + 1)
        update = {"update_id": update_id, **payload}

        async with self._condition:
            self._updates.append(update)
            self._condition.notify_all()

        return web.json_response({"ok": True, "result": update})

    async def list_requests(self, request: web.Request) -> web.Response:
        method = request.query.get("method")
        requests = self._requests
        if method is not None:
            requests = [entry for entry in requests if entry["method"] == method]

        return web.json_response({"ok": True, "result": requests})

    async def reset(self, request: web.Request) -> web.Response:
        async with self._condition:
            self._updates.clear()
            self._requests.clear()
            self._blocked_methods.clear()
            self._forbidden_chat_ids.clear()
            self._invalid_file_ids.clear()
            self._media_response_types.clear()
            self._media_errors.clear()
            self._rate_limited_edit = None
            self._messages_with_reply_keyboard.clear()
            self._get_chat_responses.clear()
            self._active_get_chat_requests = 0
            self._max_active_get_chat_requests = 0
            self._condition.notify_all()

        return web.json_response({"ok": True})

    async def block_method(self, request: web.Request) -> web.Response:
        payload = await request.json()
        async with self._condition:
            self._blocked_methods.add(str(payload["method"]))
        return web.json_response({"ok": True})

    async def release_method(self, request: web.Request) -> web.Response:
        payload = await request.json()
        async with self._condition:
            self._blocked_methods.discard(str(payload["method"]))
            self._condition.notify_all()
        return web.json_response({"ok": True})

    async def set_forbidden_chats(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self._forbidden_chat_ids = {int(chat_id) for chat_id in payload.get("chat_ids", [])}
        return web.json_response({"ok": True})

    async def set_invalid_file_ids(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self._invalid_file_ids = {str(file_id) for file_id in payload.get("file_ids", [])}
        return web.json_response({"ok": True})

    async def set_media_response_types(self, request: web.Request) -> web.Response:
        payload = await request.json()
        response_types = {str(method): str(media_type) for method, media_type in payload.get("responses", {}).items()}
        if unsupported := set(response_types.values()) - {"photo", "animation", "video", "document", "none"}:
            raise web.HTTPBadRequest(text=f"Unsupported media response types: {sorted(unsupported)}")

        self._media_response_types = response_types
        return web.json_response({"ok": True})

    async def set_media_errors(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self._media_errors = deque(payload["responses"])
        return web.json_response({"ok": True})

    async def rate_limit_edit(self, request: web.Request) -> web.Response:
        self._rate_limited_edit = (await request.json())["text"]
        return web.json_response({"ok": True})

    async def set_get_chat_responses(self, request: web.Request) -> web.Response:
        payload = await request.json()
        async with self._condition:
            self._get_chat_responses = {
                int(user_id): deque(responses) for user_id, responses in payload.get("responses", {}).items()
            }
            self._condition.notify_all()
        return web.json_response({"ok": True})

    async def wait_for_requests(self, request: web.Request) -> web.Response:
        method = request.query["method"]
        expected_count = int(request.query.get("count", 1))
        expected_active = int(request.query.get("active", 0))
        maximum_active = int(request.query["active_max"]) if "active_max" in request.query else None
        timeout = float(request.query.get("timeout", 10))

        async with self._condition:
            try:
                async with asyncio.timeout(timeout):
                    while (
                        self._request_count(method) < expected_count
                        or (method == "getChat" and self._active_get_chat_requests < expected_active)
                        or (
                            method == "getChat"
                            and maximum_active is not None
                            and self._active_get_chat_requests > maximum_active
                        )
                    ):
                        await self._condition.wait()
            except TimeoutError:
                raise web.HTTPRequestTimeout from None

            return web.json_response(
                {
                    "ok": True,
                    "result": {
                        "count": self._request_count(method),
                        "active": self._active_get_chat_requests,
                        "max_active": self._max_active_get_chat_requests,
                    },
                }
            )

    async def get_chat_stats(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "result": {
                    "count": self._request_count("getChat"),
                    "active": self._active_get_chat_requests,
                    "max_active": self._max_active_get_chat_requests,
                },
            }
        )

    async def handle_bot_api(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        payload = await self._read_payload(request)
        tracks_get_chat = method == "getChat"
        async with self._condition:
            recorded = {
                "method": method,
                "token": request.match_info["bot_token"].removeprefix("bot"),
                "payload": payload,
            }
            self._requests.append(recorded)
            if tracks_get_chat:
                self._active_get_chat_requests += 1
                self._max_active_get_chat_requests = max(
                    self._max_active_get_chat_requests,
                    self._active_get_chat_requests,
                )
            self._condition.notify_all()
            while method in self._blocked_methods:
                await self._condition.wait()

        try:
            has_media = method in {"sendPhoto", "sendAnimation", "sendVideo", "editMessageMedia"} or bool(
                payload.get("rich_message")
            )
            if has_media and self._media_errors:
                configured = self._media_errors.popleft()
                if configured.get("disconnect"):
                    assert request.transport is not None
                    request.transport.close()
                    return web.Response()
                if "error_code" in configured:
                    return _telegram_error(
                        configured["error_code"],
                        configured["description"],
                        retry_after=configured.get("retry_after"),
                    )

            response = await self._handle_bot_api_method(method, payload)
            if method in {"sendMessage", "editMessageText"} and response.text is not None:
                recorded["response"] = json.loads(response.text)

            return response
        finally:
            if tracks_get_chat:
                async with self._condition:
                    self._active_get_chat_requests -= 1
                    self._condition.notify_all()

    async def _handle_bot_api_method(self, method: str, payload: dict[str, Any]) -> web.Response:
        chat_id = int(payload.get("chat_id") or 0)
        if method == "copyMessage" and chat_id in self._forbidden_chat_ids:
            return _telegram_error(403, "Forbidden: bot was blocked by the user")
        if _request_media_id(method, payload) in self._invalid_file_ids:
            return _telegram_error(400, "Bad Request: wrong file identifier/HTTP URL specified")

        if (
            method == "editMessageText"
            and self._rate_limited_edit is not None
            and self._rate_limited_edit in payload.get("text", "")
        ):
            self._rate_limited_edit = None
            return _telegram_error(429, "Too Many Requests", retry_after=60)

        rich_message = payload.get("rich_message")
        if isinstance(rich_message, dict):
            blocks = rich_message.get("blocks", [])
            if not blocks or any(
                block.get("type") not in {"paragraph", "photo", "animation", "video"} for block in blocks
            ):
                return _telegram_error(400, "Bad Request: invalid rich blocks")
            for block in blocks:
                kind = block["type"]
                if kind != "paragraph" and block.get(kind, {}).get("media") in self._invalid_file_ids:
                    return _telegram_error(400, "Bad Request: wrong file identifier/HTTP URL specified")

        if self._message_has_reply_keyboard(payload):
            if method == "editMessageMedia":
                return _telegram_error(400, "Bad Request: message media can't be edited")
            if method == "editMessageText":
                return _telegram_error(400, "Bad Request: message can't be edited")

        match method:
            case "getMe":
                result: Any = {
                    "id": 123456,
                    "is_bot": True,
                    "first_name": "Functional Test Bot",
                    "username": "functional_test_bot",
                    "can_join_groups": True,
                    "can_read_all_group_messages": False,
                    "supports_guest_queries": False,
                    "supports_inline_queries": True,
                    "needs_inline_query_location": False,
                    "can_connect_to_business": False,
                    "has_main_web_app": False,
                    "has_topics_enabled": False,
                    "allows_users_to_create_topics": False,
                    "has_topic_sidebar": False,
                    "can_manage_bots": False,
                    "supports_join_request_queries": False,
                }
            case "deleteWebhook":
                result = True
            case "getUpdates":
                result = await self._get_updates(payload)
            case "getChat":
                return self._get_chat_response(chat_id)
            case "sendMessage":
                result = self._message_from_payload(payload)
            case "sendPhoto":
                result = self._sent_media_message_from_payload(
                    payload,
                    media_key="photo",
                    response_media_key=self._media_response_types.get(method),
                )
            case "sendAnimation":
                result = self._sent_media_message_from_payload(
                    payload,
                    media_key="animation",
                    response_media_key=self._media_response_types.get(method),
                )
            case "sendVideo":
                result = self._sent_media_message_from_payload(
                    payload,
                    media_key="video",
                    response_media_key=self._media_response_types.get(method),
                )
            case "copyMessage":
                self._next_message_id += 1
                result = {"message_id": self._next_message_id}
            case "editMessageText" | "editMessageReplyMarkup":
                result = self._message_from_payload(payload)
            case "answerCallbackQuery":
                result = True
            case "answerInlineQuery":
                result = True
            case "editMessageMedia":
                result = self._media_message_from_payload(payload)
            case _:
                result = True

        return web.json_response({"ok": True, "result": result})

    def _get_chat_response(self, chat_id: int) -> web.Response:
        responses = self._get_chat_responses.get(chat_id)
        configured = responses.popleft() if responses else {}
        if "error_code" in configured:
            return _telegram_error(
                int(configured["error_code"]),
                str(configured.get("description", "Configured Telegram error")),
                retry_after=configured.get("retry_after"),
            )

        result = {
            "id": configured.get("id", chat_id),
            "type": configured.get("type", "private"),
            "first_name": "Functional",
            "accent_color_id": 0,
            "max_reaction_count": 0,
            "accepted_gift_types": {
                "unlimited_gifts": False,
                "limited_gifts": False,
                "unique_gifts": False,
                "premium_subscription": False,
                "gifts_from_channels": False,
            },
        }
        if "birthdate" in configured:
            result["birthdate"] = configured["birthdate"]
        return web.json_response({"ok": True, "result": result})

    def _request_count(self, method: str) -> int:
        return sum(request["method"] == method for request in self._requests)

    async def _get_updates(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        offset = int(payload.get("offset") or 0)
        timeout = min(float(payload.get("timeout") or 0), 10)
        deadline = asyncio.get_running_loop().time() + timeout

        async with self._condition:
            while True:
                self._updates = [update for update in self._updates if update["update_id"] >= offset]
                if self._updates:
                    updates = list(self._updates)
                    self._updates.clear()
                    return updates

                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return []

                try:
                    await asyncio.wait_for(self._condition.wait(), timeout=remaining)
                except TimeoutError:
                    return []

    def _message_from_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._next_message_id += 1
        chat_id = int(payload.get("chat_id") or payload.get("chat", {}).get("id") or 1)
        text = payload.get("text") or ""
        message = {
            "message_id": payload.get("message_id", self._next_message_id),
            "date": int(time.time()),
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        }

        if isinstance(rich_message := payload.get("rich_message"), dict):
            message.pop("text", None)
            rich_blocks = []
            for block in rich_message["blocks"]:
                kind = block["type"]
                if kind == "paragraph":
                    rich_blocks.append(block)
                    continue

                media_message = self._sent_media_message_from_payload(
                    {"chat_id": chat_id, kind: block[kind]["media"]}, media_key=kind, response_media_key=None
                )
                rich_blocks.append({"type": kind, kind: media_message[kind]})

            message["rich_message"] = {"blocks": rich_blocks}

        reply_markup = payload.get("reply_markup")
        if isinstance(reply_markup, dict) and "inline_keyboard" in reply_markup:
            message["reply_markup"] = reply_markup
        elif isinstance(reply_markup, dict):
            self._messages_with_reply_keyboard.add((chat_id, self._next_message_id))

        return message

    def _message_has_reply_keyboard(self, payload: dict[str, Any]) -> bool:
        chat_id = int(payload.get("chat_id") or 0)
        message_id = int(payload.get("message_id") or 0)

        return (chat_id, message_id) in self._messages_with_reply_keyboard

    def _media_message_from_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        message = self._message_from_payload(payload)
        media = payload.get("media")
        if isinstance(media, dict) and (response_type := self._media_response_types.get("editMessageMedia")):
            return self._sent_media_message_from_payload(
                payload | {media["type"]: media["media"]},
                media_key=media["type"],
                response_media_key=response_type,
            )
        media_id = "functional-media-file-id"
        if isinstance(media, dict):
            media_id = media.get("media", media_id)

        if isinstance(media, dict) and media.get("type") == "animation":
            message["animation"] = {
                "file_id": "functional-animation-file-id",
                "file_unique_id": "functional-animation-file-unique-id",
                "width": 1,
                "height": 1,
                "duration": 1,
            }
        elif isinstance(media, dict) and media.get("type") == "video":
            message["video"] = {
                "file_id": "functional-video-file-id" if _is_uploaded_media(media_id) else str(media_id),
                "file_unique_id": "functional-video-file-unique-id",
                "width": 1,
                "height": 1,
                "duration": 1,
            }
        else:
            message["photo"] = [
                {
                    "file_id": "functional-photo-file-id" if _is_uploaded_media(media_id) else str(media_id),
                    "file_unique_id": "functional-photo-file-unique-id",
                    "width": 1,
                    "height": 1,
                }
            ]
        return message

    def _sent_media_message_from_payload(
        self,
        payload: dict[str, Any],
        *,
        media_key: str,
        response_media_key: str | None,
    ) -> dict[str, Any]:
        message = self._message_from_payload(payload)
        message.pop("text", None)
        media_id = str(payload.get(media_key) or f"functional-{media_key}-file-id")
        response_media_key = response_media_key or media_key

        if response_media_key == "none":
            return message
        if response_media_key == "animation":
            message["animation"] = {
                "file_id": "functional-animation-file-id" if _is_uploaded_media(media_id) else media_id,
                "file_unique_id": "functional-animation-file-unique-id",
                "width": 1,
                "height": 1,
                "duration": 1,
            }
        elif response_media_key == "video":
            message["video"] = {
                "file_id": "functional-video-file-id" if _is_uploaded_media(media_id) else media_id,
                "file_unique_id": "functional-video-file-unique-id",
                "width": 1,
                "height": 1,
                "duration": 1,
            }
        elif response_media_key == "photo":
            message["photo"] = [
                {
                    "file_id": "functional-photo-file-id" if _is_uploaded_media(media_id) else media_id,
                    "file_unique_id": "functional-photo-file-unique-id",
                    "width": 1,
                    "height": 1,
                }
            ]
        else:
            message["document"] = {
                "file_id": "functional-document-file-id",
                "file_unique_id": "functional-document-file-unique-id",
                "file_name": "functional-document.bin",
            }

        return message

    async def _read_payload(self, request: web.Request) -> dict[str, Any]:
        if request.can_read_body and request.content_type == "application/json":
            return await request.json()

        if request.content_type == "multipart/form-data":
            payload: dict[str, Any] = {}
            async for field in await request.multipart():
                assert isinstance(field, BodyPartReader) and field.name is not None
                if field.filename is None:
                    payload[field.name] = self._decode_form_value(await field.text())
                else:
                    payload[field.name] = {
                        "filename": field.filename,
                        "content": base64.b64encode(await field.read()).decode("ascii"),
                    }
            return payload

        if request.can_read_body:
            form = await request.post()
            return {key: self._decode_form_value(value) for key, value in form.items()}

        return dict(request.query)

    def _decode_form_value(self, value: Any) -> Any:
        if not isinstance(value, str):
            return str(value)

        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value


def _is_uploaded_media(media: object) -> bool:
    media_id = str(media)
    return media_id.startswith(("attach://", "http://", "https://"))


def _request_media_id(method: str, payload: dict[str, Any]) -> str | None:
    if method == "sendPhoto":
        return str(payload.get("photo"))
    if method == "sendAnimation":
        return str(payload.get("animation"))
    if method == "sendVideo":
        return str(payload.get("video"))
    if method == "editMessageMedia" and isinstance(payload.get("media"), dict):
        return str(payload["media"].get("media"))
    return None


def _telegram_error(error_code: int, description: str, *, retry_after: Any = None) -> web.Response:
    payload: dict[str, Any] = {
        "ok": False,
        "error_code": error_code,
        "description": description,
    }
    if retry_after is not None:
        payload["parameters"] = {"retry_after": retry_after}
    return web.json_response(payload, status=error_code)


def create_app() -> web.Application:
    fake = FakeTelegram()
    app = web.Application()
    app.router.add_get("/healthz", fake.healthcheck)
    app.router.add_post("/test/updates", fake.push_update)
    app.router.add_get("/test/requests", fake.list_requests)
    app.router.add_post("/test/reset", fake.reset)
    app.router.add_post("/test/block-method", fake.block_method)
    app.router.add_post("/test/release-method", fake.release_method)
    app.router.add_post("/test/forbidden-chats", fake.set_forbidden_chats)
    app.router.add_post("/test/invalid-file-ids", fake.set_invalid_file_ids)
    app.router.add_post("/test/media-response-types", fake.set_media_response_types)
    app.router.add_post("/test/media-errors", fake.set_media_errors)
    app.router.add_post("/test/rate-limit-edit", fake.rate_limit_edit)
    app.router.add_post("/test/get-chat-responses", fake.set_get_chat_responses)
    app.router.add_get("/test/wait", fake.wait_for_requests)
    app.router.add_get("/test/get-chat-stats", fake.get_chat_stats)
    app.router.add_route("*", "/{bot_token}/{method}", fake.handle_bot_api)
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
