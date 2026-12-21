"""Manage encrypted model profiles, retaining the legacy current gateway record."""

from dataclasses import replace
from typing import Annotated, Any, Callable, Literal
from uuid import uuid4
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from local_host.resume_screening import ScreeningService
from local_host.ai import gateway_health


class GatewayBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    base_url: str = Field(min_length=8, max_length=1000)
    model: str = Field(min_length=1, max_length=200)
    api_key: str = Field(default="", max_length=2000)


class ProfileBody(GatewayBody):
    id: str | None = Field(default=None, min_length=1, max_length=32)
    name: str = Field(default="", max_length=100)


Purpose = Literal["chat", "analysis", "writing", "projects", "screening"]


class AssignmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    assignments: dict[Purpose, Annotated[str, Field(min_length=1, max_length=32)]]


Profile = dict[str, str]


def gateway_routes(
    service: ScreeningService, require_idle: Callable[[], None]
) -> APIRouter:
    router = APIRouter(prefix="/gateway")

    if service.settings.model_delegate is not None:

        @router.post("/check")
        async def delegated_health() -> dict[str, Any]:
            return await service.check_gateway()

        @router.get("/profiles")
        async def managed_profiles() -> dict[str, Any]:
            return {
                "assignments": {},
                "profiles": [
                    {
                        "id": "original",
                        "name": "Agentctl",
                        "base_url": service.settings.ai_gateway_url,
                        "model": service.settings.ai_gateway_model,
                        "current": True,
                    }
                ],
            }

        return router

    def profiles() -> list[Profile]:
        current = service.store.config("gateway")
        if not current and service.settings.ai_gateway_enabled:
            current = dict(
                base_url=service.settings.ai_gateway_url,
                model=service.settings.ai_gateway_model,
                api_key=service.settings.ai_gateway_api_key,
            )
        if not current:
            return []
        others = service.store.config("gateway_alternatives") or {}
        return [{"id": "original", "name": "", **current}, *others.values()]

    def find(items: list[Profile], profile_id: str) -> Profile:
        for item in items:
            if item["id"] == profile_id:
                return item
        raise HTTPException(404, detail={"code": "model_gateway_profile_missing"})

    def assignments() -> dict[str, str]:
        return service.store.config("gateway_assignments") or {}

    def present(items: list[Profile]) -> dict[str, Any]:
        return {
            "assignments": assignments(),
            "profiles": [
                {
                    **{k: item[k] for k in ("id", "name", "base_url", "model")},
                    "current": i == 0,
                }
                for i, item in enumerate(items)
            ],
        }

    def persist(items: list[Profile], previous: list[Profile]) -> None:
        changes: dict[str, dict[str, Any] | None] = {
            "gateway_alternatives": {p["id"]: p for p in items[1:]}
        }
        if not previous or items[0] != previous[0]:
            changes["gateway"] = items[0]
        service.store.update_configs(changes)

    async def test(item: Profile, previous: list[Profile]) -> dict[str, Any]:
        candidate = replace(
            service.settings,
            ai_gateway_url=item["base_url"],
            ai_gateway_model=item["model"],
            ai_gateway_api_key=item["api_key"],
        )
        try:
            parsed = urlsplit(item["base_url"])
            if parsed.username is not None or any(
                c in item["base_url"] for c in ("?", "#", "\\")
            ):
                raise ValueError
            candidate.validate()
        except ValueError:
            raise HTTPException(
                422, detail={"code": "model_gateway_url_invalid"}
            ) from None
        health = await gateway_health(candidate)
        if profiles() != previous:
            raise HTTPException(409, detail={"code": "model_gateway_profiles_changed"})
        if previous and previous[0] == item:
            service.gateway = health
        if health["status"] != "ready":
            raise HTTPException(422, detail={"code": health["code"]})
        return health

    @router.post("/profiles")
    async def save(body: ProfileBody) -> dict[str, Any]:
        require_idle()
        previous = profiles()
        old = find(previous, body.id) if body.id else None
        key = body.api_key or (
            old["api_key"] if old and old["base_url"] == body.base_url else ""
        )
        if not key:
            raise HTTPException(422, detail={"code": "model_gateway_key_required"})
        item = {
            "id": body.id or uuid4().hex,
            "name": body.name,
            "model": body.model,
            "base_url": body.base_url,
            "api_key": key,
        }
        health = await test(item, previous)
        require_idle()
        items = (
            [item if p == old else p for p in previous] if old else [*previous, item]
        )
        persist(items, previous)
        if items[0] == item:
            service.gateway = health
        return present(items)

    @router.post("")
    async def configure_gateway(body: GatewayBody) -> dict[str, Any]:
        current = profiles()
        await save(
            ProfileBody(
                **body.model_dump(),
                id=current[0]["id"] if current else None,
                name=current[0]["name"] if current else "",
            )
        )
        return service.status()["gateway"]

    @router.post("/check")
    async def check_gateway() -> dict[str, Any]:
        return await service.check_gateway()

    @router.get("/profiles")
    async def list_profiles() -> dict[str, Any]:
        return present(profiles())

    @router.post("/assignments")
    async def assign(body: AssignmentBody) -> dict[str, Any]:
        """Replace explicit bindings. Omitted purposes follow the current profile."""
        require_idle()
        items = profiles()
        previous = assignments()
        desired: dict[str, str] = {k: v for k, v in body.assignments.items()}
        if previous == desired:
            return present(items)
        if not items:
            raise HTTPException(404, detail={"code": "model_gateway_profile_missing"})
        for profile_id in set(desired.values()):
            find(items, profile_id)
        # Check each new destination once, including a return to the default.
        changed = {
            desired.get(purpose, items[0]["id"])
            for purpose in previous.keys() | desired.keys()
            if previous.get(purpose) != desired.get(purpose)
        }
        for item in items:
            if item["id"] in changed:
                await test(item, items)
                require_idle()
                if previous != assignments():
                    raise HTTPException(
                        409, detail={"code": "model_gateway_profiles_changed"}
                    )
        service.store.set_config("gateway_assignments", desired)
        return present(items)

    @router.post("/profiles/{profile_id}/check")
    async def check(profile_id: str) -> dict[str, Any]:
        items = profiles()
        await test(find(items, profile_id), items)
        return present(items)

    @router.post("/profiles/{profile_id}/activate")
    async def activate(profile_id: str) -> dict[str, Any]:
        require_idle()
        previous = profiles()
        item = find(previous, profile_id)
        health = await test(item, previous)
        require_idle()
        items = [item, *(p for p in previous if p != item)]
        persist(items, previous)
        service.gateway = health
        return present(items)

    @router.delete("/profiles/{profile_id}")
    async def delete(profile_id: str) -> dict[str, Any]:
        require_idle()
        previous = profiles()
        item = find(previous, profile_id)
        if item == previous[0]:
            raise HTTPException(409, detail={"code": "model_gateway_current"})
        if profile_id in assignments().values():
            raise HTTPException(409, detail={"code": "model_gateway_profile_in_use"})
        items = [p for p in previous if p != item]
        persist(items, previous)
        return present(items)

    return router
