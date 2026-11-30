"""Rotating per-component logs with one shared logging policy."""
import logging
import sys
from logging.handlers import RotatingFileHandler


def configure(cfg, component: str) -> logging.Logger:
    logger = logging.getLogger(f'qbt_automation.{component}')
    logger.setLevel(cfg.get('logging', 'level').upper())
    logger.propagate = False
    if logger.handlers:
        return logger
    folder = cfg.path_for('logging', 'directory')
    folder.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter('%(asctime)s [%(process)d] | %(levelname)s | %(message)s')
    fh = RotatingFileHandler(folder / f'{component}.log',
                             maxBytes=cfg.integer('logging', 'max_bytes'),
                             backupCount=cfg.integer('logging', 'backups'), encoding='utf-8')
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger
