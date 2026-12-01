"""Science tools (exact maths, graphs, molecule parsing) and Ghost Protocol's lockdown flow."""

import pytest


def test_solve_math_is_exact():
    from jarvis.tools.science import solve_math
    assert "[2, 3]" in solve_math("solve", "x^2 - 5x + 6 = 0")
    assert "{x: 6, y: 4}" in solve_math("solve", "x + y = 10; x - y = 2", "x,y")
    assert "= 9" in solve_math("integrate", "x^2", "x", "0,3")
    assert "= 1" in solve_math("limit", "sin(x)/x", "x", "0")
    assert "x**4/24" in solve_math("series", "cos(x)", "x", "0", 6)
    assert "Determinant: 5" in solve_math("matrix", "[[2,1],[1,3]]")
    assert "Couldn't" in solve_math("simplify", "((")


def test_plot_grid_surface_and_curve():
    from jarvis.tools.science import _grid
    g = _grid("sin(x)*cos(y)", "-pi,pi", "-pi,pi")
    assert g["kind"] == "surface" and len(g["z"]) == g["n"] ** 2 and g["zmax"] <= 1.0001
    c = _grid("y = 1/x", "-2,2", "-1,1")
    assert c["kind"] == "curve" and len(c["x"]) == 400
    with pytest.raises(ValueError):
        _grid("x + t", "-1,1", "-1,1")


SDF = """caffeine
  test

  3  2  0     0  0  0  0  0  0999 V2000
    0.4700    2.5688    0.0006 O   0  0  0  0  0  0  0  0  0  0  0  0
   -1.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0
   -2.0000    1.0000    0.5000 H   0  0  0  0  0  0  0  0  0  0  0  0
  1  2  2  0  0  0  0
  2  3  1  0  0  0  0
M  END
"""


def test_sdf_parsing():
    from jarvis.tools.science import parse_sdf
    atoms, bonds = parse_sdf(SDF)
    assert atoms[0] == ["O", 0.47, 2.5688, 0.0006] and atoms[2][0] == "H"
    assert bonds == [[0, 1, 2], [1, 2, 1]]


def test_ghost_protocol_flow(monkeypatch, tmp_path):
    from jarvis import ghost
    from jarvis.events import bus
    from jarvis.tools.registry import Tier, get_tool
    monkeypatch.setattr(ghost, "GHOST_DIR", tmp_path)
    # nothing invasive in tests: only the evidence step (with a fake camera) and the phone alert
    monkeypatch.setattr(ghost, "settings", lambda: {**ghost.DEFAULTS, "hide_windows": False, "clear_clipboard": False,
                                                     "sentry": False, "lock_after_seconds": 0})
    monkeypatch.setattr(ghost, "_camera_photo", lambda p: (p.write_bytes(b"jpg"), b"thumb")[1])
    monkeypatch.setattr(ghost, "_screenshot", lambda p: p.write_bytes(b"png"))
    monkeypatch.setattr(ghost.time, "sleep", lambda s: None)
    seen = []
    bus.subscribe(lambda e: seen.append(e) if e["type"] in ("ghost", "ghost_step", "alert", "ghost_capture") else None)
    p = ghost.GhostProtocol()
    assert "engaged" in p.engage("test") and p.active
    p._run_steps(ghost.settings())   # run the steps inline (engage also starts them in a thread)
    types = [e["type"] for e in seen]
    assert types[0] == "ghost" and seen[0]["active"] and "capture" in seen[0]["steps"]
    assert any(e["type"] == "ghost_step" and e["step"] == "capture" and e["ok"] for e in seen)
    assert "alert" in types and "ghost_capture" in types
    assert (p.folder / "camera.jpg").exists() and (p.folder / "screen.png").exists()
    assert "already active" in p.engage()
    assert "disengaged" in p.disengage() and not p.active
    assert seen[-1] == {"type": "ghost", "active": False} or seen[-1]["type"] == "ghost"
    assert (tmp_path / "log.txt").read_text(encoding="utf-8").count("engaged") >= 1
    # engaging is instant; standing down needs the owner's yes
    t = get_tool("ghost_protocol")
    assert t.tier_for({"action": "engage"}) == Tier.SAFE and t.tier_for({"action": "disengage"}) == Tier.CONFIRM
