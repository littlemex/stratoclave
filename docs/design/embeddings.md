# `POST /v1/embeddings`

OpenAI-compatible embeddings (#524). One model family today: Amazon Titan Text
Embeddings V2 (`titan-embed-text-v2`), in `us-east-1` only (its registry
`inference_regions`), with no failover and **no model fallback**.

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
