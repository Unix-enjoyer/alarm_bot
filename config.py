"""Загрузка настроек без вывода секретного токена в консоль."""

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    bot_token: str
    group_chat_id: int
    alarm_interval: float


def load_settings(env_file: Path | None = None) -> Settings:
    # .env ищем рядом с config.py, а не в случайной рабочей папке.
    load_dotenv(env_file or Path(__file__).with_name(".env"), override=False)

    token = os.getenv("BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ConfigError("BOT_TOKEN отсутствует или имеет неверный формат. Проверьте .env.")

    try:
        group_id = int(os.getenv("GROUP_CHAT_ID", "").strip())
    except ValueError:
        raise ConfigError("GROUP_CHAT_ID должен быть целым числом, например -1001234567890.") from None
    if group_id >= 0:
        raise ConfigError("GROUP_CHAT_ID должен быть отрицательным ID группы или супергруппы.")

    try:
        interval = float(os.getenv("ALARM_INTERVAL", "3"))
    except ValueError:
        raise ConfigError("ALARM_INTERVAL должен быть числом (не менее 3 секунд).") from None
    if not math.isfinite(interval) or interval < 3:
        raise ConfigError("ALARM_INTERVAL должен быть не менее 3 секунд из-за лимитов Telegram.")

    return Settings(token, group_id, interval)
