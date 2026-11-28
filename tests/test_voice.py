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


def test_wake_by_name_in_any_spelling():
    assert wake_remainder("Hey Jarvis.") == ""
    assert wake_remainder("Jarvis, open Chrome.") == "open Chrome"
    assert wake_remainder("hey jervis what's the time") == "what's the time"
    assert wake_remainder("I'm going to the next video.") is None
    assert wake_remainder("the service is down") is None


def test_speaker_splits_streamed_text_into_sentences():
    sp = Speaker.__new__(Speaker)  # no threads or audio device
    sp._buffer, spoken = "", []
    sp._enqueue = spoken.append
    for piece in ["Good eve", "ning, sir. The build", " passed! Shall I", " deploy it?"]:
        sp.feed(piece)
    assert spoken == ["Good evening, sir.", "The build passed!"]
    sp.flush()
    assert spoken[-1] == "Shall I deploy it?"
