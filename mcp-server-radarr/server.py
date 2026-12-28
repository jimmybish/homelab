"""Radarr MCP Server — tools for viewing downloads, listing movies, and deleting movies via the Radarr API."""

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


RADARR_BASE_URL = os.environ.get("RADARR_BASE_URL", "http://localhost:7878")
RADARR_API_KEY = _secret("RADARR_API_KEY")
if not RADARR_API_KEY:
    raise RuntimeError("RADARR_API_KEY or RADARR_API_KEY_FILE is required")
API_PREFIX = "/api/v3"

mcp = FastMCP("Radarr", host="0.0.0.0", port=8852)


def _headers() -> dict[str, str]:
    return {"X-Api-Key": RADARR_API_KEY}


async def _get(path: str, params: dict[str, Any] | None = None) -> str:
    """GET request to the Radarr API, return JSON string."""
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    async with httpx.AsyncClient(base_url=RADARR_BASE_URL, timeout=30) as client:
        resp = await client.get(f"{API_PREFIX}{path}", headers=_headers(), params=clean_params)
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


async def _post(path: str, body: dict[str, Any] | None = None) -> str:
    """POST request to the Radarr API, return an honest acceptance envelope.

    Every successful (2xx) POST is wrapped in the SAME envelope:
    {status: "accepted", statusCode: <real HTTP status>, note: <no-retry
    guidance>, upstream: <parsed body or null when the body was empty>}.
    The envelope fields are authoritative: they describe what the call
    achieved, while the upstream body is only an echo of what Radarr
    returned (async endpoints may answer 202 or 200, and a /release grab
    echoes a release object whose fields are mostly zeroed).
    The real status code is never discarded and the upstream body is
    preserved verbatim under "upstream" instead of being returned bare.
    Non-2xx responses raise instead of being wrapped.
    """
    async with httpx.AsyncClient(base_url=RADARR_BASE_URL, timeout=60) as client:
        resp = await client.post(f"{API_PREFIX}{path}", headers=_headers(), json=body or {})
        resp.raise_for_status()
        upstream = resp.json() if resp.content else None
        return json.dumps(
            {
                "status": "accepted",
                "statusCode": resp.status_code,
                "note": (
                    "Radarr accepted the request (2xx); it may be queued "
                    "asynchronously. Verify with get_queue and do NOT "
                    "retry the same grab."
                ),
                "upstream": upstream,
            },
            indent=2,
        )


async def _delete(path: str, params: dict[str, Any] | None = None) -> str:
    """DELETE request to the Radarr API, return status."""
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    async with httpx.AsyncClient(base_url=RADARR_BASE_URL, timeout=30) as client:
        resp = await client.delete(f"{API_PREFIX}{path}", headers=_headers(), params=clean_params)
        resp.raise_for_status()
        return json.dumps({"status": "ok", "statusCode": resp.status_code})


@mcp.tool()
async def get_queue(
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    include_movie: Optional[bool] = True,
) -> str:
    """Active download queue. Returns paginated list of movies currently downloading or waiting. Each item includes movie title, quality, size, progress (sizeleft), status, download client, and any error messages."""
    return await _get(
        "/queue",
        {
            "page": page,
            "pageSize": page_size,
            "includeMovie": include_movie,
        },
    )


@mcp.tool()
async def get_movie(title: Optional[str] = None) -> str:
    """List all movies in Radarr, or search by title. Each movie includes id, title, year, status, path, size on disk, quality profile, hasFile flag, movieFile details, and monitored status. Use the movie 'id' when calling delete_movie, and movieFile.id when calling delete_movie_file."""
    if title:
        return await _get("/movie/lookup", {"term": title})
    return await _get("/movie")


@mcp.tool()
async def delete_movie_file(movie_file_id: int) -> str:
    """Delete one movie file from disk while keeping the movie in Radarr. Use get_movie first to find movieFile.id."""
    return await _delete(f"/moviefile/{movie_file_id}")


@mcp.tool()
async def delete_movie(movie_id: int) -> str:
    """Delete a movie from Radarr. This WILL delete the movie file from disk. The movie will NOT be added to the import exclusion list, so it can be re-added later if needed. Use get_movie first to find the movie_id."""
    return await _delete(
        f"/movie/{movie_id}",
        {"deleteFiles": True, "addImportExclusion": False},
    )


@mcp.tool()
async def search_releases(movie_id: int) -> str:
    """Interactive search — query all indexers for available releases for a specific movie. Returns a list of releases with title, quality, size, seeders, indexer, and other details. Use get_movie first to find the movie_id. Use grab_release to download a specific result."""
    return await _get("/release", {"movieId": movie_id})


@mcp.tool()
async def grab_release(guid: str, indexer_id: int) -> str:
    """Grab a specific release and push it to the download client. Use search_releases first to find the guid and indexerId of the release you want to download. The response is an async ACCEPTANCE envelope and its fields are authoritative: status=accepted plus the real 2xx statusCode means the grab was queued, NOT that it completed; verify with get_queue. The upstream body may be a zeroed release echo (size 0, protocol unknown) and must not be read as the result. Never retry this call to 'confirm' success, that double-queues the release."""
    return await _post("/release", {"guid": guid, "indexerId": indexer_id})


@mcp.tool()
async def trigger_movie_search(movie_ids: list[int]) -> str:
    """Trigger an automatic search for one or more movies. Radarr will search all indexers and grab the best matching release per its quality profile. Use get_movie first to find the movie IDs. Response is an async acceptance envelope whose fields are authoritative (status=accepted and the real 2xx statusCode; command JSON echoed under upstream); verify results with get_queue, do not re-issue the search."""
    return await _post("/command", {"name": "MoviesSearch", "movieIds": movie_ids})


@mcp.tool()
async def list_quality_profiles() -> str:
    """List all quality profiles configured in Radarr. Returns id and name for each profile. Use the 'id' field as quality_profile_id when calling add_movie."""
    return await _get("/qualityprofile")


@mcp.tool()
async def list_root_folders() -> str:
    """List all root folders configured in Radarr (e.g. /movies). Returns id, path, and freeSpace. Use the 'path' field as root_folder_path when calling add_movie."""
    return await _get("/rootfolder")


@mcp.tool()
async def add_movie(
    tmdb_id: int,
    quality_profile_id: Optional[int] = None,
    root_folder_path: Optional[str] = None,
    monitored: Optional[bool] = True,
    minimum_availability: Optional[str] = "released",
    search_for_movie: Optional[bool] = True,
) -> str:
    """Add a new movie to Radarr by TMDB id. The lookup payload is fetched automatically (title, year, images, etc.). If quality_profile_id or root_folder_path are omitted, the first configured one is used. minimum_availability controls when Radarr considers the movie available to grab: 'announced', 'inCinemas', 'released', or 'tba'. Set search_for_movie=true to kick off a search immediately after adding. Use get_movie (with a title) first to find the tmdbId, or list_quality_profiles / list_root_folders to pick specific values."""
    lookup_raw = await _get("/movie/lookup/tmdb", {"tmdbId": tmdb_id})
    lookup = json.loads(lookup_raw)
    if not lookup:
        return json.dumps({"error": f"No movie found for tmdbId {tmdb_id}"}, indent=2)
    movie = lookup[0] if isinstance(lookup, list) else lookup

    if quality_profile_id is None:
        profiles = json.loads(await _get("/qualityprofile"))
        if not profiles:
            return json.dumps({"error": "No quality profiles configured in Radarr"}, indent=2)
        quality_profile_id = profiles[0]["id"]

    if root_folder_path is None:
        folders = json.loads(await _get("/rootfolder"))
        if not folders:
            return json.dumps({"error": "No root folders configured in Radarr"}, indent=2)
        root_folder_path = folders[0]["path"]

    movie["qualityProfileId"] = quality_profile_id
    movie["rootFolderPath"] = root_folder_path
    movie["monitored"] = monitored
    movie["minimumAvailability"] = minimum_availability
    movie["addOptions"] = {
        "monitor": "movieOnly",
        "searchForMovie": search_for_movie,
    }

    return await _post("/movie", movie)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
