"""`build_shared_channel(wait_for_ready=True)` over a server that restarts."""

from __future__ import annotations

import asyncio

import grpc
import pytest

from service_toolkit.grpc.channels import build_shared_channel, close_shared_channels


class _Echo(grpc.GenericRpcHandler):
    def service(self, handler_call_details):
        async def answer(request, context):
            return request

        return grpc.unary_unary_rpc_method_handler(answer)


async def _serve(port: int) -> tuple[grpc.aio.Server, int]:
    server = grpc.aio.server()
    server.add_generic_rpc_handlers((_Echo(),))
    bound = server.add_insecure_port(f"127.0.0.1:{port}")
    await server.start()
    return server, bound


@pytest.mark.asyncio
@pytest.mark.parametrize("patient", [True, False])
async def test_a_call_during_a_restart(patient: bool) -> None:
    server, port = await _serve(0)
    channel = build_shared_channel(
        key="restarts", target=f"127.0.0.1:{port}", wait_for_ready=patient
    )
    call = channel.unary_unary("/a/b")
    try:
        assert await call(b"1", timeout=5) == b"1"
        await server.stop(None)
        await asyncio.sleep(0.2)
        waiting = asyncio.ensure_future(call(b"2", timeout=10))
        await asyncio.sleep(0.5)
        server, _ = await _serve(port)
        if patient:
            assert await waiting == b"2"
        else:
            with pytest.raises(grpc.aio.AioRpcError) as refused:
                await waiting
            assert refused.value.code() is grpc.StatusCode.UNAVAILABLE
    finally:
        await close_shared_channels("restarts")
        await server.stop(None)


@pytest.mark.asyncio
async def test_one_that_stays_away_ends_with_the_calls_timeout() -> None:
    server, port = await _serve(0)
    await server.stop(None)
    channel = build_shared_channel(
        key="away", target=f"127.0.0.1:{port}", wait_for_ready=True
    )
    try:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await channel.unary_unary("/a/b")(b"", timeout=0.5)
        assert refused.value.code() is grpc.StatusCode.DEADLINE_EXCEEDED
    finally:
        await close_shared_channels("away")
