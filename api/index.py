"""Vercel Python Serverless Entrypoint exporting FastAPI `app`."""

from backend.main import app

__all__ = ["app"]
