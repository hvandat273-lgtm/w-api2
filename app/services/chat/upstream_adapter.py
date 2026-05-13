import asyncio
import base64
import datetime
import json
import logging
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from curl_cffi.requests import AsyncSession

from app.config import ChatAccountConfig, load_config
from app.models import ChatMessage, StoredFileMetadata
from app.services.chat.file_service import IMAGE_EXTENSIONS, TEXT_EXTENSIONS
from app.services.chat.pow import (
    build_legacy_requirements_token,
    build_proof_token,
    parse_pow_resources,
)

logger = logging.getLogger(__name__)

_BASE_URL = "https://chatgpt.com"
_CONVERSATION_PATH = "/backend-api/conversation"
_CONVERSATION_URL = _BASE_URL + _CONVERSATION_PATH
_SESSION_URL = _BASE_URL + "/api/auth/session"
_SENTINEL_PATH = "/backend-api/sentinel/chat-requirements"
_SENTINEL_URL = _BASE_URL + _SENTINEL_PATH
_FILES_PATH = "/backend-api/files"
_FILES_URL = _BASE_URL + _FILES_PATH
_PROCESS_UPLOAD_PATH = _FILES_PATH + "/process_upload_stream"
_PROCESS_UPLOAD_URL = _BASE_URL + _PROCESS_UPLOAD_PATH

_DEFAULT_MODEL = "gpt-4o-mini"
_IMPERSONATE = "edge101"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
)
_SEC_CH_UA = '"Microsoft Edge";v="143", "Chromium";v="143", "Not A(Brand";v="24"'
_CLIENT_VERSION = "prod-be885abbfcfe7b1f511e88b3003d9ee44757fbad"
_CLIENT_BUILD_NUMBER = "5955942"

_MAX_RETRIES = 3
_RETRY_DELAY = 2.0
_JITTER_MIN = 0.3
_JITTER_MAX = 1.2
_COOLDOWN_MAX_FAILURES = 3
_COOLDOWN_SECONDS = 300.0
_HEALTH_CHECK_INTERVAL = 600


class ChatGPTAuthError(Exception):
    pass


class ChatGPTAPIError(Exception):
    pass


@dataclass(frozen=True)
class _UploadedImage:
    file_id: str
    name: str
    mime_type: str
    size: int
    width: int | None
    height: int | None

    @property
    def asset_pointer(self) -> str:
        return f"file-service://{self.file_id}"

    def content_part(self) -> dict:
        part = {
            "content_type": "image_asset_pointer",
            "asset_pointer": self.asset_pointer,
            "size_bytes": self.size,
        }
        if self.width is not None and self.height is not None:
            part["width"] = self.width
            part["height"] = self.height
        return part

    def metadata_attachment(self) -> dict:
        attachment = {
            "id": self.file_id,
            "size": self.size,
            "name": self.name,
            "mime_type": self.mime_type,
            "source": "local",
        }
        if self.width is not None and self.height is not None:
            attachment["width"] = self.width
            attachment["height"] = self.height
        return attachment


def _is_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, ChatGPTAuthError):
        return True
    text = str(exc).lower()
    return any(h in text for h in ("401", "403", "unauthorized", "forbidden", "token expired"))


def _guess_image_mime_type(file_name: str, mime_type: str) -> str:
    if mime_type.startswith("image/"):
        return mime_type
    extension = Path(file_name).suffix.lower()
    if extension in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if extension == ".webp":
        return "image/webp"
    return "image/png"


def _image_extension(mime_type: str) -> str:
    if mime_type == "image/jpeg":
        return "jpg"
    if mime_type == "image/webp":
        return "webp"
    return "png"


def _read_image_size(image_bytes: bytes) -> tuple[int | None, int | None]:
    return (
        _read_png_size(image_bytes)
        or _read_jpeg_size(image_bytes)
        or _read_webp_size(image_bytes)
        or (None, None)
    )


def _read_png_size(image_bytes: bytes) -> tuple[int, int] | None:
    if len(image_bytes) < 24 or image_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return (
        int.from_bytes(image_bytes[16:20], "big"),
        int.from_bytes(image_bytes[20:24], "big"),
    )


def _read_jpeg_size(image_bytes: bytes) -> tuple[int, int] | None:
    if len(image_bytes) < 4 or image_bytes[:2] != b"\xff\xd8":
        return None
    index = 2
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while index < len(image_bytes):
        while index < len(image_bytes) and image_bytes[index] != 0xFF:
            index += 1
        while index < len(image_bytes) and image_bytes[index] == 0xFF:
            index += 1
        if index >= len(image_bytes):
            return None
        marker = image_bytes[index]
        index += 1
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if index + 2 > len(image_bytes):
            return None
        segment_length = int.from_bytes(image_bytes[index:index + 2], "big")
        if segment_length < 2:
            return None
        if marker in sof_markers:
            if index + 7 > len(image_bytes):
                return None
            height = int.from_bytes(image_bytes[index + 3:index + 5], "big")
            width = int.from_bytes(image_bytes[index + 5:index + 7], "big")
            return width, height
        index += segment_length
    return None


def _read_webp_size(image_bytes: bytes) -> tuple[int, int] | None:
    if len(image_bytes) < 30 or image_bytes[:4] != b"RIFF" or image_bytes[8:12] != b"WEBP":
        return None
    index = 12
    while index + 8 <= len(image_bytes):
        chunk_type = image_bytes[index:index + 4]
        chunk_size = int.from_bytes(image_bytes[index + 4:index + 8], "little")
        payload = index + 8
        if payload + chunk_size > len(image_bytes):
            return None
        if chunk_type == b"VP8X" and chunk_size >= 10:
            width = int.from_bytes(image_bytes[payload + 4:payload + 7] + b"\x00", "little") + 1
            height = int.from_bytes(image_bytes[payload + 7:payload + 10] + b"\x00", "little") + 1
            return width, height
        if chunk_type == b"VP8 " and chunk_size >= 10:
            if image_bytes[payload + 3:payload + 6] != b"\x9d\x01\x2a":
                return None
            width = int.from_bytes(image_bytes[payload + 6:payload + 8], "little") & 0x3FFF
            height = int.from_bytes(image_bytes[payload + 8:payload + 10], "little") & 0x3FFF
            return width, height
        if chunk_type == b"VP8L" and chunk_size >= 5 and image_bytes[payload] == 0x2F:
            bits = int.from_bytes(image_bytes[payload + 1:payload + 5], "little")
            width = (bits & 0x3FFF) + 1
            height = ((bits >> 14) & 0x3FFF) + 1
            return width, height
        index = payload + chunk_size + (chunk_size % 2)
    return None


class UpstreamChatAdapter:
    def __init__(self) -> None:
        self._http_clients: dict[str, AsyncSession] = {}
        self._http_lock = asyncio.Lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self._failure_counts: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._device_ids: dict[str, str] = {}
        self._session_ids: dict[str, str] = {}
        # PoW resources cached per account (list[script_sources], data_build)
        self._pow_resources: dict[str, tuple[list[str], str]] = {}

    # --------------------------------------------------------- http pool

    async def _get_http_client(self, account: ChatAccountConfig) -> AsyncSession:
        async with self._http_lock:
            client = self._http_clients.get(account.id)
            if client is None:
                client = AsyncSession(
                    impersonate=_IMPERSONATE,
                    proxy=account.proxy or None,
                    timeout=180,
                )
                self._http_clients[account.id] = client
                self._locks.setdefault(account.id, asyncio.Lock())
            return client

    def _lock_for(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    async def invalidate(self, account_id: str) -> None:
        async with self._http_lock:
            client = self._http_clients.pop(account_id, None)
        self._pow_resources.pop(account_id, None)
        if client is not None:
            await self._safe_close(client)

    async def close_all(self) -> None:
        async with self._http_lock:
            clients = list(self._http_clients.values())
            self._http_clients.clear()
        for client in clients:
            await self._safe_close(client)

    @staticmethod
    async def _safe_close(client: AsyncSession) -> None:
        try:
            await client.close()
        except Exception:
            logger.debug("Error closing curl_cffi session", exc_info=True)

    # ----------------------------------------------------- circuit breaker

    def get_cooldown_ids(self) -> frozenset[str]:
        now = asyncio.get_event_loop().time()
        return frozenset(
            aid for aid, until in self._cooldown_until.items() if until > now
        )

    def _record_failure(self, account_id: str) -> None:
        count = self._failure_counts.get(account_id, 0) + 1
        self._failure_counts[account_id] = count
        if count >= _COOLDOWN_MAX_FAILURES:
            until = asyncio.get_event_loop().time() + _COOLDOWN_SECONDS
            self._cooldown_until[account_id] = until
            logger.warning(
                "Account %s cooldown %.0fs after %d consecutive failures.",
                account_id, _COOLDOWN_SECONDS, count,
            )

    def _record_success(self, account_id: str) -> None:
        self._failure_counts.pop(account_id, None)
        self._cooldown_until.pop(account_id, None)

    # ------------------------------------------------- background health

    async def health_check_loop(self, interval: int = _HEALTH_CHECK_INTERVAL) -> None:
        while True:
            await asyncio.sleep(interval)
            config = load_config()
            for account in config.chat.accounts:
                if not account.enabled or not account.access_token:
                    continue
                try:
                    self.check_account_jwt(account)
                    self._record_success(account.id)
                    logger.debug("Health check OK: account %s", account.id)
                except Exception:
                    logger.warning("Health check FAILED: account %s", account.id)
                    self._record_failure(account.id)

    # --------------------------------------------------- request helpers

    def _get_device_id(self, account_id: str) -> str:
        if account_id not in self._device_ids:
            self._device_ids[account_id] = str(uuid4())
        return self._device_ids[account_id]

    def _get_session_id(self, account_id: str) -> str:
        if account_id not in self._session_ids:
            self._session_ids[account_id] = str(uuid4())
        return self._session_ids[account_id]

    def _build_headers(self, account: ChatAccountConfig, path: str = "") -> dict:
        headers = {
            "Authorization": f"Bearer {account.access_token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": _USER_AGENT,
            "Referer": _BASE_URL + "/",
            "Origin": _BASE_URL,
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Sec-Ch-Ua": _SEC_CH_UA,
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "OAI-Device-Id": self._get_device_id(account.id),
            "OAI-Session-Id": self._get_session_id(account.id),
            "OAI-Language": "en-US",
            "OAI-Client-Version": _CLIENT_VERSION,
            "OAI-Client-Build-Number": _CLIENT_BUILD_NUMBER,
        }
        if path:
            headers["X-OpenAI-Target-Path"] = path
            headers["X-OpenAI-Target-Route"] = path
        return headers

    def _build_body(
        self,
        messages: list[ChatMessage],
        model: str,
        uploaded_images: list[_UploadedImage] | None = None,
    ) -> dict:
        chat_messages = [
            {
                "id": str(uuid4()),
                "author": {"role": msg.role},
                "content": {"content_type": "text", "parts": [msg.content]},
                "metadata": {},
            }
            for msg in messages
        ]
        if uploaded_images and chat_messages:
            last = chat_messages[-1]
            text = last["content"]["parts"][0]
            last["content"] = {
                "content_type": "multimodal_text",
                "parts": [image.content_part() for image in uploaded_images] + [text],
            }
            last["metadata"]["attachments"] = [
                image.metadata_attachment() for image in uploaded_images
            ]
        return {
            "action": "next",
            "messages": chat_messages,
            "model": self._normalize_model(model),
            "parent_message_id": str(uuid4()),
            "conversation_id": None,
            "history_and_training_disabled": True,
            "conversation_mode": {"kind": "primary_assistant"},
            "force_use_sse": True,
            "websocket_request_id": str(uuid4()),
            "timezone_offset_min": -300,
        }

    async def _upload_image(
        self,
        account: ChatAccountConfig,
        image_bytes: bytes,
        mime_type: str,
        file_name: str | None = None,
    ) -> _UploadedImage:
        """Upload image through ChatGPT's file pipeline and return its file metadata."""
        client = await self._get_http_client(account)
        ext = _image_extension(mime_type)
        safe_name = Path(file_name or f"image.{ext}").name or f"image.{ext}"
        width, height = _read_image_size(image_bytes)

        headers = self._build_headers(account, path=_FILES_PATH)
        headers["Accept"] = "application/json, text/plain, */*"
        create_payload = {
            "file_name": safe_name,
            "file_size": len(image_bytes),
            "use_case": "multimodal",
            "timezone_offset_min": -300,
            "reset_rate_limits": False,
        }
        resp = await client.post(
            _FILES_URL,
            headers=headers,
            json=create_payload,
            timeout=60,
        )
        if resp.status_code >= 400:
            body_preview = resp.text[:300] if resp.content else "(empty body)"
            logger.warning("Image upload create HTTP %d: %s", resp.status_code, body_preview)
            raise ChatGPTAPIError(f"Image upload create failed (HTTP {resp.status_code})")

        try:
            create_data = resp.json()
        except Exception as exc:
            raise ChatGPTAPIError("Image upload create returned invalid JSON") from exc

        file_id = create_data.get("file_id", "")
        upload_url = create_data.get("upload_url", "")
        if not file_id or not upload_url:
            raise ChatGPTAPIError("Image upload create did not return file_id/upload_url")

        upload_headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": mime_type,
            "Origin": _BASE_URL,
            "Referer": _BASE_URL + "/",
            "User-Agent": _USER_AGENT,
            "x-ms-blob-type": "BlockBlob",
            "x-ms-version": "2020-04-08",
        }
        put_resp = await client.put(
            upload_url,
            headers=upload_headers,
            data=image_bytes,
            timeout=120,
        )
        if put_resp.status_code >= 400:
            body_preview = put_resp.text[:300] if put_resp.content else "(empty body)"
            logger.warning("Image upload PUT HTTP %d: %s", put_resp.status_code, body_preview)
            raise ChatGPTAPIError(f"Image upload PUT failed (HTTP {put_resp.status_code})")

        await self._finalize_upload(account, client, file_id, safe_name)
        logger.debug("Image uploaded to ChatGPT: %s", file_id)
        return _UploadedImage(
            file_id=file_id,
            name=safe_name,
            mime_type=mime_type,
            size=len(image_bytes),
            width=width,
            height=height,
        )

    async def _finalize_upload(
        self,
        account: ChatAccountConfig,
        client: AsyncSession,
        file_id: str,
        file_name: str,
    ) -> None:
        headers = self._build_headers(account, path=_PROCESS_UPLOAD_PATH)
        headers["Accept"] = "text/event-stream, application/json, text/plain, */*"
        payload = {
            "file_id": file_id,
            "use_case": "multimodal",
            "index_for_retrieval": False,
            "file_name": file_name,
        }
        resp = await client.post(
            _PROCESS_UPLOAD_URL,
            headers=headers,
            json=payload,
            timeout=120,
        )
        if resp.status_code < 400 and self._upload_finalize_succeeded(resp):
            return

        body_preview = resp.text[:300] if resp.content else "(empty body)"
        logger.warning("Image upload finalize HTTP %d: %s", resp.status_code, body_preview)

        uploaded_path = f"{_FILES_PATH}/{file_id}/uploaded"
        uploaded_headers = self._build_headers(account, path=uploaded_path)
        uploaded_headers["Accept"] = "application/json, text/plain, */*"
        uploaded_resp = await client.post(
            _BASE_URL + uploaded_path,
            headers=uploaded_headers,
            json={},
            timeout=120,
        )
        if uploaded_resp.status_code < 400 and self._upload_finalize_succeeded(uploaded_resp):
            return

        uploaded_preview = (
            uploaded_resp.text[:300] if uploaded_resp.content else "(empty body)"
        )
        logger.warning(
            "Image upload fallback finalize HTTP %d: %s",
            uploaded_resp.status_code,
            uploaded_preview,
        )
        raise ChatGPTAPIError(
            f"Image upload finalize failed (HTTP {resp.status_code}/{uploaded_resp.status_code})"
        )

    @staticmethod
    def _upload_finalize_succeeded(resp) -> bool:
        text = resp.text if resp.content else ""
        if not text:
            return True
        lowered = text.lower()
        if "succeeded processing" in lowered or '"status":"success"' in lowered:
            return True
        try:
            data = resp.json()
        except Exception:
            return False
        if not isinstance(data, dict):
            return True
        status_value = str(data.get("status", "")).lower()
        return status_value in {"", "success", "succeeded", "processed", "ready"}

    async def _fetch_pow_resources(self, account: ChatAccountConfig) -> tuple[list[str], str]:
        cached = self._pow_resources.get(account.id)
        if cached:
            return cached
        try:
            client = await self._get_http_client(account)
            resp = await client.get(
                _BASE_URL + "/",
                headers={"User-Agent": _USER_AGENT, "Accept": "text/html"},
                timeout=15,
            )
            resources = parse_pow_resources(resp.text)
        except Exception:
            logger.debug("PoW resource fetch failed, using defaults", exc_info=True)
            resources = ([], "")
        self._pow_resources[account.id] = resources
        return resources

    async def _get_chat_requirements(self, account: ChatAccountConfig) -> dict[str, str]:
        script_sources, data_build = await self._fetch_pow_resources(account)
        legacy_p = build_legacy_requirements_token(_USER_AGENT, script_sources, data_build)
        client = await self._get_http_client(account)
        headers = self._build_headers(account, path=_SENTINEL_PATH)
        try:
            resp = await client.post(
                _SENTINEL_URL,
                headers=headers,
                json={"p": legacy_p},
                timeout=30,
            )
        except Exception:
            logger.warning("Sentinel requirements request failed", exc_info=True)
            return {}

        if resp.status_code >= 400:
            logger.warning("Sentinel requirements HTTP %d", resp.status_code)
            return {}

        try:
            data = resp.json()
        except Exception:
            logger.warning("Sentinel requirements bad JSON")
            return {}

        result: dict[str, str] = {}
        token = data.get("token", "")
        if token:
            result["OpenAI-Sentinel-Chat-Requirements-Token"] = token

        pow_info = data.get("proofofwork") or {}
        if pow_info.get("required"):
            try:
                proof = build_proof_token(
                    pow_info.get("seed", ""),
                    pow_info.get("difficulty", ""),
                    _USER_AGENT,
                    script_sources,
                    data_build,
                )
                result["OpenAI-Sentinel-Proof-Token"] = proof
            except Exception:
                logger.warning("PoW solve failed", exc_info=True)

        so_token = data.get("so_token", "")
        if so_token:
            result["OpenAI-Sentinel-SO-Token"] = so_token

        if (data.get("arkose") or {}).get("required"):
            logger.warning("Arkose token required but not supported — request may fail")

        return result

    @staticmethod
    def _normalize_model(model: str | None) -> str:
        value = str(model or "").strip()
        if not value or value.lower() in {"auto", "default"}:
            return _DEFAULT_MODEL
        return value

    async def _refresh_token(self, account: ChatAccountConfig) -> bool:
        if not account.session_token:
            return False
        try:
            async with AsyncSession(
                impersonate=_IMPERSONATE,
                proxy=account.proxy or None,
                timeout=30,
            ) as tmp:
                resp = await tmp.get(
                    _SESSION_URL,
                    cookies={"__Secure-next-auth.session-token": account.session_token},
                    headers={"User-Agent": _USER_AGENT, "Referer": _BASE_URL + "/"},
                )
                data = resp.json()
                new_token = data.get("accessToken") if isinstance(data, dict) else None
                if new_token:
                    account.access_token = new_token
                    logger.info("Access token refreshed for account %s", account.id)
                    return True
        except Exception:
            logger.warning("Token refresh failed for account %s", account.id, exc_info=True)
        return False

    # ------------------------------------------------- SSE stream parser

    async def _stream_chatgpt(
        self,
        account: ChatAccountConfig,
        messages: list[ChatMessage],
        model: str,
        uploaded_images: list[_UploadedImage] | None = None,
    ) -> AsyncIterator[str]:
        client = await self._get_http_client(account)
        sentinel_headers = await self._get_chat_requirements(account)
        headers = self._build_headers(account, path=_CONVERSATION_PATH)
        headers.update(sentinel_headers)
        body = self._build_body(messages, model, uploaded_images=uploaded_images)

        resp = await client.post(
            _CONVERSATION_URL,
            headers=headers,
            json=body,
            stream=True,
        )

        if resp.status_code in (401, 403):
            body_preview = resp.text[:500] if resp.content else "(empty body)"
            logger.warning("ChatGPT %d body: %s", resp.status_code, body_preview)
            if await self._refresh_token(account):
                headers = self._build_headers(account, path=_CONVERSATION_PATH)
            raise ChatGPTAuthError(
                f"Token expired or invalid (HTTP {resp.status_code})"
            )

        if resp.status_code >= 400:
            body_preview = resp.text[:300] if resp.content else "(empty body)"
            logger.warning("ChatGPT %d body: %s", resp.status_code, body_preview)
            raise ChatGPTAPIError(f"HTTP {resp.status_code}")

        # Track which message IDs are actively streaming (not echoed history).
        # Old messages arrive with status "finished_successfully" and never "in_progress".
        active_ids: set[str] = set()
        last_texts: dict[str, str] = {}

        async for raw_line in resp.aiter_lines():
            line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
            if not line.startswith("data: "):
                continue
            raw = line[6:]
            if raw == "[DONE]":
                break
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if event.get("error"):
                raise ChatGPTAPIError(str(event["error"]))
            msg_obj = event.get("message", {})
            if msg_obj.get("author", {}).get("role") != "assistant":
                continue
            msg_id = msg_obj.get("id", "")
            if msg_obj.get("status") == "in_progress":
                active_ids.add(msg_id)
            if msg_id not in active_ids:
                continue  # echoed conversation history — skip
            parts = msg_obj.get("content", {}).get("parts", [])
            current_text = parts[0] if parts and isinstance(parts[0], str) else ""
            last_t = last_texts.get(msg_id, "")
            if len(current_text) > len(last_t):
                yield current_text[len(last_t):]
                last_texts[msg_id] = current_text

    # ---------------------------------------------------- build prompt

    async def _build_prompt_messages(
        self,
        account: ChatAccountConfig,
        messages: list[ChatMessage],
        attachments: list[tuple[StoredFileMetadata, Path]],
    ) -> tuple[list[ChatMessage], list[_UploadedImage]]:
        """Returns (messages, uploaded_images). Text files are embedded inline; images are uploaded."""
        if not attachments:
            return messages, []

        text_blocks: list[str] = []
        uploaded_images: list[_UploadedImage] = []

        for metadata, path in attachments:
            extension = Path(metadata.stored_name).suffix.lower()
            if extension in TEXT_EXTENSIONS:
                text = path.read_text(encoding="utf-8", errors="replace")[:100_000]
                text_blocks.append(f"Attached file: {metadata.name}\n{text}")
            elif extension in IMAGE_EXTENSIONS:
                try:
                    image_bytes = path.read_bytes()
                    mime_type = _guess_image_mime_type(metadata.name, metadata.mime_type)
                    uploaded_images.append(
                        await self._upload_image(
                            account,
                            image_bytes,
                            mime_type,
                            metadata.name,
                        )
                    )
                except ChatGPTAPIError:
                    raise
                except Exception as exc:
                    logger.warning("Failed to process image %s", metadata.name, exc_info=True)
                    raise ChatGPTAPIError(f"Failed to process image {metadata.name}") from exc

        if not text_blocks and not uploaded_images:
            return messages, []

        if text_blocks:
            last = messages[-1]
            combined = last.content + "\n\n" + "\n\n".join(text_blocks)
            messages = [*messages[:-1], ChatMessage(role=last.role, content=combined)]

        return messages, uploaded_images

    # ----------------------------------------------------- public API

    async def fetch_access_token(self, account: ChatAccountConfig) -> str:
        """Use session_token to obtain a fresh access_token from ChatGPT."""
        if not account.session_token:
            raise ChatGPTAuthError("No session token available for this account.")
        async with AsyncSession(
            impersonate=_IMPERSONATE,
            proxy=account.proxy or None,
            timeout=30,
        ) as tmp:
            resp = await tmp.get(
                _SESSION_URL,
                cookies={"__Secure-next-auth.session-token": account.session_token},
                headers={"User-Agent": _USER_AGENT, "Referer": _BASE_URL + "/"},
            )
            if resp.status_code in (401, 403):
                raise ChatGPTAuthError(
                    f"Session token bị từ chối (HTTP {resp.status_code}) — có thể đã hết hạn."
                )
            data = resp.json() if resp.content else {}
            new_token = data.get("accessToken") if isinstance(data, dict) else None
            if not new_token:
                raise ChatGPTAuthError("Session token không trả về access token — token có thể đã hết hạn.")
            return new_token

    @staticmethod
    def check_account_jwt(account: ChatAccountConfig) -> str:
        """Decode JWT locally to verify token validity without an HTTP call."""
        if not account.access_token:
            raise ChatGPTAuthError("No access token configured.")
        parts = account.access_token.split(".")
        if len(parts) < 2:
            raise ChatGPTAuthError("Token không đúng định dạng JWT.")
        padding = 4 - len(parts[1]) % 4
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * padding))
        exp = payload.get("exp", 0)
        if exp and exp < time.time():
            exp_str = datetime.datetime.utcfromtimestamp(exp).strftime("%Y-%m-%d %H:%M UTC")
            raise ChatGPTAuthError(f"Token đã hết hạn lúc {exp_str}")
        email = (payload.get("https://api.openai.com/profile") or {}).get("email", "")
        plan = (payload.get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type", "")
        exp_dt = datetime.datetime.utcfromtimestamp(exp).strftime("%Y-%m-%d") if exp else "unknown"
        return f"Token hợp lệ. Email: {email}, Plan: {plan}, Hết hạn: {exp_dt}"

    async def check_account(self, account: ChatAccountConfig) -> str:
        return self.check_account_jwt(account)

    async def complete(
        self,
        account: ChatAccountConfig,
        messages: list[ChatMessage],
        model: str,
        attachments: list[tuple[StoredFileMetadata, Path]],
    ) -> str:
        msgs, uploaded_images = await self._build_prompt_messages(account, messages, attachments)
        lock = self._lock_for(account.id)
        async with lock:
            await asyncio.sleep(random.uniform(_JITTER_MIN, _JITTER_MAX))
            try:
                collected: list[str] = []
                async for delta in self._stream_chatgpt(
                    account,
                    msgs,
                    model,
                    uploaded_images=uploaded_images,
                ):
                    collected.append(delta)
                text = "".join(collected)
                self._record_success(account.id)
                return text or "[No text response]"
            except (ChatGPTAuthError, ChatGPTAPIError) as exc:
                self._record_failure(account.id)
                if _is_auth_error(exc):
                    await self.invalidate(account.id)
                raise

    async def stream_complete(
        self,
        account: ChatAccountConfig,
        messages: list[ChatMessage],
        model: str,
        attachments: list[tuple[StoredFileMetadata, Path]],
    ) -> AsyncIterator[str]:
        msgs, uploaded_images = await self._build_prompt_messages(account, messages, attachments)
        last_exc: Exception | None = None
        for attempt in range(1, _MAX_RETRIES + 1):
            yielded = False
            lock = self._lock_for(account.id)
            try:
                async with lock:
                    await asyncio.sleep(random.uniform(_JITTER_MIN, _JITTER_MAX))
                    async for delta in self._stream_chatgpt(
                        account,
                        msgs,
                        model,
                        uploaded_images=uploaded_images,
                    ):
                        yielded = True
                        yield delta
                self._record_success(account.id)
                return
            except (ChatGPTAuthError, ChatGPTAPIError) as exc:
                last_exc = exc
                self._record_failure(account.id)
                logger.warning(
                    "ChatGPT error on attempt %d/%d: %s", attempt, _MAX_RETRIES, exc
                )
                if _is_auth_error(exc):
                    await self.invalidate(account.id)
                if yielded:
                    raise
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(_RETRY_DELAY)
        if last_exc is not None:
            raise last_exc
