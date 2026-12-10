"""`tsubasa upgrade` proposes; only `--apply` changes what a human owns.

The fixture is a captain in the state the previous version left behind: one
postmortem forked into two entities by a title edit, an index README ingested
as an incident, and a question queue holding a duplicate and a stale row.
"""

import pytest

from tsubasa import cli, toon
from tsubasa import config as cfg_mod
from tsubasa.graph import reconcile
from tsubasa.storage import Store
from tsubasa.upgrade_steps import plan

GUIDES_BLOCK = """\
[[sources]]
adapter = "doc"
path = "guides"
glob = "**/*.md"   # hand-written, with a comment
exclude = ["drafts/*"]
"""
SOURCES = """
[[sources]]
adapter = "incident"
path = "postmortems"
glob = "**/*.md"

""" + GUIDES_BLOCK

README, CACHE = "postmortems/README.md", "postmortems/cache.md"
OLD, NEW, INDEX = "inc-20260105-cache-outage", "inc-20260106-cache-stampede", "inc-20260101-postmortems"


def _event(eid, ts, title, rel, entity):
    return {"id": eid, "type": "incident", "ts": ts, "title": title, "source": "incident",
            "refs": [{"kind": "doc", "id": rel}],
            "derived": {"entities": [{"id": entity, "type": "incident", "name": title}]}}


ASK = "question: name 'Playbooks' is claimed by both 'corpus-playbooks' and 'principle-playbooks' — same thing? (surfaced by {})"


@pytest.fixture()
def old_captain(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init", "cap", "--no-detect"]) == 0
    (tmp_path / "postmortems").mkdir()
    (tmp_path / "guides").mkdir()
    (tmp_path / CACHE).write_text("# Cache stampede\n\nDate: 2026-01-06\nSeverity: sev1\n\nIt broke.\n")
    (tmp_path / README).write_text("# Postmortems\n\n- [Cache stampede](cache.md)\n- [Old](old.md)\n")
    base = tmp_path / ".tsubasa"
    cfg = base / "captain.toml"
    cfg.write_text(cfg.read_text().replace(
        f"schema_version = {cfg_mod.SCHEMA_VERSION}", "schema_version = 3").rstrip() + "\n" + SOURCES)
    (base / "graph/events/2026-01.toon").write_text(toon.encode({"events": [
        _event("evt-incident-postmortems-00000001", "2026-01-01", "Postmortems", README, INDEX),
        _event("evt-incident-cache-outage-00000002", "2026-01-05", "Cache outage", CACHE, OLD),
        _event("evt-incident-cache-stampede-00000003", "2026-01-06", "Cache stampede", CACHE, NEW),
    ]}))
    (base / "questions.toon").write_text(toon.encode({"questions": [
        {"ts": "2026-01-01", "text": ASK.format("evt-1"), "status": "open"},
        {"ts": "2026-01-02", "text": ASK.format("evt-2"), "status": "open"},
    ]}))
    return tmp_path


def pending(root):
    return [s.id for s in plan(root, cfg_mod.load(root), Store(root))]


def incident_source(root):
    return next(s for s in cfg_mod.load(root).sources if s.adapter == "incident")


def test_upgrade_lists_steps_and_applies_none(old_captain, capsys):
    assert cli.main(["upgrade", "--no-detect"]) == 0
    out = capsys.readouterr().out
    for sid in (f"merge:{CACHE}", f"exclude:{README}", "questions"):
        assert f"tsubasa upgrade --apply {sid}" in out
    assert "never applied without `--apply`" in out and "nothing to upgrade" not in out

    store = Store(old_captain)
    assert store.load_aliases() == {}
    assert incident_source(old_captain).exclude == []
    assert len(reconcile.load_questions(store)) == 2
    assert {OLD, NEW, INDEX} <= set(store.load_entities())
    assert (old_captain / ".tsubasa/captain.toml").read_text().endswith(SOURCES)
    assert cfg_mod.load(old_captain).schema_version == cfg_mod.SCHEMA_VERSION
    # derived state is not a step: every ingested path is pinned to the id it has
    ids = store.load_state()["adapters"]["incident:postmortems"]["ids"]
    assert ids == {README: INDEX, CACHE: NEW}


def test_apply_one_step_applies_only_that_one(old_captain, capsys):
    assert cli.main(["upgrade", "--no-detect", "--apply", f"merge:{CACHE}"]) == 0
    store = Store(old_captain)
    assert store.load_aliases() == {OLD: NEW}
    entities = store.load_entities()
    assert OLD not in entities and "Cache outage" in entities[NEW].all_names()
    assert incident_source(old_captain).exclude == []
    assert pending(old_captain) == [f"exclude:{README}", "questions"]


def test_apply_all_leaves_nothing_pending(old_captain, capsys):
    assert cli.main(["upgrade", "--no-detect", "--apply", "all"]) == 0
    store = Store(old_captain)
    assert pending(old_captain) == []
    assert incident_source(old_captain).exclude == ["/README.md"]
    assert GUIDES_BLOCK in (old_captain / ".tsubasa/captain.toml").read_text()
    assert store.load_entities()[INDEX].status == "dropped"
    assert [q["status"] for q in reconcile.load_questions(store)] == ["closed"]

    capsys.readouterr()
    assert cli.main(["upgrade", "--no-detect"]) == 0
    out = capsys.readouterr().out
    assert "nothing to upgrade" in out and "pending" not in out

    assert cli.main(["query", "Postmortems"]) == 0
    assert f"{INDEX} (incident) [DROPPED]" in capsys.readouterr().out

    # the next ingest reads the pin, not the title, and skips the excluded index
    assert cli.main(["ingest"]) == 0
    incidents = {e.id: e.status for e in Store(old_captain).load_entities().values()
                 if e.type == "incident"}
    assert incidents == {NEW: "active", INDEX: "dropped"}
    assert pending(old_captain) == []


def test_a_hand_written_exclude_yields_a_retract_step(old_captain, capsys):
    path = old_captain / ".tsubasa/captain.toml"
    path.write_text(path.read_text().replace(
        'path = "postmortems"\n', 'path = "postmortems"\nexclude = ["README.md"]\n'))
    assert f"retract:{README}" in pending(old_captain)
    assert f"exclude:{README}" not in pending(old_captain)
    assert cli.main(["upgrade", "--no-detect", "--apply", f"retract:{README}"]) == 0
    assert Store(old_captain).load_entities()[INDEX].status == "dropped"
    assert f"retract:{README}" not in pending(old_captain)


def test_un_excluding_a_retracted_file_does_not_bring_it_back(old_captain):
    """Recorded as a risk in the ADR: a retraction is undone by a plan event, not by config."""
    assert cli.main(["upgrade", "--no-detect", "--apply", f"exclude:{README}"]) == 0
    path = old_captain / ".tsubasa/captain.toml"
    path.write_text(path.read_text().replace('exclude = ["/README.md"]\n', ""))
    assert cli.main(["ingest"]) == 0
    assert Store(old_captain).load_entities()[INDEX].status == "dropped"
    assert cli.main(["event", "add", "--type", "plan", "--title", "Keep the index after all",
                     "--entity", f"{INDEX}:incident:Postmortems"]) == 0
    assert Store(old_captain).load_entities()[INDEX].status == "active"


def test_an_unknown_step_is_an_error_naming_what_is_pending(old_captain, capsys):
    assert cli.main(["upgrade", "--no-detect", "--apply", "merge:nope.md"]) == 1
    err = capsys.readouterr().err
    assert "no pending step merge:nope.md" in err and f"exclude:{README}" in err
    assert Store(old_captain).load_aliases() == {}


def test_add_exclude_extends_one_block_and_refuses_to_guess(old_captain):
    path = old_captain / ".tsubasa/captain.toml"
    before = path.read_text()
    cfg_mod.add_exclude(old_captain, "doc", "guides", "/old.md")
    assert path.read_text() == before.replace('["drafts/*"]', '["drafts/*", "/old.md"]')

    path.write_text(before + "\n" + GUIDES_BLOCK)
    with pytest.raises(RuntimeError, match="2 .*blocks for doc guides"):
        cfg_mod.add_exclude(old_captain, "doc", "guides", "/x.md")
    path.write_text(before.replace('exclude = ["drafts/*"]', 'exclude = [\n  "drafts/*",\n]'))
    with pytest.raises(RuntimeError, match="not a one-line array"):
        cfg_mod.add_exclude(old_captain, "doc", "guides", "/x.md")


def test_an_anchored_exclude_matches_one_path_not_every_file_of_that_name():
    from tsubasa.adapters.base import excluded_by
    assert excluded_by("README.md", ["/README.md"])
    assert not excluded_by("2026-cache/README.md", ["/README.md"])
    assert excluded_by("2026-cache/README.md", ["README.md"])  # unanchored: any depth, as before
