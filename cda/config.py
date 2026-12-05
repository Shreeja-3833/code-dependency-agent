import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    model: str              # Approach A (and the default for anything else)
    agent_model: str        # Approach B: a stronger model by choice (DECISIONS.md D-27)
    embedding_model: str
    data_dir: Path


def get_settings() -> Settings:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set. Copy .env.example to .env and add your key.")
    return Settings(
        openai_api_key=key,
        model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini"),
        agent_model=os.getenv("OPENAI_AGENT_MODEL", "gpt-4.1"),
        embedding_model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"),
        data_dir=ROOT / "data",
    )
