"""Restrict endpoints to browsers and clients on this computer."""

import ipaddress
from collections.abc import Callable

from fastapi import HTTPException, Request

from app.core.config import Settings


def local_only(
    settings: Settings, code: str, messages: dict[str, str]
) -> Callable[[Request], None]:
    """Build a dependency that allows only loopback clients from allowed origins.

    `messages` maps "client", "origin", and "cross_site" to the error text for
    each rejection. Clients in settings.trusted_local_networks also count as local
    (for a container whose ports are published only on the host's loopback).
    Behind a reverse proxy every client looks local, so this check only protects a
    server reachable from this computer alone."""

    trusted = settings.trusted_local_networks

    def reject(reason: str) -> HTTPException:
        return HTTPException(403, detail={"code": code, "message": messages[reason]})

    def check(request: Request) -> None:
        try:
            if request.client is None:
                raise ValueError
            address = ipaddress.ip_address(request.client.host)
            if not address.is_loopback and not any(address in network for network in trusted):
                raise ValueError
        except ValueError:
            raise reject("client") from None
        origin = request.headers.get("origin")
        allowed = {str(value).rstrip("/") for value in settings.cors_origins}
        if request.url.hostname in {"127.0.0.1", "localhost", "::1"}:
            allowed.add(f"{request.url.scheme}://{request.url.netloc}")
        if origin and origin not in allowed:
            raise reject("origin")
        if request.headers.get("sec-fetch-site") == "cross-site" and not origin:
            raise reject("cross_site")

    return check
