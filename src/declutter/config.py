"""Where local data lives. Everything (secrets, tokens, cache) stays in one private folder."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

X_FROM = "digital-declutter"


@dataclass(frozen=True)
class Settings:
    home: Path

    @classmethod
    def load(cls, home: str | os.PathLike | None = None) -> Settings:
        raw = home or os.environ.get("DECLUTTER_HOME") or Path.home() / ".digital-declutter"
        path = Path(raw).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        try:
            path.chmod(0o700)
        except OSError:
            pass
        return cls(path)

    @property
    def db_path(self) -> Path:
        return self.home / "mail_cache.sqlite"

    @property
    def credentials_path(self) -> Path:
        return self.home / "credentials.json"

    @property
    def env_path(self) -> Path:
        return self.home / ".env"

    @property
    def report_dir(self) -> Path:
        return self.home / "reports"

    def token_path(self, name: str) -> Path:
        return self.home / f"token_{name}.json"
