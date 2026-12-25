import asyncio
import json
import time

import numpy as np
import pytest

from mitauri import permissions, voices as voices_module
from mitauri.__main__ import manage_voices
from mitauri.api import Api
from mitauri.voices import SENTENCES, Enrollment, Speaker, Voices

RATE = voices_module.SAMPLE_RATE


def unit(*values) -> np.ndarray:
    vector = np.array([*values, *([0.0] * (192 - len(values)))], dtype=np.float32)
    return vector / np.linalg.norm(vector)


ALEX, ALEX_AGAIN, ANNA, STRANGER = unit(1, 0.1), unit(1, 0.2), unit(0.1, 1), unit(0.3, 0.3, 1)


def clip(vector: np.ndarray, seconds: float = 3.0) -> np.ndarray:
    """Fake speech that the fake model turns back into this vector."""
    audio = np.zeros(int(seconds * RATE), dtype=np.float32)
    audio[0] = float(np.argmax([ALEX @ vector, ALEX_AGAIN @ vector, ANNA @ vector, STRANGER @ vector]))
    return audio


@pytest.fixture
def store(tmp_path, monkeypatch):
    by_marker = [ALEX, ALEX_AGAIN, ANNA, STRANGER]
    monkeypatch.setattr(Voices, "embed", lambda self, audio: by_marker[int(audio[0])])
    return Voices(tmp_path)


def test_only_the_owner_may_act_and_new_tools_are_the_owners():
    for role in ("guest", "friend", "family"):
        assert permissions.allows(role, "get_weather") and permissions.allows(role, "alarm_stop")
        for action in ("open_door", "door", "list_events", "remember", "reminder", "propose_code_change", "some_future_tool"):
            assert not permissions.allows(role, action), (role, action)
    assert permissions.allows("owner", "door") and permissions.allows("owner", "some_future_tool")


def test_before_the_owner_enrolls_everyone_is_the_owner_and_nothing_is_logged(store, tmp_path):
    speaker = store.identify(clip(STRANGER))
    assert speaker.is_owner and speaker.vector is None  # the model doesn't even run
    assert store.identify(clip(STRANGER), enrolling=True).vector is not None
    assert not (tmp_path / "speaker_scores.jsonl").exists()


def test_a_known_voice_is_recognised_and_anyone_else_is_a_guest(store, tmp_path):
    store.add("Alex", "owner", [ALEX, ALEX_AGAIN])
    store.add("Anna", "friend", [ANNA])
    alex = store.identify(clip(ALEX))
    assert (alex.role, alex.name) == ("owner", "Alex") and alex.score > 0.9
    anna = store.identify(clip(ANNA))
    assert (anna.role, anna.name, anna.is_owner) == ("friend", "Anna", False)
    stranger = store.identify(clip(STRANGER))
    assert (stranger.role, stranger.name) == ("guest", None) and stranger.score < voices_module.THRESHOLD
    assert store.identify(clip(ALEX, seconds=0.3)).role == "guest"  # too little speech to be sure
    assert store.find("alex")["last_seen"] is not None


def test_the_score_log_has_numbers_only_and_old_lines_go(store, tmp_path):
    store.add("Alex", "owner", [ALEX])
    store.identify(clip(ALEX))
    store.identify(clip(STRANGER))
    path = tmp_path / "speaker_scores.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["decision"] for line in lines] == ["owner", "guest"]
    assert "Alex" not in path.read_text() and set(lines[0]) == {"time", "score", "best", "decision", "speech_seconds"}
    store.prune_scores(now=time.time() + 61 * 86400)
    assert path.read_text() == ""


def test_the_store_holds_numbers_not_audio_and_only_one_owner(store, tmp_path):
    person = store.add("Alex", "owner", [ALEX])
    with pytest.raises(ValueError):
        store.add("Mallory", "owner", [STRANGER])
    with pytest.raises(ValueError):
        store.add("Mallory", "admin", [STRANGER])
    row = store._connect().execute("SELECT consent_date, consent_scope, embeddings FROM persons").fetchone()
    assert row[0] and "voice mode" in row[1] and len(json.loads(row[2])[0]) == 192
    assert oct((tmp_path / "voices.db").stat().st_mode)[-3:] == "600"
    assert store.delete(person) and store.persons() == []


def say(enrollment: Enrollment, store: Voices, text: str, vector=None, seconds=3.0) -> str | None:
    audio = clip(vector if vector is not None else STRANGER, seconds)
    speaker = store.identify(audio, enrolling=enrollment.active)
    return enrollment.handle(text, speaker, seconds)


def test_enrolling_by_voice_asks_first_then_learns_four_sentences(store):
    enrollment = Enrollment(store)
    assert "einverstanden" in say(enrollment, store, "Mitauri, lern meine Stimme", ALEX)
    assert say(enrollment, store, "Ja.", ALEX) == "Danke. Wie heißt du?"
    assert SENTENCES[0] in say(enrollment, store, "Ich heiße Alex", ALEX)
    for sentence in SENTENCES[1:]:
        assert sentence in say(enrollment, store, "irgendwas", ALEX)
    assert "Fertig, Alex" in say(enrollment, store, "irgendwas", ALEX_AGAIN)
    assert [(p["name"], p["role"]) for p in store.persons()] == [("Alex", "owner")]
    assert not enrollment.active
    assert say(enrollment, store, "Wie wird das Wetter?", ALEX) is None  # back to normal
    assert "schon, Alex" in say(enrollment, store, "lern meine Stimme", ALEX)


def test_no_means_nothing_is_stored(store):
    enrollment = Enrollment(store)
    say(enrollment, store, "lerne meine Stimme", ALEX)
    assert say(enrollment, store, "Nein, lieber nicht", ALEX) == "Okay, ich speichere nichts."
    assert store.persons() == [] and not enrollment.active


def test_a_different_or_too_short_voice_isnt_learned(store):
    enrollment = Enrollment(store)
    for text in ("lern meine Stimme", "ja", "Alex", "irgendwas"):
        say(enrollment, store, text, ALEX)
    assert "anderen Stimme" in say(enrollment, store, "irgendwas", ANNA)
    assert "zu kurz" in say(enrollment, store, "irgendwas", ALEX, seconds=1.0)
    assert store.persons() == [] and enrollment.active


def test_an_enrollment_left_alone_expires(store, monkeypatch):
    enrollment = Enrollment(store)
    say(enrollment, store, "lern meine Stimme", ALEX)
    later = time.monotonic() + voices_module.STEP_SECONDS + 1
    monkeypatch.setattr(voices_module.time, "monotonic", lambda: later)
    assert not enrollment.active and say(enrollment, store, "ja", ALEX) is None


def test_after_the_owner_others_can_only_become_friends(store):
    store.add("Alex", "owner", [ALEX])
    enrollment = Enrollment(store)
    for text in ("lern meine Stimme", "ja", "Anna", *["x"] * len(SENTENCES)):
        reply = say(enrollment, store, text, ANNA)
    assert "Fertig, Anna" in reply and store.find("Anna")["role"] == "friend"


def test_forgetting_deletes_only_the_speakers_own_voice(store):
    store.add("Alex", "owner", [ALEX])
    store.add("Anna", "friend", [ANNA])
    enrollment = Enrollment(store)
    assert "nichts von dir" in say(enrollment, store, "Vergiss meine Stimme", STRANGER)
    assert say(enrollment, store, "Mitauri, vergiss meine Stimme", ANNA) == "Erledigt, Anna. Ich habe deine Stimme gelöscht."
    assert [p["name"] for p in store.persons()] == ["Alex"]


def test_the_cli_lists_deletes_and_sets_roles_but_never_makes_an_owner(store):
    store.add("Alex", "owner", [ALEX])
    store.add("Anna", "friend", [ANNA])
    assert "Alex  owner" in manage_voices(store, "list", None, None)
    assert "family" in manage_voices(store, "role", "anna", "family") and store.find("Anna")["role"] == "family"
    with pytest.raises(SystemExit):
        manage_voices(store, "role", "Alex", "friend")
    assert manage_voices(store, "delete", "Anna", None) == "Deleted Anna's voice."
    with pytest.raises(SystemExit):
        manage_voices(store, "delete", "Anna", None)


@pytest.mark.parametrize("text", ["Mitauri, lern meine Stimme", "Lerne meine Stimme.", "lern' meine Stimme",
                                  "Kannst du meine Stimme lernen?", "Du sollst meine Stimme kennenlernen"])
def test_the_ways_of_asking_to_learn_a_voice(text):
    assert voices_module.LEARN.search(text) and voices_module.typed_reply(text) == voices_module.TYPED_LEARN


@pytest.mark.parametrize("text", ["Vergiss meine Stimme", "Lösch meine Stimme", "bitte meine Stimme löschen"])
def test_the_ways_of_asking_to_forget_a_voice(text):
    assert voices_module.typed_reply(text) == voices_module.TYPED_FORGET


def test_other_talk_about_voices_is_left_to_claude():
    assert voices_module.typed_reply("Wie klingt meine Stimme heute?") is None


def test_the_label_tells_claude_who_speaks():
    assert Speaker("owner", "Alex", 0.8, 1).label() == "Alex (owner)"
    assert Speaker("guest").label() == "unbekannter Gast"


@pytest.mark.parametrize("setting, expected", [(None, False), ("off", False), ("on", True)])
def test_speaker_recognition_is_off_unless_asked_for(monkeypatch, setting, expected):
    monkeypatch.delenv("MITAURI_SPEAKER_ID", raising=False)
    if setting:
        monkeypatch.setenv("MITAURI_SPEAKER_ID", setting)
    assert voices_module.is_on() is expected


def test_without_speaker_recognition_every_voice_is_the_owner(tmp_path):
    api = Api(None, "secret", tmp_path, None)
    assert asyncio.run(api._who(b"\0" * 32000))[0].is_owner
