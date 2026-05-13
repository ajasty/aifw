# llm-run Provider Protocol

This document describes the HTTP protocol implemented by `llm-run`, the
features it advertises, and the practical details a client should use to
connect, stream, continue, and validate responses.

It is written for another Codex instance implementing or testing an `llm-run`
client. The implementation sources are:

- `llm-run/src/llm_run/server.py`: HTTP transport
- `llm-run/src/llm_run/service.py`: response lifecycle, storage, continuation
- `llm-run/src/llm_run/protocol.py`: payload parsing and response records
- `llm-run/src/llm_run/runtime.py`: model contract enforcement and output parsing
- `llm-run/src/llm_run/model.py`: model loading, inference, diagnostics
- `llm-run/src/llm_run/device.py`: device resolution, memory, capabilities, placement helpers
- `llm-run/src/llm_run/tokenizer.py`: tokenizer loading, tool-format detection, special-token helpers
- `llm-run/src/llm_run/quantizer.py`: quantization dependency checks and load configuration
- `llm-run/src/llm_run/workspace_adapter.py`: reference workspace-style client
- `llm-run/src/llm_run/cli.py`: reference command-line client

## Purpose

`llm-run` is a local PyTorch and Transformers-backed provider service. It
serves configured local or Hugging Face models through a small provider HTTP
contract. The default model contract is chat-like `text -> text`, but each
model can declare its own architecture, input format, and output format.

The service is intended to sit behind a workspace backend that owns
conversation state, tool execution, and persistence, while `llm-run` owns model
loading, inference, streaming, normalized usage reporting, optional response
storage, and optional continuation by `response_id`.

## Feature Summary

The current service supports:

- Synchronous response creation.
- Chunked NDJSON response streaming.
- Response retrieval by `response_id`.
- Remote continuation with `previous_response_id`.
- Cancellation of active responses.
- Manual model unload by model id.
- Optional idle-timeout model unloading from YAML.
- Automatic oldest-idle model eviction before CUDA loads when local model size
  can be estimated.
- Configured model inventory and loaded-model inventory with memory details.
- Device inventory with CPU/CUDA/MPS capabilities, memory, and runtime placement policy.
- Backend-executed tool calling through a `requires_tool_outputs` round trip.
- Text, JSON object, and shallow JSON schema response controls for text models.
- Reasoning effort prompt guidance and optional visible reasoning fields.
- Model-specific contracts for text, request-compiler IR, backend binding JSON,
  and symbolic tensor boundaries.
- Optional encoder hidden-state debug payloads for encoder-decoder models.
- Normalized token usage fields.

The service does not provide provider-side web search, embeddings, image/audio
input, batch inference, or tool execution inside `llm-run`.

## Running And Connecting

Start the server from the package directory:

```bash
cd /home/bill/src/agentswarm/llm-run
PYTHONPATH=src python3 -m llm_run.serve --config llm-run.yaml
```

The default starter config binds to `http://127.0.0.1:8080`.

Configuration is YAML-driven. The main sections are:

- `server`: bind host/port, optional auth token, provider name, response store.
- `runtime`: default sampling limits, device placement, dtype, quantization,
  offload, and model loading/unloading flags.
- `models`: one or more model specs with `id`, `source`, optional `label`, and
  contract fields such as `architecture`, `input_format`, and `output_format`.

The host and port can be overridden at runtime:

```bash
PYTHONPATH=src python3 -m llm_run.serve --config llm-run.yaml --host 0.0.0.0 --port 9595
```

The built-in client is useful for manual validation:

```bash
PYTHONPATH=src python3 -m llm_run.cli --url http://127.0.0.1:8080 --capabilities
PYTHONPATH=src python3 -m llm_run.cli --url http://127.0.0.1:8080 --models
PYTHONPATH=src python3 -m llm_run.cli --url http://127.0.0.1:8080 --devices
PYTHONPATH=src python3 -m llm_run.cli --url http://127.0.0.1:8080 \
  --body '{"model":"example","messages":[{"role":"user","content":"Say hi"}],"latest_user_text":"Say hi"}'
```

## Transport

The protocol uses plain HTTP:

- JSON request and response bodies for normal endpoints.
- Newline-delimited JSON over chunked HTTP for streams.
- UTF-8 for all JSON.

Recommended request headers:

```http
Content-Type: application/json
Authorization: Bearer <token>
```

Bearer auth is optional. If `server.auth_token` is configured, every endpoint
requires an exact `Authorization: Bearer <token>` header. Missing or invalid
auth returns:

```json
{"error":{"code":"unauthorized","message":"Missing or invalid bearer token."}}
```

## Endpoints

| Method | Path | Body | Response |
| --- | --- | --- | --- |
| `GET` | `/v1/capabilities` | none | JSON capability object |
| `GET` | `/v1/models` | none | JSON model list |
| `GET` | `/v1/models/available` | none | explicit alias for JSON model list |
| `GET` | `/v1/models/loaded` | none | loaded model list with memory/details |
| `GET` | `/v1/devices` | none | device list with memory, capabilities, and runtime placement policy |
| `POST` | `/v1/responses` | provider request JSON | JSON response record |
| `POST` | `/v1/responses/stream` | provider request JSON | chunked NDJSON stream |
| `GET` | `/v1/responses/{response_id}` | none | JSON response record |
| `POST` | `/v1/responses/{response_id}/cancel` | optional empty JSON | JSON cancellation acknowledgement |
| `POST` | `/v1/models/{model_id}/unload` | optional empty JSON | JSON model unload acknowledgement |

Unknown endpoints return a JSON error with code `not_found`.

## Capabilities

`GET /v1/capabilities` returns:

```json
{
  "provider_name": "pytorch",
  "protocol_version": "1",
  "supports_streaming": true,
  "supports_tools": true,
  "supports_remote_threads": true,
  "supports_response_retrieval": true,
  "supports_usage_metrics": true,
  "supports_reasoning_effort": true,
  "supports_web_search": false,
  "supports_model_unload": true,
  "supports_model_inventory": true,
  "supports_device_inventory": true
}
```

`provider_name` is configurable. The remaining flags reflect the current
service behavior. Clients should still read these flags and gate optional
features on them.

## Model Listing

`GET /v1/models` returns:

```json
{
  "models": [
    {
      "id": "example",
      "label": "Example Model",
      "architecture": "causal_lm",
      "input_format": "text",
      "output_format": "text",
      "tool_format": "harmony",
      "llm_flavor": "gpt",
      "tool_info": {
        "supports_tools": true,
        "tool_format": "harmony",
        "llm_flavor": "gpt",
        "native_tool_calls": true,
        "tool_call_stop_tokens": ["<|call|>"],
        "tool_call_transport": "requires_tool_outputs",
        "tool_output_transport": "previous_response_id+tool_outputs"
      },
      "autoload": true,
      "supports_reasoning_effort": true,
      "supports_tools": true,
      "configured_device": "auto",
      "resolved_device": "cuda:0",
      "device_map": "auto",
      "quantization": "none"
    }
  ]
}
```

Only `id`, `architecture`, `input_format`, and `output_format` are always
emitted by the current code. Other fields are present when meaningful:

- `label`
- `context_window`, after a model has been loaded
- `supports_reasoning_effort`, true for `output_format: text`
- `supports_tools`, true for `output_format: text`
- `tool_format`, currently `harmony` or `json` when detected or configured
- `llm_flavor`, currently `generic` or `gpt` when configured or detected
- `tool_info`, explicit per-model tool protocol metadata
- `autoload`, true when the model is configured to load during server startup
- `loaded`, explicit boolean; true after lazy loading and false after unload
- `configured_device`
- `resolved_device`
- `device_map`
- `quantization`
- `dtype`, after a model has been loaded

Client code should tolerate missing optional fields.

`tool_format` is a per-model hint for clients that own tool serialization or
validation upstream of `llm-run`. It may be configured explicitly in YAML, or
auto-detected from local GPT-OSS/Harmony model configs and tokenizer chat
templates. Clients should treat a missing value as the default JSON-style
structured envelope used by this protocol.

`tool_info` is the preferred machine-readable field for clients that need to
format or validate tools before sending a response request. It is emitted on
model cards even when the legacy top-level `tool_format` is absent. For generic
text models with tools, `tool_info.tool_format` is `json`; for GPT-OSS/Harmony
models it is `harmony`, `llm_flavor` is `gpt`, `native_tool_calls` is true, and
the model may emit native Harmony tool-call tokens ending with `<|call|>`. In
that case the client should still use the normal llm-run transport: return the
model's `requires_tool_outputs` response to the backend executor, then continue
with `previous_response_id` and `tool_outputs`.

`autoload: true` is a per-model startup setting. The reference server loads
autoload models before binding the HTTP listener, using the same load path as a
normal request. If startup autoload fails, startup fails instead of deferring
the failure to the first request.

When the server config has `runtime.verbose: true` (or `runtime.debug: true`),
the runtime prints a `llm-run model_load_diagnostics` JSON record immediately
after each lazy model load. This is a server log, not an HTTP response. It
summarizes resolved load settings, selected Hugging Face model config fields,
actual device map/module placement, layer counts by device, CPU/disk offload
counts, tensor and CUDA allocator memory, and first-layer implementation
details. Client validators can use it to confirm whether a model was placed on
one GPU, split across devices, or offloaded.

`GET /v1/models/available` returns the same payload as `/v1/models`. It exists
for clients that want the protocol path to say explicitly that this is the list
of configured models available for lazy loading.

`GET /v1/models/loaded` returns only models currently resident in memory:

```json
{
  "models": [
    {
      "id": "example",
      "label": "Example Model",
      "source": "/models/example",
      "loaded": true,
      "loaded_at": "2026-05-08T12:34:56.000000+00:00",
      "last_used_idle_seconds": 3.42,
      "active_requests": 0,
      "evictable": true,
      "context_window": 32768,
      "architecture": "causal_lm",
      "configured_architecture": "auto",
      "input_format": "text",
      "output_format": "text",
      "prompt_style": "auto",
      "tool_format": "harmony",
      "llm_flavor": "gpt",
      "tool_info": {
        "supports_tools": true,
        "tool_format": "harmony",
        "llm_flavor": "gpt",
        "native_tool_calls": true,
        "tool_call_stop_tokens": ["<|call|>"],
        "tool_call_transport": "requires_tool_outputs",
        "tool_output_transport": "previous_response_id+tool_outputs"
      },
      "autoload": true,
      "device": "cuda:0",
      "device_map": "auto",
      "quantization": "none",
      "dtype": "bfloat16",
      "tokenizer_class": "LlamaTokenizerFast",
      "model_class": "LlamaForCausalLM",
      "memory": {
        "model_bytes": 4294967296,
        "model": "4.00 GiB",
        "by_device": {
          "cuda:0": {"bytes": 4294967296, "human": "4.00 GiB"}
        },
        "cuda": {
          "devices": {
            "cuda:0": {
              "allocated_bytes": 5368709120,
              "allocated": "5.00 GiB",
              "reserved_bytes": 6442450944,
              "reserved": "6.00 GiB"
            }
          }
        }
      }
    }
  ],
  "count": 1,
  "total_model_memory_bytes": 4294967296,
  "total_model_memory": "4.00 GiB"
}
```

`memory.model_bytes` is an estimate based on unique model parameter and buffer
storages. It is useful for comparing resident models, but it may differ from
process allocator memory when quantization, tied weights, offload, allocator
fragmentation, or framework caches are involved. When CUDA is available,
`memory.cuda.devices` reports allocator `allocated` and `reserved` memory per
visible CUDA device.

## Device Inventory

`GET /v1/devices` returns the runtime's view of available compute devices and
the placement policy that future model loads will use:

```json
{
  "devices": [
    {
      "id": "cpu",
      "type": "cpu",
      "available": true,
      "torch_device": "cpu",
      "capabilities": {
        "threads": 16,
        "interop_threads": 16
      }
    },
    {
      "id": "cuda:0",
      "type": "cuda",
      "index": 0,
      "available": true,
      "torch_device": "cuda:0",
      "current": true,
      "capabilities": {
        "cuda_version": "12.4",
        "bf16": true,
        "fp16": true,
        "fp8": false,
        "compute_capability": {"major": 8, "minor": 9, "label": "8.9"},
        "name": "NVIDIA GeForce RTX 4090",
        "multiprocessor_count": 128,
        "total_memory_bytes": 25393963008,
        "total_memory": "23.65 GiB"
      },
      "memory": {
        "free_bytes": 24739069952,
        "free": "23.04 GiB",
        "total_bytes": 25393963008,
        "total": "23.65 GiB",
        "allocated_bytes": 0,
        "allocated": "0 B",
        "reserved_bytes": 0,
        "reserved": "0 B"
      }
    }
  ],
  "count": 2,
  "cuda": {
    "available": true,
    "device_count": 1,
    "version": "12.4"
  },
  "mps": {
    "available": false,
    "built": false
  },
  "runtime": {
    "configured_device": "auto",
    "gpu_affinity": null,
    "configured_device_map": null,
    "max_memory": null,
    "offload_folder": "offload",
    "offload_buffers": true,
    "max_gpu_memory": null,
    "max_cpu_memory": null,
    "partitioned_or_limited_device_placement": false,
    "resolved_device": "cuda:0"
  }
}
```

Clients can use this endpoint before loading a model to validate whether CUDA,
MPS, BF16, or FP8 are available, whether a specific GPU is visible, and how much
free/reserved allocator memory is currently reported. The `runtime` object
describes configured placement, offload, max-memory limits, and the resolved
default device. If a device setting is invalid, the runtime payload includes an
error object such as `resolution_error` or `device_map_error` rather than hiding
the relevant configuration values.

## Model Contracts

Each configured model declares:

- `architecture`: `causal_lm`, `seq2seq`, `encoder_decoder`, `encoder_rc`, or `auto`
- `input_format`: `text` or `tensor`
- `output_format`: `text`, `flagged_ir`, `flagged_ir_ast`, `backend_binding`, or `tensor`

The model contract determines which request features are valid.

`output_format: text` supports normal text, tools, JSON response formats, and
visible reasoning controls. When no structured controls are requested, text
models stream raw text deltas.

`output_format: flagged_ir` returns canonical flagged backend IR in the final
`text` field. The runtime strips `<backend_request>` tags and validates the IR.

`output_format: flagged_ir_ast` returns compact canonical backend request AST
JSON in the final `text` field.

`output_format: backend_binding` returns compact canonical
`backend_request_binding` JSON in the final `text` field.

`output_format: tensor` returns an empty `text` field and symbolic tensor data
under `output_json.tensors`.

For non-text output formats, the current service rejects these request features
with `422 unsupported_request_for_model_contract`:

- `tools`
- `tool_outputs`
- non-text `response_format`
- `reasoning_visibility` other than `hidden`

`reasoning_effort` can still be included and may affect prompt construction,
but visible reasoning output is only meaningful for `output_format: text`.

## Request Body

`POST /v1/responses` and `POST /v1/responses/stream` accept the same JSON
object.

Minimal text request:

```json
{
  "model": "example",
  "messages": [
    {"role": "user", "content": "Say hi"}
  ],
  "latest_user_text": "Say hi"
}
```

Full request shape:

```json
{
  "model": "example",
  "messages": [
    {"role": "system", "content": "You are concise."},
    {"role": "user", "content": "What is the weather in Boston?"}
  ],
  "latest_user_text": "What is the weather in Boston?",
  "instructions": "Answer as JSON.",
  "temperature": 0.2,
  "max_output_tokens": 512,
  "reasoning_effort": "medium",
  "reasoning_visibility": "summary",
  "previous_response_id": "resp_000001_deadbeef",
  "conversation_id": 42,
  "assistant_message_id": 999,
  "response_format": {"type": "json_object"},
  "tools": [
    {
      "name": "get_weather",
      "description": "Get the weather for a city.",
      "parameters_json_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"]
      }
    }
  ],
  "tool_outputs": [],
  "metadata": {
    "client": "workspace"
  }
}
```

Validation rules:

- The body must be a JSON object.
- `model` is required and must be non-empty.
- The request must include at least one of:
  - a `messages` array containing at least one valid message object
  - non-empty `latest_user_text`
  - `previous_response_id`
  - `metadata.input_tensors`
- `messages`, `tools`, and `tool_outputs` must be arrays when present.
- `metadata` must be an object when present.
- `temperature` must be numeric when present.
- `max_output_tokens`, `conversation_id`, and `assistant_message_id` must be integers when present.
- Unknown top-level fields are ignored by the current parser.

Message objects:

```json
{"role": "user", "content": "Hello"}
```

`role` is required and normalized to lowercase. `content` is stringified. The
usual roles are `system`, `user`, `assistant`, and `tool`; the parser does not
hard-reject other non-empty role names.

Tool definitions:

```json
{
  "name": "get_weather",
  "description": "Get the weather for a city.",
  "parameters_json_schema": {"type": "object"}
}
```

`name` is required. `parameters_json_schema` must be an object when present.

Tool outputs:

```json
{
  "tool_call_id": "call_weather",
  "output": "{\"city\":\"Boston\",\"temp_f\":61}"
}
```

`tool_call_id` is required. `tool_outputs` require `previous_response_id`; using
tool outputs without a prior response returns `422 invalid_tool_state`.

## Response Formats

For `output_format: text` models, `response_format` can request structured JSON
output:

```json
{"type": "text"}
```

```json
{"type": "json_object"}
```

```json
{
  "type": "json_schema",
  "json_schema": {
    "name": "answer",
    "schema": {"type": "object"}
  }
}
```

The string `"json"` is accepted as an alias for `{"type":"json_object"}`.
For `json_schema`, the schema body can be provided as either
`json_schema.schema` or `json_schema.parameters`.

When JSON output is requested, the runtime prompts the model to emit an internal
structured envelope and buffers the output until it can parse that envelope.
The client receives normal protocol records. For successful JSON responses,
`text` is a serialized JSON string and `output_json` is the parsed JSON value.

JSON schema validation is intentionally shallow in the current implementation:

- `{"type":"object"}` requires the model payload to be a JSON object.
- `{"type":"array"}` requires the model payload to be a JSON array.
- Other schema details are prompt guidance, not full validator enforcement.

## Reasoning Controls

Accepted fields:

```json
{
  "reasoning_effort": "medium",
  "reasoning_visibility": "summary"
}
```

The parser also accepts a nested form:

```json
{
  "reasoning": {
    "effort": "medium",
    "visibility": "summary"
  }
}
```

`reasoning_visibility` must be one of:

- `hidden`
- `summary`
- `full`

`hidden` is the default and suppresses reasoning in the final protocol payload.
`summary` and `full` prompt a text model to include a `reasoning` field in the
internal structured envelope. If present and non-empty, it is returned as
`reasoning` on the response record or terminal stream event.

`reasoning_effort` is prompt guidance. The documented values are:

- `none`
- `minimal`
- `low`
- `medium`
- `high`
- `xhigh`

The current parser accepts any non-empty string for effort and the prompt layer
maps known values to fixed instruction text.

## Synchronous Responses

`POST /v1/responses` returns a JSON response record on success.

Completed:

```json
{
  "response_id": "resp_000001_deadbeef1234",
  "status": "completed",
  "text": "Hello there.",
  "usage": {
    "input_tokens": 12,
    "output_tokens": 4,
    "total_tokens": 16
  }
}
```

Requires tool outputs:

```json
{
  "response_id": "resp_000001_deadbeef1234",
  "status": "requires_tool_outputs",
  "text": "",
  "usage": {
    "input_tokens": 120,
    "output_tokens": 8,
    "total_tokens": 128
  },
  "tool_calls": [
    {
      "id": "call_weather",
      "name": "get_weather",
      "arguments": {"city": "Boston"}
    }
  ],
  "reasoning": "Need the weather tool before answering."
}
```

Incomplete:

```json
{
  "response_id": "resp_000001_deadbeef1234",
  "status": "incomplete",
  "text": "Partial output",
  "usage": {
    "input_tokens": 120,
    "output_tokens": 512,
    "total_tokens": 632
  },
  "incomplete_reason": "max_output_tokens"
}
```

Failed records can be returned by retrieval if a failed response was stored:

```json
{
  "response_id": "resp_000001_deadbeef1234",
  "status": "failed",
  "text": "",
  "error": {"message": "Tokenizer for this model requires sentencepiece."}
}
```

Fields are omitted when they are not meaningful. `response_id`, `status`, and
`text` are always included in normal response records.

Usage uses normalized integer counters:

```json
{
  "input_tokens": 12,
  "output_tokens": 4,
  "total_tokens": 16
}
```

## Streaming Responses

`POST /v1/responses/stream` returns:

```http
Content-Type: application/x-ndjson; charset=utf-8
Transfer-Encoding: chunked
```

Each non-empty line is one JSON event. This is not Server-Sent Events: there is
no `data:` prefix.

Example:

```json
{"type":"response.started","response_id":"resp_000001_deadbeef1234"}
{"type":"response.delta","response_id":"resp_000001_deadbeef1234","delta":"Hello"}
{"type":"response.delta","response_id":"resp_000001_deadbeef1234","delta":" there."}
{"type":"response.completed","response_id":"resp_000001_deadbeef1234","text":"Hello there.","usage":{"input_tokens":12,"output_tokens":4,"total_tokens":16},"output_json":null,"reasoning":null}
```

Accepted event types:

- `response.started`
- `response.phase`
- `response.delta`
- `response.requires_tool_outputs`
- `response.completed`
- `response.incomplete`
- `response.error`

`response.started`:

```json
{"type": "response.started", "response_id": "resp_000001_deadbeef1234"}
```

This is the first event after request validation succeeds. Store this
`response_id` if the client may need to cancel or correlate the response.

`response.phase`:

```json
{"type": "response.phase", "response_id": "resp_000001_deadbeef1234", "phase": "reasoning"}
```

The current service emits `phase: reasoning` when `reasoning_effort` is present.
Clients should treat phase values as advisory.

`response.delta`:

```json
{"type": "response.delta", "response_id": "resp_000001_deadbeef1234", "delta": "next text chunk"}
```

Raw text models emit deltas as generation proceeds. Structured requests and
non-text output formats are buffered, so they may emit no deltas before the
terminal event.

`response.requires_tool_outputs`:

```json
{
  "type": "response.requires_tool_outputs",
  "response_id": "resp_000001_deadbeef1234",
  "tool_calls": [
    {"id": "call_weather", "name": "get_weather", "arguments": {"city": "Boston"}}
  ],
  "usage": {"input_tokens": 120, "output_tokens": 8, "total_tokens": 128},
  "reasoning": "Need the weather tool before answering."
}
```

This is a terminal event for that HTTP stream. The client must execute the
tools and create a new request with `previous_response_id` and `tool_outputs`.

`response.completed`:

```json
{
  "type": "response.completed",
  "response_id": "resp_000001_deadbeef1234",
  "text": "Hello there.",
  "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16},
  "output_json": null,
  "reasoning": null
}
```

`response.incomplete`:

```json
{
  "type": "response.incomplete",
  "response_id": "resp_000001_deadbeef1234",
  "text": "Partial output",
  "incomplete_reason": "max_output_tokens",
  "usage": {"input_tokens": 12, "output_tokens": 512, "total_tokens": 524},
  "output_json": null,
  "reasoning": null
}
```

Known incomplete reasons:

- `max_output_tokens`
- `cancelled`

`response.error`:

```json
{
  "type": "response.error",
  "response_id": "resp_000001_deadbeef1234",
  "error_message": "Model generation failed."
}
```

If validation fails before the stream starts, the server returns a normal JSON
error response instead of an NDJSON stream.

## Tool Round Trip

`llm-run` never executes tools itself. Tool execution stays upstream in the
client or workspace backend.

Initial request:

```json
{
  "model": "example",
  "messages": [{"role": "user", "content": "What is the weather in Boston?"}],
  "latest_user_text": "What is the weather in Boston?",
  "response_format": {"type": "json_object"},
  "tools": [
    {
      "name": "get_weather",
      "description": "Get the weather for a city.",
      "parameters_json_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"]
      }
    }
  ]
}
```

If the response status or stream event is `requires_tool_outputs`, execute each
tool call:

```json
{
  "id": "call_weather",
  "name": "get_weather",
  "arguments": {"city": "Boston"}
}
```

Then continue:

```json
{
  "model": "example",
  "previous_response_id": "resp_000001_deadbeef1234",
  "response_format": {"type": "json_object"},
  "tool_outputs": [
    {
      "tool_call_id": "call_weather",
      "output": "{\"city\":\"Boston\",\"temp_f\":61}"
    }
  ]
}
```

The follow-up request must include `model`. It should usually use the same
model as the prior response. It may omit `messages`; the service reconstructs
continuation context from the stored request snapshot and appends tool outputs
to the prompt.

Tool call `id` values are generated by the model-side structured envelope. If a
model omits an id, the runtime normalizes it to `call_1`, `call_2`, and so on.
Clients must echo the final normalized id back as `tool_call_id`.

The reference `WorkspaceHTTPProvider` in `workspace_adapter.py` automates this
loop for streaming requests when a `backend_tool_callback` is provided.

## Continuation And Retrieval

Every successful sync response and accepted stream gets a generated
`response_id` shaped like:

```text
resp_000001_deadbeef1234
```

The service stores response records as JSON files under
`server.response_store_dir`. Retrieval:

```http
GET /v1/responses/resp_000001_deadbeef1234
```

The retrieval response is the same public response record shape used by the
sync endpoint. Stored records also contain internal fields on disk, such as
`model`, `created_at`, and `request_snapshot`, but those are not returned by the
HTTP retrieval endpoint.

Continuation uses:

```json
{
  "model": "example",
  "previous_response_id": "resp_000001_deadbeef1234",
  "latest_user_text": "Now summarize that."
}
```

If `messages` is supplied on a continuation request, it becomes the transcript
used for the new request. If `messages` is omitted, the service starts from the
stored request snapshot, appends either prior assistant text or a summary of
prior tool calls, appends `latest_user_text` when present and no tool outputs
are being supplied, and passes any new `tool_outputs` through the prompt layer.

Missing response ids return `404 response_not_found`. A stored record without a
snapshot returns `409 invalid_continuation`.

## Cancellation

Cancel an active or stored response:

```http
POST /v1/responses/resp_000001_deadbeef1234/cancel
```

Success:

```json
{"response_id":"resp_000001_deadbeef1234","status":"cancelled"}
```

For active generations, cancellation sets an in-process event checked by the
generation stopping criteria. The running response will normally finish with
`status: incomplete` and `incomplete_reason: cancelled`. Calling cancel for an
unknown response returns `404 response_not_found`.

## Model Unload

Unload a loaded model manually:

```http
POST /v1/models/example/unload
```

Success when a model was loaded:

```json
{"model":"example","status":"unloaded","unloaded":true}
```

Success when the model exists but is already unloaded:

```json
{"model":"example","status":"not_loaded","unloaded":false}
```

Unknown model ids return `404 model_not_found`. If the model is currently
serving one or more requests, the endpoint returns `409 model_busy`; manual
unload does not interrupt active generations.

After unload, `/v1/models` reports the model with `loaded: false`. The next
generation request for that model lazily loads it again.

Idle auto-unload is configured in YAML:

```yaml
runtime:
  model_idle_timeout_seconds: 600
```

`null`, `0`, `off`, or `false` disables idle unloading. Positive values unload
models after that many seconds with no active requests. The runtime checks this
from a lightweight background thread and before model listing/loading, so tests
can also validate it deterministically through `/v1/models` after the timeout.

CUDA pre-load eviction is automatic for local safetensors models. Before loading
a not-yet-resident model onto CUDA, the runtime estimates required VRAM by
summing unique `.safetensors` files under that model source. If the estimate is
larger than free memory on the target CUDA device, `llm-run` evicts resident
models with `active_requests == 0`, oldest `last_used_at` first, until the load
should fit. Models with active requests are not evicted. If free VRAM is still
insufficient after all idle candidates are evicted, the response fails with
`507 insufficient_vram`. Remote Hugging Face ids or sources without local
safetensors cannot be estimated before load, so this preflight policy is skipped
for them.

## Tensor Boundary

For `input_format: tensor` models, the request must include
`metadata.input_tensors`.

Example:

```json
{
  "model": "expert",
  "metadata": {
    "input_tensors": {
      "input_ids": {"data": [[1, 2, 3]], "dtype": "int64"},
      "attention_mask": [[1, 1, 1]]
    }
  }
}
```

Each tensor value can be either:

- raw nested JSON data, such as `[[1, 2, 3]]`
- an object with `data` and optional `dtype`

Supported dtype strings:

- `int64`, `long`
- `int32`, `int`
- `float32`, `float`
- `float16`, `half`
- `bfloat16`, `bf16`
- `bool`, `boolean`

Invalid or empty tensors return `422 invalid_tensor_input`.

For `output_format: tensor`, completed responses include:

```json
{
  "response_id": "resp_000001_deadbeef1234",
  "status": "completed",
  "text": "",
  "output_json": {
    "tensors": {
      "generated_token_ids": {
        "data": [[1, 2, 3]],
        "dtype": "int64",
        "shape": [1, 3]
      }
    }
  }
}
```

## Hidden-State Debug Payload

Encoder-decoder models can attach a debug probe by setting
`metadata.debug_hidden_states`:

```json
{
  "model": "rc-mini",
  "messages": [{"role": "user", "content": "Paris is the capital of <extra_id_0>."}],
  "latest_user_text": "Paris is the capital of <extra_id_0>.",
  "metadata": {
    "debug_hidden_states": {
      "include_all_layers": false
    }
  }
}
```

`metadata.debug_hidden_states` may be `true`, `false`, or an object with
`include_all_layers: boolean`.

For supported `seq2seq` or `encoder_decoder` models, the response keeps its
normal `text` field and adds:

```json
{
  "output_json": {
    "debug_hidden_states": {
      "probe": "seq2seq_encoder_last_hidden_state",
      "model": "rc-mini",
      "tokens": ["..."],
      "tensors": {
        "encoder_last_hidden_state": {"data": [], "dtype": "float32", "shape": []},
        "encoder_mean_pooled": {"data": [], "dtype": "float32", "shape": []},
        "input_ids": {"data": [], "dtype": "int64", "shape": []},
        "attention_mask": {"data": [], "dtype": "int64", "shape": []}
      }
    }
  }
}
```

If `include_all_layers` is true, `encoder_hidden_states` is included in the
tensor map. Unsupported models return `422 unsupported_request_for_model_contract`.

## Error Handling

HTTP errors use this payload shape:

```json
{
  "error": {
    "code": "invalid_request",
    "message": "The request is missing a model."
  }
}
```

Common codes:

- `unauthorized`
- `not_found`
- `invalid_json`
- `invalid_request`
- `invalid_message`
- `invalid_tool`
- `invalid_tool_output`
- `invalid_tool_call`
- `invalid_response_format`
- `invalid_tool_state`
- `response_not_found`
- `invalid_continuation`
- `model_not_found`
- `model_busy`
- `insufficient_vram`
- `missing_tensor_input`
- `invalid_tensor_input`
- `unsupported_request_for_model_contract`
- `unsupported_quantization`
- `invalid_gpu_affinity`
- `model_config_mismatch`
- `tokenizer_load_failed`
- `missing_dependency`
- `generation_failed`
- `invalid_model_output`
- `internal_error`

Synchronous backend failures are returned as non-2xx JSON errors. Streaming
backend failures after `response.started` are emitted as `response.error`
events.

Client behavior should be:

- Treat non-2xx HTTP responses as failed requests.
- Parse and surface `error.code` and `error.message` when present.
- For streams, handle `response.error` as a terminal event.
- Do not assume every error has a retrievable `response_id`.

## Prompt And Structured Output Notes

These details matter when validating clients against real models:

- Text prompts prefer the tokenizer's `apply_chat_template` if available.
- Otherwise causal text models use a role-labeled fallback prompt.
- Seq2seq models use tagged prompts when the tokenizer advertises matching special tokens.
- Request-compiler models use `<user_request>`, `<definition>`, and `<backend_request>` tags when available.
- Structured text features, such as tools, JSON output, or visible reasoning, are implemented by prompting the model to emit exactly one JSON object. They are not constrained decoding.
- Because structured mode is buffered, a streaming client may receive `response.started` and then only a terminal event.

## Client Validation Checklist

A minimal client implementation should pass these checks:

1. Fetch `/v1/capabilities`; verify `protocol_version == "1"` and use feature flags instead of hard-coding assumptions.
2. Fetch `/v1/models`; record `id`, `input_format`, and `output_format`, and tolerate missing optional metadata.
3. Fetch `/v1/models/available`; verify it has the same configured model list semantics as `/v1/models`.
4. Fetch `/v1/models/loaded`; verify it returns only loaded models and memory/context details when a model has been loaded.
5. Fetch `/v1/devices`; verify CPU is present and use runtime/device capability fields to decide whether to run CUDA-specific checks.
6. Send a sync text request with `messages` and `latest_user_text`; expect `status: completed`, `text`, and optional `usage`.
7. Send the same request to `/v1/responses/stream`; parse NDJSON lines, concatenate `response.delta`, and accept exactly one terminal event.
8. Retrieve the sync response by `response_id`; verify the public response fields match.
9. Send malformed JSON; verify a non-2xx JSON error with `error.code`.
10. Send an unknown model; expect `404 model_not_found`.
11. If auth is configured, verify missing auth returns `401 unauthorized`.
12. If using tools, handle `requires_tool_outputs`, execute tools outside `llm-run`, and continue with `previous_response_id` plus `tool_outputs`.
13. If using JSON output, verify `output_json` is parsed JSON and `text` is serialized JSON.
14. If using non-text model contracts, avoid tools, tool outputs, visible reasoning, and non-text `response_format`.
15. If using tensor models, send `metadata.input_tensors` and validate symbolic tensor payloads in `output_json`.
16. If supporting cancellation, store the `response_id` from `response.started`, call `/cancel`, and handle `incomplete_reason: cancelled`.
17. If supporting model unload, call `/v1/models/{model_id}/unload`, verify `loaded: false` in `/v1/models`, and verify the next request reloads lazily.

## Reference Client Behavior

The CLI implements direct protocol calls:

```bash
PYTHONPATH=src python3 -m llm_run.cli --capabilities
PYTHONPATH=src python3 -m llm_run.cli --models
PYTHONPATH=src python3 -m llm_run.cli --available-models
PYTHONPATH=src python3 -m llm_run.cli --loaded-models
PYTHONPATH=src python3 -m llm_run.cli --devices
PYTHONPATH=src python3 -m llm_run.cli --stream --request-file request.json
PYTHONPATH=src python3 -m llm_run.cli --retrieve resp_000001_deadbeef1234
PYTHONPATH=src python3 -m llm_run.cli --cancel resp_000001_deadbeef1234
PYTHONPATH=src python3 -m llm_run.cli --unload example
```

The workspace adapter maps protocol stream events to workspace-style events:

| Protocol event | Adapter event |
| --- | --- |
| `response.started` | `response.created` |
| `response.phase` | `progress` |
| `response.delta` | `response.output_text.delta` |
| `response.completed` | `response.completed` |
| `response.incomplete` | `response.incomplete` |
| `response.error` | `error` |
| `response.requires_tool_outputs` | executes `backend_tool_callback`, then continues |

It also exposes `available_models()`, `loaded_models()`, `devices()`, and
`unload_model(model_id)` as thin wrappers around the inventory and unload
endpoints.

Use `llm-run/tests/test_service_http.py` and
`llm-run/tests/test_workspace_adapter.py` as executable examples of the client
contract.
