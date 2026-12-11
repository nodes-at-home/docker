# LiteLLM Local AI Gateway (Jetson Thor)

Dünner OpenAI-kompatibler Single-Model-Proxy vor dem produktiven Modell auf dem Jetson AGX Thor:

- `qwen3.8-flash-next` -> local-inference-lab/Qwen3.8-Flash-Next-NVFP4 (`http://vllm_qwen38-flash-next-mjolnir:8000/v1`, internal Compose network)

Architecture:

Open-WebUI / Zed / Hermes -> LiteLLM Router (FastAPI + LiteLLM) -> local vLLM endpoint

## Features

- OpenAI-compatible endpoint: `POST /v1/chat/completions`
- Ein produktives Modell; jeder angefragte Modellname (`auto`, `general`, `coder`,
  alte Namen, …) wird auf das Flash-Next-Upstream geroutet. Clients müssen den
  exakten `--served-model-name` also nicht kennen.
- `/v1/models` liefert den kanonischen Namen `qwen3.8-flash-next`.
- Context-Window-Fehler des Upstreams werden als HTTP 413 (statt 502) zurückgegeben.
- Structured JSON logs
- Full request/response audit log in JSONL format (`/app/logs/llm-requests.jsonl`)
- Prometheus metrics endpoint: `GET /metrics`
- Health checks: `GET /healthz` (Liveness), `GET /readyz` (prüft das Upstream-`/v1/models`)

## Files

- `litellm_config.yaml`
- `router.py`
- `requirements.txt`
- `.env.example`

Der zugehörige Service `litellm_router` lebt in `vllm/docker-compose.yaml`.

## Startanleitung

1. Copy environment template:

```bash
cp .env.example .env
```

2. Adjust values in `.env` if needed.

3. Start the gateway (Docker-Host, `~/docker/docker`):

```bash
./up.sh vllm
# or: docker compose up -d litellm_router
```

4. Verify:

```bash
curl -s http://127.0.0.1:4000/healthz
curl -s http://127.0.0.1:4000/readyz | jq
curl -s http://127.0.0.1:4000/v1/models | jq
```

## Open-WebUI Integration

In Open-WebUI add a custom OpenAI endpoint:

- Base URL: `http://<gateway-host>:4000/v1`
- API key: any non-empty string (for example `sk-local`)

For normal chat UX, send:

```json
"chat_template_kwargs": {"enable_thinking": false}
```

## LiteLLM Integration

This gateway already uses LiteLLM internally.
If another client should call through this gateway, use it exactly like an OpenAI API:

- `POST /v1/chat/completions`
- `GET /v1/models`

The `model` field is free-form: `qwen3.8-flash-next` is the canonical name, anything
else (including `auto` or removed legacy names like `general`/`coder`) is routed to the
same upstream. The routing strategy is recorded in logs, audit records and the
`routing_decisions_total` metric (`strategy` label: `explicit`, `alias` or `default`).

## Configuration

`litellm_config.yaml` defines exactly one entry under `model_groups`. Values are resolved
from the environment first (`QWEN38_FLASH_NEXT_MODEL`, `QWEN38_FLASH_NEXT_API_BASE`,
`QWEN38_FLASH_NEXT_API_KEY`), so the Compose service can override them without editing
the YAML.

## LLM audit log

The audit log is enabled in the main Compose service for local testing. Each
request produces JSONL records for the request start and completion, including
the routing decision, upstream model, response, status, and duration. Streaming
responses are stored as their collected chunks after completion.

The host log directory is `~/docker/vllm/litellm-gateway/logs`. Contents are truncated
per string at `LLM_AUDIT_LOG_MAX_CHARS`, rotated at `LLM_AUDIT_LOG_MAX_BYTES`, and
sensitive keys such as API keys and authorization values are redacted. Disable it with `LLM_AUDIT_LOG=false` when
prompts and responses should not be persisted.

Inspect recent records with:

```bash
jq . ~/docker/vllm/litellm-gateway/logs/llm-requests.jsonl
```

## Prometheus Integration

Scrape the metrics endpoint:

- URL: `http://<gateway-host>:4000/metrics`

Exposed metrics:

- `completed_requests_total`
- `routing_decisions_total`
- `model_usage_total`
- `routing_duration_seconds`

Example scrape config:

```yaml
scrape_configs:
  - job_name: litellm_router
    metrics_path: /metrics
    static_configs:
      - targets: ["litellm-router:4000"]
```

## Health Checks

- Liveness: `GET /healthz`
- Readiness: `GET /readyz` — returns 503 while the flash-next backend is not up
  (the Compose healthcheck uses this endpoint, so the router shows `unhealthy`
  as long as the model container is still loading).

## Beispiel-curl-Aufrufe

### 1) Free-form model name

```bash
curl -sS http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "auto",
    "messages": [
      {"role": "user", "content": "Erklaere kurz den Unterschied zwischen RAM und VRAM."}
    ],
    "max_tokens": 256,
    "temperature": 0,
    "chat_template_kwargs": {"enable_thinking": false}
  }' | jq
```

### 2) Canonical model name

```bash
curl -sS http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "qwen3.8-flash-next",
    "messages": [{"role": "user", "content": "Nenne drei Debugging Tipps."}],
    "max_tokens": 256
  }' | jq
```

### 3) Streaming request

```bash
curl -N http://127.0.0.1:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Nenne drei Debugging Tipps."}],
    "stream": true,
    "max_tokens": 256
  }'
```

## Notes for Jetson AGX Thor

- Keep the model server local; the gateway reaches it over the internal `backbone` network.
- For normal UI flows, disable thinking in requests to avoid long reasoning traces.
- The dedicated routing classifier (`vllm_routing_classifier`) and the legacy model
  groups (`general`, `coder`, `qwen3.8`, `nemotron35`) were removed from the gateway, so
  no classifier endpoint competes with the production model for unified memory. The
  other `vllm_*` services remain in the Compose file for experiments but are not
  referenced by the gateway.
