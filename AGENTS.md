# AGENTS.md – Homelab Docker Stacks

Zentrale Arbeitsanleitung für Coding-Agenten in diesem Repo. Sprache: **Deutsch**.
Der Repo-Checkout auf dem Docker-Host liegt unter `~/docker/docker`; der genutzte
Branch ist **`jetson`**. Er läuft auf **zwei Boards** mit unterschiedlichen
Diensten – Änderungen an Compose-Dateien müssen daher immer für **beide** Boards
funktionieren bzw. board-spezifische Services sauber trennen.

## Board-Zuordnung (Branch `jetson`)

| Board | Stack(s) | Services |
|---|---|---|
| **Thor** (AGX, 128 GB, sm_110 / CUDA 13.2) | `vllm/` | `vllm_qwen38-flash-next-fp4local` (Haupt-Engine, Qwen3.8-Flash-Next-FP4-Local), `vllm_edit-pred` (Qwen2.5-Coder-3B, Zed-Edit-Prediction), `litellm_router` (:4000, via Traefik) |
| **Nano** (Orin Nano/NX) | `speech/` | `hermes-tts` (Piper, :10210), `hermes-stt` (faster-whisper large-v3, :10310); optional `whisper-*`/`piper-*` (Wyoming) und `ollama-nano` |
| **Nano** | `admin/` | `upsd` (NUT UPS, :3493 via Traefik) – läuft hier als **Workaround** nur auf dem Nano |
| **Beide Boards** | `proxy/` | `traefik` (Reverse Proxy, Entry Points inkl. 3493/4000/5000), `whoami` |
| **Beide Boards** | `portainer/` | `portainer` (EE, :9443, host-Zertifikate pro `${HOSTNAME}`) |

Weitere Stacks (nicht fest einem Board zugeordnet, bei Bedarf starten):
- `ollama/` – `ollama-thor` / `ollama-nano` / `ollama-wsl2` (Altlasten-/Compat-Profil, GPU)
- `metrics/` – `prometheus`, `cadvisor`, `node-exporter`
- `admin/` restante Services: `watchtower`, `registry`, `vscode`

**Wichtig:** `./bin/up.sh <stack>` startet den *ganzen* Stack. Auf dem jeweiligen
Board nur die tatsächlich benötigten Services starten
(`docker compose up -d <service>`), um RAM/GPU-Speicher zu schonen –
besonders auf dem Nano (knapper Unified Memory).

## Projektstruktur

- Ein Verzeichnis pro **Stack** (`admin/`, `metrics/`, `ollama/`, `portainer/`,
  `proxy/`, `speech/`, `vllm/`), jeweils mit eigener `docker-compose.yaml`.
- `bin/` enthält Bash-Helfer: `up.sh`, `build.sh`, `restart.sh`,
  `create_networks.sh`, `transfer_image.sh`, `docker_image_find_tag.sh`,
  `gencert.sh`, `pem2der.sh`, `certificate_enddate.sh`, `execshell.sh`,
  `docker-entrypoint-idle.sh`.
- Konfig-Dateien liegen im jeweiligen Stack-Verzeichnis (z. B.
  `proxy/traefik.yaml` + `proxy/dynamic/`, `proxy/dnsmasq.conf`,
  `metrics/prometheus.yaml`, `admin/upsd.conf`, `speech/Dockerfile.{tts,stt}`,
  `vllm/litellm-gateway/`).

## Konventionen für docker-compose.yaml

- **Images immer mit `${DOCKER_REGISTRY}`-Präfix** referenzieren (z. B.
  `image: ${DOCKER_REGISTRY}prom/prometheus`). Niemals hart auf eine Registry
  verdrahten.
- **`restart: ${DOCKER_RESTART_POLICY}`** statt fester Restart-Policy.
- Diese Variablen kommen aus einer **`.env`** (nicht eingecheckt). Secrets/Tokens
  gehören in `.env`, nicht in die Compose-Dateien.
- Wiederkehrende Service-Teile als **YAML-Anchor** (`x-...: &name` / `<<: *name`)
  definieren (Beispiele: `x-deploy_nvidia` in `vllm/`, die ollama-/whisper-/
  piper-/hermes-Blöcke in `speech/`).
- Persistente Daten als **Bind-Mounts unter `~/docker/<service>/...`**
  (siehe bestehende Stacks).
- GPU-Services: `runtime: nvidia` + Anchor `<<: *deploy_nvidia`
  (NVIDIA-Reservations). Auf **Thor** `runtime: nvidia` nutzen, **kein**
  `--gpus=all`.
- Auf **Orin/Nano** wegen knappem Unified Memory z. B. ollama
  `OLLAMA_NUM_CTX=1024`; auf Thor (128 GB) **nicht** setzen.
- Traefik steuert den Zugriff über Labels; interne Services
  `traefik.enable=false`.
- Externe Netze: `proxy`, `backbone`, `metrics`, `admin`
  (angelegt via `bin/create_networks.sh`).

## Workflows (Skripte in `bin/`, laufen auf dem Docker-Host unter `~/docker/docker`)

- Stack starten: `./bin/up.sh <stack>` (führt `docker compose up -d` im
  Stack-Verzeichnis aus).
- Einzel-Image bauen: `./bin/build.sh <app>` (sucht den Stack via `grep` in den
  Compose-Dateien).
- `docker compose` bevorzugt; Fallback `docker-compose` (die Skripte erkennen das
  selbst).

## Skills & Agents

Vor Jetson-spezifischen Arbeiten **zuerst die passenden Skills** unter
`.agents/skills/` lesen (projektweite Zed-Skills; Symlinks auf
`~/GIT/jetson-device-skills/skills/`, eine Kopie je Board erforderlich ist):

| Skill | Zweck |
|---|---|
| `jetson-diagnostic` | Read-only Snapshot: Identität, RAM, GPU, Thermik, Storage, Services |
| `jetson-memory-audit` | DRAM/NvMap-Belegung messen, Speicherfreigabe verifizieren |
| `jetson-inference-mem-tune` | Serving-Stack & Memory-Flags (vLLM/SGLang/llama.cpp) wählen |
| `jetson-llm-serve` | vLLM/SGLang auf Jetson ausrollen (Thor vs. Orin JetPack) |
| `jetson-llm-benchmark` | Strukturierte Benchmarks (vLLM/llama.cpp/Ollama) |
| `jetson-speculative-decoding` | EAGLE-3 / Draft-Model bei TPOT-Engpass |
| `jetson-package` | Jetson-kompatible Container/Images/Pypi-Indizes (SM 8.7 vs. 11.0) |
| `jetson-headless-mode` | GUI-Daemons abschalten, RAM zurückholen |

- **Delegation bei Performance-/OOM-/Thermik-Themen** („Jetson ist langsam / heiß /
  OOM“): Read-only-Sub-Agenten (z. B. via `spawn_agent`) delegieren, der die Skills
  orchestriert: `jetson-diagnostic/scripts/snapshot.sh` und
  `jetson-memory-audit/scripts/audit.sh` als JSON nach `/tmp` schreiben, Urteil nur
  aus dem JSON; dominieren GUI/Services → `jetson-headless-mode/scripts/plan.sh`,
  dominiert ein Modell-Server → `jetson-inference-mem-tune/scripts/recommend.py`. **Read-only:** kein
  `apply.sh --apply`, keine `/boot`-Edits, keine Service-Neustarts ohne
  Nutzerbestätigung; ein Prozess > 60 % MemTotal → sofort reporten. Report als JSON
  (`sku`, `dominant_consumer`, `recommended_skill`, `estimated_savings_mb`,
  `next_action`).

## Sicherheit / Vorsicht

- Keine Secrets, Keys oder Tokens committen (nur via `.env`).
- Nicht ungefragt auf produktive Boards deployen oder Container/Volumes löschen.
- Änderungen am `vllm/`-Stack zuerst auf Thor prüfen, Änderungen an `speech/`/`upsd`
  auf dem Nano – beide Boards nutzen denselben Branch.
