"""Постоянно работающий сервис: принимает вебхуки и обрабатывает альбомы в фоне."""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import uvicorn
from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from muzikoved import __version__
from muzikoved.service import ATTENTION, Service

log = logging.getLogger(__name__)
_basic = HTTPBasic(auto_error=False)


class Worker(threading.Thread):
    """Один фоновый поток: альбомы обрабатываются по очереди."""

    def __init__(self, service: Service):
        super().__init__(name="worker", daemon=True)
        self.service = service
        self.wake = threading.Event()
        self.stopping = False

    def run(self) -> None:
        self.service.recover()
        while not self.stopping:
            for step in (
                self.service.scan_inbox,
                self.service.check_downloads,
                self.service.run_queue,
            ):
                try:
                    step()
                except Exception as exc:  # один сбой не должен остановить сервис
                    log.error("%s: %s", step.__name__, exc)
            self.wake.wait(self.service.settings.server.poll_seconds)
            self.wake.clear()

    def stop(self) -> None:
        self.stopping = True
        self.wake.set()


def create_app(service: Service, start_worker: bool = True) -> FastAPI:
    worker = Worker(service)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if start_worker:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="Музыковед", version=__version__, lifespan=lifespan)

    def check_password(
        credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic)],
    ) -> None:
        expected = service.settings.server.webhook_password
        given = credentials.password if credentials else ""
        if expected and not secrets.compare_digest(given.encode(), expected.encode()):
            raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})

    @app.get("/health")
    def health() -> dict[str, Any]:
        if start_worker and not worker.is_alive():
            raise HTTPException(503, "обработчик остановлен")
        return {"status": "ok", "attention": len(service.store.jobs(*ATTENTION))}

    @app.post("/webhook/lidarr", dependencies=[Depends(check_password)])
    def webhook(payload: Annotated[dict[str, Any], Body()]) -> dict[str, bool]:
        return {"accepted": service.on_webhook(payload)}

    return app


def serve(service: Service) -> None:
    server = service.settings.server
    if service.lidarr and not server.webhook_password:
        log.warning("пароль вебхука не задан: server.webhook_password")
    uvicorn.run(create_app(service), host=server.host, port=server.port, log_level="warning")
