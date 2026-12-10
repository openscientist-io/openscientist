"""Picking the release an update offers from GitHub's release list."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from packaging.version import Version

from openscientist.releases import (
    GITHUB_RELEASES_URL,
    Release,
    ReleaseCheckError,
    fetch_releases,
    fetch_releases_sync,
    newest_release,
    parse_releases,
)


def _entry(tag: str, *, prerelease: bool = False, draft: bool = False) -> dict[str, object]:
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": draft,
        "html_url": f"https://github.com/openscientist-io/openscientist/releases/tag/{tag}",
    }


_PAYLOAD = [
    _entry("v0.4.0b1", prerelease=True),
    _entry("v0.5.0", draft=True),
    _entry("v0.3.1"),
    _entry("nightly"),
    _entry("v0.3.0"),
    _entry("v0.2.0"),
]


def test_drafts_and_unversioned_tags_are_dropped() -> None:
    assert [release.tag for release in parse_releases(_PAYLOAD)] == [
        "v0.4.0b1",
        "v0.3.1",
        "v0.3.0",
        "v0.2.0",
    ]


def test_newest_stable_release_above_the_running_version() -> None:
    newest = newest_release(parse_releases(_PAYLOAD), Version("0.2.0"), include_prereleases=False)
    assert newest is not None
    assert newest.tag == "v0.3.1"
    assert newest.url.endswith("/v0.3.1")


def test_betas_are_offered_only_when_asked_for() -> None:
    releases = parse_releases(_PAYLOAD)
    newest = newest_release(releases, Version("0.3.1"), include_prereleases=True)
    assert newest is not None and newest.tag == "v0.4.0b1"
    assert newest_release(releases, Version("0.3.1"), include_prereleases=False) is None


def test_a_beta_without_the_github_flag_counts_as_a_beta() -> None:
    releases = parse_releases([_entry("v0.4.0rc1")])
    assert releases[0].prerelease
    assert newest_release(releases, Version("0.3.0"), include_prereleases=False) is None


def test_no_older_or_equal_release_is_offered() -> None:
    releases = parse_releases(_PAYLOAD)
    assert newest_release(releases, Version("0.4.0"), include_prereleases=True) is None


def test_a_beta_deployment_is_offered_its_final_release() -> None:
    releases = parse_releases([_entry("v0.4.0"), _entry("v0.4.0b1", prerelease=True)])
    newest = newest_release(releases, Version("0.4.0b1"), include_prereleases=False)
    assert newest is not None and newest.tag == "v0.4.0"


async def test_fetch_reads_the_release_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(GITHUB_RELEASES_URL)
        return httpx.Response(200, json=_PAYLOAD)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        releases = await fetch_releases(client)
    assert releases[0] == Release(
        tag="v0.4.0b1",
        version=Version("0.4.0b1"),
        prerelease=True,
        url="https://github.com/openscientist-io/openscientist/releases/tag/v0.4.0b1",
    )


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"message": "API rate limit exceeded"}),
        httpx.Response(200, text="<html>"),
    ],
)
async def test_fetch_failure_is_one_error(response: httpx.Response) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(ReleaseCheckError):
            await fetch_releases(client)


async def test_unreachable_github_is_one_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ReleaseCheckError):
            await fetch_releases(client)


@pytest.mark.parametrize("payload", [None, {}, "unavailable"])
def test_non_list_payload_is_rejected(payload: object) -> None:
    with pytest.raises(ReleaseCheckError, match="other than a release list"):
        parse_releases(payload)


@pytest.mark.parametrize("tag", [None, 42, ["v0.3.0"]])
def test_invalid_tag_does_not_hide_valid_releases(tag: object) -> None:
    releases = parse_releases([{"tag_name": tag}, _entry("v0.3.0")])
    assert [release.tag for release in releases] == ["v0.3.0"]


async def test_fetch_without_client_reads_releases_and_closes_connection() -> None:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=_PAYLOAD))
    )
    with patch("openscientist.releases.httpx.AsyncClient", return_value=client):
        releases = await fetch_releases()
    assert releases == parse_releases(_PAYLOAD)
    assert client.is_closed


@pytest.mark.parametrize("provided_client", [True, False])
def test_sync_fetch_reads_releases(provided_client: bool) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=_PAYLOAD))
    )
    try:
        with patch("openscientist.releases.httpx.Client", return_value=client):
            releases = fetch_releases_sync(client if provided_client else None)
        assert releases == parse_releases(_PAYLOAD)
        if not provided_client:
            assert client.is_closed
    finally:
        client.close()


def test_sync_unreachable_github_is_one_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ReleaseCheckError, match="GitHub could not be reached"):
            fetch_releases_sync(client)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"message": "API rate limit exceeded"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"message": "unavailable"}),
    ],
)
def test_sync_fetch_failure_is_one_error(response: httpx.Response) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: response)) as client:
        with pytest.raises(ReleaseCheckError):
            fetch_releases_sync(client)
