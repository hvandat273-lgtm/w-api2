import random as _random

from app.config import ChatAccountConfig, load_config, mask_secret


class ChatAccountService:
    def __init__(self) -> None:
        self._next_index = 0

    def select_account(self, skip_ids: frozenset[str] = frozenset()) -> ChatAccountConfig:
        config = load_config()
        if not config.chat.enabled:
            raise RuntimeError("Chat is disabled.")

        all_enabled = [
            a for a in config.chat.accounts
            if a.enabled and a.access_token
        ]
        if not all_enabled:
            raise RuntimeError("No enabled backend chat account is configured.")

        candidates = [a for a in all_enabled if a.id not in skip_ids]
        if not candidates:
            candidates = all_enabled

        if config.chat.rotation_mode == "random":
            return _random.choice(candidates)

        account = candidates[self._next_index % len(candidates)]
        self._next_index = (self._next_index + 1) % len(candidates)
        return account

    @staticmethod
    def public_account(account: ChatAccountConfig) -> dict[str, object]:
        return {
            "id": account.id,
            "name": account.name,
            "enabled": account.enabled,
            "access_token": mask_secret(account.access_token),
            "session_token": mask_secret(account.session_token),
            "has_proxy": bool(account.proxy),
        }
