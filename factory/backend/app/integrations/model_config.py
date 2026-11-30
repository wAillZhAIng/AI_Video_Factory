"""Persistent, local configuration for the collector and prompt workers."""

import asyncio
import json
import os
from pathlib import Path
import tempfile
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.integrations.file_lock import lock_file


ModelScope = Literal["collector", "background"]
PROVIDERS = {"collector": ("product", "semantic"), "background": ("prompt",)}
LEGACY_PREFIXES = {"product": "product_match", "semantic": "semantic", "prompt": "prompt"}
LEGACY_KEY_ENV = {
    "product": "TIKTOK_AUTO_PRODUCT_VISION_API_KEY",
    "semantic": "TIKTOK_AUTO_SEMANTIC_VISION_API_KEY",
    "prompt": "VIDEO_AUTO_PROMPT_API_KEY",
}
WORKER_KEY_ENV = {name: f"STUDIO_{name.upper()}_API_KEY" for name in LEGACY_PREFIXES}
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_REQUEST_BYTES = 32 * 1024


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: Literal["product", "semantic", "prompt"]
    base_url: str = Field(max_length=2048)
    model: str = Field(max_length=256)
    api_key: SecretStr | None = Field(default=None, max_length=4096)


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    providers: list[ProviderConfig] = Field(min_length=1, max_length=2)


def endpoint_origin(url):
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.scheme not in {"https", "http"} or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or "?" in url or "#" in url or "\\" in url
            or any(character.isspace() or ord(character) < 32 for character in url)):
        raise ValueError("invalid endpoint")
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def validate_endpoint(url, scope):
    scheme, host, _ = endpoint_origin(url)
    if scheme == "http" and (scope == "collector" or host not in LOOPBACK):
        raise ValueError("HTTPS required")
    return url.rstrip("/")


def same_origin(first, second):
    try:
        return endpoint_origin(first) == endpoint_origin(second)
    except ValueError:
        return False


def config_values(path, separator, *, names):
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, separator_found, value = line.strip().partition(separator)
            if separator_found and key.strip() in names:
                value = value.split(" #", 1)[0] if separator == ":" else value
                values[key.strip()] = value.strip().strip("\"'")
    return values


def legacy_config(root, scope):
    fields = {f"{LEGACY_PREFIXES[name]}_api_{suffix}" for name in PROVIDERS[scope]
              for suffix in ("base_url", "model", "key_env")}
    if scope == "background":
        fields.add("prompt_api_key")
    config = config_values(root / "config.yaml", ":", names=fields)
    accepted_env = {LEGACY_KEY_ENV[name] for name in PROVIDERS[scope]}
    environment = config_values(root / ".env", "=", names=accepted_env)
    if scope == "collector":
        environment.update({name: os.environ[name] for name in accepted_env if name in os.environ})
    result = {}
    for name in PROVIDERS[scope]:
        prefix = LEGACY_PREFIXES[name] + "_api_"
        api_key_env = config.get(prefix + "key_env", LEGACY_KEY_ENV[name])
        base_url = config.get(prefix + "base_url", "")
        # Do not return credentials embedded in an old URL.
        if base_url:
            try:
                base_url = validate_endpoint(base_url, scope)
            except ValueError:
                base_url = ""
        result[name] = {"base_url": base_url, "model": config.get(prefix + "model", ""),
                        "api_key": config.get(prefix + "key") or environment.get(api_key_env, "")}
    if scope == "collector" and not config.get("semantic_api_key_env", LEGACY_KEY_ENV["semantic"]):
        product, semantic = result["product"], result["semantic"]
        if same_origin(semantic["base_url"] or product["base_url"], product["base_url"]):
            semantic["inherits_product_key"] = True
    return result


def config_path(storage_root, scope):
    return Path(storage_root).resolve() / "model-config" / f"{scope}.json"


def saved_config(storage_root, scope):
    path = config_path(storage_root, scope)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("invalid model configuration path")
    try:
        with path.open(encoding="utf-8") as handle:
            document = ModelConfig.model_validate_json(handle.read(MAX_REQUEST_BYTES + 1))
    except FileNotFoundError:
        return None
    result = validated_providers(document, scope)
    required = ("product",) if scope == "collector" else ("prompt",)
    if any(not result[name]["api_key"] for name in required):
        raise ValueError("incomplete saved model configuration")
    if scope == "collector" and not result["semantic"]["api_key"]:
        product, semantic = result["product"], result["semantic"]
        if not same_origin(semantic["base_url"] or product["base_url"], product["base_url"]):
            raise ValueError("incomplete saved semantic configuration")
        semantic["inherits_product_key"] = True
    return result


def validated_providers(document, scope):
    if sorted(item.id for item in document.providers) != sorted(PROVIDERS[scope]):
        raise ValueError("unexpected provider identities")
    result = {}
    for provider in document.providers:
        url, model = provider.base_url, provider.model
        if provider.id != "semantic" and (not url or not model):
            raise ValueError("missing provider address or model")
        key = provider.api_key.get_secret_value().strip() if provider.api_key else ""
        if any(ord(character) < 32 or ord(character) == 127 for character in model):
            raise ValueError("invalid model characters")
        if any(not 33 <= ord(character) <= 126 for character in key):
            raise ValueError("invalid characters")
        result[provider.id] = {"base_url": validate_endpoint(url, scope) if url else "", "model": model, "api_key": key}
    return result


def model_environment(storage_root, scope):
    """Build a snapshot for one subprocess. Secret values stay out of JSON overrides."""
    saved = saved_config(storage_root, scope)
    if saved is None:
        return {}
    overrides, environment = {}, {}
    for name in PROVIDERS[scope]:
        provider = saved[name]
        prefix = LEGACY_PREFIXES[name] + "_api_"
        key_env = WORKER_KEY_ENV["product"] if provider.get("inherits_product_key") else WORKER_KEY_ENV[name]
        if provider["api_key"]:
            environment[key_env] = provider["api_key"]
        overrides.update({prefix + "base_url": provider["base_url"], prefix + "model": provider["model"],
                          prefix + "key_env": key_env})
    if scope == "background":
        overrides["prompt_api_key"] = ""
    environment[f"STUDIO_{scope.upper()}_MODEL_OVERRIDES"] = json.dumps(overrides)
    return environment


def public_config(providers, scope):
    result = []
    for name in PROVIDERS[scope]:
        provider = providers[name]
        row = {"id": name, "base_url": provider["base_url"], "model": provider["model"],
               "has_api_key": bool(provider["api_key"])}
        if provider.get("inherits_product_key"):
            row.update(inherits_product_key=True, has_api_key=bool(providers["product"]["api_key"]))
        result.append(row)
    return {"providers": result}


def store_config(settings, root, scope, new):
    target = config_path(settings.storage_root, scope)
    if target.parent.is_symlink():
        raise ValueError("invalid model configuration directory")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = target.with_suffix(".lock")
    with os.fdopen(os.open(lock_path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600), "ab") as lock:
        lock_file(lock)
        current = saved_config(settings.storage_root, scope)
        if current is None:
            current = legacy_config(root, scope)
        for name in PROVIDERS[scope]:
            provider, previous = new[name], current[name]
            if provider["api_key"]:
                continue
            new_url, old_url = provider["base_url"], previous["base_url"]
            if name == "semantic":
                new_url = new_url or new["product"]["base_url"]
                old_url = old_url or current["product"]["base_url"]
            if previous["api_key"]:
                if not same_origin(new_url, old_url):
                    raise HTTPException(422, {"code": "MODEL_API_KEY_FOR_NEW_ORIGIN", "provider": name,
                        "message": "API 服务地址已更换，请为该服务填写密钥。"})
                provider["api_key"] = previous["api_key"]
            elif name == "semantic" and same_origin(new_url, new["product"]["base_url"]):
                provider["inherits_product_key"] = True
            else:
                raise HTTPException(422, {"code": "MODEL_API_KEY_REQUIRED", "provider": name,
                    "message": "请填写此模型的 API 密钥。"})
        payload = {"providers": [{"id": name, **{key: new[name][key] for key in ("base_url", "model", "api_key")}}
                                 for name in PROVIDERS[scope]]}
        descriptor, filename = tempfile.mkstemp(dir=target.parent)
        temporary = Path(filename)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return public_config(new, scope)


def create_model_config_router(settings, readiness):
    router = APIRouter(prefix="/api/model-config", tags=["model-config"])
    roots = {"collector": settings.legacy_tiktok_auto_root, "background": settings.legacy_video_auto_root}

    @router.get("/{scope}")
    def get_config(scope: ModelScope):
        try:
            current = saved_config(settings.storage_root, scope)
            if current is None:
                current = legacy_config(roots[scope], scope)
        except (OSError, ValueError):
            raise HTTPException(503, "本机 API 配置暂时无法读取。") from None
        return JSONResponse(public_config(current, scope), headers={"Cache-Control": "no-store"})

    @router.put("/{scope}")
    async def put_config(scope: ModelScope, request: Request):
        try:
            actual = endpoint_origin(request.headers.get("origin", ""))
            expected = endpoint_origin(settings.frontend_origin)
        except ValueError:
            raise HTTPException(403, "请在本机工作台保存 API 配置。") from None
        if actual != expected and not (actual[1] in LOOPBACK and expected[1] in LOOPBACK
                                       and (actual[0], actual[2]) == (expected[0], expected[2])):
            raise HTTPException(403, "请在本机工作台保存 API 配置。")
        try:
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                    raise ValueError("payload too large")
                body.extend(chunk)
            new = validated_providers(ModelConfig.model_validate_json(body), scope)
        except (ValidationError, ValueError):
            raise HTTPException(422, "请核对 API 地址、模型名称和密钥格式。") from None
        try:
            result = await asyncio.to_thread(store_config, settings, roots[scope], scope, new)
        except (OSError, ValueError):
            raise HTTPException(503, "本机 API 配置暂时无法保存。") from None
        readiness.invalidate_model_config()
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    return router
