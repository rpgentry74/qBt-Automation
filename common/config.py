"""One configuration loader for the entire qBittorrent automation package.

No worker maintains its own INI or embeds credentials. Runtime records and logs
live in separate directories because they are outputs, not configuration.
"""
from __future__ import annotations

import configparser
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class Settings:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or ROOT / 'config.ini').resolve()
        if not self.path.is_file():
            raise FileNotFoundError(f'Missing {self.path}; copy config.ini.example to config.ini')
        self.data = configparser.ConfigParser(interpolation=None)
        if not self.data.read(self.path, encoding='utf-8'):
            raise ValueError(f'Could not read configuration {self.path}')
        if self.path.stat().st_mode & 0o077:
            # This check does not print any secret values.
            import warnings
            warnings.warn(f'Configuration readable by other users; run chmod 600 {self.path}')

    def get(self, section: str, key: str) -> str:
        value = self.data.get(section, key)
        return value.strip()

    def bool(self, section: str, key: str) -> bool:
        return self.data.getboolean(section, key)

    def integer(self, section: str, key: str) -> int:
        return self.data.getint(section, key)

    def number(self, section: str, key: str) -> float:
        return self.data.getfloat(section, key)

    def csv(self, section: str, key: str) -> tuple[str, ...]:
        """Comma-separated configuration values, empty elements omitted."""
        return tuple(x.strip() for x in self.get(section, key).split(',') if x.strip())

    def path_for(self, section: str, key: str) -> Path:
        value = os.path.expanduser(self.get(section, key))
        p = Path(value)
        return p if p.is_absolute() else ROOT / p

    def require(self, section: str, *keys: str) -> None:
        for k in keys:
            if not self.get(section, k):
                raise ValueError(f'Missing [{section}] {k} in {self.path}')
