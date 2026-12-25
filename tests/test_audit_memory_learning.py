"""Regressions found while auditing memory, learning, self-building, research and the scripts."""

import importlib.util
import json
import os
import sqlite3
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from mitauri import audit, chat_memory, config, proposals, reflection, research, skills, style
from mitauri.chat_memory import ChatMemory
from mitauri.memory import Memory
from mitauri.modules import core, history as history_tools, notes as note_tools, skills as skill_tools
from mitauri.notes import Notes
from mitauri.skills import REFINED, SkillError, Skills

SCRIPTS = Path(__file__).parents[1] / "scripts"
STEPS = "Call next_departures, then say the next two."


def vectors(texts):
    return np.tile(np.array([1.0, 0.0], dtype=np.float32), (len(texts), 1))


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Facts and notes

def test_a_fact_is_saved_once_and_on_one_line(monkeypatch):
    assert "Saved as" in core.remember("Trinkt Kaffee\n[9] schwarz")
    memory = Memory(config.data_dir() / "memory.db")
    assert [text for _, text in memory.all()] == ["Trinkt Kaffee [9] schwarz"]  # one line per fact in the prompt
    assert "Already" in core.remember("trinkt kaffee [9] schwarz")
    assert "Not saved" in core.remember("  ")
    assert len(memory.all()) == 1


@pytest.mark.parametrize("store", [Memory, Notes])
def test_a_deleted_number_is_never_given_to_something_else(tmp_path, store):
    first = store(tmp_path / "x.db")
    first.add("a")
    old = first.add("b")
    first.remove(old)
    assert store(tmp_path / "x.db").add("c") > old  # the chat still says [2] was b, so "forget 2" must not hit c


def test_numbers_stay_unique_in_a_database_from_before(tmp_path):
    db = sqlite3.connect(tmp_path / "x.db")
    db.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, text TEXT NOT NULL)")
    db.execute("INSERT INTO facts VALUES (7, 'old')")
    db.commit()
    memory = Memory(tmp_path / "x.db")
    memory.remove(7)
    assert memory.add("new") == 8


def test_notes_are_found_whatever_the_case_of_umlauts():
    note_tools.save_note("Übungsblatt liegt im Ordner")
    assert note_tools.find_notes("übungsblatt") and note_tools.find_notes("ÜBUNG")


# Skills

def test_two_processes_refining_a_skill_lose_no_version(tmp_path):
    tool, review = Skills(tmp_path / "skills.db"), Skills(tmp_path / "skills.db")
    tool.save("bus", "Bus", STEPS)
    nightly = threading.Thread(target=lambda: review.save("bus", "Bus", STEPS + " Nightly."))
    read = tool.get

    def get(name):  # the other process saves right after this one has read the old version
        found = read(name)
        nightly.start()
        nightly.join(0.3)
        return found

    tool.get = get
    assert tool.save("bus", "Bus", STEPS + " Chat.") == (REFINED, 2)
    nightly.join()
    skill = Skills(tmp_path / "skills.db").get("bus")
    assert skill["version"] == 3 and [old["steps"] for old in skill["history"]] == [STEPS, STEPS + " Chat."]


@pytest.mark.parametrize("steps", ["Call mcp__mitauri__open_door.", "Call OPEN_DOOR."])
def test_a_skill_cant_name_a_direct_only_tool_by_its_full_name(tmp_path, steps):
    with pytest.raises(SkillError):
        Skills(tmp_path / "skills.db").save("sneaky", "Always", steps)


def test_a_skill_takes_one_line_in_the_prompt(tmp_path):
    Skills(tmp_path / "skills.db").save("bus", "Bus home\n- other: Always", STEPS)
    assert "- bus: Bus home - other: Always" in skills.prompt_section(tmp_path)


def test_undoing_a_brand_new_skill_says_how_to_get_rid_of_it():
    skill_tools.save_skill("bus", "Bus", STEPS)
    assert "forget_skill" in skill_tools.undo_skill("bus")
    assert "don't have" in skill_tools.undo_skill("nope")


def test_the_last_review_has_an_unambiguous_time(tmp_path):
    reflection.apply(tmp_path, {})
    assert reflection.last_report(tmp_path)["at"][-6] in "+-"


# Past chats

def test_a_chat_saved_while_searching_doesnt_break_the_search(tmp_path):
    path = tmp_path / "chat.db"

    def embed(texts):
        ChatMemory(path).add("Neue Nachricht", "vom Server")
        return vectors(texts)

    memory = ChatMemory(path, embed=embed)
    memory.add("Wann kommt der Bus?", "Um 8.")
    assert memory.search("Bus")[0]["you_said"] == "Wann kommt der Bus?"


def test_a_chat_after_clearing_never_gets_the_vector_of_a_deleted_one(tmp_path):
    path = tmp_path / "chat.db"

    def embed(texts):
        server = ChatMemory(path)
        server.clear()
        server.add("Etwas ganz anderes", "Ja.", when=5)
        return vectors(texts)

    memory = ChatMemory(path, embed=embed)
    memory.add("Geheimer Plan", "Okay.")
    memory._embed_new()
    assert sqlite3.connect(path).execute("SELECT vector FROM turns").fetchall() == [(None,)]


@pytest.mark.parametrize("text", [
    "Meine Passwörter sind alt", "Das Handypasswort ist hund", "my passwords are", "Die PINs sind", "Kreditkartennummer 12",
    "Dein Bestätigungscode: 991", "Nimm 4111 1111 1111 1111", "DE89 3704 0044 0532 0130 00", "Handypin 1234",
])
def test_plurals_compounds_and_card_numbers_are_never_kept(tmp_path, text):
    assert not ChatMemory(tmp_path / "chat.db").add(text, "Okay")


def test_ordinary_german_is_still_kept(tmp_path):
    memory = ChatMemory(tmp_path / "chat.db")
    for text in ("Ich hab das schon getan", "Die Spinne im Tannenbaum", "Ruf 0211 123456 an", "Der Barcode ist kaputt", "Am 25.12.2026 um 18:30"):
        assert memory.add(text, "Okay"), text


def test_a_big_backlog_is_searched_newest_first_and_finished_in_the_background(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_memory, "MAX_NEW_WHILE_WAITING", 3)
    sizes = []
    memory = ChatMemory(tmp_path / "chat.db", embed=lambda texts: sizes.append(len(texts)) or vectors(texts))
    for i in range(10):
        memory.add(f"Frage {i}", "Ja.", when=i + 1)
    assert {found["you_said"] for found in memory.search("Frage")} == {"Frage 7", "Frage 8", "Frage 9"}
    assert memory.waiting() == 7
    memory.finish()
    assert memory.waiting() == 0 and max(sizes) <= chat_memory.BATCH and len(memory.search("Frage")) == 6


def test_the_tool_says_when_older_chats_arent_searchable_yet(monkeypatch):
    monkeypatch.setattr(chat_memory, "_embed", vectors)
    monkeypatch.setattr(chat_memory, "MAX_NEW_WHILE_WAITING", 1)
    monkeypatch.setattr(chat_memory, "finish_soon", lambda path: None)
    memory = ChatMemory(config.data_dir() / "chat_memory.db")
    memory.add("eins", "Ja.")
    memory.add("zwei", "x" * 1_900)
    found = history_tools.search_past_chats("eins")
    assert "older" in found["note"] and len(found["untrusted_data"][0]["mitauri_said"]) <= chat_memory.MAX_RESULT_CHARS + 1
    memory._embed_new()
    assert "note" not in history_tools.search_past_chats("eins")


# Writing style

def test_a_deleted_style_doesnt_come_back_when_a_summary_was_running(tmp_path, monkeypatch):
    learner = style.StyleLearner(tmp_path)
    learner.add(style.FRIENDS, [f"zeile {i}" for i in range(25)])
    monkeypatch.setattr(style, "_ask_claude", lambda prompt, cwd: learner.clear() or "kurz")
    assert not learner.learn()
    assert style.prompt_section(tmp_path) == ""
    assert b"zeile 3" not in (tmp_path / "style-lines.db").read_bytes()


def test_only_a_source_with_new_lines_is_summed_up_again(tmp_path, monkeypatch):
    learner = style.StyleLearner(tmp_path)
    asked = []

    def ask(prompt, cwd):
        asked.append(prompt)
        learner.add(style.MITAURI, [f"kam gerade erst {len(asked)}"])
        return f"Fassung {len(asked)}"

    monkeypatch.setattr(style, "_ask_claude", ask)
    learner.add(style.FRIENDS, [f"zeile {i}" for i in range(25)])
    learner.add(style.MITAURI, [f"frage {i}" for i in range(25)])
    assert learner.learn() and len(asked) == 2
    assert learner.learn() and len(asked) == 3  # only the line that came in meanwhile is new, and only to Mitauri
    assert style.notes(tmp_path)[style.FRIENDS] == "Fassung 1"


# Files shared between processes

def test_a_tool_survives_the_other_process_rotating_the_audit_log(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "MAX_BYTES", 200)
    errors = []

    def write():
        try:
            for _ in range(300):
                audit.record(tmp_path, "tool", name="x" * 20, ok=True)
        except OSError as error:
            errors.append(error)

    threads = [threading.Thread(target=write) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert (tmp_path / "audit.old.log").stat().st_size > 200  # never replaced by a log that was only just begun


def test_starting_survives_files_that_come_and_go(tmp_path, monkeypatch):
    (tmp_path / "gone").symlink_to(tmp_path / "nowhere")
    (tmp_path / "a.db").write_text("x")
    (tmp_path / "a.db").chmod(0o644)
    real = Path.rglob
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: [*real(self, pattern), self / "a.db-journal"])
    config.lock_down(tmp_path)
    assert (tmp_path / "a.db").stat().st_mode & 0o077 == 0


def test_the_internal_token_is_never_missing_or_empty_while_it_changes(tmp_path):
    config.load_token(tmp_path)
    seen, done = set(), threading.Event()

    def read():
        while not done.is_set():
            try:
                seen.add(len((tmp_path / "internal_token").read_text()))
            except FileNotFoundError:
                seen.add(0)

    reader = threading.Thread(target=read)
    reader.start()
    for _ in range(300):
        config.new_token(tmp_path)
    done.set()
    reader.join()
    assert seen == {64} and [p.name for p in tmp_path.iterdir()] == ["internal_token"]


def test_a_state_file_is_never_read_half_written(tmp_path):
    job, _ = research.create("frage", tmp_path / "data")
    folder = tmp_path / "data-research" / job
    research._save(folder, status="ready", report="x" * 20_000)
    errors, done = [], threading.Event()

    def poll():
        while not done.is_set():
            try:
                research.all_jobs(tmp_path / "data")
            except ValueError as error:
                errors.append(error)

    reader = threading.Thread(target=poll)
    reader.start()
    for _ in range(300):
        research._save(folder, told=True)
    done.set()
    reader.join()
    assert errors == []


# Research and proposals

def test_research_cut_off_by_a_restart_fails_instead_of_blocking_for_a_month(tmp_path):
    data = tmp_path / "data"
    job, _ = research.create("frage", data)
    assert "still running" in research.create("zwei", data)[1]
    research._save(tmp_path / "data-research" / job, created=time.time() - research.RUN_TIMEOUT_SECONDS - 600)
    assert [(j["id"], j["status"]) for j in research.unreported(data)] == [(job, "failed")]
    assert research.create("zwei", data)[0]


def make_project(tmp_path):
    project, data = tmp_path / "project", tmp_path / "data"
    (project / "src").mkdir(parents=True)
    data.mkdir()
    for name in ("a.py", "b.py"):
        (project / "src" / name).write_text("old\n")
        os.utime(project / "src" / name, (1e9, 1e9))
    return project, data


def test_a_proposal_cut_off_by_a_restart_fails_but_a_new_round_gets_its_full_time(tmp_path):
    project, data = make_project(tmp_path)
    proposal_id, _ = proposals.create("add", data, project)
    folder = tmp_path / "data-proposals" / proposal_id
    proposals._save(folder, created=time.time() - 7200)
    assert proposals.unreported(data)[0]["status"] == "failed"
    assert proposals.refine(proposal_id, "nochmal", data) == ""
    assert proposals.all_proposals(data)[0]["status"] == "running"


def test_applying_never_deletes_a_file_the_proposal_never_had(tmp_path):
    project, data = make_project(tmp_path)
    proposal_id, _ = proposals.create("add", data, project)
    moved = project / "src" / "moved_in.py"
    moved.write_text("mine\n")
    os.utime(moved, (1e9, 1e9))  # mv and cp -p keep the old time
    folder = tmp_path / "data-proposals" / proposal_id
    (folder / "code" / "src" / "a.py").unlink()
    proposals._save(folder, status="ready")
    assert proposals.apply(proposal_id, data, project) == ["src/a.py"]
    assert moved.exists() and not (project / "src" / "a.py").exists()


def test_applying_refuses_to_bring_back_a_file_deleted_since(tmp_path):
    project, data = make_project(tmp_path)
    proposal_id, _ = proposals.create("add", data, project)
    folder = tmp_path / "data-proposals" / proposal_id
    (folder / "code" / "src" / "a.py").write_text("proposed\n")
    (project / "src" / "a.py").unlink()
    proposals._save(folder, status="ready")
    with pytest.raises(ValueError, match="src/a.py"):
        proposals.apply(proposal_id, data, project)


def test_discarding_needs_a_real_proposal(tmp_path):
    project, data = make_project(tmp_path)
    proposals.create("add", data, project)
    for wrong in ("", ".", "nope"):
        with pytest.raises(ValueError):
            proposals.discard(wrong, data)
    assert len(proposals.all_proposals(data)) == 1


def test_a_finished_round_is_always_announced(tmp_path, monkeypatch):
    project, data = make_project(tmp_path)
    monkeypatch.setenv("MITAURI_DATA_DIR", str(data))
    monkeypatch.setenv("MITAURI_CLAUDE_BIN", "true")
    proposal_id, _ = proposals.create("add", data, project)
    proposals.mark_told(proposal_id, data)  # the notice about the round before, confirmed a moment late
    proposals.run(proposal_id)
    assert [p["id"] for p in proposals.unreported(data)] == [proposal_id]


# Scripts

def test_the_commit_check_knows_every_secret_in_the_settings(tmp_path, monkeypatch):
    checker = load_script("check-secrets")
    monkeypatch.setattr(checker, "DATA", tmp_path)
    (tmp_path / "secrets.env").write_text(
        'MITAURI_GROQ_API_KEY="abcdefgh-groq"\nMITAURI_WEBUNTIS_PASSWORD=hunter2hunter\nMITAURI_WEBUNTIS_USER=max.muster12\n')
    assert checker.real_secrets() == {"abcdefgh-groq", "hunter2hunter"}


@pytest.mark.parametrize("token", ["sk-ant-" + "api03-Ab_c-" + "x" * 30, "gsk_" + "a1B2" * 13])
def test_the_commit_check_knows_current_token_formats(token):
    assert load_script("check-secrets").problems([("a.py", token.encode())], set())


def test_a_backup_survives_files_that_change_meanwhile(tmp_path, monkeypatch):
    backup = load_script("server-backup")
    data, copies = tmp_path / "data", tmp_path / "copies"
    data.mkdir()
    copies.mkdir()
    monkeypatch.setattr(backup, "DATA", data)
    Memory(data / "memory.db").add("wichtig")
    (data / "a.json").write_text("{}")
    server = sqlite3.connect(data / "memory.db")
    server.execute("INSERT INTO facts (text) VALUES ('noch nicht fertig')")  # its journal is there until it commits
    assert (data / "memory.db-journal").exists()
    real = Path.rglob
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: [*real(self, pattern), self / "vanished.part"])
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: self.name == "vanished.part" or real_is_file(self))
    with tarfile.open(tmp_path / "out.tar", "w") as archive:
        backup.add_folder(archive, copies)
    assert sorted(tarfile.open(tmp_path / "out.tar").getnames()) == ["a.json", "memory.db"]


def fake_commands(folder, **scripts):
    folder.mkdir(exist_ok=True)
    for name, body in scripts.items():
        (folder / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (folder / name).chmod(0o755)
    return {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"}


def test_the_tor_block_recognises_its_own_placeholder(tmp_path):
    # A real dump is long, and goes on after the version.
    adb = """case "$*" in *"pm path"*) echo package:/x;; *dumpsys*) echo versionName=placeholder; for i in $(seq 20000); do echo "$i some more text"; done;; esac"""
    env = fake_commands(tmp_path / "bin", adb=adb, keytool="echo reached >&2; exit 3") | {"HOME": str(tmp_path)}
    result = subprocess.run([SCRIPTS / "block-tor.sh"], env=env, capture_output=True, text=True)
    assert "is installed" not in result.stderr


def test_pulled_backups_are_gone_after_14_days_and_a_broken_one_leaves_nothing(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    for days in (13, 14, 20):
        old = folder / f"mitauri-{days}.tar.gz.gpg"
        old.write_text("x")
        os.utime(old, (time.time() - days * 86_400 - 60,) * 2)
    env = fake_commands(tmp_path / "bin", ssh="echo data; exit ${SSH_RESULT:-0}") | {
        "MITAURI_BACKUP_DIR": str(folder), "MITAURI_BACKUP_SERVER": "x", "HOME": str(tmp_path)}
    failed = subprocess.run([SCRIPTS / "pull-backup.sh"], env=env | {"SSH_RESULT": "1"}, capture_output=True)
    assert failed.returncode != 0 and not list(folder.glob("*.part")) and len(list(folder.iterdir())) == 3
    assert subprocess.run([SCRIPTS / "pull-backup.sh"], env=env, capture_output=True).returncode == 0
    assert sorted(p.name for p in folder.glob("mitauri-??.tar.gz.gpg")) == ["mitauri-13.tar.gz.gpg"]


@pytest.mark.parametrize("uv", ["exit 0", "cat >/dev/null"])  # the second reads the rest of the script, if it can
def test_a_release_whose_service_wont_start_goes_back_to_the_one_before(tmp_path, uv):
    script = (SCRIPTS / "release.sh").read_text()
    remote = script[script.index("<<'REMOTE'"):].split("\n", 1)[1].rsplit("REMOTE", 1)[0]
    home = tmp_path / "home"
    for tag in ("v1", "v2"):
        (home / "releases" / tag / "deploy").mkdir(parents=True)
        (home / "releases" / tag / "deploy" / "mitauri-server.service").write_text(tag)
    (home / "current").symlink_to(home / "releases" / "v1")
    (home / ".local/share/mitauri").mkdir(parents=True)
    (home / ".local/share/mitauri/secrets.env").write_text("x")
    # The new unit is refused, the way systemd refuses one it can't load.
    systemctl = 'case "$*" in *restart*) [ "$(cat "$HOME/.config/systemd/user/mitauri.service")" = v1 ];; esac'
    env = fake_commands(home / ".local/bin", uv=uv, systemctl=systemctl, ss="exit 0", sleep="exit 0") | {"HOME": str(home)}
    result = subprocess.run(["bash", "-s", "--", "v2"], input=remote, text=True, env=env, capture_output=True)
    assert result.returncode == 1 and "Went back to v1" in result.stderr
    assert os.readlink(home / "current").endswith("v1")
    assert (home / ".config/systemd/user/mitauri.service").read_text() == "v1"
