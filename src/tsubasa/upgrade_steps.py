"""What `tsubasa upgrade` proposes and only applies when told to.

tsubasa owns mechanism, the user owns policy (captain.toml), and a heuristic
may only propose policy. So an upgrade diffs the captain on disk against what
this version would derive, and every adjustment that is not derived state
(captain.toml, the alias map, the event log, the question queue) becomes a
named step: shown with its diff, applied one at a time with
`tsubasa upgrade --apply <id>`.

`plan` reads disk only and is idempotent: a captain that needs nothing yields
no steps, and an applied step does not come back.
"""

from __future__ import annotations

import glob
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import config as cfg_mod
from .adapters.base import excluded_by, get_adapter
from .adapters.incident import looks_like_index
from .config import CaptainConfig, SourceConfig
from .graph import assemble, reconcile
from .models import Entity, Event, Ref, now_iso, slugify
from .storage import Store

PATH_ADAPTERS = ("doc", "incident")  # one prose file -> one entity, id pinned to the path
EXAMPLES = 3


@dataclass
class Step:
    id: str            # stable: "questions", "merge:<path>", "exclude:<path>", "retract:<path>"
    title: str
    detail: list[str]  # the diff: what is on disk vs what this version derives
    apply: Callable[[], list[str]]  # returns change lines for the upgrade report


def plan(root: Path, cfg: CaptainConfig, store: Store) -> list[Step]:
    entities, _, notes = assemble.replay(store)
    return (_merge_steps(store) + _exclude_steps(root, cfg, store)
            + _retract_steps(cfg, store, entities) + _question_steps(store, notes))


def seed_pins(cfg: CaptainConfig, store: Store) -> list[str]:
    """Pin every already-ingested document path to the entity id it has today.

    Derived state, so not a step: it records what the log already says, and is
    what keeps the next edit of an old file from minting a second entity.
    """
    state = store.load_state()
    added = 0
    for (adapter, rel), ids in _path_ids(store).items():
        hit = _source_of(cfg, adapter, rel)
        if hit is None:
            continue
        a_state = state.setdefault("adapters", {}).setdefault(f"{adapter}:{hit[0].path}", {})
        if rel not in a_state.get("ids", {}):
            a_state.setdefault("ids", {})[rel] = ids[-1]
            added += 1
    if not added:
        return []
    store.save_state(state)
    return [f"state: pinned {added} document path(s) to the entity id they already have"]


# ------------------------------------------------------------------ the log

def _path_ids(store: Store) -> dict[tuple[str, str], list[str]]:
    """(adapter, document path) -> the entity ids its events derived, in log order."""
    aliases = store.load_aliases()
    out: dict[tuple[str, str], list[str]] = {}
    for ev in store.load_events():
        rel = next((r.id for r in ev.refs if r.kind == "doc"), "")
        # a .toon table file names its entities by table, not by path
        if (ev.source in PATH_ADAPTERS and rel and not rel.lower().endswith(".toon")
                and len(ev.derived_entities) == 1):
            eid = ev.derived_entities[0]["id"]
            eid = aliases.get(eid, eid)
            ids = out.setdefault((ev.source, rel), [])
            if eid in ids:
                ids.remove(eid)
            ids.append(eid)
    return out


def _source_of(cfg: CaptainConfig, adapter: str, rel: str) -> tuple[SourceConfig, str] | None:
    """The configured source covering `rel`, and `rel` relative to it."""
    best = None
    for s in cfg.sources:
        base = Path(s.path).as_posix().strip("/")
        if s.adapter != adapter or not (base == "." or rel.startswith(base + "/")):
            continue
        if best is None or len(base) > len(best[2]):
            best = (s, rel if base == "." else rel[len(base) + 1:], base)
    return best[:2] if best else None


# ------------------------------------------------------------------ detectors

def _merge_steps(store: Store) -> list[Step]:
    """One file, several entity ids: an edited title or date forked the entity."""
    paths = _path_ids(store)
    current = {ids[-1] for ids in paths.values()}
    steps = []
    for (adapter, rel), ids in paths.items():
        # an id another file still answers to is that file's entity, not a fork
        old = [i for i in ids[:-1] if i not in current]
        if not old:
            continue
        keep = ids[-1]

        def apply(old=old, keep=keep, rel=rel) -> list[str]:
            aliases = store.load_aliases()
            aliases.update({o: keep for o in old})
            store.save_aliases(aliases)
            return [f"alias map: {o} -> {keep} ({rel})" for o in old]

        steps.append(Step(
            id=f"merge:{rel}",
            title=f"fold {len(old) + 1} entity ids minted for one {adapter} file into one",
            detail=[f"on disk: {', '.join(old)} and {keep}, all from {rel}",
                    f"this version: one entity per path, {keep} (the most recent)",
                    f"change: alias map gains {', '.join(old)} -> {keep}"],
            apply=apply))
    return steps


def _exclude_steps(root: Path, cfg: CaptainConfig, store: Store) -> list[Step]:
    """Files an incident source covers that read as an index of incidents."""
    steps = []
    for src in cfg.sources:
        base = (root / src.path).resolve()
        if src.adapter != "incident" or not base.is_dir():
            continue
        adapter = get_adapter(src.adapter)(root, cfg, src, {}, log=lambda *_: None)
        for path in adapter.source_files(base):
            if not looks_like_index(path.read_text(errors="replace")):
                continue
            rel = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
            # anchored and escaped: this one file, never every file of that name
            pattern = "/" + glob.escape(path.relative_to(base).as_posix())

            def apply(src=src, rel=rel, pattern=pattern) -> list[str]:
                cfg_mod.add_exclude(root, src.adapter, src.path, pattern)
                lines = [f"captain.toml: {src.adapter} {src.path} excludes {pattern}"]
                entities, _, _ = assemble.replay(store)
                for step in _retract_steps(cfg_mod.load(root), store, entities):
                    if step.id == f"retract:{rel}":
                        lines += step.apply()
                return lines

            steps.append(Step(
                id=f"exclude:{rel}",
                title="exclude an index page from the incident source",
                detail=[f"on disk: {rel} is ingested as an incident",
                        "this version: no severity, date field or incident heading, and "
                        "most of its lines are links, so it reads as an index",
                        f"change: captain.toml gains exclude {pattern} on incident "
                        f"{src.path}, and the entity it produced is retracted"],
                apply=apply))
    return steps


def _retract_steps(cfg: CaptainConfig, store: Store, entities: dict[str, Entity]) -> list[Step]:
    """Entities still live although their file is now excluded from its source."""
    steps = []
    for (adapter, rel), ids in _path_ids(store).items():
        hit = _source_of(cfg, adapter, rel)
        if hit is None or not excluded_by(hit[1], hit[0].exclude):
            continue
        live = [entities[i] for i in ids if i in entities and entities[i].status == "active"]
        if not live:
            continue

        def apply(live=live, rel=rel, adapter=adapter) -> list[str]:
            lines = []
            for e in live:
                digest = hashlib.sha1(f"{rel}|{e.id}".encode()).hexdigest()[:8]
                event = Event(
                    id=f"evt-retract-{slugify(e.id)}-{digest}", type="note", ts=now_iso(),
                    title=f"Retracted: {e.name} ({rel} excluded from the {adapter} source)",
                    source="manual", refs=[Ref(kind="doc", id=rel)],
                    derived_entities=[{"id": e.id, "type": e.type, "name": e.name,
                                       "status": "dropped"}])
                if not store.has_event(event.id):
                    store.append_event(event)
                    lines.append(f"log: {event.id} marks {e.id} dropped")
            return lines

        steps.append(Step(
            id=f"retract:{rel}",
            title=f"retract what an excluded {adapter} file produced",
            detail=[f"on disk: {', '.join(e.id for e in live)} is active, from {rel}",
                    f"this version: {rel} is excluded from {adapter} {hit[0].path} "
                    "and would not be ingested",
                    "change: one event per entity marks it dropped; nothing is deleted"],
            apply=apply))
    return steps


def _question_work(store: Store, notes: list[str]) -> tuple[list[dict], list[dict], list[dict]]:
    """(rows on file, duplicate rows, open rows the current rules no longer raise)."""
    live = {reconcile.question_key(n) for n in notes}
    rows = reconcile.load_questions(store)
    seen: set[str] = set()
    dupes, stale = [], []
    for q in rows:
        key = reconcile.question_key(q["text"])
        if key in seen:
            dupes.append(q)
            continue
        seen.add(key)
        if q.get("status") == "open" and key not in live:
            stale.append(q)
    return rows, dupes, stale


def _question_steps(store: Store, notes: list[str]) -> list[Step]:
    _, dupes, stale = _question_work(store, notes)
    if not (dupes or stale):
        return []

    def apply() -> list[str]:
        # re-derived here: a step applied just before this one may have changed the graph
        rows, dupes, stale = _question_work(store, assemble.replay(store)[2])
        for q in stale:
            q["status"] = "closed"
        reconcile.save_questions(store, [q for q in rows if not any(q is d for d in dupes)])
        return [f"questions: closed {len(stale)} stale, dropped {len(dupes)} duplicate row(s)"]

    return [Step(
        id="questions",
        title="clean the question queue",
        detail=[f"on disk: {len(dupes)} duplicate row(s), the same question surfaced by another event",
                f"on disk: {len(stale)} open question(s) this version no longer raises",
                *(f"  stale: {q['text']}" for q in stale[:EXAMPLES]),
                *(f"  duplicate: {q['text']}" for q in dupes[:EXAMPLES]),
                "change: stale questions are closed, duplicates dropped keeping the earliest"],
        apply=apply)]
