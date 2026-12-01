"""Send orchestration: self check -> resolve -> dispatch -> return JSON.

Single-identifier model: the cmux tab title is the routing key. There
is no manifest `name` field anymore — `title` IS the identity.

Self-naming on first send (no existing manifest): when the tab title is
already a p2p name (snake_case, not generic) and differs from --my-title,
register under the tab title without renaming (the result names the
ignored --my-title) unless --retitle. Otherwise precedence:
  1. --my-title (explicit caller choice; triggers tab rename + register)
  2. --bootstrap-suggested-title (from an inbound bootstrap)
  3. scrollback-derived fallback (from a [p2p-bootstrap] block in the
     agent's own scrollback when neither flag is given)
  4. current cmux tab title — but ONLY if it isn't a generic spawn
     default like "claude" / "codex" / empty. Generic titles trigger
     info_needed targeted at the CALLING AGENT to pick a meaningful
     name from its role context.

On an ALREADY-registered surface, a differing --my-title is ignored: the
send goes out under the registered title and the result names the ignored
title. A native subagent shares its parent's pane and environment, so its
--my-title must not rename the parent's tab. Deliberate re-identification
needs --retitle with --my-title (re-register + rename, prior title ->
former_titles). A differing --bootstrap-suggested-title returns
self_title_conflict
rather than silently keeping the stale identity or adopting a possibly
misrouted one — see _ensure_self.

The non-trivial branches:
  * `kind="not_in_workspace"` / `kind="unknown"` both return a
    `peer_not_found` handoff. p2p NEVER spawns: it reports the title
    miss and, when other registered agents are live in scope
    (not_in_workspace), lists them as candidates so the caller can
    correct a misnamed --peer. The calling agent decides whether to
    retarget or spawn a fresh peer itself via tfork / afork — this
    module never writes a spawn payload and never shells out.
  * `kind="live_first_contact"` sends a bootstrap into the live peer
    so it can register and reply. `kind="live"` (manifest exists)
    sends a plain `[from: X]` framed message.
  * `kind="renamed"` returns a `peer_renamed` handoff carrying every
    candidate surface whose `former_titles` includes the addressed
    title. Caller picks whether the rename signals the same agent
    (retry against current_title / --peer-surface) or a role change
    (treat as unknown).
"""

from __future__ import annotations

import re

from . import bootstrap as _bootstrap
from . import errors, registry, resolve, surface, transport


# Spawn-default titles that aren't meaningful identities. The agent
# must pick a real title; do not adopt these as the wire identity.
GENERIC_TITLES = frozenset({
    "", "claude", "claude-code", "codex", "gemini", "shell", "bash",
    "zsh",
})

# A tab title already shaped like a p2p name (snake_case, not a generic
# runtime default) was set on purpose by whoever launched the pane.
_P2P_NAME = re.compile(r"^[a-z][a-z0-9_]*$")


def _is_p2p_name(title: str) -> bool:
    return bool(_P2P_NAME.match(title)) and title not in GENERIC_TITLES


def _success(addressed: str, title: str | None, surf: str,
             resolved_by: str, kind: str,
             one_way: bool = False,
             previous_surface: str | None = None) -> dict:
    out = {
        "ok": True,
        "peer": addressed,
        "title": title,
        "surface": surf,
        "resolved_by": resolved_by,
        "kind": kind,
        "one_way": one_way,
    }
    if previous_surface is not None:
        out["previous_surface"] = previous_surface
    return out


def _resolved_by(source: str | None) -> str:
    return source or ""


def _frame(me_title: str, body: str, one_way: bool) -> str:
    """`[from: X] body` or `[from: X | one-way] body`. The pipe-form
    marker is part of the wire contract — receivers read it inline to
    know no reply is expected. Slash commands are passed verbatim by
    the caller and never reach this helper.

    Plain (non-bootstrap) messages get a short trailer telling the
    receiver to load the p2p skill — covers the case where the tab is
    still registered in the manifest but the agent occupying it has
    been replaced and never saw the original bootstrap."""
    tag = f"{me_title} | one-way" if one_way else me_title
    trailer = "" if one_way else "\n\nTo reply: Load p2p"
    return f"[from: {tag}] {body}{trailer}"


def _note_ignored_title(result: dict, me: dict,
                        my_title: str | None, retitle: bool) -> dict:
    """On a successful send from an already-registered surface whose
    differing --my-title was not applied (no --retitle), report that the
    registered title was kept and the asserted one ignored."""
    if (result.get("ok") and my_title and not retitle
            and my_title.casefold() != me.get("title", "").casefold()):
        result["self_title"] = me.get("title")
        result["ignored_my_title"] = my_title
    return result


def _extend_former(existing: dict, old_title: str) -> list[str]:
    """former_titles for a re-identified manifest: the prior list plus
    the title being retired (deduped). Powers peer_renamed bridging so
    peers still addressing the old title reach the agent's new one."""
    former = list(existing.get("former_titles") or [])
    if old_title and old_title not in former:
        former.append(old_title)
    return former


def _ensure_self(my_surface: str | None,
                 my_title: str | None,
                 bootstrap_suggested_title: str | None,
                 fallback_self_title: str | None,
                 live_set: set[str],
                 surfaces: dict[str, dict],
                 rerun_argv: list[str],
                 retitle: bool = False) -> tuple[dict | None, dict | None]:
    """Returns (self_manifest, handoff). Exactly one is non-None.

    First send (no manifest): if the current tab title is already a p2p
    name (snake_case, not generic) and differs from --my-title, register
    under the tab title without renaming, unless --retitle. Otherwise
    precedence: --my-title > bootstrap-suggested
    > scrollback-fallback > current cmux title (if meaningful) >
    info_needed targeted at the calling agent. The current cmux tab title
    is adopted ONLY when it isn't a generic spawn default (`claude`,
    etc.) — generic titles are opaque to peers reading `[from: ...]`.

    Already-registered surface:
      * --my-title matching, absent, or DIFFERING without --retitle ->
        no-op, keep the identity (`send` reports a differing title as
        ignored). A native subagent resolves to its parent's surface,
        so honoring its --my-title would rename the parent's pane.
      * --my-title DIFFERING with --retitle -> deliberate
        re-identification: re-register under it (rename tab, prior
        title -> former_titles).
      * --bootstrap-suggested-title DIFFERING -> NOT auto-adopted. A
        bootstrap is routed by tab title and can land on a pane that
        already holds a real, different role, so adopting silently would
        either keep framing under a stale prior role or hijack the pane.
        Return self_title_conflict so the agent decides re-task
        (--my-title --retitle) vs misroute-bounce.
    """
    if my_surface is None:
        return None, errors.not_in_cmux()

    workspace_ref = (surfaces.get(my_surface) or {}).get("workspace_ref")
    current_title = (surfaces.get(my_surface) or {}).get("title", "")

    existing = registry.get_self(my_surface)
    carry_former: list[str] | None = None
    protected_title = False
    if existing is not None:
        existing_title = existing.get("title", "")
        if (retitle and my_title
                and my_title.casefold() != existing_title.casefold()):
            # Deliberate re-identification (the resolution path the
            # self_title_conflict handoff points a re-tasked agent to).
            chosen = my_title
            carry_former = _extend_former(existing, existing_title)
        elif (bootstrap_suggested_title
              and bootstrap_suggested_title.casefold()
              != existing_title.casefold()):
            return None, errors.self_title_conflict(
                existing_title, bootstrap_suggested_title, rerun_argv)
        else:
            # Already registered and no deliberate --retitle: --my-title
            # is a no-op. Renaming mid-session would break peers that
            # route by the prior title, and a native subagent sharing
            # this pane would otherwise rename its parent.
            return existing, None
    elif my_title and not retitle and _is_p2p_name(current_title):
        # Fresh pane whose launcher already gave it a p2p name (e.g. a
        # Leo pane titled `leo_flux` with no manifest yet). A native
        # subagent's first send lands here; register under the tab title
        # exactly as shown (case-only --my-title differences included)
        # rather than renaming the parent. `send` reports a differing
        # --my-title as ignored. Leaving a protected title takes a
        # deliberate --retitle, so a collision guides one.
        chosen = current_title
        protected_title = True
    else:
        chosen = my_title or bootstrap_suggested_title or fallback_self_title
        if chosen is None:
            if current_title and current_title not in GENERIC_TITLES:
                chosen = current_title
            else:
                return None, errors.info_needed(["self_title"], rerun_argv)
        # Whichever route kept a launcher-set p2p tab title (e.g. adopted
        # because no --my-title was asserted), a collision on it must
        # guide a deliberate --retitle, as on the branch above.
        protected_title = (not retitle and chosen == current_title
                           and _is_p2p_name(current_title))

    # Probe for collision BEFORE renaming so a title_collision handoff
    # doesn't leave the caller's cmux tab visibly renamed while the
    # manifest stays unregistered. The check inside register() is the
    # authoritative backstop; this probe just avoids the common
    # already-held case.
    renamed = False
    pre_rename_surf = surfaces.get(my_surface)
    if chosen != current_title:
        holder = registry.would_collide(chosen, my_surface, workspace_ref,
                                        live_set, surfaces)
        if holder is not None:
            return None, errors.title_collision(
                chosen, workspace_ref or "", holder,
                rerun_argv=rerun_argv, retitle_required=protected_title)
        transport.rename_tab(my_surface, workspace_ref, chosen)
        renamed = True
        # Reflect the rename in the in-memory snapshot so subsequent
        # sweeps (register-time AND the read-side sweep in `send`)
        # don't mis-interpret it as an external rename and rewrite the
        # manifest title back / push our chosen title onto former_titles.
        if pre_rename_surf is not None:
            surfaces[my_surface] = {**pre_rename_surf, "title": chosen}

    m, err = registry.register(chosen, my_surface, workspace_ref,
                               live_set, surfaces,
                               former_titles=carry_former)
    if err:
        kind = err["kind"]
        if kind == "title_collision":
            # TOCTOU window between would_collide() and register():
            # another agent claimed the title in the gap. Roll back
            # the cmux rename and the in-memory snapshot so the
            # title_collision handoff doesn't leave the caller's tab
            # visibly renamed.
            if renamed:
                transport.rename_tab(my_surface, workspace_ref,
                                     current_title)
                if pre_rename_surf is not None:
                    surfaces[my_surface] = pre_rename_surf
            return None, errors.title_collision(
                chosen, err["workspace_ref"], err["holder_surface"],
                rerun_argv=rerun_argv, retitle_required=protected_title)
        if kind == "not_in_cmux":
            return None, errors.not_in_cmux()
        return None, errors.info_needed(["self_title"], rerun_argv)
    return m, None


def _send_to_explicit_surface(*, peer: str | None, body: str, me: dict,
                              peer_surface: str,
                              surfaces: dict[str, dict],
                              manifests: list[dict],
                              rerun_argv: list[str],
                              one_way: bool) -> dict:
    """Reply path: caller supplied --peer-surface (typically from an
    inline bootstrap). Skip resolution; route directly. Plain message
    framing — the peer already initiated contact, so no re-bootstrap.
    `peer` is optional here — it's only the addressee label in the
    envelope; the title is read off the surface itself."""
    s = surfaces.get(peer_surface)
    if s is None:
        # Surface no longer in the cmux tree — the peer is gone. p2p
        # does not spawn; report the miss and let the caller decide.
        # Fall back to the surface ref as the label when --peer absent.
        return errors.peer_not_found(peer or peer_surface,
                                     rerun_argv=rerun_argv)

    # Identity cross-check. The surface ref is an ADDRESS (uniquely
    # routable on its own); --peer is an IDENTITY assertion. A ref
    # carried over from an older bootstrap can stay live yet now hold a
    # different agent (multi-producer setups, repurposed tabs). When the
    # caller asserts a title, verify the surface still bears it before
    # delivering — otherwise a stale ref silently misroutes and is
    # reported as success. --peer-surface ALONE (no title asserted)
    # still routes directly: there's nothing to contradict.
    if peer is not None:
        current_title = s.get("title", "")
        if current_title.casefold() != peer.casefold():
            return errors.peer_surface_mismatch(
                peer, peer_surface, current_title, rerun_argv=rerun_argv)

    by_surface = {m.get("surface_ref"): m for m in manifests}
    m = by_surface.get(peer_surface)
    title = m.get("title") if m else s.get("title", "")

    if transport.is_command(body.strip()):
        text = body.strip()
    else:
        text = _frame(me["title"], body, one_way)
    transport.send_buffer(peer_surface, s.get("workspace_ref"), text)

    return _success(
        addressed=peer or title or peer_surface,
        title=title,
        surf=peer_surface,
        resolved_by="explicit_surface",
        kind="message",
        one_way=one_way,
    )


def send(peer: str | None, body: str,
         my_title: str | None,
         fallback_self_title: str | None,
         rerun_argv: list[str],
         peer_surface: str | None = None,
         bootstrap_suggested_title: str | None = None,
         scope_workspace_ref: str | None = None,
         scope_window_ref: str | None = None,
         one_way: bool = False,
         retitle: bool = False) -> dict:
    """Orchestrator. `peer_surface` skips title resolution and routes
    directly — used when the caller already knows the peer's surface
    (e.g. from an inline [p2p-bootstrap] block).
    `bootstrap_suggested_title` takes registration precedence over the
    scrollback-derived `fallback_self_title`.
    `scope_workspace_ref` forces title resolution into one workspace;
    `scope_window_ref` forces it into one window. When BOTH are None
    (no explicit scope), resolution uses the locality cascade
    (`resolve.resolve_peer_local`: caller's own workspace -> window ->
    other windows). Pass explicit sentinels to widen scope — see cli.py."""
    if not body.strip():
        return errors.empty_message(rerun_argv=rerun_argv)
    if not peer and not peer_surface:
        # --peer is the routing key for the resolution path, but the
        # explicit-surface path routes by peer_surface alone and reads
        # the title off the surface — so peer is optional when a surface
        # is given.
        return errors.info_needed(["peer"], rerun_argv)

    my_surf = surface.my_surface()
    tree = surface.cmux_tree()
    live = surface.live_surfaces(tree)
    surfaces = surface.surface_index(tree)

    me, handoff = _ensure_self(
        my_surf, my_title, bootstrap_suggested_title,
        fallback_self_title, live, surfaces, rerun_argv, retitle=retitle)
    if handoff is not None:
        return handoff
    assert me is not None

    # Read-side enumeration also passes `surfaces=` so the in-place
    # rename promotion (manifest.title <- current cmux title, prior
    # title appended to former_titles) happens promptly. Without this,
    # peer_renamed would only fire after some other agent triggered a
    # register-time sweep on the renamed peer's workspace.
    manifests = registry.all_manifests(live, surfaces=surfaces)

    # Self may have been promoted by the sweep too (cmux tab renamed
    # externally between our last registration and this send).
    # _ensure_self short-circuits on the existing manifest without
    # checking against the current cmux title, so `me` can carry the
    # stale title. Refresh from the post-sweep set so framing uses
    # the current identity rather than emitting `[from: <old>]`.
    if my_surf:
        for m in manifests:
            if m.get("surface_ref") == my_surf:
                me = m
                break

    # Scope calculation is shared by normal title resolution and the
    # stale-explicit-surface recovery path below. Sentinels:
    #   scope_workspace_ref == "" -> all workspaces
    #   scope_window_ref == "" -> all windows
    # When NEITHER modifier was supplied, resolution uses the locality
    # cascade (own workspace -> caller's window -> global) rather than a
    # single forced scope. When only --window was supplied, search that
    # whole window; an explicit --workspace forces that one workspace.
    use_cascade = (scope_workspace_ref is None
                   and scope_window_ref is None)
    caller = surfaces.get(my_surf or "") or {}
    caller_workspace_ref = caller.get("workspace_ref")
    caller_window_ref = caller.get("window_ref")

    scope = scope_workspace_ref
    if scope == "":
        scope = None

    window_scope = scope_window_ref
    if window_scope == "":
        window_scope = None

    # Reported scope for handoff wording: the caller's own workspace in
    # the cascade case, the forced workspace otherwise.
    report_scope = caller_workspace_ref if use_cascade else scope

    stale_peer_surface: str | None = None
    if peer_surface:
        if peer_surface in surfaces:
            return _note_ignored_title(_send_to_explicit_surface(
                peer=peer, body=body, me=me,
                peer_surface=peer_surface, surfaces=surfaces,
                manifests=manifests, rerun_argv=rerun_argv,
                one_way=one_way), me, my_title, retitle)
        if peer is None:
            return errors.peer_not_found(peer_surface,
                                         rerun_argv=rerun_argv)
        # The saved exact pointer is gone, but the caller also supplied
        # the peer identity. Fall through to the title resolver using
        # whatever window/workspace modifiers are available, and return
        # the replacement surface in the success JSON.
        stale_peer_surface = peer_surface

    # Past the explicit-surface path, the top-of-function guard plus the
    # stale-surface recovery branch guarantee peer is set — narrow it for
    # the resolution path below.
    assert peer is not None

    if use_cascade:
        r = resolve.resolve_peer_local(
            peer, manifests, surfaces,
            caller_workspace_ref=caller_workspace_ref,
            caller_window_ref=caller_window_ref,
            self_surface_ref=my_surf)
    else:
        r = resolve.resolve_peer(peer, manifests, surfaces,
                                 scope_workspace_ref=scope,
                                 scope_window_ref=window_scope,
                                 self_surface_ref=my_surf)

    if r.kind == "ambiguous":
        return errors.peer_ambiguous(peer, r.candidates,
                                     caller_workspace_ref=report_scope,
                                     rerun_argv=rerun_argv)

    if r.kind == "renamed":
        return errors.peer_renamed(peer, r.candidates,
                                   caller_workspace_ref=report_scope,
                                   rerun_argv=rerun_argv)

    if r.kind in ("not_in_workspace", "unknown"):
        # No live agent holds the addressed title in scope. p2p never
        # spawns: report the miss (with sibling agents as candidates
        # when present) and let the caller retarget or spawn via
        # tfork / afork itself.
        return errors.peer_not_found(peer, r.candidates,
                                     caller_workspace_ref=report_scope,
                                     rerun_argv=rerun_argv)

    assert r.surface_ref is not None
    addressed_string = peer
    # Bootstrap only on genuine first contact — peer surface is live
    # but no manifest exists, so the peer doesn't know who we are or
    # that p2p is in play. An idle peer with an existing manifest is
    # `live` and gets a plain framed message.
    is_bootstrap = r.kind == "live_first_contact"

    if is_bootstrap:
        text = _bootstrap.build_bootstrap(
            peer_title=me["title"],
            peer_surface=me["surface_ref"],
            peer_workspace=(
                surfaces.get(me["surface_ref"], {}).get("workspace_ref")
                or me.get("workspace_ref")
            ),
            peer_window=surfaces.get(me["surface_ref"], {}).get("window_ref"),
            suggested_title=r.title or addressed_string,
            first_message=body,
            one_way=one_way,
        )
        transport.send_buffer(r.surface_ref, r.workspace_ref, text)
        kind_out = "bootstrap"
    else:
        if transport.is_command(body.strip()):
            text = body.strip()
        else:
            text = _frame(me["title"], body, one_way)
        transport.send_buffer(r.surface_ref, r.workspace_ref, text)
        kind_out = "message"

    return _note_ignored_title(_success(
        addressed=addressed_string,
        title=r.title,
        surf=r.surface_ref,
        resolved_by=(
            "stale_surface_recovered_by_" + _resolved_by(r.source)
            if stale_peer_surface else _resolved_by(r.source)
        ),
        kind=kind_out,
        one_way=one_way,
        previous_surface=stale_peer_surface,
    ), me, my_title, retitle)
