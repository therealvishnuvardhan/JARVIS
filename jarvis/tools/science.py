"""Science: exact maths (sympy), 3D molecules from PubChem, 3D graphs of equations, a hand-driven physics sandbox.
Molecules, graphs and the sandbox show up in Stark mode, where the user handles them in the air."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from typing import Literal

from jarvis.config import DATA_DIR
from jarvis.events import bus
from jarvis.tools.registry import tool

MOL_CACHE = DATA_DIR / "molecules"
PUBCHEM = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound"


def _stark_show(mode: str) -> str:
    """Switch Stark mode to this view (starting the camera if needed). Works without a camera too:
    the HUD then shows the view with mouse controls."""
    from jarvis import stark
    if stark.ENGINE.on:
        stark.ENGINE.set_mode(mode)
        return ""
    res = stark.ENGINE.start(mode)
    if res in ("on", "already on"):
        return ""
    stark.ENGINE.mode = mode
    bus.emit("stark_state", on=True, mode=mode, camera=False)
    return " (Camera unavailable, so use the mouse: drag to rotate, scroll to zoom.)"


# ---------------------------------------------------------------------------------------------- maths

@tool()
def solve_math(operation: Literal["solve", "simplify", "differentiate", "integrate", "limit", "series", "evaluate",
                                  "factor", "expand", "matrix"],
               expression: str, variable: str = "x", point: str = "", order: int = 1) -> str:
    """Exact symbolic maths with sympy, so answers are right rather than guessed: solve equations (and systems:
    separate with ';'), simplify, differentiate (order n), integrate (definite: point="a,b"), limits
    (point="0" or "oo"), Taylor series (point=centre, order=terms), evaluate numerically, factor, expand, and
    matrix work (expression like "[[1,2],[3,4]]": determinant, inverse, eigenvalues).

    Args:
        operation: What to do.
        expression: e.g. "x**2 - 5*x + 6 = 0", "sin(x)*exp(x)", "x + y = 10; x - y = 2".
        variable: Variable(s), comma-separated for systems, e.g. "x,y".
        point: Limit point, integration bounds "a,b", series centre, or a value to substitute for evaluate.
        order: Derivative order or number of series terms.
    """
    import sympy as sp
    from sympy.parsing.sympy_parser import (convert_xor, implicit_multiplication_application, parse_expr,
                                            standard_transformations)
    tr = standard_transformations + (implicit_multiplication_application, convert_xor)
    names = [v.strip() for v in variable.split(",") if v.strip()] or ["x"]
    syms = sp.symbols(names)
    syms = syms if isinstance(syms, (list, tuple)) else (syms,)
    local = {n: s for n, s in zip(names, syms)}
    local.update({"e": sp.E, "pi": sp.pi, "i": sp.I, "oo": sp.oo, "inf": sp.oo})

    def P(s: str):
        s = s.strip()
        if "=" in s and "==" not in s:
            lhs, rhs = s.split("=", 1)
            return sp.Eq(parse_expr(lhs, local_dict=local, transformations=tr),
                         parse_expr(rhs, local_dict=local, transformations=tr))
        return parse_expr(s, local_dict=local, transformations=tr)
    try:
        x = syms[0]
        if operation == "matrix":
            M = sp.Matrix(json.loads(expression))
            out = [f"Matrix {M.tolist()}", f"Determinant: {M.det()}"]
            if M.is_square and M.det() != 0:
                out.append(f"Inverse: {M.inv().tolist()}")
            if M.is_square:
                out.append(f"Eigenvalues: {M.eigenvals()}")
            out.append(f"Rank: {M.rank()}")
            return "\n".join(out)
        if operation == "solve":
            eqs = [P(e) for e in expression.split(";") if e.strip()]
            sol = sp.solve(eqs if len(eqs) > 1 else eqs[0], list(syms) if len(eqs) > 1 else x, dict=False)
            num = ""
            try:
                vals = sol if isinstance(sol, list) else [sol]
                num = "  ≈ " + ", ".join(str(sp.N(v, 6)) for v in vals if not isinstance(v, (dict, tuple)))
            except Exception:
                pass
            return f"Solution: {sol}{num if num.strip(' ≈') else ''}"
        e = P(expression)
        if operation == "simplify":
            return f"{sp.simplify(e)}"
        if operation == "factor":
            return f"{sp.factor(e)}"
        if operation == "expand":
            return f"{sp.expand(e)}"
        if operation == "differentiate":
            d = sp.diff(e, x, order)
            return f"d{'^' + str(order) if order > 1 else ''}/d{x}{'^' + str(order) if order > 1 else ''} = {sp.simplify(d)}"
        if operation == "integrate":
            if point:
                a, b = (P(p) for p in point.split(","))
                v = sp.integrate(e, (x, a, b))
                return f"∫ from {a} to {b} = {v}  ≈ {sp.N(v, 8)}"
            return f"∫ {e} d{x} = {sp.integrate(e, x)} + C"
        if operation == "limit":
            p = P(point or "0")
            return f"lim {x}→{p} = {sp.limit(e, x, p)}"
        if operation == "series":
            p = P(point or "0")
            return f"{sp.series(e, x, p, max(order, 2) + 1)}"
        if operation == "evaluate":
            if point:
                e = e.subs(x, P(point))
            return f"{sp.N(e, 12)}"
    except Exception as ex:
        return f"Couldn't do that: {type(ex).__name__}: {ex}. Check the expression (use * for multiply, ** for powers)."
    return "Unknown operation."


# ---------------------------------------------------------------------------------------------- 3D graphs

def _grid(expression: str, x_range: str, y_range: str, n: int = 72) -> dict:
    import numpy as np
    import sympy as sp
    from sympy.parsing.sympy_parser import (convert_xor, implicit_multiplication_application, parse_expr,
                                            standard_transformations)
    x, y = sp.symbols("x y")
    expr = expression.split("=", 1)[1] if re.match(r"^\s*[zy]\s*=", expression) else expression
    e = parse_expr(expr, local_dict={"x": x, "y": y, "e": sp.E, "pi": sp.pi},
                   transformations=standard_transformations + (implicit_multiplication_application, convert_xor))
    if e.free_symbols - {x, y}:
        raise ValueError(f"only x and y are allowed (found {', '.join(map(str, e.free_symbols - {x, y}))})")
    x0, x1 = (float(sp.sympify(v)) for v in x_range.split(","))
    y0, y1 = (float(sp.sympify(v)) for v in y_range.split(","))
    f = sp.lambdify((x, y), e, "numpy")
    if y not in e.free_symbols:   # y = f(x): a curve
        xs = np.linspace(x0, x1, 400)
        with np.errstate(all="ignore"):
            ys = np.broadcast_to(np.asarray(f(xs, 0), dtype=float), xs.shape)
        ok = np.isfinite(ys)
        return {"kind": "curve", "x": [round(v, 4) for v in xs.tolist()],
                "z": [round(v, 4) if o else None for v, o in zip(ys.tolist(), ok.tolist())]}
    xs, ys = np.linspace(x0, x1, n), np.linspace(y0, y1, n)
    X, Y = np.meshgrid(xs, ys)
    with np.errstate(all="ignore"):
        Z = np.broadcast_to(np.asarray(f(X, Y), dtype=float), X.shape).copy()
    finite = Z[np.isfinite(Z)]
    if finite.size == 0:
        raise ValueError("the function isn't defined anywhere in that range")
    lo, hi = np.percentile(finite, 1), np.percentile(finite, 99)   # tame poles so the shape stays visible
    Z = np.clip(np.nan_to_num(Z, nan=lo, posinf=hi, neginf=lo), lo, hi)
    return {"kind": "surface", "n": n, "x": [x0, x1], "y": [y0, y1], "z": [round(v, 4) for v in Z.ravel().tolist()],
            "zmin": float(lo), "zmax": float(hi)}


@tool()
def plot_3d(expression: str, x_range: str = "-5,5", y_range: str = "-5,5") -> str:
    """Show a maths function as a 3D hologram in Stark mode, to explore with the hands (rotate, zoom).
    z = f(x, y) gives a surface (e.g. "sin(x)*cos(y)", "x^2 - y^2" saddle, "exp(-(x^2+y^2))");
    y = f(x) gives a glowing curve (e.g. "y = sin(x)/x").

    Args:
        expression: The function, using x and y.
        x_range: "min,max" for x (pi allowed, e.g. "-2*pi,2*pi").
        y_range: "min,max" for y.
    """
    try:
        g = _grid(expression, x_range, y_range)
    except Exception as e:
        return f"Couldn't plot that: {e}"
    bus.emit("surface", expression=expression, **g)
    note = _stark_show("graph")
    if g["kind"] == "curve":
        return f"Plotted the curve {expression} for x in [{x_range}].{note}"
    return (f"Plotted z = {expression} over x∈[{x_range}], y∈[{y_range}]; z goes from {g['zmin']:.3g} to "
            f"{g['zmax']:.3g}.{note} Fist to rotate, pinch both hands to zoom.")


# ---------------------------------------------------------------------------------------------- molecules

def _get(url: str, timeout: float = 15) -> bytes:
    import ssl
    try:   # verify certificates with Windows' own store (Python's bundle rejects some valid chains, e.g. PubChem)
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": "JARVIS-desktop-assistant"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read()


def parse_sdf(sdf: str) -> tuple[list, list]:
    lines = sdf.splitlines()
    counts = lines[3]
    na, nb = int(counts[0:3]), int(counts[3:6])
    atoms = []
    for ln in lines[4:4 + na]:
        x, y, z, el = float(ln[0:10]), float(ln[10:20]), float(ln[20:30]), ln[31:34].strip()
        atoms.append([el, round(x, 4), round(y, 4), round(z, 4)])
    bonds = []
    for ln in lines[4 + na:4 + na + nb]:
        a, b, order = int(ln[0:3]), int(ln[3:6]), int(ln[6:9])
        bonds.append([a - 1, b - 1, order])
    return atoms, bonds


def fetch_molecule(name: str) -> dict:
    MOL_CACHE.mkdir(parents=True, exist_ok=True)
    key = re.sub(r"[^\w-]+", "_", name.lower()).strip("_")[:60]
    cached = MOL_CACHE / f"{key}.json"
    if cached.exists():
        return json.loads(cached.read_text(encoding="utf-8"))
    q = urllib.parse.quote(name)
    flat = False
    try:
        sdf = _get(f"{PUBCHEM}/name/{q}/SDF?record_type=3d").decode()
    except Exception:
        sdf = _get(f"{PUBCHEM}/name/{q}/SDF").decode()   # some (big/ionic) compounds have only a 2D record
        flat = True
    atoms, bonds = parse_sdf(sdf)
    props = {}
    try:
        p = json.loads(_get(f"{PUBCHEM}/name/{q}/property/MolecularFormula,MolecularWeight,IUPACName,CanonicalSMILES/JSON"))
        props = p["PropertyTable"]["Properties"][0]
    except Exception:
        pass
    mol = {"name": name, "formula": props.get("MolecularFormula", ""), "weight": props.get("MolecularWeight", ""),
           "iupac": props.get("IUPACName", ""), "smiles": props.get("CanonicalSMILES") or props.get("SMILES", ""),
           "atoms": atoms, "bonds": bonds, "flat": flat}
    cached.write_text(json.dumps(mol), encoding="utf-8")
    return mol


@tool()
def molecule_3d(name: str) -> str:
    """Show a real molecule in 3D in Stark mode (structure from PubChem): ball-and-stick with element colours.
    The user can rotate it (fist), zoom (pinch both hands), split it apart into atoms (open both palms and pull
    them apart), point at an atom to see what it is, and change the lighting. Works for common names
    ("caffeine", "benzene", "glucose", "aspirin", "DNA base adenine", "ethanol", "methane").

    Args:
        name: Compound name (English) or formula-ish name PubChem knows.
    """
    try:
        mol = fetch_molecule(name)
    except Exception as e:
        return f"I couldn't find '{name}' on PubChem ({e}). Try its common or IUPAC name."
    if len(mol["atoms"]) > 400:
        return f"{name} has {len(mol['atoms'])} atoms; too big to display nicely (proteins need a different viewer)."
    bus.emit("molecule", **mol)
    note = _stark_show("molecule")
    from collections import Counter
    counts = Counter(a[0] for a in mol["atoms"])
    flat = " (PubChem only has a flat 2D layout for this one.)" if mol.get("flat") else ""
    return (f"{name}: {mol['formula']}, {mol['weight']} g/mol, {len(mol['atoms'])} atoms "
            f"({', '.join(f'{k}{v}' for k, v in counts.most_common())}), {len(mol['bonds'])} bonds. "
            f"IUPAC: {mol['iupac']}.{flat}{note} Gestures: fist = rotate, pinch both hands = zoom, spread both open "
            f"palms apart = split into atoms, point a finger at an atom = identify it, thumbs-down = rejoin.")


# ---------------------------------------------------------------------------------------------- physics sandbox

@tool()
def physics_sandbox(preset: Literal["playground", "orbits", "zero_g", "pendulums", "collisions"] = "playground") -> str:
    """A physics sandbox in Stark mode, driven by the hands: playground (balls under gravity: pinch to spawn or
    grab and throw, open palm pushes, fist is a gravity well), orbits (planets around a star; your fist is a
    second massive body, pinch-and-flick launches planets), zero_g, pendulums (swing and push them), collisions
    (elastic collisions with momentum readouts). Great for explaining mechanics.

    Args:
        preset: Which setup.
    """
    bus.emit("physics", preset=preset)
    note = _stark_show("physics")
    tips = {"playground": "Pinch to spawn or grab a ball and throw it, open palm pushes, fist pulls like gravity.",
            "orbits": "Pinch and flick to launch planets; your fist is a black hole.",
            "zero_g": "No gravity: flick balls around with your hands.",
            "pendulums": "Push the pendulums with your palm and watch the energy swap.",
            "collisions": "Throw balls into each other; momentum and energy are shown live."}
    return f"Physics sandbox: {preset}.{note} {tips[preset]} Thumbs-up toggles gravity, thumbs-down resets."
