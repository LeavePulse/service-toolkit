"""gRPC server lifecycle helpers."""

from __future__ import annotations

import logging
import os
import ssl
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, NamedTuple

import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc
from grpc_reflection.v1alpha import reflection
from prometheus_client import Counter

from .health import HealthServicer

if TYPE_CHECKING:
    from auth_service_sdk import JWTVerifier

    from .authorization import CallerPolicy
    from .interceptors import AlternateTokenVerifier

logger = logging.getLogger(__name__)

_SERVER: grpc.aio.Server | None = None

#: Each created server's health servicer, keyed by the server's identity, so
#: stopping the server can report NOT_SERVING first.
_HEALTH: dict[int, HealthServicer] = {}

_TLS_RELOAD_FAILURES = Counter(
    "leavepulse_grpc_server_tls_reload_failures_total",
    "Times a server's certificate provider failed or gave unusable material; "
    "the last good material stayed served",
    ["port"],
)


class ServerCertificate(NamedTuple):
    """The material a server presents and checks callers against, at one time.

    What a :data:`CertificateProvider` hands back: the server's chain, its key,
    and the CA client certificates must be signed by. All three together, so a
    renewal that also rotates the CA is one swap and never half of one.
    """

    #: The server's own certificate chain, PEM.
    certificate: bytes
    #: Its private key, PEM.
    private_key: bytes
    #: CA that client certificates must be signed by.
    client_ca: bytes | None = None


#: Returns the material to serve now. Called before EVERY new TLS handshake,
#: from gRPC's own thread, so it must be cheap and must not block: return what
#: the consumer keeps in memory and swaps when it renews, never read a store.
CertificateProvider = Callable[[], ServerCertificate]


class ServerTls(NamedTuple):
    """What a service needs to serve gRPC over TLS, and to demand it back.

    Optional everywhere it is accepted: a service that passes nothing keeps the
    plaintext port it had. That is deliberate rather than lenient — these ports
    sit on private networks and several services have no certificate to serve,
    so a toolkit that refused to start without one would be a toolkit nobody
    could upgrade to.

    ``client_ca`` is the half that turns TLS into mTLS. With it the server
    demands a certificate signed by that CA and refuses a caller without one, so
    the peer is authenticated by something it holds rather than by something it
    says. A bearer token in a header proves whoever sent it read the token; a
    client certificate proves the sender holds a private key, and that key never
    travels.

    Certificates as PEM bytes rather than paths: a caller may hold them in a
    secret store, an env var, or a file, and a helper that only accepted paths
    would force the first two to write them to disk to be usable.
    """

    #: The server's own certificate chain, PEM.
    certificate: bytes
    #: Its private key, PEM.
    private_key: bytes
    #: CA that client certificates must be signed by. None serves TLS without
    #: asking the caller for one.
    client_ca: bytes | None = None
    #: Where renewed material comes from. None serves the fields above for the
    #: life of the process, exactly as before this existed.
    #:
    #: It runs before every new handshake, on gRPC's own thread, and that
    #: handshake waits for it: it must return material already in memory and
    #: never block (a provider taking 1 s made four concurrent handshakes take
    #: 5 s). Material it returns that cannot be served is refused, counted in
    #: ``leavepulse_grpc_server_tls_reload_failures_total``, and the last good
    #: material stays served. Whether the port demands client certificates is
    #: fixed by ``client_ca`` here at bind time; the provider cannot change it.
    #:
    #: Within that mode the provider fully controls which CA client
    #: certificates are checked against, with no pinning to the CA given here:
    #: whoever can change what it returns decides who may call. Its material
    #: must come from a source as trusted as this process's own key.
    certificate_provider: CertificateProvider | None = None


def peer_certificate_pem(context: object) -> str:
    """The verified client certificate of the caller, or "".

    Only meaningful when the server demanded one: the value comes from gRPC's
    auth context, which is populated after the handshake has already checked the
    chain against the configured CA. So a servicer reading this is reading an
    identity that has been proven, not one that has been claimed — which is the
    distinction that makes it worth more than a header.

    Empty for a plaintext port, or for a TLS port serving without client auth.
    A caller has to treat that as "unknown", never as "trusted".
    """
    auth = getattr(context, "auth_context", None)
    if auth is None:
        return ""
    try:
        identities = auth().get("x509_pem_cert") or ()
    except Exception:
        # Reported, not swallowed: a context that cannot answer is either a
        # double in a test or a gRPC version whose auth context has moved, and
        # the second is worth knowing about — every caller of this would
        # silently read "no certificate" and treat the peer as unknown.
        logger.warning("could not read the peer certificate from the call context")
        return ""
    if not identities:
        return ""
    first = identities[0]
    return first.decode() if isinstance(first, bytes) else str(first)


def _certificate_config(
    material: ServerCertificate,
) -> grpc.ServerCertificateConfiguration:
    return grpc.ssl_server_certificate_configuration(
        [(material.private_key, material.certificate)],
        root_certificates=material.client_ca,
    )


def _check_usable(material: ServerCertificate, *, client_auth: bool) -> None:
    """Raise unless gRPC can serve *material* on a port of this client-auth mode.

    Checked here because gRPC checks it only inside its own handshake, where a
    bad certificate, a key that is not the certificate's, or an unreadable CA
    fails that connection and leaves no trace the toolkit can count.
    """
    if not material.certificate or not material.private_key:
        msg = "the provider returned no certificate or no key"
        raise ValueError(msg)
    if client_auth and not material.client_ca:
        # Client auth is fixed when the port opens; material with no CA would
        # refuse every caller rather than serve without auth.
        msg = "the provider returned no client CA for a port that demands one"
        raise ValueError(msg)
    if not client_auth and material.client_ca:
        # The same fixed mode the other way: the CA could never be enforced,
        # so accepting it would only let the operator believe callers are checked.
        msg = (
            "the provider returned a client CA for a port opened without client "
            "auth; demanding client certificates needs a restart with a client_ca"
        )
        raise ValueError(msg)
    # OpenSSL from the standard library rather than ``cryptography``, which
    # is only a test dependency here: loading the pair is what proves the
    # chain parses and the key is the leaf's.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with _in_memory(material.certificate) as chain, _in_memory(material.private_key) as key:
        context.load_cert_chain(chain, key)
    if material.client_ca:
        context.load_verify_locations(cadata=material.client_ca.decode("ascii"))


@contextmanager
def _in_memory(data: bytes) -> Iterator[str]:
    """A path that reads *data*, for ``ssl`` APIs that only take paths.

    An anonymous memory file, so a private key never lands on a filesystem
    where another process could find it.
    """
    fd = os.memfd_create("leavepulse-grpc-tls", os.MFD_CLOEXEC)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        yield f"/proc/self/fd/{fd}"
    finally:
        os.close(fd)


def _certificate_fetcher(
    provider: CertificateProvider, initial: ServerCertificate, *, port: int
) -> Callable[[], grpc.ServerCertificateConfiguration | None]:
    """The callback gRPC calls before each handshake, around *provider*.

    Returns None (keep serving the current configuration) when the material is
    unchanged, so an unchanged certificate is not rebuilt per connection; and
    when the provider fails or hands back material the server cannot serve, so
    a broken renewal leaves the last good certificate in place instead of
    refusing every new caller. Such a failure is logged and counted, never
    raised: an exception here would surface in gRPC's thread, not in the
    consumer's code.
    """
    client_auth = initial.client_ca is not None
    last_good = initial

    def fetch() -> grpc.ServerCertificateConfiguration | None:
        nonlocal last_good
        try:
            material = provider()
            if material == last_good:
                return None
            _check_usable(material, client_auth=client_auth)
            config = _certificate_config(material)
        except Exception:
            _TLS_RELOAD_FAILURES.labels(port=str(port)).inc()
            logger.exception(
                "gRPC port %d: certificate provider failed; serving the last good certificate",
                port,
            )
            return None
        last_good = material
        return config

    return fetch


def _server_credentials(tls: ServerTls, *, port: int) -> grpc.ServerCredentials:
    # Demanded, not merely accepted. Optional client auth means a caller
    # without a certificate still gets through, so every servicer would have
    # to check for one and the guarantee would be whatever the least careful
    # of them does.
    require_client_auth = tls.client_ca is not None
    if tls.certificate_provider is None:
        return grpc.ssl_server_credentials(
            [(tls.private_key, tls.certificate)],
            root_certificates=tls.client_ca,
            require_client_auth=require_client_auth,
        )
    initial = ServerCertificate(tls.certificate, tls.private_key, tls.client_ca)
    return grpc.dynamic_ssl_server_credentials(
        _certificate_config(initial),
        _certificate_fetcher(tls.certificate_provider, initial, port=port),
        require_client_authentication=require_client_auth,
    )


def create_grpc_server(
    *,
    port: int = 50051,
    interceptors: Sequence[grpc.aio.ServerInterceptor] = (),
    reflection_enabled: bool = True,
    service_names: Sequence[str] = (),
    tls: ServerTls | None = None,
) -> grpc.aio.Server:
    """Create a gRPC async server (not yet started).

    Returns the server so callers can register servicers before starting.

    *tls* serves the port over TLS, and demands a client certificate when it
    carries a ``client_ca``. None keeps the plaintext port, which is what every
    caller had before this existed. With a ``certificate_provider`` the port
    asks it for the current material before every new handshake, so a renewed
    certificate or CA is served without a restart; connections already open
    keep the material they were made with.
    """
    global _SERVER  # noqa: PLW0603

    server = grpc.aio.server(
        interceptors=list(interceptors),
        options=[
            ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ("grpc.max_send_message_length", 16 * 1024 * 1024),
        ],
    )
    if tls is None:
        server.add_insecure_port(f"[::]:{port}")
    else:
        server.add_secure_port(f"[::]:{port}", _server_credentials(tls, port=port))

    # Health check: this package's asyncio servicer (see .health for why not
    # grpc_health's). "" is SERVING from construction, each named service here.
    health_servicer = HealthServicer()
    for name in service_names:
        health_servicer.set(name, health_pb2.HealthCheckResponse.SERVING)
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    _HEALTH[id(server)] = health_servicer

    # Reflection
    if reflection_enabled:
        service_names_for_reflection = [
            health_pb2.DESCRIPTOR.services_by_name["Health"].full_name,
            *service_names,
            reflection.SERVICE_NAME,
        ]
        reflection.enable_server_reflection(service_names_for_reflection, server)

    _SERVER = server
    logger.info("Created gRPC server on port %d", port)
    return server


async def start_grpc_server(server: grpc.aio.Server | None = None) -> None:
    """Start the gRPC server."""
    srv = server or _SERVER
    if srv is None:
        msg = "No gRPC server created. Call create_grpc_server() first."
        raise RuntimeError(msg)
    await srv.start()
    logger.info("gRPC server started")


async def stop_grpc_server(
    server: grpc.aio.Server | None = None,
    *,
    grace: float = 5.0,
) -> None:
    """Gracefully stop the gRPC server."""
    global _SERVER  # noqa: PLW0603
    srv = server or _SERVER
    if srv is None:
        return
    servicer = _HEALTH.pop(id(srv), None)
    if servicer is not None:
        # Every status reads NOT_SERVING from here on, and every watcher is
        # told before the server stops taking calls.
        servicer.enter_graceful_shutdown()
    await srv.stop(grace=grace)
    _SERVER = None
    logger.info("gRPC server stopped")


ServiceRegistrar = Callable[[grpc.aio.Server], None]


def build_grpc_lifecycle(
    *,
    service_name: str,
    port: int,
    internal_token: str | None = None,
    internal_token_exempt_methods: Sequence[str] = (),
    require_internal_token: bool = True,
    alternate_token_verifier: AlternateTokenVerifier | None = None,
    jwt_verifier: JWTVerifier[Any] | None = None,
    retain_verified_bearer: bool = False,
    reflection_enabled: bool = True,
    service_names: Sequence[str] = (),
    registrars: Sequence[ServiceRegistrar] = (),
    tls: ServerTls | None = None,
    caller_policy: CallerPolicy | None = None,
) -> tuple[Callable[[], object], Callable[[], object]]:
    """Build startup/shutdown callables for Litestar ``on_startup``/``on_shutdown``.

    This is the gRPC counterpart of ``create_service_app()`` — it eliminates
    the duplicated setup.py boilerplate across services.

    *registrars* are callables that receive the ``grpc.aio.Server`` and should
    call ``add_<X>Servicer_to_server(servicer, server)``.

    *jwt_verifier* (optional) — when supplied, installs
    :class:`~service_toolkit.grpc.jwt_forwarding.JwtContextServerInterceptor`,
    which decodes the inbound ``authorization`` JWT and exposes it via the
    ``current_jwt_payload`` contextvar for servicers to consume with their
    existing permission helpers.

    *retain_verified_bearer* (default ``False``, needs *jwt_verifier*) — also
    keeps the raw JWT of each unary call the verifier accepted, for that call
    only, so the single client built with ``verified_bearer_handoff=True`` can
    act as the same user upstream. No other channel sends it.

    *require_internal_token* (default ``True``) — fail closed. Many servicers
    treat "no inbound JWT" as a trusted internal/admin caller, which is only
    sound when the :class:`InternalTokenInterceptor` is actually installed to
    gate the port. The interceptor is installed only when *internal_token* is
    set, so a missing token would silently open the entire internal/admin
    surface to anyone who can reach the port. When this flag is ``True`` and no
    token is configured, startup raises instead of booting wide open. Pass
    ``require_internal_token=False`` (e.g. ``not settings.debug``) only for
    services that deliberately run token-less, such as local dev or services
    whose every RPC is JWT-authenticated.

    *alternate_token_verifier* (optional) — a second credential this service
    accepts on ``x-internal-token``, consulted only when the shared secret does
    not match. It exists so a service can admit callers it authenticates its own
    way (the control-plane's per-host agent tokens) without every service
    learning about them, and without loosening anything by default: unset means
    shared-token-only, exactly as before.

    *caller_policy* (optional) — the methods decided per caller instead of by
    the platform token (:mod:`.authorization`). Each listed method must be one
    this server serves: startup checks every one against the registered
    services' descriptors, after the registrars and before the port opens, and
    refuses to start otherwise.

    A *complete* caller policy decides every served method (startup also
    refuses a served method it does not list) and is enforced whatever
    *require_internal_token* says: that flag only ever concerned the platform
    token, and DEBUG must not open a port whose every method has its callers.
    One without any caller credential refuses to build.

    Returns ``(startup, shutdown)`` async callables.
    """

    if retain_verified_bearer and jwt_verifier is None:
        msg = (
            f"{service_name}: retain_verified_bearer needs a jwt_verifier; only "
            "a token the inbound verifier accepted may be retained."
        )
        raise RuntimeError(msg)

    complete = caller_policy is not None and caller_policy.complete
    if complete and caller_policy is not None and not caller_policy.has_credentials:
        msg = (
            f"{service_name}: the complete caller policy has no caller credential "
            "configured (INTERNAL_CALLER_TOKENS), so it could admit no one."
        )
        raise RuntimeError(msg)
    if require_internal_token and not internal_token and not complete:
        msg = (
            f"{service_name}: internal_token is required but not configured. "
            "Set INTERNAL_TOKEN (service-to-service auth) or pass "
            "require_internal_token=False to explicitly run the gRPC server "
            "without internal-token gating (dev / fully JWT-authenticated only)."
        )
        raise RuntimeError(msg)

    async def _startup() -> None:
        from .metrics import GrpcServerMetricsInterceptor
        from .servicer import DomainErrorServerInterceptor

        interceptors: list[grpc.aio.ServerInterceptor] = [
            GrpcServerMetricsInterceptor(service_name)
        ]
        if internal_token or caller_policy is not None:
            from .interceptors import InternalTokenInterceptor

            interceptors.append(
                InternalTokenInterceptor(
                    internal_token,
                    exempt_methods=internal_token_exempt_methods,
                    alternate_verifier=alternate_token_verifier,
                    policy=caller_policy,
                )
            )

        if jwt_verifier is not None:
            from .jwt_forwarding import JwtContextServerInterceptor

            interceptors.append(
                JwtContextServerInterceptor(
                    jwt_verifier, retain_verified_bearer=retain_verified_bearer
                )
            )

        # Innermost interceptor: convert awesome-errors domain exceptions raised
        # by a servicer into precise gRPC status codes so the metrics interceptor
        # records the real code and clients see UNAUTHENTICATED/NOT_FOUND/…
        # instead of UNKNOWN. Must wrap the servicer directly, hence appended
        # last (grpc.aio applies the last interceptor closest to the handler).
        interceptors.append(DomainErrorServerInterceptor())

        server = create_grpc_server(
            port=port,
            interceptors=interceptors,
            reflection_enabled=reflection_enabled,
            service_names=service_names,
            tls=tls,
        )

        for registrar in registrars:
            registrar(server)

        if caller_policy is not None:
            served = [
                health_pb2.DESCRIPTOR.services_by_name["Health"].full_name,
                *service_names,
            ]
            if reflection_enabled:
                served.append(reflection.SERVICE_NAME)
            caller_policy.check_served(served)

        await start_grpc_server(server)
        logger.info("%s gRPC server started on port %d", service_name, port)

    async def _shutdown() -> None:
        await stop_grpc_server()
        logger.info("%s gRPC server stopped", service_name)

    return _startup, _shutdown


__all__ = [
    "build_grpc_lifecycle",
    "create_grpc_server",
    "start_grpc_server",
    "stop_grpc_server",
]
