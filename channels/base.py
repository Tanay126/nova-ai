"""Every interface (web chat now, Telegram in Phase 5, voice later) is a Channel.

All channels feed one agent, one memory and one conversation thread, so a
chat started on the laptop can continue on the phone.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass
class IncomingMessage:
    channel: str
    text: str
    received_at: datetime


class Channel(Protocol):
    name: str

    async def send(self, text: str) -> None: ...
