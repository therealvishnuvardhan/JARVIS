"""File management: delete (to the Recycle Bin), move, copy, rename, new folders, zip/unzip, sizes, tidy-ups.

Deleting always goes to the Recycle Bin, so it can be undone. System folders, whole drives, the user's home
folder and JARVIS's own files are refused outright."""

from __future__ import annotations

import glob
import os
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from jarvis.tools.files import _fmt_size
from jarvis.tools.registry import Tier, tool

JARVIS_ROOT = Path(__file__).resolve().parents[2]
SYSTEM_DIRS = [Path(os.environ.get(v, d)) for v, d in (("SystemRoot", r"C:\Windows"),
                                                      ("ProgramFiles", r"C:\Program Files"),
                                                      ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                                                      ("ProgramData", r"C:\ProgramData"))]
HOME = Path.home()
NEVER_ITSELF = {HOME, *(HOME / d for d in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music",
                                            "AppData", "OneDrive"))}

TYPE_FOLDERS = {
    "Images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".heic", ".ico"},
    "Videos": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv"},
    "Music": {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg"},
    "Documents": {".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".odt", ".ppt", ".pptx", ".xls", ".xlsx", ".csv"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "Installers": {".exe", ".msi"},
    "Code": {".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".json", ".cpp", ".c", ".h", ".java", ".ipynb"},
}


def _p(path: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))


def expand(paths: list[str] | str) -> list[Path]:
    """Paths, with wildcards ("~/Downloads/*.png") expanded. Missing files are dropped."""
    out: list[Path] = []
    for raw in [paths] if isinstance(paths, str) else paths:
        p = str(_p(raw))
        hits = glob.glob(p) if any(c in p for c in "*?[") else [p]
        out += [Path(h) for h in hits if os.path.exists(h)]
    seen: set[Path] = set()
    return [p for p in out if not (p.resolve() in seen or seen.add(p.resolve()))]


def refuse(path: Path, *, writing_into: bool = False) -> str | None:
    """Why this path must not be deleted/moved (None if it's fine)."""
    try:
        p = path.resolve()
    except OSError:
        return f"{path} can't be read"
    if p.parent == p:
        return f"{p} is a whole drive"
    if p == JARVIS_ROOT or JARVIS_ROOT in p.parents:
        return f"{p} is part of JARVIS itself"
    for s in SYSTEM_DIRS:
        if p == s or s in p.parents:
            return f"{p} is a Windows system folder"
    if not writing_into and p in {q.resolve() for q in NEVER_ITSELF if q.exists()}:
        return f"{p} is one of your main folders"
    temp = (HOME / "AppData" / "Local" / "Temp").resolve()
    if not writing_into and (HOME / "AppData").resolve() in p.parents and temp not in p.parents:
        return f"{p} is inside AppData (app settings)"
    return None


def _describe(paths: list[Path], limit: int = 4) -> str:
    if not paths:
        return "nothing (no matching files)"
    names = ", ".join(p.name + ("/" if p.is_dir() else "") for p in paths[:limit])
    more = f" and {len(paths) - limit} more" if len(paths) > limit else ""
    where = {str(p.parent) for p in paths}
    loc = f" in {next(iter(where))}" if len(where) == 1 else ""
    return f"{len(paths)} item{'s' * (len(paths) != 1)} ({names}{more}){loc}"


def _recycle(path: Path) -> None:
    from win32com.shell import shell, shellcon
    flags = shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI
    code, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, str(path.resolve()), None, flags, None, None))
    if code or aborted:
        raise OSError(f"Windows couldn't recycle it (code {code})")


# ---------------------------------------------------------------------------------------------------- delete

@tool(tier=Tier.CONFIRM, confirm=lambda a: f"Move {_describe(expand(a.get('paths', [])))} to the Recycle Bin")
def delete_files(paths: list[str]) -> str:
    """Delete files or folders by moving them to the Recycle Bin (the user can restore them). Use full paths;
    wildcards work, e.g. "C:/Users/me/Downloads/*.tmp". Find the exact files first with find_files/list_folder.

    Args:
        paths: Files/folders to delete. Wildcards allowed.
    """
    items = expand(paths)
    if not items:
        return "No matching files found, so nothing was deleted."
    done, skipped = [], []
    for p in items:
        why = refuse(p)
        if why:
            skipped.append(f"{p.name}: refused ({why})")
            continue
        try:
            _recycle(p)
            done.append(p.name)
        except Exception as e:
            skipped.append(f"{p.name}: {e}")
    msg = f"Moved {len(done)} item(s) to the Recycle Bin: {', '.join(done[:10])}{' ...' if len(done) > 10 else ''}."
    return msg + ("\nNot deleted:\n" + "\n".join(skipped) if skipped else "")


@tool(tier=Tier.CONFIRM, confirm="Empty the Recycle Bin (this permanently deletes everything in it; it can't be undone)")
def empty_recycle_bin() -> str:
    """Permanently delete everything in the Recycle Bin. Only when the user explicitly asks to empty it."""
    from win32com.shell import shell, shellcon
    try:
        shell.SHEmptyRecycleBin(None, None, shellcon.SHERB_NOCONFIRMATION | shellcon.SHERB_NOPROGRESSUI
                                | shellcon.SHERB_NOSOUND)
    except Exception as e:
        if "empty" not in str(e).lower() and getattr(e, "hresult", 0) != -2147418113:
            return f"Couldn't empty the Recycle Bin: {e}"
    return "The Recycle Bin is empty."


# ---------------------------------------------------------------------------------------------------- move / copy

def _dest_for(src: Path, dest: Path) -> Path:
    return dest / src.name if dest.is_dir() else dest


@tool(tier=Tier.CONFIRM,
      confirm=lambda a: f"Move {_describe(expand(a.get('paths', [])))} to {a.get('destination')}")
def move_files(paths: list[str], destination: str) -> str:
    """Move files or folders into another folder (created if needed). Never overwrites: existing names are kept
    and the new copy gets " (2)" added.

    Args:
        paths: Files/folders to move. Wildcards allowed.
        destination: Target folder.
    """
    return _transfer(paths, destination, move=True)


@tool()
def copy_files(paths: list[str], destination: str) -> str:
    """Copy files or folders into another folder (created if needed). Never overwrites existing files.

    Args:
        paths: Files/folders to copy. Wildcards allowed.
        destination: Target folder.
    """
    return _transfer(paths, destination, move=False)


def _free_name(target: Path) -> Path:
    if not target.exists():
        return target
    for i in range(2, 1000):
        t = target.with_name(f"{target.stem} ({i}){target.suffix}")
        if not t.exists():
            return t
    raise OSError("too many files with that name")


def _transfer(paths: list[str], destination: str, move: bool) -> str:
    items = expand(paths)
    if not items:
        return "No matching files found."
    dest = _p(destination)
    why = refuse(dest, writing_into=True)
    if why:
        return f"Can't put files there: {why}."
    dest.mkdir(parents=True, exist_ok=True)
    done, skipped = [], []
    for p in items:
        why = refuse(p) if move else None
        if why:
            skipped.append(f"{p.name}: refused ({why})")
            continue
        try:
            target = _free_name(dest / p.name)
            if move:
                shutil.move(str(p), str(target))
            elif p.is_dir():
                shutil.copytree(p, target)
            else:
                shutil.copy2(p, target)
            done.append(target.name)
        except Exception as e:
            skipped.append(f"{p.name}: {e}")
    verb = "Moved" if move else "Copied"
    msg = f"{verb} {len(done)} item(s) to {dest}: {', '.join(done[:10])}{' ...' if len(done) > 10 else ''}."
    return msg + ("\nProblems:\n" + "\n".join(skipped) if skipped else "")


@tool()
def rename_file(path: str, new_name: str) -> str:
    """Rename a file or folder (in the same place). Refuses if the new name is taken.

    Args:
        path: The file or folder.
        new_name: New name, e.g. "notes-final.pdf" (keep the extension for files).
    """
    p = _p(path)
    if not p.exists():
        return f"'{path}' doesn't exist."
    why = refuse(p)
    if why:
        return f"Not renaming it: {why}."
    if any(c in new_name for c in '\\/:*?"<>|'):
        return "A file name can't contain \\ / : * ? \" < > |"
    target = p.with_name(new_name)
    if target.exists():
        return f"There's already something called {new_name} there."
    p.rename(target)
    return f"Renamed to {target}."


@tool()
def create_folder(path: str) -> str:
    """Create a folder (and any missing parent folders).

    Args:
        path: Folder to create, e.g. "~/Documents/College/Sem 5".
    """
    p = _p(path)
    why = refuse(p, writing_into=True)
    if why:
        return f"Can't create it there: {why}."
    existed = p.exists()
    p.mkdir(parents=True, exist_ok=True)
    return f"{'Already there' if existed else 'Created'}: {p}"


# ---------------------------------------------------------------------------------------------------- archives

@tool()
def zip_files(paths: list[str], zip_path: str) -> str:
    """Compress files/folders into a .zip.

    Args:
        paths: What to zip. Wildcards allowed.
        zip_path: The .zip file to create.
    """
    items = expand(paths)
    if not items:
        return "No matching files found."
    out = _free_name(_p(zip_path).with_suffix(".zip"))
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in items:
            if p.is_dir():
                for f in p.rglob("*"):
                    if f.is_file():
                        z.write(f, Path(p.name) / f.relative_to(p)); n += 1
            else:
                z.write(p, p.name); n += 1
    return f"Zipped {n} file(s) into {out} ({_fmt_size(out.stat().st_size)})."


@tool()
def unzip_file(zip_path: str, destination: str = "") -> str:
    """Extract a .zip archive.

    Args:
        zip_path: The .zip file.
        destination: Folder to extract into (default: a new folder named after the zip, next to it).
    """
    z = _p(zip_path)
    if not z.is_file():
        return f"'{zip_path}' isn't a file."
    dest = _p(destination) if destination else _free_name(z.with_suffix(""))
    why = refuse(dest, writing_into=True)
    if why:
        return f"Can't extract there: {why}."
    with zipfile.ZipFile(z) as f:
        bad = [m for m in f.namelist() if Path(m).is_absolute() or ".." in Path(m).parts]
        if bad:
            return "This zip has unsafe paths in it (it tries to write outside its folder); not extracting."
        f.extractall(dest)
        n = len(f.namelist())
    return f"Extracted {n} item(s) into {dest}."


# ---------------------------------------------------------------------------------------------------- info

@tool()
def file_info(path: str) -> str:
    """Details about a file or folder: size (folders: total), dates, and for folders how many files.

    Args:
        path: The file or folder.
    """
    p = _p(path)
    if not p.exists():
        return f"'{path}' doesn't exist."
    st = p.stat()
    lines = [str(p.resolve()), f"Modified {datetime.fromtimestamp(st.st_mtime):%d %b %Y %H:%M}",
             f"Created {datetime.fromtimestamp(st.st_ctime):%d %b %Y %H:%M}"]
    if p.is_dir():
        size, files = 0, 0
        for root, _, names in os.walk(p):
            for n in names:
                try:
                    size += os.path.getsize(os.path.join(root, n)); files += 1
                except OSError:
                    pass
        lines.insert(1, f"Folder: {files} files, {_fmt_size(size)} in total")
    else:
        lines.insert(1, f"File: {_fmt_size(st.st_size)}")
    return "\n".join(lines)


@tool()
def biggest_files(folder: str, count: int = 15) -> str:
    """The largest files inside a folder (including subfolders): useful for freeing up space.

    Args:
        folder: Folder to scan, e.g. "~/Downloads" or "D:/".
        count: How many to list.
    """
    root = _p(folder)
    if not root.is_dir():
        return f"'{folder}' isn't a folder."
    found: list[tuple[int, str]] = []
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d.lower() not in ("$recycle.bin", "system volume information")]
        for n in names:
            f = os.path.join(dirpath, n)
            try:
                found.append((os.path.getsize(f), f))
            except OSError:
                pass
    found.sort(reverse=True)
    return "\n".join(f"{_fmt_size(s):>9}  {f}" for s, f in found[:count]) or "No files."


def _plan_tidy(folder: Path) -> dict[str, list[Path]]:
    plan: dict[str, list[Path]] = {}
    for f in folder.iterdir():
        if f.is_file():
            kind = next((k for k, exts in TYPE_FOLDERS.items() if f.suffix.lower() in exts), None)
            if kind:
                plan.setdefault(kind, []).append(f)
    return plan


@tool(tier=Tier.CONFIRM, confirm=lambda a: "Tidy " + str(_p(a.get("folder", ""))) + ": move " + ", ".join(
    f"{len(v)} into {k}" for k, v in _plan_tidy(_p(a.get("folder", ""))).items()))
def organize_folder(folder: str) -> str:
    """Tidy a messy folder (like Downloads): move loose files into subfolders by type: Images, Videos, Music,
    Documents, Archives, Installers, Code. Nothing is deleted.

    Args:
        folder: The folder to tidy.
    """
    root = _p(folder)
    if not root.is_dir():
        return f"'{folder}' isn't a folder."
    plan = _plan_tidy(root)
    if not plan:
        return "Nothing to tidy: no loose files of known types."
    for kind, files in plan.items():
        (root / kind).mkdir(exist_ok=True)
        for f in files:
            shutil.move(str(f), str(_free_name(root / kind / f.name)))
    return "Tidied: " + ", ".join(f"{len(v)} file(s) into {k}" for k, v in plan.items()) + "."


@tool()
def write_text_file(path: str, content: str, append: bool = False) -> str:
    """Save plain text to a file anywhere the user asks (notes, a list, a snippet). For code projects use
    write_file/edit_file instead; for formatted documents use create_document.

    Args:
        path: File to write, e.g. "~/Desktop/shopping.txt".
        content: The text.
        append: Add to the end instead of replacing the file.
    """
    p = _p(path)
    why = refuse(p.parent, writing_into=True) or (refuse(p) if p.exists() and not append else None)
    if why:
        return f"Not writing there: {why}."
    if p.exists() and not append:
        p = _free_name(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a" if append else "w", encoding="utf-8") as f:
        f.write(content if not append else ("\n" + content))
    return f"{'Added to' if append else 'Saved'} {p}."
