import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from string import Template
from typing import Any

import httpx
import litellm
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from litellm import acompletion, atext_completion
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, ValidationError


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class ModelTarget:
    model: str
    api_base: str
    api_key: str


@dataclass
class RouterSettings:
    app_host: str
    app_port: int
    log_level: str
    request_timeout_sec: int
    stream_request_timeout_sec: int
    group_name: str  # default group (first entry in model_groups)
    targets: dict[str, ModelTarget]


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[dict[str, Any]] | None = None
    prompt: str | None = None
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None
    chat_template_kwargs: dict[str, Any] | None = None
    extra_body: dict[str, Any] | None = None

    model_config = ConfigDict(extra="allow")


class CompletionRequest(BaseModel):
    model: str | None = None
    prompt: str | list[str] | None = None
    suffix: str | None = None
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None
    stop: str | list[str] | None = None
    extra_body: dict[str, Any] | None = None

    model_config = ConfigDict(extra="allow")


class RouterError(Exception):
    pass


class ContextWindowError(RouterError):
    pass


AUDIT_SENSITIVE_KEYS = {
    "api_key",
    "authorization",
    "cookie",
    "proxy_api_key",
    "token",
}
UPSTREAM_DROPPED_FIELDS = {
    "api_base",
    "api_key",
    "api_version",
    "base_url",
    "model",
    "reasoning_effort",
    "timeout",
}
AUDIT_LOCK = threading.Lock()


COMPLETED_REQUESTS_TOTAL = Counter(
    "completed_requests_total",
    "Completed chat completion requests",
    ["status_code", "model_group"],
)

ROUTING_DECISIONS_TOTAL = Counter(
    "routing_decisions_total",
    "Routing decisions made by the gateway",
    ["strategy", "decision"],
)

MODEL_USAGE_TOTAL = Counter(
    "model_usage_total",
    "Number of upstream model invocations",
    ["model_group"],
)

ROUTING_DURATION_SECONDS = Histogram(
    "routing_duration_seconds",
    "End-to-end routing duration in seconds",
    ["model_group", "status_code"],
)


def setup_logger(level: str) -> logging.Logger:
    logger = logging.getLogger("litellm-router")
    logger.setLevel(level.upper())
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def env_expand(value: str) -> str:
    return Template(value).safe_substitute(os.environ)


def load_config() -> RouterSettings:
    config_path = os.getenv("LITELLM_CONFIG_PATH", "/app/litellm_config.yaml")
    with open(config_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    groups = raw.get("model_groups", {})
    if not groups:
        raise RuntimeError(
            "litellm_config.yaml must define at least one entry under model_groups"
        )

    targets: dict[str, ModelTarget] = {}
    for group_name, raw_target in groups.items():
        # Environment overrides follow the group name:
        # qwen3.8-flash-next -> QWEN38_FLASH_NEXT_MODEL / _API_BASE / _API_KEY
        prefix = group_name.upper().replace(".", "").replace("-", "_")
        target = ModelTarget(
            os.getenv(f"{prefix}_MODEL", env_expand(str(raw_target.get("model", "")))),
            os.getenv(f"{prefix}_API_BASE", env_expand(str(raw_target.get("api_base", "")))),
            os.getenv(f"{prefix}_API_KEY", env_expand(str(raw_target.get("api_key", "sk-local")))),
        )
        if not target.model or not target.api_base or "${" in f"{target.model}{target.api_base}":
            raise RuntimeError(
                f"model_groups.{group_name} is not fully resolved; check {prefix}_MODEL and "
                f"{prefix}_API_BASE in the environment or .env"
            )
        targets[group_name] = target

    # The first group is the default: unknown model names keep the original
    # single-model fallback behaviour, and readiness depends only on it.
    default_group = next(iter(targets))

    return RouterSettings(
        app_host=os.getenv("APP_HOST", "0.0.0.0"),
        app_port=int(os.getenv("APP_PORT", "4000")),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        request_timeout_sec=int(os.getenv("REQUEST_TIMEOUT_SEC", "180")),
        stream_request_timeout_sec=int(os.getenv("STREAM_REQUEST_TIMEOUT_SEC", "1800")),
        group_name=default_group,
        targets=targets,
    )


settings = load_config()
litellm.drop_params = True
logger = setup_logger(settings.log_level)
app = FastAPI(title="LiteLLM Local Router", version="2.1.0")
audit_enabled = parse_bool(os.getenv("LLM_AUDIT_LOG", "false"), False)
audit_path = os.getenv("LLM_AUDIT_LOG_PATH", "/app/logs/llm-requests.jsonl")
audit_max_chars = int(os.getenv("LLM_AUDIT_LOG_MAX_CHARS", "100000"))
audit_max_bytes = int(os.getenv("LLM_AUDIT_LOG_MAX_BYTES", "52428800"))
MODELS_CACHE_TTL_SEC = int(os.getenv("MODELS_CACHE_TTL_SEC", "3600"))
MODELS_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def audit_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if key.lower() in AUDIT_SENSITIVE_KEYS else audit_safe(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [audit_safe(item) for item in value]
    if isinstance(value, str) and len(value) > audit_max_chars:
        return value[:audit_max_chars] + "...[truncated]"
    return value


def audit_event(event: str, **fields: Any) -> None:
    if not audit_enabled:
        return

    record = audit_safe({
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": event,
        **fields,
    })
    try:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with AUDIT_LOCK:
            os.makedirs(os.path.dirname(audit_path) or ".", exist_ok=True)
            if os.path.exists(audit_path) and os.path.getsize(audit_path) + len(line.encode("utf-8")) + 1 > audit_max_bytes:
                os.replace(audit_path, f"{audit_path}.1")
            with open(audit_path, "a", encoding="utf-8") as audit_file:
                audit_file.write(line + "\n")
    except Exception as exc:
        logger.warning(json.dumps({"event": "audit_log_error", "error": str(exc)}))


def log_event(event: str, **fields: Any) -> None:
    payload = {
        "ts_ms": now_ms(),
        "event": event,
        **fields,
    }
    logger.info(json.dumps(payload, ensure_ascii=False))


def extract_prompt_text(body: ChatCompletionRequest | CompletionRequest) -> str:
    if isinstance(body.prompt, list):
        return "\n".join(str(part) for part in body.prompt)
    if body.prompt:
        return body.prompt

    messages = getattr(body, "messages", None)
    if not messages:
        return ""

    chunks: list[str] = []
    for msg in messages:
        role = str(msg.get("role", ""))
        if role not in {"user", "system", "assistant"}:
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text", "")
                    if isinstance(text, str):
                        chunks.append(text)
    return "\n".join(chunks)


def resolve_route(requested_model: str | None) -> tuple[str, ModelTarget, str]:
    # The public model id of a group is its name; the requested name may also be the
    # upstream model id (with or without provider prefix). Unknown or missing names
    # fall back to the default group, preserving the single-model gateway behaviour.
    requested = (requested_model or "").strip().lower()
    matched_group: str | None = None
    for group_name, target in settings.targets.items():
        canonical = {
            group_name.lower(),
            target.model.lower(),
            target.model.split("/", 1)[-1].lower(),
        }
        if requested and requested in canonical:
            matched_group = group_name
            break

    if matched_group is not None:
        strategy = "explicit"
        decision = matched_group
    else:
        strategy = "alias" if requested else "default"
        decision = settings.group_name

    ROUTING_DECISIONS_TOTAL.labels(strategy=strategy, decision=decision).inc()
    group_name = matched_group or settings.group_name
    return group_name, settings.targets[group_name], f"{strategy}:{requested_model or 'none'}"


def normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    merged = dict(payload)
    extra_body = merged.pop("extra_body", None)
    if isinstance(extra_body, dict):
        merged.update(extra_body)
    for provider_field in UPSTREAM_DROPPED_FIELDS:
        merged.pop(provider_field, None)
    return merged


def clean_upstream_error_message(exc: Exception) -> str:
    text = str(exc)
    for prefix in (
        "litellm.ContextWindowExceededError: ",
        "litellm.BadRequestError: ",
        "OpenAIException - ",
    ):
        text = text.removeprefix(prefix)
    return text.strip()


async def invoke_upstream(payload: dict[str, Any], group_name: str, target: ModelTarget) -> Any:
    MODEL_USAGE_TOTAL.labels(model_group=group_name).inc()
    # Streaming requests (e.g. Zed context compaction) can keep the upstream socket
    # silent for many minutes during prefill on large prompts; they need a dedicated,
    # much longer read timeout than quick non-streaming calls.
    if payload.get("stream"):
        timeout = settings.stream_request_timeout_sec
    else:
        timeout = settings.request_timeout_sec
    try:
        return await acompletion(
            model=target.model,
            api_base=target.api_base,
            api_key=target.api_key,
            timeout=timeout,
            **payload,
        )
    except litellm.ContextWindowExceededError as exc:
        # A prompt that exceeds the context window is a client-side condition;
        # surface it as 413 instead of a generic 502.
        raise ContextWindowError(clean_upstream_error_message(exc)) from exc


async def invoke_upstream_completions(
    payload: dict[str, Any], group_name: str, target: ModelTarget
) -> Any:
    MODEL_USAGE_TOTAL.labels(model_group=group_name).inc()
    try:
        return await atext_completion(
            model=target.model,
            api_base=target.api_base,
            api_key=target.api_key,
            timeout=settings.request_timeout_sec,
            **payload,
        )
    except litellm.ContextWindowExceededError as exc:
        raise ContextWindowError(clean_upstream_error_message(exc)) from exc


def response_to_dict(response: Any) -> dict[str, Any]:
    if hasattr(response, "model_dump"):
        return response.model_dump()
    if isinstance(response, dict):
        return response
    raise RouterError("Upstream response cannot be serialized")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, Any]:
    # The default group must be reachable (production model); additional groups are
    # reported but their absence only degrades the gateway instead of failing it.
    upstreams: dict[str, str] = {}
    degraded: list[str] = []

    async with httpx.AsyncClient(timeout=5.0) as client:
        for group_name, target in settings.targets.items():
            expected_model = target.model.split("/", 1)[-1]
            models_url = f"{target.api_base.rstrip('/')}/models"
            try:
                response = await client.get(
                    models_url,
                    headers={"Authorization": f"Bearer {target.api_key}"},
                )
                response.raise_for_status()
                available_models = {
                    item.get("id")
                    for item in response.json().get("data", [])
                    if isinstance(item, dict)
                }
            except Exception as exc:
                if group_name == settings.group_name:
                    raise HTTPException(
                        status_code=503,
                        detail=f"{group_name} upstream unavailable: {exc}",
                    ) from exc
                log_event("readyz_upstream_unavailable", group=group_name, error=str(exc))
                degraded.append(group_name)
                continue

            if expected_model not in available_models:
                if group_name == settings.group_name:
                    raise HTTPException(
                        status_code=503,
                        detail=f"{group_name} upstream does not expose expected model {expected_model}",
                    )
                log_event("readyz_model_missing", group=group_name, expected=expected_model)
                degraded.append(group_name)
                continue

            upstreams[group_name] = expected_model

    result: dict[str, Any] = {"status": "ready", "upstreams": upstreams}
    if degraded:
        result["degraded"] = degraded
    return result


@app.get("/metrics")
async def metrics() -> PlainTextResponse:
    return PlainTextResponse(generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)


async def fetch_upstream_model_info(group_name: str, target: ModelTarget) -> dict[str, Any] | None:
    cached = MODELS_INFO_CACHE.get(group_name)
    if cached and time.monotonic() - cached[0] < MODELS_CACHE_TTL_SEC:
        return cached[1]

    expected_model = target.model.split("/", 1)[-1]
    models_url = f"{target.api_base.rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(models_url, headers={"Authorization": f"Bearer {target.api_key}"})
            response.raise_for_status()
            for item in response.json().get("data", []):
                if isinstance(item, dict) and item.get("id") == expected_model:
                    MODELS_INFO_CACHE[group_name] = (time.monotonic(), item)
                    return item
    except Exception as exc:
        log_event("models_upstream_error", group=group_name, error=str(exc))
    return None


def build_model_entry(exposed_id: str, upstream_info: dict[str, Any] | None) -> dict[str, Any]:
    # keep upstream fields (created, max_model_len, permission, ...) but expose our alias as id
    entry = dict(upstream_info) if upstream_info else {"object": "model", "owned_by": "local"}
    entry["id"] = exposed_id
    return entry


@app.on_event("startup")
async def warm_models_cache() -> None:
    for group_name, target in settings.targets.items():
        await fetch_upstream_model_info(group_name, target)


@app.get("/v1/models")
async def v1_models() -> dict[str, Any]:
    data: list[dict[str, Any]] = []
    for group_name, target in settings.targets.items():
        upstream_info = await fetch_upstream_model_info(group_name, target)
        data.append(build_model_entry(group_name, upstream_info))
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Any:
    request_id = str(uuid.uuid4())
    started = time.perf_counter()
    status_code = "500"
    routing_reason = "unknown"
    group_name = settings.group_name
    target = settings.targets[group_name]

    try:
        body_raw = await request.json()
        body = ChatCompletionRequest.model_validate(body_raw)

        prompt_text = extract_prompt_text(body)
        if not prompt_text.strip():
            raise HTTPException(status_code=400, detail="Request must include non-empty messages or prompt")

        group_name, target, routing_reason = resolve_route(body.model)
        payload = normalize_payload(body.model_dump(exclude_none=True))
        audit_event(
            "request_start",
            request_id=request_id,
            requested_model=body.model,
            model_group=group_name,
            routing_reason=routing_reason,
            request=body_raw,
        )

        upstream_response = await invoke_upstream(payload, group_name, target)
        duration_sec = time.perf_counter() - started

        if payload.get("stream", False):
            stream_chunks: list[dict[str, Any]] = []

            async def event_generator() -> Any:
                nonlocal status_code
                try:
                    async for chunk in upstream_response:
                        if hasattr(chunk, "model_dump"):
                            chunk_dict = chunk.model_dump()
                        elif isinstance(chunk, dict):
                            chunk_dict = chunk
                        else:
                            chunk_dict = {"object": "error", "message": "Unknown stream chunk"}
                        stream_chunks.append(chunk_dict)
                        yield f"data: {json.dumps(chunk_dict, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    status_code = "200"
                except Exception as exc:
                    status_code = "502"
                    error_payload = {
                        "error": {
                            "message": f"Streaming upstream error: {exc}",
                            "type": "upstream_error",
                            "code": "stream_failed",
                        }
                    }
                    yield f"data: {json.dumps(error_payload, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                finally:
                    COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
                    ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
                        max(duration_sec, 0.0)
                    )
                    log_event(
                        "request_complete",
                        request_id=request_id,
                        status_code=int(status_code),
                        model_group=group_name,
                        routing_reason=routing_reason,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                    )
                    audit_event(
                        "request_complete",
                        request_id=request_id,
                        model_group=group_name,
                        routing_reason=routing_reason,
                        duration_ms=int((time.perf_counter() - started) * 1000),
                        status_code=int(status_code),
                        response=stream_chunks,
                    )

            return StreamingResponse(event_generator(), media_type="text/event-stream")

        response_dict = response_to_dict(upstream_response)
        status_code = "200"

        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(duration_sec)

        log_event(
            "request_complete",
            request_id=request_id,
            status_code=200,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int(duration_sec * 1000),
        )
        audit_event(
            "request_complete",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int(duration_sec * 1000),
            status_code=200,
            response=response_dict,
        )

        return JSONResponse(content=response_dict, status_code=200)

    except ValidationError as exc:
        status_code = "400"
        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
            max(time.perf_counter() - started, 0.0)
        )
        log_event("request_validation_error", request_id=request_id, error=str(exc))
        audit_event("request_failed", request_id=request_id, status_code=400, error=str(exc))
        raise HTTPException(status_code=400, detail="Invalid request body")

    except HTTPException:
        raise

    except ContextWindowError as exc:
        status_code = "413"
        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
            max(time.perf_counter() - started, 0.0)
        )
        log_event(
            "request_context_window_exceeded",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error=str(exc),
        )
        audit_event(
            "request_failed",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            status_code=413,
            error=str(exc),
        )
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "message": f"Context window exceeded: {exc}",
                    "type": "context_window_error",
                    "code": "context_window_exceeded",
                }
            },
        )

    except Exception as exc:
        status_code = "502"
        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
            max(time.perf_counter() - started, 0.0)
        )
        log_event(
            "request_failed",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error=str(exc),
        )
        audit_event(
            "request_failed",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            status_code=502,
            error=str(exc),
        )
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"Upstream routing failed: {exc}",
                    "type": "upstream_error",
                    "code": "gateway_upstream_failed",
                }
            },
        )


@app.post("/v1/completions")
async def completion_completions(request: Request) -> Any:
    # Text-completion passthrough for completion-only clients (e.g. Zed edit
    # predictions). Routing works like chat_completions; only non-streaming
    # requests are supported because edit-prediction clients never stream.
    request_id = str(uuid.uuid4())
    started = time.perf_counter()
    status_code = "500"
    routing_reason = "unknown"
    group_name = settings.group_name
    target = settings.targets[group_name]

    try:
        body_raw = await request.json()
        body = CompletionRequest.model_validate(body_raw)

        prompt_text = extract_prompt_text(body)
        if not prompt_text.strip():
            raise HTTPException(status_code=400, detail="Request must include non-empty prompt")
        if body.stream:
            raise HTTPException(status_code=400, detail="Streaming is not supported on /v1/completions")

        group_name, target, routing_reason = resolve_route(body.model)
        payload = normalize_payload(body.model_dump(exclude_none=True))
        audit_event(
            "request_start",
            request_id=request_id,
            requested_model=body.model,
            model_group=group_name,
            routing_reason=routing_reason,
            request=body_raw,
        )

        upstream_response = await invoke_upstream_completions(payload, group_name, target)
        duration_sec = time.perf_counter() - started

        response_dict = response_to_dict(upstream_response)
        status_code = "200"

        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(duration_sec)

        log_event(
            "request_complete",
            request_id=request_id,
            status_code=200,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int(duration_sec * 1000),
        )
        audit_event(
            "request_complete",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int(duration_sec * 1000),
            status_code=200,
            response=response_dict,
        )

        return JSONResponse(content=response_dict, status_code=200)

    except ValidationError as exc:
        status_code = "400"
        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
            max(time.perf_counter() - started, 0.0)
        )
        log_event("request_validation_error", request_id=request_id, error=str(exc))
        audit_event("request_failed", request_id=request_id, status_code=400, error=str(exc))
        raise HTTPException(status_code=400, detail="Invalid request body")

    except HTTPException:
        raise

    except ContextWindowError as exc:
        status_code = "413"
        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
            max(time.perf_counter() - started, 0.0)
        )
        log_event(
            "request_context_window_exceeded",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error=str(exc),
        )
        audit_event(
            "request_failed",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            status_code=413,
            error=str(exc),
        )
        return JSONResponse(
            status_code=413,
            content={
                "error": {
                    "message": f"Context window exceeded: {exc}",
                    "type": "context_window_error",
                    "code": "context_window_exceeded",
                }
            },
        )

    except Exception as exc:
        status_code = "502"
        COMPLETED_REQUESTS_TOTAL.labels(status_code=status_code, model_group=group_name).inc()
        ROUTING_DURATION_SECONDS.labels(model_group=group_name, status_code=status_code).observe(
            max(time.perf_counter() - started, 0.0)
        )
        log_event(
            "request_failed",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error=str(exc),
        )
        audit_event(
            "request_failed",
            request_id=request_id,
            model_group=group_name,
            routing_reason=routing_reason,
            duration_ms=int((time.perf_counter() - started) * 1000),
            status_code=502,
            error=str(exc),
        )
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": f"Upstream routing failed: {exc}",
                    "type": "upstream_error",
                    "code": "gateway_upstream_failed",
                }
            },
        )


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": {"message": exc.detail}})
