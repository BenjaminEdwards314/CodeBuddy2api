"""Persistent registry of per-account CodeBuddy API keys.

Keys are kept in ``config/api_keys.json`` next to the app's ``config.json``
(so it lives in the writable data directory in the packaged app and in the
repo checkout when running from source). The file is created with 0600
permissions because it contains plaintext credentials.

The file is deliberately separate from ``config/config.json``: the main app
only stores the single key it currently uses in ``CODEBUDDY_API_KEY``, while
this registry is the user's address book of keys for all accounts.
"""
import json
import logging
import os
import time
import uuid
from typing import Dict, List, Optional

logger = logging.getLogger("api_keys")

MAX_NAME_LEN = 80
MAX_NOTE_LEN = 200


def keys_file_path() -> str:
    override = os.environ.get("CODEBUDDY_API_KEYS_FILE")
    if override:
        return override
    return os.path.join("config", "api_keys.json")


def _load() -> List[Dict]:
    path = keys_file_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        logger.warning(f"Could not read {path}", exc_info=True)
        return []
    entries = data.get("keys") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    out = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        api_key = str(item.get("api_key") or "").strip()
        if not api_key:
            continue
        out.append({
            "id": str(item.get("id") or f"key_{uuid.uuid4().hex[:10]}"),
            "name": str(item.get("name") or "").strip() or "未命名账号",
            "api_key": api_key,
            "note": str(item.get("note") or "").strip(),
            "created_at": int(item.get("created_at") or 0),
            "updated_at": int(item.get("updated_at") or item.get("created_at") or 0),
        })
    return out


def _save(entries: List[Dict]) -> None:
    path = keys_file_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"keys": entries}, fh, indent=2, ensure_ascii=False)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _clean_name(value: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("账号名称不能为空。")
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"账号名称不能超过 {MAX_NAME_LEN} 个字符。")
    return name


def _clean_key(value: str) -> str:
    key = str(value or "").strip()
    if not key:
        raise ValueError("API Key 不能为空。")
    if any(ch.isspace() for ch in key):
        raise ValueError("API Key 不能包含空白字符。")
    return key


def _clean_note(value: Optional[str]) -> str:
    note = str(value or "").strip()
    if len(note) > MAX_NOTE_LEN:
        raise ValueError(f"备注不能超过 {MAX_NOTE_LEN} 个字符。")
    return note


def list_keys() -> List[Dict]:
    return _load()


def get_key(key_id: str) -> Optional[Dict]:
    for item in _load():
        if item["id"] == key_id:
            return item
    return None


def add_key(name: str, api_key: str, note: str = "") -> Dict:
    clean_name = _clean_name(name)
    clean_key = _clean_key(api_key)
    clean_note = _clean_note(note)
    entries = _load()
    for item in entries:
        if item["api_key"] == clean_key:
            raise ValueError(f"该 API Key 已存在（账号：{item['name']}）。")
        if item["name"].lower() == clean_name.lower():
            raise ValueError(f"账号名称 “{clean_name}” 已存在。")
    now = int(time.time())
    entry = {
        "id": f"key_{uuid.uuid4().hex[:10]}",
        "name": clean_name,
        "api_key": clean_key,
        "note": clean_note,
        "created_at": now,
        "updated_at": now,
    }
    entries.append(entry)
    _save(entries)
    logger.info(f"Added API key entry {entry['id']} ({clean_name})")
    return entry


def update_key(key_id: str, name: Optional[str] = None,
               api_key: Optional[str] = None, note: Optional[str] = None) -> Dict:
    entries = _load()
    index = next((i for i, item in enumerate(entries) if item["id"] == key_id), None)
    if index is None:
        raise KeyError("密钥不存在。")
    current = entries[index]
    new_name = _clean_name(current["name"] if name is None else name)
    new_key = _clean_key(current["api_key"] if api_key is None else api_key)
    new_note = _clean_note(current["note"] if note is None else note)

    for item in entries:
        if item["id"] == key_id:
            continue
        if item["api_key"] == new_key:
            raise ValueError(f"该 API Key 已存在于账号 “{item['name']}”。")
        if item["name"].lower() == new_name.lower():
            raise ValueError(f"账号名称 “{new_name}” 已存在。")

    current.update({
        "name": new_name,
        "api_key": new_key,
        "note": new_note,
        "updated_at": int(time.time()),
    })
    _save(entries)
    logger.info(f"Updated API key entry {key_id} ({new_name})")
    return dict(current)


def delete_key(key_id: str) -> Dict:
    entries = _load()
    index = next((i for i, item in enumerate(entries) if item["id"] == key_id), None)
    if index is None:
        raise KeyError("密钥不存在。")
    removed = entries.pop(index)
    _save(entries)
    logger.info(f"Deleted API key entry {key_id} ({removed.get('name')})")
    return removed
