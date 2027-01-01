# LiteLLM runtime patches

## `streaming_chunk_builder_utils.py` (pinned to image `ghcr.io/berriai/litellm:v1.108.8`)

**Why.** OpenCode Go gateway (`opencode.ai/inference/go`) returns `usage.cost` in the streamed
usage chunk: `0` on most calls (and a list price on a few). `stream_chunk_builder_utils._stream_builder_response_cost()`
treated any numeric `usage.cost` as the final cost (hidden `response_cost`), so LiteLLM never called
the price calculator: `spend=0`, `cost_breakdown` zeros, warning `priced at $0 ... pricing_not_applied`.

**What.** For the four deployments below, which declare a manual (non-resolved) price card in
`litellm_params`, the manual card wins over upstream `usage.cost` (zero or positive). A deployment
without custom pricing keeps the upstream cost (including 0); missing `usage.cost` keeps stock
behaviour. All other routes are unchanged.

Deployment ids (router `model_info.id`, pinned):
- `152c2d69-f460-440e-b80a-4f8b042a2d37` — opencode/deepseek-v4.1-flash
- `089a60b6-95ae-4f20-a37b-aa9296a029ae` — service.deepseek/deepseek-v4.1-flash
- `4c51e0c1-fc78-4837-8b88-cd0bc68ea3de` — deepseek/deepseek-v4.1-flash
- `337071d4-34da-44b7-a5a1-261064a9a1e5` — hermes/deepseek-v4.1-flash

**How it is wired.** `ai/docker-compose.yml` bind-mounts this file read-only over
`/app/.venv/lib/python3.13/site-packages/litellm/litellm_core_utils/streaming_chunk_builder_utils.py`
(upstream sha256 `82b9ae321fe40467f4ae979d0e55e59068301b9b27b542dd06e6091d4ea7022e`).

**On image upgrade.** The mount source/path and the deployment ids are version-specific: re-check
the upstream file (the function and its line numbers), the Python path in the new image, and the
deployment ids in `LiteLLM_ProxyModelTable`, then drop or re-cut this patch.

**Rollback.** Remove the volume line from `ai/docker-compose.yml`, run `docker compose up -d --no-deps litellm`
from `ai/`. No DB/config changes are involved.
