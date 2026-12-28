"""What the server says about itself and its resources, which no session changes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from ._server import Server, published

if TYPE_CHECKING:
    from collections.abc import Iterator

INVALID_PARAMS = -32602
SIZE_HINT = "anthropic/maxResultSizeChars"


@pytest.fixture(scope="module")
def server() -> Iterator[Server]:
    with Server() as running:
        yield running


@pytest.mark.qa("QA-MCP-012")
@pytest.mark.qa("QA-SURF-003")
def test_name_icon_and_size_hints(server: Server) -> None:
    info = server.initialized["serverInfo"]
    assert info["name"] == "agent-kwin"
    [icon] = info["icons"]
    assert icon["mimeType"] == "image/svg+xml"
    assert icon["src"].startswith("data:image/svg+xml;base64,")
    hints = {tool["name"]: tool.get("_meta", {}).get(SIZE_HINT) for tool in published()}
    large = {name: hint for name, hint in hints.items() if hint is not None}
    assert set(large) == {"element_query", "app_log"}
    assert all(type(hint) is int and hint > 0 for hint in large.values()), large
    assert not [tool["name"] for tool in published() if tool.get("icons")]


@pytest.mark.qa("QA-MCP-009")
def test_the_resource_lists(server: Server) -> None:
    capability = server.initialized["capabilities"]["resources"]
    assert not capability.get("listChanged"), capability
    resources = server.request("resources/list")["result"]["resources"]
    assert {resource["uri"] for resource in resources} == {
        "kwin://session",
        "kwin://windows",
        "kwin://desktops",
        "skill://migrate/SKILL.md",
    }
    templates = server.request("resources/templates/list")["result"]["resourceTemplates"]
    assert {template["uriTemplate"] for template in templates} == {
        "kwin://apps/{pid}/log",
        "kwin://screenshots/{name}",
    }


def test_nothing_is_completed_without_a_session(server: Server) -> None:
    ref = {"type": "ref/resource", "uri": "kwin://apps/{pid}/log"}
    params: dict[str, Any] = {"ref": ref, "argument": {"name": "pid", "value": ""}}
    assert server.request("completion/complete", params)["result"]["completion"]["values"] == []


@pytest.mark.parametrize(
    "uri",
    [
        "kwin://screenshots/..%2F..%2Fetc%2Fpasswd",
        "kwin://screenshots/../x.png",
        "kwin://screenshots/x.txt",
        "kwin://apps/../log",
        "kwin://apps/abc/log",
        "kwin://nope",
    ],
)
@pytest.mark.qa("QA-MCP-010")
def test_a_malformed_resource_name_is_an_invalid_parameter(server: Server, uri: str) -> None:
    assert server.request("resources/read", {"uri": uri})["error"]["code"] == INVALID_PARAMS
