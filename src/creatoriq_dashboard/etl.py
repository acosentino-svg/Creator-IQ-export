"""Pulls data from the CreatorIQ API, normalizes it, and lands it in the
local SQLite warehouse that the Streamlit app reads from.

CreatorIQ's real data model (verified against a live account, 2026-07) is
campaign-centric: there's no single "give me all my creators" or "give me
all posts" endpoint. Instead:

  1. /campaigns lists campaigns.
  2. /campaign/{id}/publishers gives the roster (+ per-creator campaign
     status) for one campaign.
  3. /campaign/{id}/activity gives the social posts + metrics for one
     campaign.
  4. /publisher/{network_id}/messages and /publisher/{network_id}/summary
     give per-creator email/message history and contact info, but need a
     "NetworkPublisherId" that's different from the internal "PublisherId"
     used everywhere else -- resolved from a post if the creator has one,
     otherwise via an extra /publishers?filter= lookup.

So a full sync fans out over every (configured, status-filtered) campaign,
accumulates rosters/posts, dedupes creators, then does a bounded number of
per-creator lookups for email data. See `config/settings.yaml`'s
`live_sync` section for the safety limits on that fan-out.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

import pandas as pd

from .api_client import CreatorIQClient
from .config import AppConfig
from .normalize import clean_id_columns, normalize_records
from .tiers import extract_tier_from_tags, normalize_tag_string
from .crm_reports import sync_active_member_links_from_crm
from .storage import (
    append_link_click_snapshot,
    derive_link_click_deltas,
    get_engine,
    read_table,
    record_sync,
    upsert_rows,
    write_table,
)
from .boosting_creatoriq import merge_api_with_supplements, posts_to_boosting_content

logger = logging.getLogger(__name__)


def _live_sync_limit(config: AppConfig, key: str, default=None):
    """Read live_sync.<key>, optionally overridden by live_sync.<CREATORIQ_SYNC_PROFILE>.<key>."""
    profile = os.environ.get("CREATORIQ_SYNC_PROFILE", "").strip()
    if profile:
        overrides = config.settings.get("live_sync", profile, default={}) or {}
        if isinstance(overrides, dict) and key in overrides:
            return overrides[key]
    return config.settings.get("live_sync", key, default=default)


def _prioritize_campaigns(campaigns_df: pd.DataFrame, config: AppConfig) -> pd.DataFrame:
    """When syncing a capped number of campaigns, pull affiliate (etc.) first."""
    if campaigns_df.empty or "campaign_name" not in campaigns_df.columns:
        return campaigns_df
    terms = config.settings.get("live_sync", "priority_campaign_name_contains", default=[]) or []
    if not terms:
        return campaigns_df

    def priority_score(name: str) -> int:
        text = str(name).lower()
        for idx, term in enumerate(terms):
            if str(term).lower() in text:
                return len(terms) - idx
        return 0

    df = campaigns_df.copy()
    df["_sync_priority"] = df["campaign_name"].map(priority_score)
    return df.sort_values(["_sync_priority", "campaign_name"], ascending=[False, True]).drop(
        columns=["_sync_priority"]
    )


def _fetch_campaigns(config: AppConfig, client: CreatorIQClient) -> pd.DataFrame:
    mapping = config.field_mappings.get("campaigns", {})
    raw = client.fetch_all("campaigns")
    df = pd.DataFrame(normalize_records(raw, mapping))
    df = clean_id_columns(df, ["campaign_id"])
    status_filter = config.settings.get("live_sync", "campaign_status_filter", default=[]) or []
    if status_filter and not df.empty and "status" in df.columns:
        df = df[df["status"].isin(status_filter)]
    return _prioritize_campaigns(df.reset_index(drop=True), config)


def _fetch_roster_and_posts(
    config: AppConfig, client: CreatorIQClient, campaign_ids: list
) -> tuple[pd.DataFrame, pd.DataFrame]:
    creator_mapping = config.field_mappings.get("creators", {})
    post_mapping = config.field_mappings.get("posts", {})

    roster_rows: list[dict] = []
    post_rows: list[dict] = []

    for campaign_id in campaign_ids:
        try:
            raw_roster = client.fetch_unpaginated_list("campaign_publishers", path_params={"campaign_id": campaign_id})
            roster_rows.extend(normalize_records(raw_roster, creator_mapping))
        except Exception:  # noqa: BLE001 - one bad campaign shouldn't abort the whole sync
            logger.exception("Failed to fetch roster for campaign %s", campaign_id)

        try:
            raw_posts = client.fetch_nested_all("campaign_activity", path_params={"campaign_id": campaign_id})
            post_rows.extend(normalize_records(raw_posts, post_mapping))
        except Exception:  # noqa: BLE001
            logger.exception("Failed to fetch activity for campaign %s", campaign_id)

    roster_df = clean_id_columns(pd.DataFrame(roster_rows), ["creator_id"])
    posts_df = clean_id_columns(
        pd.DataFrame(post_rows), ["post_id", "creator_id", "campaign_id", "network_publisher_id"]
    )

    if not roster_df.empty:
        # A creator can be on multiple campaigns; keep the most-recently-added row per creator.
        roster_df = roster_df.sort_values("joined_date").drop_duplicates(subset=["creator_id"], keep="last")
    if not posts_df.empty:
        posts_df = posts_df.drop_duplicates(subset=["post_id"], keep="last")

    return roster_df.reset_index(drop=True), posts_df.reset_index(drop=True)


def _resolve_network_publisher_ids(
    config: AppConfig, client: CreatorIQClient, creator_ids: pd.Series, posts_df: pd.DataFrame
) -> dict[str, str]:
    """Map internal creator_id -> NetworkPublisherId, preferring the free
    lookup from a post's own NetworkPublisherId field before falling back to
    a paid (extra API call) /publishers?filter= resolution.
    """
    known: dict[str, str] = {}
    if not posts_df.empty and "network_publisher_id" in posts_df.columns:
        pairs = posts_df.dropna(subset=["network_publisher_id"])[["creator_id", "network_publisher_id"]]
        known = dict(zip(pairs["creator_id"].astype(str), pairs["network_publisher_id"].astype(str)))

    if not config.settings.get("live_sync", "resolve_missing_network_ids", default=True):
        return known

    max_lookups = _live_sync_limit(config, "max_email_lookups", default=None)
    missing = [cid for cid in creator_ids.astype(str).unique() if cid not in known]
    if max_lookups is not None:
        missing = missing[: max(0, int(max_lookups) - len(known))]

    for creator_id in missing:
        try:
            resolved = client.resolve_network_publisher_id(creator_id)
        except Exception:  # noqa: BLE001
            resolved = None
        if resolved:
            known[creator_id] = resolved
    return known


def _fetch_enrolled_creators(
    config: AppConfig,
    client: CreatorIQClient,
    start_page: int = 1,
    max_pages: int | None = None,
) -> tuple[pd.DataFrame, bool]:
    """All program enrollees: CreatorIQ publishers with Status=Active (~43k+).

    Returns (dataframe, completed) where completed is True when the API list
    ended within this chunk (no more pages after this batch).
    """
    mapping = config.field_mappings.get("publishers", {})
    status = config.settings.get("live_sync", "enrolled_status_filter", default="Active")
    if max_pages is None:
        max_pages = _live_sync_limit(config, "max_publisher_pages", default=None)
    page_size = client._resource_cfg("publishers").get(
        "page_size",
        client.config.endpoints.get("pagination", {}).get("page_size", 100),
    )
    rows: list[dict] = []
    for record in client.iter_resource(
        "publishers",
        extra_params={"filter": f"Status={status}"},
        max_pages=max_pages,
        start_page=start_page,
    ):
        pub = record.get("Publisher", record) if isinstance(record, dict) else record
        if not isinstance(pub, dict):
            continue
        row = normalize_records([pub], mapping)[0]
        tags = normalize_tag_string(row.get("tags"))
        row["tags"] = tags
        row["tier"] = extract_tier_from_tags(tags)
        rows.append(row)
    df = clean_id_columns(pd.DataFrame(rows), ["creator_id", "network_publisher_id"])
    if not df.empty and "joined_date" in df.columns:
        df["joined_date"] = pd.to_datetime(df["joined_date"], utc=True, errors="coerce")
    df = df.reset_index(drop=True)

    if max_pages is None:
        completed = True
    elif df.empty:
        completed = True
    elif len(df) < max_pages * page_size:
        completed = True
    else:
        probe = list(
            client.iter_resource(
                "publishers",
                extra_params={"filter": f"Status={status}"},
                max_pages=1,
                start_page=start_page + max_pages,
            )
        )
        completed = len(probe) == 0
    return df, completed


def _fetch_publisher_metadata_index(config: AppConfig, client: CreatorIQClient) -> dict[str, dict[str, str | None]]:
    """Index CreatorIQ /publishers tags by both Id and PublisherId for roster joins."""
    max_pages = _live_sync_limit(config, "max_publisher_pages", default=100)
    index: dict[str, dict[str, str | None]] = {}
    for record in client.iter_resource("publishers", max_pages=max_pages):
        pub = record.get("Publisher", record) if isinstance(record, dict) else record
        if not isinstance(pub, dict):
            continue
        tags = normalize_tag_string(pub.get("Tags") or pub.get("TagNames"))
        tier = extract_tier_from_tags(tags)
        meta = {
            "tags": tags,
            "tier": tier,
            "email": pub.get("Email") or pub.get("PrimaryEmail") or "",
        }
        for key in (pub.get("Id"), pub.get("PublisherId")):
            if key is not None and str(key).strip():
                index[str(key)] = meta
    return index


def _apply_publisher_metadata(roster_df: pd.DataFrame, metadata_index: dict[str, dict[str, str | None]]) -> pd.DataFrame:
    if roster_df.empty or not metadata_index:
        return roster_df
    df = roster_df.copy()
    tags_vals = []
    tier_vals = []
    email_vals = []
    for _, row in df.iterrows():
        meta = metadata_index.get(str(row["creator_id"]), {})
        tags = meta.get("tags") or row.get("tags") or ""
        tags_vals.append(tags)
        tier_vals.append(meta.get("tier") or extract_tier_from_tags(tags) or row.get("tier"))
        email_vals.append(meta.get("email") or row.get("email") or "")
    df["tags"] = tags_vals
    df["tier"] = tier_vals
    df["email"] = email_vals
    return df


def _fetch_email_events(
    config: AppConfig, client: CreatorIQClient, network_ids_by_creator: dict[str, str]
) -> pd.DataFrame:
    mapping = config.field_mappings.get("email_events", {})
    max_lookups = _live_sync_limit(config, "max_email_lookups", default=None)
    items = list(network_ids_by_creator.items())
    if max_lookups is not None:
        items = items[: int(max_lookups)]

    rows: list[dict] = []
    for creator_id, network_id in items:
        try:
            raw_messages = client.fetch_all("publisher_messages", path_params={"network_publisher_id": network_id})
        except Exception:  # noqa: BLE001
            logger.exception("Failed to fetch messages for creator %s (%s)", creator_id, network_id)
            continue
        for record in normalize_records(raw_messages, mapping):
            record["creator_id"] = creator_id
            # See config/field_mappings.yaml's caveat: `IsRead` is an
            # in-platform Message Center flag, not verified email-open
            # tracking. Treat it as a weak/optional "opened" signal only.
            record["opened_at"] = record.get("sent_at") if record.get("is_read") else None
            rows.append(record)

    return pd.DataFrame(rows)


def _fetch_link_creations(
    config: AppConfig,
    client: CreatorIQClient,
    roster_df: pd.DataFrame,
    posts_df: pd.DataFrame,
) -> pd.DataFrame:
    """Trackable link *creation* events (Link Generator), when the account exposes them.

    CreatorIQ's campaign-activity API does not include these — only cumulative
  click counters on posts. Many Wayfair-style programs track link generation in
    CreatorIQ Convert / a separate Link-Tracking API. When no endpoint is
    configured or calls fail, this returns an empty shaped frame so activation
    metrics don't treat click deltas as link creation.
    """
    empty = pd.DataFrame(columns=["link_id", "creator_id", "label", "destination_url", "created_at", "campaign_id"])
    resources = config.endpoints.get("resources", {})
    if "publisher_trackable_links" not in resources:
        logger.info(
            "No publisher_trackable_links endpoint configured — link-creation metrics "
            "will be unavailable until that API is wired (see config/endpoints.yaml)."
        )
        return empty

    mapping = config.field_mappings.get("link_creations", {})
    max_lookups = config.settings.get("live_sync", "max_link_lookups", default=0)
    if max_lookups is not None and int(max_lookups) <= 0:
        return empty

    if roster_df.empty or "network_publisher_id" not in roster_df.columns:
        return empty

    # Prioritize creators we already know posted — they're the ones we segment on.
    poster_ids: set[str] = set()
    if not posts_df.empty and "creator_id" in posts_df.columns:
        poster_ids = set(posts_df["creator_id"].astype(str).unique())

    roster = roster_df.dropna(subset=["network_publisher_id"]).drop_duplicates(subset=["creator_id"])
    if poster_ids:
        roster = pd.concat(
            [
                roster[roster["creator_id"].astype(str).isin(poster_ids)],
                roster[~roster["creator_id"].astype(str).isin(poster_ids)],
            ],
            ignore_index=True,
        )

    rows: list[dict] = []
    creators_fetched = 0
    for _, creator in roster.iterrows():
        if max_lookups is not None and creators_fetched >= int(max_lookups):
            break
        network_id = str(creator["network_publisher_id"])
        creator_id = str(creator["creator_id"])
        try:
            raw_links = client.fetch_unpaginated_list(
                "publisher_trackable_links",
                path_params={"network_publisher_id": network_id},
            )
        except Exception:  # noqa: BLE001
            logger.debug("Trackable links unavailable for creator %s", creator_id, exc_info=True)
            creators_fetched += 1
            continue
        creators_fetched += 1
        for record in normalize_records(raw_links, mapping):
            record["creator_id"] = creator_id
            rows.append(record)

    if not rows:
        return empty
    df = clean_id_columns(pd.DataFrame(rows), ["link_id", "creator_id", "campaign_id"])
    if "created_at" in df.columns:
        df["created_at"] = pd.to_datetime(df["created_at"], utc=True, errors="coerce")
    return df.reset_index(drop=True)


def sync_enrolled_creators(
    config: AppConfig,
    start_page: int = 1,
    max_pages: int | None = None,
) -> dict[str, int | bool]:
    """Pull enrolled /publishers only (location + roster) — no campaigns/posts/email.

    Use this for geography maps when CreatorIQ CSV exports are capped (~20k rows).
    Still paginates through the full Active publisher list via the API (~43k+).

    When start_page > 1 or max_pages is set, rows are upserted into the existing
    warehouse instead of replacing the whole creators table (for GitHub chunk jobs).
    """
    client = CreatorIQClient(config)
    engine = get_engine(config.db_path)
    now = datetime.now(timezone.utc)
    chunked = start_page > 1 or max_pages is not None

    logger.info(
        "Creators-only sync (Status=%s, start_page=%d, max_pages=%s)...",
        config.settings.get("live_sync", "enrolled_status_filter", default="Active"),
        start_page,
        max_pages,
    )
    roster_df, completed = _fetch_enrolled_creators(
        config, client, start_page=start_page, max_pages=max_pages
    )
    expected_min = config.settings.get("live_sync", "expected_enrolled_min", default=43000)
    try:
        expected_min = int(expected_min)
    except (TypeError, ValueError):
        expected_min = 43000

    if chunked:
        upsert_rows(engine, "creators", roster_df, "creator_id")
        total = len(read_table(engine, "creators"))
        if completed:
            record_sync(engine, "creators", now)
            if expected_min > 0 and total < expected_min:
                logger.warning(
                    "Warehouse has %d enrolled creators but expected at least %d.",
                    total,
                    expected_min,
                )
        logger.info(
            "Chunk fetched %d creators (%d total in warehouse, completed=%s)",
            len(roster_df),
            total,
            completed,
        )
        return {
            "creators": total,
            "chunk_rows": len(roster_df),
            "completed": completed,
        }

    if expected_min > 0 and len(roster_df) < expected_min:
        logger.warning(
            "Fetched %d enrolled creators but expected at least %d. "
            "If you used Quick sync or CREATORIQ_SYNC_PROFILE=cloud_safe, only ~500 rows are pulled. "
            "Run: python3 scripts/refresh_data.py --enrolled-only (no --quick).",
            len(roster_df),
            expected_min,
        )
    logger.info("Fetched %d enrolled creators", len(roster_df))

    write_table(engine, "creators", roster_df)
    record_sync(engine, "creators", now)

    return {"creators": len(roster_df), "completed": True}


def sync_all(config: AppConfig) -> dict[str, int]:
    client = CreatorIQClient(config)
    engine = get_engine(config.db_path)
    now = datetime.now(timezone.utc)

    campaigns_df = _fetch_campaigns(config, client)
    write_table(engine, "campaigns", campaigns_df)
    record_sync(engine, "campaigns", now)

    logger.info("Syncing enrolled creators (Status=%s)...", config.settings.get("live_sync", "enrolled_status_filter", default="Active"))
    roster_df, _ = _fetch_enrolled_creators(config, client)
    expected_min = config.settings.get("live_sync", "expected_enrolled_min", default=43000)
    try:
        expected_min = int(expected_min)
    except (TypeError, ValueError):
        expected_min = 43000
    if expected_min > 0 and len(roster_df) < expected_min:
        logger.warning(
            "Fetched %d enrolled creators but expected at least %d. "
            "If you used Quick sync or CREATORIQ_SYNC_PROFILE=cloud_safe, only ~500 rows are pulled. "
            "Run a full sync locally: python3 scripts/refresh_data.py (no --quick).",
            len(roster_df),
            expected_min,
        )
    logger.info("Fetched %d enrolled creators", len(roster_df))

    max_campaigns = _live_sync_limit(config, "max_campaigns", default=None)
    campaign_ids = campaigns_df["campaign_id"].tolist() if not campaigns_df.empty else []
    if max_campaigns is not None:
        campaign_ids = campaign_ids[: int(max_campaigns)]
    logger.info("Syncing posts/activity for %d campaign(s)", len(campaign_ids))

    _, posts_df = _fetch_roster_and_posts(config, client, campaign_ids)
    write_table(engine, "creators", roster_df)
    write_table(engine, "posts", posts_df)
    record_sync(engine, "creators", now)
    record_sync(engine, "posts", now)

    existing_boosting = read_table(engine, "boosting_content")
    boosting_df = posts_to_boosting_content(posts_df, config, creators=roster_df)
    if not existing_boosting.empty:
        boosting_df = merge_api_with_supplements(boosting_df, existing_boosting)
    write_table(engine, "boosting_content", boosting_df)
    record_sync(engine, "boosting_content", now)

    if not posts_df.empty:
        append_link_click_snapshot(engine, posts_df, now)
    link_clicks_df = derive_link_click_deltas(engine)
    write_table(engine, "link_clicks", link_clicks_df)
    record_sync(engine, "link_clicks", now)

    link_creations_df = _fetch_link_creations(config, client, roster_df, posts_df)
    write_table(engine, "links", link_creations_df)
    record_sync(engine, "links", now)

    email_events_df = pd.DataFrame()
    if not roster_df.empty and "network_publisher_id" in roster_df.columns:
        network_ids = (
            roster_df.dropna(subset=["network_publisher_id"])
            .drop_duplicates(subset=["creator_id"])
            .set_index("creator_id")["network_publisher_id"]
            .astype(str)
            .to_dict()
        )
        email_events_df = _fetch_email_events(config, client, network_ids)
    write_table(engine, "email_events", email_events_df)
    record_sync(engine, "email_events", now)

    active_member_links_count = 0
    if (config.settings.get("live_sync", "active_members_report", default={}) or {}).get("enabled", False):
        try:
            active_member_links_count = sync_active_member_links_from_crm(config)
            logger.info("Synced %d active member link rows from CRM report", active_member_links_count)
        except Exception:  # noqa: BLE001
            logger.exception("Active Members CRM report sync failed (CSV upload still works)")

    return {
        "campaigns": len(campaigns_df),
        "creators": len(roster_df),
        "posts": len(posts_df),
        "boosting_content": len(boosting_df),
        "link_clicks": len(link_clicks_df),
        "links": len(link_creations_df),
        "email_events": len(email_events_df),
        "active_member_links": active_member_links_count,
    }
