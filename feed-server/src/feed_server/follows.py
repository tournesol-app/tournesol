import json
from dataclasses import asdict, dataclass

import httpx

from .db import db

PUBLIC_APPVIEW_BASE_URL = "https://public.api.bsky.app"
GET_FOLLOWS_PAGE_LIMIT = 100
FOLLOWS_CACHE_TTL_SECONDS = 300

http_client = httpx.AsyncClient(base_url=PUBLIC_APPVIEW_BASE_URL)


@dataclass(frozen=True, slots=True)
class FollowedAccount:
    did: str
    handle: str | None = None


async def _fetch_followed_accounts(actor: str) -> list[FollowedAccount]:
    """Page through AppView getFollows (uncached)."""
    follows: list[FollowedAccount] = []
    cursor: str | None = None
    while True:
        params = {"actor": actor, "limit": GET_FOLLOWS_PAGE_LIMIT}
        if cursor:
            params["cursor"] = cursor
        response = await http_client.get(
            "/xrpc/app.bsky.graph.getFollows", params=params, timeout=10.0
        )
        response.raise_for_status()
        data = response.json()
        follows.extend(
            FollowedAccount(did=follow["did"], handle=follow.get("handle"))
            for follow in data["follows"]
        )
        cursor = data.get("cursor")
        if not cursor:
            break
    return follows


async def get_follows(actor: str) -> list[str]:
    """Return the DIDs of every account ``actor`` follows.

    ``actor`` may be a DID or a handle. Follows are read from the public Bluesky
    AppView, which exposes them paginated; this walks every page.
    Results are cached in Redis for FOLLOWS_CACHE_TTL_SECONDS seconds.
    """
    cache_key = f"cache:follows:{actor}"
    cached = await db.redis_client.get(cache_key)
    if cached is not None:
        return json.loads(cached)

    followed_dids = [follow.did for follow in await _fetch_followed_accounts(actor)]
    await db.redis_client.set(cache_key, json.dumps(followed_dids), ex=FOLLOWS_CACHE_TTL_SECONDS)
    return followed_dids


async def get_followed_accounts(actor: str) -> list[FollowedAccount]:
    """Return every account ``actor`` follows (DID + handle when available).

    Used by feeds that need handles (e.g. chronofair-d4g feedContext). Separate
    cache from ``get_follows`` so DID-only callers keep a smaller payload.
    """
    cache_key = f"cache:follows:profiles:{actor}"
    cached = await db.redis_client.get(cache_key)
    if cached is not None:
        return [FollowedAccount(**item) for item in json.loads(cached)]

    follows = await _fetch_followed_accounts(actor)
    await db.redis_client.set(
        cache_key,
        json.dumps([asdict(follow) for follow in follows]),
        ex=FOLLOWS_CACHE_TTL_SECONDS,
    )
    return follows
