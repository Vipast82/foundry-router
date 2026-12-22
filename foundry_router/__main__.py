"""`python -m foundry_router` — the container entrypoint."""

import asyncio
import contextlib
import logging
import os

import uvicorn

from .main import create_app

log = logging.getLogger("foundry_router")


def run() -> None:
    app = create_app()
    cfg = app.state.services.config_store.config
    host = os.environ.get("FOUNDRY_HOST") or cfg.server.host
    port = int(os.environ.get("FOUNDRY_PORT") or cfg.server.port)
    sec = cfg.secrets
    # v0.181.315: while users are on, the socket's own address decides (the allow-list and
    # the try limits), so no forwarding header from loopback is believed. With a trusted proxy
    # set, proxy_trust.py reads those headers and needs the socket's own address
    proxy = not (bool(getattr(getattr(cfg, "users_auth", None), "enabled", False))
                 or bool(sec.trusted_proxies))
    app.state.proxy_headers = proxy        # Access → Users says a restart is still needed
    if not sec.https_enabled:
        uvicorn.run(app, host=host, port=port, log_level="info", proxy_headers=proxy)
        return
    # Access → Secrets: a second, HTTPS-only listener (self-signed, pinned by
    # fingerprint) for secret traffic. Same app; only the plain server runs the
    # lifespan, so background work starts once.
    from .config import data_dir
    from .tls import ensure_cert
    tls_port = int(os.environ.get("FOUNDRY_TLS_PORT") or sec.https_port)
    try:
        cert, key, fp = ensure_cert(data_dir())
    except Exception:                                            # noqa: BLE001
        log.exception("could not make the HTTPS certificate: serving plain HTTP only")
        uvicorn.run(app, host=host, port=port, log_level="info", proxy_headers=proxy)
        return
    plain = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info",
                                          proxy_headers=proxy))
    tls = uvicorn.Server(uvicorn.Config(app, host=host, port=tls_port, log_level="info",
                                        ssl_certfile=str(cert), ssl_keyfile=str(key),
                                        lifespan="off", proxy_headers=proxy))
    tls.capture_signals = contextlib.nullcontext      # the plain server owns the signals

    async def mark_running(t):
        # v0.181.315: "the HTTPS listener is running" only once it has bound its port
        while not tls.started and not t.done():
            await asyncio.sleep(0.2)
        if tls.started and not t.done():
            app.state.tls = {"port": tls_port, "fingerprint": fp}
        await asyncio.wait({t})
        app.state.tls = None

    async def both():
        t = asyncio.create_task(tls.serve())
        w = asyncio.create_task(mark_running(t))
        try:
            await plain.serve()
        finally:
            tls.should_exit = True
            await t
            w.cancel()
    asyncio.run(both())


if __name__ == "__main__":
    run()
