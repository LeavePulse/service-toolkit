# Service Toolkit

Reusable infrastructure helpers for LeavePulse services. Currently provides:

- Prometheus instrumentation factory (`build_prometheus_instrumentation`) that exposes a middleware and metrics endpoint tailored per service.
- Standard logging configuration builder (`build_standard_logging_config`) with health/metrics suppression support (defaults can be overridden).
- Request-scoped logging context middleware (`RequestContextLoggingMiddleware`) with `request_id`, `trace_id`, and `user_id` fields.
- SQLAlchemy slow-query logger installer (`install_slow_query_logging`) for unified DB observability.
- OpenTelemetry tracing bootstrap (`setup_tracing`) for distributed traces (OTLP export + auto-instrumentation for ASGI/httpx/sqlalchemy/redis).
- Simple health-check controller for Litestar applications (`HealthController`).
- Snowflake ID generation helpers (configurable epoch/node setup).
- A lightweight async NATS client wrapper (`NATSClient`) with convenience configuration.
- Redis-backed request rate limiting helpers with explicit failure policies (`enforce_request_rate_limit`, `rate_limited_request`).
- Unified local/Redis/hybrid lookup cache with TTL, in-flight deduplication, and Redis fallback policies (`LookupCache`).
- gRPC client/server helpers: shared channels, default timeouts, metrics/JWT/internal-token interceptors, error translation, and proto optional-field utilities.
- Problems as first-class entities with history (`service_toolkit.problems`), built on `service_toolkit.reactive`; see [docs/problems.md](docs/problems.md).
- (Extensible) space for other shared service utilities.

`service-toolkit` no longer owns provider contracts or provider-specific DX.
For auth-service settings models, JWT/JWKS verification, Litestar auth wiring,
public profile client helpers, and platform RBAC maps, use the provider-owned
`auth-service-sdk` package. For project RBAC maps and scope constants, use the
provider-owned `server-service-sdk` package.

> **Note**
> Install extras as needed (see "Installation" below for the git URL):
> - `nats` for NATS helpers
> - `redis` for Redis helpers
> - `grpc` for gRPC runtime helpers
> - `grpc-codegen` for `lp-generate-grpc` and `lp-gen-client`
> - `tracing` for OpenTelemetry helpers
> - `sqlalchemy`, `env`, `errors`, `geo`, `compression` and `rust` for the
>   matching optional integrations

## Usage

```python
from service_toolkit.observability.prometheus import build_prometheus_instrumentation

PrometheusMiddleware, metrics_endpoint = build_prometheus_instrumentation(
    service_name="auth_service",
    route="/metrics",
)

app = Litestar(
    route_handlers=[metrics_endpoint, ...],
    middleware=[DefineMiddleware(PrometheusMiddleware), ...],
)
```

```python
from litestar.middleware.base import DefineMiddleware
from service_toolkit.observability.logging import RequestContextLoggingMiddleware

app = Litestar(
    middleware=[DefineMiddleware(RequestContextLoggingMiddleware), ...],
)
```

```python
from service_toolkit.db import install_slow_query_logging

install_slow_query_logging(
    service_name="server-service",
    threshold_seconds=0.25,
)
```

```python
from litestar.middleware.base import DefineMiddleware
from service_toolkit.observability.tracing import setup_tracing

OpenTelemetryMiddleware = setup_tracing(service_name="server-service")

middleware = []
if OpenTelemetryMiddleware is not None:
    middleware.append(DefineMiddleware(OpenTelemetryMiddleware))
```

`setup_tracing()` reads environment configuration:
- `OTEL_ENABLED` (bool, default `false`)
- `OTEL_EXPORTER_OTLP_ENDPOINT` (default `http://tempo:4317`)
- `OTEL_EXPORTER_OTLP_HEADERS` (`k=v,k2=v2`)
- `OTEL_EXPORTER_OTLP_INSECURE` (bool)
- `OTEL_TRACES_SAMPLER_ARG` (`0.0..1.0`, default `1.0`)
- `OTEL_RESOURCE_ATTRIBUTES` (`k=v,k2=v2`)
- `OTEL_INSTRUMENT_HTTPX`, `OTEL_INSTRUMENT_SQLALCHEMY`, `OTEL_INSTRUMENT_REDIS` (bool, default `true`)

With a sampling ratio below `1.0`, pass `export_failed_unsampled=True` to keep
failures visible: traces the ratio would drop are recorded in memory, and a span
that ends with an error status is exported anyway.

`build_shared_async_client()` returns one `httpx.AsyncClient` per key for the
whole process. Besides `base_url`, `headers` and `timeout_seconds` it accepts a
full `httpx.Timeout` (`timeout=`), pool `limits=` and connect `retries=`; reusing
a key with a different configuration raises instead of silently sharing.

```python
from service_toolkit.messaging.nats import NATSClient, NATSSettings

settings = NATSSettings.from_env()


async def publish_user_created(event: dict[str, object]) -> None:
    async with NATSClient(settings) as client:
        await client.publish_json("auth.user.created", event)
```

```python
from service_toolkit.web.rate_limit import rate_limited_request


@rate_limited_request(bucket="auth:login", limit=20, window_seconds=60)
async def login(request, payload):
    ...
```

```python
from auth_service_sdk import build_auth_service_integration
from service_toolkit.web.app_factory import create_service_app

auth_integration = build_auth_service_integration(auth_settings=settings.auth)

app = create_service_app(
    service_name=settings.service_name,
    openapi_title="Example Service API",
    route_handlers=[ExampleController],
    auth_integration=auth_integration,
)
```

```python
from service_toolkit.grpc import build_grpc_client

client = build_grpc_client(
    key="example.auth",
    target=settings.auth.grpc_target,
    token=settings.internal.token,
    timeout_seconds=settings.auth.timeout_seconds,
)
users = client.stub(users_pb2_grpc.UsersServiceStub)

resp = await client.call(
    users.GetContact,
    users_pb2.GetContactRequest(user_id=user_id),
    resource="user",
    resource_id=user_id,
)
```

Generated low-level clients can be configured once in a consumer service's
`pyproject.toml` and regenerated with no CLI arguments:

```toml
[[tool.service_toolkit.grpc_client_codegen.targets]]
proto_package = "server_service_grpc.generated.leavepulse.server.v1"
out_dir = "src/example_service/clients/_generated/server"
channel_key_prefix = "example.server"
target_setting = "settings.server.grpc_target"
timeout_setting = "settings.server.grpc_timeout_seconds"
token_setting = "settings.internal.token"
settings_import = "example_service.core.config"
resource = "server"
services = ["InternalServerDiscoveryService"]
```

```bash
uv run lp-gen-client
```

For CI or one-off generation without a config file, the same target can be
provided with `LP_GRPC_CLIENTGEN_*` environment variables. `LP_GRPC_CLIENTGEN_CONFIG`
can point at a TOML file outside the current directory.

If `request.app.stores["main"]` is a Litestar `RedisStore`, counters are stored there using
an atomic Redis fixed window. When Redis is unavailable, the helper follows
`RateLimitFailureMode`: local fallback, bypass, or raise.

```python
from service_toolkit import CacheMode, LookupCache, RedisFailureMode
from service_toolkit.state.redis import Keyspace

dns_cache = LookupCache[str, list[str]](
    mode=CacheMode.HYBRID,
    local_ttl_seconds=30.0,
    empty_ttl_seconds=10.0,
    is_empty=lambda values: not values,
    max_entries=2048,
    max_concurrency=64,
    redis_client=redis.client,
    redis_keyspace=Keyspace("dns"),
    redis_ttl_seconds=30,
    redis_empty_ttl_seconds=10,
    redis_failure_mode=RedisFailureMode.LOCAL_FALLBACK,
)
```

`NATSSettings.from_env()` automatically uses [`msgspec-conf`](https://github.com/THEROER/msgspec-conf)
(formerly `env-settings`) when available, yet remains compatible with plain environment variables or manual
parameter construction.

```python
from service_toolkit import CacheMode, LookupCache, RedisFailureMode
from service_toolkit.state.redis import Keyspace, RedisClient, RedisSettings

settings = RedisSettings.from_env(prefix="REDIS_")


async def get_server_summary(server_id: int) -> dict[str, object]:
    return {"server_id": server_id}


async def load(server_id: int) -> dict[str, object]:
    async with RedisClient(settings) as redis:
        cache = LookupCache[str, dict[str, object]](
            mode=CacheMode.HYBRID,
            local_ttl_seconds=60.0,
            redis_client=redis.client,
            redis_keyspace=Keyspace("cache"),
            redis_ttl_seconds=60,
            redis_ttl_jitter_ratio=0.1,
            redis_failure_mode=RedisFailureMode.LOCAL_FALLBACK,
        )
        return await cache.get(
            f"server:{server_id}",
            lambda: get_server_summary(server_id),
        )
```

Claude API helpers (`service_toolkit.claude`, no SDK dependency) name models by alias,
price their tokens from the published first-party rates and cost a whole response,
fallback attempts, compaction, batch, fast mode and US-only inference included:

```python
from service_toolkit.claude import FALLBACK_BETA, message_cost, resolve

model = resolve(settings.model, default="sonnet")
message = await client.beta.messages.create(
    model=model.id,
    betas=[FALLBACK_BETA] if model.fallback else anthropic.omit,
    fallbacks="default" if model.fallback else anthropic.omit,
    ...,
)
spent = message_cost(message)
```

## Installation

Services depend on the toolkit as a git dependency managed with uv:

```bash
uv add "service-toolkit @ git+https://github.com/LeavePulse/service-toolkit.git"
```

Install with extras when needed:

```bash
uv add "service-toolkit[nats,grpc,tracing] @ git+https://github.com/LeavePulse/service-toolkit.git"
uv add --dev "service-toolkit[grpc-codegen] @ git+https://github.com/LeavePulse/service-toolkit.git"
```

Run tests with:

```bash
uv run pytest
```

Run the same Python quality gate as the shared `code-quality.yml` workflow:

```bash
uv run lp-ci
```

`lp-ci` runs `uv sync --locked --no-sources`, Ruff, `lp-arch-lint`, MyPy,
Bandit, detect-secrets, and Pytest. Services can override paths or skips in
`[tool.service_toolkit.ci]`, or use flags such as `--no-sync` for an already
synced local environment.
