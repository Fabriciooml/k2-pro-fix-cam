"""System composition and ASGI app factory."""

from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi_component import create_app
from prometheus_component import Metrics
from python_components import System

from .config import Config
from .frames import Frames
from .printer import Printer
from .web import Web


def build_system(config: Config | None = None) -> System:
    return System(
        {
            "config": config or Config(),
            "metrics": Metrics(namespace="k2cam"),
            "printer": Printer().using(["config"]),
            "frames": Frames().using(["config", "printer", "metrics"]),
            "web": Web().using(["config", "frames"]),
        }
    )


def build_app(system: System | None = None) -> FastAPI:
    system = system or build_system()
    level = system.get_component("config").settings.log_level.upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app(
        system,
        configure=lambda app: system.get_component("metrics").instrument(app),
        title="K2 Pro camera",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
