"""Reconciliation must not depend on how a workspace names things.

A document and the thing it describes share a name; a file keeps its entity
when its title or date is edited; a question is asked once and stays answered.
See docs/adr/adr-convention-free-reconciliation.md.
"""

import pytest

from tsubasa import cli
from tsubasa.adapters.incident import looks_like_index
from tsubasa.graph import reconcile
from tsubasa.storage import Store

POSTMORTEM = "# Cache outage\n\nDate: 2026-01-05\nSeverity: sev1\n\n## Timeline\n\nIt broke.\n"
INDEX = "# Postmortems\n\n- [Cache outage](cache.md)\n- [Queue backlog](queue.md)\n- [DNS](dns.md)\n"


@pytest.fixture()
def captain(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init", "cap", "--no-detect"]) == 0
    return tmp_path


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def add(title, *entities):
    args = ["event", "add", "--type", "note", "--title", title]
    for e in entities:
        args += ["--entity", e]
    assert cli.main(args) == 0


def open_questions(root):
    return [q for q in reconcile.load_questions(Store(root)) if q["status"] == "open"]


# ------------------------------------------------------------- alias collisions

@pytest.mark.parametrize("path", ["playbooks", "docs/playbooks"])
def test_a_corpus_and_its_readme_share_a_name_without_a_question(captain, path):
    write(captain / path / "README.md", "# Playbooks\n\nHow we run things.\n")
    assert cli.main(["source", "add", "doc", path, "--kind", "principle"]) == 0
    assert cli.main(["ingest"]) == 0
    assert cli.main(["upgrade", "--no-detect"]) == 0  # emits the corpus- entity
    entities = Store(captain).load_entities()
    assert "principle-playbooks" in entities
    assert f"corpus-{path.replace('/', '-')}" in entities
    assert reconcile.load_questions(Store(captain)) == []


def test_a_service_and_the_document_describing_it_are_not_the_same_thing(captain):
    add("the service", "svc-tsubasa:service:tsubasa")
    add("its design doc", "design-tsubasa:doc:tsubasa")
    add("a decision", "adr-retries:adr:retries")
    add("the feature it decided", "feat-retries:feature:retries")
    assert reconcile.load_questions(Store(captain)) == []


def test_two_entities_of_one_type_with_one_name_still_raise_the_question(captain):
    add("first", "svc-ledger:service:Ledger")
    add("second", "svc-ledger-v2:service:Ledger")
    (q,) = open_questions(captain)
    assert "claimed by both 'svc-ledger' and 'svc-ledger-v2'" in q["text"]


# ------------------------------------------------------------- question queue

def test_one_collision_surfaced_by_two_events_is_one_row(captain):
    add("first", "svc-ledger:service:Ledger")
    add("second", "svc-ledger-v2:service:Ledger")
    add("third", "svc-ledger-v2:service:Ledger")
    assert len(reconcile.load_questions(Store(captain))) == 1


def test_queue_returns_only_what_it_newly_queued(captain):
    store = Store(captain)
    ask = "question: name 'x' is claimed by both 'a' and 'b' — same thing? (surfaced by {})"
    assert reconcile.queue_questions(store, [ask.format("evt-1"), ask.format("evt-2")], "2026-01-01") == 1
    assert reconcile.queue_questions(store, [ask.format("evt-3")], "2026-01-02") == 0


def test_a_closed_question_is_not_asked_again(captain, capsys):
    add("first", "svc-ledger:service:Ledger")
    add("second", "svc-ledger-v2:service:Ledger")
    assert cli.main(["questions", "close", "0"]) == 0
    add("third", "svc-ledger-v2:service:Ledger")
    assert cli.main(["rebuild"]) == 0
    capsys.readouterr()
    assert cli.main(["questions"]) == 0
    assert "no open questions" in capsys.readouterr().out


def test_close_names_the_valid_range(captain, capsys):
    add("first", "svc-ledger:service:Ledger")
    add("second", "svc-ledger-v2:service:Ledger")
    assert cli.main(["questions", "close", "1"]) == 1
    assert "valid range is 0..0" in capsys.readouterr().err
    assert len(open_questions(captain)) == 1


# ------------------------------------------------------------- path-pinned ids

def test_an_edited_incident_keeps_its_entity(captain):
    write(captain / "postmortems/cache.md", POSTMORTEM)
    assert cli.main(["source", "add", "incident", "postmortems"]) == 0
    assert cli.main(["ingest"]) == 0
    write(captain / "postmortems/cache.md",
          POSTMORTEM.replace("Cache outage", "Cache stampede").replace("01-05", "01-06"))
    assert cli.main(["ingest"]) == 0
    (inc,) = [e for e in Store(captain).load_entities().values() if e.type == "incident"]
    assert inc.id == "inc-20260105-cache-outage"
    assert {"Cache outage", "Cache stampede"} <= set(inc.all_names())


def test_a_retitled_document_keeps_its_entity(captain):
    write(captain / "guides/style.md", "# Style guide\n\nTabs.\n")
    assert cli.main(["source", "add", "doc", "guides"]) == 0
    assert cli.main(["ingest"]) == 0
    write(captain / "guides/style.md", "# Code style\n\nSpaces.\n")
    assert cli.main(["ingest"]) == 0
    (doc,) = [e for e in Store(captain).load_entities().values() if e.id.startswith("doc-")]
    assert doc.id == "doc-style-guide"
    assert {"Style guide", "Code style"} <= set(doc.all_names())


def test_two_files_with_one_heading_are_two_entities(captain):
    write(captain / "postmortems/a/review.md", POSTMORTEM)
    write(captain / "postmortems/b/review.md", POSTMORTEM + "\nA second one.\n")
    write(captain / "guides/a.md", "# Overview\n\nOne.\n")
    write(captain / "guides/b.md", "# Overview\n\nTwo.\n")
    assert cli.main(["source", "add", "incident", "postmortems"]) == 0
    assert cli.main(["source", "add", "doc", "guides"]) == 0
    assert cli.main(["ingest"]) == 0
    ids = set(Store(captain).load_entities())
    assert {"inc-20260105-cache-outage", "inc-20260105-cache-outage-review"} <= ids
    assert {"doc-overview", "doc-overview-b"} <= ids


# ------------------------------------------------------------- index detection

def test_a_list_of_links_looks_like_an_index():
    assert looks_like_index(INDEX)


@pytest.mark.parametrize("text", [
    POSTMORTEM,
    "# Notes on the outage\n\nWe lost the cache and everything behind it slowed down.\n",
    POSTMORTEM + "\n## Related\n\n- [a](a.md)\n- [b](b.md)\n- [c](c.md)\n- [d](d.md)\n- [e](e.md)\n",
    "# Empty\n",
])
def test_an_incident_or_plain_prose_does_not(text):
    assert not looks_like_index(text)


def test_an_index_is_ingested_but_announced(captain, capsys):
    write(captain / "postmortems/README.md", INDEX)
    assert cli.main(["source", "add", "incident", "postmortems"]) == 0
    capsys.readouterr()
    assert cli.main(["ingest"]) == 0
    out = capsys.readouterr().out
    assert "postmortems/README.md looks like an index" in out and "tsubasa upgrade" in out
    assert any(e.type == "incident" for e in Store(captain).load_entities().values())


def test_a_collision_is_one_question_whichever_id_comes_first():
    a = "question: name 'Auth' is claimed by both 'svc-a' and 'svc-b' — same thing? (surfaced by evt-1)"
    b = "question: name 'auth' is claimed by both 'svc-b' and 'svc-a' — same thing? (surfaced by evt-2)"
    assert reconcile.question_key(a) == reconcile.question_key(b)
    assert reconcile.question_key("disputed: x (surfaced by evt-1)") == "disputed: x"
