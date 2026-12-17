"""Unified launcher for V-CloudHeal Control Plane Orchestrator & NOC Dashboard."""

from __future__ import annotations

import logging
import os

import uvicorn

from backend.orchestrator.config import settings


def main() -> None:
    host = os.getenv("ORCHESTRATOR_HOST", settings.host)
    port = int(os.getenv("ORCHESTRATOR_PORT", settings.port))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    print(f"Starting V-CloudHeal Orchestrator & Dashboard on http://{host}:{port}")
    print(f"Mode: {settings.mode.upper()} | Database: {settings.database_url}")
    uvicorn.run(
        "backend.orchestrator.main:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
