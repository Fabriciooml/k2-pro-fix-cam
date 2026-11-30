import uvicorn

from .app import build_app
from .config import Settings


def main() -> None:
    settings = Settings()  # type: ignore[call-arg]
    uvicorn.run(build_app(), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
