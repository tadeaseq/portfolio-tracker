from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/data/portfolio.db - one file, no database server needed
DEFAULT_DB_FILE = Path(__file__).resolve().parents[2] / "data" / "portfolio.db"


class Settings(BaseSettings):
    """
    Central app config. Values are pulled from environment variables
    (or a .env file in the backend/ folder during local development).
    """

    app_name: str = "Portfolio Tracker"
    # SQLite file by default; for Postgres set e.g.
    # DATABASE_URL=postgresql://user:password@localhost:5432/portfolio_tracker
    database_url: str = f"sqlite:///{DEFAULT_DB_FILE}"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
