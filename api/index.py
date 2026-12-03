"""Vercel entry point. Vercel runs this file as a Python serverless function; every URL is rewritten here
(see vercel.json) and handled by the same FastAPI app used locally."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # so `import app` finds the project package

from app.api import app  # noqa: E402,F401  (Vercel looks for a module-level `app`)
