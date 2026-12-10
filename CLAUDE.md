# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Premium Support Highlights — a dashboard that surfaces monthly support metrics and AI-generated summaries for premium customer accounts. Data comes from the Pylon REST API; AI summaries are generated via the LangSmith LLM Gateway through `deepagents`. Access is restricted to active Pylon team members with `@langchain.dev` emails via Google OAuth (primary) or OTP email (fallback).

Built with **Next.js** (frontend) and **FastAPI** (backend).

## Commands

```bash
# Run both backend and frontend (recommended)
./start.sh

# Backend only (from project root, uses backend venv)
uv run --project ./backend langgraph dev --port 8000 --no-browser

# Frontend only
cd frontend && npm run dev

# Test Pylon API connectivity
cd backend && uv run python pylon_client.py
```

## Environment Setup

Requires Python >=3.11 and Node.js 18+. Uses `uv` for Python dependency management.

```bash
cd backend && uv sync
cd frontend && npm install
```

Copy `.env.example` to `.env`. Required variables:
- `PYLON_API_TOKEN` — Pylon REST API token
- `LANGSMITH_API_KEY` — LangSmith API key with `gateway:invoke` scope (used to authenticate all LLM calls through the LangSmith LLM Gateway). In LSD, use `LLM_GATEWAY_API_KEY` instead (LSD reserves `LANGSMITH_API_KEY`).
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` — Google OAuth app credentials (Web application type). Add `{DASHBOARD_URL}/auth/google/callback` (and `http://localhost:3000/auth/google/callback` for local dev) to Authorised redirect URIs in Google Cloud Console. The redirect URI is derived automatically from `DASHBOARD_URL`.

**LLM Gateway:** All LLM calls (account summaries, per-ticket summaries, QBR insights, roadmap selection) route through the LangSmith LLM Gateway (`gateway.smith.langchain.com`). The gateway resolves provider API keys from your LangSmith workspace secrets, so no provider keys (Anthropic, OpenAI, Google) are needed locally. `start.sh` sets the per-provider `*_BASE_URL` and `*_API_KEY` env vars from the gateway key at startup. `llm.py` checks `LLM_GATEWAY_API_KEY` first (for LSD), then `LANGSMITH_API_KEY` and `ANTHROPIC_API_KEY` (for local dev). The model registry in `backend/llm.py` defines which models are available; the frontend fetches them via `GET /api/models`. `DEFAULT_MODEL_ID` is `anthropic:claude-sonnet-5` and must stay the first entry (the frontend preselects it; an assert enforces this). It's also the model for scheduled reports without a saved model. `get_chat_model` accepts any `provider:model` for the five gateway providers, so schedules saved with a model later dropped from the list keep working. IDs the provider has actually retired go in `_RETIRED_MODELS` (old ID → replacement, remapped with a warning). OpenAI models use the Responses API (`use_responses_api=True`): GPT-6 only accepts tools alongside reasoning there. Anthropic models get `max_tokens=16000`: the langchain-anthropic default of 4096 can be used up entirely by Claude's built-in thinking, leaving an empty reply (`generate_account_summary` raises rather than return or cache an empty summary). Only listed models are cached. Before changing the list, run `cd backend && uv run python check_models.py`: it sends each model a short prompt, a tool call and a `temperature=0` call through the gateway, and exits non-zero on any failure, including when `llm._NO_TEMPERATURE` doesn't match what the model accepts. Providers retire models without notice, and model listings can include models that aren't deployed.

Optional variables:
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` — For emailing reports (Postmark recommended)
- `SMTP_FROM` — From address (defaults to `SMTP_USER`)
- `REPORT_BANNER_URL` — Banner image URL for emailed/PDF reports
- `REPORT_LOGO_URL` — Logo PNG URL for email reports (improves Outlook compatibility)
- `ALLOWED_ORIGINS` — Comma-separated allowed CORS origins (default: `http://localhost:3000`)
- `LOCAL_TEST_MODE` — Set to `true` to bypass login for local development. Automatically disabled when `ALLOWED_ORIGINS` is set.
- `SLACK_BOT_TOKEN` — Slack bot token (`xoxb-...`) with `chat:write`, `channels:read`, `groups:read` scopes
- `SLACK_SIGNING_SECRET` — From Slack app Basic Information page; used to verify interactive button callbacks
- `SLACK_OVERRIDE_CHANNEL` — When set, ALL Slack posts go to this channel ID (use during testing to avoid sending to real customers; locally this is #support-highlight-tests). Button clicks on those messages still go to production (see `/api/slack/actions`)
- `LANGGRAPH_API_URL` — Set to `http://localhost:8000` for local dev so the schedule CRUD endpoints can reach the LangGraph cron API. Leave unset in LSD — the SDK uses ASGI in-process transport automatically.
- `DASHBOARD_URL` — Frontend URL linked from the "View Full Report" button in Slack messages
- `GOOGLE_SERVICE_ACCOUNT_JSON` — JSON string of the Google service account used by `slides_client.py` for Drive + Slides API access
- `BIGQUERY_SERVICE_ACCOUNT_JSON` / `GOOGLE_BIGQUERY_SERVICE_ACCOUNT_JSON` — JSON string of the service account for BigQuery access (falls back to ADC if absent)
- `QBR_SHARED_DRIVE_ID` — ID of the Shared Drive where QBR decks and chart cache files are stored; if absent, uses My Drive
- `QBR_TEMPLATE_ID` — Override the production template presentation ID (useful for testing with a test template)

## Architecture

### Authentication

Google OAuth login flow (restricted to `@langchain.dev` Google Workspace accounts):
1. User clicks "Sign in with Google" on `/login`
2. Frontend calls `GET /api/auth/google/start` → backend generates CSRF state token, returns Google OAuth URL with `hd=langchain.dev`
3. User is redirected to Google; non-LangChain accounts are blocked at the Google account picker level
4. Google redirects to `/auth/google/callback?code=...&state=...`
5. Callback page POSTs `{code, state}` to `POST /api/auth/google/callback`
6. Backend verifies CSRF state, exchanges code for ID token, validates `hd=langchain.dev` and `@langchain.dev` email domain, checks active Pylon membership
7. Session token created (8-hour TTL), set as `HttpOnly; Secure; SameSite=Lax` cookie (`psh_session`)
8. The Next.js proxy (`src/proxy.ts`) redirects unauthenticated requests to `/login`; `/auth/google/callback` and `/api/auth/*` are bypassed

Sessions, OTPs, rate-limit counters, and OAuth CSRF state tokens live in the LangGraph Platform Store (Postgres-backed, shared across all API server replicas — see `_lg_client()` in `auth.py`), not in process memory, so they survive backend restarts and stay consistent when LSD autoscales to multiple replicas. State tokens expire in 10 minutes and are single-use.

### Backend (`backend/`)

**`main.py`** — FastAPI app. All routes except `/api/auth/*` require authentication via `Depends(require_auth)`.

Auth routes (unauthenticated):
- `GET /api/auth/google/start` — returns `{url}` Google OAuth URL with CSRF state token embedded
- `POST /api/auth/google/callback` — body `{code, state}`, verifies state, exchanges code, validates domain + Pylon membership, sets `psh_session` cookie
- `POST /api/auth/logout` — revokes session, clears cookie

Protected routes:
- `GET /api/tiers` — available support tiers in priority order (Premium, Standard, Base; derived from current customers cache)
- `GET /api/accounts?tier=Premium` — sorted list of accounts for the given tier (defaults to Premium); grouped accounts are replaced by their group entry (`{id: "grp_…", name, members: [{id, name}]}`), listed under every tier any member is in
- `GET /api/account-groups` / `GET /api/account-groups/candidates` / `POST /api/account-groups` (body `{name, member_ids}`, 2–10 current-customer accounts not already grouped) / `PATCH /api/account-groups/{group_id}` (partial body `{member_colors?: {member_id: slot 1–8}, member_labels?: {member_id: label ≤40 chars, "" = reset}}`; any colour combination allowed) / `DELETE /api/account-groups/{group_id}` (ungroup; 409 while any schedule targets the group) — see `account_groups.py`
- `GET /api/accounts/{id}/data?account_name=...&period=` — metrics + open issues, 5-minute in-memory TTL cache. `period` is one of `ACCOUNT_PERIODS`: `VALID_PERIODS` (`7d`/`1m`/`3m`/`6m`/`1y`) plus `all` (no start date; the trend is monthly from the account's first ticket). The account routes, exports and Slack buttons accept `all`; the team dashboard (org-wide searches) and schedules stay on `VALID_PERIODS`. Slack shows the latest `_SLACK_TREND_MAX_ROWS` (36) rows of a longer trend, since it rejects section text over 3000 characters. Payloads carry `version` (`_PAYLOAD_VERSION`); bump it whenever the payload or normalised-issue shape changes so cached payloads (memory + 8h disk) are rebuilt instead of served stale. Each issue's `tags` is a single category breadcrumb from `_category_path`: the Pylon category label (split on " - ") plus the free-text `category_component` path (e.g. `agent_builder/inbox/notifications`, no Pylon labels) humanised segment by segment, old names mapped via `_RENAMED` ("Agent Builder" → "Fleet"), and segments repeating the path dropped → `["Fleet", "Inbox", "Notifications"]`
- `GET` / `PATCH /api/accounts/{id}/settings` — per-account dashboard settings `{show_linked_ids: bool (default false), flag_duplicates: bool (default true), show_business_priority: bool (default false)}`, shown as sidebar switches. Stored in the LangGraph Store (`account_settings.py`, namespace `psh_account_settings`, keyed by Pylon account id or group id), so turning it on in the sidebar keeps it on for that account, for everyone. 404 for unknown accounts
- **Linked ticket IDs**: normalised `external_issues[]` carry `display_id` from `_external_display_id` — Linear's Pylon `external_id` is a UUID, so the key (`LSO-4456`) is parsed from the link; GitHub `owner/repo/123` → `repo#123`. Exports take their own opt-in flag, off by default and independent of the sidebar setting: `/report?linked_ids=true`, `show_linked_ids` on the email/Slack/schedule bodies (stored in the cron payload; older schedules without it = off). For Slack, the flag rides in the interactive button value (`"linked": true`) so the "Current Open Issues" list (and "Show Next") includes `:link: \`ID\``. In exports/shares the IDs are plain text with no source name and no links (customers can't open our Linear/GitHub); only the internal dashboard links them. UI: sidebar switch, the `ExportOptions` checkboxes in DownloadMenu/ShareButton/ScheduleModal, CSV "Linked tickets" column
- **Business priority**: the customer-set Pylon custom field `business_priority` (`urgent`/`high`/`medium`/`low`; most tickets carry the form default "medium"), normalised onto each issue as `business_priority` (`""` when unset or unknown). Shown alongside, never instead of, our priority: a badge "Business: High" in the same colours as the Sev badge for the matching level (Urgent = Sev 1 red, High = Sev 2 orange, Medium = Sev 3 yellow, Low = Sev 4 slate); while it's shown it leads everywhere (dashboard badges: Business, Support, state; PDF/email column: Business, Support, state; Slack line: Business first) and our badge reads "Support: Sev 3" (`report.SUPPORT_PRIORITY_PREFIX`; Slack too, and the CSV's Priority column becomes "Support priority"). The Priority Breakdown also switches to a Business Priority breakdown (payload `business_priority_breakdown` from `report.business_priority_breakdown`: open tickets Urgent → Low, then "Not set") in the dashboard card, PDF/email, Slack and CSV. With it off everything is unchanged (`report.BUSINESS_PRIORITY_LABELS` / `_business_priority_colors`, frontend `BUSINESS_PRIORITY_LABELS` in `lib/api.ts`). Sorting by `business_priority` puts unset last and breaks ties by our priority (`report._sort_issues`, `sortIssues` in the page). Dashboard: sidebar switch (per-account `show_business_priority`); while it's on, "Sort: Business Priority" is offered and selected (on toggle and whenever the account opens), and turning it off returns the sort to Priority. Exports/shares/schedules: a "Business priority" option (`ExportOptions.businessPriority`), pre-ticked when the account's switch is on (`useExportOptions`): `/report?business_priority=true`, `show_business_priority` on the email/Slack/schedule bodies (cron payload; absent = off), `"bizprio": true` in Slack button values. An export never sorts by business priority unless it shows it (`report.export_sort`; the CSV re-sorts client-side); Slack and scheduled emails sort by it whenever it's shown, and each Slack ticket line leads with it, using the circle emoji for its level (":red_circle: Business: Urgent · :white_circle: Support: Sev 4 · …"); the attachment colour bar stays our Sev. CSV adds a "Business priority" column
- **Possible duplicates** (`duplicates.py`): `GET /api/accounts/{id}/duplicates?model=` → `{groups: [{id, tickets, reasons: [{kind: link|ai|manual, text, tickets}]}], dismissed: [{id, tickets, by, at}], ai_status: done|pending|failed}`; `POST .../duplicates/analyze {model}` runs the AI pass; `POST .../duplicates/dismiss {tickets}`, `.../restore {dismissal_id}`, `.../mark {tickets: [a, b]}`. Groups are connected components over edges from (a) tickets sharing a linked Linear/GitHub issue (keyed on source + `external_id`, so links whose readable `display_id` can't be parsed still group) — always flagged, (b) one LLM call over each open ticket's title, category breadcrumb and cached summary (cached on disk per model under `dup:{account_id}:{model}`, keyed by a hash of model + that text, so it reruns only when tickets/summaries change; one run per account at a time; model output restricted to the account's open ticket numbers), (c) manual marks. The AI call runs at temperature 0 (that call only; models listed in `llm._NO_TEMPERATURE` (Sonnet 5, Opus 5.5, Fable 5.1, GPT-6), which reject a temperature, run at their default via `llm.supports_temperature`; any other model that rejects it retries at its default and is remembered per process in `duplicates._NO_TEMPERATURE`), and AI groups are sticky: each successful run is merged into `ai_memory` in the account's duplicates state (same ticket set → reason updated, closed tickets pruned), and `build()` keeps remembered groups a later run doesn't repeat unless dismissed — so groups don't flicker when summaries are reworded. A run is only remembered when every ticket had a cached summary, and the frontend only triggers `analyze` once the *selected* account's summary pipeline has finished (`summariesDoneFor`), so passes over incomplete input can't become sticky; duplicates calls use the model those summaries were made with (`dupesModel`), since switching model doesn't re-run the summaries. `_duplicates_response` loads the cache file once per request (`cache.snapshot()`). AI reasons are one plain sentence of 15 words at most (dashes replaced via `text_style.replace_dashes`), the prompt is part of the AI cache key so editing it reruns the AI once, and an AI reason is dropped when a link or manual reason covers exactly the same tickets (no pair listed twice). Each reason carries the `tickets` it covers; in 3+ ticket groups a reason covering only some of them is prefixed with those tickets ("#23951 + #26255 · …") in the dashboard and exports. Dismissals are stored per ticket pair and drop link/AI edges between those tickets (a new ticket matching them brings the group back); manual marks ignore dismissals. A dismissal keeps the manual marks it removed so Restore puts them back. All state changes go through `duplicates._updating` (per-account lock + re-read). `GET …/duplicates?stale=true` serves the latest saved AI result without running the AI (used by the CSV export). Manual marks + dismissals live in the LangGraph Store (`psh_duplicates`, per account id). All mutations validate tickets are the account's current open tickets. The frontend loads groups with the account data and triggers `analyze` once the ticket-summary pipeline has settled; groups render as one dashed container (`DuplicateGroupCard`) at the first visible member's position, with a "Possible duplicates" toggle in the ticket toolbar, "N dismissed" restore popover (`DismissedDuplicates`) and a hover "Mark as duplicate…" action on `TicketCard`. Only when the account's `flag_duplicates` setting is on (off = no duplicate fetch/AI pass, plain ticket list, no mark action). Exports/shares have their own opt-in (off by default, independent of the sidebar setting): `/report?duplicates=true`, `show_duplicates` on the email/Slack/schedule bodies (Slack carries `"dupes": true` in the button value). `_export_duplicates` computes groups from the latest cached AI result even if tickets/summaries changed since (`allow_stale`), so downloads don't block ~30-60s on a fresh LLM pass while summaries settle; it only runs the AI when the account has never been analysed and `_export_duplicate_groups` returns reasons as `{tickets, text}` (tickets only for partial coverage; `report._render_duplicate_reasons` shows them as a non-wrapping left column) and rewrites them for customers — link reasons become "Linked to the same engineering ticket" (ID only when linked IDs are also on), manual ones "Marked as duplicates by our support team" (no staff emails). PDF/email render a tinted "POSSIBLE DUPLICATES" header row + members with a blue left edge at the first member's position; Slack reorders so group members are adjacent (pages are fixed slices of that order, recomputed per "Show Next" click — consistent unless the AI result changes between clicks) and adds "Possible duplicate of #…"; CSV adds a "Possible duplicate of" column. The export option checkboxes live in `components/ExportOptions.tsx` (`ExportOptions` {linkedIds, duplicates, businessPriority} passed through DownloadMenu/ShareButton/ScheduleModal; `useExportOptions` pre-ticks businessPriority from the account setting)
- `GET /api/accounts/{id}/cached-ticket-summaries?model=...` — per-ticket AI summaries from disk cache, keyed by ticket number; `model` query param ensures summaries are read from the correct model-specific cache entries
- `GET /api/models` — list of LLM models available through the LangSmith Gateway; each entry has `{id, label, provider, model}`
- `POST /api/accounts/{id}/summary` — body `{account_name, model, period, force}`, streams SSE keepalive pings while the LLM generates, sends final `result` event
- `GET /api/accounts/{id}/report?account_name=...&period=&sort_by=&sort_order=&sections=...` — self-contained HTML report (viewable in a browser; same template as the email); `sections` is a repeated query param (e.g. `&sections=key_metrics&sections=open_issues`), omit for all sections
- `GET /api/accounts/{id}/report-data` — same query params and data as `/report`, as JSON (`report.build_report_model`) for the dashboard's downloadable PDF, plus `banner`: `REPORT_BANNER_URL` fetched server-side as a data URI (https PNG/JPEG only, ≤2 MB, no redirects, cached 1h) because the browser can't fetch it cross-origin
- `POST /api/accounts/{id}/email-report` — body `{email, account_name, period, sort_by, sort_order, sections?}`, generates and emails report via SMTP; `sections` is an optional list of section IDs to include (omit for all)
- `GET /api/accounts/{id}/slack-channel` — returns `{channel_id, channel_name, override, available_channels}` for the Slack channel picker in the UI
- `POST /api/accounts/{id}/slack-report` — body `{account_name, period, channel_id?, sections?}`, posts Block Kit metrics to Slack; `channel_id` overrides the account default; `sections` filters which blocks are included; redirected to `SLACK_OVERRIDE_CHANNEL` env var when set
- `POST /api/slack/actions` — Slack interactive callback endpoint; handles `psh_post_summary`, `psh_post_issues`, `psh_post_issues_more` button actions; verifies HMAC-SHA256 signature. If the button's account no longer exists (an ungrouped `grp_` id, or no longer a current customer) it replies with a warning instead of an empty "Open Issues (0)" list. Slack sends every button click to the app's single interactivity URL (production), so buttons on messages posted by a local server are handled by production, which doesn't know local group ids
- `GET /api/schedules?account_id=` — list all (or account-filtered) LangGraph Platform cron jobs for the `report_dispatcher` graph; looks up the `report_dispatcher` assistant UUID via `client.assistants.search` before querying crons (UUID required by SDK)
- `POST /api/schedules` — body `{account_id, account_name, label, destination_type, channel_id?, email_addresses?, qbr_notify_type?, qbr_notify_channel_id?, qbr_notify_emails?, qbr_template_type?, sections?, period, model, frequency, weekday, nth, month_in_quarter, hour_local, timezone}`; `model` is the selected LLM model ID (stored in the cron payload so scheduled runs use the same model); `destination_type` is `"slack" | "email" | "qbr"` (Literal); QBR schedules ignore `sections`/`period` and require `qbr_notify_type` (`"slack"` or `"email"`), `qbr_notify_channel_id` (Slack), or `qbr_notify_emails` (email, must be `@langchain.dev`); `qbr_template_type` is `"full_deck"` (default) or `"support_highlights"` — selects which Google Slides template to use; all other fields Pydantic-validated; timezone passed natively to `crons.create(timezone=)`; `created_by` is the authenticated user's email, stored in the cron payload
- `DELETE /api/schedules/{cron_id}` — delete a scheduled report by LangGraph cron ID
- `POST /api/accounts/{id}/qbr-slides` — body `{account_name, template_type?, model?}`; streams SSE progress events while generating a QBR Google Slides deck; `template_type` is `"full_deck"` (default) or `"support_highlights"` — selects the template and skips BigQuery chart steps for `support_highlights`; `model` is the selected LLM model ID for AI insights and roadmap selection; fetches the last 4 months of roadmap items from Google Drive, deduplicates by title (latest month wins), uses the selected model to select the 3 most relevant items matching the account's open feature requests, inserts them into a template slide deck, saves the result to disk cache, and sends a final `result` event with `{url, month, month_label}`; also generates BigQuery-powered charts (commit usage with KPI tiles, usage composites, maturity radar, Academy sign-ups table) and inserts them into the deck (full deck only)
- `GET /api/accounts/{id}/qbr-slides/history` — returns last 6 months as `[{month, month_label, is_current, slide}]`; `slide` is `{url, pres_id, created_at, month_label}` or null; newest first

**`auth.py`** — Session management and OTP fallback auth. `generate_otp`, `verify_otp` handle the email OTP flow (used when Google OAuth is unavailable). `create_session`, `validate_session`, `revoke_session`, `is_rate_limited` manage the shared session store used by both auth paths.

**`account_groups.py`** — Account groups: several Pylon accounts (e.g. Orange Group + Orange Business) shown as one dashboard account with a synthetic `grp_<hex>` ID. Stored in the LangGraph Platform Store (namespace `psh_account_groups`, via `lg_store.py`, 30s in-process cache; `create_group` re-checks member/name clashes and `update_members` re-reads, both under a lock, before writing). `describe_members` is the single place member display rules (colour slot, custom vs default label) are resolved, for the API (`main._format_group`) and exports (`member_labels`). `pylon_client.search_issues_for_account`, `get_csat_responses_for_account` and `get_account` accept a group ID and expand it via `member_ids()` (issue searches run per member, merged, deduped and re-sorted newest first; an unknown `grp_` ID forces a fresh Store read before being treated as empty), so every account-scoped route, schedule and QBR works on groups unchanged. `get_account` returns a synthetic account: union of member Slack channels (first member's primary stays primary) and `custom_fields` from the first member with a Metronome ID. Ungrouping deletes the group; the member accounts reappear on their own, and group-keyed caches/QBR history are simply orphaned. Frontend: "Manage account groups" in the `AccountPicker` dropdown opens `AccountGroupsModal`. Normalised issues carry their own `account_id`; in a group view, `lib/accountLabels.memberLabels` combines each member's label (custom `label`, else the backend-derived `default_label` from `account_groups.default_member_labels` — shared leading words stripped, e.g. "Group"/"Business"; the only implementation) with a dot colour, shown as a pill on each `TicketCard` and as account filter chips. Dot colours are slots into the `--member-1..8` palette in `globals.css` (dataviz categorical palette; light values darkened to >= 3:1 on the pill surface), chosen per member in the Account Groups menu (stored as `member_colors`, default = slot order). Any combination is allowed, including similar or repeated colours — that's left to the user. Labels are editable per member in the Account Groups menu (stored as `member_label_overrides`; saving the default or an empty value clears the override so it keeps tracking the derived default); members in API responses carry `label` = the override or null. Exports carry the labels too (user-supplied text: escaped via `_e()` in HTML and `_slack_escape()` in Slack mrkdwn): `main._member_labels(account_id)` (`account_groups.member_labels`, looked up at render time so colour changes apply immediately; call it via `asyncio.to_thread` — it does a blocking Store request to this same server) feeds `generate_report_html(member_labels=…)` for PDF/email (coloured `&#9679;` + label, light-mode hex from `account_groups.MEMBER_COLOR_HEX`) and `_build_issues_blocks(member_labels=…)` for Slack (bold label prefix, text only); the CSV adds an Account column (full name). Pylon `logo_url`s were deliberately not used: sibling accounts usually share branding and the logos are illegible at badge size.

**`pylon_client.py`** — Pylon REST API client. Shared `httpx.Client`, `_get`/`_post`/`_patch` helpers with 429 retry, in-memory TTL cache. Key functions:
- `get_current_customers(force_refresh)` — merges two paginated POST /accounts/search queries filtered to the Account Hierarchy Relationship Status field (`DAT_Relationship_Status__c`) = "Current Customer" or "Expired Contract - Renewal Pending" (`_RELATIONSHIP_STATUS_VALUES`), de-duplicated by account id; disk-cached for 1 hour; single source of truth for all tier/account derivation. Uses the hierarchy rollup field rather than the plain per-account `Relationship_Status__c` so a subsidiary account inherits its parent's status when its own record is out of sync. The second (renewal-pending) query is best-effort — if it fails, `get_current_customers` logs a warning and falls back to just the "Current Customer" results rather than failing the whole call
- `get_available_tiers()` — Support Tier values across all current customers, in `_VALID_TIERS` priority order (`Premium`/`Standard`/`Base`)
- `get_accounts_by_tier(tier)` — current customers filtered to the given tier (derived from cache, no extra API calls)
- `get_premium_accounts()` — backward-compatible wrapper for `get_accounts_by_tier("Premium")`
- `get_team_members()` — GET /users, cached 2 minutes, used for auth eligibility check
- `get_account(account_id)` — looks up a single account from the current customers disk cache (no network request)
- `get_slack_channel_id(account)` — extracts primary Slack channel ID from account's `channels` array
- `search_issues_for_account(account_id, ...)` — POST /issues/search with account filter, auto-paginates
- `make_date_range(period)` — returns (created_after, created_before) for the given period string; `created_after` is `None` for `all`
- `attach_requester_names(issues)` — Pylon issues only carry `requester: {id}`; resolves names via `GET /contacts/{id}` (falling back to the `/users` team list for staff-raised tickets), 4 parallel lookups, disk-cached in `.cache/contacts.json` for 7 days, and sets `issue["requester_name"]` in place (name only, never email). Called off the event loop from `main._fetch_raw_data` and the report dispatcher; normalised issues carry `requester_name`, shown as "Created … by NAME" on ticket cards, "Raised by" in PDF/email, 👤 in Slack, and a CSV Requester column
- **Custom fields**: Pylon returns `custom_fields` as a dict keyed by slug, e.g. `{"account.salesforce.DAT_Support_Tier__c": {"value": "Premium"}}`. Use `_get_custom_field(account, slug)` for safe extraction.

**`slack_client.py`** — Slack API client. `post_message` posts Block Kit + legacy attachment messages via `chat.postMessage`. `get_channels` lists internal channels the bot can post to (filters Slack Connect and external-prefixed channels). `get_channel_name` resolves a channel ID to its name via `conversations.info`, with in-process caching. `get_bot_name` calls `auth.test` to return the bot's workspace username (used in "not in channel" error messages).

`ALL_SECTIONS = frozenset({"key_metrics", "ticket_trend", "breakdowns", "account_summary", "open_issues"})` is the canonical set of section IDs used by both Slack and email. `_build_metrics_blocks` accepts `sections: set[str] | None` and conditionally includes each block group; the "More Details" heading becomes "Details" when no metric/trend/breakdown blocks precede the action buttons.

**`metrics.py`** — Pure-Python metric computation. Uses calendar arithmetic (not `timedelta(days=30)`) for monthly bucketing to correctly handle February and short months.
- `compute_period_metrics(issues, period)` — bucketed ticket counts (daily for `7d`/`1m`, monthly otherwise; `all` starts at the oldest issue's month)
- `compute_avg_response_time(issues)` — hours to first response for closed tickets
- `get_priority_breakdown(issues)` / `get_state_breakdown(issues)` / `get_disposition_breakdown(issues)`

**`summary_agent.py`** — AI summary generation via `deepagents`. `generate_account_summary(...)` formats metrics as compact text and runs the agent. `_format_metrics` works out the trend totals and closed % in Python (models add up the table wrong) and labels each row's columns "Closed since" / "Still open", since a month's closed count is the tickets raised that month that are now closed; the prompt tells the model to use only numbers from the data and never compute its own. The account summary is customer-facing: two short plain-English paragraphs (150 words at most), warm and leaning positive without sugar-coating real problems (long-open Sev 1/2 bugs are named plainly with what we are doing about them), never blaming the customer, speaking to the customer as "you" (they raise tickets; LangChain closes them and owns the response time), themes rather than ticket lists, no bullets or headers. `_tidy_summary` enforces what models sometimes ignore: it strips preambles and dividers and replaces em/en dashes (`text_style.replace_dashes`, shared with duplicate reasons). When you change `SUMMARY_SYSTEM_PROMPT`, bump `cache.ACCOUNT_SUMMARY_VERSION` so cached summaries regenerate. `make_summarise_tickets_tool(open_issues, force, account_name)` returns a tool that generates and caches per-ticket summaries in parallel, passing the account name through to the prompt. `generate_qbr_insights(...)` generates `observations` and `opportunities` bullets for the Enterprise Support slide. `generate_usage_insights(...)` generates per-slide summaries, observations, and opportunities for the 3 LangSmith Usage slides (22-24) plus an Engagement Scorecard rollup, all in a single Claude Haiku call so everything stays aligned: slide 22 (commit usage — contract pacing, % commit used), slide 23 (tracing — traces, agent runs, page views, evaluator totals), slide 24 (feature adoption — experiments, Prompt Hub, datasets, evaluator rules by type). Returns `commit_summary`/`tracing_summary`/`feature_summary` (one-sentence per-slide headlines), `usage_summary` (rollup sentence for the Engagement Scorecard, synthesising all 3), and `commit_observations/opportunities`, `tracing_observations/opportunities`, `feature_observations/opportunities` (bullet lists).

**`report.py`** — Self-contained HTML report generator. `generate_report_html(..., is_email=False, banner_url=None, logo_url=None, sections=None)`:
- `is_email=True`: email-safe layout (table-based, no SVG/CSS grid/flex), banner + footer, metric cards 2x2, breakdowns stacked
- `is_email=False`: browser/PDF layout with full CSS, banner inside max-width container
- `sections`: optional `set[str]` of section IDs to include — `key_metrics`, `ticket_trend`, `breakdowns`, `account_summary`, `open_issues`; `None` means all sections
- Priority/state badge colours (`_PRIORITY_COLORS`, `_STATE_COLORS`: bg, text, border) mirror the dashboard's light-mode `--badge-*` tokens in `frontend/src/app/globals.css` as literal hex (email clients don't support CSS variables) — update both together
- `show_business_priority`: adds the business priority badge (between the Sev and state badges); with it off the output is byte-identical to before the option existed
- `build_report_model(...)`: the same report as plain data for the client-side PDF (sections not requested are omitted). It shares `_metric_cards`, `_breakdown_sections` and `_ticket_layout` (ticket order and possible-duplicate grouping) with the HTML renderer, so the two can't drift on content; a new field or section needs adding to both the HTML and `frontend/src/components/reportPdf/`
- `trend_labels(monthly)`: ticket trend row labels for the HTML/email table, the PDF model and Slack. Daily buckets keep the day ("Dec 6"), monthly ones show the month ("Dec"), with the year ("Dec '25") once the series runs past 12 months

**`ticket_summarizer.py`** — Per-ticket AI output via Claude Haiku. `summarize_ticket(title, body_html, messages, state, account_name)` returns structured `"Summary: ...\nNext steps: ..."` text. State labels are context-aware: `waiting_on_customer` tells the model LangChain has responded and is waiting; `waiting_on_you` means LangChain needs to act; `on_hold` means an internal LangChain team (Engineering/Product) is holding it. `parse_ticket_output(text)` parses the two-line output; old plain-text cache entries fall back to displaying as `next_steps`.

**`cache.py`** — JSON file cache (`.cache/analysis_cache.json`). Writers are serialised by a lock and write atomically (temp file + `os.replace`), so a reader never sees a half-written file; `get_ticket_summaries` does a bulk lookup with one file load (used by `main._read_cached_summaries`, the single cached-summary reader for routes, Slack and the dispatcher). Per-ticket summaries keyed by `sha256(issue_id:latest_message_time)`; account summaries keyed by `as:{account_id}:{period}` (entries from an older `ACCOUNT_SUMMARY_VERSION` count as a miss); QBR slide records keyed by `qbr:{account_id}:{YYYY-MM}` (no expiry — permanent).

**`roadmap_client.py`** — Google Slides roadmap parser. `extract_roadmap_items(slides_service, pres_id, month)` parses a roadmap presentation into a list of `{title, description, month, image_url}` items. Handles two multi-feature slide patterns: Pattern A (next text fragment starts with `:`), Pattern B (bullet ends with `:`). Single-feature title extraction joins fragments with `": "`, strips trailing colons, limits to 45 chars. `select_roadmap_items(items, open_issues, account_name, today)` uses Claude Haiku to pick the 3 most relevant items; tags items UPCOMING/DELIVERED relative to `today` and prioritises delivered items that match open feature requests.

**`bigquery_client.py`** — BigQuery client for QBR chart data and maturity scorecard. `fetch_chart_data(metronome_id)` runs 7 queries and returns a dict with these keys (all empty list/dict on failure, never raises):
- `"monthly_usage"` — monthly trace/agent run counts (last 12 months); for SH customers overlays the latest month with `stg_postgres__usage_snapshots` values for experiments/prompt_commits/prompt_pulls/datasets
- `"cumulative_usage"` — daily running totals within the active contract period
- `"page_views"` — monthly LangSmith page view counts (last 12 months)
- `"evaluator_usage"` — monthly evaluator rule counts by category (last 12 months)
- `"contract_metrics"` — single-row dict: `contract_end_date`, `pct_into_contract`, `pct_commit_used` from `dim__contracts WHERE is_active_contract=TRUE`; powers the 4 KPI tiles on slide 22
- `"enablement_stats"` — single-row dict: `academy_enrolled` (distinct contacts with Salesforce Academy Enrollment touchpoints), `billable_seats` (max from `fct__organization_usage_daily` last 30 days), `est_engineering_headcount` (ZoomInfo or `employees × 0.22`); `billable_seats` is the correct denominator — `est_engineering_headcount` can be 20,000+ for large enterprises
- `"sign_ups_by_course"` — list of `{course_name, sign_ups}` dicts from Salesforce Academy Enrollment touchpoints grouped by `source_detail`, ordered by sign_ups DESC

`fetch_maturity_data(metronome_id)` returns maturity dimension scores for the radar chart. `_param(name, value)` is a local helper for parameterised BQ queries. `_rows_to_dicts(rows)` converts BQ Row objects to plain dicts, serialising `date`/`datetime` to ISO strings.

**Gotcha — schema drift breaks chart insertion silently:** the `monthly_usage`/`cumulative_usage` queries read `fct__organization_usage_daily.billable_lsd_runs`/`actual_lsd_runs` (renamed from `billable_agent_runs`/`actual_agent_runs` upstream — the Python-side field names keep the old `*_agent_runs` aliases so no downstream code needed to change). If a BQ query fails, `fetch_chart_data` catches the exception and returns an empty list for that key rather than raising — and `build_commit_usage_from_bq`/`create_usage_composite_from_bq` both return empty bytes when their source rows are empty, which makes `main.py` skip the chart-insertion call entirely (`if commit_bytes: ...`). The net effect: the slide's chart silently never updates (stuck on whatever was last successfully inserted) while AI-generated text from unrelated queries like `contract_metrics` keeps updating fine — easy to mistake for a text/chart sync bug rather than a broken upstream column reference. Check `logs/backend.log` for `fetch_chart_data: ... query failed` warnings when a chart looks frozen.

**`hex_client.py`** — Chart image generation (direct BigQuery path; Hex API path kept for `check_hex_cells.py` validation utility). Key functions:
- `create_usage_composite_from_bq(chart_data)` — renders a 2×2 composite of monthly trace/agent/page-view/evaluator bar charts from BQ data
- `create_feature_usage_composite_from_bq(chart_data)` — renders a 3+2 composite of feature usage bar charts (experiments, prompt commits/pulls, datasets, evaluator rules); the evaluator rules chart is rendered as a **stacked bar chart** when there are multiple series
- `build_commit_usage_from_bq(chart_data)` — renders the commit usage line chart with 4 KPI tiles above it (Contract End Date, % into Contract Period, % Commit Used, Total Traces) using a 2-row GridSpec; tiles are populated from `chart_data["contract_metrics"]`; total traces from the last row of `chart_data["cumulative_usage"]`
- `generate_maturity_radar_from_bq(maturity_data, customer_name)` — renders the Agent Engineering Maturity radar chart from BQ data
- `generate_maturity_bar_from_bq(maturity_data, customer_name)` — renders a horizontal bar chart per dimension (used when radar rendering is requested as the bar view)
- `build_sign_ups_table_from_bq(rows)` — renders a dark-themed matplotlib table of Academy sign-ups by course; caps at top 5 rows; column header is `"Top 5 Courses"` when more than 5 courses exist, `"Course"` otherwise
- `fetch_chart_images(metronome_id, static_ids)` — triggers a Hex notebook run and downloads cell images; utility for `check_hex_cells.py` only
- All chart functions use the dark theme: BG=`#0c0d1a`, CARD=`#161729`, TEXT=`#e2e8f0`, MUTED=`#94a3b8`, BORDER=`#2d3148`

**`slides_client.py`** — Google Slides deck builder. `create_slide_deck(account_name, slide14, slide15, quarter_label, month_label)` copies the template presentation into the customer's Drive folder and applies text replacements. All template substitutions use `{placeholder}` tokens (not literal sentence matching) so wording changes in the template don't silently break replacement. Key replacements in `_build_requests`:
- Enterprise Support slide: `{sev1 status}`, `{{OBSERVATIONS}}`, `{{OPPORTUNITIES}}` (waiting-on-LangChain count, Sev 2-4 breakdown, and in-progress feature request count have no template placeholder in the current deck and aren't computed — that info is shown independently via `priority_breakdown`/`state_breakdown` in Slack and email/PDF reports)
- Product Feedback slide: `{{FEATURE_REQUEST_LIST}}`, `{feature request summary}`
- Enablement & Training slide (slide 26): `{enablement stat}` → real enrolled/seats fraction (or just enrolled count for self-hosted with `billable_seats=0`); `{enablement pct}` → real pct, or `"{total_sign_ups} sign-ups across {num_courses} courses"` fallback when seats is unknown; `{enablement session note}` → `"Instructor-led in-person session for [X] {account_name} professionals"`
- LangSmith Usage slides (22-24) and Engagement Scorecard: `{commit summary}`/`{tracing summary}`/`{feature summary}`/`{usage summary}` plus the `observations`/`opportunities` placeholders documented in the QBR data flow table below
- Global: `[Customer]` / `[CUSTOMER]` → account name (applied last); `[Date]` / `[Customer][date]` used elsewhere in the file for date stamps

**Two-template system**: two Google Slides templates are supported, both stored in the shared Drive `Template` folder:
- `"full_deck"` — `"LangChain QBR Template"`: complete deck with chart slides (maturity radar/bar, commit usage, LangSmith usage, feature usage, enablement, engagement scorecard, etc.)
- `"support_highlights"` — `"LangChain QBR Template - Support Highlights"`: 2-slide deck (Enterprise Support + Product Feedback only)

`TEMPLATE_NAMES` maps the type key to the display name used for Drive lookup. `_TEMPLATE_CONFIGS` maps each hardcoded template presentation ID to its object IDs (shape/image IDs for text boxes, dot rows, roadmap placeholders, chart slide indices). Chart slide indices are `None` in the `support_highlights` config — all chart-insertion functions check for `None` and skip gracefully. `resolve_template_id(template_type)` looks up the presentation ID from the shared Drive `Template` folder by display name, caching the result in `_discovered_template_ids`; falls back to hardcoded IDs if the Drive lookup fails. `_template_ctx` is a `contextvars.ContextVar[str | None]` that holds the resolved presentation ID for the current async request; all functions call `_template_id()` which reads from the context var first, then `QBR_TEMPLATE_ID` env var, then falls back to the production template ID. The context var is set in `_stream()` inside `create_qbr_slides` and in `_do_qbr_generation`, and always reset in `finally`/before return. Run `discover_template_ids.py` against a new template to find the object IDs needed to populate `_TEMPLATE_CONFIGS`.

`add_roadmap_items(pres_id, items)` inserts up to 3 roadmap items using three isolated `batchUpdate` calls (text, image replace with `CENTER_CROP`, white border outline). `add_academy_table(pres_id, customer_folder_id, chart_bytes)` deletes any existing image placeholder on the enablement slide then creates a new image at explicit coordinates (38% from left, 57% from top, 55% wide, 33% tall) so the table is never constrained by a small placeholder element. `_insert_chart_at_slide` is the generic helper used by all other chart-insert functions — it replaces the first image element with `CENTER_INSIDE` if one exists, or creates a new image centred at 60% page size. `share_with_domain(pres_id, domain="langchain.dev")` grants `reader` access to the whole domain — called for all scheduled QBR runs so any `@langchain.dev` team member can open the link.

**`lg_store.py`** — Shared sync LangGraph Store helpers (`get`/`put`/`delete`/`search`, 404-tolerant, per-item `lock`) for `account_groups`, `account_settings` and `duplicates`. Call from worker threads only (`asyncio.to_thread` from async code): the Store is served by this same server, so a blocking call on the event loop deadlocks it.

**`audit.py`** — JSONL audit log (`.cache/audit.jsonl`).

**`report_dispatcher.py`** — LangGraph graph registered as `"report_dispatcher"` in `langgraph.json`. Single node `send_report` that:
1. Evaluates `run_condition` (e.g. `{"type": "nth_weekday_of_month", "n": 1, "weekday": 0}` = first Monday of month) — skips if today doesn't match
2. Fetches fresh Pylon data for the account (Slack/email only; QBR generates its own data)
3. Sends a Slack Block Kit message, HTML email, or generates QBR slides, respecting `destination_type`

For QBR destinations: calls `_do_qbr_generation(account_id, account_name, template_type)` from `main.py` — `template_type` comes from `state["qbr_template_type"]` (defaults `"full_deck"` for existing schedules without the field). Runs the full pipeline (Pylon fetch, AI insights, slide deck, roadmap, metrics chart, domain share, cache), skipping BigQuery chart steps for `"support_highlights"`. Then sends a Slack notification or styled HTML email with the slide URL to the configured `qbr_notify_*` channel/addresses. The domain share grants any `@langchain.dev` account reader access via `slides_client.share_with_domain`.

`_should_run(condition)` supports three condition types; `n=-1` means "last" in all cases:
- `nth_weekday_of_month` — monthly; fires on the nth occurrence of the given weekday in the current month
- `nth_weekday_of_month_in_quarter` — quarterly; fires on the nth weekday of a specific month within the quarter (`month_in_quarter` 1–3); current primary quarterly type
- `nth_weekday_of_quarter` — legacy quarterly type (counts weekdays through the entire quarter); kept for backwards compatibility with older schedules

Cron expressions fire every week on the given weekday (e.g. `0 9 * * 1` = Mondays at 09:00 in the cron's timezone); the run_condition filters to the correct occurrence. Imports `_build_metrics_blocks`, `_build_payload`, and other helpers directly from `main.py` — safe because `main.py` never imports from `report_dispatcher.py`.

**Scheduling architecture**: cron jobs are stored in LangGraph Platform's Postgres database (not in the app), so they persist across redeployments. `_lg_client()` defaults to `http://localhost:8000` (override with `LANGGRAPH_API_URL`); `url=None` in-process ASGI transport only works from inside a graph node, not from a FastAPI HTTP handler. Timezone is passed natively to `crons.create(timezone=)` — the platform adjusts for DST and sub-hour offsets (e.g. IST +5:30) automatically, so the cron expression always uses the local hour. Weekday conversion: Python weekday 0=Mon → cron weekday 1=Mon (formula: `cron_wd = (python_wd + 1) % 7`). Reverse: `python_wd = (cron_wd - 1) % 7`.

### Frontend (`frontend/`)

Next.js 16 app (Turbopack for `next dev` and `next build`) with Tailwind CSS. All `/api/*` requests are proxied to the backend via a catch-all route handler. `next dev` writes to `.next/dev`, so a local `next build` can run alongside it.

**`src/proxy.ts`** — Next 16's replacement for `middleware.ts` (the exported function is `proxy`; always the Node.js runtime). Redirects to `/login?return=<path>` if `psh_session` cookie is absent. Skips `/login`, `/auth/google/callback`, `/api/auth/*`, `/api/slack/*`, `/_next/*`.

**`src/app/login/page.tsx`** — Google OAuth button (primary). Clicking "or sign in with email" hides the Google button and reveals the OTP flow (email input → 6-digit code). Each OTP step has a "Back to Google sign-in" link. Handles `sent` / `not_authorized` / `rate_limited` states inline.

**`src/app/page.tsx`** — Main dashboard. Loads available tiers on mount; re-fetches accounts when the selected tier changes. Fetches account data on account selection. Manages filtering/sorting client-side. Polls cached ticket summaries every 2s while the summary agent runs. Reads `?account=<slug>` on mount for deep links; updates the URL on every account switch so all views are shareable. Account names are slugified (`toSlug`: lowercase, apostrophes/brackets stripped, non-alphanumeric runs → hyphens). State labels (e.g. "Waiting on Customer") use the actual account name via `getStateLabels(accountName)`. Shows a centered empty state when no account is selected. The model picker lists `llm.AVAILABLE_MODELS` (from `GET /api/models`) and preselects the first entry, which is the default (`anthropic:claude-sonnet-5`).

The **QBR Slides** popover (header button) lazily fetches history on first open and shows the last 6 months filtered to months that have slides plus the current month. A **Full Deck / Support Slides** toggle at the top selects the template (defaults to Full Deck, resets on account change). Each row shows month name, generation date, an Open link (if slides exist), and a Generate/refresh-icon button (current month only). Generate runs immediately using the selected template; the refresh icon shows a custom confirm modal before overwriting. Progress steps are shown inline while generating; the month list is hidden during generation. Switching accounts resets all QBR state. `runQbrGeneration(account, templateType)` is a shared `useCallback` used by both the generate button and the confirm modal. An indicator row at the bottom of the popover shows the count of active QBR schedules (fetched alongside history); tapping "Set up →" (0 schedules) opens the modal directly to a new QBR form; tapping "View →" (N schedules) opens the modal to the list view.

**`src/app/api/[...path]/route.ts`** — Catch-all proxy. Forwards all headers (including `cookie` and `authorization`) to the backend. Injects `x-api-key` for LSD authentication server-side.

**`src/app/api/accounts/[accountId]/summary/route.ts`** — Custom route handler for the summary SSE stream. Buffers the stream and returns plain JSON once the `result` event arrives. Explicitly forwards `cookie` and `authorization` headers (the catch-all does this automatically; this handler has its own header dict).

**`src/components/Sidebar.tsx`** — Fixed left sidebar with LangChain logo, support tier selector, account selector, period selector, refresh button, model selector, and Settings menu (light/dark toggle + sign out). Collapsible.

**`src/components/ScheduleModal.tsx`** — Two-view modal for managing scheduled reports, opened via the "Schedule" button in the page header.
- **List view**: active schedules per account, each card showing label + `[Slack/Email/QBR]` pill, compact schedule description (e.g. "4th Wed of every month at 08:00 PDT · 6 months"), destination, and next run + created-by metadata. QBR cards show dual icons (Presentation + Slack or Mail). Edit (pencil) and delete (trash) actions per card. "Add Schedule" button pinned at the bottom.
- **Form view**: create/edit form with back-arrow navigation. Fields: label (optional), destination toggle (Slack / Email / QBR Slides), report period (hidden for QBR), sections (hidden for QBR), frequency (Weekly/Monthly/Quarterly for Slack/email; Monthly/Quarterly only for QBR, defaulting to Quarterly), occurrence in month (1st–Last), month of quarter (quarterly only), day of week, time + timezone picker.
- **QBR form**: when QBR destination is selected, shows a **Full Deck / Support Slides** template toggle (defaults to Full Deck), a Slack/Email sub-toggle for the notification delivery, then a channel picker or email chip input (placeholder `name@langchain.dev`). Period and Sections fields are hidden. The selected template type is stored as `qbr_template_type` in the cron payload and shown in the list card as e.g. `"Full Deck · Notify: #channel"`.
- **`openToNewQbr` prop**: when `true`, the modal opens directly to the new-schedule form with QBR pre-selected and frequency set to Quarterly.
- **Timezone picker**: 51 IANA timezones ordered west-to-east; UTC at its natural position. Labels show DST-aware abbreviation + offset (e.g. "Los Angeles (PDT · GMT-7)") computed via `Intl.DateTimeFormat` with a `getTzAbbr` lookup table for international zones. `tzShort(tz)` returns just the abbreviation for compact schedule descriptions.
- **Email chip input** (`EmailTagInput`): emails displayed as removable chips; Enter/comma/space (when input contains `@`) commits a chip; paste of comma- or whitespace-separated lists splits automatically; Backspace removes the last chip.
- **Quarterly model**: `month_in_quarter` (1–3) selects which month of the quarter, combined with the standard nth-weekday picker. Produces `nth_weekday_of_month_in_quarter` run conditions.
- On submit success: `setView("list")` returns to list view; edit is implemented as delete + recreate.

**`src/components/SlackIcon.tsx`** — Shared Slack brand mark SVG component (official paths, 270×270 viewBox cropped to 73.6 73.6 122.8 122.8). Used by `ScheduleModal` and `ShareButton`.

**`src/components/ShareButton.tsx`** — Combined share button for Slack and email. Opens a popover with a Slack/Email mode tab, section checkboxes (Key Metrics, Ticket Trend, Breakdowns, Account Summary, Open Issues — all checked by default), a channel picker (Slack, when multiple channels available) or email input, and a send button. Success status clears after 10 seconds; the popover stays open until dismissed by clicking outside.

**`src/components/DownloadMenu.tsx`** — Download popover with PDF/CSV format tabs and section checkboxes (same sections as ShareButton). Account Summary is greyed out and disabled for CSV (not available in that format), with a "Not available in CSV" tooltip on hover. Download button is disabled if no sections are selected. For PDF the popover stays open with "Generating PDF…" (and shows any error) until the file is saved.

**`src/components/reportPdf/`** — The downloadable PDF, built in the browser with `@react-pdf/renderer` (mirrors LangSmith's Insights export in langchainplus): `SupportReportPdfDocument.tsx` (document + sections, `renderReportPdf(model, fontBase)`; the ticket trend is kept whole up to `TREND_ROWS_KEPT_WHOLE` rows and breaks between rows beyond that, since react-pdf lets an unbreakable block taller than a page run off it), `SupportReportPdfTickets.tsx` (tickets and possible-duplicate groups, rows kept whole with `wrap={false}`), `supportReportPdfStyles.ts` (colours match `report.py`). Text uses Inter from `public/fonts/inter` (OFL; the built-in Helvetica only covers Latin-1), linked IDs Courier; fixed footer with page numbers. Loaded with a dynamic import only when a PDF is downloaded.

**`src/lib/api.ts`** — TypeScript fetch functions. All functions check for 401 and redirect to `/login` via `window.location.href`. The `Schedule` interface includes `month_in_quarter`, `hour_local`, `timezone`, `created_by`, `qbr_notify_type`/`qbr_notify_channel_id`/`qbr_notify_emails`, and `qbr_template_type` fields; `destination_type` is `"slack" | "email" | "qbr"`. `createSchedule` handles Pydantic validation errors (which return `detail` as an array) by joining the `msg` fields into a readable string. `QbrSlide`, `QbrHistoryEntry` interfaces and `fetchQbrHistory`, `streamQbrSlides` functions support the QBR slides feature; `streamQbrSlides` accepts an optional `templateType` parameter (`"full_deck"` default) forwarded in the POST body; reads an SSE stream of `progress`/`result`/`error` events.

**`src/lib/downloads.ts`** — `downloadPdf` fetches `/report-data` (same params as `/report`), renders it with `reportPdf` and saves `"{Account} - Support Highlights - {date}.pdf"`; accepts optional `sections?: string[]` appended as repeated query params. `downloadCsv` builds and downloads a CSV blob client-side; accepts optional `sections?: string[]` and conditionally includes each section (KEY METRICS, TICKET TREND, PRIORITY/STATE/DISPOSITION BREAKDOWNS, OPEN TICKETS — Account Summary has no CSV representation and is ignored). `slackReport` and `emailReport` both accept an optional `sections?: string[]` forwarded to the backend.

### QBR slide generation data flow

The `slide14` dict is the primary data carrier for the QBR deck. It is built in `main.py` from multiple sources and passed to `slides_client._build_requests`:

| Key | Source | Used for |
|-----|---------|----------|
| `open_tickets`, `waiting_on_langchain`, `sev1/2/3/4_tickets`, `sev1/2/3/4_since_*` | Pylon API | Enterprise Support slide text |
| `fr_list`, `fr_count`, `delivered_count` | Pylon API + Claude | Product Feedback slide |
| `observations`, `opportunities` | Claude (AI insights) | Enterprise Support slide observations/opportunities bullets |
| `commit_summary` | Claude (AI insights) | Slide 22 (commit usage) headline — `{commit summary}` template placeholder |
| `commit_observations`, `commit_opportunities` | Claude (AI insights) | Slide 22 (commit usage) — `{commit observations}` / `{commit opportunities}` template placeholders |
| `tracing_summary` | Claude (AI insights) | Slide 23 (tracing) headline — `{tracing summary}` template placeholder |
| `tracing_observations`, `tracing_opportunities` | Claude (AI insights) | Slide 23 (tracing) — `{tracing observations}` / `{tracing opportunities}` template placeholders |
| `feature_summary` | Claude (AI insights) | Slide 24 (feature adoption) headline — `{feature summary}` template placeholder |
| `feature_observations`, `feature_opportunities` | Claude (AI insights) | Slide 24 (feature adoption) — `{feature observations}` / `{feature opportunities}` template placeholders |
| `usage_summary` | Claude (AI insights) | LangSmith Engagement Scorecard rollup headline, synthesises commit/tracing/feature summaries — `{usage summary}` template placeholder |
| `academy_enrolled` | BigQuery `enablement_stats` | Enablement & Training slide |
| `billable_seats` | BigQuery `enablement_stats` | Denominator for enrolled % (preferred over `est_engineering_headcount` which can be 20k+ for large enterprises) |
| `est_engineering_headcount` | BigQuery `enablement_stats` | Stored but not used as denominator |
| `total_sign_ups` | Computed in main.py from `sign_ups_by_course` | Fallback text when `billable_seats=0` |
| `num_courses` | Computed in main.py from `sign_ups_by_course` | Fallback text when `billable_seats=0` |

The `sign_ups_by_course` list from BigQuery is rendered by `hex_client.build_sign_ups_table_from_bq` (top 5 courses, dark-themed table) and inserted into slide 26 by `slides_client.add_academy_table`. The academy table function always deletes the template placeholder and creates a fresh image at explicit coordinates (not `replaceImage CENTER_INSIDE`) so its size is never constrained by the original placeholder.

`contract_metrics` from BigQuery powers the 4 KPI tiles rendered by `build_commit_usage_from_bq` at the top of the commit usage chart on slide 22.

## Key Patterns

- **"Open" states**: `new`, `waiting_on_you`, `on_hold`, `waiting_on_customer`
- **Pylon base URL**: `https://api.usepylon.com`
- **Pylon auth**: `Authorization: Bearer {PYLON_API_TOKEN}` header
- **Rate limit handling**: exponential backoff on 429 (`_MAX_RETRIES = 2`, `_RETRY_BACKOFF = 1.0s`)
- **Caching layers**: Pylon client (120s in-memory) → main.py route cache (300s in-memory) → disk cache for AI summaries
- **All persistent data** lives in `.cache/` (gitignored)
- **Design tokens**: LangSmith-inspired dark theme — bg `#09090f`, secondary `#111521`, border `#1b2030`, accent `#006ddd`
- **Email HTML**: fully table-based layout, no SVG/CSS grid/flex — required for Gmail and Outlook compatibility

## File Structure

```
premium-support-highlights/
├── backend/
│   ├── main.py                 # FastAPI app + all routes
│   ├── report_dispatcher.py    # LangGraph graph for scheduled Slack/email reports
│   ├── auth.py                 # OTP + session management
│   ├── pylon_client.py         # Pylon REST API client
│   ├── metrics.py              # Metric computation (pure Python)
│   ├── summary_agent.py        # AI summary + per-ticket tool via deepagents
│   ├── report.py               # HTML report generator (browser + email variants) and the PDF data model
│   ├── roadmap_client.py       # Google Slides roadmap parser + AI item selector
│   ├── slides_client.py        # Google Slides QBR deck builder
│   ├── bigquery_client.py      # BigQuery client for QBR chart data (7 queries)
│   ├── hex_client.py           # Chart image generation (Hex API + direct BQ matplotlib)
│   ├── cache.py                # JSON file cache (ticket summaries, account summaries, QBR slides)
│   ├── audit.py                # JSONL audit log
│   ├── text_style.py           # Clean-up for AI-written customer-facing text (dash replacement)
│   ├── check_models.py         # Utility: test every model in llm.AVAILABLE_MODELS (prompt + tool call)
│   ├── check_hex_cells.py      # Utility: fetch & save Hex chart PNGs for visual validation
│   ├── discover_template_ids.py # Utility: print shape/image object IDs from a QBR template deck
│   └── pyproject.toml          # Python dependencies (uv)
├── frontend/
│   ├── src/
│   │   ├── proxy.ts                # Auth redirect (Next 16 proxy, formerly middleware.ts)
│   │   ├── app/                    # Next.js app router (layout, page, globals.css)
│   │   ├── app/login/              # Login page (OTP flow)
│   │   ├── app/api/[...path]/      # Catch-all proxy to backend
│   │   ├── app/api/.../summary/    # Custom SSE handler for account summary
│   │   ├── components/             # UI components
│   │   └── lib/                    # api.ts + downloads.ts
│   ├── package.json
│   └── next.config.ts
├── langgraph.json          # LSD deployment config
├── start.sh                # Launches backend + frontend
├── .env                    # API keys (gitignored)
├── .env.example            # Template env file
└── .cache/                 # Runtime data (gitignored)
    ├── analysis_cache.json
    └── audit.jsonl
```
