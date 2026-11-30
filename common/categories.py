"""The qBittorrent category determines the owning Arr application."""
from fnmatch import fnmatchcase


def matches_any(category: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(category.casefold(), pattern.casefold()) for pattern in patterns)


def arr_for_category(cfg, category: str) -> str | None:
    category = category.casefold().strip()
    tv = matches_any(category, cfg.csv('categories', 'sonarr'))
    movies = matches_any(category, cfg.csv('categories', 'radarr'))
    if tv == movies:
        return None
    return 'sonarr' if tv else 'radarr'
