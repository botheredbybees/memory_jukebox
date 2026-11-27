"""Settings, read from environment variables only."""

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """A required setting is missing."""


# Config field name -> environment variable name.
ENV_NAMES = {
    "db_path": "JUKEBOX_DB",
    "music_root": "JUKEBOX_MUSIC_ROOT",
    "gen_host": "JUKEBOX_GEN_HOST",
    "gen_model": "JUKEBOX_GEN_MODEL",
    "embed_host": "JUKEBOX_EMBED_HOST",
    "embed_model": "JUKEBOX_EMBED_MODEL",
    "pg_dsn": "JUKEBOX_PG_DSN",
}


def _env(name: str) -> str | None:
    value = os.environ.get(name)
    return value if value else None


@dataclass
class Config:
    db_path: Path
    music_root: Path | None = None
    gen_host: str | None = None
    gen_model: str | None = None
    embed_host: str | None = None
    embed_model: str = "nomic-embed-text"
    pg_dsn: str | None = None

    @classmethod
    def from_env(cls) -> "Config":
        """Build a Config. Only JUKEBOX_DB is required here; each command
        checks the other fields it uses with `need`."""
        db = _env(ENV_NAMES["db_path"])
        if db is None:
            raise ConfigError(f"{ENV_NAMES['db_path']} is not set")
        music_root = _env(ENV_NAMES["music_root"])
        return cls(
            db_path=Path(db),
            music_root=Path(music_root) if music_root else None,
            gen_host=_env(ENV_NAMES["gen_host"]),
            gen_model=_env(ENV_NAMES["gen_model"]),
            embed_host=_env(ENV_NAMES["embed_host"]),
            embed_model=_env(ENV_NAMES["embed_model"]) or "nomic-embed-text",
            pg_dsn=_env(ENV_NAMES["pg_dsn"]),
        )

    def need(self, field: str):
        """Return the field's value, or raise ConfigError naming its env variable."""
        if field not in ENV_NAMES:
            raise ConfigError(f"unknown config field {field!r}")
        value = getattr(self, field)
        if value is None or value == "":
            raise ConfigError(f"{ENV_NAMES[field]} is not set (needed for {field})")
        return value
