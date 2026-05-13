import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
# On Vercel (read-only filesystem) use /tmp; locally use data/
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
CHAT_UPLOAD_DIR = Path(os.environ.get("CHAT_UPLOAD_DIR", str(DATA_DIR / "chat_uploads")))
PUBLIC_DIR = BASE_DIR / "public"


class AuthKeyConfig(BaseModel):
    id: str
    key: str
    role: str = "user"


class AuthConfig(BaseModel):
    keys: list[AuthKeyConfig] = Field(default_factory=list)


class ChatAccountConfig(BaseModel):
    id: str
    name: str
    enabled: bool = True
    access_token: str = ""
    session_token: str = ""
    proxy: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class UploadConfig(BaseModel):
    max_file_mb: int = 20
    max_files_per_message: int = 5


class ChatConfig(BaseModel):
    enabled: bool = True
    default_model: str = "gpt-4o-mini"
    rotation_mode: str = "round_robin"
    accounts: list[ChatAccountConfig] = Field(default_factory=list)
    upload: UploadConfig = Field(default_factory=UploadConfig)


class AppConfig(BaseModel):
    auth: AuthConfig = Field(default_factory=AuthConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)


def load_config() -> AppConfig:
    if not CONFIG_PATH.exists():
        return AppConfig()
    return AppConfig.model_validate_json(CONFIG_PATH.read_text(encoding="utf-8"))


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}...{value[-4:]}"
