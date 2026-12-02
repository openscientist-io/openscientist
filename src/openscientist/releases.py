"""The published OpenScientist releases, and the one an update offers."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import httpx
from packaging.version import InvalidVersion, Version

GITHUB_RELEASES_URL = "https://api.github.com/repos/openscientist-io/openscientist/releases"
RELEASE_CHECK_TIMEOUT_SECONDS = 10.0


class ReleaseCheckError(RuntimeError):
    """GitHub's release list could not be read."""


@dataclass(frozen=True)
class Release:
    """A published release: its tag, version, beta flag and page."""

    tag: str
    version: Version
    prerelease: bool
    url: str


def parse_releases(payload: object) -> list[Release]:
    """The published releases in GitHub's release list, drafts and tags that
    are no version left out. A release is a beta when GitHub flags it as a
    prerelease or its version is one."""
    if not isinstance(payload, list):
        raise ReleaseCheckError("GitHub answered with something other than a release list")
    releases = []
    for entry in payload:
        if not isinstance(entry, dict) or entry.get("draft"):
            continue
        tag = entry.get("tag_name")
        if not isinstance(tag, str):
            continue
        try:
            version = Version(tag.removeprefix("v"))
        except InvalidVersion:
            continue
        releases.append(
            Release(
                tag=tag,
                version=version,
                prerelease=bool(entry.get("prerelease")) or version.is_prerelease,
                url=str(entry.get("html_url") or ""),
            )
        )
    return releases


def newest_release(
    releases: Iterable[Release], current: Version, *, include_prereleases: bool
) -> Release | None:
    """The highest release above ``current``, betas only when included."""
    newer = [
        release
        for release in releases
        if release.version > current and (include_prereleases or not release.prerelease)
    ]
    return max(newer, key=lambda release: release.version, default=None)


def _payload(response: httpx.Response) -> object:
    if response.status_code != httpx.codes.OK:
        raise ReleaseCheckError(f"GitHub answered the release check with {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise ReleaseCheckError("GitHub's release list is not JSON") from exc


_PARAMS = {"per_page": "100"}
_HEADERS = {"Accept": "application/vnd.github+json"}


async def fetch_releases(client: httpx.AsyncClient | None = None) -> list[Release]:
    """The published releases, raising ReleaseCheckError when GitHub cannot be read."""
    try:
        if client is not None:
            response = await client.get(GITHUB_RELEASES_URL, params=_PARAMS, headers=_HEADERS)
        else:
            async with httpx.AsyncClient(timeout=RELEASE_CHECK_TIMEOUT_SECONDS) as own:
                response = await own.get(GITHUB_RELEASES_URL, params=_PARAMS, headers=_HEADERS)
    except httpx.HTTPError as exc:
        raise ReleaseCheckError(f"GitHub could not be reached: {exc}") from exc
    return parse_releases(_payload(response))


def fetch_releases_sync(client: httpx.Client | None = None) -> list[Release]:
    """fetch_releases() for the host updater, which runs no event loop."""
    try:
        if client is not None:
            response = client.get(GITHUB_RELEASES_URL, params=_PARAMS, headers=_HEADERS)
        else:
            with httpx.Client(timeout=RELEASE_CHECK_TIMEOUT_SECONDS) as own:
                response = own.get(GITHUB_RELEASES_URL, params=_PARAMS, headers=_HEADERS)
    except httpx.HTTPError as exc:
        raise ReleaseCheckError(f"GitHub could not be reached: {exc}") from exc
    return parse_releases(_payload(response))
