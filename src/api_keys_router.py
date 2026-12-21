"""API Key Management Router.

Lets the admin panel keep a registry of per-account CodeBuddy API keys, check
whether a key really works against upstream, and switch which saved key the
main app uses in API Key mode.
"""
import json
import logging
import time
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from config import (
    get_codebuddy_api_endpoint,
    get_codebuddy_api_key,
    get_codebuddy_auth_mode,
    update_settings,
)
from .auth import authenticate
from .api_key_manager import (
    add_key,
    delete_key,
    get_key,
    list_keys,
    update_key,
)

logger = logging.getLogger("api_keys")
router = APIRouter()

_PROBE_MODELS = ("hy4flash-free", "hy4flash", "hy4std")
_PROBE_TIMEOUT = 20.0
_PROBE_MAX_TOKENS = 8


class ApiKeyCreate(BaseModel):
    name: str = ""
    api_key: str = ""
    note: str = ""


class ApiKeyUpdate(BaseModel):
    name: Optional[str] = None
    api_key: Optional[str] = None
    note: Optional[str] = None


def _mask_key(value: str) -> str:
    key = str(value or "")
    if len(key) <= 12:
        return key[:2] + "*" * max(len(key) - 4, 4) + key[-2:]
    return key[:6] + "*" * 6 + key[-4:]


def _usage_for(api_key: str) -> Dict[str, Any]:
    """Where this key is referenced: main app config and API-Key instances."""
    active = get_codebuddy_api_key()
    is_main = bool(active and api_key == active)
    instances: List[str] = []
    try:
        from .instance_manager import load_registry
        for record in load_registry():
            if (record.get("auth_mode") == "api_key"
                    and str(record.get("api_key") or "").strip() == api_key):
                instances.append(record.get("name") or record.get("id") or "未命名实例")
    except Exception:
        logger.debug("Could not read instance registry", exc_info=True)
    return {
        "is_main": is_main,
        "main_auth_mode": get_codebuddy_auth_mode(),
        "instances": instances,
    }


def _serialize(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        **entry,
        "api_key_masked": _mask_key(entry.get("api_key", "")),
        "usage": _usage_for(entry.get("api_key", "")),
    }


_seeded = False


def _ensure_seeded() -> None:
    """Import the main app's existing API key once so it appears in the list."""
    global _seeded
    if _seeded:
        return
    _seeded = True
    try:
        if list_keys():
            return
        current = get_codebuddy_api_key()
        if not current:
            return
        add_key("默认账号", current, "从主应用配置自动导入")
        logger.info("Imported current main-app API key into key registry")
    except Exception:
        logger.warning("Could not seed API key registry", exc_info=True)


def _sync_main_key(old_key: str, new_key: Optional[str]) -> bool:
    """Keep CODEBUDDY_API_KEY in sync when the active registry entry changes."""
    current = get_codebuddy_api_key()
    if not current or current != old_key:
        return False
    try:
        update_settings({"CODEBUDDY_API_KEY": new_key or ""})
        return True
    except Exception:
        logger.warning("Could not sync main app API key", exc_info=True)
        return False


@router.get("/keys", summary="List saved per-account API keys")
async def list_api_keys(_token: str = Depends(authenticate)) -> Dict[str, Any]:
    _ensure_seeded()
    keys = [_serialize(item) for item in list_keys()]
    return {"keys": keys, "count": len(keys)}


@router.post("/keys", summary="Add a per-account API key")
async def create_api_key(payload: ApiKeyCreate,
                         _token: str = Depends(authenticate)) -> Dict[str, Any]:
    _ensure_seeded()
    try:
        entry = add_key(payload.name, payload.api_key, payload.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"message": f"已添加账号 “{entry['name']}” 的密钥。", "key": _serialize(entry)}


@router.put("/keys/{key_id}", summary="Update a saved API key")
async def update_api_key(key_id: str, payload: ApiKeyUpdate,
                         _token: str = Depends(authenticate)) -> Dict[str, Any]:
    old = get_key(key_id)
    if old is None:
        raise HTTPException(status_code=404, detail="密钥不存在。")
    try:
        updated = update_key(
            key_id,
            name=payload.name,
            api_key=payload.api_key,
            note=payload.note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    synced = _sync_main_key(old["api_key"], updated["api_key"])
    message = "密钥已更新。"
    if synced:
        message += " 主应用使用的 API Key 已同步更新。"
    return {"message": message, "key": _serialize(updated), "main_synced": synced}


@router.delete("/keys/{key_id}", summary="Delete a saved API key")
async def remove_api_key(key_id: str,
                         _token: str = Depends(authenticate)) -> Dict[str, Any]:
    old = get_key(key_id)
    if old is None:
        raise HTTPException(status_code=404, detail="密钥不存在。")
    removed = delete_key(key_id)
    synced = _sync_main_key(removed["api_key"], "")
    message = f"已删除账号 “{removed['name']}” 的密钥。"
    if synced:
        message += " 该密钥正被主应用使用，已一并清空主应用的 API Key。"
    return {"message": message, "main_cleared": synced}


@router.post("/keys/{key_id}/activate", summary="Use this key for the main app")
async def activate_api_key(key_id: str,
                           _token: str = Depends(authenticate)) -> Dict[str, Any]:
    entry = get_key(key_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="密钥不存在。")
    try:
        update_settings({
            "CODEBUDDY_API_KEY": entry["api_key"],
            "CODEBUDDY_AUTH_MODE": "api_key",
        })
    except Exception as exc:
        logger.error(f"Could not activate API key {key_id}: {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"设为主应用密钥失败：{exc}")
    return {
        "message": f"已将账号 “{entry['name']}” 的密钥设为主应用密钥（API Key 模式）。",
        "key": _serialize(entry),
    }


def _extract_error_message(parsed: Any) -> str:
    if not isinstance(parsed, dict):
        return ""
    for key in ("msg", "message", "error_msg", "detail"):
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    err = parsed.get("error")
    if isinstance(err, dict):
        for key in ("msg", "message", "error_msg"):
            value = err.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        data = err.get("data")
        if isinstance(data, dict):
            for key in ("msg", "message"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    elif isinstance(err, str) and err.strip():
        return err.strip()
    return ""


async def _probe_api_key_once(api_key: str, model: str) -> Dict[str, Any]:
    from .codebuddy_api_client import codebuddy_api_client
    from .codebuddy_router import get_http_client

    host = str(get_codebuddy_api_endpoint()).rstrip("/")
    url = f"{host}/v2/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "回复：ok"},
        ],
        "max_tokens": _PROBE_MAX_TOKENS,
        "stream": True,
    }
    try:
        headers = codebuddy_api_client.generate_codebuddy_headers(
            auth={"type": "api_key", "api_key": api_key},
            user_id="anonymous",
            base_url=host,
        )
    except Exception:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-API-Key": api_key,
            "Content-Type": "application/json",
        }
    headers["Accept"] = "text/event-stream"

    started = time.time()
    try:
        client = await get_http_client()
        async with client.stream(
            "POST", url, json=payload, headers=headers, timeout=_PROBE_TIMEOUT
        ) as resp:
            status = resp.status_code
            body = await resp.aread()
            latency_ms = int((time.time() - started) * 1000)

            if status == 200:
                text = body.decode("utf-8", "replace")
                sample = ""
                reasoning_only = ""
                for line in text.splitlines():
                    if not line.startswith("data: "):
                        continue
                    chunk = line[6:].strip()
                    if chunk in ("", "[DONE]"):
                        continue
                    try:
                        obj = json.loads(chunk)
                        delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                        piece = delta.get("content") or ""
                        if piece:
                            sample += piece
                        elif delta.get("reasoning_content"):
                            reasoning_only += delta["reasoning_content"]
                        if len(sample) >= 40:
                            break
                    except Exception:
                        continue
                if not sample and reasoning_only:
                    sample = reasoning_only
                sample = sample.strip()[:40]
                return {
                    "valid": True,
                    "reason": "OK（已收到正常输出）" if sample else "OK（200，但本次无文本输出）",
                    "sample": sample,
                    "latency_ms": latency_ms,
                }

            detail = ""
            try:
                parsed = json.loads(body.decode("utf-8", "replace"))
                detail = _extract_error_message(parsed) or str(parsed)[:120]
            except Exception:
                detail = body.decode("utf-8", "replace")[:120]

            if status == 401:
                return {"valid": False, "reason": "无效：401 未授权（API Key 错误或已失效）", "latency_ms": latency_ms}
            if status == 403:
                return {"valid": False, "reason": "无效：403 被拒绝（API Key 无权访问或已禁用）", "latency_ms": latency_ms}
            if status == 429:
                low = detail.lower()
                if "14018" in detail or "credits" in low or "exhausted" in low or "额度" in detail:
                    return {
                        "valid": False,
                        "reason": f"额度已耗尽（429）{detail[:60]}",
                        "latency_ms": latency_ms,
                    }
                return {"valid": True, "reason": "可用，但当前被限流（429）", "latency_ms": latency_ms}
            if status == 400:
                low = detail.lower()
                if "model" in low or "service info" in low or "11102" in detail:
                    return {
                        "valid": False,
                        "reason": f"该模型不可用（{detail[:60]}）",
                        "latency_ms": latency_ms,
                        "retry": True,
                    }
                return {
                    "valid": False,
                    "reason": f"无法确认可用性（400：{detail[:80]}）",
                    "latency_ms": latency_ms,
                }
            return {
                "valid": False,
                "reason": f"HTTP {status}：{detail[:100]}",
                "latency_ms": latency_ms,
            }
    except httpx.TimeoutException:
        return {"valid": False, "reason": f"校验超时（>{_PROBE_TIMEOUT:.0f}s）",
                "latency_ms": int((time.time() - started) * 1000)}
    except Exception as exc:
        return {"valid": False, "reason": f"{type(exc).__name__}: {exc}",
                "latency_ms": int((time.time() - started) * 1000)}


async def _probe_api_key(api_key: str) -> Dict[str, Any]:
    unavailable: List[str] = []
    last: Dict[str, Any] = {}
    for model in _PROBE_MODELS:
        outcome = await _probe_api_key_once(api_key, model)
        last = outcome
        if outcome.get("retry"):
            unavailable.append(f"{model}: {outcome.get('reason', '')}")
            continue
        outcome["model"] = model
        if unavailable and outcome.get("valid"):
            outcome["reason"] = (
                f"{outcome['reason']}（{len(unavailable)} 个模型不可用，改用 {model}）"
            )
        return outcome
    return {
        "valid": False,
        "reason": "所有探测模型均不可用 — " + "；".join(unavailable)[:160],
        "latency_ms": last.get("latency_ms", 0),
        "model": _PROBE_MODELS[-1],
    }


@router.post("/keys/{key_id}/test", summary="Probe a saved API key against upstream")
async def test_api_key(key_id: str,
                       _token: str = Depends(authenticate)) -> Dict[str, Any]:
    entry = get_key(key_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="密钥不存在。")
    outcome = await _probe_api_key(entry["api_key"])
    logger.info(
        f"API key test {key_id} ({entry['name']}): "
        f"{'valid' if outcome.get('valid') else 'invalid'}"
    )
    return {"id": key_id, **outcome}
