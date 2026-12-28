"""Sonarr MCP Server — tools for managing TV series, downloads, releases, and blocklisting via the Sonarr API."""

import json
import os
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP


def _secret(name: str) -> str:
    """Return a secret from the file named by <name>_FILE, or from <name> itself if that is unset."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    return os.environ.get(name, "").strip()


SONARR_BASE_URL = os.environ.get("SONARR_BASE_URL", "http://localhost:8989")
SONARR_API_KEY = _secret("SONARR_API_KEY")
if not SONARR_API_KEY:
    raise RuntimeError("SONARR_API_KEY or SONARR_API_KEY_FILE is required")
API_PREFIX = "/api/v3"

mcp = FastMCP("Sonarr", host="0.0.0.0", port=8851)


def _headers() -> dict[str, str]:
    return {"X-Api-Key": SONARR_API_KEY}


async def _get(path: str, params: dict[str, Any] | None = None) -> str:
    """GET request to the Sonarr API, return JSON string."""
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    async with httpx.AsyncClient(base_url=SONARR_BASE_URL, timeout=30) as client:
        resp = await client.get(f"{API_PREFIX}{path}", headers=_headers(), params=clean_params)
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


async def _post(path: str, body: dict[str, Any] | None = None) -> str:
    """POST request to the Sonarr API, return an honest acceptance envelope.

    Every successful (2xx) POST is wrapped in the SAME envelope:
    {status: "accepted", statusCode: <real HTTP status>, note: <no-retry
    guidance>, upstream: <parsed body or null when the body was empty>}.
    The envelope fields are authoritative: they describe what the call
    achieved, while the upstream body is only an echo of what Sonarr
    returned (async endpoints may answer 202 or 200, and a /release grab
    echoes a release object whose fields are mostly zeroed).
    The real status code is never discarded and the upstream body is
    preserved verbatim under "upstream" instead of being returned bare.
    Non-2xx responses raise instead of being wrapped.
    """
    async with httpx.AsyncClient(base_url=SONARR_BASE_URL, timeout=60) as client:
        resp = await client.post(f"{API_PREFIX}{path}", headers=_headers(), json=body or {})
        resp.raise_for_status()
        upstream = resp.json() if resp.content else None
        return json.dumps(
            {
                "status": "accepted",
                "statusCode": resp.status_code,
                "note": (
                    "Sonarr accepted the request (2xx); it may be queued "
                    "asynchronously. Verify with get_queue and do NOT "
                    "retry the same grab."
                ),
                "upstream": upstream,
            },
            indent=2,
        )


async def _delete(path: str, params: dict[str, Any] | None = None) -> str:
    """DELETE request to the Sonarr API, return status."""
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    async with httpx.AsyncClient(base_url=SONARR_BASE_URL, timeout=30) as client:
        resp = await client.delete(f"{API_PREFIX}{path}", headers=_headers(), params=clean_params)
        resp.raise_for_status()
        return json.dumps({"status": "ok", "statusCode": resp.status_code})


@mcp.tool()
async def get_queue(
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    include_series: Optional[bool] = True,
    include_episode: Optional[bool] = True,
) -> str:
    """Active download queue. Returns paginated list of items currently downloading or waiting. Each item includes series name, episode info, quality, size, progress (sizeleft), status, download client, and any error messages. Use include_series=true and include_episode=true for full context."""
    return await _get(
        "/queue",
        {
            "page": page,
            "pageSize": page_size,
            "includeSeries": include_series,
            "includeEpisode": include_episode,
        },
    )


@mcp.tool()
async def get_series(title: Optional[str] = None) -> str:
    """List all TV series in Sonarr, or search by title. Each series includes id, title, year, status (continuing/ended), path, seasons, episode/file counts, size on disk, and quality profile. Use the 'id' field when calling delete_series."""
    if title:
        return await _get("/series/lookup", {"term": title})
    return await _get("/series")


@mcp.tool()
async def delete_series(series_id: int) -> str:
    """Delete a TV series from Sonarr. This WILL delete all episode files from disk. The series will NOT be added to the import exclusion list, so it can be re-added later if needed. Use get_series first to find the series_id."""
    return await _delete(
        f"/series/{series_id}",
        {"deleteFiles": True, "addImportListExclusion": False},
    )


@mcp.tool()
async def get_episodes(
    series_id: int,
    season_number: Optional[int] = None,
    include_series: Optional[bool] = False,
    include_episode_file: Optional[bool] = True,
) -> str:
    """List episodes for a TV series. Returns episode id, title, season/episode number, air date, monitored status, episodeFileId when a file exists, and (when include_episode_file=true, the default) the full episodeFile object including the exact on-disk path, size, quality, and edition. ALWAYS use this (or get_episode_file) to fetch the exact file path BEFORE calling delete_episode_file, and echo that path in the confirmation."""
    return await _get(
        "/episode",
        {
            "seriesId": series_id,
            "seasonNumber": season_number,
            "includeSeries": include_series,
            "includeEpisodeFile": include_episode_file,
        },
    )


@mcp.tool()
async def get_episode_file(episode_file_id: int) -> str:
    """Read one episode file's details from Sonarr WITHOUT deleting anything: relative_path, size, quality, dateAdded. Use this right before delete_episode_file to confirm exactly which file on disk will be removed, and echo the path back to the user first. Use get_episodes first to find the episodeFileId."""
    return await _get(f"/episodefile/{episode_file_id}")


@mcp.tool()
async def delete_episode_file(episode_file_id: int) -> str:
    """Delete one episode file from disk while keeping the series and episode in Sonarr. DESTRUCTIVE and irreversible: before calling, fetch the file with get_episode_file (or get_episodes with include_episode_file=true) and echo its exact path in the user confirmation."""
    return await _delete(f"/episodefile/{episode_file_id}")


@mcp.tool()
async def blocklist_queue_item(
    queue_item_id: int,
    remove_from_client: Optional[bool] = True,
    skip_redownload: Optional[bool] = False,
) -> str:
    """Remove a download from the queue and add it to the blocklist so Sonarr won't grab it again. The release is removed from the download client by default. Use get_queue first to find the queue_item_id."""
    return await _delete(
        f"/queue/{queue_item_id}",
        {
            "removeFromClient": remove_from_client,
            "blocklist": True,
            "skipRedownload": skip_redownload,
        },
    )


@mcp.tool()
async def search_releases(
    series_id: int,
    episode_id: int,
) -> str:
    """Interactive search — query all indexers for available releases for a specific episode. Returns a list of releases with title, quality, size, seeders, indexer, and other details. Use get_series + get_episodes first to find the IDs. Use grab_release to download a specific result."""
    return await _get(
        "/release",
        {"seriesId": series_id, "episodeId": episode_id},
    )


@mcp.tool()
async def grab_release(guid: str, indexer_id: int) -> str:
    """Grab a specific release and push it to the download client. Use search_releases first to find the guid and indexerId of the release you want to download. The response is an async ACCEPTANCE envelope and its fields are authoritative: status=accepted plus the real 2xx statusCode means the grab was queued, NOT that it completed; verify with get_queue. The upstream body may be a zeroed release echo (size 0, protocol unknown) and must not be read as the result. Never retry this call to 'confirm' success, that double-queues the release."""
    return await _post("/release", {"guid": guid, "indexerId": indexer_id})


@mcp.tool()
async def trigger_episode_search(episode_ids: list[int]) -> str:
    """Trigger an automatic search for one or more episodes. Sonarr will search all indexers and grab the best matching release per its quality profile. Use get_episodes first to find the episode IDs. Response is an async acceptance envelope whose fields are authoritative (status=accepted and the real 2xx statusCode; command JSON echoed under upstream); verify results with get_queue, do not re-issue the search."""
    return await _post("/command", {"name": "EpisodeSearch", "episodeIds": episode_ids})


@mcp.tool()
async def trigger_series_search(series_id: int) -> str:
    """Trigger an automatic search for all monitored episodes in a series. Sonarr will search all indexers and grab the best matching releases per its quality profile. Use get_series first to find the series_id. Response is an async acceptance envelope whose fields are authoritative (status=accepted and the real 2xx statusCode; command JSON echoed under upstream); verify results with get_queue, do not re-issue the search."""
    return await _post("/command", {"name": "SeriesSearch", "seriesId": series_id})


@mcp.tool()
async def list_quality_profiles() -> str:
    """List all quality profiles configured in Sonarr. Returns id and name for each profile. Use the 'id' field as quality_profile_id when calling add_series."""
    return await _get("/qualityprofile")


@mcp.tool()
async def list_root_folders() -> str:
    """List all root folders configured in Sonarr (e.g. /tv). Returns id, path, and freeSpace. Use the 'path' field as root_folder_path when calling add_series."""
    return await _get("/rootfolder")


@mcp.tool()
async def add_series(
    tvdb_id: int,
    quality_profile_id: Optional[int] = None,
    root_folder_path: Optional[str] = None,
    monitor: Optional[str] = "all",
    season_folder: Optional[bool] = True,
    search_for_missing_episodes: Optional[bool] = True,
    search_for_cutoff_unmet_episodes: Optional[bool] = False,
) -> str:
    """Add a new TV series to Sonarr by TVDB id. The lookup payload is fetched automatically (title, year, images, seasons). If quality_profile_id or root_folder_path are omitted, the first configured one is used. monitor controls which episodes are monitored: 'all', 'future', 'missing', 'existing', 'pilot', 'firstSeason', 'lastSeason', 'none'. Set search_for_missing_episodes=true to kick off a search immediately after adding. Use get_series (with a title) first to find the tvdbId, or list_quality_profiles / list_root_folders to pick specific values."""
    lookup_raw = await _get("/series/lookup", {"term": f"tvdb:{tvdb_id}"})
    lookup = json.loads(lookup_raw)
    if not lookup:
        return json.dumps({"error": f"No series found for tvdbId {tvdb_id}"}, indent=2)
    series = lookup[0]

    if quality_profile_id is None:
        profiles = json.loads(await _get("/qualityprofile"))
        if not profiles:
            return json.dumps({"error": "No quality profiles configured in Sonarr"}, indent=2)
        quality_profile_id = profiles[0]["id"]

    if root_folder_path is None:
        folders = json.loads(await _get("/rootfolder"))
        if not folders:
            return json.dumps({"error": "No root folders configured in Sonarr"}, indent=2)
        root_folder_path = folders[0]["path"]

    series["qualityProfileId"] = quality_profile_id
    series["rootFolderPath"] = root_folder_path
    series["monitored"] = True
    series["seasonFolder"] = season_folder
    series["addOptions"] = {
        "monitor": monitor,
        "searchForMissingEpisodes": search_for_missing_episodes,
        "searchForCutoffUnmetEpisodes": search_for_cutoff_unmet_episodes,
    }

    return await _post("/series", series)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
