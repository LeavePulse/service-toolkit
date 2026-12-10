"""A renewed certificate is served without a restart.

A server whose certificate lives 30 days and is re-issued at 2/3 of its life
cannot depend on a restart to pick the new one up: a restart nobody scheduled
is an outage the day the renewal works and nobody restarts. With a
``certificate_provider`` the toolkit asks for the current material on every new
connection, so the next handshake after a renewal already uses it.

Real handshakes on localhost, like the static-TLS tests: only a connection can
show which certificate the server actually presented.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import Callable
from pathlib import Path

import grpc
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from prometheus_client import REGISTRY
from test_grpc_server_tls import _free_port, _health, _key_pem, _pair, _pem

from service_toolkit.grpc import (
    ServerCertificate,
    ServerTls,
    create_grpc_server,
    stop_grpc_server,
)

#: A private subchannel pool per channel, so each channel makes its own
#: connection (and so its own handshake) instead of reusing another's.
_OWN_CONNECTION = [("grpc.use_local_subchannel_pool", 1)]


def _material(ca: tuple, name: str = "localhost") -> ServerCertificate:
    """A server leaf signed by *ca*, with *ca* as the client CA."""
    cert, key = _pair(name, issuer=ca)
    return ServerCertificate(
        certificate=_pem(cert), private_key=_key_pem(key), client_ca=_pem(ca[0])
    )


def _client(ca: tuple) -> grpc.ChannelCredentials:
    """A caller trusting only *ca*, presenting a P-256 leaf *ca* signed."""
    cert, key = _pair("host:node-1", issuer=ca)
    return grpc.ssl_channel_credentials(
        root_certificates=_pem(ca[0]),
        private_key=_key_pem(key),
        certificate_chain=_pem(cert),
    )


async def _admitted(port: int, credentials: grpc.ChannelCredentials) -> bool:
    async with grpc.aio.secure_channel(
        f"localhost:{port}", credentials, options=_OWN_CONNECTION
    ) as channel:
        return await _health(channel)


def _failures(port: int) -> float:
    return (
        REGISTRY.get_sample_value(
            "leavepulse_grpc_server_tls_reload_failures_total", {"port": str(port)}
        )
        or 0.0
    )


async def _presented_leaf(port: int, ca: tuple, workdir: Path) -> bytes:
    """The DER leaf the server presents to one new handshake.

    A raw TLS connection, not a gRPC channel: grpc-python does not expose the
    server's certificate to the caller, and only the leaf itself shows which
    one was served when old and new share a CA.
    """
    cert, key = _pair("host:node-1", issuer=ca)
    (workdir / "client.crt").write_bytes(_pem(cert))
    (workdir / "client.key").write_bytes(_key_pem(key))
    context = ssl.create_default_context(cadata=_pem(ca[0]).decode())
    context.load_cert_chain(workdir / "client.crt", workdir / "client.key")
    # The fixture certificates carry no Authority Key Identifier, which
    # Python's strict mode demands and gRPC's BoringSSL does not.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    context.set_alpn_protocols(["h2"])
    _, writer = await asyncio.open_connection(
        "localhost", port, ssl=context, server_hostname="localhost"
    )
    try:
        leaf = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
    assert leaf is not None
    return bytes(leaf)


def _der(material: ServerCertificate) -> bytes:
    return x509.load_pem_x509_certificate(material.certificate).public_bytes(
        serialization.Encoding.DER
    )


class _Holder:
    """What a consumer keeps in memory and swaps when it renews."""

    def __init__(self, current: ServerCertificate) -> None:
        self.current = current
        self.error: Exception | None = None

    def __call__(self) -> ServerCertificate:
        if self.error is not None:
            raise self.error
        return self.current


async def _serve_dynamic(port: int, holder: _Holder) -> grpc.aio.Server:
    first = holder.current
    tls = ServerTls(
        certificate=first.certificate,
        private_key=first.private_key,
        client_ca=first.client_ca,
        certificate_provider=holder,
    )
    server = create_grpc_server(port=port, tls=tls, reflection_enabled=False)
    await server.start()
    return server


@pytest.mark.asyncio
async def test_a_renewed_certificate_is_served_to_the_next_handshake() -> None:
    """Old and new leaves come from different CAs, so which CA a caller must
    trust tells which leaf the server presented."""
    old_ca, new_ca = _pair("old CA", ca=True), _pair("new CA", ca=True)
    holder = _Holder(_material(old_ca))
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        assert await _admitted(port, _client(old_ca))
        assert not await _admitted(port, _client(new_ca))

        holder.current = _material(new_ca)

        assert await _admitted(port, _client(new_ca))
        assert not await _admitted(port, _client(old_ca))
    finally:
        await server.stop(grace=0)


@pytest.mark.asyncio
async def test_a_renewed_leaf_under_the_same_ca_is_presented_without_restart(
    tmp_path: Path,
) -> None:
    """The 2/3-life renewal: same CA, new leaf. The handshake before shows the
    old leaf, the one after shows the new leaf, on the same running server."""
    ca = _pair("CA", ca=True)
    old, new = _material(ca), _material(ca)
    holder = _Holder(old)
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        assert await _presented_leaf(port, ca, tmp_path) == _der(old)

        holder.current = new

        assert await _presented_leaf(port, ca, tmp_path) == _der(new)
        assert await _admitted(port, _client(ca))
    finally:
        await server.stop(grace=0)


@pytest.mark.asyncio
async def test_a_failing_provider_presents_the_last_good_leaf(tmp_path: Path) -> None:
    ca = _pair("CA", ca=True)
    good = _material(ca)
    holder = _Holder(_material(ca))
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        holder.current = good
        assert await _presented_leaf(port, ca, tmp_path) == _der(good)

        holder.error = RuntimeError("secret store unreachable")
        holder.current = _material(ca)

        assert await _presented_leaf(port, ca, tmp_path) == _der(good)
        assert _failures(port) >= 1
    finally:
        await server.stop(grace=0)


@pytest.mark.asyncio
async def test_a_failing_provider_keeps_the_last_good_certificate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    old_ca, new_ca = _pair("old CA", ca=True), _pair("new CA", ca=True)
    holder = _Holder(_material(old_ca))
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        holder.current = _material(new_ca)
        assert await _admitted(port, _client(new_ca))

        holder.error = RuntimeError("secret store unreachable")
        with caplog.at_level(logging.ERROR, logger="service_toolkit.grpc.server"):
            assert await _admitted(port, _client(new_ca))
        assert not await _admitted(port, _client(old_ca))
        assert _failures(port) >= 1
        assert any(
            r.exc_info and "secret store unreachable" in str(r.exc_info[1])
            for r in caplog.records
        )
    finally:
        await server.stop(grace=0)


@pytest.mark.asyncio
async def test_material_without_a_client_ca_is_refused_and_the_last_good_kept() -> None:
    """The server demands client certificates from start to finish; material
    with no CA to check them against would refuse every caller."""
    ca = _pair("CA", ca=True)
    holder = _Holder(_material(ca))
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        holder.current = holder.current._replace(client_ca=None)
        assert await _admitted(port, _client(ca))
        assert _failures(port) >= 1
    finally:
        await server.stop(grace=0)


@pytest.mark.asyncio
async def test_without_a_provider_the_credentials_are_the_static_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Golden: every existing caller gets exactly the call it got before."""
    calls: list[tuple] = []

    def static(*args: object, **kwargs: object) -> grpc.ServerCredentials:
        calls.append((args, kwargs))
        return real_static(*args, **kwargs)

    def dynamic(*_a: object, **_k: object) -> None:
        raise AssertionError("no provider, no dynamic credentials")

    real_static = grpc.ssl_server_credentials
    monkeypatch.setattr(grpc, "ssl_server_credentials", static)
    monkeypatch.setattr(grpc, "dynamic_ssl_server_credentials", dynamic)
    material = _material(_pair("CA", ca=True))
    server = create_grpc_server(
        port=_free_port(),
        tls=ServerTls(material.certificate, material.private_key, material.client_ca),
        reflection_enabled=False,
    )
    await stop_grpc_server(server, grace=0)
    assert calls == [
        (
            ([(material.private_key, material.certificate)],),
            {"root_certificates": material.client_ca, "require_client_auth": True},
        )
    ]


@pytest.mark.asyncio
async def test_an_ed25519_client_leaf_is_refused_by_grpc_python() -> None:
    """The B2 probe, kept as a test: under an Ed25519 CA a P-256 client leaf
    completes the handshake and an Ed25519 one does not. This is why agent
    leaves are P-256 while the CA stays Ed25519; if a grpc release starts
    accepting Ed25519 leaves this fails and the decision can be revisited."""
    ca_key = ed25519.Ed25519PrivateKey.generate()
    ca = _pair("agent CA", ca=True, key=ca_key)
    port = _free_port()
    server = await _serve_dynamic(port, _Holder(_material(ca)))
    try:
        assert await _admitted(port, _client(ca))

        cert, key = _pair(
            "host:node-1", issuer=ca, key=ed25519.Ed25519PrivateKey.generate()
        )
        ed25519_client = grpc.ssl_channel_credentials(
            root_certificates=_pem(ca[0]),
            private_key=_key_pem(key),
            certificate_chain=_pem(cert),
        )
        assert not await _admitted(port, ed25519_client)
    finally:
        await server.stop(grace=0)


def _anonymous(ca: tuple) -> grpc.ChannelCredentials:
    """A caller trusting *ca* that presents no certificate of its own."""
    return grpc.ssl_channel_credentials(root_certificates=_pem(ca[0]))


def _with_empty_client_ca(ca: tuple) -> ServerCertificate:
    return _material(ca)._replace(client_ca=b"")


def _with_a_foreign_key(ca: tuple) -> ServerCertificate:
    return _material(ca)._replace(private_key=_material(ca).private_key)


def _with_a_garbage_certificate(ca: tuple) -> ServerCertificate:
    return _material(ca)._replace(certificate=b"not a pem")


def _with_a_garbage_client_ca(ca: tuple) -> ServerCertificate:
    return _material(ca)._replace(
        client_ca=b"-----BEGIN CERTIFICATE-----\nZZZ\n-----END CERTIFICATE-----\n"
    )


@pytest.mark.parametrize(
    "unusable",
    [
        _with_empty_client_ca,
        _with_a_foreign_key,
        _with_a_garbage_certificate,
        _with_a_garbage_client_ca,
    ],
)
@pytest.mark.asyncio
async def test_unusable_material_is_refused_counted_and_the_last_good_presented(
    unusable: Callable[[tuple], ServerCertificate], tmp_path: Path
) -> None:
    """Material gRPC would only reject inside its own handshake is checked
    before it is accepted, so the failure is counted and the last good leaf
    stays presented instead of every new caller being turned away unrecorded."""
    ca = _pair("CA", ca=True)
    good = _material(ca)
    holder = _Holder(good)
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        holder.current = unusable(ca)

        assert await _presented_leaf(port, ca, tmp_path) == _der(good)
        assert await _admitted(port, _client(ca))
        assert not await _admitted(port, _anonymous(ca))
        assert _failures(port) >= 1
    finally:
        await server.stop(grace=0)


@pytest.mark.asyncio
async def test_a_client_ca_on_a_port_opened_without_client_auth_is_refused() -> None:
    """Client auth is fixed when the port opens: a CA the provider adds later
    could never be enforced, so it is refused and counted, not silently
    ignored while the operator believes callers are being checked."""
    ca = _pair("CA", ca=True)
    holder = _Holder(_material(ca)._replace(client_ca=None))
    port = _free_port()
    server = await _serve_dynamic(port, holder)
    try:
        holder.current = _material(ca)

        assert await _admitted(port, _anonymous(ca))
        assert _failures(port) >= 1
    finally:
        await server.stop(grace=0)
