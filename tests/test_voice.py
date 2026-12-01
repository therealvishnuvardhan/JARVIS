"""Voice logic that runs without a microphone, speakers or models."""

from jarvis.voice.session import DISMISS, WAKE_ECHO, is_yes, wake_remainder
from jarvis.voice.tts import Speaker, clean_for_speech


def test_clean_for_speech():
    assert clean_for_speech("**Done**, sir. See [docs](https://x.com).") == "Done, sir. See docs."
    assert "link on screen" in clean_for_speech("Go to https://vercel.com/dashboard now")
    assert clean_for_speech("Here:\n```py\nprint(1)\n```") == "Here: I've put the code on screen."
    assert clean_for_speech("## Plan\n- one\n- two") == "Plan one two"


def test_yes_no():
    for s in ("Yes.", "yeah go ahead", "Okay, do it", "sure"):
        assert is_yes(s), s
    for s in ("No.", "no, don't", "wait", "", "maybe later", "yes, actually no"):
        assert not is_yes(s), s


def test_dismiss_and_wake_echo():
    assert DISMISS.match("That's all, thanks")
    assert DISMISS.match("goodbye")
    assert not DISMISS.match("what's the weather")
    assert WAKE_ECHO.sub("", "Hey JARVIS. What's the time?") == "What's the time?"
    assert WAKE_ECHO.sub("", "Jarvis, open Chrome") == "open Chrome"


def test_stop_words_and_echo():
    from jarvis.voice.session import STOP_WORDS, is_echo
    spoken = ["Hmm, so from what I'm seeing, Ramayana's getting a lot of love for the visuals."]
    assert STOP_WORDS.search("Stop.") and not is_echo("Stop.", spoken)
    assert STOP_WORDS.search("wait wait, open Chrome instead") and not is_echo("wait wait, open Chrome instead", spoken)
    assert is_echo("Ramayana's getting a lot of love for the visuals", spoken)   # JARVIS hearing itself
    assert not STOP_WORDS.search("the visuals are stunning")


def test_misheard_names_still_mean_jarvis():
    from jarvis.voice.session import SHUTDOWN, normalize_name, wake_remainder
    for heard in ("Jarvous power down", "Jarviss, power down", "Jervis power down.", "Javis power down", "Charvis, power down"):
        fixed = normalize_name(heard)
        assert SHUTDOWN.match(fixed), (heard, fixed)
    assert wake_remainder(normalize_name("Hey Jarvous, open Chrome")) == "open Chrome"
    for keep in ("I'm nervous about the exam", "open the service page", "call Travis", "java project", "jars of jam"):
        assert normalize_name(keep) == keep, keep


def test_whisper_hint_echo_is_discarded():
    from jarvis.voice.stt import echoes_prompt
    assert echoes_prompt("JARVIS. Antigravity, WhatsApp, Google, WhatsApp, Google.")
    assert echoes_prompt("Antigravity, Antigravity, Facebook, YouTube.")
    assert not echoes_prompt("Hey Jarvis, open WhatsApp")
    assert not echoes_prompt("open Antigravity and start a new project")


def test_shutdown_means_jarvis_not_the_laptop():
    from jarvis.voice.session import SHUTDOWN
    for s in ("Shut down.", "Jarvis, shut down", "power down", "go offline", "shut yourself down please", "Shutdown, Jarvis."):
        assert SHUTDOWN.match(s), s
    for s in ("shut down the laptop", "shut down in 5 minutes", "power down the PC", "turn off the lights"):
        assert not SHUTDOWN.match(s), s


def test_wake_by_name_in_any_spelling():
    assert wake_remainder("Hey Jarvis.") == ""
    assert wake_remainder("Jarvis, open Chrome.") == "open Chrome"
    assert wake_remainder("hey jervis what's the time") == "what's the time"
    assert wake_remainder("I'm going to the next video.") is None
    assert wake_remainder("the service is down") is None


def test_speaker_splits_streamed_text_into_sentences():
    sp = Speaker.__new__(Speaker)  # no threads or audio device
    sp._buffer, sp._chunk, sp._spoke, spoken = "", "", False, []
    sp._enqueue = spoken.append
    for piece in ["Good eve", "ning, sir. The build", " passed! Shall I", " deploy it?"]:
        sp.feed(piece)
    # short sentences are grouped so the voice flows; the first chunk goes out quickly
    assert spoken == ["Good evening, sir. The build passed!"]
    sp.flush()
    assert spoken[-1] == "Shall I deploy it?"


def test_speaker_constructs_fully():
    """Regression: a method once landed inside __init__ and left the speaker half-built (no _lock)."""
    from jarvis.voice.tts import Speaker
    sp = Speaker(engine="edge")
    for attr in ("_lock", "_text_q", "_audio_q", "_idle", "playback", "recent"):
        assert hasattr(sp, attr), attr
    assert sp.level_near(0.0) == 0.0


def test_power_down_at_end_of_sentence_but_not_negated():
    from jarvis.voice.session import wants_shutdown
    assert wants_shutdown("Power down.")
    assert wants_shutdown("My time is back. Power down.")
    assert wants_shutdown("Jarvis, shut down")
    assert not wants_shutdown("Don't power down.")
    assert not wants_shutdown("How do I power down the server?")


def test_ignore_marker_is_never_spoken():
    from jarvis.brain.agent import IGNORED, SelfTalkFilter
    IGNORED.clear()
    f = SelfTalkFilter()
    out = "".join(f.feed(c) for c in ["[ign", "ore]"]) + f.flush()
    assert out == "" and IGNORED.is_set()
    IGNORED.clear()
    f = SelfTalkFilter()
    out = "".join(f.feed(c) for c in ["[Note] ", "Tomorrow looks cloudy."]) + f.flush()
    assert "Tomorrow looks cloudy." in out and not IGNORED.is_set()
