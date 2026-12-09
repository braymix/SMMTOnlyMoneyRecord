"""Dipendenze comuni delle route protette."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.config import Settings
from app.services.container import Services
from app.web.security import require_login, verify_csrf


def get_services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


ServicesDep = Annotated[Services, Depends(get_services)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]

# Ogni router protetto usa queste due dipendenze: login + CSRF sulle richieste che modificano.
PROTECTED = [Depends(require_login), Depends(verify_csrf)]


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"
