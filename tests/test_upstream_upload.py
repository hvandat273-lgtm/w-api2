import asyncio

from app.config import ChatAccountConfig
from app.models import ChatMessage
from app.services.chat.upstream_adapter import UpstreamChatAdapter, _UploadedImage


PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\r"
    b"IHDR"
    b"\x00\x00\x00\x04"
    b"\x00\x00\x00\x03"
    b"\x08\x02\x00\x00\x00"
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.content = text.encode() if text else b"{}"

    def json(self):
        return self._payload


class RecordingClient:
    def __init__(self):
        self.posts = []
        self.puts = []

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if url.endswith("/backend-api/files"):
            return FakeResponse(
                payload={
                    "file_id": "file-test",
                    "upload_url": "https://files.oaiusercontent.com/upload-test",
                }
            )
        if url.endswith("/backend-api/files/process_upload_stream"):
            return FakeResponse(text="Succeeded processing file-test")
        raise AssertionError(f"unexpected POST {url}")

    async def put(self, url, **kwargs):
        self.puts.append((url, kwargs))
        return FakeResponse(status_code=201)


def test_upload_image_uses_chatgpt_file_pipeline():
    adapter = UpstreamChatAdapter()
    account = ChatAccountConfig(id="account-1", name="Account", access_token="token")
    client = RecordingClient()

    async def fake_get_http_client(_account):
        return client

    adapter._get_http_client = fake_get_http_client

    uploaded = asyncio.run(
        adapter._upload_image(account, PNG_BYTES, "image/png", "diagram.png")
    )

    assert uploaded.file_id == "file-test"
    assert uploaded.width == 4
    assert uploaded.height == 3
    assert len(client.posts) == 2
    assert client.posts[0][1]["json"]["use_case"] == "multimodal"
    assert "files" not in client.posts[0][1]
    assert client.puts[0][0] == "https://files.oaiusercontent.com/upload-test"
    assert client.puts[0][1]["data"] == PNG_BYTES
    assert client.posts[1][1]["json"]["file_id"] == "file-test"


def test_multimodal_body_contains_image_attachment_metadata():
    adapter = UpstreamChatAdapter()
    uploaded = _UploadedImage(
        file_id="file-test",
        name="diagram.png",
        mime_type="image/png",
        size=len(PNG_BYTES),
        width=4,
        height=3,
    )

    body = adapter._build_body(
        [ChatMessage(role="user", content="Analyze this image")],
        "gpt-4o-mini",
        uploaded_images=[uploaded],
    )

    message = body["messages"][0]
    assert message["content"]["content_type"] == "multimodal_text"
    assert message["content"]["parts"][0]["asset_pointer"] == "file-service://file-test"
    assert message["content"]["parts"][0]["width"] == 4
    assert message["content"]["parts"][1] == "Analyze this image"
    assert message["metadata"]["attachments"][0]["id"] == "file-test"
