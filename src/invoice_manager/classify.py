'''Classify uploaded invoices into seller-based brand folders.'''
from __future__ import annotations

import json
import logging
import ntpath
from pathlib import Path, PureWindowsPath

_LOG = logging.getLogger(__name__)

RULES_FILENAME = '分类规则.json'
DEFAULT_RULES = {
    '深度求索': 'deepseek',
    '火山引擎': '火山引擎',
    '通义云启': '千问',
    '通义千问': '千问',
    '腾讯云': 'WorkBuddy',
    '春田知韵': '豆包',
}
_INVALID = '<>:"/\\|?*'


def _safe_folder(value: str) -> str | None:
    text = ''.join(char for char in value if char not in _INVALID and ord(char) >= 32)
    text = text.strip().rstrip(' .')
    if not text or text in {'.', '..'}:
        return None
    reserved = (ntpath.isreserved(text) if hasattr(ntpath, 'isreserved')
                else PureWindowsPath(text).is_reserved())
    if reserved:
        return None
    return text[:60]


def load_rules(data_dir: Path) -> dict[str, str]:
    '''Read the editable rules file, creating it with defaults on first use.'''
    path = Path(data_dir) / RULES_FILENAME
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                return {key: value for key, value in raw.items()
                        if isinstance(key, str) and isinstance(value, str) and key.strip()}
        except (OSError, ValueError):
            _LOG.warning('Cannot read %s; using built-in classification rules', path)
    else:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULT_RULES, ensure_ascii=False, indent=2) + '\n',
                            encoding='utf-8')
        except OSError:
            _LOG.warning('Cannot create %s; using built-in classification rules', path)
    return dict(DEFAULT_RULES)


def folder_for_seller(seller: str | None, data_dir: Path) -> str | None:
    '''Return a safe brand folder for a seller, or None when no rule matches.'''
    if not seller:
        return None
    for keyword, folder in load_rules(data_dir).items():
        if keyword.strip() and keyword in seller:
            safe = _safe_folder(folder)
            if safe:
                return safe
    # No rule matched: create a folder named after the seller.
    return _safe_folder(seller)
