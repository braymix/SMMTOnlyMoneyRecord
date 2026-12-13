"""Costruzione del client Meta e del publisher dalla configurazione."""

from __future__ import annotations

import httpx

from app.config import Settings
from app.meta.client import InstagramClient
from app.meta.publisher import Publisher


def build_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.meta_http_timeout_s, connect=5.0),
        headers={"User-Agent": "ig-autopost/0.1"},
        follow_redirects=False,
    )


def build_instagram_client(settings: Settings, http: httpx.AsyncClient) -> InstagramClient:
    return InstagramClient(
        http,
        api_version=settings.meta_api_version,
        app_id=settings.meta_app_id,
        app_secret=settings.meta_app_secret.get_secret_value(),
        graph_host=settings.meta_graph_base.rsplit("/", 1)[0],
        config_id=settings.meta_ig_config_id,
    )


def build_publisher(settings: Settings, client: InstagramClient) -> Publisher:
    return Publisher(
        client,
        poll_intervals_s=settings.meta_poll_intervals_s,
        container_timeout_s=settings.meta_container_timeout_s,
    )
