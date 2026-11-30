"""Environment-driven configuration."""

from __future__ import annotations

import ipaddress
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from python_components import Component


class Settings(BaseSettings):
    """All printer-specific and deployment-specific knobs, read from env vars."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    printer_ip: str = Field(description="IPv4 address of the printer on the local network.")
    printer_protocol: Literal["token", "legacy"] = "token"
    printer_ws_port: int = Field(9999, ge=1, le=65535)
    printer_legacy_port: int = Field(8000, ge=1, le=65535)

    idle_timeout: float = Field(
        30.0, description="Seconds to keep the printer session after the last viewer leaves."
    )
    feed_max_fps: float = Field(15.0, gt=0, le=60)
    jpeg_quality: int = Field(80, ge=1, le=100)
    snapshot_timeout: float = Field(10.0, gt=0)
    stall_timeout: float = Field(20.0, gt=0, description="Seconds without frames before a retry.")

    reconnect_max_backoff: float = Field(30.0, gt=0, description="Cap for retry backoff, seconds.")

    host: str = "0.0.0.0"
    port: int = Field(8080, ge=1, le=65535)
    log_level: str = "INFO"

    @field_validator("printer_ip")
    @classmethod
    def _private_ipv4(cls, value: str) -> str:
        try:
            addr = ipaddress.IPv4Address(value.strip())
        except ValueError as exc:
            raise ValueError("PRINTER_IP must be an IPv4 address") from exc
        if not addr.is_private:
            raise ValueError("PRINTER_IP must be a private (LAN) address")
        return str(addr)


class Config(Component):
    """Holds validated settings so other components can depend on ``config``."""

    def __init__(self, settings: Settings | None = None):
        super().__init__()
        self.settings = settings or Settings()  # type: ignore[call-arg]

    def start(self) -> None:
        pass

    def shutdown(self) -> None:
        pass
