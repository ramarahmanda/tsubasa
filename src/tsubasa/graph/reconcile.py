"""Reconciliation: self-correcting knowledge (DESIGN.md §5.5).

Runs on every write, from v0.1. The deterministic core handles:
  - supersession (new event explicitly replaces an entity)
  - trust arbitration (low-trust claims against high-trust knowledge
    are recorded as disputed instead of overwriting)
  - alias collisions (same name pointing at two entity ids)

Anything it cannot settle becomes an open question queued for the Captain
to raise with the user at the next natural moment (never as spam).
"""

from __future__ import annotations

import re

from ..models import Entity, Event, Relation
from ..storage import Store
from .. import toon
from ..atomicio import write_text_atomic

TRUST_RANK = {"low": 0, "normal": 1, "high": 2}
DOC_TYPES = ("doc", "adr")
_SURFACED_RE = re.compile(r" \(surfaced by [^)]*\)$")
_COLLISION_RE = re.compile(r"question: name '(.*)' is claimed by both '([^']*)' and '([^']*)'")


def reconcile_event(entities: dict[str, Entity], relations: list[Relation], event: Event,
                    event_trust: dict[str, str] | None = None) -> list[str]:
    """Reconcile one event against the graph, mutating in place.

    `event_trust` maps event id -> trust for every event applied so far;
    entity trust aggregates from it (see `_entity_trust`).
    Returns human-readable notes: "superseded:", "disputed:", "question:".
    """
    notes: list[str] = []
    event_trust = event_trust or {}
    primary = event.derived_entities[0]["id"] if event.derived_entities else event.id

    for target_id in event.supersedes:
        old = entities.get(target_id)
        if old is None:
            notes.append(f"question: {event.id} supersedes unknown entity '{target_id}' — typo or missing knowledge?")
            continue
        old_trust = _entity_trust(old, event_trust)
        if TRUST_RANK.get(event.trust, 1) < TRUST_RANK.get(old_trust, 1):
            event.disputed = True
            notes.append(
                f"disputed: {event.id} (trust={event.trust}) tried to supersede "
                f"'{target_id}' (trust={old_trust}) — kept old, recorded dispute"
            )
            continue
        if old.status != "superseded":
            old.status = "superseded"
            old.superseded_by = primary
            rel = Relation(source=primary, predicate="supersedes", target=target_id,
                           ts=event.ts, provenance=event.id)
            if rel.key() not in {r.key() for r in relations}:
                relations.append(rel)
            notes.append(f"superseded: '{target_id}' by '{primary}' ({event.id})")

    notes.extend(_alias_collisions(entities, event))
    return notes


def _entity_trust(entity: Entity, event_trust: dict[str, str]) -> str:
    """Max trust over the events that touched the entity: knowledge with one
    high-trust source is high-trust knowledge, and an entity built only from
    low-trust events yields as easily as its sources deserve. Events the map
    does not know count as unknown, and an entity with no known sources stays
    at the old constant, "normal"."""
    ranks = [TRUST_RANK.get(event_trust[i], 1) for i in entity.source_events if i in event_trust]
    if not ranks:
        return "normal"
    by_rank = {v: k for k, v in TRUST_RANK.items()}
    return by_rank[max(ranks)]


def _alias_collisions(entities: dict[str, Entity], event: Event) -> list[str]:
    """Two live entities sharing a name may be one thing recorded twice.

    A document and the thing it describes share a name by design and are never
    the same thing, so a name is only contested within one side of that line.
    A `corpus-` entity is a directory of documents and contests nothing.
    """
    notes = []
    involved = {d["id"] for d in event.derived_entities if "id" in d}
    name_owner: dict[tuple[str, bool], str] = {}
    for e in entities.values():
        if e.status in ("superseded", "dropped") or e.id.startswith("corpus-"):
            continue
        for n in e.all_names():
            key = (n.lower(), e.type in DOC_TYPES)
            owner = name_owner.get(key)
            if owner and owner != e.id and (e.id in involved or owner in involved):
                notes.append(
                    f"question: name '{n}' is claimed by both '{owner}' and '{e.id}' — same thing? "
                    f"(surfaced by {event.id})"
                )
            else:
                name_owner.setdefault(key, e.id)
    return notes


# ------------------------------------------------------------ open questions

def load_questions(store: Store) -> list[dict]:
    path = store.base / "questions.toon"
    if not path.is_file():
        return []
    return toon.decode(path.read_text()).get("questions", [])


def question_key(text: str) -> str:
    """What a question asks, without the event that happened to surface it.

    A name collision is one question whichever entity is named first and
    however the name is cased.
    """
    key = _SURFACED_RE.sub("", text)
    m = _COLLISION_RE.match(key)
    return key if m is None else "|".join([m.group(1).lower(), *sorted(m.group(2, 3))])


def queue_questions(store: Store, notes: list[str], ts: str) -> int:
    """Persist unresolved reconciliation notes for the Captain to raise.

    Returns how many were newly queued. A question already on file, open or
    closed, is never queued again by a later event.
    """
    open_notes = [n for n in notes if n.startswith(("question:", "disputed:"))]
    existing = load_questions(store)
    seen = {question_key(q["text"]) for q in existing}
    queued = 0
    for n in open_notes:
        if question_key(n) not in seen:
            existing.append({"ts": ts, "text": n, "status": "open"})
            seen.add(question_key(n))
            queued += 1
    if queued:
        save_questions(store, existing)
    return queued


def save_questions(store: Store, questions: list[dict]) -> None:
    write_text_atomic(store.base / "questions.toon", toon.encode({"questions": questions}))


def close_questions(store: Store, indexes: list[int]) -> list[str]:
    """Close open questions by their index in the `tsubasa questions` listing."""
    questions = load_questions(store)
    listed = [q for q in questions if q.get("status") == "open"]
    bad = [i for i in indexes if not 0 <= i < len(listed)]
    if bad:
        valid = f"valid range is 0..{len(listed) - 1}" if listed else "there are no open questions"
        raise ValueError(f"no open question at index {bad[0]}: {valid}")
    for i in indexes:
        listed[i]["status"] = "closed"
    save_questions(store, questions)
    return [listed[i]["text"] for i in indexes]
