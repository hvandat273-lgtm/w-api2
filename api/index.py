import os
import sys
from pathlib import Path

# Ensure project root is on the Python path so `app.*` imports resolve
sys.path.insert(0, str(Path(__file__).parent.parent))

# On Vercel the project filesystem is read-only; use /tmp for uploads
os.environ.setdefault("CHAT_UPLOAD_DIR", "/tmp/chat_uploads")

from app.main import app  # noqa: E402  (must come after sys.path insert)

__all__ = ["app"]
