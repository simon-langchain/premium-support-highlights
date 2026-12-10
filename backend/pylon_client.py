"""Pylon REST API client for the Premium Support Highlights dashboard.

Focused on account-level data: listing accounts, searching issues per account,
and fetching messages/custom-fields for metrics computation.

Rate limits (read-only): search 20/min, get issue 60/min, get messages 20/min.
"""

import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import httpx

import account_groups
from cache import PAYLOAD_MAX_AGE_SECONDS

_log = logging.getLogger(__name__)

PYLON_BASE_URL = "https://api.usepylon.com"
PYLON_API_TOKEN = os.getenv("PYLON_API_TOKEN", "")

_CACHE_DIR = Path(__file__).parent / ".cache"

# Optional: disable in-memory cache (set PYLON_TOOLS_CACHE=0 to disable)
_CACHE_ENABLED = os.getenv("PYLON_TOOLS_CACHE", "1").strip().lower() not in ("0", "false", "no")
_CACHE_TTL_SECONDS = 120
_cache: dict[tuple[str, str], tuple[float, str]] = {}

# Shared HTTP client (reused for connection pooling)
_http_client: httpx.Client | None = None
_http_client_lock = threading.Lock()

_MAX_RETRIES = 2
_RETRY_BACKOFF = 1.0
_CACHE_MAX_ENTRIES = 256


def _get_client() -> httpx.Client:
    """Return a shared HTTP client, creating it on first use."""
    global _http_client
    if _http_client is None:
        with _http_client_lock:
            if _http_client is None:
                if not PYLON_API_TOKEN:
                    raise RuntimeError(
                        "PYLON_API_TOKEN is not set. "
                        "Add it to the .env file in the project root."
                    )
                _http_client = httpx.Client(
                    base_url=PYLON_BASE_URL,
                    headers={
                        "Authorization": f"Bearer {PYLON_API_TOKEN}",
                        "Accept": "application/vnd.api+json",
                        "Content-Type": "application/json",
                    },
                    timeout=30,
                )
    return _http_client


def _get(path: str, params: dict | None = None) -> dict:
    """Make a GET request to the Pylon API. Uses shared client; retries on 429
    and on a connection-level timeout (e.g. httpx.ReadTimeout on a slow page —
    without this, one transient timeout would abort a whole paginated fetch
    with no retry, discarding every page already fetched)."""
    client = _get_client()
    for attempt in range(_MAX_RETRIES + 1):
        try:
            resp = client.get(path, params=params)
        except httpx.TimeoutException:
            if attempt == _MAX_RETRIES:
                raise
            time.sleep(_RETRY_BACKOFF * (attempt + 1))
            continue
        if resp.status_code != 429 or attempt == _MAX_RETRIES:
            resp.raise_for_status()
            return resp.json()
        time.sleep(_RETRY_BACKOFF * (attempt + 1))
    raise RuntimeError("unreachable")


def _post(path: str, body: dict, timeout: float | None = None) -> dict:
    """Make a POST request to the Pylon API. Uses shared client; retries on 429
    and on a connection-level timeout (same rationale as _get).

    `timeout` overrides the client's default 30s for calls known to be slow
    (e.g. large/org-wide /issues/search pages, confirmed to take 10-15s+ per
    1000-row page server-side — well within the account-scoped 30s default,
    but not for org-wide queries with no account_id to narrow the scan).
    """
    client = _get_client()
    kwargs = {"timeout": timeout} if timeout is not None else {}
    for attempt in range(_MAX_RETRIES + 1):
        try:
            resp = client.post(path, json=body, **kwargs)
        except httpx.TimeoutException:
            if attempt == _MAX_RETRIES:
                raise
            time.sleep(_RETRY_BACKOFF * (attempt + 1))
            continue
        if resp.status_code != 429 or attempt == _MAX_RETRIES:
            resp.raise_for_status()
            return resp.json()
        time.sleep(_RETRY_BACKOFF * (attempt + 1))
    raise RuntimeError("unreachable")


def _cached_get(cache_key: str, path: str) -> dict:
    """GET with optional short-TTL in-memory cache."""
    if not _CACHE_ENABLED:
        return _get(path)
    key = ("get", cache_key)
    now = time.monotonic()
    if key in _cache:
        ts, raw = _cache[key]
        if now - ts < _CACHE_TTL_SECONDS:
            return json.loads(raw)
    data = _get(path)
    _cache[key] = (now, json.dumps(data, default=str))
    # Evict stale entries to prevent unbounded growth
    if len(_cache) > _CACHE_MAX_ENTRIES:
        stale = [k for k, (ts, _) in _cache.items() if now - ts >= _CACHE_TTL_SECONDS]
        for k in stale:
            del _cache[k]
    return data


def get_me() -> dict:
    """Get the currently authenticated Pylon user's details."""
    return _cached_get("me", "/me")


def get_team_members() -> list[dict]:
    """Return all Pylon team members. Cached for 2 minutes.

    Uses GET /users. Each member has at minimum an `email` field.
    """
    data = _cached_get("users", "/users")
    return data.get("data", []) if isinstance(data, dict) else []


_SUPPORT_TEAM_NAME = "Support"
# Some reps are only added to their regional routing team in Pylon, not to
# "Support" itself (e.g. a rep who only shows up in "Region - Europe") —
# treat any team named "Region - <name>" as a Support sub-team so those reps
# aren't silently excluded from dashboard access and metrics. Pylon's /teams
# API has no parent/child field to derive this from structurally, so it's
# matched by name prefix.
_SUPPORT_SUBTEAM_PREFIX = "region - "
_SUPPORT_TEAM_TTL_SECONDS = 3600  # 1 hour
_SUPPORT_TEAM_CACHE_FILE = _CACHE_DIR / "support_team.json"


def get_support_team_member_ids(force_refresh: bool = False) -> dict[str, str]:
    """Return {pylon_user_id: email} for members of the Pylon "Support" team
    and its regional sub-teams (any "Region - <name>" team, e.g. "Region -
    Europe" or "Region - US Central").

    Uses GET /teams (org-level team membership — distinct from the per-issue
    `team` field, which is a routing/region queue, not org membership).
    Disk-cached for 1 hour, mirroring get_current_customers's pattern.
    """
    if not force_refresh and _SUPPORT_TEAM_CACHE_FILE.exists():
        try:
            raw = json.loads(_SUPPORT_TEAM_CACHE_FILE.read_text())
            if time.time() - raw.get("cached_at", 0) < _SUPPORT_TEAM_TTL_SECONDS:
                return raw.get("members", {})
        except (json.JSONDecodeError, OSError, KeyError):
            pass

    members: dict[str, str] = {}
    data = _get("/teams")
    for team in data.get("data", []):
        name = str(team.get("name", "")).strip().lower()
        if name != _SUPPORT_TEAM_NAME.lower() and not name.startswith(_SUPPORT_SUBTEAM_PREFIX):
            continue
        for user in team.get("users") or []:
            uid = user.get("id")
            email = user.get("email")
            if uid and email:
                members[uid] = email

    _SUPPORT_TEAM_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _SUPPORT_TEAM_CACHE_FILE.write_text(
        json.dumps({"cached_at": time.time(), "members": members}, default=str)
    )
    return members


def is_support_team_member(email: str) -> bool:
    """Return True if email belongs to a member of the Pylon "Support" team."""
    if not email:
        return False
    email = email.strip().lower()
    return any(e.strip().lower() == email for e in get_support_team_member_ids().values())


def get_accounts() -> list[dict]:
    """List all accounts from the Pylon API, paginating through all results.

    Returns the data list from GET /accounts. Each account has: id, name,
    and other metadata fields.
    """
    all_accounts: list[dict] = []
    cursor: str | None = None
    max_pages = 50
    for _ in range(max_pages):
        params = {"cursor": cursor} if cursor else None
        data = _get("/accounts", params=params)
        all_accounts.extend(data.get("data", []))
        pagination = data.get("pagination", {})
        if not pagination.get("has_next_page"):
            break
        cursor = pagination.get("cursor")
        if not cursor:
            break
    return all_accounts


_ACCOUNTS_TTL_SECONDS = 3600  # 1 hour
_CURRENT_CUSTOMERS_CACHE_FILE = _CACHE_DIR / "current_customers.json"

_RELATIONSHIP_STATUS_SLUG = "account.salesforce.DAT_Relationship_Status__c"
_SUPPORT_TIER_SLUG = "account.salesforce.DAT_Support_Tier__c"

# Accounts in either of these Account Hierarchy Relationship Status states
# are shown on the dashboard: "Expired Contract - Renewal Pending" covers
# accounts mid-renewal that should still surface for Support.
_RELATIONSHIP_STATUS_VALUES = ("Current Customer", "Expired Contract - Renewal Pending")

# Tier values shown/filterable -- per product decision, this now includes
# "Base" alongside Premium/Standard.
_VALID_TIERS = ("Premium", "Standard", "Base")


def _get_custom_field(account: dict, slug: str) -> str:
    fields = account.get("custom_fields") or {}
    if isinstance(fields, dict):
        return str((fields.get(slug) or {}).get("value", "")).strip()
    return ""


def _search_accounts_by_relationship_status(status: str) -> list[dict]:
    """POST /accounts/search filtered to one Account Hierarchy Relationship
    Status value, paginating through all results.

    Kept as a single-value "equals" filter per call (rather than a single
    "in"/"or" query across all of _RELATIONSHIP_STATUS_VALUES) because
    Pylon's filter DSL "in"/"or" operators are only confirmed in this
    codebase against native fields (state, assignee_id) — never against a
    Salesforce-backed custom field like DAT_Relationship_Status__c.
    """
    accounts: list[dict] = []
    body: dict = {
        "filter": {
            "field": _RELATIONSHIP_STATUS_SLUG,
            "operator": "equals",
            "value": status,
        },
        "limit": 1000,
    }
    data = _post("/accounts/search", body)
    accounts = data.get("data", [])
    cursor = (data.get("pagination") or {}).get("cursor")
    while cursor and (data.get("pagination") or {}).get("has_next_page"):
        body = {**body, "cursor": cursor}
        data = _post("/accounts/search", body)
        accounts.extend(data.get("data", []))
        cursor = (data.get("pagination") or {}).get("cursor")
    return accounts


def get_current_customers(force_refresh: bool = False) -> list[dict]:
    """Fetch all accounts whose Account Hierarchy Relationship Status is in
    _RELATIONSHIP_STATUS_VALUES ('Current Customer' or 'Expired Contract -
    Renewal Pending').

    Uses the hierarchy rollup field (DAT_Relationship_Status__c) rather than
    the plain per-account field, so a subsidiary account inherits its
    parent's status when its own record is out of sync.

    Cached to disk for 1 hour. Single source of truth — tiers and per-tier
    account lists are derived from this without additional API calls.
    """
    if not force_refresh and _CURRENT_CUSTOMERS_CACHE_FILE.exists():
        try:
            raw = json.loads(_CURRENT_CUSTOMERS_CACHE_FILE.read_text())
            if time.time() - raw.get("cached_at", 0) < _ACCOUNTS_TTL_SECONDS:
                return raw.get("accounts", [])
        except (json.JSONDecodeError, OSError, KeyError):
            pass

    # The first status ("Current Customer") is required -- a failure here
    # raises, exactly as this function behaved before additional statuses
    # were added. Additional statuses are best-effort: if one of those
    # queries fails, log and fall back to whatever succeeded rather than
    # failing the whole call (and thus /api/tiers and /api/accounts) over
    # a status that used to not be queried at all.
    accounts = _search_accounts_by_relationship_status(_RELATIONSHIP_STATUS_VALUES[0])
    seen_ids: set[str] = {a["id"] for a in accounts if a.get("id")}

    for status in _RELATIONSHIP_STATUS_VALUES[1:]:
        try:
            status_accounts = _search_accounts_by_relationship_status(status)
        except Exception:
            _log.warning(
                "get_current_customers: query for status=%r failed, "
                "continuing without it", status, exc_info=True,
            )
            continue
        for account in status_accounts:
            aid = account.get("id")
            if aid and aid in seen_ids:
                continue
            if aid:
                seen_ids.add(aid)
            accounts.append(account)

    _CURRENT_CUSTOMERS_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CURRENT_CUSTOMERS_CACHE_FILE.write_text(
        json.dumps({"cached_at": time.time(), "accounts": accounts}, default=str)
    )
    return accounts


def get_available_tiers(force_refresh: bool = False) -> list[str]:
    """Return Support Tier values across all current customers, in _VALID_TIERS'
    declared priority order (Premium, Standard, Base) rather than alphabetically."""
    customers = get_current_customers(force_refresh=force_refresh)
    present = {_get_custom_field(a, _SUPPORT_TIER_SLUG) for a in customers}
    return [t for t in _VALID_TIERS if t in present]


def get_accounts_by_tier(tier: str = "Premium", force_refresh: bool = False) -> list[dict]:
    """Return current customers filtered to the given Support Tier.

    Only Premium/Standard/Base (_VALID_TIERS) are ever returned -- other
    values the Account Hierarchy tier field can carry are rejected here too,
    not just hidden from get_available_tiers()'s dropdown list.
    """
    if tier.lower() not in {t.lower() for t in _VALID_TIERS}:
        return []
    customers = get_current_customers(force_refresh=force_refresh)
    return [a for a in customers if _get_custom_field(a, _SUPPORT_TIER_SLUG).lower() == tier.lower()]


def get_premium_accounts(force_refresh: bool = False) -> list[dict]:
    """Backward-compatible wrapper for get_accounts_by_tier('Premium')."""
    return get_accounts_by_tier("Premium", force_refresh=force_refresh)


_ISSUE_SEARCH_TIMEOUT = 90.0  # confirmed live: org-wide pages can take 10-15s+ each


def _paginated_issue_search(filter_obj: dict, limit: int = 500) -> list[dict]:
    """POST /issues/search with the given filter, paginating through all results.

    Shared by search_issues_for_account and search_all_issues (and, via
    search_issues_by_assignees, message_activity.py's staged backfill).

    max_pages=60 at limit=1000 caps a single call at 60,000 rows. Confirmed
    live: an org-wide 1-year window currently has ~20,000+ issues and was
    silently truncating at the old cap (20 pages), which the caller had no
    way to detect short of reading a print() statement in the server log —
    that truncation cut off the OLDEST issues (Pylon returns newest-first),
    producing exactly the "recent months look fine, everything older is
    zero" pattern this was found from. 60k gives real headroom as ticket
    volume grows, not just enough for today's count.
    """
    body: dict = {"filter": filter_obj, "limit": min(limit, 1000)}

    all_issues: list[dict] = []
    max_pages = 60
    cursor: str | None = None
    pagination: dict = {}

    for i in range(max_pages):
        if cursor:
            body["cursor"] = cursor
        data = _post("/issues/search", body, timeout=_ISSUE_SEARCH_TIMEOUT)
        all_issues.extend(data.get("data", []))
        pagination = data.get("pagination", {})
        if not pagination.get("has_next_page"):
            break
        cursor = pagination.get("cursor")
        if not cursor:
            break
        # Light pacing against Pylon's documented 20/min search cap — a
        # single call here can now run up to 60 pages, and firing them
        # back-to-back with no spacing risks a 429 storm this function
        # only has 2 short retries to absorb.
        if i > 0 and i % 15 == 0:
            time.sleep(3.0)
    else:
        # Exhausted max_pages while more results were still available —
        # results are silently truncated; surface it so it isn't mistaken
        # for a complete result set.
        if pagination.get("has_next_page"):
            _log.warning(
                "_paginated_issue_search truncated at %d pages (%d issues) — "
                "more results were available", max_pages, len(all_issues)
            )

    return all_issues


def search_issues_for_account(
    account_id: str,
    states: list[str] | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    updated_after: str | None = None,
    updated_before: str | None = None,
    limit: int = 500,
) -> list[dict]:
    """Search issues for a specific account, paginating through all results.

    account_id may be an account group ID (see account_groups), in which case
    each member account is searched in turn and the results merged.

    Args:
        account_id: The account UUID (or group ID) to filter on.
        states: Filter by issue states (e.g. ["new", "waiting_on_you"]).
        created_after: ISO 8601 timestamp — only return issues created after this.
        created_before: ISO 8601 timestamp — only return issues created before this.
        updated_after: ISO 8601 timestamp — only return issues updated after this.
        updated_before: ISO 8601 timestamp — only return issues updated before this.
        limit: Max results per page (default 500, capped at 1000).

    Returns:
        Flat list of all matching issue dicts across all pages.
    """
    seen: set[str] = set()
    merged: list[dict] = []
    members = account_groups.member_ids(account_id)
    # Sequential rather than parallel: issue search is rate-limited to 20/min.
    for member_id in members:
        for issue in _search_issues_for_single_account(
            member_id, states, created_after, created_before, updated_after, updated_before, limit,
        ):
            if issue.get("id") not in seen:
                seen.add(issue.get("id"))
                merged.append(issue)
    if len(members) > 1:
        # Newest first, like a single account's results (callers slice e.g. the latest 20)
        merged.sort(key=lambda i: i.get("created_at") or "", reverse=True)
    return merged


def _search_issues_for_single_account(
    account_id: str,
    states: list[str] | None,
    created_after: str | None,
    created_before: str | None,
    updated_after: str | None,
    updated_before: str | None,
    limit: int,
) -> list[dict]:
    subfilters: list[dict] = [
        {"field": "account_id", "operator": "equals", "value": account_id}
    ]
    if states:
        subfilters.append({"field": "state", "operator": "in", "values": states})
    if created_after:
        subfilters.append({"field": "created_at", "operator": "time_is_after", "value": created_after})
    if created_before:
        subfilters.append({"field": "created_at", "operator": "time_is_before", "value": created_before})
    if updated_after:
        subfilters.append({"field": "updated_at", "operator": "time_is_after", "value": updated_after})
    if updated_before:
        subfilters.append({"field": "updated_at", "operator": "time_is_before", "value": updated_before})

    filter_obj = (
        {"operator": "and", "subfilters": subfilters}
        if len(subfilters) > 1
        else subfilters[0]
    )
    return _paginated_issue_search(filter_obj, limit)


def search_all_issues(
    states: list[str] | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
    limit: int = 1000,
) -> list[dict]:
    """Search issues org-wide (no account_id filter), paginating through all results.

    Used for the internal Support-team dashboard, which needs ticket data
    across every account rather than one at a time. Confirmed live that
    Pylon's /issues/search accepts a filter with no account_id subfilter
    and returns issues across all accounts.

    Args:
        states: Filter by issue states (e.g. ["waiting_on_you"]).
        created_after: ISO 8601 timestamp — only return issues created after this.
        created_before: ISO 8601 timestamp — only return issues created before this.
        limit: Max results per page (default 1000, capped at 1000).

    Returns:
        Flat list of all matching issue dicts across all pages.
    """
    subfilters: list[dict] = []
    if states:
        subfilters.append({"field": "state", "operator": "in", "values": states})
    if created_after:
        subfilters.append({"field": "created_at", "operator": "time_is_after", "value": created_after})
    if created_before:
        subfilters.append({"field": "created_at", "operator": "time_is_before", "value": created_before})

    if not subfilters:
        raise ValueError("search_all_issues requires at least one filter (states and/or date range)")

    filter_obj = (
        {"operator": "and", "subfilters": subfilters}
        if len(subfilters) > 1
        else subfilters[0]
    )
    return _paginated_issue_search(filter_obj, limit)


def search_issues_by_assignees(
    assignee_ids: list[str],
    updated_after: str | None = None,
    updated_before: str | None = None,
    limit: int = 1000,
) -> list[dict]:
    """Search issues assigned to any of the given Pylon user IDs, paginating through all results.

    Used by message_activity.py's staged backfill to scope message-sync work
    to Support-team-assigned tickets only, rather than every org-wide issue.
    Confirmed live: assignee_id "in" combines correctly with an updated_at
    range and returns issues matching exactly the given assignees.

    Args:
        assignee_ids: Pylon user IDs to filter on (e.g. non-admin Support-team members).
        updated_after: ISO 8601 timestamp — only return issues updated after this.
        updated_before: ISO 8601 timestamp — only return issues updated before this.
        limit: Max results per page (default 1000, capped at 1000 — matches
            search_all_issues, maximizing per-page throughput against
            _paginated_issue_search's page-count cap).

    Returns:
        Flat list of all matching issue dicts across all pages.
    """
    if not assignee_ids:
        return []

    subfilters: list[dict] = [
        {"field": "assignee_id", "operator": "in", "values": assignee_ids}
    ]
    if updated_after:
        subfilters.append({"field": "updated_at", "operator": "time_is_after", "value": updated_after})
    if updated_before:
        subfilters.append({"field": "updated_at", "operator": "time_is_before", "value": updated_before})

    filter_obj = (
        {"operator": "and", "subfilters": subfilters}
        if len(subfilters) > 1
        else subfilters[0]
    )
    return _paginated_issue_search(filter_obj, limit)


def _trim_issue_for_team_dashboard(issue: dict) -> dict:
    """Project a full Pylon issue down to only the fields the team dashboard needs.

    Drops title/body_html/tags/custom_fields/requester/etc — the team dashboard
    only needs counts and times, never ticket content.
    """
    return {
        "id": issue.get("id"),
        "assignee": issue.get("assignee"),
        "state": issue.get("state"),
        "created_at": issue.get("created_at"),
        "business_hours_first_response_seconds": issue.get("business_hours_first_response_seconds"),
        "business_hours_resolution_seconds": issue.get("business_hours_resolution_seconds"),
        "csat_responses": issue.get("csat_responses"),
        "latest_message_time": issue.get("latest_message_time"),
    }


# Matches the customer-account dashboard's disk-cache duration exactly
# (cache.py's PAYLOAD_MAX_AGE_SECONDS, imported above) — same trade-off:
# freshness is bounded by this TTL by default, with a manual refresh
# (force=true) as the escape hatch, same as the account dashboard's
# "Refresh Data" button.
_TEAM_PERIOD_ISSUES_TTL_SECONDS = PAYLOAD_MAX_AGE_SECONDS
_TEAM_BACKLOG_TTL_SECONDS = PAYLOAD_MAX_AGE_SECONDS


def _team_period_issues_cache_file(period: str) -> Path:
    safe_period = "".join(c for c in period if c.isalnum()) or "unknown"
    return _CACHE_DIR / f"team_period_issues_{safe_period}.json"


_TEAM_BACKLOG_CACHE_FILE = _CACHE_DIR / "team_backlog.json"


# Narrowest to broadest — all periods are windows ending at "now", so a
# broader period's data is always a superset of every narrower one's.
_PERIOD_ORDER = ["7d", "1m", "3m", "6m", "1y"]


def get_team_period_issues(period: str, force_refresh: bool = False) -> list[dict]:
    """Trimmed, org-wide issues created within `period`. Disk-cached (matches
    the account dashboard's payload cache duration — see PAYLOAD_MAX_AGE_SECONDS).

    Isolated from cache.py's shared analysis_cache.json — this can be several
    thousand rows and shouldn't bloat the file that every ticket-summary/
    account-summary write also reads and rewrites wholesale.

    Before hitting Pylon, checks whether a broader period is already cached
    and fresh (e.g. "6m" when "1m" is requested) and filters it locally
    instead — periods are nested windows ending at "now", so a broader
    period's data already contains everything a narrower one needs. Never
    fetches more than what's actually requested; this only reuses data that
    was already fetched for some other period the user (or another viewer)
    already looked at.

    Stale-while-revalidate for broad periods: a live org-wide fetch for 6m/1y
    can take several minutes (measured live: 6m ~260s; 1y truncates past
    10,000 rows and takes even longer) — long enough to exceed the frontend's
    fetch timeout and 500 the whole page. If force_refresh is False and a
    cache file exists but has expired, this returns the stale copy rather
    than blocking on a live fetch. main.py's _team_cache_warmer_loop refreshes
    every period in the background on a cadence inside the TTL, so in normal
    operation this branch serves data that's stale by minutes, not hours.
    Only force_refresh=True (the manual "Refresh Data" button) or a
    completely missing cache (first-ever request for a period) triggers a
    live, blocking fetch here.
    """
    cache_file = _team_period_issues_cache_file(period)
    cached_issues: list[dict] | None = None
    if cache_file.exists():
        try:
            raw = json.loads(cache_file.read_text())
            cached_issues = raw.get("issues", [])
            if not force_refresh and time.time() - raw.get("cached_at", 0) < _TEAM_PERIOD_ISSUES_TTL_SECONDS:
                return cached_issues
        except (json.JSONDecodeError, OSError, KeyError):
            cached_issues = None

    if not force_refresh and period in _PERIOD_ORDER:
        created_after, _ = make_date_range(period)
        for broader in _PERIOD_ORDER[_PERIOD_ORDER.index(period) + 1:]:
            broader_file = _team_period_issues_cache_file(broader)
            if not broader_file.exists():
                continue
            try:
                raw = json.loads(broader_file.read_text())
                cached_at = raw.get("cached_at", 0)
                if time.time() - cached_at >= _TEAM_PERIOD_ISSUES_TTL_SECONDS:
                    continue  # broader cache itself is stale — fall through
                filtered = [i for i in raw.get("issues", []) if (i.get("created_at") or "") >= created_after]
            except (json.JSONDecodeError, OSError, KeyError):
                continue

            # Persist the derived slice under its own key too, so a repeat
            # request for this exact period hits it directly next time.
            # Keeps the source's cached_at (not time.time()) so it expires
            # at the same wall-clock moment the broader data would.
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps({"cached_at": cached_at, "issues": filtered}, default=str))
            return filtered

    if not force_refresh and cached_issues is not None:
        print(f"pylon_client: serving stale team_period_issues cache for period={period!r} "
              "(background warmer will refresh it)")
        return cached_issues

    created_after, created_before = make_date_range(period)
    issues = search_all_issues(created_after=created_after, created_before=created_before)
    trimmed = [_trim_issue_for_team_dashboard(i) for i in issues]

    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps({"cached_at": time.time(), "issues": trimmed}, default=str))
    return trimmed


def get_team_backlog_issues(states: list[str], force_refresh: bool = False) -> list[dict]:
    """Trimmed, org-wide currently-open issues (in any of `states`). Disk-cached 5 minutes.

    Callers should pass a consistent `states` list (e.g. the app's OPEN_STATES) —
    the cache key doesn't vary by state set, so mixing different state lists
    across call sites would serve stale/wrong data from the wrong query.

    Stale-while-revalidate, same as get_team_period_issues: if the cache is
    expired but present, returns the stale copy rather than blocking a live
    request on a slow org-wide fetch. main.py's _team_cache_warmer_loop keeps
    this fresh in the background.
    """
    cached_issues: list[dict] | None = None
    if _TEAM_BACKLOG_CACHE_FILE.exists():
        try:
            raw = json.loads(_TEAM_BACKLOG_CACHE_FILE.read_text())
            cached_issues = raw.get("issues", [])
            if not force_refresh and time.time() - raw.get("cached_at", 0) < _TEAM_BACKLOG_TTL_SECONDS:
                return cached_issues
        except (json.JSONDecodeError, OSError, KeyError):
            cached_issues = None

    if not force_refresh and cached_issues is not None:
        print("pylon_client: serving stale team_backlog cache (background warmer will refresh it)")
        return cached_issues

    issues = search_all_issues(states=states)
    trimmed = [_trim_issue_for_team_dashboard(i) for i in issues]

    _TEAM_BACKLOG_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _TEAM_BACKLOG_CACHE_FILE.write_text(
        json.dumps({"cached_at": time.time(), "issues": trimmed}, default=str)
    )
    return trimmed


# Pylon rate-limits GET /issues/{id}/messages to 20/min (see module docstring).
# Two very different callers hit this endpoint: the customer-facing "Generate
# AI Summary" feature (summary_agent.py), which fires a burst of parallel
# calls on demand and is latency-sensitive, and the team-dashboard's always-on
# background sync (message_activity.py), which is high-volume but has no
# urgency. Each used to pace itself independently, so together they could
# exceed Pylon's limit — worse, the background sync alone was tuned to
# consume ~94% of the budget continuously, leaving almost nothing for the
# foreground feature and causing it to silently drop per-ticket summaries to
# swallowed 429s. This single shared limiter keeps combined throughput under
# the cap and gives foreground callers priority: a background caller always
# yields to any foreground caller currently waiting for a slot, so the
# always-on sync can never starve the user-facing feature.
_MESSAGES_MIN_INTERVAL = 3.2  # ~18.75 calls/min, under the 20/min cap
_messages_lock = asyncio.Lock()
_messages_next_slot = 0.0
_messages_foreground_waiting = 0


async def acquire_messages_slot(*, background: bool) -> None:
    """Wait for the next available call slot on the get-messages endpoint.

    Call this immediately before get_issue_messages(). Pass background=True
    for high-volume, non-urgent callers (e.g. the team-dashboard sync) —
    they yield to any background=False (foreground, user-triggered) caller
    currently waiting, so background load can never delay a foreground call
    beyond the shared pacing floor.
    """
    global _messages_next_slot, _messages_foreground_waiting
    if not background:
        _messages_foreground_waiting += 1
    try:
        while True:
            async with _messages_lock:
                now = time.monotonic()
                yielding = background and _messages_foreground_waiting > 0
                if not yielding and now >= _messages_next_slot:
                    _messages_next_slot = max(_messages_next_slot, now) + _MESSAGES_MIN_INTERVAL
                    return
            await asyncio.sleep(0.1 if yielding else max(0.01, _messages_next_slot - time.monotonic()))
    finally:
        if not background:
            _messages_foreground_waiting -= 1


def get_issue_messages(issue_id: str) -> list[dict]:
    """Get the message history for a Pylon issue.

    Args:
        issue_id: The issue UUID.

    Returns:
        List of message dicts. Never None — Pylon has been observed returning
        {"data": null} (not just an absent key) for at least one ticket, and
        `.get("data", [])` only covers the absent-key case.

    Callers should await acquire_messages_slot() first — this function makes
    the (synchronous) HTTP call only, it does not pace itself.
    """
    data = _get(f"/issues/{issue_id}/messages")
    return data.get("data") or []


_field_labels_cache: dict[str, dict[str, str]] = {}
_field_labels_ts: float = 0
_FIELD_LABELS_TTL = 3600  # 1 hour


def get_issue_field_labels() -> dict[str, dict[str, str]]:
    """Fetch option labels for all issue custom fields, cached for 1 hour.

    Returns:
        dict mapping field_slug -> {option_slug -> label}
        e.g. {"category": {"lc_infrastructure": "LangChain - Infrastructure"}}
    """
    global _field_labels_cache, _field_labels_ts
    now = time.monotonic()
    if _field_labels_cache and now - _field_labels_ts < _FIELD_LABELS_TTL:
        return _field_labels_cache

    data = _get("/custom-fields", params={"object_type": "issue"})
    fields = data.get("data", []) if isinstance(data, dict) else []
    result: dict[str, dict[str, str]] = {}
    for field in fields:
        slug = field.get("slug", "")
        options = (field.get("select_metadata") or {}).get("options") or []
        if options:
            result[slug] = {
                opt["slug"]: opt["label"]
                for opt in options
                if opt.get("slug") and opt.get("label")
            }

    _field_labels_cache = result
    _field_labels_ts = now
    return result


_csat_survey_id: str | None = None
_csat_survey_id_ts: float = 0


def _get_csat_survey_id() -> str | None:
    """Find the CSAT survey ID from /surveys, cached for 1 hour."""
    global _csat_survey_id, _csat_survey_id_ts
    now = time.monotonic()
    if _csat_survey_id and now - _csat_survey_id_ts < 3600:
        return _csat_survey_id
    try:
        data = _get("/surveys")
        for survey in data.get("data", []):
            if survey.get("type") == "csat":
                _csat_survey_id = survey["id"]
                _csat_survey_id_ts = now
                return _csat_survey_id
    except Exception:
        pass
    return None


def get_csat_responses_for_account(account_id: str) -> list[dict]:
    """Fetch all CSAT survey responses for a specific account (or account group)."""
    survey_id = _get_csat_survey_id()
    if not survey_id:
        return []

    all_responses: list[dict] = []
    cursor: str | None = None
    for _ in range(20):
        params: dict = {}
        if cursor:
            params["cursor"] = cursor
        data = _get(f"/surveys/{survey_id}/responses", params=params or None)
        all_responses.extend(data.get("data", []))
        pagination = data.get("pagination", {})
        if not pagination.get("has_next_page"):
            break
        cursor = pagination.get("cursor")
        if not cursor:
            break

    wanted = set(account_groups.member_ids(account_id))
    return [r for r in all_responses if r.get("account_id") in wanted]


_CONTACTS_CACHE_FILE = _CACHE_DIR / "contacts.json"
_CONTACT_TTL_SECONDS = 7 * 86400  # names rarely change
_contacts_lock = threading.Lock()
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


def _fetch_requester_name(requester_id: str, team_names: dict[str, str]) -> str:
    """Name for a requester: a customer contact (GET /contacts/{id}), else a Pylon team
    member (internal staff raising a ticket on a customer's behalf), else ""."""
    try:
        contact = _get(f"/contacts/{requester_id}").get("data") or {}
        if contact.get("name"):
            return contact["name"]
    except httpx.HTTPStatusError as exc:
        if exc.response is None or exc.response.status_code != 404:
            raise
    return team_names.get(requester_id, "")


def attach_requester_names(issues: list[dict]) -> None:
    """Set issue["requester_name"] (name only, never email) on each issue, in place.

    Pylon issues only carry requester {id}; names are resolved once per id and cached
    on disk for a week. Lookup failures leave the name empty rather than raising.
    """
    ids = {
        rid for i in issues
        if (rid := (i.get("requester") or {}).get("id")) and _UUID_RE.match(rid)
    }
    now = time.time()
    with _contacts_lock:
        try:
            cache = json.loads(_CONTACTS_CACHE_FILE.read_text()) if _CONTACTS_CACHE_FILE.exists() else {}
        except (OSError, ValueError):
            cache = {}
    missing = [rid for rid in ids if now - (cache.get(rid) or {}).get("ts", 0) > _CONTACT_TTL_SECONDS]
    if missing:
        try:
            team_names = {m.get("id"): m.get("name") or "" for m in get_team_members()}
        except Exception:
            team_names = {}
        from concurrent.futures import ThreadPoolExecutor

        def _resolve(rid: str) -> tuple[str, str | None]:
            try:
                return rid, _fetch_requester_name(rid, team_names)
            except Exception:
                _log.warning("Requester lookup failed for %s", rid, exc_info=True)
                return rid, None  # not cached: retried next time

        resolved = {}
        with ThreadPoolExecutor(max_workers=4) as pool:  # GET limit is ~60/min
            for rid, name in pool.map(_resolve, missing):
                if name is not None:
                    resolved[rid] = {"name": name, "ts": now}
        # Re-read under the lock and merge, so concurrent loads don't drop each other's names
        with _contacts_lock:
            try:
                latest = json.loads(_CONTACTS_CACHE_FILE.read_text()) if _CONTACTS_CACHE_FILE.exists() else {}
            except (OSError, ValueError):
                latest = {}
            cache = {**latest, **resolved}
            tmp = _CONTACTS_CACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache))
            os.replace(tmp, _CONTACTS_CACHE_FILE)
    for i in issues:
        rid = (i.get("requester") or {}).get("id")
        i["requester_name"] = (cache.get(rid) or {}).get("name", "") if rid else ""


def make_date_range(period: str) -> tuple[str | None, str]:
    """Return (created_after, created_before) ISO strings for the given period.

    period: "7d" | "1m" | "3m" | "6m" | "1y", or "all" (account dashboard only:
    created_after is None, i.e. no lower bound)

    Shared by both the customer-account dashboard and the internal team
    dashboard, so this fix (the "3m" key was previously missing here,
    silently falling through to the 183-day/"6m" default) applies to both.
    """
    now = datetime.now(timezone.utc)
    end = now.isoformat().replace("+00:00", "Z")
    if period == "all":
        return None, end
    days = {"7d": 7, "1m": 30, "3m": 91, "6m": 183, "1y": 365}.get(period, 183)
    start = now - timedelta(days=days)
    return start.isoformat().replace("+00:00", "Z"), end


def get_account(account_id: str) -> dict | None:
    """Look up a single account by ID from the current customers cache.

    For an account group ID, returns a synthetic account (see _group_account).
    """
    if account_groups.is_group_id(account_id):
        return _group_account(account_id)
    for account in get_current_customers():
        if account.get("id") == account_id:
            return account
    try:
        return _get(f"/accounts/{account_id}")
    except Exception:
        return None


METRONOME_ID_SLUG = "account.salesforce.Metronome_Customer_Id__c"  # main.py imports this


def _group_account(group_id: str) -> dict | None:
    """Build a synthetic Pylon-shaped account for a group.

    - channels: union of member channels; only the first member's primary
      channel stays primary so the default Slack destination is deterministic
    - custom_fields: taken from the first member with a Metronome ID (the
      member that carries the contract, used for QBR BigQuery charts),
      falling back to the first member
    """
    group = account_groups.get_group(group_id)
    if group is None:
        return None
    customers = {c.get("id"): c for c in get_current_customers()}  # one load, not one per member
    members = [a for mid in group.get("member_ids") or [] if (a := customers.get(mid) or get_account(mid))]
    if not members:
        return None
    channels: list[dict] = []
    for i, member in enumerate(members):
        for ch in member.get("channels") or []:
            channels.append(ch if i == 0 else {**ch, "is_primary": False})
    fields_source = next((m for m in members if _get_custom_field(m, METRONOME_ID_SLUG)), members[0])
    return {
        "id": group_id,
        "name": group.get("name", ""),
        "channels": channels,
        "custom_fields": fields_source.get("custom_fields") or {},
        "member_ids": [m.get("id") for m in members],
    }


def get_slack_channel_id(account: dict) -> str | None:
    """Extract the primary Slack channel ID from an account's channels array.

    Prefers is_primary=True channels; falls back to first Slack channel found.
    Returns None if no Slack channel is configured.
    """
    ch = _get_primary_slack_channel(account)
    return ch.get("channel_id") if ch else None


def get_slack_channel_info(account: dict) -> dict | None:
    """Return {channel_id, channel_name} for the primary Slack channel, or None."""
    ch = _get_primary_slack_channel(account)
    if not ch:
        return None
    return {
        "channel_id": ch.get("channel_id"),
        "channel_name": ch.get("name") or ch.get("channel_name") or ch.get("channel_id"),
    }


def get_all_slack_channels(account: dict) -> list[dict]:
    """Return all Slack channels linked to the account as [{id, name}], primary first."""
    channels = account.get("channels") or []
    slack_channels = [c for c in channels if c.get("source") == "slack" and c.get("channel_id")]
    result = []
    seen: set[str] = set()
    # Primary first, then the rest
    ordered = sorted(slack_channels, key=lambda c: 0 if c.get("is_primary") else 1)
    for c in ordered:
        cid = c["channel_id"]
        if cid not in seen:
            seen.add(cid)
            name = c.get("name") or c.get("channel_name") or cid
            result.append({"id": cid, "name": name})
    return result


def _get_primary_slack_channel(account: dict) -> dict | None:
    channels = account.get("channels") or []
    slack_channels = [c for c in channels if c.get("source") == "slack" and c.get("channel_id")]
    if not slack_channels:
        return None
    primary = next((c for c in slack_channels if c.get("is_primary")), None)
    return primary or slack_channels[0]


if __name__ == "__main__":
    print("Testing Pylon client...")
    me = get_me()
    print(f"Authenticated as: {me.get('data', me)}")

    print("\n--- get_accounts ---")
    accounts = get_accounts()
    print(f"Found {len(accounts)} accounts")
    if accounts:
        print(f"First account: {accounts[0].get('name', '?')}")

    print("\nPylon client OK!")
