# `POST /v1/embeddings`

OpenAI-compatible embeddings (#524). The shipped registry has one model, Amazon
Titan Text Embeddings V2 (`titan-embed-text-v2`), in `us-east-1` only (its registry
`inference_regions`), with no failover and **no model fallback**. A deployment can
also register a [self-hosted model](#self-hosted-models).

## Request and response

| Field | |
|---|---|
| `model` | required; must be an embedding model |
| `input` | a non-empty string, or 1-256 of them, 1 MiB in total; token arrays are refused |
| `encoding_format` | `float` (default) or `base64` (little-endian float32). `null` means the default |
| `dimensions` | 256, 512 or 1024 (default). `null` means the default |
| `input_type` | refused for Titan; required by a model that declares types |
| `user` | accepted, not forwarded, not stored |

Any other field is a 400. Nothing is truncated, prefixed or normalised. `data[]` is
in input order. Errors raised by the route use the OpenAI envelope
`{"error": {...}}`; the provider's own error text is not forwarded.

LangChain's `OpenAIEmbeddings` sends token arrays by default; set
`check_embedding_ctx_length=False`.

Embedding models are listed by `GET /v1/models?kind=embedding` and
`GET /api/mvp/me/rates?kind=embedding`, not by the default listings.

## Policy

The tenant's allowlist (or, without one, its chain), the key's model list,
entitlement, scope restrictions, per-model quota, and every budget apply, under
`messages:send`. A user's own chat chain is not consulted. A tenant chain may not
name an embedding model, so a tenant with a chain and no allowlist has to add an
allowlist that names both.

## Money

Reserved: the sum over inputs of the longest UTF-8 length among the text, its
case-folded copy and its four Unicode normalisation forms, plus a per-input
overhead, at the input rate. Output is 0.

Each input is one provider call. The request is charged, once:

| Call | Charged |
|---|---|
| succeeded, usage reported | the reported input tokens |
| succeeded, no readable usage | its bound (flagged `embeddings_usage_not_reported`) |
| refused, or never sent | nothing |
| sent, outcome unknown (timeout, 5xx) | its bound (flagged `embeddings_call_outcome_unknown`); nothing when `STRATOCLAVE_UNOBSERVED_HOLDS` is off |

The rest of the reservation is released. Unlike the chat routes, an unknown
outcome is not held whole for an operator: the request's other calls are known, so
each unknown one is charged its own bound. (With that flag off, a request in which
no call is known to have run ends like a chat request does, and an API key's own
cap keeps its reservation.)

A failed request returns no vectors. It logs one `embeddings_request_failed` line
(codes and counts, never the provider's message), and if anything was charged its
usage row carries `request_status: failed`. With `STRATOCLAVE_UNOBSERVED_HOLDS`
off, a calling key's own caps still keep the bound of each unknown call.

Only `ThrottlingException` is retried: up to five times, waiting from under 1 s up
to 8 s, jittered, and not once the request has already failed. No call is submitted after about 57 s, so that a request ends within
100 s. A request over the per-process (8) or per-tenant (2) concurrency limit of a
task gets 429 before anything is reserved.

There is no idempotency key, so a client retry is a new charge. Once something may
have been billed, an error carries `x-should-retry: false`, which the OpenAI SDK
honours. A task killed mid-request leaves its hold to the reaper.

A price document of your own (`STRATOCLAVE_PRICING_PATH`) without a
`titan-embed-v2` row still starts the gateway; embeddings requests are refused
until it has one.

## What is kept

Neither inputs nor vectors. For a pooled tenant the hold and ledger carry the
input's size and a plain SHA-256 (C12.7); short inputs can be guessed from it.
Bedrock's model invocation logging is an account setting that can deliver
embedding data: leave it off if vectors must not be kept.

## Self-hosted models

A `served_by="vllm"` entry with `wire_protocol="embeddings"` is served by Text
Embeddings Inference (TEI) on an allowlisted endpoint
(`backend/mvp/serving/tei.py`). Setup: [LOCAL_MODELS.md](../LOCAL_MODELS.md#embeddings-on-cpu-text-embeddings-inference).
The sections above apply, with these differences.

**Calls.** One input per call, two at a time per request. TEI computes a whole
batch before it returns one input's error, so a batch would let a caller get
computation free by adding a bad input. Self-hosted requests have their own limits
(4 per process, 2 per tenant) and workers.

**Endpoint check.** Before reserving, `GET /info` must report `auto_truncate`
false, `max_input_length` equal to the entry's `max_input_tokens`,
`served_model_name` equal to `bedrock_model_id`, and `model_sha` equal to the
entry's `revision`. An absent or null field is a mismatch. Otherwise the request
is a 503 `embeddings_endpoint_unverified`. A pass is relied on for 60 s, so a
server replaced within that time is not noticed by this check. It catches
misconfiguration only: the name and `model_sha` are the server's launch arguments
echoed back, not a hash of the weights.
A wrong response (model, index or vector) drops the passed check, so the next
request reads `/info` again.

**Money.** The entry needs a `pricing_key` of its own: the registry refuses a chat
model's key, `vllm` and `default` at load. The rate must be in the price table and its input leg above 0, from
whichever layer. No rate ships. Each input reserves the smaller of the byte bound
and `max_input_tokens`. A reported count below 1 is unusable (the bound is
charged); one above the bound is charged at the bound
(`embeddings_usage_exceeds_bound`). A response with another model name, index or
vector size is a 502 and charges the bound. 400, 413 and 422 are the caller's 400;
401, 403 and 404 are a 502; none of these is charged. A redirect is not followed
and, like a 5xx or a timeout, is an unknown outcome.

**Limits.** A request may reserve at most `tokens_per_second` x 57 / 4 estimated
tokens (400 `input_too_large`). The estimate is mostly bytes, so this is
conservative. It is per gateway process: tasks sharing one endpoint are not
counted together. Each call has 30 s in all and a 1 MiB response.

**Policy.** A `profile_scopes` restriction does not exclude a self-hosted
embedding model. The model is listed even when its endpoint is not servable, as
chat models are; the request is then a 400.

**Transport.** Whatever the endpoint URL says, normally plain HTTP, with **no
authentication**; proxy environment variables are ignored. Keep the endpoint
reachable by the gateway only.

**Input.** Sent as written. Any prefix a model expects is the application's job.
Do not start TEI with `--default-prompt` or `--default-prompt-name`: the gateway
does not check this, and the added tokens are not reserved.

**Not delivered by `iac/`.** The stack passes the hybrid flag and endpoint map,
not the registry or price document paths.

**Model facts**, read from `intfloat/multilingual-e5-small` at revision
`614241f622f53c4eeff9890bdc4f31cfecc418b3`: the card declares the MIT licence and
asks for `query: ` / `passage: ` prefixes, "even for non-English texts"; the input
limit is 512 tokens; vectors have 384 numbers, mean pooled.

**Checked against a real TEI 1.10.1**: the pinned amd64 image in a Kubernetes pod
(1.5 CPU), loading that revision's original weights, with the compose arguments
(but non-root, on another port). The `/info` check passes, an over-long input is
refused and not charged, over 1,270 strings of unusual characters the reported
tokens exceeded the UTF-8 bytes by at most 3 (the overhead is 8), and through the
route 256 short inputs (1,549 tokens) took 23 s and 256 inputs of about 300 tokens
(77,568 tokens) took 55 s, against a 57 s submit cutoff.

**So set `tokens_per_second` from your own measurement.** That run is about 1,400
tokens a second; it also shows per-input overhead dominating short inputs, which
the token limit does not capture. A request that does not finish in time fails and
is charged for what ran.

**Not verified.** `docker compose --profile embeddings` itself, the arm64 image,
and throughput on the hardware you deploy.

## Unverified: check on a test deployment before merging or relying on it

The provider facts below come from documentation, not measurement.

1. Model id `amazon.titan-embed-text-v2:0` is invocable in `us-east-1`, and model
   access is enabled for the account.
2. The body `{"inputText", "dimensions", "normalize"}` is accepted, and the answer
   carries `embedding` and `inputTextTokenCount`. `requestMetadata` is accepted.
3. Dimensions 256/512/1024; the 50,000 character limit.
4. An input over the model's token limit is **refused**, not silently truncated.
   Until this is confirmed the reservation bound must not be capped at that limit.
5. `inputTextTokenCount <= bound` for 1-character, whitespace, CJK, emoji,
   compatibility characters (e.g. U+FDFA) and long inputs. Raise
   `bound_overhead_tokens` if not.
6. The price ($0.02 per MTok).
7. With the official OpenAI SDK: one string, 100 strings, `dimensions=256`,
   default (base64) and float. Compare one vector with a direct Bedrock call.
8. On a pooled tenant: charge equals reported tokens times the rate, reservation
   returns to baseline, and the CloudWatch input token count agrees.
9. A pool or key budget too small gives 402 with no Bedrock invocation.
10. **Gate:** a 256-input request completes through the CDN, and the account's
    throttling limit does not make large requests fail with 429 in normal use. If
    it does, lower the input cap or the concurrency before merging.
