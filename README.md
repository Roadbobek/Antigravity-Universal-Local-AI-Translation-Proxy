# Antigravity Universal Local AI Translation Proxy (`agy_proxy.py`)

A lightweight, multi-protocol translation proxy that routes requests from local and containerized AI applications (**CVEngine**, **OpenWebUI**, **Cursor**, **Continue.dev**, **Cline**, **LangChain**, **LM Studio clients**, **Ollama clients**, **Anthropic clients**, and **OpenAI SDKs**) to your authenticated **Antigravity CLI (`agy`)** session on the Windows/WSL host—without requiring paid cloud API keys.

---

## Architecture & Multi-Protocol Support

```mermaid
flowchart LR
    APPS["AI Applications<br/>(CVEngine, OpenWebUI, Cursor, LangChain, etc.)"] -->|"OpenAI / LM Studio / Ollama / Anthropic REST"| PROXY["agy_proxy.py<br/>(0.0.0.0:1234 or 8080)"]
    PROXY -->|"agy --model <model> --effort <level><br/>--output-format json"| AGY["Antigravity CLI (agy.exe)<br/>Local Authenticated Session"]
    AGY -->|"Completion + Token Usage"| PROXY
    PROXY -->|"Protocol-Native JSON / SSE"| APPS
```

### Supported API Protocols (Single Script)
| Protocol / Client Type | Endpoints Supported |
| :--- | :--- |
| **OpenAI / vLLM / LiteLLM** | `GET /v1/models`, `POST /v1/chat/completions`, `POST /v1/completions` |
| **LM Studio (v0 & v1)** | `GET /v1/models`, `GET /api/v0/models`, `POST /v1/chat/completions`, `POST /api/v0/chat/completions` |
| **Ollama Native API** | `GET /api/tags`, `GET /api/version`, `POST /api/chat`, `POST /api/generate` |
| **Anthropic Messages API** | `POST /v1/messages`, `POST /messages` |

---

## Choosing Both the AI Model & Reasoning Effort (Plan C)

Every model advertised by `/v1/models` and `/api/tags` includes both the base model and explicit reasoning-effort selectors (`@low`, `@medium`, `@high`, `@xhigh`, `@max`).

### 1. Via Any App's Model Dropdown (`<model>@<effort>` or `<model>:<effort>`)
Pick any of the advertised entries directly in your application's **Model** dropdown:
- `agy-default` *(uses your active Antigravity CLI session default model & effort)*
- `agy-default@low`, `agy-default@medium`, `agy-default@high`, `agy-default@xhigh`, `agy-default@max`
- `gemini-4-argon`, `gemini-4-argon@low`, `gemini-4-argon@medium`, `gemini-4-argon@high`, `gemini-4-argon@xhigh`, `gemini-4-argon@max`
- `gemini-3.8-flash`, `gemini-3.8-flash@low`, `gemini-3.8-flash@medium`, `gemini-3.8-flash@high`, `gemini-3.8-flash@max`
- `gemini-3.1-pro@high`, `gemini-2.5-pro@high`, `claude-sonnet-5.5@high`, `claude-opus-5-5@max`, etc.
- Standard OpenAI aliases: `gpt-4o`, `gpt-4o-mini`, `gpt-4-turbo`, `o3-mini`

### 2. Via Standard Request Payload Reasoning Fields
If an application sends a separate reasoning parameter in the request JSON, `agy_proxy.py` automatically translates it to `agy --effort`:
- **OpenAI / OpenRouter:** `"reasoning_effort": "high"` or `"reasoning": {"effort": "high"}`
- **Anthropic:** `"thinking": {"type": "enabled", "budget_tokens": 16000}`
- **Ollama:** `"think": true`

### 3. Via Proxy Startup Flags (Fallback Default)
```powershell
python C:\Users\Roadb\PycharmProjects\agy_api_router\agy_proxy.py --host 0.0.0.0 --port 1234 --model gemini-4-argon --effort high
```

---

## Connecting CVEngine (Docker in WSL)

1. Start the proxy on Windows:
   ```powershell
   python C:\Users\Roadb\PycharmProjects\agy_api_router\agy_proxy.py --host 0.0.0.0 --port 1234
   ```
2. Open CVEngine's full Settings page (**`https://172.30.90.132/cve/settings/`** — click **Skip** if you are on the initial `/cve/setup/` welcome screen, since `/cve/setup/` hides the Server URL field).
3. Under **AI Model / Provider**:
   - **Provider:** `LM Studio` (or `Ollama` / `vLLM` / `OpenAI`)
   - **Server URL / Base URL:** `http://localhost:1234/v1` *(or `http://localhost:1234` if using Ollama)*
   - **Model:** Choose any model + reasoning level from the dropdown (e.g. `gemini-4-argon@high` or `agy-default@medium`).
   - **API Key:** `sk-agy-local` *(or leave empty)*
