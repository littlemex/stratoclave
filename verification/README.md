# Models and properties

These drive the real backend code (moto for DynamoDB, no AWS), so what they
check is the code and not a description of it. They complement the SMT proofs run
by `make verify-formal` and the state machines under `backend/tests/`.

```
pip install -r backend/requirements-dev.txt
make verify-models                      # or: cd verification && pytest
# CI runs it as part of `make verify-formal`
VERIFY_EXAMPLES=60 make verify-models   # explore further
VERIFY_SHRINK=1 make verify-models      # reduce a failure to a short sequence (minutes)
```

| File | What it checks |
|---|---|
| `test_pool_holds.py` | A hold's life: reserve, settle, release, lost call, crash, retried settle, expiry, sweep (also with throttled status writes), operator resolution, a request after a retried or failed-over attempt. Settled plus reserved stays within the limit; reserved equals the holds; a hold is charged once; a call of unknown cost is never refunded by the machinery; after expiry and sweeping, only retained holds remain, and resolving them empties reserved; the caller's key cap stays consistent and ends up charged what the pool was (more, after a retried success). |
| `test_concurrent_holds.py` | Threads running requests, endings (also a second settle from a copy of the request's state) and the sweep at once, for a key with a capped parent, with a pool and without: no counter passes its limit, reserved equals the holds, each request is charged once (also one the sweep returned before it ended), and after expiry only holds of unknown cost remain. Writes are serialised in moto as DynamoDB serialises them. |
| `test_stream_relay.py` | The queue between the provider reader and the event loop: any speeds, any length, an error anywhere. Nothing is dropped or reordered, the stream ends, and a consumer that leaves stops the reader. |
| `test_request_bounds.py` | Message count and size bounds, the shared body cap, and route parity (strict xfail until the OpenAI-shaped routes get the same bounds). |

The models always run on moto: any `AWS_ENDPOINT_URL*` setting is removed first.

Limits: one process, and threads rather than several tasks; the thread interleaving is
not controlled or replayed, so a failure there may need several runs to recur. The router
itself is not driven (the hold machine sets what its callback records), and the real
DynamoDB is not used.

## A CI job of its own

The models currently run inside the step that runs `make verify-formal`. To give
them their own job (and drop `verify-models` from `verify-formal`), add this under
`jobs:` in `.github/workflows/test.yml`:

```yaml
  verification:
    name: models and properties (verification/)
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.11"
          cache: pip
          cache-dependency-path: backend/requirements.txt
      - run: pip install -r backend/requirements-dev.txt
      - run: make verify-models
```
