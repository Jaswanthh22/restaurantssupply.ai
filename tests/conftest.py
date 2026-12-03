"""Tests never touch a real provider or a real database, whatever is in the developer's .env."""
import os
import tempfile

for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY", "OLLAMA_BASE_URL", "APP_ENV"):
    os.environ[k] = ""  # set, so load_dotenv(override=False) cannot fill it in
os.environ["PROVIDER_MODE"] = "mock"
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")
