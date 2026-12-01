"""The everyday tools: file management, reminders, whiteboard, web helpers."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from jarvis.tools import board, fileops, reminders, web
from jarvis.tools.registry import Tier, get_tool


def test_new_tools_registered_with_sane_tiers():
    from jarvis.config import load_config
    from jarvis.tools import load_tools
    names = {t.name for t in load_tools(load_config())}
    for n in ("delete_files", "move_files", "copy_files", "rename_file", "play_youtube", "open_in_chrome",
              "whiteboard_open", "whiteboard_write", "whiteboard_draw", "set_reminder", "set_timer",
              "window_control", "get_clipboard", "read_webpage", "media_control", "get_weather"):
        assert n in names, n
    assert get_tool("delete_files").tier_for({}) == Tier.CONFIRM
    assert get_tool("empty_recycle_bin").tier_for({}) == Tier.CONFIRM
    assert get_tool("move_files").tier_for({}) == Tier.CONFIRM
    assert get_tool("type_text").tier_for({}) == Tier.CONFIRM
    assert get_tool("set_reminder").tier_for({}) == Tier.SAFE


def test_delete_goes_to_recycle_bin_and_confirm_lists_files(tmp_path, monkeypatch):
    for n in ("a.png", "b.png", "keep.txt"):
        (tmp_path / n).write_text("x")
    recycled = []
    monkeypatch.setattr(fileops, "_recycle", lambda p: (recycled.append(p.name), p.unlink()))
    prompt = get_tool("delete_files").describe({"paths": [str(tmp_path / "*.png")]})
    assert "2 items" in prompt and "a.png" in prompt and "Recycle Bin" in prompt
    out = fileops.delete_files([str(tmp_path / "*.png")])
    assert sorted(recycled) == ["a.png", "b.png"] and (tmp_path / "keep.txt").exists()
    assert "Moved 2" in out


def test_refuses_system_home_drive_and_jarvis(tmp_path):
    assert fileops.refuse(Path("C:/Windows/System32"))
    assert fileops.refuse(Path("C:/"))
    assert fileops.refuse(Path.home())
    assert fileops.refuse(Path.home() / "Downloads")
    assert fileops.refuse(fileops.JARVIS_ROOT / "data")
    assert fileops.refuse(tmp_path / "x.txt") is None
    assert fileops.refuse(Path.home() / "Downloads", writing_into=True) is None


def test_move_copy_rename_never_overwrite(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir(); dst.mkdir()
    (src / "n.txt").write_text("new"); (dst / "n.txt").write_text("old")
    fileops.copy_files([str(src / "n.txt")], str(dst))
    assert (dst / "n.txt").read_text() == "old" and (dst / "n (2).txt").read_text() == "new"
    fileops.move_files([str(src / "n.txt")], str(dst / "sub"))
    assert not (src / "n.txt").exists() and (dst / "sub" / "n.txt").exists()
    assert "already" in fileops.rename_file(str(dst / "n (2).txt"), "n.txt")
    assert "Renamed" in fileops.rename_file(str(dst / "n (2).txt"), "m.txt")


def test_zip_roundtrip_and_tidy(tmp_path):
    (tmp_path / "pic.jpg").write_text("i"); (tmp_path / "doc.pdf").write_text("d")
    out = fileops.zip_files([str(tmp_path / "*")], str(tmp_path / "all"))
    assert "Zipped 2" in out
    assert "Extracted 2" in fileops.unzip_file(str(tmp_path / "all.zip"), str(tmp_path / "x"))
    fileops.organize_folder(str(tmp_path))
    assert (tmp_path / "Images" / "pic.jpg").exists() and (tmp_path / "Documents" / "doc.pdf").exists()


def test_reminders_fire_and_repeat(tmp_path, monkeypatch):
    monkeypatch.setattr(reminders, "FILE", tmp_path / "r.json")
    monkeypatch.setattr(reminders, "ensure_running", lambda: None)
    fired = []
    monkeypatch.setattr(reminders, "ALERT_SINK", fired.append)
    assert "Reminder set" in reminders.set_reminder((datetime.now() + timedelta(hours=1)).isoformat(), "study")
    assert "passed" in reminders.set_reminder("2020-01-01T10:00", "old")
    reminders.set_timer(seconds=1, label="tea")
    assert "tea" in reminders.list_reminders() and "study" in reminders.list_reminders()
    # make the timer due and a daily one overdue, then run one pass of the loop body
    items = reminders._load()
    for it in items:
        it["due"] = (datetime.now() - timedelta(seconds=2)).isoformat(timespec="seconds") if it["message"] == "tea" else it["due"]
    items.append({"id": "d1", "due": (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds"),
                  "message": "water", "kind": "reminder", "repeat": "daily"})
    reminders._save(items)
    monkeypatch.setattr(reminders.time, "sleep", lambda s: (_ for _ in ()).throw(SystemExit) if s == 1 else None)
    with pytest.raises(SystemExit):
        reminders._loop()
    assert {a["text"] for a in fired} == {"tea", "water"}
    left = reminders.list_reminders()
    assert "tea" not in left and "water" in left and "study" in left   # daily one rescheduled
    assert "Cancelled" in reminders.cancel_reminder("study")


def test_whiteboard_events_and_svg_is_cleaned():
    seen = []
    from jarvis.events import bus
    bus.subscribe(lambda e: seen.append(e) if e["type"] == "board" else None)
    board.whiteboard_open("C++ Pointers")
    board.whiteboard_write("A pointer stores an **address**.", heading="1. Idea")
    bad = ('<svg viewBox="0 0 10 10" onload="alert(1)"><script>alert(1)</script>'
           '<rect width="5" height="5" onclick="x()"/><a href="javascript:x()"><text>t</text></a>'
           '<image href="http://evil/x.png"/></svg>')
    assert "diagram" in board.whiteboard_draw(bad)
    svg = board.BOARD["items"][-1]["svg"]
    assert "script" not in svg and "onload" not in svg and "onclick" not in svg and "javascript" not in svg
    assert "image" not in svg and "<rect" in svg
    assert seen[-1]["op"] == "add" and len(seen[-1]["items"]) == 2 and seen[0]["op"] == "open"
    assert "## 1. Idea" in board.board_markdown()
    board.whiteboard_close()
    assert seen[-1]["open"] is False


def test_webpage_text_extraction():
    title, text = web._page_text("<html><title>Hi &amp; bye</title><script>x=1</script><nav>menu</nav>"
                                 "<p>Hello <b>world</b></p><p>Two</p></html>")
    assert title == "Hi & bye" and "Hello world" in text and "x=1" not in text and "menu" not in text


def test_self_talk_is_dropped_but_real_answers_pass():
    from jarvis.brain.agent import SelfTalkFilter

    def run(chunks):
        f = SelfTalkFilter()
        return "".join(f.feed(c) for c in chunks) + f.flush()
    leaked = ["Okay, references, and this is a quick one. A simple C++ lesson like this I can handle ",
              "myself, so let's go. A reference is another name for a variable."]
    out = run(leaked)
    assert "handle" not in out and "A reference is another name" in out and out.startswith("Okay, references")
    assert run(["This is a teaching request, so I'll put it on the whiteboard. ", "Right, pointers!"]) == "Right, pointers!"
    normal = ["Hmm, so from what I'm seeing, ", "Ramayana is getting a lot of love. ", "This is a great question though."]
    assert run(normal) == "".join(normal)
    assert run(["Volume's at 25 now."]) == "Volume's at 25 now."


def test_self_talk_about_using_a_tool_is_dropped():
    from jarvis.brain.agent import SelfTalkFilter
    f = SelfTalkFilter()
    out = "".join(f.feed(c) for c in ["This is a maths integration, so I'll use the solver rather than do it in my head. ",
                                      "The integral is -x² cos x."]) + f.flush()
    assert out == "The integral is -x² cos x."
