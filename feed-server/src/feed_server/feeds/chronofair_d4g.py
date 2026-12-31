import asyncio
import json
import logging
import time
import uuid

from atproto_client.models import AppBskyFeedGetFeedSkeleton
from atproto_client.models.app.bsky.feed.defs import (
    SkeletonFeedPost,
    SkeletonReasonRepost,
)
from solidago import Entities, PastRecommendations, Poll, Ratings, Socials, Users
from solidago.recommenders import ChronoFair

from ..db import db
from ..follows import FollowedAccount, get_followed_accounts
from ..indexer.record import AtprotoCompactRecord, AtprotoSeenRecord
from .base import AtprotoFeed

logger = logging.getLogger(__name__)

FEED_CONTEXT_MAX_LENGTH = 2000
FEED_CONTEXT_FOLLOW_POST = "follow_post"
FEED_CONTEXT_FOLLOW_REPOST = "follow_repost"


def _author_did_from_at_uri(at_uri: str) -> str:
    return at_uri.removeprefix("at://").split("/", 1)[0]


def _feed_context_reason(kind: str, did: str, handle: str | None) -> dict[str, str]:
    reason: dict[str, str] = {"t": kind, "did": did}
    if handle:
        reason["handle"] = handle
    return reason


def _encode_feed_context(reasons: list[dict[str, str]]) -> str | None:
    if not reasons:
        return None

    counts: dict[str, int] = {}
    for reason in reasons:
        counts[reason["t"]] = counts.get(reason["t"], 0) + 1

    # Keep full counts; drop whole trailing items until the payload fits.
    items = list(reasons)
    while True:
        payload = {"counts": counts, "items": items}
        encoded = json.dumps(payload, separators=(",", ":"))
        if len(encoded) <= FEED_CONTEXT_MAX_LENGTH:
            return encoded
        if not items:
            # counts-only should always fit; keep the loop safe anyway.
            return None
        items.pop()


class ChronofairD4gFeed(AtprotoFeed):
    def __init__(self, feed_key: str):
        self.feed_key = feed_key
        self.recommender = ChronoFair()

    def get_poll(
        self,
        records: list[AtprotoCompactRecord],
        requester_did: str,
        followed_dids: list[str],
        seen_records: list[AtprotoSeenRecord],
    ) -> Poll:
        # TODO populate past_recommendations (posts with interactionSeen)

        posts = [record for record in records if not record.is_repost]
        reposts = [
            record
            for record in records
            if record.is_repost
            and record.repost_subject_cid is not None
            and record.repost_subject_uri is not None
        ]

        candidate_entities: dict[str, dict] = {}
        uri_to_cid: dict[str, str] = {}

        for record in posts:
            candidate_entities[record.cid] = dict(author=record.did, timestamp=record.time_us / 1e6)
            uri_to_cid[record.at_uri] = record.cid

        # Reposted posts are candidates too, so they surface even when their author is not followed.
        # The reposted post's own timestamp is not indexed so we use the earliest repost time.
        reposts.sort(key=lambda r: r.time_us)
        for record in reposts:
            subject_cid = record.repost_subject_cid
            subject_uri = record.repost_subject_uri
            assert subject_cid is not None
            assert subject_uri is not None
            if subject_cid not in candidate_entities:
                repost_time = record.time_us / 1e6
                candidate_entities[subject_cid] = dict(
                    author=_author_did_from_at_uri(subject_uri),
                    timestamp=repost_time,
                )
                uri_to_cid[subject_uri] = subject_cid

        past_recommendations = PastRecommendations(
            [
                [requester_did, cid, seen_record.timestamp]
                for seen_record in seen_records
                if (cid := uri_to_cid.get(seen_record.at_uri))
            ],
            columns=["username", "entity_name", "timestamp"],
        )

        entities = Entities(
            [
                dict(name=cid, authors=(entity["author"],), timestamp=entity["timestamp"])
                for cid, entity in candidate_entities.items()
            ]
        )

        ratings = Ratings(
            [
                dict(
                    username=record.did,
                    entity_name=record.repost_subject_cid,
                    criterion="repost",
                    timestamp=record.time_us / 1e6,
                )
                for record in reposts
            ]
        )

        follow_timestamp = int(time.time())
        socials = Socials(
            [
                [requester_did, followed_did, "follow", 1.0, follow_timestamp]
                for followed_did in followed_dids
            ],
            columns=["by", "to", "kind", "weight", "timestamp"],
        )

        usernames = (
            {requester_did}
            | set(followed_dids)
            | {record.did for record in reposts}
            | {entity["author"] for entity in candidate_entities.values()}
        )
        users = Users(list(usernames))

        return Poll(
            users=users,
            entities=entities,
            socials=socials,
            ratings=ratings,
            past_recommendations=past_recommendations,
        )

    async def get_feed(
        self, limit: int, cursor: str | None, requester_did: str | None
    ) -> AppBskyFeedGetFeedSkeleton.Response:
        if requester_did is None:
            return self._skeleton([], None)

        if cursor is None:
            # TODO try to return feed from cache (ttl ~1 minute), to avoid recomputing a new feed unnecessarily
            pass

        follows, seen_records = await asyncio.gather(
            get_followed_accounts(requester_did),
            db.get_records_seen_by_user(self.feed_key, did=requester_did),
        )
        followed_dids = [follow.did for follow in follows]
        records = await db.get_records_by_posters(followed_dids)
        if not records:
            return self._skeleton([], None)

        poll = self.get_poll(
            records=records,
            requester_did=requester_did,
            followed_dids=followed_dids,
            seen_records=seen_records,
        )
        feed_entities = self.recommender(
            poll=poll,
            limit=limit,
            receiver_name=requester_did,
        )

        skeleton_post_by_cid = self._skeleton_post_by_cid(records, follows)
        page = [
            skeleton_post_by_cid[cid]
            for cid in feed_entities.names()
            if cid in skeleton_post_by_cid
        ]

        # TODO Do we want to keep track of specific cursors?
        # Or should we just check the presence of a cursor to decide whether "past_recommendations"
        # should be populated based on the "interactionSeen" events?
        if len(page) < limit:
            next_cursor = None
        else:
            next_cursor = uuid.uuid4().hex

        return self._skeleton(page, next_cursor)

    @staticmethod
    def _skeleton_post_by_cid(
        records: list[AtprotoCompactRecord],
        follows: list[FollowedAccount],
    ) -> dict[str, SkeletonFeedPost]:
        """Map each candidate entity cid to its skeleton post.

        Posts from followed accounts map to themselves; posts known only through
        a repost map to the original post with a repost reason.
        """
        handle_by_did = {follow.did: follow.handle for follow in follows}
        reasons_by_cid: dict[str, list[dict[str, str]]] = {}
        post_uri_by_cid: dict[str, str] = {}
        repost_reason_by_cid: dict[str, SkeletonReasonRepost] = {}

        for record in records:
            if record.is_repost:
                continue
            reasons_by_cid.setdefault(record.cid, []).append(
                _feed_context_reason(
                    FEED_CONTEXT_FOLLOW_POST,
                    record.did,
                    handle_by_did.get(record.did),
                )
            )
            post_uri_by_cid[record.cid] = record.at_uri

        for record in records:
            if not (record.is_repost and record.repost_subject_cid and record.repost_subject_uri):
                continue
            subject_cid = record.repost_subject_cid
            reasons_by_cid.setdefault(subject_cid, []).append(
                _feed_context_reason(
                    FEED_CONTEXT_FOLLOW_REPOST,
                    record.did,
                    handle_by_did.get(record.did),
                )
            )
            # Keep the earliest followed repost as the skeleton reason when the
            # subject is not already held as a direct post.
            if subject_cid not in post_uri_by_cid and subject_cid not in repost_reason_by_cid:
                post_uri_by_cid[subject_cid] = record.repost_subject_uri
                repost_reason_by_cid[subject_cid] = SkeletonReasonRepost(repost=record.at_uri)

        posts_by_cid: dict[str, SkeletonFeedPost] = {}
        for cid, post_uri in post_uri_by_cid.items():
            # Dedupe by (type, did) while preserving first-seen order.
            unique_reasons: list[dict[str, str]] = []
            seen_reason_keys: set[tuple[str, str]] = set()
            for reason in reasons_by_cid.get(cid, []):
                key = (reason["t"], reason["did"])
                if key in seen_reason_keys:
                    continue
                seen_reason_keys.add(key)
                unique_reasons.append(reason)

            skeleton_kwargs: dict[str, object] = {
                "post": post_uri,
                "feed_context": _encode_feed_context(unique_reasons),
            }
            if cid in repost_reason_by_cid:
                skeleton_kwargs["reason"] = repost_reason_by_cid[cid]
            posts_by_cid[cid] = SkeletonFeedPost(**skeleton_kwargs)
        return posts_by_cid

    @staticmethod
    def _skeleton(
        feed: list[SkeletonFeedPost], cursor: str | None
    ) -> AppBskyFeedGetFeedSkeleton.Response:
        return AppBskyFeedGetFeedSkeleton.Response(feed=feed, cursor=cursor)
