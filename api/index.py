"""Vercel serverless entrypoint for the Buyera FastAPI application."""
from backend.main import app

# Vercel's Python runtime discovers this ASGI application as api/index.py.
