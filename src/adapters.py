#!/usr/bin/env python3
"""adapters.py — uniform dispatch interface over the heterogeneous agent CLIs.

build_command(agent, prompt, mode, cwd=...) -> argv ; dispatch(...) -> result + ledger row.
Reflects PR #2350 Rev-2b/2c/2d:
  - cursor has TWO modes: 'composer' (metered subscription; capacity.py marks cursor NOT free) and
    'frontier:<model>' which draws the metered mid-tier pool (LOCAL_POLICY.md). Per Rev-2d the router
    sequences composer-first then drains the prepaid frontier pool LATER in the cycle
    (use-it-or-lose-it), so the adapter just executes whichever mode it's handed.
  - gemini via agy (Antigravity) is LANE-READY as of 1.0.8 — headless `-p` print mode
    verified, auth auto-loads from the real macOS keychain/home context while mutable app data is
    redirected with `--gemini_dir`; now wired into the route table.
Simple/legible (design §11). `--selftest` validates command construction offline.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import execution_profiles
import model_table
import worktree_git

HOME = Path.home()
HANDOFF = Path(os.environ.get("HANDOFF_DIR", HOME / ".codex" / "handoff"))
LEDGER = HANDOFF / "capacity-ledger.ndjson"
LOCAL_RUNTIME = Path(os.environ.get("ORCH_LOCAL_RUNTIME", HOME / ".codex" / "orchestrator"))
AGENT_RUNTIME = Path(os.environ.get("ORCH_AGENT_RUNTIME_DIR", LOCAL_RUNTIME / "agent-runtime"))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


# Router emits a `mode` token per assignment: cursor -> 'composer'|'frontier'[:model];
# others -> 'cheap'|'mid'|'full'. A tier with no pinned id passes NO --model and lets the agent
# default (safe, never wrong). Every pinned id is validated against the CLI's own catalog where a
# probe exists (see MODEL_CATALOG_PROBES) so a vendor rename degrades instead of killing the seat.
#
# Tier research 2026-10-03 (verified against current OpenAI model docs):
#   codex  — Sol 6.1 is the current flagship, Terra 5.6 remains the workhorse,
#            and Luna 6 is the current fast/cheap rung. Astra 6 remains an
#            explicit assessment/escalation profile rather than a routine tier.
#   claude — Claude 5 family: Opus 5.5 flagship (moved from Opus 5 on 2026-09-22), Sonnet 5.5 mid
#            (moved from Sonnet 5 on 2026-09-30),
#            Haiku 4.5 cheap.
#   gemini — Gemini 4 Argon is the FULL tier only (2026-10-15; it replaces the Pro slot, which agy no
#            longer serves). cheap/mid run 4 Hydrogen (low/high; 3.8 Flash until 2026-11-15), matching the other families: the
#            routine tiers run the smaller, cheaper model and only `full` runs the frontier model
#            (codex Luna/Terra/Sol, claude Haiku/Sonnet/Opus). Argon bills ~1.3x Hydrogen per token
#            (~2.7x after 2026-11-30); since agy 1.5.9 every Gemini model draws ONE shared quota
#            group (Orchestrator#1387), so routine reads and edits still must not spend Argon. Argon low/medium remain registered and explicitly
#            requestable. These are requested CLI identities; advertisement alone does not attest
#            the provider-resolved model or quality.
#   vibe   — Mistral merged its coding line into ONE model (mistral-medium-3.5, 256k, replaced
#            Devstral 2 as the Vibe default). No tiers to pin; the CLI default is correct.
#   cursor — has real tiers, but `cursor-agent --list-models` needs auth that is currently absent
#            on this box. Left EMPTY deliberately: cursor draws a metered mid-tier pool (LOCAL_POLICY.md) and the historic
#            burn came from an unpinned frontier default, so guessed ids are the one thing not to
#            ship here. Populate from the live probe once `agent login` is restored.
# vibe is a single-model lane, so it has no tier map -- but the model IS known. Kept as a named
# constant so `test_vibe_model_matches_local_config` can check it against the CLI's own config and
# fail if either drifts. Empty MODEL_TIERS below means "no tiers to pin", never "model unknown".
VIBE_MODEL = model_table.single_model("vibe")
# muse: the model the CLI STARTED on for the owner's Power plan (`run_model_configured`, source=startup,
# 2026-10-15). Named, request-side identity only; never provenance (see `model_identity`).
MUSE_MODEL = model_table.single_model("muse")

# DERIVED from the shared model table (model_table.TABLE_JSON; source of truth is
# stranske/Workflows .github/agents/model-table.json, which hosted runners read at run time).
# Edit the table, never this map. codex/claude/gemini pin a model per tier; the other seats run one
# model each (VIBE_MODEL, MUSE_MODEL, CURSOR_COMPOSER_MODEL) and keep an empty map,
# which means "no tiers to pin", never "model unknown".
MODEL_TIERS: dict[str, dict[str, str]] = {
    agent: model_table.tier_models(agent)
    for agent in ("codex", "claude", "gemini", "cursor", "vibe", "muse")
}
MODEL_TIER_NAMES = ("cheap", "mid", "full")  # ordered cheap -> expensive; the ceiling relies on it

# Routine Claude work has no default Sonnet ceiling (owner direction 2026-10-25).
# Explicit ORCH_<AGENT>_MAX_TIER caps remain available, as do the ordinary capacity
# and shared-pool checks. Tier choice never establishes a Closer role qualification.
AGENT_TIER_CEILING: dict[str, str] = {}
CURSOR_FRONTIER_DEFAULT = None  # require explicit 'frontier:<model>'; bare 'frontier' is unsafe
# Owner policy: cursor runs Composer and only Composer. Pinned by id because omitting --model
# selects `auto`, which is NOT Composer — it routes across every frontier model cursor advertises.
CURSOR_COMPOSER_MODEL = os.environ.get(
    "ORCH_CURSOR_COMPOSER_MODEL", ""
).strip() or model_table.single_model("cursor")

# Agents whose CLI can enumerate its own models. Used to validate a pin before dispatch and to
# auto-resolve a replacement after a vendor rename. Agents absent here are never "unresolvable":
# an unprobeable CLI is UNKNOWN, and unknown must never shed a working seat.
MODEL_CATALOG_PROBES: dict[str, list[str]] = {
    "gemini": ["agy", "models"],
    "cursor": ["cursor-agent", "--list-models"],
}
# Credential files the probe must load, mirroring what dispatcher's wrapper sources at dispatch
# time (dispatcher.AGENT_ENV_FILES owns the dispatch-side copy; adapters can't import it without a
# cycle). Without this a probe run from a scrubbed/launchd env just reports 'Authentication
# required' and the catalog reads as UNKNOWN — safe, but useless.
MODEL_PROBE_ENV_FILES: dict[str, Path] = {
    "cursor": HOME / ".cursor" / "cursor-agent.env",
}

# Cheap, NON-BILLING "am I logged in?" checks. A lapsed credential fails exactly like the 2026-08-08
# model rot did — every dispatch dies, capacity keeps saying `ok` — so it gets the same pre-dispatch
# gate. Only commands that spend no tokens belong here: `claude -p` / `codex exec` would bill on
# every capacity poll, so those seats stay unchecked (documented, not silently omitted). gemini needs
# no entry: `agy models` is already a server call, so the catalog probe fails closed on bad auth.
# Probes differ in STRENGTH, and conflating them is false assurance:
#   "validates" — the command round-trips the credential to the server, so a dead key is caught.
#   "presence"  — the command only confirms a credential EXISTS. Verified 2026-08-09:
#                 `claude auth status` reports {"loggedIn": true} for a deliberately bogus token,
#                 and `cursor-agent status` reports "logged in" with a dead key. A presence probe
#                 catches a MISSING credential and nothing more; it would NOT have caught the
#                 revoked-token case, so it must never be reported as a clean bill of health.
# Only NON-BILLING commands may appear here (guarded by a test): `claude -p` / `codex exec` would
# bill on every capacity poll. gemini needs no entry — `agy models` is already a server call, so
# the catalog probe fails closed on bad auth.
AUTH_PROBES: dict[str, dict] = {
    # cursor: --list-models exercises the key (proven: an invalid key is rejected). NOT `status`,
    # which answers about the interactive session the headless lane never reads.
    "cursor": {"cmd": ["cursor-agent", "--list-models"], "strength": "validates"},
    # codex: 0.1s vs 12.2s for `codex doctor` (which scans every rollout file). PRESENCE IS
    # PERMANENT here, investigated and closed 2026-08-22 — not a pending upgrade. The CLI exposes
    # no non-billing round-trip: its whole command set is exec/review/login/logout/mcp/plugin/
    # app-server/doctor/sandbox/debug/apply/resume, `login` has only `status`, and the sole
    # server-touching alternative is `exec`, which BILLS. `doctor` is local and 12.2s.
    "codex": {
        "cmd": ["codex", "login", "status"],
        "strength": "presence",
        "limit": "permanent: codex exposes no non-billing round-trip (only `login status`, "
        "local `doctor`, or billing `exec`) — re-probed 2026-08-22",
    },
    # claude: PRESENCE IS PERMANENT here too, for a different and subtler reason. `auth status`
    # returns account identity (email, orgId, orgName, subscriptionType), which is strictly more
    # than "a credential file exists" — but a claude.ai OAuth token can carry those in its own
    # claims, so the output does not DISTINGUISH a local decode from a server round-trip. Proving
    # the difference means presenting an INVALID credential to the live seat, which is not a safe
    # experiment on the owner's working auth. Upgrading on the strength of plausible-looking output
    # is exactly what the original note forbade.
    "claude": {
        "cmd": ["claude", "auth", "status"],
        "strength": "presence",
        "limit": "permanent: `auth status` returns token-claim identity that cannot be shown to "
        "require a server round-trip without invalidating live credentials — "
        "investigated 2026-08-22",
    },
    # gemini: `agy models` is a server round-trip AND non-billing, so it genuinely validates.
    # Same command as the catalog probe; the caches are separate but both are TTL'd.
    "gemini": {"cmd": ["agy", "models"], "strength": "validates"},
}
# Extra env the probe must set to reproduce the fleet's credential path exactly.
AUTH_PROBE_ENV: dict[str, dict[str, str]] = {
    "cursor": {"AGENT_CLI_CREDENTIAL_STORE": "memory"},
}
AUTH_CACHE_TTL_S = int(os.environ.get("ORCH_AUTH_CACHE_TTL_S") or 900)  # 15m
_AUTH_MEMO: dict = {}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # CLIs colourize; strip before matching/reporting
# Matched against a FAILED probe's output. Anything else non-zero (CLI missing, timeout, network)
# stays UNKNOWN — an unreachable check must never shed a working seat.
_AUTH_FAIL_RE = re.compile(
    r"(authentication required|not authenticated|unauthorized|forbidden|\b40[13]\b"
    r"|log ?in required|please run .?(agent )?login|token .*(revoked|expired)|not logged in"
    r"|api key .{0,20}invalid|invalid api key)",
    re.IGNORECASE,
)

# agy's model ids carry their own effort tier (`gemini-3.1-pro-high`), which is why a bare family
# name is rejected: `--model gemini-2.5-pro` died with `invalid model selection ... not recognized
# as a known model or custom model in settings`. FIX 2026-08-08: the pin below had rotted through a
# Google rename and killed EVERY gemini offload (exit 1), while capacity.py still advertised the seat
# as `ok` — so the pin is now VALIDATED against `agy models` at dispatch time and only used verbatim
# when that list can't be read. Pro tier stays the default: gemini is the fleet's big-context seat.
DEFAULT_GEMINI_MODEL = MODEL_TIERS["gemini"]["full"]
GEMINI_MODEL_CACHE = AGENT_RUNTIME / "gemini" / "advertised-models.json"
GEMINI_MODEL_CACHE_TTL_S = int(os.environ.get("ORCH_GEMINI_MODEL_CACHE_TTL_S") or 21600)  # 6h
_GEMINI_VERSION_RE = re.compile(r"gemini-(\d+)(?:\.(\d+))?(?=-)")
_ADVERTISED_MEMO: dict = {}  # per-agent in-process memo; one CLI probe per agent per run
MODEL_CATALOG_NEGATIVE_TTL_S = 300  # a failed probe is remembered this long, in memory only

# Offloads are advisory READS ("summarize 200 pages"), not flagship reasoning — but offload() has
# always defaulted to mode='full', so a codex offload burned Sol and a gemini offload burned Pro.
# The mid tier is the right home for that work; override per-run with ORCH_OFFLOAD_TIER.
DEFAULT_OFFLOAD_TIER = os.environ.get("ORCH_OFFLOAD_TIER", "mid").strip() or "mid"
_BUNDLED_CODEX_CLI = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
CODEX_PROFILE_BIN = Path(
    os.environ.get(
        "ORCH_CODEX_PROFILE_BIN",
        "/Applications/ChatGPT.app/Contents/Resources/codex",
    )
)
CODEX_PROFILE_BIN_EXPLICIT = bool(os.environ.get("ORCH_CODEX_PROFILE_BIN"))


def profile_codex_binary(model: str | None = None) -> str:
    """Resolve the exact-profile CLI without dropping model or effort pins.

    An explicit ``ORCH_CODEX_PROFILE_BIN`` is an operator contract and never falls
    back. Otherwise prefer the app bundle, then the installed global Codex CLI.
    The latter is necessary on machines where the app bundle has not shipped a
    usable binary; ``build_command`` still emits the immutable profile's exact
    ``--model`` and reasoning-effort arguments either way.
    """
    if model == "gpt-6.3-astra" and not CODEX_PROFILE_BIN_EXPLICIT and _BUNDLED_CODEX_CLI.is_file():
        return str(_BUNDLED_CODEX_CLI)
    if CODEX_PROFILE_BIN.is_file():
        return str(CODEX_PROFILE_BIN)
    if not CODEX_PROFILE_BIN_EXPLICIT:
        global_codex = shutil.which("codex")
        if global_codex and Path(global_codex).is_file():
            return global_codex
    raise RuntimeError(
        "exact Codex profiles require ORCH_CODEX_PROFILE_BIN or an installed global "
        "Codex CLI; refusing an unresolved binary"
    )


def codex_bypass_inner_sandbox() -> bool:
    """Whether child Codex should avoid applying a second local sandbox.

    Detached Codex runs launched from an interactive Codex seat already inherit
    the outer seatbelt sandbox. Applying another Codex seatbelt inside that
    process fails on macOS with ``sandbox_apply: Operation not permitted`` before
    even simple shell commands can run. Cron/launchd runs do not carry
    ``CODEX_SANDBOX``, so they keep the normal Codex sandbox unless explicitly
    overridden.
    """
    override = os.environ.get("ORCH_CODEX_BYPASS_INNER_SANDBOX")
    if override is not None:
        return override.strip().lower() not in {"0", "false", "no", "off"}
    return bool(os.environ.get("CODEX_SANDBOX"))


# Kill switch for the linked-worktree git grant below. Set to 1 and a codex run is built exactly as
# it was before the grant existed, so codex >= 0.158 refuses its `git commit` again.
CODEX_GIT_GRANT_DISABLED_ENV = "ORCH_CODEX_WORKTREE_GIT_GRANT_DISABLED"
# What one commit and one push write in a linked worktree's COMMON git dir: new objects, the branch
# and remote-tracking refs, and their reflogs (pushed_branches.py reads those reflogs). The common
# dir itself is never granted. It holds `config` and `hooks/`, which git EXECUTES later, outside any
# sandbox, and keeping them read-only is what codex's git-metadata protection is for.
WORKTREE_SHARED_GIT_DIRS = ("objects", "refs", "logs")


def codex_worktree_git_roots(cwd: str | Path | None) -> list[str]:
    """The git paths a codex run must write to commit and push from the LINKED worktree `cwd`.

    WHY. A linked worktree's `.git` is a FILE naming its private git dir, `<common>/worktrees/<name>`,
    which holds `index`, `HEAD` and the HEAD reflog. Since 0.158, codex (`include_resolved_gitdirs`,
    codex-rs `protocol/src/permissions.rs`) carves the dir that file names out of EVERY writable
    root, so `--sandbox workspace-write` refuses `git commit` with `index.lock: Operation not
    permitted` even where a broader root such as `~/.codex` covers the canonical clone. Measured on
    the dispatch logs: in-place commits succeeded in 31 runs from 2026-08-16 to 2026-09-14 (codex
    0.147.0 to 0.153.4) and failed in the first codex 0.160.0 batch (2026-10-04T19:18Z), two of whose
    runs then pushed from a clone in /tmp, where `pushed_branches.py` cannot see the push.

    WHAT. An explicit writable root for that exact path drops the carve-out, so the first root is
    the private git dir spelled the way codex spells it: the `.git` file's `gitdir:` value, resolved
    against the worktree. The shared dirs follow, for a sandbox whose other roots do not already
    cover the canonical clone; without them `git add` cannot write an object.

    NOT GRANTED, and each returns []: the common dir itself (`config`, `hooks/`, `info/`,
    `packed-refs`); a regular clone's `.git` DIRECTORY, because the only grant that commits there is
    all of it; and any `.git` file that does not name `<common>/worktrees/<name>`, such as a
    submodule's, which names a whole repository. One residue `--add-dir` cannot avoid: the private
    dir's `commondir` and `gitdir` pointer files become writable with it.
    """
    if os.environ.get(CODEX_GIT_GRANT_DISABLED_ENV) == "1" or cwd is None:
        return []
    workspace = Path(cwd).expanduser().resolve()
    pointer = workspace / ".git"
    try:
        if not pointer.is_file():
            return []
        key, colon, value = pointer.read_text().strip().partition(":")
        if not colon or key.strip() != "gitdir" or not value.strip():
            return []
        # Absolute as git writes it by default; relative under worktree.useRelativePaths.
        gitdir = Path(os.path.normpath(workspace / value.strip()))
        commondir = gitdir / "commondir"
        if not commondir.is_file():
            return []
        common = Path(os.path.normpath(gitdir / commondir.read_text().strip()))
    except (OSError, UnicodeDecodeError):
        return []
    if gitdir.parent != common / "worktrees" or not gitdir.is_dir():
        return []
    shared = [common / name for name in WORKTREE_SHARED_GIT_DIRS if (common / name).is_dir()]
    return [str(gitdir), *map(str, shared)]


def parse_model_catalog(text: str) -> list[str]:
    """Model ids from a CLI catalog listing.

    Handles the two shapes the fleet's CLIs emit, and REQUIRES a separator so prose can't be
    mistaken for an id:
      agy    — '<id>\\t<Human Label>'
      cursor — '<id> - <Human Label>'
    Banners ('Fetching available models...', 'Available models') carry neither separator and are
    dropped, as is any candidate id containing a space. A chattier CLI release degrades to an
    empty list — i.e. UNKNOWN — rather than to a bogus model id.
    """
    ids = []
    for line in (text or "").splitlines():
        if "\t" in line:
            head = line.split("\t", 1)[0]
        elif " - " in line:
            head = line.split(" - ", 1)[0]
        else:
            continue
        head = head.strip()
        if not head or " " in head or head.startswith("-"):
            continue
        ids.append(head)
    return ids


def parse_model_catalog_pairs(text: str) -> dict[str, str]:
    """`{human label -> model id}` from a CLI catalog listing.

    The reverse of `parse_model_catalog`, needed because the CLIs report the LABEL at runtime and
    the id in their catalog: cursor's stream-json says `"model": "Composer 2.5"` while its catalog
    says `composer-2.5 - Composer 2.5 (current)`, and agy's log says
    `label="Gemini 3.7 Flash (High)"` against a catalog of `gemini-3.7-flash-high`. Parenthetical
    status suffixes are dropped so `(current)` does not become part of the key.
    """
    pairs: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "\t" in line:
            head, _, label = line.partition("\t")
        elif " - " in line:
            head, _, label = line.partition(" - ")
        else:
            continue
        head, label = head.strip(), label.strip()
        if not head or " " in head or head.startswith("-") or not label:
            continue
        # BOTH FORMS, because the trailing parenthetical means opposite things per vendor: agy's
        # `(High)` is a TIER and part of the id, while cursor's `(current)` is status. Keying both
        # the full label and the stripped one lets each match without guessing which it is.
        pairs.setdefault(label.lower(), head)
        bare = re.sub(r"\s*\([^)]*\)\s*$", "", label).strip().lower()
        if bare:
            pairs.setdefault(bare, head)
    return pairs


# Catalog entries that are ROUTING TAGS, not model identities. cursor advertises `auto` in the same
# list as its 200-odd real ids, and recording `auto` as provider-resolved identity is precisely the
# "generic trace model is not provider resolution" CLAUDE.md section 2 forbids.
CATALOG_ROUTING_TAGS = frozenset({"auto", "default", "cli-default"})


def _catalog_model_id(candidate: str | None) -> str | None:
    """A catalog-sourced model id, or None when it is a routing tag rather than an identity.

    THE CATALOG IS ITS OWN VALIDATION. The id came out of the CLI's advertised list, so it exists by
    construction; what it still needs is the identity/tag distinction and the placeholder check the
    rest of the provenance path already applies (`_first_real_model` -> `feedback`).

    NOT `VENDOR_MODEL_RE`, and this is measured rather than argued: that regex is an allowlist of
    vendor families for guarding strings we did NOT get from an authority (a slug we formed, a
    transcript we grepped), and against the live `cursor-agent --list-models` on 2026-08-23 it
    rejects 42 of 204 REAL ids -- every `claude-fable-*`, `cursor-grok-*`, `kimi-*` and `glm-*`,
    plus the version-first `claude-4.6-opus-*` spelling. Using it as the catalog's validator would
    trade fabricated ids for lost ones and re-break on the next vendor family -- the same
    maintenance-treadmill shape as the bug above. `auto` is the ONE rejection it got right, and that
    one is nameable.
    """
    value = str(candidate or "").strip()
    if not value or value.lower() in CATALOG_ROUTING_TAGS:
        return None
    return _first_real_model([value])


def model_id_for_label(agent: str, label: str) -> str | None:
    """Turn a CLI's human model label into its model id, or None if it cannot be trusted.

    THE CATALOG IS THE AUTHORITY, and it has to be the CLI's RAW catalog to be one. This built its
    lookup as `parse_model_catalog_pairs("\\n".join(f"{mid}\\t{mid}" for mid in
    advertised_models(agent)))` -- a map of id->id, because `advertised_models` returns only ids.
    `catalog.get(text.lower())` was then handed a human LABEL, which can never be an id key, so the
    catalog branch was DEAD for every real label, the "prefers the CLI's own catalog" claim was
    inoperative, and every call fell through to the slug heuristic. Measured against the live
    `cursor-agent --list-models` on 2026-08-23, 4 of 5 real labels resolved wrongly: `Codex 5.3
    High` and `Claude Fable 5 1M Thinking (NO ZDR)` resolved to None (provenance simply lost), and
    `Claude Opus 5 1M Thinking` / `GPT-5.6 Sol 1M High` resolved to `claude-opus-5-1m-thinking` /
    `gpt-5.6-sol-1m-high` -- ids that DO NOT EXIST, written into
    `execution_attempts.resolved_model` as provider-resolved identity. Only `Composer 2.5`, whose
    label happens to slug into its own id, worked.

    Precedence, and the last two rungs are the point:
      1. the catalog's own `label -> id` pair (`advertised_catalog`);
      2. the label IS an advertised id -- some CLIs report the id, and the catalog confirms it;
      3. REFUSE, when the catalog was readable and lists neither. The slug would then be a guess
         the authority contradicts, and `VENDOR_MODEL_RE` cannot catch it --
         `claude-opus-5-1m-thinking` is perfectly vendor-shaped and perfectly fictional. CLAUDE.md
         section 2 forbids exactly this: a fabricated identity is worse than a skipped event.
      4. the vendor slug (`Gemini 3.7 Flash (High)` -> `gemini-3.7-flash-high`), ONLY while the
         catalog is UNKNOWN (probe off, CLI missing, auth failed), because an unreadable catalog
         must not cost us provenance we can still name. Still regex-guarded, so a chatty log line
         cannot become an id.

    Rungs 1-2 are validated by `_catalog_model_id`, NOT by `VENDOR_MODEL_RE`. See the note there:
    shape-matching an id the CLI itself advertised is both redundant and wrong.
    """
    text = str(label or "").strip()
    if not text:
        return None
    try:
        catalog = advertised_catalog(agent)
    except Exception:  # noqa: BLE001 - a probe failure must not block resolution
        catalog = {"models": [], "pairs": {}}
    direct = _catalog_model_id(catalog["pairs"].get(text.lower()))
    if direct:
        return direct
    if catalog["models"]:
        # The catalog ANSWERED. Accept the label only if it is itself an advertised id, then stop --
        # rung 3. `models` is the readability test, not `pairs`: both come from one probe, and
        # non-empty ids mean the CLI was read.
        exact = {mid.lower(): mid for mid in catalog["models"]}.get(text.lower())
        return _catalog_model_id(exact)
    slug = re.sub(r"[^a-z0-9.]+", "-", re.sub(r"\s*\([^)]*\)\s*$", "", text).lower()).strip("-")
    stripped = re.sub(r"\s*\(([^)]*)\)\s*$", r"-\1", text).lower()
    stripped = re.sub(r"[^a-z0-9.]+", "-", stripped).strip("-")
    for candidate in (stripped, slug):
        if candidate and VENDOR_MODEL_RE.fullmatch(candidate):
            return candidate
    return None


AGY_MODEL_LABEL_RE = re.compile(
    r"Propagating selected model override to backend:\s*label=\"([^\"]+)\""
)
# The per-run agy log's suffix, defined ONCE and consumed by both ends: `dispatcher` rewrites agy's
# `--log-file` to it, `cli_reported_model` reads it back. A reader that spells the writer's filename
# itself silently stops resolving the day the writer changes it, and the symptom is a model that
# never resolves -- which is exactly how the first version of that rewrite sat inert.
AGY_LOG_SUFFIX = ".agy.log"


def agy_log_for(log_file: str | Path | None) -> Path | None:
    """The per-run agy log for a dispatch log, or None when there is no log to derive it from.

    Accepts the agy log itself, so a caller that already holds it is not made to derive it twice and
    cannot accidentally produce `...agy.agy.log`.
    """
    if not log_file:
        return None
    path = Path(str(log_file)).expanduser()
    if path.name.endswith(AGY_LOG_SUFFIX):
        return path
    try:
        return path.with_suffix(AGY_LOG_SUFFIX)
    except ValueError:  # a name `with_suffix` refuses (empty, or a trailing dot)
        return path.with_name(path.name + AGY_LOG_SUFFIX)


def model_label_from_agy_log(text: str) -> str | None:
    """The model agy told its backend to use, from agy's own CLI log.

    agy's structured output does NOT carry the model -- `--output-format json` and `stream-json`
    both give only conversation_id, cwd and usage -- but its log does:

        model_config_manager.go:311] Propagating selected model override to backend:
            label="Gemini 3.7 Flash (High)"

    That is a LABEL, not an id; `model_id_for_label` maps it through `agy models`. Last occurrence
    wins, because the line is emitted repeatedly as the session settles and the final one is what
    the turn actually ran with.
    """
    found = AGY_MODEL_LABEL_RE.findall(text or "")
    return found[-1].strip() if found else None


def observed_model_from_stream(text: str) -> dict[str, Any]:
    """Model, session id and final text from a `stream-json` transcript the run itself printed.

    THE STANDARD ANSWER, and the reason it beats every store-scraping heuristic: the tool reports
    the model it actually used in its own stdout, so there is no workspace to match, no time window
    to guess, and no chance of attributing another session's model to this run. It is the CLI form
    of OpenTelemetry's `gen_ai.response.model` -- the model that SERVED the request, as distinct
    from `gen_ai.request.model`, which is what `--model` asked for.

    cursor emits `{"type":"system","subtype":"init",...,"model":"Composer 2.5"}` followed by a
    terminal `{"type":"result",...,"result":"..."}`. Returns the label verbatim; mapping it to an id
    is `model_id_for_label`'s job.
    """
    out: dict[str, Any] = {"model_label": None, "session_id": None, "result_text": None}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        out["session_id"] = out["session_id"] or row.get("session_id")
        if row.get("type") == "system" and row.get("subtype") == "init":
            out["model_label"] = row.get("model") or out["model_label"]
        elif row.get("type") == "result":
            value = row.get("result")
            if isinstance(value, str):
                out["result_text"] = value
    return out


CURSOR_CLI_COST_SOURCE = "cursor-cli-json"
CURSOR_CLI_NO_USAGE = "unmeasured: cursor CLI result has no usage"
CURSOR_CLI_UNKNOWN_PRICE = "unmeasured: cursor CLI result model has no known price"
CURSOR_CLI_COST_SOURCES = (CURSOR_CLI_COST_SOURCE, CURSOR_CLI_NO_USAGE, CURSOR_CLI_UNKNOWN_PRICE)


def cursor_json_result(lines: Iterable[str]) -> dict[str, Any] | None:
    """Find the single stdout object emitted by Cursor's JSON print mode in a lane log."""
    for line in lines:
        if not line.lstrip().startswith("{"):
            continue
        try:
            result = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(result, dict)
            and result.get("type") == "result"
            and isinstance(result.get("result"), str)
        ):
            return result
    return None


# Composer 2.5 list prices, USD per million tokens (capacity.py: $0.50 in, $0.20 cache read, $2.50 out).
# A cache write is billed as input. Cache tokens are real spend: one lane run on Ready#704 (2026-11-27)
# read 1,221,952 cached tokens beside 153,242 uncached ones.
COMPOSER_25_PRICE_PER_M = {"input": 0.50, "cache_read": 0.20, "cache_write": 0.50, "output": 2.50}
_COMPOSER_25_NAMES = {"composer-2.5", "composer 2.5", "composer pro 2.5"}


def _cursor_model_name(model: object) -> str | None:
    """`cursor:composer-2.5` (the run row's model) and `Composer 2.5` (the CLI's) name one model."""
    if not isinstance(model, str) or not model.strip():
        return None
    name = model.strip().lower()
    return name.split(":", 1)[1] if name.startswith("cursor:") else name


def cursor_result_cost(
    result: dict[str, Any], requested_model: str | None = None
) -> tuple[int | None, int | None, float | None, str]:
    """Price complete token counts. The model is the one the CLI result names, else the one the run
    requested: Cursor's `--output-format json` result carries `usage` but no `model` (CLI 2026.11.22),
    and every lane run names its model on the command line."""
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None, None, None, CURSOR_CLI_NO_USAGE
    tokens_in = usage.get("input_tokens", usage.get("inputTokens", usage.get("prompt_tokens")))
    tokens_out = usage.get(
        "output_tokens", usage.get("outputTokens", usage.get("completion_tokens"))
    )
    if (
        type(tokens_in) is not int
        or type(tokens_out) is not int
        or not 0 <= tokens_in < 2**63
        or not 0 <= tokens_out < 2**63
    ):
        return None, None, None, CURSOR_CLI_NO_USAGE
    model = _cursor_model_name(result.get("model")) or _cursor_model_name(requested_model)
    if model not in _COMPOSER_25_NAMES:
        return tokens_in, tokens_out, None, CURSOR_CLI_UNKNOWN_PRICE
    cache = {}
    for key, aliases in (
        ("cache_read", ("cacheReadTokens", "cache_read_input_tokens", "cache_read_tokens")),
        ("cache_write", ("cacheWriteTokens", "cache_creation_input_tokens", "cache_write_tokens")),
    ):
        value = next((usage[a] for a in aliases if a in usage), 0)
        if type(value) is not int or not 0 <= value < 2**63:
            return None, None, None, CURSOR_CLI_NO_USAGE
        cache[key] = value
    price = COMPOSER_25_PRICE_PER_M
    cost_usd = (
        tokens_in * price["input"]
        + cache["cache_read"] * price["cache_read"]
        + cache["cache_write"] * price["cache_write"]
        + tokens_out * price["output"]
    ) / 1_000_000
    return tokens_in, tokens_out, cost_usd, CURSOR_CLI_COST_SOURCE


VIBE_SESSION_COST_SOURCE = "vibe-session"
# A session belongs to the run whose span contains its start. The span is the run's own start/complete
# bounds plus this much clock slack: claims keep two runs out of one workspace at a time, so adjacent
# runs in a workspace never share a session (a wider window let one session price two runs).
VIBE_SESSION_JOIN_SLACK_S = 5


def vibe_session_dirs() -> list[Path]:
    """Where Vibe sessions live: the lane runtime home first (dispatcher forces `save_dir` there), then
    the real home (`VIBE_SESSIONS`, interactive use and sessions from before the runtime home)."""
    dirs = [AGENT_RUNTIME / "vibe" / ".vibe" / "logs" / "session", VIBE_SESSIONS]
    return list(dict.fromkeys(dirs))


_VIBE_INDEX: dict[str, tuple[tuple, list[tuple[str, int, Any, Any, Any]], list[str]]] = {}


def _vibe_session_index(directory: Path) -> tuple[list[tuple[str, int, Any, Any, Any]], list[str]]:
    """(working_directory, start_epoch, prompt_tokens, completion_tokens, cost) per session in
    `directory`, read once per directory state (reconcile prices every Vibe run from one index instead of
    re-reading ~1,300 files per run). Malformed files are listed as errors, never raised."""
    try:
        stat = directory.stat()
        key = (stat.st_mtime_ns, stat.st_ino)
    except OSError:
        return [], []
    cached = _VIBE_INDEX.get(str(directory))
    if cached and cached[0] == key:
        return cached[1], cached[2]
    rows: list[tuple[str, int, Any, Any, Any]] = []
    errors: list[str] = []
    for meta_path in directory.glob("*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text(errors="ignore") or "{}")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{meta_path}: {type(exc).__name__}: {exc}"[:240])
            continue
        env = meta.get("environment") if isinstance(meta, dict) else None
        stats = meta.get("stats") if isinstance(meta, dict) else None
        if not isinstance(env, dict) or not isinstance(stats, dict):
            errors.append(f"{meta_path}: environment or stats is not an object")
            continue
        stamp = _iso_to_epoch(meta.get("start_time"))
        if not stamp:
            continue
        rows.append(
            (
                str(env.get("working_directory") or ""),
                stamp,
                stats.get("session_prompt_tokens"),
                stats.get("session_completion_tokens"),
                stats.get("session_cost"),
            )
        )
    _VIBE_INDEX[str(directory)] = (key, rows, errors)
    return rows, errors


def vibe_session_cost(
    workspace: str, started_ts: int, ended_ts: int, errors: list[str] | None = None
) -> tuple[int, int, float, str] | None:
    """Tokens and dollars from Vibe's own session record(s) for a FINISHED run (owner 2026-11-27, P3 gap C).

    Vibe's plan is a dollar budget spent at Mistral API rates ("Vibe budget exhausted", HTTP 402), and the
    CLI writes `stats.session_cost` / `session_prompt_tokens` / `session_completion_tokens` per session in
    the same units. A session is this run's when its `environment.working_directory` is the run's
    workspace and its `start_time` falls inside the run's start..complete span; every such session is
    summed (a run may restart its session). None when nothing matches or the matched sessions did no work
    (0 tokens: a refused run is not a price observation). Unreadable or malformed session files are named
    in `errors` and skipped; a non-finite cost or a negative count makes the whole run unpriced."""
    target = str(Path(workspace).expanduser().resolve())
    begin, end = started_ts - VIBE_SESSION_JOIN_SLACK_S, ended_ts + VIBE_SESSION_JOIN_SLACK_S
    tokens_in = tokens_out = 0
    cost = 0.0
    matched = False
    for directory in vibe_session_dirs():
        rows, problems = _vibe_session_index(directory)
        if errors is not None:
            errors.extend(problems)
        for wd, stamp, tin, tout, usd in rows:
            if wd != target or not begin <= stamp <= end:
                continue
            if not (type(tin) is int and type(tout) is int and isinstance(usd, (int, float))):
                continue
            if tin < 0 or tout < 0 or not math.isfinite(float(usd)) or usd < 0:
                return None
            matched = True
            tokens_in, tokens_out, cost = tokens_in + tin, tokens_out + tout, cost + float(usd)
    if not matched or tokens_in + tokens_out == 0 or not math.isfinite(cost):
        return None
    return tokens_in, tokens_out, cost, VIBE_SESSION_COST_SOURCE


parse_agy_models = parse_model_catalog  # back-compat alias


def _model_probe_enabled() -> bool:
    """Kill-switch for the CLI catalog probes; off => pinned models only, no subprocess."""
    flag = os.environ.get("ORCH_MODEL_PROBE", os.environ.get("ORCH_GEMINI_MODEL_PROBE", "1"))
    return flag.strip().lower() not in {"0", "false", "no", "off"}


def _catalog_cache_path(agent: str) -> Path:
    return AGENT_RUNTIME / agent / "advertised-models.json"


def _probe_env(agent: str) -> dict | None:
    """os.environ plus the agent's credential file, or None when there is nothing to add.

    Parses the same bare `KEY=value` / `export KEY=value` files the dispatcher sources. Values are
    never logged; a malformed or unreadable file degrades to the ambient environment.
    """
    path = MODEL_PROBE_ENV_FILES.get(agent)
    if not path or not path.is_file():
        return None
    env = dict(os.environ)
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        return None
    return env


def _cached_catalog(agent: str, now: float, cache_path: Path, *, need_pairs: bool) -> dict | None:
    """A fresh cached catalog, or None when the cache cannot answer THIS question.

    Hydrates the memo from disk BEFORE deciding, so an id-only caller still warms the memo for the
    next one, and so a legacy blob's absent `pairs` key survives into the memo rather than being
    flattened to an empty dict that would then look like a real answer.
    """
    memo = _ADVERTISED_MEMO.get(agent) or {}
    if memo.get("models") and now - float(memo.get("ts") or 0) <= GEMINI_MODEL_CACHE_TTL_S:
        if not need_pairs or "pairs" in memo:
            return {"models": list(memo["models"]), "pairs": dict(memo.get("pairs") or {})}
        return None  # memo predates the pairs migration; re-probe rather than answer blind
    try:
        cached = json.loads(cache_path.read_text())
    except (OSError, ValueError, TypeError):
        return None
    try:
        if now - float(cached.get("ts") or 0) > GEMINI_MODEL_CACHE_TTL_S:
            return None
    except (TypeError, ValueError):
        return None
    models = [str(m) for m in (cached.get("models") or [])]
    if not models:
        return None
    entry: dict = {"ts": cached.get("ts"), "models": models}
    if "pairs" in cached:
        entry["pairs"] = {str(k): str(v) for k, v in (cached.get("pairs") or {}).items()}
    _ADVERTISED_MEMO[agent] = entry
    if need_pairs and "pairs" not in entry:
        return None
    return {"models": models, "pairs": dict(entry.get("pairs") or {})}


def _advertised_catalog(agent: str, *, refresh: bool, timeout_s: int, need_pairs: bool) -> dict:
    """The installed CLI's own model catalog: `{"models": [ids], "pairs": {label: id}}`.

    ONE probe and ONE cache behind both projections, because "which ids exist" and "which label
    means which id" are the same question asked twice and must never disagree — they did, and the
    label half was answered with `id -> id` (see `model_id_for_label`).

    Both empty means UNKNOWN, never "nothing is advertised".

    CACHE MIGRATION, STATED RATHER THAN SILENT (this file is on the provenance path). The on-disk
    blob gains a `pairs` key ALONGSIDE the unchanged `models` list, so every existing reader of
    `models` — including `capacity`'s preflight and the `test_capacity_profiles` prerequisite
    check — is unaffected. A blob written before this carries no `pairs` KEY (presence, not
    truthiness, so a label-less catalog still caches and cannot cause a probe per call): it serves
    id requests from cache, while a PAIRS request treats it as a miss and re-probes, rewriting it in
    the new shape. The migration therefore self-heals within one TTL per agent, and until it does
    `model_id_for_label` degrades to the slug heuristic it already used — never to a wrong id.
    """
    probe = MODEL_CATALOG_PROBES.get(agent)
    if not probe or not _model_probe_enabled():
        return {"models": [], "pairs": {}}
    now = time.time()
    cache_path = _catalog_cache_path(agent)
    if not refresh:
        hit = _cached_catalog(agent, now, cache_path, need_pairs=need_pairs)
        if hit is not None:
            return hit
        neg = _ADVERTISED_MEMO.get(agent) or {}
        if neg.get("failed") and now - float(neg.get("ts") or 0) <= MODEL_CATALOG_NEGATIVE_TTL_S:
            return {"models": [], "pairs": {}}  # recent failure: unknown, do not re-probe yet
    try:
        proc = subprocess.run(
            probe,
            capture_output=True,
            text=True,
            env=_probe_env(agent),
            timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        _ADVERTISED_MEMO[agent] = {"ts": int(now), "models": [], "pairs": {}, "failed": True}
        return {"models": [], "pairs": {}}  # CLI missing/hung => unknown, not "unavailable"
    if proc.returncode != 0:
        _ADVERTISED_MEMO[agent] = {"ts": int(now), "models": [], "pairs": {}, "failed": True}
        return {"models": [], "pairs": {}}  # includes 'Authentication required' => unknown
    models = parse_agy_models(proc.stdout)
    if not models:
        _ADVERTISED_MEMO[agent] = {"ts": int(now), "models": [], "pairs": {}, "failed": True}
        return {"models": [], "pairs": {}}
    # THE RAW TEXT, parsed twice. Rebuilding pairs from `models` is what broke the resolver: the
    # labels only exist in the CLI's own output, so they have to be kept while it is in hand.
    pairs = parse_model_catalog_pairs(proc.stdout)
    _ADVERTISED_MEMO[agent] = {"ts": int(now), "models": models, "pairs": pairs}
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"ts": int(now), "models": models, "pairs": pairs}))
    except OSError:
        pass  # cache is an optimization, never a hard dependency
    return {"models": list(models), "pairs": dict(pairs)}


def advertised_catalog(agent: str, *, refresh: bool = False, timeout_s: int = 30) -> dict:
    """`{"models": [ids], "pairs": {label: id}}` the installed CLI advertises.

    Both empty means UNKNOWN. The `pairs` half is what `model_id_for_label` always needed and never
    had: the CLIs report a LABEL at runtime (`"model":"Composer 2.5"`,
    `label="Gemini 3.7 Flash (High)"`) and the id only in their catalog.
    """
    return _advertised_catalog(agent, refresh=refresh, timeout_s=timeout_s, need_pairs=True)


def advertised_models(agent: str, *, refresh: bool = False, timeout_s: int = 30) -> list[str]:
    """Model ids the installed CLI for `agent` actually offers, or [] when it can't be read.

    Catalog probes are ~3s network calls, so results are cached on disk per agent (TTL) and shared
    by the dispatcher and capacity's preflight. An EMPTY list means UNKNOWN, never "nothing is
    advertised" — callers must not read it as evidence that a model is missing. Agents with no
    probe registered always return [] and are therefore never judged unresolvable.

    Ids ONLY. For label resolution use `advertised_catalog` — building pairs out of this list
    yields `id -> id`, which is the bug `model_id_for_label` documents.
    """
    return _advertised_catalog(agent, refresh=refresh, timeout_s=timeout_s, need_pairs=False)[
        "models"
    ]


def agy_advertised_models(*, refresh: bool = False, timeout_s: int = 30) -> list[str]:
    """Back-compat shim for the gemini-only probe."""
    return advertised_models("gemini", refresh=refresh, timeout_s=timeout_s)


# Directories a local dispatch puts in front of PATH (dispatcher._path_prefix; a test pins the two
# lists equal), plus the
# app-bundled Codex CLI that app-launched seats resolve. Kept here so the launch check below looks
# exactly where a launch would.
LOCAL_AGENT_PATH_DIRS = (
    "/opt/homebrew/bin",
    str(HOME / ".local" / "bin"),
    str(HOME / ".cursor" / "bin"),
)
EXTRA_LAUNCH_CANDIDATES = {
    "codex": (
        str(_BUNDLED_CODEX_CLI),
        str(CODEX_PROFILE_BIN),
    ),
}


def local_launch(agent: str) -> dict:
    """Whether `agent`'s LOCAL launch binary exists where a dispatch would look, without running it.

    Returns {agent, checked, launchable, binary, path, reason}. `checked=False` (no launch command,
    or the check is switched off with ORCH_LAUNCH_CHECK=0) is never evidence of a missing binary.
    Only `checked=True, launchable=False` is: 47 of 47 starts of the since-removed aider seat
    (11-05..11-10) died on a missing binary while capacity still read the seat as ok.
    """
    base = {"agent": agent, "checked": False, "launchable": True, "binary": None, "path": None}
    if os.environ.get("ORCH_LAUNCH_CHECK", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {**base, "reason": "launch check disabled (ORCH_LAUNCH_CHECK=0)"}
    try:
        binary = build_command(agent, "launch-check", record_use=False)[0]
    except Exception as exc:  # noqa: BLE001 — any failure here is "unknown", never "missing"
        # build_command raises ValueError (unknown agent), RuntimeError or WorkspaceRefused; the
        # text is kept so an unexpected bug is visible in the seat row, not only its type.
        return {**base, "reason": f"no local launch command ({type(exc).__name__}: {exc})"[:240]}
    base["binary"] = binary
    if os.path.isabs(binary):
        candidates = [binary]
    else:
        search = os.pathsep.join([*LOCAL_AGENT_PATH_DIRS, os.environ.get("PATH", "")])
        found = shutil.which(binary, path=search)  # None for a dangling symlink
        candidates = [found] if found else []
    candidates += [c for c in EXTRA_LAUNCH_CANDIDATES.get(agent, ()) if c]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return {
                **base,
                "checked": True,
                "launchable": True,
                "path": candidate,
                "reason": f"launch binary present: {candidate}",
            }
    return {
        **base,
        "checked": True,
        "launchable": False,
        "reason": f"launch binary missing: {binary} (not found on the dispatch PATH or known install paths)",
    }


def auth_health(agent: str, *, refresh: bool = False, timeout_s: int = 30) -> dict:
    """Whether `agent`'s CLI can authenticate, WITHOUT spending tokens.

    Returns {agent, authenticated, checked, reason}. `checked=False` means no probe exists or the
    probe could not run — `authenticated` is then True by convention, because an unrunnable check
    is not evidence of a bad credential and must never shed a working seat. Only an explicit
    auth-failure signal in a failed probe's output flips `authenticated` to False.
    """
    if agent == "muse":
        # No CLI probe exists (`muse login` is interactive and any real call spends the
        # subscription), so the free signal is the login RECORD: an OAuth login that records an
        # active subscription. Imported here because agent_auth_check imports this module. An
        # explicit failure sheds the seat (`capacity._classify`); an unreadable record is NOT a
        # failure, same rule as every other seat.
        import agent_auth_check

        state = agent_auth_check._credential_file_state("muse")
        if state.get("key_present") is None:
            return {
                "agent": agent,
                "authenticated": True,
                "checked": False,
                "strength": None,
                "reason": "muse login record unreadable (not treated as a failure)",
            }
        if not state.get("key_present"):
            return {
                "agent": agent,
                "authenticated": False,
                "checked": True,
                "strength": "presence",
                "reason": "muse login missing or without an active subscription (run `muse login`)",
            }
        return {
            "agent": agent,
            "authenticated": True,
            "checked": True,
            "strength": "presence",
            "reason": "oauth login with an active subscription is recorded (presence-only check)",
        }
    spec = AUTH_PROBES.get(agent)
    if not spec or not _model_probe_enabled():
        return {
            "agent": agent,
            "authenticated": True,
            "checked": False,
            "strength": None,
            "reason": "no auth probe for this agent",
        }
    probe, strength = spec["cmd"], spec["strength"]
    now = time.time()
    memo = _AUTH_MEMO.get(agent)
    if not refresh and memo and now - float(memo.get("ts") or 0) <= AUTH_CACHE_TTL_S:
        return dict(memo["result"])
    env = dict(_probe_env(agent) or os.environ)
    env.update(AUTH_PROBE_ENV.get(agent) or {})
    try:
        proc = subprocess.run(
            probe,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_s,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "agent": agent,
            "authenticated": True,
            "checked": False,
            "strength": strength,
            "reason": f"auth probe could not run ({type(exc).__name__})",
        }
    # OUTPUT-driven, not returncode-driven: cursor-agent exits 0 while printing "Not logged in"
    # and while warning that the API key is invalid, so trusting the exit status reads a dead
    # credential as healthy. The failure text is the reliable signal.
    blob = _ANSI_RE.sub("", f"{proc.stdout or ''}\n{proc.stderr or ''}").strip()
    if _AUTH_FAIL_RE.search(blob):
        # A failure signal is trustworthy from EITHER strength: presence probes still detect an
        # absent credential, they just cannot vouch that a present one still works.
        result = {
            "agent": agent,
            "authenticated": False,
            "checked": True,
            "strength": strength,
            "reason": next(
                (ln.strip() for ln in blob.splitlines() if _AUTH_FAIL_RE.search(ln)), "auth failure"
            )[:160],
        }
    elif proc.returncode == 0 and blob:
        result = {
            "agent": agent,
            "authenticated": True,
            "checked": True,
            "strength": strength,
            "reason": (
                blob.splitlines()[0][:120]
                if strength == "validates"
                else "credential present (presence-only check): " + " ".join(blob.split())[:80]
            ),
        }
    else:
        return {
            "agent": agent,
            "authenticated": True,
            "checked": False,
            "strength": strength,
            "reason": f"auth probe exited {proc.returncode} without a usable signal",
        }
    _AUTH_MEMO[agent] = {"ts": now, "result": result}
    return dict(result)


def _rank_gemini_model(model_id: str) -> tuple:
    """Sort key for auto-picking a replacement seat model (lower wins).

    Pro before Flash (gemini is the large-context read seat), newest version first, then the
    highest effort tier. Only used when the pinned default has been renamed out from under us.
    """
    match = _GEMINI_VERSION_RE.search(model_id)
    major, minor = (int(match.group(1)), int(match.group(2) or 0)) if match else (0, 0)
    family = 0 if "pro" in model_id else 1
    tier = next(
        (i for i, t in enumerate(("high", "medium", "low")) if model_id.endswith("-" + t)), 3
    )
    return (family, -major, -minor, tier, model_id)


def _tier_override(agent: str, tier: str) -> tuple[str, str] | tuple[None, None]:
    """Operator pin for one (agent, tier), as (value, env-var-name)."""
    name = f"ORCH_{agent.upper()}_MODEL_{tier.upper()}"
    value = os.environ.get(name, "").strip()
    if value:
        return value, name
    if agent == "gemini" and tier == "full":  # legacy single-knob override, kept working
        legacy = os.environ.get("ORCH_GEMINI_MODEL", "").strip()
        if legacy:
            return legacy, "ORCH_GEMINI_MODEL"
    return None, None


def model_health(agent: str, tier: str = "full", *, refresh: bool = False) -> dict:
    """Resolve the model for one (agent, tier) AND report whether the CLI actually offers it.

    Returns {agent, tier, model, source, advertised, resolvable, reason}. Rules that matter:
      - `model=None` means "pass no --model, let the CLI default" — always resolvable, never a fault.
      - `advertised == []` means the catalog could NOT be read (no probe, CLI missing, offline,
        unauthenticated, probe disabled). `resolvable` stays True: an unreadable list is not
        evidence of a bad pin, and must never shed a working seat.
      - An explicit env override is honoured verbatim (operator intent wins) but reported
        unresolvable when the catalog contradicts it, so the seat surfaces instead of exiting 1.
      - Otherwise a renamed-away pin auto-resolves to the closest live sibling.
    """
    tiers = MODEL_TIERS.get(agent) or {}
    override, env_name = _tier_override(agent, tier)
    pinned = override or tiers.get(tier)
    source = f"env:{env_name}" if override else ("pinned_default" if pinned else "cli_default")
    base = {"agent": agent, "tier": tier, "source": source}
    if not pinned:
        return {
            **base,
            "model": None,
            "advertised": [],
            "resolvable": True,
            "reason": f"no pinned model for {agent}/{tier}; CLI default applies",
        }
    advertised = advertised_models(agent, refresh=refresh)
    if not advertised:
        return {
            **base,
            "model": pinned,
            "advertised": [],
            "resolvable": True,
            "reason": f"{agent} model catalog unavailable; using {pinned} unverified",
        }
    if pinned in advertised:
        return {
            **base,
            "model": pinned,
            "advertised": advertised,
            "resolvable": True,
            "reason": f"{pinned} is advertised by {agent}",
        }
    if override:
        return {
            **base,
            "model": override,
            "advertised": advertised,
            "resolvable": False,
            "reason": (
                f"{env_name}={override!r} is not advertised by {agent} "
                f"(offered: {', '.join(advertised)})"
            ),
        }
    picked = _auto_resolve(agent, tier, pinned, advertised)
    if not picked:
        return {
            **base,
            "model": pinned,
            "advertised": advertised,
            "resolvable": False,
            "reason": (
                f"pinned {pinned} is not advertised by {agent} and no sibling matched "
                f"(offered: {', '.join(advertised)})"
            ),
        }
    return {
        **base,
        "model": picked,
        "source": "auto_from_catalog",
        "advertised": advertised,
        "resolvable": True,
        "reason": f"pinned {pinned} no longer advertised by {agent}; auto-resolved to {picked}",
    }


def _auto_resolve(agent: str, tier: str, pinned: str, advertised: list[str]) -> str | None:
    """Closest live sibling for a renamed-away pin, or None when nothing plausibly matches.

    Only gemini has a ranking rule today (its ids encode family+version+effort). For other agents
    a rename is reported rather than guessed: silently swapping a metered seat's model is worse
    than saying the pin is stale.
    """
    if agent != "gemini":
        return None
    family = next(
        (name for name in ("neon", "argon", "hydrogen", "pro", "flash") if name in pinned), None
    )
    # The planner/executor routes and Neon Extra High require explicit selection.
    candidates = [
        model
        for model in advertised
        if model.startswith("gemini-")
        and not model.startswith("gemini-pro-orchestrator")
        and not model.endswith("-neon-xhigh")
    ]
    if not candidates:
        return None
    same_family = [m for m in candidates if family and family in m]
    if family and not same_family:
        return None  # A tier pin must never silently cross a Gemini model family.
    # A version rename must preserve the effort rung when the new family offers it.
    # Ranking every replacement by "high first" silently upgraded cheap/low requests.
    effort = next((e for e in ("low", "medium", "high") if pinned.endswith("-" + e)), None)

    def replacement_rank(model: str) -> tuple:
        rank = _rank_gemini_model(model)
        return (*rank[:3], 0 if effort and model.endswith("-" + effort) else 1, *rank[3:])

    return sorted(same_family or candidates, key=replacement_rank)[0]


def resolve_model(agent: str, tier: str = "full") -> str | None:
    """Model id to pass as --model for one (agent, tier), or None to accept the CLI default."""
    return model_health(agent, tier)["model"]


def tier_ceiling(agent: str) -> str | None:
    """Highest tier routine routing may spend on this seat, or None for uncapped."""
    value = os.environ.get(f"ORCH_{agent.upper()}_MAX_TIER", "").strip().lower()
    if not value:
        value = AGENT_TIER_CEILING.get(agent, "")
    if not value:
        value = _shed_tier_ceiling(agent) or ""
    return value if value in MODEL_TIER_NAMES else None


def _shed_tier_ceiling(agent: str) -> str | None:
    """The ceiling an active tier-scoped shed marker sets, read where every dispatch path reads it.

    The tick exports `ORCH_<AGENT>_MAX_TIER` from these markers, but lane dispatches (closer and
    opener into `dispatcher`) never run the tick. On 2026-11-09 a lane sent gemini/full to Argon
    with the Argon quota spent; the 429 named no model, so it re-shed the whole seat until 11-14.
    Same reading as the tick (`capacity.tier_ceilings`). Unreadable means uncapped: a wrong
    dispatch only costs one more provider refusal, which records its own incident.
    """
    try:
        import capacity

        row = capacity.tier_ceilings().get(agent)
    except Exception:
        return None
    return row["ceiling"] if row else None


def effective_tier(agent: str, tier: str) -> str:
    """`tier`, clamped down to the seat's ceiling. Never raises a tier, only lowers it."""
    cap = tier_ceiling(agent)
    if not cap or tier not in MODEL_TIER_NAMES:
        return tier
    return cap if MODEL_TIER_NAMES.index(tier) > MODEL_TIER_NAMES.index(cap) else tier


def automatic_profile_within_cap(profile: dict[str, Any]) -> bool:
    """The one predicate every AUTOMATIC selection applies (router, offload, agy fallback); an
    explicit profile never passes through it.

    Two refusals, both deterministic reads of recorded state:
    - a model the agent's transport refused outright (`rate_incidents.refused_models`), held until a
      probe answers. On 2026-12-13 `codex-6.3-astra-*` was registered active and auto-selectable while
      the ChatGPT-account transport refused its model on every call;
    - an explicit tier cap: a registered model outside the known tier ladder cannot silently become a
      cheaper fallback. Role suitability and transport confinement are separate.
    """
    agent = profile.get("agent")
    if not isinstance(agent, str) or not agent:
        return False
    import rate_incidents  # noqa: PLC0415 - imported locally like this module's other reads of it

    if profile.get("requested_model") in rate_incidents.refused_models(agent):
        return False
    cap = tier_ceiling(agent)
    if cap is None:
        return True
    profile_id = profile.get("profile_id")
    if not isinstance(profile_id, str):
        return False
    registered = execution_profiles.PROFILE_REGISTRY.get(profile_id)
    if not registered or any(
        profile.get(key) != registered.get(key) for key in ("agent", "requested_model")
    ):
        return False
    tiers = MODEL_TIERS.get(agent, {})
    permitted = {
        tiers[tier] for tier in MODEL_TIER_NAMES[: MODEL_TIER_NAMES.index(cap) + 1] if tier in tiers
    }
    return profile.get("requested_model") in permitted


def _tier_model(agent: str, mode: str | None) -> str | None:
    """Model for a router `mode` token, or None to leave --model off.

    Tier tokens select a model. Non-tier modes keep the CLI default unless an
    explicit cap requires a known bounded model; an absent automatic profile
    must not bypass that cap through the CLI's default model.
    An explicit `requested_model`/profile bypasses this entirely, so the ceiling constrains
    ROUTINE routing without ever making the frontier model unreachable.
    """
    if mode not in MODEL_TIER_NAMES:
        cap = tier_ceiling(agent)
        return resolve_model(agent, cap) if cap is not None else None
    return resolve_model(agent, effective_tier(agent, mode))


def gemini_model_health(*, refresh: bool = False) -> dict:
    """Back-compat shim: health of the gemini seat's full (Pro) tier."""
    return model_health("gemini", "full", refresh=refresh)


def gemini_model() -> str:
    """Model passed to agy print mode for the full tier.

    Antigravity 1.0.10 can fail print mode with no stdout when neither PlanModel nor RequestedModel
    is specified, so this is always explicit. Resolved against `agy models` (cached) so a Google
    rename degrades to a live sibling instead of killing the seat.
    """
    return resolve_model("gemini", "full") or DEFAULT_GEMINI_MODEL


def model_identity(agent: str, mode: str | None = None, profile=None) -> str | None:
    """Best-effort stable model/mode tag for drift detection.

    Some CLIs hide the exact default model. In those cases record the adapter's
    chosen lane/mode rather than guessing a vendor model string; that is still
    enough to notice a switch from one routed capability path to another.
    """
    if profile is not None:
        selected = execution_profiles.get_profile(profile)
        if selected["agent"] != agent:
            raise ValueError(f"profile {selected['profile_id']} does not belong to {agent}")
        return selected["requested_model"]
    if agent in ("codex", "claude"):
        tiered = _tier_model(agent, mode)
        if tiered:
            # Records the id we ACTUALLY sent instead of a generic lane tag. This lands in
            # `runs.model` only — it is NOT provenance: research_scheduler.model_drifted() reads
            # execution_attempts.resolved_model and deliberately ignores legacy runs.model tags,
            # and feedback.record_execution_attempt still rejects adapter tags outright.
            return tiered
        return f"{agent}:{mode or 'full'}:default"
    if agent == "cursor":
        # The `cursor:` prefix STAYS. Tried stripping it 2026-08-22 and reverted: it is not
        # ignorance about the model -- `--model` is sent bare and `CURSOR_COMPOSER_MODEL` names it --
        # it records WHICH SEAT served the work, and this seat is metered separately. `runs.model`
        # is a drift tag, so the router belongs in it; this module's own selftest asserts the prefix
        # and four other modules depend on it. The bare vendor id lives on the execution PROFILE's
        # `requested_model`, which is what a provider-resolved model is compared against.
        if mode and mode.startswith("frontier") and ":" in mode:
            return f"cursor:{mode.split(':', 1)[1]}"
        return f"cursor:{CURSOR_COMPOSER_MODEL}"
    if agent == "vibe":
        # NAMED, not a lane tag. `vibe:default` said nothing, which made this seat look permanently
        # unidentifiable when the model is simply single-lane. Read from the CLI's own config on
        # 2026-08-22: `active_model = "mistral-medium-3.5"`, matching the 2026-08-08 tier research.
        #
        # This is the REQUESTED identity. Note the config maps that alias to provider id
        # `mistral-vibe-cli-latest`, which FLOATS -- so an immutable resolved identity still has to
        # come from the provider's own response. Naming
        # the request honestly is an improvement; it is not a resolution claim.
        return VIBE_MODEL
    if agent == "muse":
        return MUSE_MODEL
    if agent == "gemini":
        # The `agy:` prefix STAYS, same reasoning as cursor. agy is a multi-provider ROUTER -- its
        # advertised-models probe lists gemini, claude AND gpt-oss ids -- so recording the router
        # beside the model is real provenance, not a placeholder for an unknown.
        return f"agy:{_tier_model('gemini', mode) or gemini_model() or 'default'}"
    return None


# ---------------------------------------------------------------------------
# CLI-REPORTED EXECUTION IDENTITY
#
# `model_identity()` above is REQUEST-side -- it says what we asked for, lands in `runs.model`, and
# is explicitly not provenance. That left `execution_attempts.resolved_model` with no writer at all
# outside the quarantined trial bridge: 1,374 attempts, 25 of them `worker`, and NONE resolved, so
# `unresolved_model_provenance` blocked every research-claiming completion event in the system
# (203 of 203 on 2026-08-22). The only legal way out is what §2 already names -- "a local Codex
# session rollout may establish CLI-reported identity" -- so read the identity the CLI itself
# recorded for the run, and read it from the CLI's own log rather than inferring it.
#
# WHAT THIS DELIBERATELY DOES NOT DO: it never falls back to the requested model, the catalog, or a
# lane tag. A run whose CLI left no identity returns a NAMED reason and stays unresolved. Grepping a
# run's stdout for a model-shaped string was tried and rejected on 2026-08-22: the offload logs are
# full of `gpt-4o-mini` and `CostModel` because the AGENT WAS EDITING CODE ABOUT MODELS, and a
# fabricated identity is worse than a skipped event.
CODEX_SESSIONS = Path(os.environ.get("ORCH_CODEX_SESSIONS_DIR", HOME / ".codex" / "sessions"))
CLAUDE_PROJECTS = Path(os.environ.get("ORCH_CLAUDE_PROJECTS_DIR", HOME / ".claude" / "projects"))
# EVERY SEAT HERE WAS WRONG. This dict once listed cursor, gemini, vibe and (since-removed) aider as keeping no
# per-session model log, and that was asserted from an eight-line `find | head` -- inferring a
# blocker instead of verifying it. Looking properly, four of them do:
#
#   cursor  ~/.cursor/chats/<h>/<session>/store.db   providerOptions.cursor.modelName
#           joined by the sibling meta.json's `cwd` -- provider-side, not our request echoed back
#   vibe    ~/.vibe/logs/session/<id>/meta.json      config.active_model
#           joined by environment.working_directory, with start_time/end_time
#   gemini  conversation_summaries.db -> brain/<conversation_id>/.../transcript_full.jsonl
#           joined by workspace_uris; the transcript names what actually served
#
# The gemini case is why this matters more than tidiness: agy is a multi-provider ROUTER, and a
# real conversation there was served by `claude-sonnet-4-6` while our profile requests
# `gemini-3.1-pro-high`. The requested model is genuinely not what ran, so any scheme that recorded
# the request as the resolved model would fabricate the attribution -- and model rotation on that
# seat would be measuring the wrong thing entirely.
# The seats a reader exists for. ONE list, consumed by both `can_report_cli_identity` and
# `cli_reported_model`, so "we have a reader" and "we will look" can never disagree -- they did,
# and the answer was False for three seats whose readers were already written.
CLI_IDENTITY_READERS = ("codex", "claude", "cursor", "vibe", "gemini")
CURSOR_CHATS = Path(os.environ.get("ORCH_CURSOR_CHATS_DIR", HOME / ".cursor" / "chats"))
VIBE_SESSIONS = Path(os.environ.get("ORCH_VIBE_SESSIONS_DIR", HOME / ".vibe" / "logs" / "session"))
AGY_HOME = Path(os.environ.get("ORCH_AGY_HOME", HOME / ".gemini" / "antigravity-cli"))
# Empty since aider (the last entry) was removed from the fleet on 2026-11-11.
# GEMINI IS NO LONGER HERE. Its conversation STORE genuinely records no model -- that part was
# verified -- but its CLI LOG does:
#   `model_config_manager.go:311] Propagating selected model override to backend: label="..."`
# and `--log-file` lets the dispatcher give each run its own log, so the join is direct rather than
# a workspace-and-window guess. `_agy_model_for` stays as a store fallback; the per-run log is the
# primary path. The lesson is the recurring one: "the tool does not record it" needed to mean "I
# read every place it could record it", and the first pass had only read the store.
NO_SESSION_LOG_AGENTS: dict[str, str] = {}
# A real vendor model id, used to pick the model out of a transcript that also mentions filenames,
# branch names and prose. Deliberately an ALLOWLIST of vendor families: `_first_real_model` would
# happily accept `claude-fleet-list.sh` from a log otherwise.
VENDOR_MODEL_RE = re.compile(
    r"\b("
    r"gpt-[0-9][A-Za-z0-9.-]*"
    r"|o[0-9]-[A-Za-z0-9.-]+"
    r"|claude-(?:opus|sonnet|haiku)-[0-9][A-Za-z0-9.-]*"
    r"|gemini-[0-9][A-Za-z0-9.-]*"
    r"|composer-[0-9][A-Za-z0-9.-]*"
    r"|(?:mistral|magistral|devstral|codestral)[A-Za-z0-9.-]*"
    r"|gpt-oss[A-Za-z0-9.-]*"
    r")\b"
)
ROLLOUT_TS_RE = re.compile(r"rollout-(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})")


def can_report_cli_identity(agent: str) -> tuple[bool, str | None]:
    """Can this seat's CLI ever establish a resolved model? (capable, reason_it_cannot).

    THE SINGLE AUTHORITY, because the answer decides whether it is honest to write a
    `operation_role='worker'` execution attempt at all. A worker attempt exists to carry model
    provenance; recording one for a seat that can never supply it produces a row asserting the one
    thing it cannot establish, and those rows accumulate forever -- cursor alone offloads ~230 times
    every two days.

    This is a STATIC property of the seat, so it belongs in one place and must never be re-derived
    per run as a prose `fallback_reason` on thousands of rows. Adding a reader for a seat (a session
    log, a transcript) flips this to True and the attempts start being worth recording -- that is
    the drain, and it does not require any of the dead rows to be cleared first.
    """
    key = str(agent or "").strip().lower()
    if key in NO_SESSION_LOG_AGENTS:
        return False, f"no_cli_session_log:{NO_SESSION_LOG_AGENTS[key]}"
    if key in CLI_IDENTITY_READERS:
        return True, None
    return False, f"no_cli_identity_reader_for_agent:{key or 'unknown'}"


def _claude_project_dir(workspace: str | Path) -> Path:
    """Claude turns a cwd into a folder name by replacing all but letters and digits with `-`."""
    resolved = str(Path(workspace).expanduser().resolve())
    return CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", resolved)


def _first_real_model(values: Iterable[str]) -> str | None:
    """First value that survives the resolved-model contract, else None."""
    import feedback  # local: adapters is imported by feedback's callers, not the reverse

    for value in values:
        try:
            accepted = feedback.validate_resolved_worker_model(value)
        except ValueError:
            continue  # `<synthetic>`, `codex:full:default` -- a marker, not an identity
        if accepted:
            return accepted
    return None


def _models_in_jsonl(path: Path, *, limit_bytes: int = 4_000_000) -> list[str]:
    """Every `"model": "..."` string in a JSONL log, newest occurrence last.

    Read as text on purpose. These logs are large and deeply nested (codex records the model at
    seven different paths), and a regex over the raw line is both cheaper and more robust to the
    CLI moving the field than walking a schema we do not own.
    """
    try:
        with path.open("r", errors="ignore") as handle:
            blob = handle.read(limit_bytes)
    except OSError:
        return []
    return re.findall(r'"model"\s*:\s*"([^"]+)"', blob)


def _claude_models_in_jsonl(path: Path) -> list[str]:
    """A failed read is identity uncertainty, never permission to credit an older log."""
    with path.open("r", errors="ignore") as handle:
        blob = handle.read(4_000_000)
    return re.findall(r'"model"\s*:\s*"([^"]+)"', blob)


CODEX_LOG_SESSION_RE = re.compile(r'(?:session id: |"thread_id":\s*")([0-9a-f]{8}-[0-9a-f-]{27})')


def _codex_rollout_for(
    workspace: str | Path,
    started_ts: int | None,
    window_s: int,
    log_file: str | Path | None = None,
) -> Path | None:
    """The rollout file of THIS run: the session its own log names (150 of the 150 newest dispatch logs
    did on 2026-12-28), else the only session in the window whose working directory is `workspace`.
    Two such sessions, or a sibling directory, name nobody (#2184).

    Bounded on purpose: `codex doctor` takes 12.2s because it scans every rollout file, and this
    runs inside reconcile. The filename carries a wall-clock stamp, so a run with a known start is
    narrowed to its own window before any file is opened.
    """
    named = CODEX_LOG_SESSION_RE.search(_read_head(Path(log_file), 20_000)) if log_file else None
    if named:
        return next(CODEX_SESSIONS.rglob(f"rollout-*{named.group(1)}.jsonl"), None)
    target = str(Path(workspace).expanduser().resolve())
    matches: list[Path] = []
    for path in sorted(CODEX_SESSIONS.rglob("rollout-*.jsonl"), reverse=True):
        if started_ts is not None:
            match = ROLLOUT_TS_RE.search(path.name)
            if match:
                try:
                    stamp = time.mktime(time.strptime(match.group(1), "%Y-%m-%dT%H-%M-%S"))
                except ValueError:
                    stamp = None
                if stamp is not None and abs(stamp - started_ts) > window_s:
                    continue
        try:
            with path.open("r", errors="ignore") as handle:
                head = handle.readline()
        except OSError:
            continue
        try:
            meta = json.loads(head or "{}")
        except json.JSONDecodeError:
            continue
        payload = meta.get("payload") if isinstance(meta, dict) else None
        if isinstance(payload, dict) and str(payload.get("cwd") or "") == target:
            matches.append(path)
    return matches[0] if len(matches) == 1 else None


def _cursor_model_for(workspace: str, started_ts: int | None, window_s: int) -> str | None:
    """Model recorded in cursor's own chat store for the session that ran in `workspace`.

    `meta.json` carries `cwd` and millisecond timestamps; the sibling `store.db` holds the message
    blobs, where the provider's own `providerOptions.cursor.modelName` names what served. That is
    provider-side identity, not the `--model` we asked for.
    """
    target = str(Path(workspace).expanduser().resolve())
    for meta_path in sorted(CURSOR_CHATS.glob("*/*/meta.json"), reverse=True):
        try:
            meta = json.loads(meta_path.read_text(errors="ignore") or "{}")
        except (OSError, json.JSONDecodeError):
            continue
        if str(meta.get("cwd") or "") != target:
            continue
        if started_ts is not None:
            stamp = int((meta.get("updatedAtMs") or meta.get("createdAtMs") or 0) / 1000)
            if stamp and abs(stamp - started_ts) > window_s:
                continue
        store = meta_path.parent / "store.db"
        if not store.exists():
            continue
        try:
            conn = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
            try:
                rows = conn.execute("SELECT data FROM blobs").fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        for (blob,) in rows:
            text = (
                blob.decode("utf-8", "ignore")
                if isinstance(blob, (bytes, bytearray))
                else str(blob)
            )
            found = re.search(r'"modelName"\s*:\s*"([^"]+)"', text)
            if found and VENDOR_MODEL_RE.fullmatch(found.group(1)):
                return found.group(1)
    return None


def _vibe_model_for(workspace: str, started_ts: int | None, window_s: int) -> str | None:
    """Model recorded in vibe's own session meta for the session that ran in `workspace`.

    `environment.working_directory` is the join and `config.active_model` is the model the CLI
    itself had active for that session -- read from vibe's record of the run, not from our request.
    """
    target = str(Path(workspace).expanduser().resolve())
    # Both homes, newest session first (session dirs are `session_YYYYMMDD_HHMMSS_<id>`). Lane runs write
    # under the runtime home (dispatcher forces `save_dir` there); reading only the real home saw 37
    # sessions ending 2026-11-11 while 1,300 lane sessions sat in the runtime home (found 2026-11-27).
    metas = sorted(
        (path for directory in vibe_session_dirs() for path in directory.glob("*/meta.json")),
        key=lambda path: path.parent.name,
        reverse=True,
    )
    for meta_path in metas:
        try:
            meta = json.loads(meta_path.read_text(errors="ignore") or "{}")
        except (OSError, json.JSONDecodeError):
            continue
        env = meta.get("environment") or {}
        if str(env.get("working_directory") or "") != target:
            continue
        if started_ts is not None:
            stamp = _iso_to_epoch(meta.get("start_time"))
            if stamp and abs(stamp - started_ts) > window_s:
                continue
        model = str((meta.get("config") or {}).get("active_model") or "").strip()
        if model and VENDOR_MODEL_RE.fullmatch(model):
            return model
    return None


def _agy_model_for(workspace: str, started_ts: int | None, window_s: int) -> str | None:
    """Model that actually served an agy conversation in `workspace`.

    THE SEAT WHERE THIS MATTERS MOST. agy is a multi-provider router: a real conversation was served
    by `claude-sonnet-4-6` while the profile requests `gemini-3.1-pro-high`. `conversation_summaries`
    maps `workspace_uris` to a `conversation_id`, and that id is the brain directory holding the
    transcript which names the model.
    """
    target = str(Path(workspace).expanduser().resolve())
    index = AGY_HOME / "conversation_summaries.db"
    if not index.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT conversation_id, workspace_uris, last_modified_time "
                "FROM conversation_summaries ORDER BY last_modified_time DESC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    for conversation_id, uris, modified in rows:
        if target not in str(uris or ""):
            continue
        if started_ts is not None and modified:
            # The store writes ISO text ("2026-11-21 02:01:48.016126+00:00"). `int()` on it raised, and
            # took the caller's completion down with it (found 2026-12-24). A time that cannot be read
            # cannot place the conversation in this run's window, so it is not this run's.
            stamp = _iso_to_epoch(modified)
            if stamp is None or abs(stamp - started_ts) > window_s:
                continue
        logs = AGY_HOME / "brain" / str(conversation_id) / ".system_generated" / "logs"
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            model = _first_real_model(VENDOR_MODEL_RE.findall(_read_head(logs / name)))
            if model:
                return model
    return None


def _read_head(path: Path, limit_bytes: int = 4_000_000) -> str:
    try:
        with path.open("r", errors="ignore") as handle:
            return handle.read(limit_bytes)
    except OSError:
        return ""


def _iso_to_epoch(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        from datetime import datetime

        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return None


def cli_reported_model(
    agent: str,
    workspace: str | Path | None,
    *,
    started_ts: int | None = None,
    window_s: int = 7200,
    log_file: str | Path | None = None,
) -> dict:
    """Identity the agent's own CLI recorded for the run in `workspace`.

    Always returns a dict, never None, and always says why when it says nothing:
    ``{"model": str | None, "cli_version": str | None, "source": str | None, "reason": str | None}``.
    An unresolved answer with a named reason is the whole point -- silence here was indistinguishable
    from "no such run".

    `log_file` is THIS run's dispatch log. It is what makes the gemini answer per-run rather than a
    workspace-and-window guess (see that branch); callers without one still get the store fallback.
    """
    blank = {"model": None, "cli_version": None, "source": None, "reason": None}
    if agent in NO_SESSION_LOG_AGENTS:
        return {**blank, "reason": f"no_cli_session_log:{NO_SESSION_LOG_AGENTS[agent]}"}
    if not workspace:
        return {**blank, "reason": "no_workspace_recorded_for_run"}
    if agent == "codex":
        path = _codex_rollout_for(workspace, started_ts, window_s, log_file)
        if path is None:
            return {**blank, "reason": "no_codex_rollout_matched_workspace"}
        model = _first_real_model(_models_in_jsonl(path))
        if not model:
            return {**blank, "reason": "codex_rollout_named_no_real_model"}
        version = None
        try:
            meta = json.loads(path.open("r", errors="ignore").readline() or "{}")
            version = ((meta.get("payload") or {}) or {}).get("cli_version")
        except (OSError, json.JSONDecodeError):
            version = None
        return {"model": model, "cli_version": version, "source": str(path), "reason": None}
    if agent == "gemini":
        # PER-RUN LOG FIRST, STORE SECOND -- the precedence the comment above
        # `NO_SESSION_LOG_AGENTS` has always claimed while this function did the opposite: `gemini`
        # mapped only to `_agy_model_for` and `model_label_from_agy_log` was never called from here,
        # so a gemini run resolved from the conversation store ONLY. Commit fe59bc7 ("the run
        # reports its own model") settles which way to fix it: agy's log line belongs to THIS run,
        # because the
        # dispatcher gives each run its own `--log-file`, where the store has to be matched by
        # workspace AND time window and can pick up a neighbour's session.
        agy_log = agy_log_for(log_file)
        if agy_log is not None:
            label = model_label_from_agy_log(_read_head(agy_log))
            # `model_id_for_label` resolves against agy's OWN catalog. That resolver had to be fixed
            # FIRST: while it built an id->id map it always fell through to a slug guess, so routing
            # gemini provenance through it would have persisted a heuristic as provider-resolved
            # identity -- CLAUDE.md section 2's exact prohibition.
            model = model_id_for_label("gemini", label) if label else None
            if model:
                return {
                    "model": model,
                    "cli_version": None,
                    "source": str(agy_log),
                    "reason": None,
                }
        model = _agy_model_for(str(workspace), started_ts, window_s)
        if model:
            return {
                "model": model,
                "cli_version": None,
                "source": "gemini-session-store",
                "reason": None,
            }
        # The reason names what was actually SEARCHED, so a run dispatched without a log is
        # distinguishable from one whose log named nothing.
        return {
            **blank,
            "reason": (
                "no_gemini_model_in_run_log_or_session_store"
                if agy_log is not None
                else "no_gemini_session_matched_workspace"
            ),
        }
    if agent in ("cursor", "vibe"):
        reader = {"cursor": _cursor_model_for, "vibe": _vibe_model_for}[agent]
        model = reader(str(workspace), started_ts, window_s)
        if not model:
            return {**blank, "reason": f"no_{agent}_session_matched_workspace"}
        return {
            "model": model,
            "cli_version": None,
            "source": f"{agent}-session-store",
            "reason": None,
        }
    if agent == "claude":
        try:
            directory = _claude_project_dir(workspace)
            try:
                directory_stat = directory.stat()
            except FileNotFoundError:
                return {**blank, "reason": "no_claude_transcript_dir_for_workspace"}
            if not stat.S_ISDIR(directory_stat.st_mode):
                return {**blank, "reason": "no_claude_transcript_dir_for_workspace"}
            # Path.is_dir/glob suppress some OSErrors on supported Python versions.
            # Explicit stat/scandir keeps denied/disappearing discovery unresolved.
            with os.scandir(directory) as entries:
                newest = sorted(
                    (
                        (Path(entry.path), entry.stat().st_mtime)
                        for entry in entries
                        if entry.name.endswith(".jsonl")
                    ),
                    key=lambda item: item[1],
                    reverse=True,
                )
            for path, _mtime in newest[:4]:
                model = _first_real_model(_claude_models_in_jsonl(path))
                if model:
                    return {
                        "model": model,
                        "cli_version": None,
                        "source": str(path),
                        "reason": None,
                    }
        except OSError as exc:
            # Identity enrichment must remain unresolved when its store cannot be read,
            # including a valid cwd whose encoded Claude key exceeds NAME_MAX.
            # Never substitute a requested model or a neighbouring workspace.
            reason = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
            return {**blank, "reason": f"claude_transcript_probe_oserror:{reason}"}
        return {**blank, "reason": "claude_transcript_named_no_real_model"}
    return {**blank, "reason": f"no_cli_identity_reader_for_agent:{agent}"}


def workspace_path(cwd: str | Path | None) -> Path:
    """The ONE spelling of an agent's workspace: user-expanded, absolute, symlinks resolved.

    gemini's `--add-dir` is agy's write-isolation guard, and the dispatcher names the same
    directory again in the GEMINI WORKSPACE prompt line, the spawn cwd and the claim's `worktree`.
    Each site used to normalise on its own and `plan_dispatch` did not, so under a runtime reached
    through a symlink (macOS `/var` -> `/private/var`, which every mktemp scratch runtime is) one
    dispatch named its workspace with two strings. Every one of those sites takes it from here.
    (2026-10-02)
    """
    return Path(cwd or ".").expanduser().resolve()


class WorkspaceRefused(ValueError):
    """An agent run was about to be given a workspace that is or contains a protected directory.

    A ValueError, so a caller that already treats an unbuildable command as a skip skips the run
    instead of starting it."""


def protected_workspace_anchors() -> list[tuple[Path, str]]:
    """The directories no agent workspace may be or contain, each with what it holds.

    A workspace is where an agent run may WRITE. codex turns `--cd` into a write entry of the run's
    own permission profile, so `writable_roots` in ~/.codex/config.toml cannot narrow it. agy's
    `--add-dir` is agy's write-isolation guard. cursor, claude and vibe have no sandbox and work in
    the process cwd. Nothing checked the workspace until 2026-10-05, and the tick runs from launchd
    with cwd `/`, where a role's `cwd="."` default resolves. Measured from the capacity ledger,
    1,521 offloads ran in `/` from 2026-07-10 to 2026-10-02 (gemini 1,279, cursor 224, codex 18);
    1,513 of them were redirect or triage role runs. 5 more ran in the home directory. A real
    `codex exec` from `/` could write `~/.codex/config.toml`, `~/.codex/bin` and `~/.claude`.

    Read at call time, so a test or a second instance moves them with its environment. Every home
    counts: `$HOME` and the account's home differ when a sandbox moves HOME, and the real one still
    holds the real control plane. The two config roots are the whole-tree grants the owner removed
    from `writable_roots` on 2026-10-05: each holds files that run, or are obeyed, outside any
    sandbox. The state dir, the local runtime (the Brain and the capability ledger) and the exec
    mirror (the dispatcher's own code) sit inside `~/.codex` by default, and their overrides are
    named too, so an instance that moves them keeps them out of reach. On macOS each anchor is
    named again by its data-volume path, because a firmlink makes `/Users/x` and
    `/System/Volumes/Data/Users/x` one directory.
    """
    homes = [Path.home()]
    try:
        import pwd

        account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        if account_home not in homes:
            homes.append(account_home)
    except (ImportError, KeyError, OSError):
        pass
    anchors: list[tuple[Path, str]] = [(Path("/"), "the filesystem root")]
    for home in homes:
        anchors += [
            (home, "the user's home"),
            (home / ".codex", "codex's config root (config.toml, bin, the lanes)"),
            (home / ".claude", "claude's config root"),
            (
                home / ".codex" / "orchestrator",
                "the orchestrator's default state dir and local runtime (the Brain, the ledger)",
            ),
            (
                home / ".codex" / "orchestrator-mirror",
                "the exec mirror launchd runs (the dispatcher's own code)",
            ),
        ]
    for variable, holds in (
        ("ORCH_STATE_DIR", "the orchestrator's state dir"),
        ("ORCH_LOCAL_RUNTIME", "the orchestrator's local runtime (the Brain, the ledger)"),
        ("ORCH_MIRROR", "the exec mirror launchd runs (the dispatcher's own code)"),
    ):
        if os.environ.get(variable):
            anchors.append((Path(os.environ[variable]), holds))
    if MACOS_DATA_VOLUME.is_dir():
        data = _canonical_anchor(MACOS_DATA_VOLUME)
        for anchor, holds in list(anchors):
            canonical = _canonical_anchor(anchor)
            if canonical != Path("/") and not canonical.is_relative_to(data):
                anchors.append((data / canonical.relative_to("/"), f"{holds}, by its data path"))
    return anchors


# macOS mounts the data volume a second time here, and a firmlink makes `/Users/x` and
# `/System/Volumes/Data/Users/x` the same directory. A module constant so a test can point it at a
# directory of its own; it does not exist on Linux, where it adds nothing.
MACOS_DATA_VOLUME = Path("/System/Volumes/Data")


def _canonical_anchor(anchor: Path) -> Path:
    """`anchor` expanded and resolved, or absolute as written when that fails. Never raises: a
    malformed override such as ORCH_STATE_DIR="~nosuchuser/x" must not stop every dispatch."""
    try:
        return anchor.expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(anchor))


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def broad_workspace_reason(cwd: str | Path | None) -> str | None:
    """Why `cwd` may not be an agent's workspace, or None when it may.

    Refused when the workspace IS or CONTAINS a protected directory, because granting a directory
    grants everything under it. Compared twice. The canonical spelling (`workspace_path`) also covers
    a path that does not exist yet. Directory identity (device, inode) along each anchor's ancestry
    catches what a spelling can hide: a case variant on a case-insensitive volume (`/USERS/teacher`
    is `/Users/teacher` on APFS, and `resolve()` keeps the case it was given).
    """
    workspace = workspace_path(cwd)
    workspace_id = _dir_identity(workspace)
    for anchor, holds in protected_workspace_anchors():
        canonical = _canonical_anchor(anchor)
        lineage = (canonical, *canonical.parents)
        identities = [_dir_identity(p) for p in lineage] if workspace_id is not None else []
        if workspace in lineage or workspace_id in identities:
            same = workspace == canonical or (identities and identities[0] == workspace_id)
            return f"{workspace} {'is' if same else 'contains'} {holds} ({canonical})"
    return None


def scratch_workspace_root() -> Path:
    """Where a run with no safe workspace of its own gets a directory of its own."""
    state = os.environ.get("ORCH_STATE_DIR") or Path.home() / ".codex" / "orchestrator"
    return Path(state) / "scratch-workspaces"


# An EMPTY scratch directory older than this is removed when the next one is made. os.rmdir refuses
# anything else, so whatever an agent wrote stays for its caller to read.
SCRATCH_PRUNE_AFTER_S = 86400
_SCRATCH_NAME = re.compile(r"^\d{8}T\d{6}Z-")


def scratch_workspace(agent: str) -> Path:
    """A fresh, empty directory of the run's own, for a run that has no safe workspace.

    One per run, made by mkdtemp, never shared or reused. If the state dir cannot hold it, the
    system temp dir is tried. If neither can, WorkspaceRefused names both and the run does not
    start.
    """
    prefix = time.strftime("%Y%m%dT%H%M%SZ-", time.gmtime()) + re.sub(r"[^\w.-]", "_", agent) + "-"
    roots = (
        scratch_workspace_root(),
        Path(tempfile.gettempdir()) / "orchestrator-scratch-workspaces",
    )
    tried: list[str] = []
    for root in roots:
        try:
            root.mkdir(parents=True, exist_ok=True)
            _prune_empty_scratch(root)
            scratch = workspace_path(tempfile.mkdtemp(prefix=prefix, dir=root))
        except OSError as exc:
            tried.append(f"{root}: {exc}")
            continue
        refused = broad_workspace_reason(scratch)
        if refused is None:
            return scratch
        tried.append(refused)
    raise WorkspaceRefused(f"no scratch workspace could be made ({'; '.join(tried)})")


def _prune_empty_scratch(root: Path) -> None:
    cutoff = time.time() - SCRATCH_PRUNE_AFTER_S
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        if not _SCRATCH_NAME.match(entry.name):
            continue
        try:
            stat = entry.stat(follow_symlinks=False)
            if entry.is_dir(follow_symlinks=False) and stat.st_mtime < cutoff:
                os.rmdir(entry.path)
        except OSError:
            pass  # not empty, or already gone: either way it stays as it is


def agent_workspace(cwd: str | Path | None, *, agent: str) -> tuple[Path, dict | None]:
    """The workspace an agent run gets: `cwd` made canonical, or a fresh scratch directory.

    The scratch directory (`scratch_workspace`) replaces a requested workspace that
    `broad_workspace_reason` refuses. Relocating rather than refusing keeps a role running when its
    caller had nowhere better to point it: the tick's cwd is `/`. The run can still read by
    absolute path whatever it could read before, and it can write only its own empty directory. The
    second value is None when the requested workspace is used. Otherwise it says what was refused,
    why, and where the run went; the caller logs it, tells the agent and returns it.
    """
    requested = workspace_path(cwd)
    reason = broad_workspace_reason(requested)
    if reason is None:
        return requested, None
    try:
        scratch = scratch_workspace(agent)
    except WorkspaceRefused as exc:
        raise WorkspaceRefused(f"{reason}, and {exc}") from exc
    return scratch, {"requested": str(requested), "reason": reason, "workspace": str(scratch)}


def refuse_broad_workspace(agent: str, workspace: str | Path | None) -> None:
    """Raise WorkspaceRefused when `workspace` may not be `agent`'s. The backstop every spawner
    that cannot relocate applies: build_command, exp_abcd's arms and evaluators, dispatch()."""
    reason = broad_workspace_reason(workspace)
    if reason is not None:
        raise WorkspaceRefused(
            f"refusing to grant {agent} the workspace {reason}; relocate it first with "
            "adapters.agent_workspace, as dispatcher.offload does"
        )


# A CALLER'S WRITE BOUNDARY: directories an offload may not write (`protect`) and the directories
# inside them it may (`allow`). Built for the research program (2026-10-11), whose driver handed
# every worker the program's own code directory as its cwd. From 2026-09-06 to 10-04, 232 workers
# ran there (cursor 144, gemini 50, codex 36, vibe 2): codex could write it because `--cd` is a
# write entry, and cursor, agy and vibe have no sandbox at all, so 232 of 232 could rewrite
# driver.py and program.py, which launchd runs every 15 minutes outside any sandbox, and the briefs,
# queue and owner notes the next worker obeys. Opt-in: no boundary leaves every argv byte-identical.
SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def write_boundary_roots(
    protect: list[str | Path] | tuple[str | Path, ...],
    allow: list[str | Path] | tuple[str | Path, ...],
    cwd: str | Path,
    *,
    agent: str,
) -> tuple[list[str], list[str]]:
    """Resolve a write boundary to (protect, allow), allow led by the run's own cwd.

    Paths are resolved because seatbelt and codex both match the RESOLVED path: /tmp is
    /private/tmp on macOS, and an unresolved spelling would grant or protect nothing. Every allow
    root passes the same broad-workspace backstop as a workspace: a grant of `/`, the home dir or
    the control plane would undo the boundary it belongs to. An empty `protect` is refused, because
    a boundary that protects nothing would read as one that holds. A protected path under a writable
    grant is refused too (seatbelt applies the last matching rule, so a grant over a subtree undoes
    a deny on that subtree), except the writable root's own `.git` when the run receives an
    enforced profile that denies `.git` there."""
    protected = list(dict.fromkeys(str(Path(p).expanduser().resolve()) for p in protect))
    if not protected:
        raise WorkspaceRefused(f"refusing {agent} a write boundary that protects nothing")
    granted: list[str] = []
    for root in [cwd, *allow]:
        resolved = str(Path(root).expanduser().resolve())
        refuse_broad_workspace(agent, resolved)
        if resolved not in granted:
            granted.append(resolved)
    for path in protected:
        protected_path = Path(path)
        for grant in granted:
            root = Path(grant)
            # Seatbelt's last-match rule voids a deny when an allow covers the same subtree.
            # Refuse strict descendants only: codex offload always grants cwd while protecting
            # ancestors that contain it; equality is intentional there and not a seatbelt overlap.
            if agent == "cursor" and protected_path == root:
                raise WorkspaceRefused(
                    f"refusing {agent}: protected path {path} equals writable grant {grant}"
                )
            if root in protected_path.parents:
                if protected_path == root / ".git" and write_boundary_unenforceable(agent) is None:
                    continue
                raise WorkspaceRefused(
                    f"refusing {agent}: protected path {path} lies under writable grant {grant}"
                )
    return protected, granted


def _seatbelt_quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def seatbelt_write_profile(protect: list[str], allow: list[str]) -> str:
    """The sandbox-exec profile for an agent with no sandbox of its own.

    Everything is allowed except writes under `protect`; the `allow` roots inside them are writable
    again, but never a `.git` beneath one, matching what codex's own sandbox does to a writable root:
    a clone's `config` and `hooks/` run later, outside any sandbox, in whoever pulls it next. Seatbelt
    applies the LAST rule that matches, so the order is deny, allow, deny-git. It covers the agent's
    whole process tree (its shell tool included), and also refuses rename and unlink. Measured
    2026-10-11: a write, a rename and an `rm -rf` under a protected dir were refused, a write to a
    granted dir and to /tmp succeeded, and cursor-agent, agy and vibe each started under it."""
    rules = ["(version 1)", "(allow default)"]
    rules += [f"(deny file-write* (subpath {_seatbelt_quote(p)}))" for p in protect]
    rules += [f"(allow file-write* (subpath {_seatbelt_quote(a)}))" for a in allow]
    for a in allow:
        # Escape the path for the regex, then the whole regex for the Seatbelt string literal.
        # Pass the escaped pattern as an ordinary SBPL string. The #" reader uses different
        # escaping; native sandbox-exec rejects the doubly escaped regex-reader form.
        pattern = f"^{re.escape(a)}/(.*/)?\\.git(/|$)"
        rules.append(f"(deny file-write* (regex {_seatbelt_quote(pattern)}))")
    return "".join(rules)


def write_boundary_unenforceable(agent: str) -> str | None:
    """Why `agent` cannot be held to a write boundary on this machine, or None when it can.

    One predicate for the dispatcher's early refusal and `apply_write_boundary`'s backstop, so the
    two cannot disagree about which runs are bounded."""
    if agent == "codex":
        if codex_bypass_inner_sandbox():
            return (
                "refusing codex: a write boundary was requested and the inner sandbox is "
                "bypassed (ORCH_CODEX_BYPASS_INNER_SANDBOX / CODEX_SANDBOX)"
            )
        return None
    if agent == "muse":
        # muse runs inside its OWN sandbox (--disable-approval keeps it on), so a seatbelt profile
        # around it is a nested seatbelt, which macOS has refused elsewhere here (the codex case just
        # below). Not yet shown to hold for muse, so fail closed with a named reason (2026-10-15).
        return (
            "refusing muse: a write boundary was requested, and muse runs in its own sandbox; "
            "a nested seatbelt profile around it has not been shown to hold"
        )
    if not Path(SANDBOX_EXEC).exists():
        return f"refusing {agent}: a write boundary was requested and {SANDBOX_EXEC} is absent"
    if os.environ.get("CODEX_SANDBOX"):
        return (
            f"refusing {agent}: a write boundary was requested inside a codex sandbox, which "
            "refuses a nested seatbelt profile"
        )
    return None


def apply_write_boundary(
    agent: str, argv: list[str], protect: list[str], allow: list[str]
) -> list[str]:
    """Enforce a resolved boundary on an agent that has no sandbox of its own.

    codex is enforced by its own sandbox and is not touched here (`build_command(write_roots=)`
    grants its roots). cursor-agent and agy also confine their file TOOLS to a workspace, so each
    allow root beyond the cwd joins it with `--add-dir`; the seatbelt profile is what holds against
    their shells. Fails closed: with no sandbox-exec, or inside another seatbelt (which refuses a
    nested profile at start), the run is refused rather than run unbounded."""
    reason = write_boundary_unenforceable(agent)
    if reason:
        raise WorkspaceRefused(reason)
    if agent == "codex":
        return list(argv)
    out = list(argv)
    if agent in ("cursor", "gemini"):
        for root in allow[1:]:
            out += ["--add-dir", root]
    return [SANDBOX_EXEC, "-p", seatbelt_write_profile(protect, allow), *out]


# The complete data-only controls below were inspected in this installed CLI's
# embedded help. An upgrade must be requalified; unknown flags are not a tool fence.
DATA_ONLY_CLAUDE_SHA256 = "c9b5341637becbd423ddffc5b254afb645682a3868cb708bbc6cc0e7bb419937"
_DATA_ONLY_CLAUDE_PROBE_TTL_SECONDS = 5.0
_DATA_ONLY_CLAUDE_PROBE_LOCK = threading.Lock()
_DATA_ONLY_CLAUDE_PROBE_CACHE: dict[tuple[str, tuple[int, ...], str], float] = {}


def _data_only_claude_binary() -> str:
    name = shutil.which("claude")
    if not name:
        raise ValueError("data-only Claude CLI is absent")
    path = Path(name).resolve(strict=True)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= 256 * 1024 * 1024:
        raise ValueError("data-only Claude CLI is not a bounded regular binary")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        remaining = before.st_size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError("data-only Claude CLI changed during qualification")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ValueError("data-only Claude CLI changed during qualification")
        opened = os.fstat(stream.fileno())
    after = path.stat()

    def identity(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_mode,
            info.st_uid,
            info.st_gid,
        )

    if (
        identity(before) != identity(opened)
        or identity(opened) != identity(after)
        or digest.hexdigest() != DATA_ONLY_CLAUDE_SHA256
    ):
        raise ValueError("data-only Claude CLI controls are not qualified for this binary")
    return str(path)


def _data_only_claude_probe_key() -> tuple[str, tuple[int, ...], str]:
    name = shutil.which("claude")
    if not name:
        raise ValueError("data-only Claude CLI is absent")
    path = Path(name).resolve(strict=True)
    info = path.stat()
    return (
        str(path),
        (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
            info.st_mode,
            info.st_uid,
            info.st_gid,
        ),
        DATA_ONLY_CLAUDE_SHA256,
    )


def _data_only_claude_eligibility_binary() -> str:
    """Cache successful eligibility briefly; actual launches always rehash fully."""
    with _DATA_ONLY_CLAUDE_PROBE_LOCK:
        before = _data_only_claude_probe_key()
        observed = time.monotonic()
        cached = _DATA_ONLY_CLAUDE_PROBE_CACHE.get(before)
        if cached is not None and 0 <= observed - cached < _DATA_ONLY_CLAUDE_PROBE_TTL_SECONDS:
            if _data_only_claude_probe_key() != before:
                raise ValueError("data-only Claude CLI changed during eligibility probe")
            return before[0]
        verified = _data_only_claude_binary()
        if verified != before[0] or _data_only_claude_probe_key() != before:
            raise ValueError("data-only Claude CLI changed during eligibility probe")
        _DATA_ONLY_CLAUDE_PROBE_CACHE.clear()
        _DATA_ONLY_CLAUDE_PROBE_CACHE[before] = time.monotonic()
        return verified


# Installed-source findings are candidate metadata, never execution authority.
# Do not turn an advertised flag, environment override or fixture success into
# a native no-tools fence. A real supported builder needs a separate reviewed
# immutable runtime and confinement contract before this refusal can change.
_NON_CLAUDE_DATA_ONLY_GAPS = {
    "cursor": (
        "empty allowed-tools is an unverified remote header, not a local execution fence",
        "hook loading is independent of workspace-context exclusion",
        "no complete MCP/hooks/no-fallback launch contract is established",
        "wrapper identity omits bundled node, JavaScript and native dependency closure",
    ),
    "vibe": (
        "native wildcard denial and zero-source discovery exist; production admission is not wired",
        "experimental public-API candidate needs an observing backend and imports/closure review",
        "exact model and high thinking are configurable; served identity/effort remain unmeasured",
        "exact server model acceptance and subscription/no-paid-route assurance are unprobed",
    ),
    "gemini": (
        "print/plan/sandbox and slash-command disabling do not disable all tools",
        "no complete MCP/hooks/project-context/no-fallback launch contract is established",
    ),
    "muse": (
        "selective tool disables and empty preset do not establish a universal tool fence",
        "no complete MCP/hooks/project-context/no-fallback launch contract is established",
        "auto-updating wrapper and selected native payload require separate immutable identities",
    ),
}


def non_claude_data_only_boundary(agent: str, mode: str | None = "assess") -> dict[str, Any]:
    """Pure fail-closed builder admission; never probes auth, CLIs or config.

    This reports transport engineering gaps, not model capability or entitlement.
    All currently inspected non-Claude candidates remain unsupported. The return
    value is diagnostic evidence only and cannot enable a command or a role.
    """
    if agent == "claude":
        raise ValueError("Claude retains its independent installed-binary confinement gate")
    gaps = list(
        _NON_CLAUDE_DATA_ONLY_GAPS.get(
            agent, ("no reviewed data-only builder and complete native confinement contract",)
        )
    )
    problem = (
        "data-only transport requires explicit assess mode"
        if mode != "assess"
        else f"data-only tool boundary unsupported for {agent}"
    )
    return {
        "agent": agent,
        "transport": "offload",
        "mode": mode,
        "status": "unsupported",
        "command_available": False,
        "native_confinement_qualified": False,
        "model_suitability": "not_assessed",
        "entitlement": "unknown",
        "evidence_kind": (
            "installed_source_metadata_only"
            if agent in _NON_CLAUDE_DATA_ONLY_GAPS
            else "no_reviewed_transport_evidence"
        ),
        "unresolved_controls": gaps,
        "detail": "; ".join(gaps),
        "problem": problem,
    }


def prepare_non_claude_data_only_candidate(
    agent: str,
    *,
    manifest: Any,
    private_root: str | Path,
    profile: str = "vibe-medium-3.5",
    mode: str | None = "assess",
    transport: str = "offload",
) -> dict[str, Any]:
    """Prepare an unverified experimental plan; never admit or invoke a transport.

    The installed Vibe public API has sterile discovery/config primitives that
    the ordinary CLI path does not wire. This helper binds those candidate
    controls to the existing exact profile and reviewed runtime manifest. The
    separate real backend, account and confinement evidence gates remain closed.
    """
    if mode != "assess" or transport != "offload":
        raise ValueError("candidate preparation requires an explicit assess offload")
    if agent != "vibe" or profile != "vibe-medium-3.5":
        raise ValueError("only the exact Vibe Medium 3.5 candidate builder is implemented")
    selected = execution_profiles.get_profile(profile)
    if (
        not selected
        or selected["agent"] != agent
        or selected["requested_model"] != "mistral-medium-3.5"
        or selected["reasoning_effort"] != "high"
    ):
        raise ValueError("candidate profile identity changed")
    import non_claude_data_only_candidate as candidate

    if not isinstance(manifest, candidate.RuntimeManifest):
        raise ValueError("an explicit pinned candidate runtime manifest is required")
    plan = candidate.prepare_vibe_candidate(
        requested_model=selected["requested_model"],
        requested_effort=selected["reasoning_effort"],
        manifest=manifest,
        private_root=Path(private_root),
    ).to_dict()
    return {
        **plan,
        "candidate_builder": "vibe-zero-source-programmatic/v1",
        "profile_identity": execution_profiles.profile_identity(selected),
        "adapter_build_sha256": candidate.pin_file(Path(__file__)).sha256,
        "production_admission": False,
        "activation": False,
    }


def data_only_problem(agent: str, mode: str | None = "assess") -> str | None:
    """Read-only eligibility; no provisioning, CLI invocation, or evidence writes.

    Model/effort/profile authorization remains the caller's normal responsibility.
    Unsupported here does not declare the provider unavailable for ordinary work.
    """
    if mode != "assess":
        return "data-only transport requires explicit assess mode"
    if agent != "claude":
        return non_claude_data_only_boundary(agent, mode)["problem"]
    try:
        _data_only_claude_eligibility_binary()
    except (OSError, ValueError) as exc:
        return str(exc)
    return None


def build_command(
    agent: str,
    prompt: str,
    mode: str | None = None,
    out_file: str | None = None,
    cwd: str | Path | None = None,
    *,
    profile=None,
    transport: str | None = None,
    permission_mode: str | None = None,
    reasoning_effort: str | None = None,
    requested_model: str | None = None,
    commits_in_worktree: bool = False,
    prompt_via_stdin: bool = False,
    prompt_file: str | Path | None = None,
    write_roots: list[str] | None = None,
    data_only: bool = False,
    sandbox_mode: str | None = None,
    record_use: bool = True,
):
    """Construct the CLI argv for one agent. `mode` is agent-specific.

    record_use: False when the argv is only inspected, never run (capacity's launch check). A
    capability heartbeat recorded here then would count a use that never happened.

    sandbox_mode: codex only. When set, that sandbox is emitted and the outer-seat
    bypass is not substituted for it. A read-only profile cannot be widened.

    write_roots: a codex run under a caller's write boundary (`write_boundary_roots`) also gets
    exactly these directories, each with `--add-dir`. A run that cannot honour them refuses: the
    seat bypass has no sandbox to bound. Other agents ignore it here (`apply_write_boundary`).

    cursor: mode None/'composer' -> Composer, `--model CURSOR_COMPOSER_MODEL` (metered);
            'frontier:<model>'   -> draws the metered mid-tier pool with that frontier model.

    commits_in_worktree: the run's job is to commit from `cwd`, a linked worktree. A codex run
    under workspace-write then also gets exactly the git paths that needs
    (`codex_worktree_git_roots`). Offloads are told never to commit, so they never pass it.
    """
    data_only_binary = None
    if data_only:
        problem = data_only_problem(agent, mode)
        if problem:
            raise ValueError(problem)
        if transport != "offload" or not prompt_via_stdin or prompt:
            raise ValueError("data-only transport requires a self-contained stdin offload")
        data_only_binary = _data_only_claude_binary()
    selected_profile = execution_profiles.get_profile(profile) if profile is not None else None
    if selected_profile:
        if selected_profile["agent"] != agent:
            raise ValueError(f"profile {selected_profile['profile_id']} does not belong to {agent}")
        if transport and transport not in selected_profile["transport_support"]:
            raise ValueError(
                f"profile {selected_profile['profile_id']} does not support {transport}"
            )
        immutable = {"reasoning_effort": reasoning_effort, "requested_model": requested_model}
        for key, override in immutable.items():
            if override is not None and override != selected_profile[key]:
                raise ValueError(
                    f"{key} override contradicts immutable profile {selected_profile['profile_id']}"
                )
        profile_permission = selected_profile["permission_mode"]
        if permission_mode is None:
            permission_mode = profile_permission
        elif permission_mode != profile_permission and permission_mode != "read-only":
            raise ValueError(
                f"permission override may narrow to read-only but cannot widen profile {selected_profile['profile_id']}"
            )
        reasoning_effort = selected_profile["reasoning_effort"]
        requested_model = selected_profile["requested_model"]
        mode = mode if mode is not None else selected_profile.get("legacy_adapter_mode")
    if agent == "codex":
        if sandbox_mode is not None:
            if sandbox_mode not in {"read-only", "workspace-write"}:
                raise ValueError(f"unsupported sandbox {sandbox_mode}")
            # Checked before the profile binary so a restricted profile refuses
            # without needing a Codex executable on PATH.
            if (
                selected_profile is not None
                and selected_profile["permission_mode"] == "read-only"
                and sandbox_mode != "read-only"
            ):
                raise ValueError(
                    "restricted profile "
                    f"{selected_profile['profile_id']} cannot widen to {sandbox_mode}"
                )
            if permission_mode == "read-only" and sandbox_mode != "read-only":
                raise ValueError(f"explicit read-only permission cannot widen to {sandbox_mode}")
        model = requested_model or _tier_model("codex", mode)
        use_profile_cli = selected_profile is not None or model == "gpt-6.3-astra"
        cmd = [
            profile_codex_binary(model) if use_profile_cli else "codex",
            "exec",
            "--skip-git-repo-check",
        ]
        workspace = workspace_path(cwd) if cwd is not None else None
        if workspace is not None:
            cmd += ["--cd", str(workspace)]
        # The outer-seat bypass may preserve a workspace-write profile because
        # the parent seatbelt remains authoritative. It must never defeat an
        # explicit read-only narrowing: in that case keep the child sandbox and
        # fail closed if macOS refuses nested seatbelt application.
        # An explicit sandbox_mode is also not
        # replaced by the bypass: the caller asked for that sandbox argument.
        if sandbox_mode is not None:
            sandbox = sandbox_mode
            cmd += ["--sandbox", sandbox]
        elif codex_bypass_inner_sandbox() and mode != "assess" and permission_mode != "read-only":
            sandbox = None
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            sandbox = "read-only" if mode == "assess" else (permission_mode or "workspace-write")
            cmd += ["--sandbox", sandbox]
        # codex makes `--cd` a write entry of the run's permission profile, so a writable run is
        # never handed a workspace that holds `/`, the home dir or the control plane. Only a
        # read-only sandbox, which writes nowhere, may name one.
        if workspace is not None and sandbox != "read-only":
            refuse_broad_workspace(agent, workspace)
        # Only under workspace-write: a read-only run must stay read-only, and full access and
        # the bypass above have no sandbox to widen.
        if commits_in_worktree and sandbox == "workspace-write":
            for root in codex_worktree_git_roots(cwd):
                cmd += ["--add-dir", root]
        if write_roots is not None:
            if sandbox is None:
                raise WorkspaceRefused(write_boundary_unenforceable("codex") or "bypassed")
            if sandbox == "workspace-write":
                for root in write_roots:
                    refuse_broad_workspace(agent, root)
                    cmd += ["--add-dir", str(root)]
        if mode != "assess":
            cmd += ["--json"]
        if model:
            cmd += ["--model", model]
        if reasoning_effort is None and selected_profile is None and not requested_model:
            # A tier-only run (no execution profile) still passes the shared table's level for
            # that tier, so local Codex never falls back to whatever ~/.codex/config.toml says.
            # The level follows the tier actually run (after any seat ceiling), never the asked one.
            reasoning_effort = model_table.tier_effort("codex", effective_tier("codex", mode or ""))
        if reasoning_effort:
            cmd += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
        if out_file:
            cmd += ["--output-last-message", out_file]
        # `-` makes `codex exec` read the prompt from stdin (the dispatcher redirects a file).
        return cmd + (["-"] if prompt_via_stdin and not prompt else [prompt])
    if agent == "claude":
        cmd = (
            [
                # The data_only branch above qualified and assigned this path.
                cast(str, data_only_binary),
                "-p",
                "--input-format",
                "text",
                "--safe-mode",
                "--tools",
                "",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--setting-sources",
                "",
                "--settings",
                '{"disableAllHooks":true}',
                "--disable-slash-commands",
                "--no-session-persistence",
            ]
            if data_only
            # `claude -p` with no positional prompt reads it from stdin (the dispatcher redirects a file).
            else (
                ["claude", "-p", "--dangerously-skip-permissions"]
                if prompt_via_stdin and not prompt
                else ["claude", "-p", prompt, "--dangerously-skip-permissions"]
            )
        )
        model = requested_model or _tier_model("claude", mode)
        if model:
            cmd += ["--model", model]
        if reasoning_effort is not None:
            # Claude 2.1.296 names Opus/Sonnet 5.5 and 2.1.358 also 5.6; both advertise these
            # effort values. This is command support, not role qualification.
            # v1 high-profile history is not retroactively evidence of this flag.
            if (
                model
                not in {
                    "claude-sonnet-5-5",
                    "claude-opus-5-5",
                    "claude-sonnet-5-6",
                    "claude-opus-5-6",
                }
                or not isinstance(reasoning_effort, str)
                or reasoning_effort
                not in {
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                    "max",
                }
            ):
                raise ValueError("unsupported explicit Claude model/reasoning effort")
            cmd += ["--effort", reasoning_effort]
        return cmd
    if agent == "cursor":
        # OFFLOADS ASK FOR stream-json SO THE RUN REPORTS ITS OWN MODEL. cursor's `system/init`
        # event carries `model` (plus cwd and session_id) in the offload's own stdout -- the CLI
        # form of `gen_ai.response.model`. That is exact and per-run, where scraping
        # `~/.cursor/chats` needs a workspace match and a time window and cannot distinguish two
        # runs in the same directory: all 24 cursor offloads shared `/private/tmp`, so no session
        # was attributable to any of them.
        #
        # Lane dispatches retain the terminal JSON for cost reconciliation. Other callers still
        # default to text, including the experiment runner.
        cursor_format = {"offload": "stream-json", "local": "json"}.get(transport or "", "text")
        cmd = [
            "cursor-agent",
            "-p",
            prompt,
            "--force",
            "--output-format",
            cursor_format,
            "--trust",
            "--workspace",
            ".",
        ]
        if requested_model:
            cmd += ["--model", requested_model]
        elif mode and mode.startswith("frontier") and ":" in mode:
            cmd += [
                "--model",
                mode.split(":", 1)[1],
            ]  # explicit opt-in -> spends the metered mid-tier pool
        else:
            # OWNER POLICY 2026-08-08: Composer ONLY, never frontier. Passing no --model does NOT
            # mean Composer — it means `auto`, which selects across all 193 advertised models
            # (Opus 5, GPT-5.3-codex-xhigh, Grok 4.5 ...). Pinning composer explicitly is the
            # difference between "probably cheap" and "Composer, guaranteed". Bare 'frontier'
            # lands here too, so a stray frontier hint can never blind-spend the pool.
            cmd += ["--model", CURSOR_COMPOSER_MODEL]
        return cmd
    if agent == "vibe":
        # Mistral Vibe CLI on subscription login (flat all-day; PAYG overflow). Headless:
        # --prompt + --auto-approve + --output text. FIX 2026-06-15: add --trust. Without it vibe runs
        # UNTRUSTED in the worktree and SILENTLY IGNORES the repo's AGENTS.md / project config (warns
        # "<dir> is not trusted; project configuration will be ignored") — losing convention context.
        # --trust trusts the cwd for this invocation only (the spawner sets cwd to the target worktree).
        return ["vibe", "--prompt", prompt, "--auto-approve", "--output", "text", "--trust"]
    if agent == "muse":
        # Muse Code (Meta) on the owner's SUBSCRIPTION LOGIN (keychain OAuth, device-code), never an
        # API key: `META_API_KEY` always overrides the login, and a Default-Project key metered pay-as-you-go
        # (measured on the live console 2026-10-15; the `Muse Code`-project key is untested), so the dispatcher wrapper scrubs it (`_agent_runtime_prelude`).
        # --disable-approval skips prompts but KEEPS the sandbox (Meta: `--yolo` drops both, so it is
        # forbidden here). --no-foreign-personal-context stops the owner's personal Claude Code/Codex
        # rules and 30 skills from steering a fleet worker; --no-session-log keeps the prompt off disk.
        # JSONL makes lifecycle evidence machine-readable, but it contains no token/usage receipt
        # (37 events inspected).  The prompt travels by file so it neither becomes shell syntax nor
        # leaks into process listings; callers own the short-lived file and remove it after the run.
        cmd = [
            "muse",
            "exec",
            "--json",
            "--no-foreign-personal-context",
            "--no-session-log",
            "--disable-approval",
            "--max-model-steps",
            str(max(1, _env_int("ORCH_MUSE_MAX_MODEL_STEPS", 25))),
        ]
        if requested_model:
            cmd += ["--model", requested_model]
        if reasoning_effort is not None:
            if not isinstance(reasoning_effort, str) or reasoning_effort not in {
                "none",
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
                "ultra",
            }:
                raise ValueError("unsupported explicit Muse reasoning effort")
            cmd += ["--reasoning-effort", reasoning_effort]
        if prompt_file is not None:
            return cmd + ["--prompt-file", str(prompt_file)]
        return cmd + [prompt]
    if agent == "gemini":
        # agy (Antigravity): -p/--print runs headless; auth auto-loads from ~/.gemini; generous
        # --print-timeout so it doesn't self-terminate (default 5m). FIX 2026-06-15: agy's -p mode
        # WRITES ONLY to dirs in its workspace — without `--add-dir <cwd>` it falls back to an internal
        # scratch workspace, leaving the real cwd EMPTY while narrating success (the false-success bug
        # seen in scorecard-eval/invman1). Use the absolute cwd so Antigravity cannot resolve a
        # relative "." against a stale launch/project context and write to another checkout. The
        # spawner still sets cwd to the target worktree; the absolute add-dir is the hard guard.
        #
        # FIX 2026-06-17: keep HOME real for macOS keychain auth, but redirect Antigravity's mutable
        # Gemini/app-data root with the hidden `--gemini_dir` flag. Without this, new/unregistered
        # repos try to create ~/.gemini/config/projects and print mode fails with "no active
        # conversation" under Codex's restricted writable roots.
        #
        # FIX 2026-06-22: Antigravity 1.0.10 can exit 0 with no stdout and only log
        # "neither PlanModel nor RequestedModel specified" unless print mode receives an explicit
        # model. Default to Gemini Pro for large-context review work; ORCH_GEMINI_MODEL overrides.
        gemini_dir = os.environ.get(
            "ORCH_GEMINI_DIR",
            str(AGENT_RUNTIME / "gemini" / ".gemini"),
        )
        log_file = os.environ.get(
            "ORCH_GEMINI_LOG_FILE",
            str(AGENT_RUNTIME / "gemini" / "logs" / "agy.log"),
        )
        workspace = workspace_path(cwd)
        # agy has no read-only mode: `--add-dir` is always a write grant, so it never names a
        # workspace that holds `/`, the home dir or the control plane.
        refuse_broad_workspace(agent, workspace)
        # Tier-aware since 2026-08-08: cheap/mid ride 3.7 Flash (newer generation AND far fewer
        # compute units on this metered seat); only `full` pays for 3.1 Pro. Non-tier modes keep
        # the full Pro seat, because agy print mode REQUIRES an explicit model (see above).
        # The agy seat's runtime isolation (--gemini_dir + absolute --add-dir) IS this capability,
        # so it records use exactly where it is applied. Daily-coalesced: build_command runs on
        # every dispatch. Lazy import (capabilities imports feedback), never raises, and inert
        # outside an active tick. (2026-08-09)
        if record_use:
            try:
                import capabilities

                capabilities.daily_heartbeat(
                    "agy-runtime-isolation", "invocation", ref="adapters.build_command:gemini"
                )
            except Exception:
                pass
        cmd = ["agy", "--gemini_dir", gemini_dir]
        model = requested_model or _tier_model("gemini", mode) or gemini_model()
        if selected_profile and "antigravity-third-party" in selected_profile.get(
            "capacity_pool_ids", []
        ):
            # Automatic fallback uses included capacity only, never paid overages.
            cmd += ["--settings", '{"useG1Credits":false}']
        if model:
            cmd += ["--model", model]
        # Antigravity's print-mode NDJSON protocol is the native transport that keeps a large
        # prompt out of both the wrapper shell argv and agy's argv.  `-p=` enables print mode
        # without supplying a positional prompt; the dispatcher supplies the one user message
        # through stdin instead.
        print_args = (
            ["-p=", "--input-format", "stream-json", "--output-format", "stream-json"]
            if prompt_via_stdin
            else ["--print", prompt]
        )
        return (
            cmd
            + print_args
            + [
                "--dangerously-skip-permissions",
                "--add-dir",
                str(workspace),
                "--print-timeout",
                "40m",
                "--log-file",
                log_file,
            ]
        )
    raise ValueError(f"unknown agent: {agent}")


def gemini_stream_prompt(prompt: str) -> str:
    """One lossless Antigravity ``stream-json`` user message.

    The final newline terminates the NDJSON record rather than becoming part of the user's
    content. JSON escaping leaves shell metacharacters inert and ``ensure_ascii=False`` preserves
    the prompt's Unicode values in the UTF-8 stream written by the dispatcher.
    """
    return (
        json.dumps(
            {"event": "user", "message": {"role": "user", "content": prompt}},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )


def gemini_stream_response(text: str) -> str | None:
    """The final response from Antigravity's NDJSON output, if a terminal event supplied one."""
    response: str | None = None
    for line in (text or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("event") != "result":
            continue
        result = event.get("result")
        if isinstance(result, dict) and isinstance(result.get("response"), str):
            response = result["response"]
    return response


def record_ledger(agent: str, count: int = 1, cost_usd: float = 0.0, **extra) -> None:
    """Append a consumption row that capacity.py reads (count/dollar windows)."""
    HANDOFF.mkdir(parents=True, exist_ok=True)
    rec = {"ts": int(time.time()), "agent": agent, "count": count, "cost_usd": round(cost_usd, 6)}
    rec.update({k: v for k, v in extra.items() if v is not None})
    with LEDGER.open("a") as f:
        f.write(json.dumps(rec) + "\n")


# A done marker's "rc_of": whose exit status its "rc" is. ledger_reconcile reads it back to decide
# whether a marker's rc may say that the agent died by signal.
MARKER_RC_OF_AGENT = "agent"


def wrapper_python() -> str:
    """The interpreter a detached wrapper's own python steps run under: this process's own.

    The dispatch and experiment wrappers are `bash -lc` strings, so a bare `python3` in them is
    looked up on the PATH the LOGIN PROFILE builds, not on the PATH that started the dispatcher. On
    the owner's machine that lookup depends on the launcher's environment, and measured 2026-10-05
    it is what SIGKILLed the claim release and the completion step in the rc=137 dispatch runs: 27
    of the 31 were launched from Codex Desktop threads (the other 4, in July, left no launcher
    record), and none of the 35 launched elsewhere died. Codex Desktop exports conda's own variables
    (`CONDA_SHLVL=1`, `CONDA_PREFIX`) into every command it runs. With those set, the login
    profile's conda hook treats base as already active, does not put `/opt/anaconda3/bin` back at
    the front, and leaves an earlier profile line's `~/anaconda/bin` first. Its `python3` is an
    unsigned x86_64 2016 interpreter that macOS kills at exec. The same lookup from a clean
    environment (the tick, a Claude session, `launchctl submit`) finds a working python, which is
    why fate followed the launcher. The running interpreter already started this process, so it is
    known to start, and it has the modules the steps import. "python3" remains only for an
    interpreter that cannot name itself.
    """
    exe = sys.executable
    if exe and os.path.isabs(exe) and os.access(exe, os.X_OK):
        return exe
    return "python3"


def done_marker_cmd(
    run_id: str, log_file, rc_var: str, *, release_rc_var: str | None = None
) -> str:
    """Shell snippet for a completion marker, placed BEFORE the python ledger step in detached
    wrappers. The python completion (`ledger_reconcile.py complete`) takes seconds to start and has
    been observed SIGKILLed mid-write (522x in experiment logs, 2026-07-03 audit F2) — the agent's
    work survived but its exit/latency telemetry died, starving the Brain's cost plane. printf
    finishes in microseconds and survives; ledger_reconcile.reconcile() backfills a synthetic
    completion from the marker whenever the ndjson complete event is missing.
    Marker: <log dir>/done/<run_id>.json with {"run_id","rc","rc_of","ts"}; `rc_var` names the
    shell variable the wrapper set from the AGENT command's $? immediately after it, before
    anything else ran. `"rc_of":"agent"` says so in the marker itself: until 2026-10-04 the
    dispatch wrapper read $? after its claim release, so its markers hold the release's status
    under the same key and nothing else tells the two apart. `release_rc_var`, when given, names
    the variable holding that release's own status, recorded as "release_rc"."""
    done_dir = Path(str(log_file)).parent / "done"
    marker = done_dir / f"{run_id}.json"
    fields = f'"run_id":"%s","rc":%s,"rc_of":"{MARKER_RC_OF_AGENT}","ts":%s'
    values = f'{shlex.quote(run_id)} "${{{rc_var}:-999}}" "$(date +%s)"'
    if release_rc_var:
        fields += ',"release_rc":%s'
        values += f' "${{{release_rc_var}:-999}}"'
    return (
        f"mkdir -p {shlex.quote(str(done_dir))} && "
        f"printf '{{{fields}}}\\n' {values} > {shlex.quote(str(marker))}"
    )


def ensure_muse_auth_link(auth_src: Path, auth_dst: Path) -> None:
    """Pin the owned runtime alias to the intended login without copying or editing credentials."""
    auth_dst.parent.mkdir(parents=True, exist_ok=True)
    # Direct and detached launchers share this alias. Serialize check/remove/create so one
    # launcher cannot remove a link another has just validated or installed.
    import fcntl

    with auth_dst.with_name(".auth-link.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if auth_dst.is_symlink():
            if auth_dst.resolve() != auth_src.resolve():
                auth_dst.unlink()  # Remove only the stale runtime alias, never its target.
        elif auth_dst.exists():
            raise ValueError(
                "unexpected non-link Muse runtime auth record; refusing another credential source"
            )
        if not auth_src.exists():
            raise ValueError("Muse login record is missing; run `muse login`")
        if not auth_dst.is_symlink():
            try:
                auth_dst.symlink_to(auth_src)
            except FileExistsError:
                # Another invocation may have installed this same alias. Accept only that safe race.
                if not auth_dst.is_symlink() or auth_dst.resolve() != auth_src.resolve():
                    raise ValueError("Muse runtime auth alias changed during setup") from None


def ensure_muse_keychain_link(real_home: Path, runtime: Path) -> None:
    """Expose only macOS's existing credential store to Muse's private HOME.

    The OAuth login needs this directory, not the owner's HOME or Muse settings.
    A native private-HOME trial with this one alias authenticated successfully;
    private HOME alone and either auth-record path failed. Never copy credentials.
    """
    if sys.platform != "darwin":
        return
    import fcntl

    source = real_home / "Library" / "Keychains"
    destination = runtime / "Library" / "Keychains"
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.with_name(".keychain-link.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if not source.is_dir():
            raise ValueError("Muse private HOME requires the existing macOS Keychains directory")
        if destination.is_symlink():
            if destination.resolve() != source.resolve():
                destination.unlink()  # Only an owned alias; never its credential target.
        elif destination.exists():
            raise ValueError("refusing to replace non-symlink Muse runtime Keychains path")
        if not destination.is_symlink():
            destination.symlink_to(source, target_is_directory=True)


# An agent working in a worktree that wants the project importable runs `pip install -e .`, and with
# no venv active that lands in the BASE interpreter (Homebrew's python3 comes first on the lane PATH,
# local_loop.py). Each install leaves a `.pth` naming the worktree; the worktree is deleted when the
# run ends, and from then on every start of that interpreter prints "... does not exist; skipping
# sys.path append" on stderr. 2026-12-15: 12 such files in Homebrew 3.15 and 3.13 and anaconda 3.12,
# made 2026-09-15..12-06 from lane, replay-trial and workloop worktrees, one of which broke a test
# reading a child's first stderr line; the same class was cleaned on 2026-09-14 and came back. pip
# itself refuses an install outside a virtualenv when PIP_REQUIRE_VIRTUALENV is set, and a venv's own
# pip is unaffected, so `python3 -m venv .venv && .venv/bin/pip install -e .` still works: the guard
# closes only the base-interpreter path. uv already requires a venv unless told `--system`.
AGENT_PIP_VENV_GUARD = {"PIP_REQUIRE_VIRTUALENV": "1"}
# "1" lets agents pip into any python again.
AGENT_PIP_VENV_GUARD_DISABLED_ENV = "ORCH_AGENT_PIP_ANY_PYTHON"


def agent_pip_venv_guard() -> dict[str, str]:
    """The pip variables every agent process gets; empty when the kill switch is set."""
    if os.environ.get(AGENT_PIP_VENV_GUARD_DISABLED_ENV, "").strip() == "1":
        return {}
    return dict(AGENT_PIP_VENV_GUARD)


def agent_subprocess_env(agent: str, env: dict | None) -> dict | None:
    """The environment a direct `dispatch` should hand to the agent process.

    muse runs on the owner's SUBSCRIPTION LOGIN, and `META_API_KEY` always overrides that login, so
    it never reaches a muse process: a COPY of the effective environment (the process env when none
    was supplied) without the key. The caller's mapping is never mutated. Every other agent's
    environment is returned as given unless a validated storage job owns native TMPDIR. The detached wrapper in
    `dispatcher._agent_runtime_prelude` does the same for the offload and delegate paths.
    """
    from storage_lifecycle import owned_agent_tmpdir

    owned_tmp = owned_agent_tmpdir(agent, env)
    pip_guard = agent_pip_venv_guard()
    if agent != "muse":
        if owned_tmp is None and not pip_guard:
            return env
        extra = {"TMPDIR": str(owned_tmp)} if owned_tmp is not None else {}
        return {**(os.environ if env is None else env), **pip_guard, **extra}
    scrubbed = dict(os.environ if env is None else env)
    scrubbed.pop("META_API_KEY", None)
    runtime = AGENT_RUNTIME / "muse"
    for subdir in (".cache", ".config", ".local/share", "tmp"):
        (runtime / subdir).mkdir(parents=True, exist_ok=True)
    auth_src = HOME / ".config" / "muse" / "auth.json"
    auth_dst = runtime / ".config" / "muse" / "auth.json"
    ensure_muse_auth_link(auth_src, auth_dst)
    ensure_muse_keychain_link(HOME, runtime)
    (runtime / ".local/state").mkdir(parents=True, exist_ok=True)
    # Private HOME and XDG roots isolate normal personal configuration discovery.
    # Only the existing login record and macOS credential-store directory are aliased.
    scrubbed.update(
        {
            "HOME": str(runtime),
            "MUSE_AUTH_PATH": str(auth_dst),
            "ORCH_AGENT_RUNTIME": str(runtime),
            "XDG_CACHE_HOME": str(runtime / ".cache"),
            "XDG_CONFIG_HOME": str(runtime / ".config"),
            "XDG_STATE_HOME": str(runtime / ".local/state"),
            "XDG_DATA_HOME": str(runtime / ".local/share"),
            "TMPDIR": str(owned_tmp if owned_tmp is not None else runtime / "tmp"),
            **pip_guard,
        }
    )
    return scrubbed


def muse_prompt_file(prompt: str) -> Path:
    """Write one private prompt file for a Muse invocation; the caller removes it."""
    fd, path = tempfile.mkstemp(prefix="muse-prompt-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.write(prompt)
    return Path(path)


def _muse_usage_bound(event: dict, session: object, command: object) -> bool:
    """True when a ``run.usage`` status record belongs to the observed session, command and run."""
    payload = event.get("payload")
    return (
        isinstance(payload, dict)
        and event.get("stream") == {"kind": "exec.usage", "id": session}
        and event.get("record_type") == "status"
        and event.get("durability") == "ephemeral"
        and event.get("causation_id") == command
        and payload.get("kind") == "run_usage"
        and payload.get("command_id") == command
        and payload.get("run_stream") == {"kind": "run", "id": command}
    )


def muse_run_usage(jsonl: str) -> dict:
    """Return the single ``run.usage`` payload of a ``muse exec --json`` stream, else ``{}``.

    This is the provider's own meter: tokens per model and the subscription allowance (rolling
    window and weekly ``used_percent`` with reset times). It is read apart from the run verdict so
    a failed run still yields its reading. Absent, repeated or unbound records return ``{}``;
    "no reading" must never be reported as a reading of zero.
    """
    command = session = None
    found: list[dict] = []
    for line in str(jsonl or "").splitlines():
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
            continue
        kind = event.get("payload_type")
        if kind == "runtime.command.accepted" and command is None:
            stream = event.get("stream")
            command = event["payload"].get("command_id")
            session = stream.get("id") if isinstance(stream, dict) else None
        elif kind == "run.usage":
            if not command or not session or not _muse_usage_bound(event, session, command):
                return {}
            found.append(event["payload"])
    return found[0] if len(found) == 1 else {}


def muse_terminal_text(jsonl: str) -> str:
    """Read the observed ``muse exec --json`` durable run-terminal protocol.

    A completed task or progress message is not a completed run. Bind the terminal to the
    command/session whose acceptance, run linkage and start were observed. Unknown, malformed,
    truncated or conflicting streams fail closed. Native timestamps are not accounting clocks.
    """
    command = session = None
    linked = started = False
    terminals: list[str] = []
    # Observed native exec event vocabulary. A new lifecycle kind needs explicit review;
    # silently accepting it could hide a failure or a second run after completion.
    auxiliary = {
        "run.model.configured",
        "run.output.delta",
        "turn.input.user",
        "task.stream.linked",
        "task.lifecycle.accepted",
        "task.lifecycle.completed",
        "task.lifecycle.proposed",
        "task.lifecycle.scheduled",
        "task.lifecycle.side_effect_intent",
        "task.lifecycle.started",
        "task.lifecycle.status",
        "task.lifecycle.output",
        "task.lifecycle.failed",
        "task.lifecycle.rejected",
        "tool.result",
    }
    for line in str(jsonl or "").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            return ""
        if not isinstance(event, dict):
            return ""
        if any(
            type(event.get(key)) is not int or event[key] != 1
            for key in ("schema_version", "payload_schema_version")
        ):
            return ""
        payload = event.get("payload")
        stream = event.get("stream")
        if not isinstance(payload, dict) or not isinstance(stream, dict):
            return ""
        kind = event.get("payload_type", "")
        if not isinstance(kind, str) or terminals:
            return ""
        if kind not in auxiliary | {
            "runtime.command.accepted",
            "session.run.linked",
            "run.lifecycle.started",
            "run.terminal.completed",
            "run.usage",
        }:
            return ""
        if kind == "runtime.command.accepted":
            if (
                command is not None
                or payload.get("kind") != "command_accepted"
                or event.get("durability") != "durable"
            ):
                return ""
            command, session = payload.get("command_id"), stream.get("id")
            if (
                not isinstance(command, str)
                or not command
                or not isinstance(session, str)
                or not session
                or payload.get("command_kind") != "turn.submit"
            ):
                return ""
        if command is None:
            return ""
        if kind == "run.usage":
            # The CLI's own usage/allowance status for this run. It arrives on its own
            # `exec.usage` stream just before the terminal, so the session-stream rule below
            # does not apply; it must still be bound to this session, command and run. It is
            # accounting only and never contributes to the run verdict.
            if not _muse_usage_bound(event, session, command):
                return ""
            continue
        if (
            stream != {"kind": "session", "id": session}
            or event.get("causation_id") != command
            or event.get("durability") not in {"durable", "ephemeral"}
        ):
            return ""
        if kind in {"session.run.linked", "run.lifecycle.started"} or kind.startswith(
            "run.terminal."
        ):
            if (
                event.get("durability") != "durable"
                or payload.get("command_id") != command
                or payload.get("run_stream") != {"kind": "run", "id": command}
            ):
                return ""
        # Native tool-bearing runs emit these task outcomes before their one run
        # terminal. A denied/failed child tool can still produce a useful completed
        # review; never promote child output or failure into the run verdict.
        if kind in {
            "task.lifecycle.output",
            "task.lifecycle.failed",
            "task.lifecycle.rejected",
            "tool.result",
        }:
            expected_kind = "tool_result" if kind == "tool.result" else "task_lifecycle"
            if (
                event.get("durability") != "durable"
                or event.get("record_type") != "event"
                or payload.get("kind") != expected_kind
                or payload.get("command_id") != command
                or payload.get("run_stream") != {"kind": "run", "id": command}
            ):
                return ""
            if kind == "tool.result":
                if (
                    not isinstance(payload.get("call_id"), str)
                    or not payload["call_id"]
                    or not isinstance(payload.get("text"), str)
                ):
                    return ""
            else:
                task = payload.get("task_id")
                child = payload.get("event")
                if (
                    not isinstance(task, str)
                    or not task
                    or payload.get("task_stream") != {"kind": "task", "id": task}
                    or not isinstance(child, dict)
                    or child.get("kind") != kind.rsplit(".", 1)[-1]
                    or child.get("task_id") != task
                ):
                    return ""
        if kind == "session.run.linked":
            if linked or payload.get("kind") != "session_run_linked":
                return ""
            linked = True
        elif kind == "run.lifecycle.started":
            if not linked or started or payload.get("kind") != "run_started":
                return ""
            started = True
        elif kind.startswith("run.terminal."):
            if (
                not started
                or event.get("record_type") != "event"
                or kind != "run.terminal.completed"
                or payload.get("kind") != "run_terminal"
                or payload.get("terminal") != "completed"
                or payload.get("reason") is not None
            ):
                return ""
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                return ""
            terminals.append(text.strip())
    return terminals[0] if len(terminals) == 1 else ""


def dispatch(
    agent: str,
    prompt: str,
    mode: str | None = None,
    cwd: str = ".",
    env: dict | None = None,
    timeout: int = 2400,
    *,
    profile=None,
    transport: str | None = None,
    permission_mode: str | None = None,
    reasoning_effort: str | None = None,
    requested_model: str | None = None,
) -> dict:
    """Run an agent on a task; outcome is judged by git SIDE-EFFECTS, not stdout
    (per design: a commit that touches a file, not a self-claimed 'done').
    Records one consumption row; the caller reconciles real cost_usd afterward.
    The run happens in `cwd`, so cursor, claude and vibe work there unsandboxed: a `cwd`
    that is or holds `/`, the home dir or the control plane is refused for every agent.
    """
    refuse_broad_workspace(agent, cwd)
    from storage_lifecycle import StorageBlocked

    try:
        process_env = agent_subprocess_env(agent, env)
    except StorageBlocked as exc:
        return {
            "agent": agent,
            "mode": mode,
            "exit": 2,
            "changed_files": False,
            "error": str(exc),
            "storage_context_refused": True,
            "process_started": False,
            "outcome_uncertain": False,
            "next_trigger": "reconcile_owned_storage_context",
        }
    muse_prompt = muse_prompt_file(prompt) if agent == "muse" else None
    try:
        cmd = build_command(
            agent,
            prompt,
            mode,
            cwd=cwd,
            profile=profile,
            transport=transport,
            permission_mode=permission_mode,
            reasoning_effort=reasoning_effort,
            requested_model=requested_model,
            prompt_file=muse_prompt,
        )
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=process_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if agent == "muse":
            proc = subprocess.CompletedProcess(
                proc.args,
                proc.returncode,
                muse_terminal_text(proc.stdout or ""),
                proc.stderr,
            )
    finally:
        if muse_prompt is not None:
            muse_prompt.unlink(missing_ok=True)
    # The run could write its worktree git dir (#452), so this read pins the repository locations.
    status = worktree_git.run(cwd, ["status", "--porcelain"]).stdout.strip()
    selected = execution_profiles.get_profile(profile) if profile is not None else None
    # Telemetry is fail-open, but return its structured classification to callers.
    combined_output = f"{proc.stderr or ''}"
    evidence_result = None
    reset_at = None
    try:
        import rate_incidents

        stdout = proc.stdout or ""
        # The same rule as dispatcher.offload: a failed codex run's own work is not evidence.
        if proc.returncode != 0:
            evidence = rate_incidents.failed_stdout_evidence(agent, stdout)
            combined_output = f"{evidence}\n{combined_output}"
        elif rate_incidents.stdout_carries_capacity_evidence(stdout):
            combined_output = f"{stdout}\n{combined_output}"
        evidence_result = rate_incidents.get_structured_evidence(
            error_text=combined_output,
            agent=agent,
            surface="adapters.dispatch",
            target=str(Path(cwd).expanduser().resolve()),
        )
        # And the same reset: the provider's own clock, from codex's harness events alone.
        reset_lines = combined_output.splitlines() if agent == "gemini" else stdout.splitlines()
        reset_at = rate_incidents.provider_reset_at(agent, reset_lines)
    except Exception as exc:
        print(f"warn: rate-incident classification failed for {agent}: {exc}", file=sys.stderr)
    if evidence_result and evidence_result.get("is_authoritative"):
        try:
            rate_incidents.record_incident(
                agent=agent,
                surface="adapters.dispatch",
                category=evidence_result["category"],
                status="recorded",
                target=str(Path(cwd).expanduser().resolve()),
                run_id=f"sync-dispatch:{agent}:{time.time_ns()}",
                evidence=combined_output,
                reset_at=reset_at,
                extra={"subcategory": evidence_result["subcategory"], "exit_code": proc.returncode},
            )
        except Exception as exc:
            print(f"warn: rate-incident recording failed for {agent}: {exc}", file=sys.stderr)
    record_ledger(
        agent,
        count=1,
        cost_usd=0.0,
        selected_profile_id=selected.get("profile_id") if selected else None,
        requested_model=selected.get("requested_model") if selected else requested_model,
    )
    # Add rate_incident_evidence to result for caller use
    result = {
        "agent": agent,
        "mode": mode,
        "exit": proc.returncode,
        "selected_profile_id": selected.get("profile_id") if selected else None,
        "changed_files": bool(status),
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-1000:],
    }
    # Include rate-incident classification in result for router
    if evidence_result is not None:
        result["rate_incident_evidence"] = evidence_result
    return result


def _selftest_workspace_never_broad() -> None:
    """No argv grants `/`, the home dir or the control plane; a refused workspace is relocated.

    The role path from cwd `/` through dispatcher.offload, every agent, and the break demos:
    tests/test_agent_workspace_never_broad.py."""
    global MACOS_DATA_VOLUME
    keys = ("HOME", "ORCH_STATE_DIR", "ORCH_LOCAL_RUNTIME", "ORCH_MIRROR")
    saved = {key: os.environ.get(key) for key in keys}
    saved_data_volume = MACOS_DATA_VOLUME
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        home, work = root / "home", root / "work"
        (home / ".codex" / "orchestrator" / "worktrees" / "wt").mkdir(parents=True)
        work.mkdir()
        try:
            for key in keys:
                os.environ.pop(key, None)
            os.environ.update(HOME=str(home), ORCH_STATE_DIR=str(root / "state"))
            worktree = home / ".codex" / "orchestrator" / "worktrees" / "wt"
            for broad, verb in (
                ("/", "is the filesystem root"),
                (home, "is the user's home"),
                (root, "contains the user's home"),
                (home / ".codex", "is codex's config root"),
                (home / ".codex" / "orchestrator", "is the orchestrator's default state dir"),
                (home / ".codex" / "orchestrator-mirror", "is the exec mirror"),
                (root / "state", "is the orchestrator's state dir"),
            ):
                reason = broad_workspace_reason(broad)
                assert reason and verb in reason, (broad, reason)
            for fine in (work, worktree, root / "state" / "scratch-workspaces" / "run"):
                assert broad_workspace_reason(fine) is None, (fine, broad_workspace_reason(fine))
            # Every home counts: HOME is moved here, and the account's own control plane is still
            # refused (by spelling, so it holds where that directory does not exist).
            try:
                import pwd

                account = Path(pwd.getpwuid(os.getuid()).pw_dir)
            except (ImportError, KeyError, OSError):
                account = None
            if account is not None and account != home:
                reason = broad_workspace_reason(account / ".codex" / "orchestrator")
                assert reason and "default state dir" in reason, reason
            # A firmlinked data-volume path names the same home, so it is refused too.
            MACOS_DATA_VOLUME = root / "Data"
            MACOS_DATA_VOLUME.mkdir()
            reason = broad_workspace_reason(MACOS_DATA_VOLUME)
            assert reason and "contains the user's home, by its data path" in reason, reason
            MACOS_DATA_VOLUME = saved_data_volume
            if MACOS_DATA_VOLUME.is_dir():
                assert broad_workspace_reason(MACOS_DATA_VOLUME), MACOS_DATA_VOLUME
            # A malformed override cannot make the predicate raise.
            os.environ["ORCH_MIRROR"] = "~nosuchuser-orch-selftest/mirror"
            assert broad_workspace_reason(work) is None
            os.environ.pop("ORCH_MIRROR")
            # The backstop: a writable codex run and every agy run refuse; read-only may name `/`.
            for agent, mode in (("codex", None), ("codex", "full"), ("gemini", None)):
                try:
                    build_command(agent, "x", mode=mode, cwd="/")
                except WorkspaceRefused as exc:
                    assert "the filesystem root" in str(exc), exc
                else:
                    raise AssertionError(f"{agent} mode={mode} was granted / as its workspace")
            assess = build_command("codex", "x", mode="assess", cwd="/")
            assert assess[assess.index("--cd") + 1] == "/", assess
            ok = build_command("codex", "x", cwd=work)
            assert ok[ok.index("--cd") + 1] == str(work), ok
            # Relocation: a fresh, empty, per-run directory under the state dir, and the note.
            first, note = agent_workspace("/", agent="codex")
            second, _ = agent_workspace("/", agent="codex")
            assert first != second and first.parent == root / "state" / "scratch-workspaces"
            assert note and note["requested"] == "/" and note["workspace"] == str(first), note
            assert "filesystem root" in note["reason"] and not any(first.iterdir()), note
            assert broad_workspace_reason(first) is None, first
            assert agent_workspace(work, agent="codex") == (work, None)
            # Pruning removes only EMPTY scratch dirs past the horizon, and only its own names.
            scratch_root = root / "state" / "scratch-workspaces"
            stale = time.time() - SCRATCH_PRUNE_AFTER_S - 60
            old_empty, old_kept, other = (
                scratch_root / "20200101T000000Z-codex-old",
                scratch_root / "20200101T000000Z-codex-wrote",
                scratch_root / "not-a-scratch-dir",
            )
            for path in (old_empty, old_kept, other):
                path.mkdir()
            (old_kept / "result.txt").write_text("kept for the caller\n")
            for path in (old_empty, old_kept, other):
                os.utime(path, (stale, stale))
            third = scratch_workspace("codex")
            assert not old_empty.exists(), "an old empty scratch dir is pruned"
            assert old_kept.is_dir() and other.is_dir() and first.is_dir() and third.is_dir()
        finally:
            MACOS_DATA_VOLUME = saved_data_volume
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _selftest():
    old_codex_sandbox = os.environ.pop("CODEX_SANDBOX", None)
    old_codex_bypass = os.environ.pop("ORCH_CODEX_BYPASS_INNER_SANDBOX", None)
    old_claude_cap = os.environ.pop("ORCH_CLAUDE_MAX_TIER", None)
    try:
        _selftest_inner(gaps=[])
    finally:
        if old_codex_sandbox is not None:
            os.environ["CODEX_SANDBOX"] = old_codex_sandbox
        if old_codex_bypass is not None:
            os.environ["ORCH_CODEX_BYPASS_INNER_SANDBOX"] = old_codex_bypass
        if old_claude_cap is not None:
            os.environ["ORCH_CLAUDE_MAX_TIER"] = old_claude_cap


def _selftest_inner(*, gaps: list[str] | None = None):
    import inspect

    # Wiring pin; behavioral stderr reset coverage also exercises dispatch in pytest.
    assert "combined_output.splitlines()" in inspect.getsource(dispatch)
    assert _auto_resolve("gemini", "mid", "gemini-3.8-flash-high", ["gemini-4-argon-high"]) is None
    assert _auto_resolve("gemini", "full", "gemini-4-argon-high", ["gemini-3.8-flash-high"]) is None
    assert _auto_resolve("gemini", "mid", "gemini-4-hydrogen-high", ["gemini-4-argon-high"]) is None
    import env_prereq  # imported here: env_prereq reads this module

    gaps = gaps if gaps is not None else []
    c = build_command("cursor", "do x")
    # Composer is PINNED, not implied: omitting --model selects `auto`, which routes across every
    # frontier model cursor sells. Owner policy is Composer only (2026-08-08).
    assert c[0] == "cursor-agent" and c[c.index("--model") + 1] == CURSOR_COMPOSER_MODEL, c
    assert (
        "--trust" in c and c[c.index("--workspace") + 1] == "."
    ), c  # headless workspace, no prompt
    cf = build_command("cursor", "do x", mode="frontier:gpt-5.5")
    assert "--model" in cf and "gpt-5.5" in cf, cf  # explicit opt-in draws the pool
    cb = build_command("cursor", "do x", mode="frontier")
    assert (
        cb[cb.index("--model") + 1] == CURSOR_COMPOSER_MODEL
    ), cb  # bare 'frontier' => Composer, no blind spend
    for tier in MODEL_TIER_NAMES:  # tiers never escape the policy
        ct = build_command("cursor", "do x", mode=tier)
        assert ct[ct.index("--model") + 1] == CURSOR_COMPOSER_MODEL, (tier, ct)
    # A PRESENCE-ONLY PROBE MUST SAY WHY, PERMANENTLY OR NOT. `presence` means the probe proves a
    # credential EXISTS, not that the server accepts it, so every one is a known weakness. Without a
    # documented limit such a probe reads as an unfinished upgrade forever and gets re-investigated
    # every audit -- which is what happened to codex/claude between 2026-08-09 and 2026-08-22. A new
    # presence-only probe therefore cannot be added without stating its limit.
    for _agent, _spec in AUTH_PROBES.items():
        if _spec["strength"] == "presence":
            assert _spec.get("limit"), f"{_agent}: presence-only probe needs a documented limit"
            assert "permanent" in _spec["limit"] or "pending" in _spec["limit"], (
                f"{_agent}: a limit must say whether it is permanent or pending",
                _spec["limit"],
            )
        else:
            # A validating probe must NOT carry a limit: that would be a contradiction in the record.
            assert not _spec.get("limit"), (_agent, _spec)
    assert AUTH_PROBES["cursor"]["strength"] == "validates", "cursor round-trips; do not downgrade"
    assert (
        AUTH_PROBES["gemini"]["strength"] == "validates"
    ), "agy models round-trips; do not downgrade"

    v = build_command("vibe", "do x")
    assert v[0] == "vibe" and "--auto-approve" in v and "--prompt" in v, v  # subscription headless
    assert (
        "--trust" in v
    ), "vibe must --trust the cwd or it silently ignores AGENTS.md (2026-06-15 fix)"
    assert "exec" in build_command("codex", "x")
    ca = build_command("codex", "x", mode="assess")
    assert (
        ca[:5] == ["codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only"]
        and "--json" not in ca
    ), ca
    # Routine Codex tiers: Luna (cheap) / Terra (mid) / Sol (full). Astra remains
    # available through an explicit immutable execution profile for difficult work.
    for tier, expected in (
        ("cheap", "gpt-6-luna"),
        ("mid", "gpt-6.1-terra"),
        ("full", "gpt-6.2-sol"),
    ):
        cc = build_command("codex", "x", mode=tier)
        assert cc[cc.index("--model") + 1] == expected, (tier, cc)
        assert model_identity("codex", tier) == expected, tier
    # Non-tier modes still pass NO --model and keep the legacy lane tag.
    assert "--model" not in build_command(
        "codex", "x", mode="assess"
    ), "assess must not pin a model"
    assert model_identity("codex", None) == "codex:full:default"
    # An EXACT profile resolves the version-capable Codex binary and `profile_codex_binary()`
    # fails closed rather than falling back to PATH — deliberately, since a profile that cannot
    # pin its version is not an exact profile. So this SECTION needs that binary installed; the
    # normally uses the app bundle, with an installed global CLI as the
    # compatibility fallback. Everything else in this selftest runs anywhere.
    if env_prereq.runnable(gaps, env_prereq.codex_profile_binary_absent()):
        profile_commands = {}
        for profile in execution_profiles.profiles_for_agent("codex"):
            cmd = build_command("codex", "x", mode="full", profile=profile, transport="local")
            assert cmd[0] == profile_codex_binary(profile["requested_model"]), cmd
            assert cmd[cmd.index("--model") + 1] == profile["requested_model"], cmd
            assert cmd[cmd.index("--sandbox") + 1] == "workspace-write", cmd
            assert (
                cmd[cmd.index("-c") + 1]
                == f'model_reasoning_effort="{profile["reasoning_effort"]}"'
            ), cmd
            profile_commands[profile["profile_id"]] = cmd
            assess = build_command(
                "codex",
                "x",
                mode="assess",
                profile=profile,
                transport="offload",
                permission_mode="read-only",
            )
            assert assess[assess.index("--sandbox") + 1] == "read-only", assess
            assert (
                "--json" not in assess
                and assess[assess.index("--model") + 1] == profile["requested_model"]
            ), assess
        # Derived from the registry, not pinned: the codex profile set changes when a model is
        # promoted or retired (astra replaced sol as the full tier on 2026-09-04, and sol's profile
        # was KEPT so its recorded outcomes stay interpretable). A literal set here would fail on
        # every legitimate promotion while proving nothing the per-profile assertion above misses.
        assert {cmd[cmd.index("--model") + 1] for cmd in profile_commands.values()} == {
            p["requested_model"] for p in execution_profiles.profiles_for_agent("codex")
        }
        assert model_identity("codex", "full") in {
            cmd[cmd.index("--model") + 1] for cmd in profile_commands.values()
        }, "the full-tier model must have a profile the seat can actually run"
    env_prereq.report_gaps("adapters.py", gaps)
    codex_cwd = HOME / ".codex" / "orchestrator" / "worktrees" / "selftest"
    ccwd = build_command("codex", "x", cwd=codex_cwd)
    assert "--cd" in ccwd and ccwd[ccwd.index("--cd") + 1] == str(codex_cwd), ccwd
    os.environ["CODEX_SANDBOX"] = "seatbelt"
    nested = build_command("codex", "x", cwd=codex_cwd)
    assert (
        "--dangerously-bypass-approvals-and-sandbox" in nested and "--sandbox" not in nested
    ), nested
    assert "--cd" in nested and nested[nested.index("--cd") + 1] == str(codex_cwd), nested
    os.environ["ORCH_CODEX_BYPASS_INNER_SANDBOX"] = "0"
    forced_sandbox = build_command("codex", "x", cwd=codex_cwd)
    assert (
        "--sandbox" in forced_sandbox
        and "--dangerously-bypass-approvals-and-sandbox" not in forced_sandbox
    ), forced_sandbox
    os.environ.pop("ORCH_CODEX_BYPASS_INNER_SANDBOX", None)
    os.environ.pop("CODEX_SANDBOX", None)
    # A linked worktree's git dir is granted only to a committing workspace-write codex run.
    # Real git, the chmod-simulated sandbox and plan_dispatch: tests/test_codex_worktree_git_grant.py.
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        common = Path(td).resolve() / "canon" / ".git"
        gitdir = common / "worktrees" / "wt1"
        gitdir.mkdir(parents=True)
        (gitdir / "commondir").write_text("../..\n")
        for name in WORKTREE_SHARED_GIT_DIRS + ("hooks",):
            (common / name).mkdir()
        linked = Path(td).resolve() / "wt1"
        linked.mkdir()
        (linked / ".git").write_text(f"gitdir: {gitdir}\n")
        roots = codex_worktree_git_roots(linked)
        assert roots == [str(gitdir)] + [str(common / n) for n in WORKTREE_SHARED_GIT_DIRS], roots
        committing = build_command("codex", "x", cwd=linked, commits_in_worktree=True)
        granted = [committing[i + 1] for i, a in enumerate(committing) if a == "--add-dir"]
        assert granted == roots, committing
        for kept in (
            build_command("codex", "x", cwd=linked),
            build_command("codex", "x", mode="assess", cwd=linked, commits_in_worktree=True),
        ):
            assert "--add-dir" not in kept, kept
        assert codex_worktree_git_roots(common.parent) == [], "a .git DIRECTORY is never granted"
    _selftest_workspace_never_broad()
    # Claude tiers retain their named models without a routine Sonnet ceiling.
    assert MODEL_TIERS["claude"]["full"] == "claude-opus-5-6", "frontier option must stay defined"
    assert tier_ceiling("claude") is None and effective_tier("claude", "full") == "full"
    for tier, expected in (
        ("cheap", "claude-haiku-5-5"),
        ("mid", "claude-sonnet-5-6"),
        ("full", "claude-opus-5-6"),
    ):
        cl = build_command("claude", "x", mode=tier)
        assert cl[cl.index("--model") + 1] == expected, (tier, cl)
        assert model_identity("claude", tier) == expected, tier
    # An explicit cap still limits routine selection without changing the tiers.
    os.environ["ORCH_CLAUDE_MAX_TIER"] = "mid"
    try:
        capped = build_command("claude", "x", mode="full")
        assert capped[capped.index("--model") + 1] == "claude-sonnet-5-6", capped
    finally:
        os.environ.pop("ORCH_CLAUDE_MAX_TIER", None)
    assert model_identity("cursor", "frontier:gpt-5.5") == "cursor:gpt-5.5"
    assert model_identity("cursor", "frontier") == f"cursor:{CURSOR_COMPOSER_MODEL}"
    assert model_identity("cursor", None) == f"cursor:{CURSOR_COMPOSER_MODEL}"
    assert "--dangerously-skip-permissions" in build_command("claude", "x")
    gemini_cwd = HOME / ".codex" / "orchestrator" / "worktrees" / "gemini-selftest"
    # Probe OFF => offline/deterministic: the pinned default must be what reaches the CLI.
    old_probe = os.environ.get("ORCH_MODEL_PROBE")
    old_override = os.environ.pop("ORCH_GEMINI_MODEL", None)
    os.environ["ORCH_MODEL_PROBE"] = "0"
    try:
        g = build_command("gemini", "x", cwd=gemini_cwd)
        assert (
            g[0] == "agy"
            and "--print" in g
            and "--print-timeout" in g
            and "--dangerously-skip-permissions" in g
        ), g
        assert "--model" in g and g[g.index("--model") + 1] == DEFAULT_GEMINI_MODEL, g
        assert model_identity("gemini") == f"agy:{DEFAULT_GEMINI_MODEL}"
        assert agy_advertised_models() == [], "kill-switch must suppress the CLI probe entirely"
        unprobed = gemini_model_health()
        assert unprobed["resolvable"] and unprobed["source"] == "pinned_default", unprobed
        # cheap/mid ride Hydrogen (Flash until 2026-11-15); only full pays for Argon.
        for tier, expected in (
            ("cheap", "gemini-4-hydrogen-low"),
            ("mid", "gemini-4-hydrogen-high"),
            ("full", "gemini-4-neon-high"),
        ):
            gt = build_command("gemini", "x", mode=tier, cwd=gemini_cwd)
            assert gt[gt.index("--model") + 1] == expected, (tier, gt)
            assert model_identity("gemini", tier) == f"agy:{expected}", tier
        # agy print mode REQUIRES a model, so a non-tier mode must still send the full pin.
        gnone = build_command("gemini", "x", mode="offload", cwd=gemini_cwd)
        assert gnone[gnone.index("--model") + 1] == DEFAULT_GEMINI_MODEL, gnone
        # Agents with no tier pins keep passing no --model (vibe is a single-model lane).
        assert resolve_model("vibe", "cheap") is None
        assert "--model" not in build_command("vibe", "x", mode="cheap")
    finally:
        if old_probe is None:
            os.environ.pop("ORCH_MODEL_PROBE", None)
        else:
            os.environ["ORCH_MODEL_PROBE"] = old_probe
        if old_override is not None:
            os.environ["ORCH_GEMINI_MODEL"] = old_override
    # `agy models` emits '<id>\t<label>' rows behind a prose banner; only bare ids survive.
    parsed = parse_agy_models(
        "Fetching available models...\n"
        "gemini-3.1-pro-high\tGemini 3.1 Pro (High)\n"
        "gemini-3.6-flash-low\tGemini 3.6 Flash (Low)\n"
    )
    assert parsed == ["gemini-3.1-pro-high", "gemini-3.6-flash-low"], parsed
    # LABEL -> ID, AGAINST THE CLI'S RAW CATALOG. The resolver used to build its lookup from
    # `advertised_models()`, which returns only ids, so the map was `id -> id` and a human LABEL
    # could never key it: the catalog branch was dead and every call fell through to the slug.
    # Fixtures are verbatim `cursor-agent --list-models` / `agy models` lines, because the whole
    # point is that the real catalog's labels do NOT slug into their ids.
    cursor_catalog = (
        "Fetching available models...\n"
        "auto - Auto (default)\n"
        "composer-2.5 - Composer 2.5 (current)\n"
        "gpt-5.3-codex-high - Codex 5.3 High\n"
        "claude-opus-5-thinking-high - Claude Opus 5 1M Thinking\n"
        "claude-fable-5-thinking-high - Claude Fable 5 1M Thinking (NO ZDR)\n"
    )
    import shutil as _probe_shutil
    import tempfile as _probe_tmp

    old_memo_pairs = dict(_ADVERTISED_MEMO)
    old_probe_flag = os.environ.pop("ORCH_MODEL_PROBE", None)
    try:
        # ISOLATION, NOT A SKIP: a memo entry means `_advertised_catalog` answers from memory, so
        # nothing here shells out to `cursor-agent` (the probe-leak this file has already been
        # bitten by twice). The memo needs the probe flag ON: the kill-switch short-circuits first.
        _ADVERTISED_MEMO["cursor"] = {
            "ts": time.time(),
            "models": parse_model_catalog(cursor_catalog),
            "pairs": parse_model_catalog_pairs(cursor_catalog),
        }
        # Every one of these was WRONG before the fix, verified against the live catalog on
        # 2026-08-23: two resolved to None and two to vendor-shaped ids that do not exist.
        for label, expected in (
            ("Composer 2.5", "composer-2.5"),
            ("Codex 5.3 High", "gpt-5.3-codex-high"),
            ("Claude Opus 5 1M Thinking", "claude-opus-5-thinking-high"),
            ("Claude Fable 5 1M Thinking (NO ZDR)", "claude-fable-5-thinking-high"),
            ("composer-2.5", "composer-2.5"),  # the CLI may report the id; the catalog confirms it
        ):
            assert model_id_for_label("cursor", label) == expected, (label, expected)
        # A ROUTING TAG IS NOT AN IDENTITY. cursor advertises `auto` beside its real ids.
        assert model_id_for_label("cursor", "Auto (default)") is None
        assert model_id_for_label("cursor", "auto") is None
        # THE ACCEPTANCE CASE. A vendor-renamed LABEL against an unchanged id: the slug
        # (`composer-pro-2.5`) is not advertised, so only the catalog can answer.
        _ADVERTISED_MEMO["cursor"] = {
            "ts": time.time(),
            "models": ["composer-2.5"],
            "pairs": parse_model_catalog_pairs("composer-2.5 - Composer Pro 2.5 (current)"),
        }
        assert model_id_for_label("cursor", "Composer Pro 2.5") == "composer-2.5"
        # DELIBERATE BREAK: the old id->id construction, which is what made the branch dead.
        _broken = {"models": ["composer-2.5"], "pairs": {"composer-2.5": "composer-2.5"}}
        _real_catalog = advertised_catalog
        try:
            globals()["advertised_catalog"] = lambda *_a, **_k: dict(_broken)
            assert (
                model_id_for_label("cursor", "Composer Pro 2.5") is None
            ), "the break must restore the pre-fix behaviour: a label cannot key an id->id map"
        finally:
            globals()["advertised_catalog"] = _real_catalog  # REVERTED
        assert model_id_for_label("cursor", "Composer Pro 2.5") == "composer-2.5"
        # A READABLE CATALOG THAT LISTS NEITHER REFUSES, rather than persisting a guess it
        # contradicts -- `VENDOR_MODEL_RE` cannot catch a fictional-but-vendor-shaped id.
        assert model_id_for_label("cursor", "Composer Ultra 9.9") is None
        assert (
            VENDOR_MODEL_RE.fullmatch("claude-opus-5-1m-thinking") is not None
        ), "the shape guard genuinely cannot do the catalog's job"
    finally:
        _ADVERTISED_MEMO.clear()
        _ADVERTISED_MEMO.update(old_memo_pairs)
        if old_probe_flag is not None:
            os.environ["ORCH_MODEL_PROBE"] = old_probe_flag
    # THE PROBE MUST KEEP THE LABELS. The cases above seed the memo, so they exercise the
    # RESOLVER but not the wiring the finding was actually about -- and with only those, rebuilding
    # `pairs` from `models` (the pre-fix construction) leaves the selftest green. Drive the real
    # `subprocess.run` seam with a verbatim catalog and assert on the pairs it stored.
    _probed_cache = Path(_probe_tmp.mkdtemp(prefix="adapters-catalog-probe-"))
    _old_runtime, _old_run = AGENT_RUNTIME, subprocess.run
    try:
        globals()["AGENT_RUNTIME"] = _probed_cache

        class _CatalogCompleted:
            returncode = 0
            stdout = cursor_catalog
            stderr = ""

        globals()["subprocess"].run = lambda *_a, **_k: _CatalogCompleted()
        _ADVERTISED_MEMO.pop("cursor", None)
        probed = advertised_catalog("cursor", refresh=True)
        assert probed["models"][:2] == ["auto", "composer-2.5"], probed["models"]
        assert probed["pairs"]["composer 2.5"] == "composer-2.5", probed["pairs"]
        assert probed["pairs"]["codex 5.3 high"] == "gpt-5.3-codex-high", probed["pairs"]
        # THE REGRESSION GUARD: an id->id map has ids for keys and no label keys at all.
        assert "composer-2.5" not in probed["pairs"], (
            "pairs must be keyed by LABEL; an id key means the id->id construction is back",
            probed["pairs"],
        )
        assert model_id_for_label("cursor", "Codex 5.3 High") == "gpt-5.3-codex-high"
        # And the pairs reach DISK, so the next process resolves labels without re-probing.
        _on_disk = json.loads(_catalog_cache_path("cursor").read_text())
        assert _on_disk["models"] == probed["models"], _on_disk
        assert _on_disk["pairs"]["claude opus 5 1m thinking"] == "claude-opus-5-thinking-high"
        # `models` is byte-compatible with the pre-migration blob every other reader still uses.
        assert set(_on_disk) == {"ts", "models", "pairs"}, _on_disk
    finally:
        globals()["AGENT_RUNTIME"] = _old_runtime
        globals()["subprocess"].run = _old_run
        _ADVERTISED_MEMO.pop("cursor", None)
        _ADVERTISED_MEMO.update(old_memo_pairs)
        _probe_shutil.rmtree(_probed_cache, ignore_errors=True)
    # AN UNKNOWN CATALOG KEEPS THE SLUG, so an unreadable CLI costs no provenance we can still
    # name. Removing the probe entry is how "UNKNOWN" is expressed without a subprocess.
    old_probes = dict(MODEL_CATALOG_PROBES)
    try:
        MODEL_CATALOG_PROBES.pop("cursor", None)
        assert model_id_for_label("cursor", "Composer 2.5") == "composer-2.5"
        assert model_id_for_label("cursor", "Gemini 3.7 Flash (High)") == "gemini-3.7-flash-high"
        assert model_id_for_label("cursor", "some log prose") is None
    finally:
        MODEL_CATALOG_PROBES.clear()
        MODEL_CATALOG_PROBES.update(old_probes)
    # THE CACHE MIGRATION IS EXPLICIT. A blob written before `pairs` existed still answers id
    # questions from cache, and is a MISS for label questions rather than answering blind.
    _cache_dir = Path(_probe_tmp.mkdtemp(prefix="adapters-catalog-cache-"))
    try:
        legacy = _cache_dir / "legacy.json"
        legacy.write_text(json.dumps({"ts": int(time.time()), "models": ["composer-2.5"]}))
        _ADVERTISED_MEMO.pop("cursor", None)
        assert _cached_catalog("cursor", time.time(), legacy, need_pairs=False) == {
            "models": ["composer-2.5"],
            "pairs": {},
        }
        _ADVERTISED_MEMO.pop("cursor", None)
        assert _cached_catalog("cursor", time.time(), legacy, need_pairs=True) is None
        # And the memo hydrated from that legacy blob must not then LOOK like a pairs answer.
        assert "pairs" not in (_ADVERTISED_MEMO.get("cursor") or {}), _ADVERTISED_MEMO.get("cursor")
        assert _cached_catalog("cursor", time.time(), legacy, need_pairs=True) is None
        migrated = _cache_dir / "migrated.json"
        migrated.write_text(
            json.dumps(
                {
                    "ts": int(time.time()),
                    "models": ["composer-2.5"],
                    "pairs": {"composer 2.5": "composer-2.5"},
                }
            )
        )
        _ADVERTISED_MEMO.pop("cursor", None)
        assert _cached_catalog("cursor", time.time(), migrated, need_pairs=True) == {
            "models": ["composer-2.5"],
            "pairs": {"composer 2.5": "composer-2.5"},
        }
    finally:
        _ADVERTISED_MEMO.pop("cursor", None)
        _ADVERTISED_MEMO.update(old_memo_pairs)
        _probe_shutil.rmtree(_cache_dir, ignore_errors=True)
    # Rename survival: pinned model gone => auto-pick the newest Pro/high seat, never die.
    old_memo = dict(_ADVERTISED_MEMO)
    old_full = MODEL_TIERS["gemini"]["full"]
    try:
        MODEL_TIERS["gemini"]["full"] = "gemini-3.1-pro-high"
        _ADVERTISED_MEMO["gemini"] = {
            "ts": time.time(),
            "models": [
                "gemini-4.0-flash-high",
                "gemini-3.9-pro-low",
                "gemini-3.9-pro-high",
                "claude-sonnet-4-6",
            ],
        }
        renamed = gemini_model_health()
        assert renamed["model"] == "gemini-3.9-pro-high", renamed  # pro > flash, high > low
        assert renamed["resolvable"] and renamed["source"] == "auto_from_catalog", renamed
        # Auto-resolution stays inside the tier's own family: a renamed Flash tier must not
        # silently promote itself to the pricier Pro seat.
        old_cheap = MODEL_TIERS["gemini"]["cheap"]
        try:
            MODEL_TIERS["gemini"]["cheap"] = "gemini-3.8-flash-low"
            flash = model_health("gemini", "cheap")
            assert flash["model"] == "gemini-4.0-flash-high", flash
        finally:
            MODEL_TIERS["gemini"]["cheap"] = old_cheap
        # Integer Argon generations sort numerically, while retaining the effort rung.
        _ADVERTISED_MEMO["gemini"]["models"] = [
            f"gemini-{generation}-argon-{effort}"
            for generation in (4, 5, 10)
            for effort in ("low", "medium", "high")
        ]
        old_argon_cheap = MODEL_TIERS["gemini"]["cheap"]
        try:
            MODEL_TIERS["gemini"]["cheap"] = "gemini-3-argon-low"
            assert model_health("gemini", "cheap")["model"] == "gemini-10-argon-low"
        finally:
            MODEL_TIERS["gemini"]["cheap"] = old_argon_cheap
        # A pinned model that IS advertised is used verbatim, with no auto-pick.
        MODEL_TIERS["gemini"]["full"] = old_full
        _ADVERTISED_MEMO["gemini"]["models"] = [DEFAULT_GEMINI_MODEL, "gemini-3.8-flash-low"]
        assert gemini_model_health()["source"] == "pinned_default", gemini_model_health()
        assert gemini_model() == DEFAULT_GEMINI_MODEL
        # An operator override is honoured verbatim but reported UNRESOLVABLE when agy lacks it,
        # so capacity.py sheds the seat instead of letting every dispatch exit 1 (2026-08-08).
        os.environ["ORCH_GEMINI_MODEL"] = "gemini-2.5-pro"
        try:
            bad = gemini_model_health()
            assert bad["model"] == "gemini-2.5-pro" and not bad["resolvable"], bad
            assert "not advertised" in bad["reason"], bad
        finally:
            os.environ.pop("ORCH_GEMINI_MODEL", None)
            if old_override is not None:
                os.environ["ORCH_GEMINI_MODEL"] = old_override
    finally:
        _ADVERTISED_MEMO.clear()
        _ADVERTISED_MEMO.update(old_memo)
        MODEL_TIERS["gemini"]["full"] = old_full
    assert (
        "--gemini_dir" in g and "agent-runtime/gemini/.gemini" in g[g.index("--gemini_dir") + 1]
    ), g
    assert g[g.index("--add-dir") + 1] == str(
        gemini_cwd
    ), g  # writes land in exact worktree, not stale/project cwd
    assert (
        "--log-file" in g and "agent-runtime/gemini/logs/agy.log" in g[g.index("--log-file") + 1]
    ), g
    old_handoff, old_ledger = HANDOFF, LEDGER
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="adapters-ledger-selftest-"))
    try:
        globals()["HANDOFF"] = tmp
        globals()["LEDGER"] = tmp / "capacity-ledger.ndjson"
        record_ledger("codex", run_id="run-1", target="o/r#1", event="start")
        row = json.loads(LEDGER.read_text().strip())
        assert row["run_id"] == "run-1" and row["event"] == "start" and row["count"] == 1, row
    finally:
        globals()["HANDOFF"] = old_handoff
        globals()["LEDGER"] = old_ledger
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)
    try:
        build_command("bogus", "x")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    # muse (#612): explicit-only subscription-login seat. Break demos: drop a flag from the argv,
    # the scrub, or the boundary refusal and the matching assert below fails.
    _m = build_command("muse", "do x")
    assert _m[:2] == ["muse", "exec"] and "do x" in _m, _m
    for _flag in ("--no-foreign-personal-context", "--no-session-log", "--disable-approval"):
        assert _flag in _m, (_flag, _m)
    for _bad in ("--yolo", "--disable-sandbox", "--api-key-stdin"):
        assert _bad not in _m, (_bad, _m)
    _mm = build_command("muse", "x", requested_model="muse-wonder-1.0")
    assert _mm[_mm.index("--model") + 1] == "muse-wonder-1.0", _mm
    assert "nested" in (write_boundary_unenforceable("muse") or ""), "muse refuses a write boundary"
    with tempfile.TemporaryDirectory(prefix="write-boundary-git-selftest-") as _wb_dir:
        _wb_root = Path(_wb_dir).resolve()
        _wb_clone = _wb_root / "clone"
        _wb_git = _wb_clone / ".git"
        _wb_nested = _wb_clone / "nested"
        _wb_sub_git = _wb_clone / "sub" / ".git"
        _wb_git.mkdir(parents=True)
        (_wb_git / "config").write_text("[core]\n")
        _wb_nested.mkdir()
        _wb_sub_git.mkdir(parents=True)
        _saved_sb = SANDBOX_EXEC
        _saved_cs = os.environ.pop("CODEX_SANDBOX", None)
        _saved_bypass = os.environ.pop("ORCH_CODEX_BYPASS_INNER_SANDBOX", None)
        try:
            _fake_sb = _wb_root / "sandbox-exec"
            _fake_sb.write_text("")
            globals()["SANDBOX_EXEC"] = str(_fake_sb)
            for _wb_agent in ("codex", "gemini"):
                _p, _a = write_boundary_roots([_wb_git], [], _wb_clone, agent=_wb_agent)
                assert str(_wb_git) in _p and _a == [str(_wb_clone)], (_wb_agent, _p, _a)
                _wrapped = apply_write_boundary(_wb_agent, ["true"], _p, _a)
                if _wb_agent != "codex":
                    assert "\\.git(/|$)" in _wrapped[2], _wrapped
            for _bad_path, _bad_agent in (
                (_wb_nested, "gemini"),
                (_wb_sub_git, "gemini"),
                (_wb_git / "config", "gemini"),
                (_wb_git, "muse"),
            ):
                try:
                    write_boundary_roots([_bad_path], [], _wb_clone, agent=_bad_agent)
                    raise AssertionError(
                        f"expected WorkspaceRefused for {_bad_agent} protecting {_bad_path}"
                    )
                except WorkspaceRefused:
                    pass
        finally:
            globals()["SANDBOX_EXEC"] = _saved_sb
            if _saved_cs is not None:
                os.environ["CODEX_SANDBOX"] = _saved_cs
            if _saved_bypass is not None:
                os.environ["ORCH_CODEX_BYPASS_INNER_SANDBOX"] = _saved_bypass
    _saved_muse_home, _saved_muse_runtime = HOME, AGENT_RUNTIME
    try:
        with tempfile.TemporaryDirectory(prefix="muse-env-selftest-") as _fixture:
            globals()["HOME"] = Path(_fixture) / "home"
            globals()["AGENT_RUNTIME"] = Path(_fixture) / "runtime"
            _login = HOME / ".config/muse/auth.json"
            _login.parent.mkdir(parents=True)
            _login.write_text("{}")
            (HOME / "Library/Keychains").mkdir(parents=True)
            _env = agent_subprocess_env("muse", {"META_API_KEY": "k", "PATH": "/p"})
            assert _env is not None and "META_API_KEY" not in _env and _env["PATH"] == "/p", _env
    finally:
        globals()["HOME"], globals()["AGENT_RUNTIME"] = _saved_muse_home, _saved_muse_runtime
    _vibe_env = agent_subprocess_env("vibe", None)
    assert (
        _vibe_env is None
        or _vibe_env.get("TMPDIR") == os.environ.get("TMPDIR")
        or (
            os.environ.get("ORCH_STORAGE_RUN_ROOT")
            and Path(_vibe_env["TMPDIR"]).is_relative_to(Path(os.environ["ORCH_STORAGE_RUN_ROOT"]))
        )
    ), "owned storage changes only native TMPDIR"
    if agent_pip_venv_guard():
        assert (
            _vibe_env is not None and _vibe_env["PIP_REQUIRE_VIRTUALENV"] == "1"
        ), "every agent's pip refuses the base interpreter unless the kill switch is set"
    import json as _mj
    import tempfile as _mt

    import agent_auth_check as _aac

    with _mt.TemporaryDirectory(prefix="muse-login-") as _md:
        _mp = Path(_md) / "auth.json"
        _saved = _aac.CREDENTIAL_FILES.get("muse")
        try:
            _aac.CREDENTIAL_FILES["muse"] = (_mp, "subs_active")
            assert auth_health("muse")["authenticated"] is False, "an absent login sheds the seat"
            _rec = {"providers": {"meta": {"mechanism": "oauth", "subs_active": True}}}
            _mp.write_text(_mj.dumps(_rec))
            assert auth_health("muse")["authenticated"] is True, "an active login is usable"
            _rec["providers"]["meta"]["subs_active"] = False
            _mp.write_text(_mj.dumps(_rec))
            assert auth_health("muse")["authenticated"] is False, "an inactive subscription sheds"
        finally:
            if _saved is not None:
                _aac.CREDENTIAL_FILES["muse"] = _saved
            else:
                _aac.CREDENTIAL_FILES.pop("muse", None)
    print(
        "adapters.py selftest: OK (cursor composer/explicit-frontier/safe-bare-frontier, "
        "vibe subscription, codex/claude cheap-model map, gemini lane-ready, "
        "codex linked-worktree git grant, no broad agent workspace, muse seat)"
    )


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    else:
        print("usage: adapters.py --selftest   (dispatch() is invoked by router.py)")
