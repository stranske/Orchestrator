#!/usr/bin/env python3
"""capacity.py — local capacity reader for the multi-agent coding orchestrator.

Emits a per-agent remaining-capacity STATE (4-state enum: ok|warn|shed|unknown),
modeled from (design: PR #2350 §4 + Rev-2/2b corrections):
  - ccusage active 5h-block PROJECTED TOKENS for the subscription seats it tracks
    (Claude Team-Max; Codex ChatGPT-Pro). NB ccusage -j has no %% field, so these seats
    are OK (usable) by default with 429-shed as the authoritative limiter; an OPTIONAL
    per-seat block_token_limit (env) enables early warn/shed. [ccusage reports one shared
    active block — per-tool Codex/Claude split is a v1 TODO]
  - a local consumption ledger (estimated units / $ spend) for count/dollar/windowed agents
  - a 429-shed override flag (authoritative when present)

Corrections baked in:
  - cursor draws a METERED MONTHLY POOL (NOT free/unlimited — a costly modeling error, 2026-06-14:
    one day of A/B/C/D runs, ~9 cursor-agent calls incl. 72K-token cross-evals, EXHAUSTED it).
    Probe `cursor-agent models` -> 'No models available' == pool spent == shed. The user already pays
    for GPT-5.5 via codex, so cursor is DEPRIORITIZED in the route table, never the default lane.
    Since 2026-11-29 its state comes from usage-poll/cursor-usage.json (Cursor's dashboard API, the
    Auto and API buckets and the billing-cycle end; ~/.codex/bin/cursor-usage-poll.py), falling back to
    "ok until 429" only while that poll is missing or stale.
  - gemini/Antigravity AI Pro == prepaid/windowed compute: local 5h and weekly
    soft budgets, with actual 429-shed as the authoritative limiter
  - plan_then_credit == TWO-TIER: a flat plan is the PRIMARY pool (use-it-or-lose-it) and a
    pay-go credit is the BACKSTOP. No current seat uses it; aider, its only user, was removed
    from the fleet on 2026-11-11.

Pacing sources: freshest weekly observation wins. Codex uses the scheduled
~/.codex/orchestrator/usage-poll/codex-usage.json app-server account/rateLimits/read
poll or session rollout rate_limits.primary (10080 minutes). Claude uses the
scheduled claude-usage.json /usage all-models weekly bucket or desktop
plan-usage-history.json samples[].u.sd with original samples[].t timestamps.
Poll weekly resets_at is authoritative T1; T0=T1-7d. Other Claude weekly buckets
are informational. Marker recovery also requires fresh short-window headroom:
Claude poll session (5h), Codex secondary (300 minutes), each with its own ts.
Fresh Codex poll credits (available and unexpired) define reset inventory; the
hand capacity-resets.json is a stale/absent-poll fallback, never debited against a
fresh provider inventory. No credit/account identifiers enter pacing output.
Sources expire after STALE_AFTER_SECONDS (three 600-second poll ticks, 30 min),
defined in pacing.py. Poll health prints age, missed ticks and allowance.
Both report pass numbers 2 and 3 share the same actual poll-slot coverage counter.
Agent-specific calibrated ccusage remains the fallback; mixed-agent totals cannot
measure weekly consumption. Unknown pacing retains native capacity state.
One sanitized usage snapshot per build feeds marker recovery and integration;
rollout scan failures are counted and cannot discard the remaining evidence.

Read-only build; `--selftest` runs fully offline. Simple-first + legible by
design (PR #2350 §11 anti-over-engineering): no scoring, no learning here — this
module only answers "does agent X have headroom right now?".
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

import execution_profiles

HANDOFF = Path(os.environ.get("HANDOFF_DIR", Path.home() / ".codex" / "handoff"))
LEDGER = HANDOFF / "capacity-ledger.ndjson"  # one JSON object/line: {ts, agent, count, cost_usd}
OUT = HANDOFF / "capacity.json"
SHED_DIR = HANDOFF / "capacity-shed"  # touch <agent> here on an observed 429 -> forces shed

OK, WARN, SHED, UNKNOWN = "ok", "warn", "shed", "unknown"
AGENT_STATES = frozenset({OK, WARN, SHED, UNKNOWN})


# Static capacity model. Limit numbers are the public plan caps (PR #2350 Rev-2b);
# the unpublished Claude/Codex 5h ceilings are read live from ccusage instead.
def _env_int_or_none(name: str):
    v = os.environ.get(name)
    if not v:
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _env_float_or_none(name: str):
    v = os.environ.get(name)
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        return None


# ── Economic-model re-verification (monthly `orchestrator-capacity-recheck`) ──────────────────
# 2026-09-01: all seats re-verified against current public pricing/limits. NO cap-VALUE changes
#   again this cycle (the soft caps / plan_limit below are local placeholders, not published numbers,
#   so there is nothing verified to swap in). TWO structural findings, both on the ccusage seats:
#   - codex  = ChatGPT Pro tier (LOCAL_POLICY.md). CORRECTION to last cycle: the 5h window was NOT
#              "restored 2026-07-30". It stayed off for six weeks after the 2026-07-13 GPT-5.6 Sol
#              rollout and came back on 2026-08-26 for PLUS + ChatGPT Work ONLY — Pro $100 and Pro
#              $200 are EXPLICITLY EXEMPT ("we are for the upcoming months keeping the 5h limit not
#              enabled for Pro $100 and Pro $200 subscriptions", Tibo Sottiaux). So THIS box's seat
#              currently has NO 5h gate; only the weekly cap binds. window="5h" below is KEPT on
#              purpose: the exemption is time-boxed by its own wording ("upcoming months", not a
#              guarantee) and the field is descriptive for ccusage seats (it is read at line ~805 for
#              reporting; only the count/dollar ledger models consume it as a window). Nothing is
#              hard-wired and 429-shed stays authoritative, so the exemption cannot cause a false shed.
#              Weekly limits and legacy credit rates unchanged. Banked rate-limit resets (2026-06-12,
#              1 free, bankable, 30-day validity) still stand — an observed shed is not always
#              time-bound. [ccusage; 429-shed authoritative]
#   - claude = Max plan. CORRECTION to last cycle: the +50% weekly boost did NOT lapse on 2026-08-19.
#              It was extended to 2026-08-31 and then again to 2026-09-14 — after which it is
#              REPLACED BY A PERMANENT +25% (Anthropic's first permanent raise here), i.e. a net ~17%
#              REDUCTION versus the August/early-September meter. The weekly ceiling therefore tightens
#              MID-MONTH, well before the next recheck. Harmless to this model: no cap value is
#              hard-wired and 429-shed is authoritative. 5h limits still at the 2026-05-06 doubling.
#              [ccusage]
#   - cursor = UNCHANGED. Pro $20 / Pro+ $60 / Ultra $200 / Teams $40 per user; cursor.com/pricing
#              still states Pro+ = "3x Pro limits on Agent" and Ultra = "20x Pro limits on Agent",
#              matching the mid-tier ~3x assumption in LOCAL_POLICY.md. Included allocation then
#              overage billed in arrears. First-party Composer 2.5 still $0.50/M in, $2.50/M out —
#              far under frontier rates, so Auto+Composer remains the cheap usable lane. The 2026-06
#              two-pool split (Composer/Auto vs Third-Party API) is intact.
#   - gemini = Antigravity AI Pro. Tier restructure from last cycle CONFIRMED and stable: Pro $20
#              baseline, AI Ultra $100 (~5x Pro), Ultra Max $200 (~20x Pro, cut from $249.99); Flash
#              and Pro model limits unified into ONE pool drawn down per API pricing; AI credits
#              removed from base entitlements and now OVERAGE-ONLY. WINDOW RE-CONFIRMED: the official
#              Antigravity plan docs still describe AI Pro as "high, generous quota, refreshed every
#              five hours" PLUS a higher weekly ceiling, so window="5h+weekly" below is correct. A
#              secondary source claiming Pro moved to a weekly-only refresh in March 2026 is
#              contradicted by those docs; the widely-reported multi-day lockouts are the known
#              erratic behavior of the compute meter, NOT a documented window change — do not re-model
#              on them. Compute-metered since 2026-05-17 (weighs request complexity, tools in use, and
#              accumulated chat-history length). Google still publishes NO numeric quotas → the caps
#              below stay LOCAL ESTIMATES and 429-shed stays authoritative. The Gemini CLI / Code
#              Assist IDE extensions still do not serve AI Pro/Ultra (since 2026-06-18): the closed
#              `agy` Antigravity CLI remains the only lane, hence no `gemini` CLI on this box.
#   - vibe   = Mistral Le Chat Pro $14.99/mo, UNCHANGED, flat "all-day coding in the CLI, IDE, and on
#              web" with no published numbers (third-party reports a ~150 msg/day soft cap — unofficial,
#              not modeled). Vibe CLI is included in the Pro subscription. Pro still does NOT cover API
#              calls, which keeps aider on the separate Codestral credit. Team $24.99/user (min $50);
#              Education $5.99.
#   - aider  = Codestral API $0.30/$0.90 per 1M tok (in/out), 256K ctx — UNCHANGED; pay-go credit
#              backstop (amount in LOCAL_POLICY.md) unchanged. plan_limit below remains a placeholder —
#              still no published Mistral API tier cap to swap in.
#   CLI versions this cycle: agy 1.1.23 (was 1.1.9), cursor-agent 2026.08.31-4057e58 (was 2026.07.23),
#   vibe 2.15.0 (unchanged), codex-cli 0.151.0 (was 0.145.0), claude 2.1.177 (unchanged),
#   aider 0.86.2 (venv, unchanged), ccusage 20.0.11 (unchanged).
#   agy 1.1.23 LOSES no headless capability (-p/--print, --output-format json|stream-json,
#   --dangerously-skip-permissions, --effort low|medium|high, --json-schema, --mode, --sandbox all
#   present) and ADDS --input-format stream-json (NDJSON: one message per line on stdin, one turn each,
#   requires --output-format stream-json), --print-timeout (default 5m), --project/--new-project,
#   --disable-slash-commands, plus `plugin` and `mic-serve` subcommands. --effort remains a direct
#   COMPUTE lever on a compute-metered seat (router/adapters proposal still open from the 2026-08-01
#   recheck). No auth-flag change on any CLI this cycle.
#   See ~/.claude/.../memory/orchestrator_local_build.md.
# 2026-11-01: all seats re-verified against current public pricing/limits. Again NO cap-VALUE changes
#   (the soft caps / plan_limit below are local placeholders; nothing published to swap in). PUBLIC
#   vendor facts only here — this installation's observations (lockouts, lane readiness, installed CLI
#   versions, backup-seat state) live in CAPACITY_RECHECK.local.md (gitignored) per the tool/evidence
#   boundary at the top of CLAUDE.md.
#   - gemini = Antigravity AI Pro. MODEL LINEUP CHANGED 2026-10-12..15: Gemini 3.1 Pro, 3.6 and 3.7
#              Flash were withdrawn from individual plans (Free/Plus/Pro/Ultra; Enterprise keeps
#              them); the individual lineup is Gemini 3.8 Flash + Gemini 4 Argon (low/medium/high
#              effort ids), with third-party models alongside. adapters.MODEL_TIERS was re-pinned in
#              #616/#618: cheap/mid = 3.8 Flash, full = Argon High. THE QUOTA SHAPE CHANGED WITH IT:
#              Google (2026-10-15) gives AI Pro a SEPARATE WEEKLY-ONLY Argon quota on top of the
#              5h-refreshing baseline; the plans page still says baseline quota is "refreshed every
#              five hours until the weekly limit is reached" and publishes NO numbers.
#              window="5h+weekly" below therefore stays right for the SEAT, but the `full` rung now
#              drains a weekly-only bucket, so an Argon 429 sheds the whole seat for up to 7 days
#              while the Flash rungs' 5h bucket may be untouched. PROPOSAL (not applied): shed per
#              bucket (argon vs flash) so cheap/mid stay routable through an Argon weekly lockout.
#              CORRECTED 2026-11-15 (#1387): agy `/usage` shows ONE "Gemini Models" quota group
#              (one weekly + one 5h bucket) for Carbon, Argon, Hydrogen and Flash, so a gemini
#              quota incident sheds the whole seat (rate_incidents.GEMINI_SEPARATE_QUOTA_FAMILIES).
#              AI credits remain overage-only (Never/Always setting). Paid tiers are now named
#              Pro $19.99 / Ultra 5x $99.99 / Ultra 20x $199.99 (same multiples, cosmetic).
#              [antigravity.google/docs/plans; 429-shed authoritative]
#   - cursor = PLAN LINEUP REPLACED 2026-10-12 ("The X Subscription", sold with Grok + X Premium):
#              Plus $8 / Premium $30 (4x) / Super $100 (15x) / Ultra $200 (50x) draw ONE pool that
#              refreshes WEEKLY, and third-party models (Claude/GPT/Gemini) are NOT covered — API
#              list price from the first request, paid from prepaid credit. Legacy Pro $20 / Pro+ $60
#              / Ultra $200 "keep working as they are" with TWO MONTHLY pools ("Cursor Models" = Grok
#              4.5-4.7 + Composer 2.5; "Other Models" = third-party at API price), no end date, and
#              switching is "optional and permanent"; the docs no longer state Pro+ = 3x Pro (only
#              "more of each pool than Pro"). The seat modeled below is a legacy plan
#              (LOCAL_POLICY.md), so window="monthly" stays correct; a switch to the new lineup means
#              re-modeling (weekly window, no third-party cover). Composer 2.5 is $0.50/M in, $0.20
#              cache read, $2.50/M out (Fast $3/$15) — unchanged, so Auto+Composer stays the cheap
#              lane. [cursor.com/pricing; cursor.com/docs/account/pricing; .../legacy-cursor-plans]
#   - codex  = ChatGPT Pro. Pro tiers now $100 / $200 / $500 (Ultrafast only on $500); Plus $20.
#              learn.chatgpt.com/docs/pricing still says "Pro plans currently have no five-hour
#              limit" → the weekly cap remains the only binding limit on a Pro seat and window="5h"
#              is kept for the 2026-09-01 reason. Credits purchasable past the limit; Fast mode
#              bills 2.5x, Ultrafast 8x included usage. GPT-5.5 retired from Codex-with-ChatGPT
#              2026-10-14. [learn.chatgpt.com/docs/pricing]
#   - claude = Max $100 (5x Pro, 5h + weekly + a separate Fable weekly at 50% of weekly). The $200
#              tier is now sold as "Ultra" (10x Pro weekly, NO 5h limit for verified accounts, $200
#              API credit); the Max 20x label is gone from the pricing page. A "wrap-up allowance"
#              is rolling out (an in-flight turn may finish past a 5h limit, charged to weekly). No
#              dated limit change since the 2026-09-14 permanent +25%. [support.claude.com 11049741
#              + 11145838; claude.com/pricing]
#   - vibe   = Mistral Vibe Pro $14.99 (student $5.99; Team $24.99/user, $50 min) UNCHANGED: "all-day
#              coding in the CLI, IDE, or on web", fair-use, PAYG overflow "at API rate". NEW on the
#              pricing page: a Pro-card bullet "$15 /mo in API credits" (a second card shows $25.5)
#              — card attribution is ambiguous in the markup, so UNVERIFIED; if real, Pro now partly
#              covers API calls and the aider note above ("Pro does NOT cover API calls") is stale.
#              Only published number: Flash answers 150/day on Pro. [mistral.ai/pricing]
#   - aider  = Codestral $0.30/$0.90 per 1M (cached input $0.03), 256K ctx — UNCHANGED per third-party
#              rate cards (mistral.ai/pricing no longer lists Codestral). NB on retiring a backup
#              seat: router.BACKUP_AGENTS is an EXCLUSION set (router.py skips its members in ordinary
#              selection), so removing a seat from it would ENABLE auto-dispatch, not retire it.
#              Retirement means removing the seat's routing candidates from the route table (and
#              its AGENTS entry here) while the exclusion stays. A seat with no model catalog cannot
#              be caught by `_unresolvable_tier`, so an absent backend still reads `ok` here.
#   CLI surface this cycle (public release notes): agy 1.4.x keeps every headless flag (-p,
#   --output-format json|stream-json, --dangerously-skip-permissions, --json-schema, --mode,
#   --sandbox, --input-format stream-json); --effort now spans low|medium|high|xhigh|max; NEW
#   `finished_reason` in json/stream-json results (print_timeout|interrupted|error, absent on a
#   normal finish) — adapters could use it to tell a truncated offload from a complete one
#   (PROPOSAL, not applied); 1.4.11 adds a Gemini-subscription vs Pay-As-You-Go billing choice at
#   Google Cloud sign-in — keep the subscription path, PAYG would bill silently. No auth-flag change
#   on the other CLIs. No re-tiering warranted beyond the gemini per-bucket shed proposal.
# 2026-12-01: all seats re-verified. NO cap-VALUE changes (still nothing published to swap in for the
#   local placeholders). Public vendor facts only; this box's observations are in
#   CAPACITY_RECHECK.local.md.
#   - codex  = ChatGPT Pro. TWO CHANGES. (1) 2026-10-29: the Work/Codex allowance DOUBLED on Pro $100
#              and Pro $500, and the planned Pro $200 cut was cancelled; no numbers published.
#              (2) DECEMBER 2026 (no exact date given): on Plus, Pro and Business the allowance becomes
#              ONE pool "shared across ChatGPT and Codex", metered per token (Instant chat excluded),
#              shown under Settings > Usage. Consequence for this model: the owner's ordinary ChatGPT
#              use now draws the codex seat, and ccusage reads only local Codex logs, so it cannot see
#              that draw. Leaving CODEX_BLOCK_TOKEN_LIMIT unset stays right; build() also calls
#              pacing_usage.integrate(), which reads the scheduled codex-usage.json app-server
#              account/rateLimits/read poll (see Pacing sources above) and can raise Codex to
#              warn or shed without a 429, while 429-shed remains an authoritative override.
#              Pro still has no 5h window (weekly only).
#              [help.openai.com/en/articles/20001625; help.openai.com/en/articles/11369540]
#   - claude = Max $100 UNCHANGED in November (weekly and 5h limits unchanged; the 10-30 rename of
#              Max 20x to "Ultra", with no 5h limit for verified accounts, was recorded last cycle).
#              Only November item: a temporary Fable promotion at the 2026-11-09 Fable 5.2 launch.
#              [claude.com/pricing; support.claude.com]
#   - gemini = Antigravity AI Pro $19.99, 5h refresh until a weekly limit, numbers still unpublished.
#              Model catalog moved again: individual lineup is Gemini 4 Neon / Carbon / Hydrogen (plus
#              Orchestrator routes); 3.8 Flash and Argon are no longer listed. adapters.MODEL_TIERS
#              already pins Hydrogen (cheap/mid) and Neon High (full), so no lane change is needed.
#              A Neon cache change (~2026-11-21) is reported to give about 20% more work per quota
#              unit. November also had several one-off quota resets for every user (11-18 first
#              anniversary, 11-21, 11-24, 11-26). These are one-offs; the weekly cap and the 5h refresh
#              are unchanged. Not re-modeled. [x.com/AGTPinsights; antigravity.google/docs/plans]
#   - cursor = legacy Pro+ $60 still sold to existing holders; The X Subscription lineup unchanged
#              (Plus $8 / Premium $30 / Super $100 / Ultra $200). NEW: Cursor staff say legacy users who
#              do not migrate will "in the future" be migrated with advance notice; no date is given.
#              When that happens this seat needs window="weekly" and no third-party cover. OpenAI's
#              notice ending its model supply to Cursor (proposed shutoff 2026-11-12, after SpaceX's
#              acquisition) has no confirmed effective date. Composer 2.5 is still $0.50/$2.50 per M.
#              [cursor.com/pricing; openai.com/blog/our-decision-on-cursor-following-its-acquisition-by-spacex]
#   - vibe   = Mistral Vibe Pro $14.99 UNCHANGED, fair-use with PAYG overflow at API rates. Limits are
#              published only relative to Free (up to 6x messages). Third parties now report "$30/mo
#              in API credits" on Pro, versus the "$15" bullet last cycle; this is still UNVERIFIED
#              against mistral.ai/pricing, so it is not modeled. [mistral.ai/pricing]
#   - muse   = Meta Muse Code subscriptions: Everyday $5 (about 10-50 prompts per 5h), High $15
#              (5x), Power $50 (20x), Maximum $200 (80x). Meta's official subscription docs
#              (dev.meta.ai/docs/muse-code/subscriptions) document both a five-hour allowance and a
#              weekly allowance, matching window="5h+weekly" below (429-shed authoritative).
#              Subscriptions default to Contributor mode (more usage in exchange for training on
#              your content).
#              [dev.meta.ai/docs/muse-code/subscriptions; developer.meta.com/ai/products/muse-code]
#   CLI surface (public release notes): agy 1.5.x keeps every headless flag; 1.5.20 now makes
#   `-p`/stream-json with an unknown --conversation ID exit non-zero instead of silently starting a
#   new conversation (exit 0), so a resumed offload can no longer fake success; --print-timeout now
#   defaults to 0 (wait for the turn). No auth-flag loss on any CLI. No re-tiering warranted.
# 2027-01-01: all seats re-verified. NO cap-VALUE changes (no vendor published a number to swap in for
#   the local placeholders). Public vendor facts only; this box's observations are in
#   CAPACITY_RECHECK.local.md.
#   - codex  = ChatGPT Pro. The December shared ChatGPT+Codex allowance is now on OpenAI's rate card:
#              one token-metered pool on Pro (and eligible Business seats; rolling out to Plus);
#              Instant text chat excluded; reasoning models, voice and images count. Pro 100/200/500
#              still have NO five-hour limit in Work/Codex (weekly only). A 2026-12-14 start date is
#              reported by third parties only. No numbers published; model unchanged (see 12-01).
#              [help.openai.com/en/articles/12642688]
#   - claude = Max $100 standing limits UNCHANGED. One-off holiday promotion: usage counted at half
#              weight toward the 5h and weekly limits from 2026-12-21 11:00 PT to 2027-01-03 16:00 PT,
#              plus one limit reset usable until 12-24. Standing limits return on 01-03. Not modeled
#              (temporary). [support.claude.com/en/articles/19096155]
#   - gemini = Antigravity AI Pro: Google's plans page still lists no quota numbers and no change.
#              UNVERIFIED user reports of a broad ~40% weekly quota cut after the 12-01 reset.
#              Wokey's third-party measurement found Carbon's quota weight doubled from 1.5× to
#              3× list price. Hydrogen (cheap/mid) and Neon (full) stayed at 1× list price in that
#              measurement. Explicit hard/hardest routes select Carbon High. Google
#              reportedly gave one-off resets on 12-24 and 12-28, and trial Pro now gets less quota than
#              paid Pro. Catalog adds Gemini Helium (low..xhigh). Not re-modeled.
#              [antigravity.google/docs/plans; discuss.ai.google.dev/t/209085;
#              wokey.ai/antigravity-limits]
#   - cursor = RENAMED: the Cursor app became Grok Build on 2026-11-30; cursor.com/pricing redirects to
#              grok.com/pricing. Old plans are now "Legacy Grok Build plans" and keep price and features
#              (Pro+ $60, two monthly pools); new buyers get The X Subscription only, and switching is
#              permanent. Still no forced-migration date. `cursor-agent` is still the CLI name and its
#              lane key still lists composer-2.5 and third-party ids. Model unchanged.
#              [en.wikipedia.org/wiki/Cursor_(company); grok.com/pricing]
#   - vibe   = Mistral Vibe Pro $14.99 UNCHANGED, fair use with PAYG overflow at API rates. The
#              included API credit is still quoted as $15, $25.50 or $30 by different third parties;
#              unverified, not modeled. [mistral.ai/pricing]
#   - muse   = Muse Code Everyday $5 / High $15 (5x) / Power $50 (20x) / Maximum $200 (80x)
#              UNCHANGED. window="5h+weekly" stays on Meta's own subscription docs.
#              [dev.meta.ai/docs/muse-code/subscriptions]
#   CLI surface: agy 1.6.x keeps every headless flag (-p, --output-format json/stream-json,
#   --input-format stream-json, --json-schema, --print-timeout, --dangerously-skip-permissions) and
#   adds --remote-agent and `agentview`. `agy usage --json` (remaining_fraction per bucket) is the
#   quota surface gemini-usage-poll.py already reads. No auth-flag loss on any CLI. No re-tiering
#   warranted.
AGENTS = {
    # block_token_limit (optional): projected-tokens ceiling for the active 5h block. Unset =>
    # the seat is OK (usable) and 429-shed is the authoritative limiter; set it (env, from your
    # observed ccusage peaks) to get early warn/shed. ccusage has NO % in JSON, so this is the lever.
    "codex": {
        "account": "chatgpt-pro",
        "model": "ccusage",
        "window": "5h",
        "block_token_limit": _env_int_or_none("CODEX_BLOCK_TOKEN_LIMIT"),
    },
    "claude": {
        "account": "claude-team-max",
        "model": "ccusage",
        "window": "5h+weekly",
        "block_token_limit": _env_int_or_none("CLAUDE_BLOCK_TOKEN_LIMIT"),
    },
    "cursor": {
        "account": "cursor-pro-plus",
        "model": "metered",
        "window": "monthly",
    },  # METERED, NOT free
    # gemini/Antigravity: a REASONING seat, COMPUTE-METERED (not a fixed chat count — weighs request
    # complexity + accumulated chat-history length). Public behavior is a 5h refresh window plus a
    # broader weekly budget for AI Pro/Ultra. No usage API → these are LOCAL SOFT GUARDS using ledger
    # rows as estimated units; observed 429/rate-limit remains AUTHORITATIVE.
    "gemini": {
        "account": "antigravity-ai-pro",
        "model": "windowed_prepaid",
        "window_soft_cap": (
            _env_float_or_none("GEMINI_WINDOW_SOFT_UNITS")
            or _env_float_or_none("GEMINI_5H_SOFT_CAP")
            or 8.0
        ),
        "weekly_soft_cap": (
            _env_float_or_none("GEMINI_WEEKLY_SOFT_UNITS")
            or _env_float_or_none("GEMINI_WEEKLY_SOFT_CAP")
            or 280.0
        ),
        "reserve_fraction": _env_float_or_none("GEMINI_RESERVE_FRACTION") or 0.25,
        "drain_minutes": _env_int_or_none("GEMINI_DRAIN_MINUTES") or 90,
        "window": "5h+weekly",
    },
    # vibe (Mistral) — PRIMARY Mistral lane: Le Chat Pro/Team sub = subscription login +
    # "all-day coding" flat allowance + PAYG overflow. No usage API, so 429-shed is
    # authoritative (modeled like cursor's flat, but a SEPARATE account).
    "vibe": {"account": "mistral-vibe-sub", "model": "flat", "window": "subscription"},
    # muse (Meta Muse Code) — the owner's SUBSCRIPTION login (Power Usage plan, 5h + weekly allowance
    # per Meta's console), never an API key. No usage API (no token/usage/quota field in `--json`;
    # the console lags up to an hour), so 429-shed is authoritative, like vibe. A routine LATE seat
    # since 2026-11-11 (was BACKUP-ONLY via router.BACKUP_AGENTS from 2026-10-16). A call authenticated with a
    # Default-Project API key metered PAY-AS-YOU-GO (tested 2026-10-15; the key the login itself mints in
    # the `Muse Code` project is untested), which is why this seat is the login and the wrapper scrubs META_API_KEY.
    "muse": {"account": "meta-muse-code-sub", "model": "metered", "window": "5h+weekly"},
}
WARN_FRAC = 0.8
_WINDOW_SECONDS = {"daily": 86400, "monthly": 30 * 86400, "5h": 5 * 3600, "weekly": 7 * 86400}


def agent_tiers() -> dict[str, str]:
    """Authoritative research tiers, derived from real agent/pool policy."""
    out = {
        "cursor": "metered",
        "codex": "metered",
        "claude": "metered",
        "gemini": "metered",
        "vibe": "flat",
        "muse": "flat",
    }
    for pool in execution_profiles.CAPACITY_POOLS.values():
        if pool.get("agent"):
            out[str(pool["agent"])] = str(pool["tier"])
    return out


def profile_pool_ids(registry: dict | None = None) -> dict[str, list[str]]:
    registry = registry or execution_profiles.PROFILE_REGISTRY
    return {
        profile_id: list(profile.get("capacity_pool_ids") or [])
        for profile_id, profile in registry.items()
    }


def debit_profile_pools(events: list[dict], registry: dict | None = None) -> dict[str, float]:
    """Debit real pools once per profile event; never create per-model balances."""
    mappings = profile_pool_ids(registry)
    usage: dict[str, float] = {}
    for event in events:
        if event.get("event") == "complete":
            continue
        try:
            units = float(event.get("units", event.get("count", 1)) or 0)
        except (TypeError, ValueError):
            units = 0.0
        for pool_id in mappings.get(str(event.get("selected_profile_id") or ""), []):
            usage[pool_id] = usage.get(pool_id, 0.0) + units
    return usage


def profile_pool_usage_from_ledger(
    path: Path | None = None, *, now: float | None = None, registry: dict | None = None
) -> dict[str, float]:
    """Read bounded-window profile starts from the capacity ledger."""
    path = path or LEDGER
    if not path.exists():
        return {}
    now = float(now or time.time())
    rows = []
    mappings = profile_pool_ids(registry)
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        profile_id = str(row.get("selected_profile_id") or "")
        if profile_id not in mappings or row.get("event") == "complete":
            continue
        ts = row.get("ts")
        if not isinstance(ts, (int, float)) or ts > now:
            continue
        # Codex's shared subscription has a rolling 5h plus weekly boundary.
        # Retain the broader active window for shared-pool burn reporting.
        horizons = [
            _WINDOW_SECONDS["weekly"]
            for pool_id in mappings[profile_id]
            if "weekly" in str((execution_profiles.CAPACITY_POOLS.get(pool_id) or {}).get("window"))
        ] or [_WINDOW_SECONDS["5h"]]
        if now - ts <= max(horizons):
            rows.append(row)
    return debit_profile_pools(rows, registry)


def profile_capacity_snapshot(
    agent_snapshot: dict,
    *,
    pool_usage: dict[str, float] | None = None,
    pool_limits: dict[str, float] | None = None,
    registry: dict | None = None,
) -> dict:
    """Project shared pool state onto profiles without multiplying balances."""
    registry = registry or execution_profiles.PROFILE_REGISTRY
    usage = pool_usage or {}
    limits = pool_limits or {}
    pools = {}
    for pool_id, definition in execution_profiles.CAPACITY_POOLS.items():
        used = float(usage.get(pool_id, 0.0))
        limit = limits.get(pool_id)
        agent_state = ((agent_snapshot.get("agents") or {}).get(definition.get("agent")) or {}).get(
            "state", UNKNOWN
        )
        exhausted = limit is not None and used >= float(limit)
        pools[pool_id] = {
            **definition,
            "used": used,
            "limit": limit,
            "state": SHED if exhausted else agent_state,
        }
    profiles = {}
    for profile_id, profile in registry.items():
        mapped = list(profile.get("capacity_pool_ids") or [])
        states = [(pools.get(pool_id) or {}).get("state", UNKNOWN) for pool_id in mapped]
        state = (
            SHED
            if SHED in states
            else UNKNOWN if UNKNOWN in states else WARN if WARN in states else OK
        )
        profiles[profile_id] = {"state": state, "capacity_pool_ids": mapped}
    return {"pools": pools, "profiles": profiles}


def _ccusage_active_block(timeout_s: int = 30):
    """Return the active 5h-block dict from ccusage (or None).

    IMPORTANT: ccusage's `-j` output exposes NO percentage field (verified 2026-06-14;
    even `--token-limit max` only adds it to the table display, not JSON). So we return
    the raw block — {projection:{totalTokens,totalCost,remainingMinutes}, totalTokens,
    costUSD, burnRate, ...} — and compute() reasons over projected tokens vs an OPTIONAL
    configured ceiling. ccusage is installed globally (fast); npx is the fallback.
    """
    exe = shutil.which("ccusage")
    cmd = (
        [exe, "blocks", "--active", "-j"]
        if exe
        else ["npx", "-y", "ccusage@latest", "blocks", "--active", "-j"]
    )
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s).stdout
        data = json.loads(out)
    except Exception:
        return None
    for b in data.get("blocks") or data.get("data") or []:
        if b.get("isActive"):
            return b
    return None


def _ledger_usage(agent: str, window: str):
    """(cost_usd, count) for agent within the current window from the ledger."""
    if not LEDGER.exists():
        return 0.0, 0
    horizon = _WINDOW_SECONDS.get(window, 86400)
    now = time.time()
    cost, cnt = 0.0, 0
    for line in LEDGER.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("agent") != agent:
            continue
        ts = r.get("ts", 0)
        if isinstance(ts, (int, float)) and ts <= now and (now - ts) <= horizon:
            cost += float(r.get("cost_usd", 0) or 0)
            cnt += int(r.get("count", 1) or 0)
    return cost, cnt


def _estimate_gemini_units(row: dict) -> float:
    """Estimate compute units for a Gemini ledger row.

    Delegation runs represent a full workspace write / multi-turn loop:
      - implement / testgen: 4.0 units (high complexity)
      - review / polish / mechanical: 2.0 units (medium complexity)
    Offload runs (no run_id or default): 1.0 unit (single turn/lightweight)
    """
    if row.get("event") == "complete":
        return 0.0  # Only count at start to prevent double counting

    task_type = row.get("task_type")
    if task_type in ("implement", "testgen"):
        base = 4.0
    elif task_type in ("review", "polish", "mechanical"):
        base = 2.0
    else:
        base = 1.0
    try:
        count = max(1, int(row.get("count", 1) or 1))
    except (TypeError, ValueError):
        count = 1
    return base * count


def _finite_number(value) -> float | None:
    """`value` when it is a finite number (never a boolean), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:  # an integer too large for a float is no clock either
        return None


def shed_marker(
    agent: str, *, now: float | None = None, shed_dir: Path | None = None
) -> dict | None:
    """What `agent`'s shed marker says, read without changing anything. None: there is no marker.

    ONE READING for the gate (`_shed`), the words it prints (`shed_reason`) and the weekly sweep
    (`switch_review.capacity_shed`), so none of them can disagree with the gate about whether a
    marker has expired. `state` is one of:

      * ``active``: a finite numeric `expires_at` still ahead. The first capacity read after it
        removes the marker, which is what ends a cooldown or a provider's stated reset unattended.
      * ``expired``: a finite numeric `expires_at` at or before `now`. `_shed` removes it.
      * ``manual``: no expiry anything can act on: an empty legacy `touch` marker, text that is not
        a JSON object, or an `expires_at` that is absent, boolean or not finite. It holds the seat
        until someone removes it, deliberately: `touch capacity-shed/<agent>` is the documented way
        to stand a seat down by hand.
      * ``unreadable``: the file exists and cannot be read as text. It holds the seat, because a
        marker nobody can read is still a marker. Unknown is never reported as expired.
    """
    marker = (SHED_DIR if shed_dir is None else shed_dir) / agent
    if not marker.exists():
        return None
    found: dict = {
        "agent": agent,
        "path": str(marker),
        "state": "manual",
        "why": None,
        "expires_at": None,
        "reset_at": None,
        "incident_id": None,
        "category": None,
        "created_at": None,
    }
    try:
        raw = marker.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {**found, "state": "unreadable", "why": f"{type(exc).__name__}: {exc}"}
    if not raw.strip():
        return {**found, "why": "empty, a legacy touch marker"}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {**found, "why": "not JSON"}
    if not isinstance(payload, dict):
        return {**found, "why": "JSON that is not an object"}
    for key in ("incident_id", "category", "model"):
        if payload.get(key) not in (None, ""):
            found[key] = str(payload[key])
    # Only a recognised scope narrows a shed; anything else stays a whole-seat shed.
    found["tier_scope"] = payload.get("tier_scope") if payload.get("tier_scope") == "full" else None
    if found["tier_scope"] and agent == "gemini":
        # A stored scope is honoured only while the writer's policy would still produce it, so a
        # marker written under a retired premise (Argon and Flash on separate quotas, before
        # #1387) sheds the whole seat once the policy changes, instead of capping at mid until
        # it expires. If the policy cannot be read, the stored scope stands.
        try:
            import rate_incidents

            if rate_incidents.tier_scope_for(agent, found.get("model")) is None:
                found["tier_scope"] = None
                found["why"] = "stored tier scope no longer matches the quota policy"
        except Exception:
            pass
    found["reset_at"] = _finite_number(payload.get("reset_at"))
    found["created_at"] = _finite_number(payload.get("created_at"))
    expires_at = _finite_number(payload.get("expires_at"))
    if expires_at is None and payload.get("hold") == "billing_probe":
        # rate_incidents.BILLING_HOLD: no expiry by design; rate_incidents.probe_billing_holds clears it.
        probe_after = _finite_number(payload.get("probe_after"))
        found.update(hold="billing_probe", probe_after=probe_after)
        return {**found, "why": "a billing refusal with no stated reset"}
    if expires_at is None:
        if "expires_at" not in payload:
            return {**found, "why": "no expires_at"}
        return {**found, "why": f"expires_at {payload['expires_at']!r} is not a finite number"}
    now = time.time() if now is None else now
    return {**found, "expires_at": expires_at, "state": "active" if expires_at > now else "expired"}


TIER_BELOW = {"full": "mid"}


def tier_ceilings(*, now: float | None = None, shed_dir: Path | None = None) -> dict[str, dict]:
    """{agent: {ceiling, model, until}} for every active tier-scoped shed marker."""
    base = SHED_DIR if shed_dir is None else shed_dir
    out: dict[str, dict] = {}
    if not base.is_dir():
        return out
    for path in sorted(base.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        marker = shed_marker(path.name, now=now, shed_dir=base)
        scope = marker.get("tier_scope") if marker else None
        if marker and marker["state"] == "active" and scope in TIER_BELOW:
            out[path.name] = {
                "ceiling": TIER_BELOW[scope],
                "model": marker.get("model"),
                "until": marker.get("expires_at"),
            }
    return out


def tier_ceiling_exports(environ=None, **kwargs) -> list[str]:
    """Shell lines for the tick: `export ORCH_<AGENT>_MAX_TIER=<ceiling>` plus one report line each.

    The tick `eval`s these, so every marker-derived word is shell-quoted and an agent name that
    cannot form a variable name is skipped. An explicit owner ceiling is never overridden.
    """
    environ = os.environ if environ is None else environ
    lines = []
    for agent, row in tier_ceilings(**kwargs).items():
        if not re.fullmatch(r"[A-Za-z0-9_]+", agent):
            continue
        name = f"ORCH_{agent.upper()}_MAX_TIER"
        until = utc_stamp(row["until"]) if row.get("until") else "?"
        model = row.get("model")
        if environ.get(name, "").strip():
            message = (
                f"  tier ceiling: {agent} keeps explicit {name}; {model} exhausted until {until}"
            )
            lines.append("echo " + shlex.quote(message))
            continue
        lines.append(f"export {name}={shlex.quote(row['ceiling'])}")
        message = (
            f"  tier ceiling: {agent} capped at {row['ceiling']} ({model} exhausted until {until})"
        )
        lines.append("echo " + shlex.quote(message))
    return lines or ["echo " + shlex.quote("  tier ceilings: none active")]


_BUILD_PACING_USAGE: ContextVar[dict | None] = ContextVar("build_pacing_usage", default=None)

_MARKER_IDENTITY_KEYS = (
    "agent",
    "path",
    "why",
    "incident_id",
    "category",
    "created_at",
    "expires_at",
    "reset_at",
    "model",
    "tier_scope",
)


def _marker_identity(marker: dict) -> tuple:
    return tuple(marker.get(key) for key in _MARKER_IDENTITY_KEYS)


def _recovery_clears_marker(
    agent: str, marker: dict, *, emit_fyi: bool = True, prefer_live_recovery: bool = False
) -> bool:
    """Return whether confirmed reset or fresh post-incident usage clears an active quota marker."""
    if marker["state"] != "active":
        return False
    # A confirmed banked reset clears only a dated provider quota incident.
    # Continue through ordinary auth/model checks after removal. Manual and
    # unreadable markers are never reset by an allowance inventory change.
    import pacing
    import pacing_usage

    inventory = pacing_usage.read_json(pacing_usage.RESETS_FILE) or {}
    entries = inventory.get(agent, []) if isinstance(inventory, dict) else []
    created = marker.get("created_at")
    reset_events = (
        [
            stamp
            for entry in entries
            if isinstance(entry, dict)
            and (stamp := pacing.timestamp(entry.get("consumed_at"))) is not None
            and stamp <= time.time()
        ]
        if isinstance(entries, list)
        else []
    )
    if agent == "codex":
        if prefer_live_recovery:
            poll = pacing_usage.polled_usage(agent, time.time())["poll"] or {}
        else:
            snapshot = _BUILD_PACING_USAGE.get()
            poll = (
                (snapshot.get(agent) or {}).get("poll")
                if snapshot is not None
                else pacing_usage.polled_usage(agent, time.time())["poll"]
            ) or {}
        if poll.get("fresh"):
            # The hand inventory may contain a false rollover debit. Fresh
            # provider inventory cannot establish that consumption timestamp.
            reset_events = []
    reset_clears = (
        marker["state"] == "active"
        and marker.get("category") in ("quota", "rate_limit", "capacity")
        and created is not None
        and any(stamp > created for stamp in reset_events)
    )
    sample_clears = False
    if (
        agent in ("codex", "claude")
        and marker["state"] == "active"
        and marker.get("category") in ("quota", "rate_limit", "capacity")
        and created is not None
        and not reset_clears
    ):
        now = time.time()
        if prefer_live_recovery:
            datum = pacing_usage.usage(
                agent, now, pacing_usage.read_json(pacing_usage.CALIBRATION_FILE) or {}
            )
        else:
            snapshot = _BUILD_PACING_USAGE.get()
            datum = (
                snapshot[agent]
                if snapshot is not None
                else pacing_usage.usage(
                    agent, now, pacing_usage.read_json(pacing_usage.CALIBRATION_FILE) or {}
                )
            )
        used, observed = datum.get("used_fraction"), datum.get("ts")
        short = datum.get("short_used_fraction")
        short_ts = datum.get("short_ts", observed)
        # A provider that reports no short window can never supply the short reading. Its own fresh
        # statement that ordinary use is open stands in for it, dated by the poll that carried it.
        usage_poll = datum.get("poll") or {}
        no_short_window = short is None and usage_poll.get("open_without_short_window") is True
        if no_short_window:
            short_ts = usage_poll.get("ts")
        sample_clears = (
            used is not None
            and 0 <= used < 1
            and (no_short_window or (short is not None and 0 <= short < 1))
            and observed is not None
            and short_ts is not None
            and created < short_ts <= now
            and now - short_ts <= pacing.STALE_AFTER_SECONDS
            and created < observed <= now
            and now - observed <= pacing.usage_max_age(agent)
        )
        if not sample_clears and emit_fyi:
            print(
                f"pool {agent}: quota marker age={now - created:.0f}s; weekly u={used}; "
                f"short-window u={short if short is not None else 'unmeasured'}; "
                f"drain: fresh post-incident weekly AND short-window u<1 (or the provider reporting no "
                f"short window and use allowed), confirmed reset, "
                f"or cooldown in {marker['expires_at'] - now:.0f}s",
                file=sys.stderr,
            )
    return reset_clears or sample_clears


def _shed(agent: str) -> bool:
    """Honor legacy empty flags; expire only well-formed JSON cooldown flags.

    The gate and its drain: an expired marker is removed here, on read, and a removal that fails
    leaves the seat shed. Every capacity test patches this name to hold the host's own markers out
    of its subject (`tests/test_model_tier_resolution.py`), so it stays the one call that decides.
    """
    marker = shed_marker(agent)
    if marker is None:
        return False
    if marker["state"] == "active" and marker.get("tier_scope"):
        # Only the seat's top tier is exhausted: the seat stays routable and `tier_ceilings`
        # caps it below that tier until the marker expires (then the branch below removes it).
        return False
    if marker["state"] != "expired" and not _recovery_clears_marker(agent, marker):
        return True
    import rate_incidents

    try:
        with rate_incidents.incident_lock(blocking=False):
            current = shed_marker(agent)
            if current is None:
                return False
            if current["state"] == "active" and current.get("tier_scope"):
                return False
            if _marker_identity(current) != _marker_identity(marker):
                return True
            if current["state"] != "expired" and not _recovery_clears_marker(
                agent, current, emit_fyi=False, prefer_live_recovery=True
            ):
                return True
            Path(current["path"]).unlink()
    except OSError:
        return True
    return False


def utc_stamp(ts: float) -> str:
    """An epoch time in UTC, or the bare number when it is no calendar date."""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    except (OverflowError, OSError, ValueError):
        return f"epoch {ts!r}"


def _shed_cause(marker: dict) -> str:
    incident, category = marker["incident_id"], marker["category"]
    if incident is None and category is None:
        return "a marker that names no incident"
    if category is None:
        return f"incident {incident} (no category recorded)"
    return f"{category} incident {incident or '(no id recorded)'}"


def _shed_basis(marker: dict) -> str:
    reset_at, expires_at = marker["reset_at"], marker["expires_at"]
    if reset_at is None:
        return "a cooldown; no provider reset recorded"
    if reset_at == expires_at:
        return "the provider's stated reset"
    if reset_at < expires_at:
        return f"a cooldown, which outlasts the provider's stated reset {utc_stamp(reset_at)}"
    return f"before the provider's stated reset {utc_stamp(reset_at)}"


def shed_reason(marker: dict) -> str:
    """What holds a shed seat and what clears it, in one line. `marker` is a `shed_marker` result.

    A gate reports its drain beside its block. Until 2026-10-05 a shed seat printed only "observed
    429 / rate-limit shed flag set", though the marker held its expiry, incident and category, so a
    6 h cooldown, a provider's reset four days out and a hand-placed marker nothing will ever clear
    all read alike.
    """
    agent, path, state = marker["agent"], marker["path"], marker["state"]
    if state == "active":
        return (
            f"shed until {utc_stamp(marker['expires_at'])} ({_shed_basis(marker)}) by "
            f"{_shed_cause(marker)}; the first capacity read after that clears it"
        )
    if state == "expired":
        return (
            f"shed: its marker expired {utc_stamp(marker['expires_at'])} and is still on disk, so "
            f"it holds the seat until it is removed (a capacity read removes an expired marker "
            f"when it can; or remove {path})"
        )
    if state == "unreadable":
        held = f"a marker that cannot be read ({marker['why']})"
    else:
        named = marker["incident_id"] is not None or marker["category"] is not None
        cause = f", from {_shed_cause(marker)}" if named else ""
        if marker.get("hold") == "billing_probe":
            due = marker.get("probe_after")
            when = utc_stamp(due) if due is not None else "at the next capacity run"
            return (
                f"shed by a billing hold ({marker['why']}{cause}): the hourly capacity run probes it with "
                f"one one-line request from {when} and clears it when answered; or remove {path}"
            )
        held = f"a manual marker with no expiry ({marker['why']}{cause})"
    return f"shed by {held}: nothing clears it automatically; remove {path} to re-enable {agent}"


def _shed_reason(agent: str) -> str:
    """The reason a seat `_shed` holds prints, from the marker as it is now.

    A second read rather than the gate's own, because `_shed` must stay the seam. Both go through
    `shed_marker`, so they can differ only if the file changed between them, and each is then right
    about its own moment.
    """
    marker = shed_marker(agent)
    if marker is None:
        return (
            f"shed, but {SHED_DIR / agent} was gone when this reason was read: something removed "
            "it after the check, and the next capacity read decides again"
        )
    return shed_reason(marker)


# NB: `cursor-agent models` lists MODEL AVAILABILITY, not remaining QUOTA — it is NOT a reliable
# exhaustion probe (returns models even when the monthly pool is spent). Like the other no-usage-API
# seats, cursor relies on the 429-shed flag (authoritative) + route-table DEPRIORITIZATION. To pause
# cursor when the pool is known-spent, touch SHED_DIR/cursor (and remove it when the cycle resets).


def _model_health(agent: str, tier: str = "full"):
    """Model-resolvability preflight for one seat/tier, or None when it can't be evaluated.

    Headroom is meaningless if every dispatch dies on model selection: on 2026-08-08 a rotted
    `--model gemini-2.5-pro` pin made EVERY gemini offload exit 1 while this file still reported
    `state: ok` with plenty of units left. Lazy import keeps capacity independent of adapters, and
    any failure returns None (unknown) so an offline box never sheds a working seat.
    """
    try:
        import adapters

        return adapters.model_health(agent, tier)
    except Exception:
        return None


def _unresolvable_tier(agent: str):
    """First (tier, health) whose pinned model the agent's own CLI does not offer, else None.

    Any tier being undispatchable is a seat-level fault: the router picks the mode, so a broken
    `cheap` pin fails just as hard as a broken `full` one. Agents with no catalog probe can never
    reach this — their health always reports resolvable.
    """
    try:
        import adapters

        tiers = adapters.MODEL_TIER_NAMES
    except Exception:
        return None
    for tier in tiers:
        health = _model_health(agent, tier)
        if health and not health.get("resolvable", True):
            return tier, health
    return None


def _gemini_model_health():
    """Back-compat shim for the gemini full tier (kept for existing callers/selftests)."""
    return _model_health("gemini", "full")


def _local_launch(agent: str):
    """Local launch-binary check. A crash in the check is reported as an unchecked result naming
    the exception (it lands in the seat row as `launch`), never as a silent None."""
    try:
        import adapters

        return adapters.local_launch(agent)
    except Exception as exc:  # noqa: BLE001 — a broken check must not shed a seat
        return {
            "agent": agent,
            "checked": False,
            "launchable": True,
            "reason": f"launch check raised {type(exc).__name__}: {exc}"[:240],
        }


def _local_only(agent: str) -> bool:
    """Seats with no hosted keepalive lane: a missing local binary leaves them nothing to run on.
    Hosted-capable seats are never shed here, because their keepalive lane needs no local binary."""
    try:
        import router

        return agent not in set(getattr(router, "KEEPALIVE_AGENTS", ()) or ())
    except Exception:
        return False


def _auth_health(agent: str):
    """Non-billing credential preflight, or None when it can't be evaluated."""
    try:
        import adapters

        return adapters.auth_health(agent)
    except Exception:
        return None


def _tier_models(agent: str) -> dict:
    """{tier: model-or-None} a dispatch would ACTUALLY send, ceiling applied.

    Reports post-ceiling so the snapshot never advertises a model routine routing won't spend:
    a capped seat shows its ceiling model for every tier at or above the cap.
    """
    try:
        import adapters

        return {
            t: adapters.resolve_model(agent, adapters.effective_tier(agent, t))
            for t in adapters.MODEL_TIER_NAMES
        }
    except Exception:
        return {}


def _tier_ceiling(agent: str):
    try:
        import adapters

        return adapters.tier_ceiling(agent)
    except Exception:
        return None


def cursor_polled_state(now: float, directory: Path | None = None) -> tuple[str, str, dict] | None:
    """Cursor's state from its dashboard-API poll, or None when the poll is missing, stale or invalid.

    `--model auto` draws the Auto ("Cursor Models") bucket first; past its limit usage spills into
    the API ("Other Models") bucket, and on-demand spend is off. So the pool is spent only when BOTH
    are at 100% (shed), and the Auto bucket alone reaching WARN_FRAC warns. The billing-cycle end is
    the reset: a poll whose cycle has ended describes the old cycle and is ignored. What clears a
    shed or warn is the next poll after the cycle resets (the poller runs every 10 minutes, whatever
    the state), and the reason prints both buckets and the reset date together.
    """
    import pacing
    import pacing_usage

    directory = pacing_usage.POLL_DIR if directory is None else directory
    path = Path(directory) / "cursor-usage.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None  # no poll yet: the quiet fallback
    except (OSError, ValueError) as exc:
        # A poll that exists but cannot be read is a defect report, not "missing" (contents not logged).
        print(f"capacity: cursor usage poll unreadable ({type(exc).__name__})", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        return None
    # json accepts NaN/Infinity: every field must be a finite number, or the poll is invalid.
    ts, end = _finite_number(data.get("ts")), _finite_number(data.get("cycle_end"))
    auto = _finite_number(data.get("auto_used_percent"))
    api = _finite_number(data.get("api_used_percent"))
    if ts is None or end is None or auto is None or api is None:
        return None
    if now - ts > pacing.STALE_AFTER_SECONDS or ts > now or end <= now:
        return None
    try:
        resets = time.strftime("%Y-%m-%d", time.gmtime(end))
    except (OverflowError, OSError, ValueError):
        return None  # finite but outside the calendar: an invalid poll, not a crash
    auto_frac, api_frac = float(auto) / 100, float(api) / 100
    tag = f"auto {auto_frac * 100:.0f}%, api {api_frac * 100:.0f}%, resets {resets}"
    meta = {
        "policy": "cursor-polled",
        "auto_used_fraction": auto_frac,
        "api_used_fraction": api_frac,
        "cycle_end": int(end),
        "poll_ts": int(ts),
    }
    if auto_frac >= 1.0 and api_frac >= 1.0:
        return SHED, f"cursor /usage poll exhausted: {tag} (on-demand off)", meta
    if auto_frac >= WARN_FRAC:
        return WARN, f"usable but near cursor quota: {tag}", meta
    return OK, f"cursor /usage poll: {tag}", meta


def compute(agent: str, cfg: dict, ccusage_block) -> tuple[str, str, dict]:
    """Return (state, reason, meta) for one agent — ALWAYS three values.

    THE ARITY IS THE CONTRACT, AND IT USED TO BE A COINCIDENCE. `_classify` below has 21 return
    statements; three carry a meta dict and eighteen do not, so how many values a caller could
    unpack depended on WHICH BRANCH RAN. The first branch is the 429-shed check, and `_shed` reads
    a file on the HOST — outside `$ORCH_STATE_DIR`, so pointing that variable at an empty directory
    does not neutralise it. The arity was therefore a property of the MACHINE, not of the code, and
    it bit in BOTH directions:

      * `test_capacity_gate_is_seat_level_not_gemini_special` unpacked three, got two from the shed
        path, and died with `ValueError: not enough values to unpack (expected 3, got 2)` on the
        owner's box while CI — where nothing is shed — stayed green. #141 fixed that one test.
      * `_selftest`'s cursor case unpacked TWO, and would have died the same way the first time a
        metered seat learned to report meta. Nobody had hit it yet; it was the same defect waiting.

    Normalising HERE rather than at the 21 returns is deliberate. A wrapper makes the invariant
    STRUCTURAL: the 22nd return statement somebody adds later cannot reintroduce the defect by
    forgetting, which editing eighteen returns would leave wide open. `_classify` stays free to
    return the short form, which is why those branches are still one line each.
    """
    result = _classify(agent, cfg, ccusage_block)
    if len(result) == 3:
        state, reason, meta = result
        return state, reason, dict(meta or {})
    state, reason = result
    return state, reason, {}


def _classify(agent: str, cfg: dict, ccusage_block):
    """The capacity decision itself. Returns 2 OR 3 values; 429-shed is authoritative.

    Private on purpose: every caller goes through `compute`, which fixes the arity at three. Adding
    a return here needs no ceremony — the short form stays legal precisely because the wrapper, not
    this function, owns the contract.
    """
    if _shed(agent):
        return SHED, _shed_reason(agent)
    # Launch gate: a local-only seat whose launch binary does not exist starts nothing, so every
    # pick of it is a wasted round (aider 47/47, 11-05..11-10). Clears itself: the check runs on
    # every capacity build, independent of dispatch, and the seat returns once the binary exists.
    launch = _local_launch(agent)
    if launch and launch.get("checked") and not launch.get("launchable") and _local_only(agent):
        return (
            SHED,
            f"not launchable: {launch.get('reason')}",
            {
                "policy": "launch-binary-missing",
                "availability": "unavailable_cli_missing",
                "launch": launch,
                "next_action": (
                    f"Install or restore {launch.get('binary')}; the seat returns on the next "
                    f"capacity build once the binary exists (blocking=1 seat, drainable=install)."
                ),
            },
        )
    # Dispatchability gate BEFORE any budget math: a seat whose configured model its own CLI does
    # not offer is unusable at ANY headroom. SHED (not WARN) because router._pick drops
    # shed/unknown outright — reporting `ok` here is what hid the 2026-08-08 gemini breakage.
    # Credential gate, same reasoning as the model gate below: a seat that cannot authenticate
    # burns nothing and completes nothing, so headroom is meaningless. Only an EXPLICIT auth
    # failure sheds; an unrunnable probe leaves the seat alone.
    auth = _auth_health(agent)
    if auth and auth.get("checked") and not auth.get("authenticated", True):
        return (
            SHED,
            f"not authenticated: {auth.get('reason')}",
            {
                "policy": "auth-failed",
                "availability": "unavailable_auth_failed",
                "next_action": (
                    f"Refresh {agent} credentials, then re-check with "
                    f"`python3 capacity.py --json`. The fleet reads the credential FILE, "
                    f"not an interactive login session."
                ),
            },
        )
    unresolvable = _unresolvable_tier(agent)
    if unresolvable:
        tier, health = unresolvable
        return (
            SHED,
            f"model not dispatchable ({tier} tier): {health.get('reason')}",
            {
                "policy": "model-unresolvable",
                "availability": "unavailable_model_unresolved",
                "next_action": (
                    f"Point ORCH_{agent.upper()}_MODEL_{tier.upper()} at a model the "
                    f"{agent} CLI lists (or fix adapters.MODEL_TIERS[{agent!r}]"
                    f"[{tier!r}]); headroom is unusable until then."
                ),
                "unresolvable_tier": tier,
                "configured_model": health.get("model"),
                "advertised_models": health.get("advertised") or [],
            },
        )
    model = cfg["model"]
    if model == "metered":
        if agent == "muse":
            return (
                OK,
                "METERED subscription allowance (observed rolling 5h accounting; provider reset unknown); "
                "subscription-only login, no API/PAYG fallback; 429-shed authoritative",
            )
        # cursor draws a metered monthly pool, but the Auto bucket has headroom even when the API
        # sub-bucket is spent (verified: headless `--model auto` runs with API at 100%). Since
        # 2026-11-29 the dashboard API's own percentages decide (cursor_polled_state); without a
        # fresh poll it stays a usable cheap lane with 429-shed authoritative, as before.
        cursor_poll = cursor_polled_state(time.time())
        if cursor_poll is not None:
            return cursor_poll
        return (
            OK,
            "METERED monthly pool, usable via Auto bucket (use --model auto); 429-shed authoritative"
            " (cursor usage poll missing or stale)",
        )
    if model == "flat":
        return OK, "subscription all-day (flat); 429-shed authoritative; PAYG overflow"
    if model == "ccusage":
        # ccusage -j has no %, so reason over projected tokens vs an OPTIONAL ceiling.
        # No data / no ceiling => OK (usable) with 429-shed as the authoritative limiter —
        # NOT 'unknown', which would wrongly hide the premium seats from the router.
        if ccusage_block is None:
            return OK, "ccusage unavailable; 429-shed authoritative"
        proj = ccusage_block.get("projection") or {}
        proj_tokens = proj.get("totalTokens") or ccusage_block.get("totalTokens") or 0
        proj_cost = proj.get("totalCost")
        cost_tag = f", ~${proj_cost:.0f}" if isinstance(proj_cost, (int, float)) else ""
        limit = cfg.get("block_token_limit")
        if limit:
            frac = proj_tokens / limit
            tag = f"5h proj {proj_tokens / 1e6:.0f}M/{limit / 1e6:.0f}M tok{cost_tag}"
            if frac >= 1.0:
                return SHED, tag
            if frac >= WARN_FRAC:
                return WARN, tag
            return OK, tag
        return (
            OK,
            f"5h proj {proj_tokens / 1e6:.0f}M tok{cost_tag} (no cap set; 429-shed authoritative)",
        )
    if model == "count":
        _, cnt = _ledger_usage(agent, cfg["window"])
        lim = cfg["limit"]
        if cnt >= lim:
            return SHED, f"{cnt}/{lim} requests this {cfg['window']}"
        if cnt >= WARN_FRAC * lim:
            return WARN, f"{cnt}/{lim} requests this {cfg['window']}"
        return OK, f"{cnt}/{lim} requests this {cfg['window']}"
    if model == "dollar":
        cost, _ = _ledger_usage(agent, cfg["window"])
        lim = cfg["limit_usd"]
        if cost >= lim:
            return SHED, f"${cost:.2f}/${lim:.0f} this {cfg['window']}"
        if cost >= WARN_FRAC * lim:
            return WARN, f"${cost:.2f}/${lim:.0f} this {cfg['window']}"
        return OK, f"${cost:.2f}/${lim:.0f} this {cfg['window']}"
    if model == "plan_then_credit":
        # Primary flat plan (count window), then fall to the $ API-credit backstop.
        # Use-it-or-lose-it: stays OK while the plan has headroom; only the credit
        # tier (genuine pay-go) is reported as WARN so the router prefers it last.
        _, cnt = _ledger_usage(agent, cfg["plan_window"])
        plim = cfg["plan_limit"]
        cost, _ = _ledger_usage(agent, cfg["credit_window"])
        clim = cfg["credit_usd"]
        if plim > 0 and cnt < WARN_FRAC * plim:
            return OK, f"plan {cnt}/{plim} req this {cfg['plan_window']}"
        if plim > 0 and cnt < plim:
            return WARN, f"plan {cnt}/{plim} req this {cfg['plan_window']} (near plan cap)"
        # plan exhausted (or plim==0 => chat-only Pro) -> API-credit backstop
        if cost >= clim:
            return SHED, f"plan + ${clim:.0f} API credit both exhausted"
        return WARN, f"plan spent; on API credit ${cost:.2f}/${clim:.0f}"
    if model == "windowed_prepaid":
        # Resolvability was already gated above for every agent; here we only REPORT what a
        # dispatch would actually send, per tier, so model drift is visible in the snapshot.
        configured_model = (_model_health(agent, "full") or {}).get("model")
        now = time.time()
        window_seconds = _WINDOW_SECONDS["5h"]
        weekly_seconds = _WINDOW_SECONDS["weekly"]
        used_5h = 0.0
        used_weekly = 0.0
        used_this_block = 0.0

        block_start = now - (now % window_seconds)

        if LEDGER.exists():
            for line in LEDGER.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("agent") != agent:
                    continue
                ts = r.get("ts", 0)
                if not isinstance(ts, (int, float)):
                    continue
                if ts > now:
                    continue
                if r.get("event") == "complete":
                    continue

                units = _estimate_gemini_units(r)

                if (now - ts) <= window_seconds:
                    used_5h += units
                if (now - ts) <= weekly_seconds:
                    used_weekly += units
                if ts >= block_start:
                    used_this_block += units

        w_cap = cfg["window_soft_cap"]
        wk_cap = cfg["weekly_soft_cap"]
        reserve_fraction = max(0.0, min(0.9, float(cfg.get("reserve_fraction") or 0.0)))
        reserve_units = w_cap * reserve_fraction
        drain_seconds = max(0, int(cfg.get("drain_minutes") or 0) * 60)
        drain_start = max(0, window_seconds - drain_seconds)
        elapsed = int(now - block_start)
        minutes_to_refresh = int(round((window_seconds - elapsed) / 60))
        availability = "usable"
        next_action = (
            "Use Gemini for substantial, self-contained reasoning work when it is the best fit."
        )

        if elapsed >= drain_start and used_this_block < w_cap:
            policy = "drain"
        elif reserve_units and used_this_block >= max(0.0, w_cap - reserve_units):
            policy = "reserve"
        else:
            policy = "steady"

        if used_weekly >= wk_cap:
            state = WARN
            policy = "weekly-soft-cap"
            availability = "usable_soft_constrained"
            reason = (
                f"usable but weekly soft-budget constrained: weekly soft budget reached "
                f"{used_weekly:.1f}/{wk_cap:.0f} estimated units; no 429/shed flag present"
            )
            next_action = (
                "Prefer ok seats; use Gemini only for substantial good-fit work. "
                "Do not treat it as broken unless a 429/shed/auth failure appears."
            )
        elif used_5h >= w_cap:
            state = WARN
            policy = "window-soft-cap"
            availability = "usable_soft_constrained"
            reason = (
                f"usable but 5h soft-budget constrained: 5h soft budget reached "
                f"{used_5h:.1f}/{w_cap:.0f} estimated units; "
                f"~{minutes_to_refresh} min to window refresh; no 429/shed flag present"
            )
            next_action = (
                "Prefer ok seats until the 5h window refreshes; use Gemini only for substantial "
                "good-fit work. Do not treat it as broken unless a 429/shed/auth failure appears."
            )
        elif used_weekly >= WARN_FRAC * wk_cap:
            state = WARN
            availability = "usable_soft_constrained"
            reason = f"usable but near weekly soft budget: {used_weekly:.1f}/{wk_cap:.0f} estimated units"
            next_action = (
                "Prefer ok seats for marginal work; keep Gemini for substantial good-fit tasks."
            )
        elif used_5h >= WARN_FRAC * w_cap:
            state = WARN
            availability = "usable_soft_constrained"
            reason = (
                f"usable but near 5h soft budget: {used_5h:.1f}/{w_cap:.0f} estimated units; "
                f"~{minutes_to_refresh} min to window refresh"
            )
            next_action = (
                "Prefer ok seats for marginal work; keep Gemini for substantial good-fit tasks."
            )
        elif policy == "reserve":
            state = WARN
            availability = "usable_reserve"
            reason = (
                f"reserve mode: {used_5h:.1f}/{w_cap:.0f} estimated units (5h), "
                f"{used_weekly:.1f}/{wk_cap:.0f} weekly; hold ~{reserve_units:.1f} unit(s) for later"
            )
            next_action = (
                "Prefer normal ok seats; keep Gemini available for substantial fallback work."
            )
        else:
            state = OK
            suffix = (
                "drain mode: spend suitable AGY work before 5h refresh"
                if policy == "drain"
                else "steady windowed compute"
            )
            if policy == "drain":
                availability = "usable_drain"
                next_action = "Spend suitable Gemini work before the 5h window refresh wastes remaining headroom."
            reason = (
                f"{used_5h:.1f}/{w_cap:.0f} estimated units (5h), "
                f"{used_weekly:.1f}/{wk_cap:.0f} weekly; {suffix}"
            )

        import pacing_usage

        polled = pacing_usage.polled_usage(agent, now) if agent == "gemini" else {"poll": {}}
        poll = polled.get("poll") or {}
        if poll.get("fresh") and polled.get("used_fraction") is not None:
            weekly_frac = float(polled["used_fraction"])
            short_raw = polled.get("short_used_fraction")
            short_frac = float(short_raw) if isinstance(short_raw, (int, float)) else 0.0
            short_tag = (
                f"{short_frac * 100:.0f}% 5h, " if isinstance(short_raw, (int, float)) else ""
            )
            if weekly_frac >= 1.0 or short_frac >= 1.0:
                state = SHED
                policy = "weekly-polled-cap" if weekly_frac >= 1.0 else "window-polled-cap"
                availability = "unavailable_quota_exhausted"
                reason = f"agy /usage poll exhausted: {short_tag}{weekly_frac * 100:.0f}% weekly"
                next_action = (
                    "Wait for the polled Gemini quota window to reset before routing work here."
                )
            elif weekly_frac >= WARN_FRAC or short_frac >= WARN_FRAC:
                state = WARN
                policy = "weekly-polled-warn" if weekly_frac >= WARN_FRAC else "window-polled-warn"
                availability = "usable_soft_constrained"
                reason = f"usable but near polled quota: {short_tag}{weekly_frac * 100:.0f}% weekly"
                next_action = (
                    "Prefer ok seats for marginal work; keep Gemini for substantial good-fit tasks."
                )
            else:
                state = OK
                policy = "steady"
                availability = "usable"
                reason = f"agy /usage poll: {short_tag}{weekly_frac * 100:.0f}% weekly"
                next_action = (
                    "Use Gemini for substantial, self-contained reasoning work when it is the "
                    "best fit."
                )

        return (
            state,
            reason,
            {
                "policy": policy,
                "availability": availability,
                "next_action": next_action,
                "configured_model": configured_model,  # what a dispatch would actually send to agy
                "used_5h": used_5h,
                "used_weekly": used_weekly,
                "used_this_block": used_this_block,
                "estimated_units_5h": used_5h,
                "estimated_units_weekly": used_weekly,
                "window_soft_cap": w_cap,
                "weekly_soft_cap": wk_cap,
                "soft_units_5h": w_cap,
                "soft_units_weekly": wk_cap,
                "elapsed_in_window": elapsed,
                "minutes_to_window_refresh": minutes_to_refresh,
            },
        )
    return UNKNOWN, "no capacity model for agent"


def _capability_heartbeat(event_type: str, **kw) -> None:
    """Record that the windowed-capacity policy ran. Lazy import + never raises: capacity is the
    first thing the tick computes, and a capability-ledger problem must not be able to stop it."""
    try:
        import capabilities

        capabilities.production_heartbeat("windowed-capacity-policy", event_type, **kw)
    except Exception:
        pass


def experiment_pacing(snapshot: dict) -> dict[str, str]:
    """Consume #668 pacing if present; preserve shared-pool limits otherwise."""
    result = {}
    for agent, row in (snapshot.get("agents") or {}).items():
        state = row.get("pacing_state", row.get("pacing", row.get("state", "unknown")))
        if isinstance(state, dict):
            state = state.get("state", "unknown")
        if row.get("state", "ok") != "ok":
            state = row["state"]
        pool_ids = [
            key
            for key, definition in execution_profiles.CAPACITY_POOLS.items()
            if definition.get("agent") == agent
        ]
        for pool_id in pool_ids:
            pool = (snapshot.get("pools") or {}).get(pool_id, {})
            pool_state = pool.get("pacing_state", pool.get("state", "ok"))
            if pool_state != "ok":
                state = f"{pool_id}={pool_state}"
        result[agent] = state
    return result


def build(ccusage_block=None, *, record_pacing: bool = False) -> dict:
    # Infrastructure capability: exercised once per tick as a PHASE, never selected for a task, so
    # it records use here rather than through a routing matcher. Inert outside an active tick.
    _capability_heartbeat("invocation", ref="capacity.build")
    if ccusage_block is None:
        ccusage_block = _ccusage_active_block()
    import pacing_usage

    now = time.time()
    usage_data = pacing_usage.usage_snapshot(now)
    # Per-build context preserves the single-argument _shed seam and isolates concurrent builds.
    token = _BUILD_PACING_USAGE.set(usage_data)
    try:
        agents = {}
        for agent, cfg in AGENTS.items():
            state, reason, meta = compute(agent, cfg, ccusage_block)
            agents[agent] = {
                "state": state,
                "reason": reason,
                "account": cfg["account"],
                "model": cfg["model"],  # Capacity accounting model; CLI models live in tier_models.
                "window": cfg["window"],
                # What a dispatch would actually send, per tier — so a rotted pin is visible in the
                # snapshot itself rather than only at dispatch time. None => CLI default applies.
                "tier_models": _tier_models(agent),
                "tier_ceiling": _tier_ceiling(
                    agent
                ),  # None => uncapped; else routine spend stops here
                "auth": (_auth_health(agent) or {}),  # {} => not evaluable; never read as a failure
                "launch": (_local_launch(agent) or {}),  # checked=False => unknown, never "missing"
                **(meta or {}),
            }
    finally:
        _BUILD_PACING_USAGE.reset(token)
    pacing_fyi = pacing_usage.integrate(
        agents, now=now, handoff=HANDOFF, record=record_pacing, usage_data=usage_data
    )
    proj = (ccusage_block or {}).get("projection") or {}
    base = {
        "pacing_fyi": pacing_fyi,
        "generated_at": int(time.time()),
        "ccusage_active": (
            {"proj_tokens": proj.get("totalTokens"), "proj_cost": proj.get("totalCost")}
            if ccusage_block
            else None
        ),
        "agents": agents,
    }
    base.update(
        profile_capacity_snapshot(
            base,
            pool_usage=profile_pool_usage_from_ledger(),
        )
    )
    return base


def _selftest():
    global SHED_DIR
    import pacing_usage
    import rate_incidents

    original_shed_dir = SHED_DIR
    original_poll_dir = pacing_usage.POLL_DIR
    original_incident_paths = (
        rate_incidents.HANDOFF,
        rate_incidents.INCIDENT_FILE,
        rate_incidents.LOCK_FILE,
        rate_incidents.SHED_DIR,
    )
    selftest_shed_dir = Path(tempfile.mkdtemp(prefix="capacity-shed-selftest-"))
    SHED_DIR = selftest_shed_dir
    pacing_usage.POLL_DIR = selftest_shed_dir / "usage-poll"
    # `_shed` serializes cleanup through the incident writer's lock.  Keep that lock and the
    # marker under the disposable self-test directory too; otherwise this isolated check reaches
    # a real (and, in CI, read-only) handoff directory.
    rate_incidents.HANDOFF = selftest_shed_dir
    rate_incidents.INCIDENT_FILE = selftest_shed_dir / "rate-limit-incidents.ndjson"
    rate_incidents.LOCK_FILE = selftest_shed_dir / "rate-limit-incidents.ndjson.lock"
    rate_incidents.SHED_DIR = selftest_shed_dir
    # The self-test's seats are fixtures: the launch-binary gate reads this machine's filesystem
    # (CI has no vibe binary), so it is off here exactly as tests/conftest.py turns it off.
    original_launch_check = os.environ.get("ORCH_LAUNCH_CHECK")
    os.environ["ORCH_LAUNCH_CHECK"] = "0"

    def blk(toks):
        return {"isActive": True, "projection": {"totalTokens": toks, "totalCost": 100.0}}

    # Redirect the full shed-marker directory rather than stubbing `_shed`: the self-test remains
    # isolated from every live provider marker while its final cases still exercise the real marker
    # predicate and expiry behavior.
    try:
        _selftest_body(blk)
    finally:
        SHED_DIR = original_shed_dir
        pacing_usage.POLL_DIR = original_poll_dir
        (
            rate_incidents.HANDOFF,
            rate_incidents.INCIDENT_FILE,
            rate_incidents.LOCK_FILE,
            rate_incidents.SHED_DIR,
        ) = original_incident_paths
        shutil.rmtree(selftest_shed_dir, ignore_errors=True)
        if original_launch_check is None:
            os.environ.pop("ORCH_LAUNCH_CHECK", None)
        else:
            os.environ["ORCH_LAUNCH_CHECK"] = original_launch_check


def _selftest_body(blk):
    # ccusage seat with NO ceiling => OK regardless of token volume (429-shed is the limiter)
    assert compute("codex", AGENTS["codex"], blk(50_000_000))[0] == OK
    # ccusage unavailable => OK (NOT unknown) — the fix that keeps the premium seats usable
    assert compute("codex", AGENTS["codex"], None)[0] == OK
    # WITH a configured ceiling, projected tokens drive ok/warn/shed
    capped = dict(AGENTS["codex"], block_token_limit=100_000_000)
    assert compute("codex", capped, blk(50_000_000))[0] == OK
    assert compute("codex", capped, blk(85_000_000))[0] == WARN
    assert compute("codex", capped, blk(120_000_000))[0] == SHED
    # cursor is METERED now: OK unless 429-shed (no reliable quota API); route table deprioritizes it
    cur_state, cur_reason, _cur_meta = compute("cursor", AGENTS["cursor"], None)
    assert cur_state == OK and "METERED" in cur_reason, (
        cur_state,
        cur_reason,
    )  # usable metered lane (Auto bucket)
    assert compute("vibe", AGENTS["vibe"], None)[0] == OK  # vibe flat sub is ok unless shed
    # Unit estimation tests
    assert _estimate_gemini_units({"task_type": "implement"}) == 4.0
    assert _estimate_gemini_units({"task_type": "testgen"}) == 4.0
    assert _estimate_gemini_units({"task_type": "review"}) == 2.0
    assert _estimate_gemini_units({"task_type": "polish"}) == 2.0
    assert _estimate_gemini_units({"task_type": "mechanical"}) == 2.0
    assert _estimate_gemini_units({"event": "complete"}) == 0.0
    assert _estimate_gemini_units({}) == 1.0

    # Gemini prepaid compute tests using temporary ledger and pinned time.
    global LEDGER
    old_ledger = LEDGER
    tmp = Path(tempfile.mkdtemp(prefix="capacity-gemini-selftest-"))
    LEDGER = tmp / "capacity-ledger.ndjson"
    original_time = time.time
    original_health = _model_health
    original_auth = _auth_health
    try:
        # Auth gate: an EXPLICIT credential failure sheds the seat regardless of headroom.
        globals()["_auth_health"] = lambda agent: {
            "agent": agent,
            "authenticated": False,
            "checked": True,
            "reason": "Error: Authentication required. Please run 'agent login'",
        }
        st, rs, mt = compute("cursor", AGENTS["cursor"], None)
        assert st == SHED and mt["availability"] == "unavailable_auth_failed", (st, rs, mt)
        assert "not authenticated" in rs, rs
        # An UNRUNNABLE probe must not shed: checked=False is unknown, not failure.
        globals()["_auth_health"] = lambda agent: {
            "agent": agent,
            "authenticated": True,
            "checked": False,
            "reason": "no probe",
        }
        assert compute("cursor", AGENTS["cursor"], None)[0] == OK, "unknown auth must not shed"
        globals()["_auth_health"] = lambda agent: None
        assert compute("cursor", AGENTS["cursor"], None)[0] == OK, "None auth must not shed"
        # Pin the model preflight so the budget cases below stay offline+deterministic.
        globals()["_model_health"] = lambda agent, tier="full": {
            "agent": agent,
            "tier": tier,
            "model": "gemini-3.1-pro-high",
            "resolvable": True,
            "advertised": ["gemini-3.1-pro-high"],
            "reason": "selftest",
            "source": "pinned_default",
        }
        gem_cfg = dict(
            AGENTS["gemini"],
            window_soft_cap=8.0,
            weekly_soft_cap=20.0,
            reserve_fraction=0.25,
            drain_minutes=90,
        )
        fixed_now = 1_800_000.0
        block_start = fixed_now - (fixed_now % _WINDOW_SECONDS["5h"])
        early_now = block_start + 1200
        time.time = lambda: early_now

        # Empty ledger -> OK, steady.
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == OK and meta["policy"] == "steady", (state, meta)

        # Future timestamps are ignored instead of poisoning the current window.
        LEDGER.write_text(
            json.dumps(
                {"ts": early_now + 3600, "agent": "gemini", "count": 1, "task_type": "implement"}
            )
            + "\n"
        )
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == OK and meta["used_5h"] == 0.0, (state, reason, meta)

        # Early window at reserve threshold -> WARN/reserve.
        recs = [
            {"ts": block_start + 100, "agent": "gemini", "count": 1, "task_type": "implement"},
            {"ts": block_start + 200, "agent": "gemini", "count": 1, "task_type": "review"},
        ]
        LEDGER.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == WARN and meta["policy"] == "reserve", (state, reason, meta)
        assert meta["used_this_block"] == 6.0

        # Late window with remaining budget -> OK/drain, so the router can spend suitable work.
        time.time = lambda: block_start + _WINDOW_SECONDS["5h"] - 60
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == OK and meta["policy"] == "drain", (state, reason, meta)

        # 5h soft cap reached -> WARN/window-soft-cap, not SHED; 429 flag is the hard limiter.
        recs = [
            {"ts": block_start + 1000 * i, "agent": "gemini", "count": 1, "task_type": "implement"}
            for i in range(2)
        ]
        LEDGER.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == WARN and meta["policy"] == "window-soft-cap", (state, reason, meta)

        # Weekly soft cap reached outside the current 5h window -> WARN/weekly-soft-cap.
        old_ts = early_now - (_WINDOW_SECONDS["5h"] + 3600)
        recs = [
            {"ts": old_ts - 60 * i, "agent": "gemini", "count": 1, "task_type": "implement"}
            for i in range(5)
        ]
        LEDGER.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
        time.time = lambda: early_now
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == WARN and meta["policy"] == "weekly-soft-cap", (state, reason, meta)

        # The healthy path names the model a dispatch would actually send (drift is visible).
        LEDGER.write_text("")
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == OK and meta["configured_model"] == "gemini-3.1-pro-high", meta

        # PREFLIGHT (2026-08-08): an unresolvable model sheds the seat even on an EMPTY ledger,
        # where the budget math alone would have said `ok`. This is the regression that let a
        # rotted gemini-2.5-pro pin report full headroom while every dispatch exited 1.
        def _broken(agent, tier="full"):
            if tier != "cheap":
                return {
                    "agent": agent,
                    "tier": tier,
                    "model": "gemini-3.1-pro-high",
                    "resolvable": True,
                    "advertised": ["gemini-3.1-pro-high"],
                    "reason": "ok",
                    "source": "pinned_default",
                }
            return {
                "agent": agent,
                "tier": tier,
                "model": "gemini-2.5-pro",
                "resolvable": False,
                "advertised": ["gemini-3.1-pro-high"],
                "source": "pinned_default",
                "reason": "gemini-2.5-pro is not advertised by gemini",
            }

        globals()["_model_health"] = _broken
        state, reason, meta = compute("gemini", gem_cfg, None)
        assert state == SHED, (state, reason, meta)  # not OK, and not merely WARN
        assert meta["availability"] == "unavailable_model_unresolved", meta
        assert meta["unresolvable_tier"] == "cheap", meta  # ANY broken tier sheds the seat
        assert meta["configured_model"] == "gemini-2.5-pro" and "not advertised" in reason, (
            reason,
            meta,
        )
        # The gate is seat-level, not gemini-special: it applies to every agent uniformly.
        state_c, reason_c, meta_c = compute("codex", AGENTS["codex"], None)
        assert state_c == SHED and meta_c["unresolvable_tier"] == "cheap", (state_c, meta_c)
        # An unreadable model list must NOT shed a working seat (offline box / CLI absent).
        globals()["_model_health"] = lambda agent, tier="full": None
        assert (
            compute("gemini", gem_cfg, None)[0] == OK
        ), "unknown model list must not shed the seat"
        assert (
            compute("codex", AGENTS["codex"], None)[0] == OK
        ), "unknown must not shed codex either"
    finally:
        globals()["_model_health"] = original_health
        globals()["_auth_health"] = original_auth
        time.time = original_time
        LEDGER = old_ledger
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)
    # plan_then_credit (generic two-tier seat; no fleet agent uses it since aider's removal 2026-11-11)
    two_tier = {
        "account": "example-plan",
        "model": "plan_then_credit",
        "plan_limit": 2000,
        "plan_window": "daily",
        "credit_usd": 25.0,
        "credit_window": "monthly",
        "window": "daily",
    }
    assert compute("example", two_tier, None)[0] == OK
    # chat-only plan (plan_limit=0) with credit left => WARN (pay-go backstop only)
    chat_only = dict(two_tier, plan_limit=0)
    assert compute("example", chat_only, None)[0] == WARN, compute("example", chat_only, None)
    # plan exhausted + credit exhausted => SHED
    broke = dict(two_tier, plan_limit=0, credit_usd=0.0)
    assert compute("example", broke, None)[0] == SHED, compute("example", broke, None)
    # A legacy empty marker remains authoritative, while an expired JSON cooldown does not.
    flag = SHED_DIR / "codex"
    flag.touch()
    try:
        state, reason, _meta = compute("codex", AGENTS["codex"], None)
        assert state == SHED, (state, reason)  # 429-shed wins even with no data
        # ...and says it is manual and how to clear it, since nothing else will.
        assert "manual marker" in reason and f"remove {flag}" in reason, reason
        # A JSON cooldown names its expiry (UTC), its incident and category, and its drain.
        expires_at = int(time.time()) + 3600
        flag.write_text(
            json.dumps(
                {
                    "expires_at": expires_at,
                    "reset_at": expires_at,
                    "incident_id": "i1",
                    "category": "quota",
                }
            )
        )
        state, reason, _meta = compute("codex", AGENTS["codex"], None)
        assert state == SHED and f"shed until {utc_stamp(expires_at)}" in reason, reason
        assert "provider's stated reset" in reason and "quota incident i1" in reason, reason
        flag.write_text(json.dumps({"expires_at": time.time() - 1}))
        assert not _shed("codex") and not flag.exists()
    finally:
        pass
    # muse (#612): bounded metered subscription capacity, never a free/unlimited flat seat.
    assert AGENTS["muse"]["model"] == "metered" and agent_tiers()["muse"] == "flat"
    _orig_auth, _orig_shed = globals()["_auth_health"], globals()["_shed"]
    try:
        globals()["_shed"] = lambda agent: False
        globals()["_auth_health"] = lambda agent: {
            "agent": agent,
            "checked": True,
            "authenticated": False,
            "reason": "subs_active false",
        }
        assert _classify("muse", AGENTS["muse"], None)[0] == SHED, "inactive subscription must shed"
        globals()["_auth_health"] = lambda agent: {
            "agent": agent,
            "checked": True,
            "authenticated": True,
            "reason": "active",
        }
        assert _classify("muse", AGENTS["muse"], None)[0] == OK, "an active login keeps the seat"
        globals()["_auth_health"] = lambda agent: None
        assert _classify("muse", AGENTS["muse"], None)[0] == OK, "unmeasurable must not shed"
    finally:
        globals()["_auth_health"], globals()["_shed"] = _orig_auth, _orig_shed
    print(
        "capacity.py selftest: OK (4-state enum, shed override naming its drain, METERED cursor pool, count/dollar/windowed-prepaid capacity, muse login gate)"
    )


def main(argv):
    if "--selftest" in argv:
        _selftest()
        return 0
    if argv and argv[0] == "tier-ceiling-exports":
        print("\n".join(tier_ceiling_exports()))
        return 0
    if argv and argv[0] == "calibrate-codex":
        import pacing_usage

        ok, message = pacing_usage.calibrate(
            pacing_usage.read_rows(HANDOFF / "rate-limit-incidents.ndjson"),
            pacing_usage.read_rows(HANDOFF / "pacing-usage-samples.ndjson"),
            pacing_usage.CALIBRATION_FILE,
        )
        print(message)
        return 0 if ok else 1
    if argv and argv[0] == "pacing-report":
        import pacing_usage

        # report() renders the selected Claude source's age and cap provenance,
        # including an independently aged ccusage fallback when desktop is stale.
        now = time.time()
        previous = pacing_usage.read_json(HANDOFF / "capacity.json") or {}
        current = {
            "agents": {
                pool: {"state": "ok", "reason": "pacing report"} for pool in ("codex", "claude")
            }
        }
        current["pacing_fyi"] = pacing_usage.integrate(
            current["agents"], now=now, handoff=HANDOFF, previous=previous
        )
        print(pacing_usage.report(HANDOFF, now=now, current=current, previous=previous))
        return 0
    if argv and argv[0] == "pick-agent":
        import argparse

        import router

        parser = argparse.ArgumentParser()
        parser.add_argument("--candidates", required=True)
        parser.add_argument("--task-type", default="implement")
        args = parser.parse_args(argv[1:])
        snapshot = build()
        choice = router.select_agent(
            args.task_type,
            snapshot,
            only=set(args.candidates.split(",")),
            learned=(router.learned_ranks() or {}).get(args.task_type),
        )
        if choice is None:
            print("unmeasured: no dispatchable candidate", file=sys.stderr)
            return 1
        print(choice["agent"])
        decision = choice.get("pacing_decision") or {
            "policy": "legacy (pacing unmeasured in selected tier)",
            "candidates": [
                {"agent": agent, **snapshot.get("agents", {}).get(agent, {})}
                for agent in args.candidates.split(",")
            ],
        }
        # Host relay must use these tokens (not nested pacing alone): #891's neutral
        # Cursor puts routing_weight on the candidate while pacing is absent.
        import rate_incidents

        try:
            decision["log_fields"] = rate_incidents.relay_log_fields_from_decision(
                decision, candidates=args.candidates
            )
        except ValueError as exc:
            # Log formatting must not turn a valid non-relay selection into failure.
            print(f"Relay log fields unavailable: {exc}", file=sys.stderr)
        print(json.dumps(decision), file=sys.stderr)
        return 0
    HANDOFF.mkdir(parents=True, exist_ok=True)
    snap = build(record_pacing=True)
    OUT.write_text(json.dumps(snap, indent=2) + "\n")
    for message in snap.get("pacing_fyi", []):
        print(message, file=sys.stderr)
    if os.environ.get("ORCH_BILLING_PROBE", "1") != "0":
        # A seat held for a billing refusal is probed here, after the snapshot is written (owner 2026-11-24).
        try:
            import rate_incidents

            for row in rate_incidents.probe_billing_holds():
                if row["probe"] != "not_due":
                    print(f"billing hold probe: {json.dumps(row, sort_keys=True)}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001  (a probe never fails the snapshot)
            print(f"billing hold probe failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    if os.environ.get("ORCH_MODEL_REFUSAL_PROBE", "1") != "0":
        # A model the transport refused is held from automatic selection until this probe answers
        # (2026-12-13). Its two numbers print every snapshot: held models and probes due now.
        try:
            import rate_incidents

            for row in rate_incidents.probe_model_refusals():
                if row["probe"] != "not_due":
                    print(
                        f"model refusal probe: {json.dumps(row, sort_keys=True)}", file=sys.stderr
                    )
            counts = rate_incidents.model_refusal_counts()
            print(
                f"model refusals: refused {counts['refused_models']}, "
                f"probe due {counts['probe_due']}",
                file=sys.stderr,
            )
        except Exception as exc:  # noqa: BLE001  (a probe never fails the snapshot)
            print(f"model refusal probe failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    print(json.dumps(snap, indent=2))
    return 0


def pacing_report(now: float | None = None) -> dict:
    """The #668 pass numbers as data (read-only; no integrate, no ledger write)."""
    import pacing_usage

    return pacing_usage.pass_numbers(HANDOFF, time.time() if now is None else now)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
