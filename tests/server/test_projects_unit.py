"""Role rights: deny by default, and every route says what it needs."""

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute

from swairm_server import bundles, daemon_link, dashboard, pages
from swairm_server.app import create_app
from swairm_server.auth import AuthSettings, current_session
from swairm_server.projects import RIGHTS, Permission, allowed

ROOT = Path(__file__).resolve().parents[2]
# Routes reachable without an operator session: health, and signing in or up.
PUBLIC = {"/health", "/api/auth/login", "/api/auth/register"}


def _calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    for dependency in dependant.dependencies:
        if dependency.call is not None:
            yield dependency.call
        yield from _calls(dependency)


def _flatten(routes: list[Any]) -> Iterator[APIRoute | APIWebSocketRoute]:
    for route in routes:
        if isinstance(route, APIRoute | APIWebSocketRoute):
            yield route
        elif hasattr(route, "original_router"):
            # FastAPI keeps included routers as such; their routes carry the prefix.
            yield from _flatten(route.original_router.routes)


def _all_routes() -> list[APIRoute | APIWebSocketRoute]:
    app = create_app(settings=AuthSettings(registration="open"))
    return list(_flatten(app.routes))


def _routes() -> list[APIRoute]:
    routes = [route for route in _all_routes() if isinstance(route, APIRoute)]
    # Guard against a FastAPI change hiding routes from this walk.
    assert {"/api/auth/login", "/api/daemons", "/api/projects"} <= {r.path for r in routes}
    return routes


def test_unknown_actions_and_non_members_are_refused() -> None:
    assert not allowed(None, "project.read")
    assert not allowed("owner", "project.delete_everything")
    with pytest.raises(ValueError, match="no rule"):
        Permission("project.delete_everything")


def test_every_project_route_declares_its_action() -> None:
    project_routes = [route for route in _routes() if "{project_id}" in route.path]

    assert project_routes
    for route in project_routes:
        checks = [call for call in _calls(route.dependant) if isinstance(call, Permission)]
        assert len(checks) == 1, route.path


DAEMON_TOKEN = {bundles.BASE_PATH, bundles.WORK_PATH}


def test_every_other_api_route_needs_an_operator_session() -> None:
    """Agents never hold an operator session, so they reach none of these routes."""
    for route in _routes():
        if route.path in PUBLIC | DAEMON_TOKEN | set(pages.read_files(ROOT / "web")):
            continue
        assert current_session in list(_calls(route.dependant)), route.path


def test_bundle_routes_need_a_daemon_assigned_to_the_task() -> None:
    """Authenticated by the daemon token, scoped to the daemon's own tasks (bundles)."""
    routes = [route for route in _routes() if route.path in DAEMON_TOKEN]
    assert {route.path for route in routes} == DAEMON_TOKEN
    for route in routes:
        calls = list(_calls(route.dependant))
        assert current_session not in calls, route.path
        assert any(
            getattr(call, "__module__", None) == bundles.__name__
            and getattr(call, "__name__", None) == "assigned"
            for call in calls
        ), route.path


def test_the_websocket_routes_are_the_daemons_and_the_dashboards() -> None:
    """The first authenticates daemons by their token (daemon_link), the second operators by
    their session and the page's origin (dashboard). Any new one needs a review."""
    websockets = [r.path for r in _all_routes() if isinstance(r, APIWebSocketRoute)]

    assert websockets == [daemon_link.PATH, dashboard.LIVE_PATH]


def test_the_rights_matrix_matches_the_documentation() -> None:
    page = (ROOT / "docs" / "coordination" / "projects.md").read_text(encoding="utf-8")
    documented = {
        action: frozenset(role.strip() for role in roles.split(","))
        for action, roles in re.findall(r"^\| `([a-z_.]+)` \| ([a-z, ]+) \|", page, re.MULTILINE)
    }

    assert documented == RIGHTS
