# adr-convention-free-reconciliation

- status: accepted
- date: 2026-12-09

## Context

```
ingest
  |-- incident: id = inc-<date>-<slug(title)>   doc: id = <kind>-<slug(title)>
  |     |-- title or date edited   --> second entity, first one stays
  |     |-- two files, one H1      --> one entity, silently merged
  |     '-- index README in source --> ingested as an incident
  |-- reconcile: any two entities sharing a name --> "same thing?"
  |     |-- corpus vs its README, service vs its design doc: always asked
  |     '-- text carries "(surfaced by <event>)" --> re-queued per event
  '-- tsubasa questions: lists open rows, nothing closes one
        measured: 287 rows for 112 unique pairs in one workspace
```

Constraints:
- Identity and collisions were derived from naming conventions a workspace does not owe tsubasa.
- tsubasa owns mechanism; the user owns policy (captain.toml); a heuristic may only propose policy.
- The log is append-only; existing ids must keep their shape.
- `tsubasa upgrade` already separates derived state (rewritten freely) from captain.toml (`--add` only).

## Decision

```
mechanism (always on, convention-free)
  |-- identity: path -> entity id, pinned on first sight in adapter state
  |     '-- same minted id on another path --> disambiguated, never merged
  |-- collision: asked only document vs document or thing vs thing; corpus- never
  '-- questions: one row per question, any status; `tsubasa questions close <index>`

proposal (heuristic, never acts)
  '-- looks_like_index: no incident marker and mostly links --> logged at ingest, still ingested

tsubasa upgrade: disk vs what this version derives
  |-- derived: rebuild, pin seeding         --> applied
  '-- not derived: named steps with a diff  --> listed
        questions | merge:<path> | exclude:<path> | retract:<path>
        tsubasa upgrade --apply <id>        --> one step, confirmed by the user
```

Pointers: src/tsubasa/upgrade_steps.py (plan, seed_pins),
src/tsubasa/adapters/base.py (pin_id, excluded_by),
src/tsubasa/adapters/incident.py (looks_like_index),
src/tsubasa/graph/reconcile.py (question_key, close_questions),
src/tsubasa/config.py (add_exclude), plugin/skills/onboard/SKILL.md.

## Data source mapping

| data | from | join key | assumption |
|---|---|---|---|
| pin | adapter state `ids` | captain-root-relative file path | a path is one document for its lifetime |
| fork | doc/incident events with one derived entity | (adapter, `doc` ref) | several ids on one path are one entity; an id another path still uses is not a fork |
| stale question | questions.toon vs notes of a fresh replay | text minus `(surfaced by ...)` | a question the current rules do not raise needs no answer |
| index page | file text | path under an incident source | no severity, date field or incident heading, and over half the lines are links |
| retraction | events whose `doc` ref matches its source's `exclude` | (adapter, path) | an excluded file's entity should not read as current |

## Phases

1. Collision rule, question dedup and close, path pins, index proposal, upgrade steps: shipped.
2. Measure the index heuristic on real corpora before it proposes anything at `init`.

### BREAKING CHANGE

- `schema_version` 3 -> 4: `tsubasa doctor` asks for `tsubasa upgrade`, which seeds pins and lists steps.
- Question dedup key: text without `(surfaced by ...)`; a name collision ignores id order and name case. Compared across open and closed rows.
- `reconcile.queue_questions` returns the number newly queued, not the number of notes.
- `exclude` patterns with a leading `/` match one source-relative path, not a basename.
- Entity ids do not change shape; a first ingest mints what it minted before.

## Consequences

- A title or date edit updates the entity; the new title becomes an alias.
- A document and the thing it describes no longer raise a question; same-kind name clashes still do.
- `upgrade` never edits captain.toml, the alias map or the log without `--apply`.
- A retracted entity stays in the graph as `dropped` and is tagged in query output.

## Risks

- A declined step is proposed again on the next upgrade; nothing records the refusal.
- A renamed or moved file gets a new pin, so a new entity; the old one stays.
- A captain that ingests before upgrading has no seeded pins: two old files sharing an id split on the next edit of the unpinned one.
- The index threshold (over half the lines) is unmeasured; it only proposes.
- Nested sources of one adapter covering the same file read as a fork; the step shows both ids.
- A retracted path that is later un-excluded stays `dropped`, even when re-ingested; only a `plan` event naming the entity reopens it.

## Goal alignment

- No open goals recorded (`tsubasa goal list`: none); no conflicts.
