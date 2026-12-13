"""Entry point. Railway runs `uvicorn main:app --host 0.0.0.0 --port $PORT`."""

from __future__ import annotations

import os

import uvicorn

from app.server import create_app

app = create_app()


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
