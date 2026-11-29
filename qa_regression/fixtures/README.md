# Fixtures

The permanent suite deliberately reuses the candidate's real test fixtures rather than duplicating large environment setup:

- `tests/test_active_routing.py` supplies `FakeStore` semantics, registry construction, planning bodies and refusing upstream patterns.
- `tests/mock_anthropic_upstream.py` supplies the Anthropic mock upstream and SSE helper.
- `tamias.demo_upstream.StreamingASGITransport` and `asgi_scope` supply in-process ASGI transport and deterministic client-disconnect control.
- `qa_regression/conftest.py` puts the candidate's `tests` and `src` directories ahead of any installed `tamias` and blocks socket `connect`, so no test can reach a provider.
- `qa_regression/helpers.py` contains the small amount of glue needed by the independent tests (`CountingTransport`, request-body builders, raw reservation/event readers).

No live provider, network socket, credential, paid inference or external model is used.
