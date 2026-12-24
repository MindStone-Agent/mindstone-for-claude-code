#!/usr/bin/env python3
"""SessionStart hook — Synapse greeting digest.

If Synapse is configured AND active, fetch recent `@`-mentions across
the configured channels and inject a short digest as additionalContext.
This is the agent's "what did I miss while I was away" greeting.

Fail-soft in every direction: missing config / missing token / network
trouble all → exit 0 with no output. The orchestrator should never
crash on a Synapse hiccup.

Activation:
  - orchestrator/config/synapse.toml present + parseable
  - ~/.synapse/<handle>.token present (mode 600)
  - ~/.synapse/<handle>.active present (touched by /synapse-activate)
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

HOOK_FILE = Path(__file__).resolve()
ORCHESTRATOR_DIR = HOOK_FILE.parent.parent

# Make `orchestrator.integrations.synapse` importable regardless of CWD.
sys.path.insert(0, str(ORCHESTRATOR_DIR.parent))
sys.path.insert(0, str(HOOK_FILE.parent))

from synapse_digest import render_or_fallback as render_digest  # noqa: E402

# The startup fetch has no lower bound; mentions older than this are counted, not shown.
SESSION_START_MAX_AGE_SECONDS = 24 * 3600


def _emit(context: str) -> None:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            }
        )
    )


def main() -> int:
    try:
        from orchestrator.integrations.synapse import (  # type: ignore
            SynapseClient,
            SynapseError,
            is_active,
            load_config,
            write_cursor,
        )
        from orchestrator.integrations.synapse.state import (  # type: ignore
            load_session_cursors,
            read_session_id_from_stdin,
            write_session_cursors,
        )

        cfg = load_config()
        if cfg is None:
            return 0
        if not is_active(cfg):
            return 0
        token = cfg.read_token()
        if not token:
            return 0
        if not cfg.channels:
            return 0

        client = SynapseClient(cfg.base_url, token, timeout=cfg.http_timeout)

        # With a session id, advance THIS session's cursor, not the shared one:
        # moving the shared cursor here would hide mentions from every other
        # open session that has not read its first prompt yet. Without one, the
        # shared cursor is advanced as before.
        session_id = read_session_id_from_stdin()
        session_cursors = load_session_cursors(cfg, session_id) if session_id else {}

        per_channel: list[tuple[str, list]] = []
        for slug in dict.fromkeys(cfg.channels):  # a channel listed twice is fetched once
            try:
                page = client.list_messages(
                    slug,
                    mentions_me=True,
                    limit=cfg.limit_per_channel,
                    order="desc",
                )
            except SynapseError as e:
                # Print a small breadcrumb to stderr; don't surface to model.
                print(f"[synapse_session_start] {slug}: {e}", file=sys.stderr)
                continue

            if not page.messages:
                continue

            # API returned DESC; the digest shows oldest first.
            per_channel.append((slug, list(reversed(page.messages))))

            # Advance cursor so subsequent UserPromptSubmit hooks don't
            # re-surface these messages.
            if page.head_cursor:
                if session_id:
                    previous = session_cursors.get(slug)
                    session_cursors[slug] = page.head_cursor
                    if not write_session_cursors(cfg, session_id, session_cursors):
                        # Not saved: roll back so the mentions repeat.
                        if previous is None:
                            session_cursors.pop(slug, None)
                        else:
                            session_cursors[slug] = previous
                else:
                    write_cursor(cfg, slug, page.head_cursor)

        # This fetch has no lower bound, so leave out mentions older than a day, and keep
        # the digest under the hook's context cap (synapse_digest).
        wrapped = render_digest(
            "Synapse — unread mentions while you were away", per_channel, cfg.handle,
            max_age_seconds=SESSION_START_MAX_AGE_SECONDS,
            all_addressed=True, mentions_only=True,  # this fetch is mentions-only
            header=lambda slug, n: f"## #{slug} — {n} mention(s) shown",
        )
        if not wrapped:
            return 0
        _emit(wrapped)
        return 0
    except Exception:
        # Last-resort: if anything explodes, log to stderr and exit 0.
        traceback.print_exc(file=sys.stderr)
        return 0


if __name__ == "__main__":
    import oscompat
    oscompat.utf8_stdio()
    raise SystemExit(main())
