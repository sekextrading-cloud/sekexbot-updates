"""SekexBot for Windows - installs an update over this folder. Standard library only (it may be replacing the libraries).

    python desktop/updater.py SekexBot_Android_vX.Y.Z.zip     the PHONE release: the same zip the phone installs.
                                                              Its files replace the app's files here (server.py, autobot,
                                                              web ...); the Windows layer (desktop/, runtime/, SekexBot.exe)
                                                              stays. Missing Python libraries are added with pip.
    python desktop/updater.py SekexBot_Windows_vX.Y.Z.zip     a Windows package (new Windows layer and/or libraries)
    python desktop/updater.py --repair                        re-check the libraries and restart

Always kept: data/ (settings, learning memory, journal), .env (keys), runtime/python (the portable Python), .run/.
Steps: check + unpack -> save the current version for rollback -> stop SekexBot -> swap the files -> add libraries if
the new version needs them -> start SekexBot again (trading resumes by itself if it was on). If the swap fails the saved
version is put back. Progress lines go to .run/update_progress.log ("<unix time>|<message>"); the dashboard shows them."""
import hashlib
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common as C  # noqa: E402

AND = "SekexBot_Android"
LAYER = "SekexBot_Windows_Layer"
LAYER_ITEMS = ("desktop", "SekexBot.exe", "sekex.cmd", "README_WINDOWS.md", "sekexbot-setup.conf.example", "assets")
KEEP = {"data", "data_sim", ".env", ".run"}                       # never replaced
WINDOWS_ONLY = {"desktop", "runtime", "SekexBot.exe", "sekex.cmd", "README_WINDOWS.md", "sekexbot-setup.conf.example"}
STAGE = C.RUN / "update_stage"
REL = C.RUN / "releases"
PROG = C.RUN / "update_progress.log"
SP = C.APP / "runtime" / "site-packages"


def prog(msg):
    print(msg, flush=True)
    with open(PROG, "a", encoding="utf-8") as f:
        f.write(f"{int(time.time())}|{msg}\n")


def _safe_names(z):
    for n in z.namelist():
        parts = n.replace("\\", "/").split("/")
        if n.startswith(("/", "\\")) or ".." in parts or ":" in n:
            raise SystemExit("That zip has unsafe file paths - not installing it.")
    return z.namelist()


def unpack(zpath: Path):
    """-> ("android" | "windows", unpacked package folder)"""
    shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir(parents=True)
    with zipfile.ZipFile(zpath) as z:
        names = _safe_names(z)
        if f"{AND}/VERSION" in names and f"{AND}/server.py" in names:
            kind, top = "android", AND
        elif f"{C.PKG}/VERSION" in names and f"{C.PKG}/desktop/updater.py" in names:
            kind, top = "windows", C.PKG
        elif f"{LAYER}/desktop/updater.py" in names and f"{LAYER}/desktop/SHELL_VERSION" in names:
            kind, top = "layer", LAYER
        else:
            raise SystemExit("That zip isn't a SekexBot release (SekexBot_Android, SekexBot_Windows or SekexBot_Windows_Layer zip).")
        z.extractall(STAGE)
    return kind, STAGE / top


# ------------------------------------------------------------------ rollback copies
def app_items():
    """Top-level names that belong to the phone release (everything except data, keys and the Windows layer)."""
    out = []
    for p in C.APP.iterdir():
        n = p.name
        if n in KEEP or n in WINDOWS_ONLY or n.startswith(".env") and n != ".env.example" or n.endswith((".zip", ".conf", ".log")) \
                or n in ("SekexBot_data", "__pycache__") or n.endswith(".old"):
            continue
        out.append(n)
    return out


def snapshot(cur: str):
    """Save the installed phone-code version as SekexBot_Android_v<cur>.zip (what the dashboard's rollback list offers).
    Never data, keys, the Windows layer or the libraries."""
    REL.mkdir(parents=True, exist_ok=True)
    dest = REL / f"{AND}_v{cur}.zip"
    tmp = dest.with_suffix(".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in app_items():
            if n == "docs":                         # old release-notes PDFs: not needed to run, keeps the copy small
                continue
            p = C.APP / n
            if p.is_dir():
                for root, dirs, files in os.walk(p):
                    dirs[:] = [d for d in dirs if d != "__pycache__"]
                    for f in files:
                        full = Path(root) / f
                        z.write(full, f"{AND}/{full.relative_to(C.APP).as_posix()}")
            else:
                z.write(p, f"{AND}/{n}")
        if "install.sh" not in z.namelist() and f"{AND}/install.sh" not in z.namelist():
            z.writestr(f"{AND}/install.sh", "# placeholder so the phone-format checks accept this saved copy\n")
    os.replace(tmp, dest)
    for old in sorted(REL.glob(f"{AND}_v*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[3:]:
        old.unlink(missing_ok=True)
    return dest


# ------------------------------------------------------------------ stop / start
def stop_app() -> bool:
    """Ask the tray app to stop the bot (without turning the auto-trader off) and wait until files are free."""
    was = C.app_running() or C.server_running()
    if C.app_running():
        (C.RUN / "quit_for_update").write_text("1")
        for _ in range(40):
            if not C.app_running():
                break
            time.sleep(0.5)
        if C.app_running():
            C.kill_pid(C.read_pid("app.pid"))
    if C.server_running():
        C.kill_pid(C.read_pid("server.pid"))
    (C.RUN / "quit_for_update").unlink(missing_ok=True)
    time.sleep(1.5)
    return was


def start_app():
    pyw = C.PYW if C.PYW.exists() else Path(sys.executable)
    subprocess.Popen([str(pyw), "-X", "utf8", str(C.APP / "desktop" / "sekexbot_app.pyw"), "--background"],
                     cwd=str(C.APP), env=C.py_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=C.DETACHED | C.NO_WINDOW, close_fds=True)


def _retry(fn, *a):
    for i in range(12):                  # antivirus / indexers can hold a file for a moment
        try:
            return fn(*a)
        except PermissionError:
            if i == 11:
                raise
            time.sleep(1)


NO_WALK = {".run", "runtime", "data", "data_sim", "SekexBot_files", ".git", "node_modules"}


def _clear_caches():
    """Remove old compiled Python files from the code folders only. Never walks .run (the app window's browser
    profile lives there and can hold files Windows can't read), data or the libraries, and never fails the update."""
    def walk(top):
        for root, dirs, files in os.walk(top, onerror=lambda e: None):
            dirs[:] = [d for d in dirs if d not in NO_WALK]
            if os.path.basename(root) == "__pycache__":
                shutil.rmtree(root, ignore_errors=True)
                dirs[:] = []
    try:
        for p in C.APP.iterdir():
            if p.is_dir() and p.name not in NO_WALK and not p.name.endswith(".old"):
                walk(p)
    except OSError:
        pass
    shutil.rmtree(C.RUN / "pyc", ignore_errors=True)


# ------------------------------------------------------------------ installing
def swap_android(new: Path):
    for item in sorted(new.iterdir()):
        name = item.name
        if name in KEEP or name in WINDOWS_ONLY:
            if name == "data_sim" and not (C.APP / name).exists():
                _retry(shutil.copytree, item, C.APP / name)
            continue
        dst = C.APP / name
        if item.is_dir():
            if dst.exists():
                _retry(shutil.rmtree, dst)
            _retry(shutil.copytree, item, dst)
        else:
            _retry(shutil.copy2, item, dst)
    _clear_caches()


def _deps_stamp(sp: Path) -> str:
    if not sp.exists():
        return ""
    files = sorted(str(p.relative_to(sp)) + ":" + str(p.stat().st_size) for p in sp.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and not p.name.endswith(".pyc"))
    return hashlib.sha1("\n".join(files).encode()).hexdigest()


def swap_windows(new: Path):
    changed_libs = False
    for item in sorted(new.iterdir()):
        name = item.name
        if name in KEEP:
            continue
        dst = C.APP / name
        if name == "runtime":
            nsp = item / "site-packages"
            if nsp.exists() and _deps_stamp(nsp) != _deps_stamp(SP):
                changed_libs = True
                old = SP.with_name("site-packages.old")
                shutil.rmtree(old, ignore_errors=True)
                if SP.exists():
                    _retry(os.replace, SP, old)
                try:
                    _retry(shutil.move, str(nsp), str(SP))
                except Exception:
                    shutil.rmtree(SP, ignore_errors=True)       # half-moved: put the old libraries back
                    if old.exists():
                        os.replace(old, SP)
                    raise
                shutil.rmtree(old, ignore_errors=True)
            continue                     # runtime/python (the portable Python) is never replaced
        if item.is_dir():
            if dst.exists():
                _retry(shutil.rmtree, dst)
            _retry(shutil.copytree, item, dst)
        else:
            _retry(shutil.copy2, item, dst)
    _clear_caches()
    return changed_libs


CHECK = r"""
import sys, importlib.metadata as md
from pip._vendor.packaging.requirements import Requirement
miss = []
for ln in open(sys.argv[1], encoding="utf-8"):
    ln = ln.split("#", 1)[0].strip()
    if not ln or ln.startswith("-"):
        continue
    try:
        r = Requirement(ln)
    except Exception:
        continue
    if r.marker and not r.marker.evaluate():
        continue
    try:
        v = md.version(r.name)
        if r.specifier and not r.specifier.contains(v, prereleases=True):
            miss.append(ln)
    except md.PackageNotFoundError:
        miss.append(ln)
print("\n".join(miss))
"""


def ensure_libs():
    """Add any library the new phone release lists in requirements.txt that this folder doesn't have yet."""
    req = C.APP / "requirements.txt"
    if not req.exists() or not C.PY.exists():
        return ""
    env = C.py_env()
    try:
        r = subprocess.run([str(C.PY), "-X", "utf8", "-c", CHECK, str(req)], capture_output=True, text=True, timeout=120,
                           env=env, creationflags=C.NO_WINDOW)
        miss = [x for x in r.stdout.split("\n") if x.strip()] if r.returncode == 0 else []
    except Exception as ex:
        return f"(couldn't check the libraries: {str(ex)[:100]})"
    if not miss:
        return ""
    prog("Adding Python libraries the new version needs: " + ", ".join(miss))
    r = subprocess.run([str(C.PY), "-X", "utf8", "-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location",
                        "--only-binary=:all:", "--upgrade", "--target", str(SP)] + miss,
                       capture_output=True, text=True, timeout=900, env=env, creationflags=C.NO_WINDOW)
    print(r.stdout[-3000:], r.stderr[-3000:])
    if r.returncode != 0:
        return "(couldn't add " + ", ".join(miss) + " - check the internet connection, then run: sekex repair)"
    return "and libraries"


def admin_addon(src_dir: Path, ver: str):
    """An admin add-on zip (SekexBot_Admin_v<ver>.zip) next to the phone release is installed too, if this PC has the add-on."""
    dest = C.RUN / "home" / ".sekexbot" / "admin"
    z = src_dir / f"SekexBot_Admin_v{ver}.zip"
    if not dest.is_dir() or not z.exists():
        return
    try:
        with zipfile.ZipFile(z) as a:
            for n in ("admin_ext.py", "ext.js", "VERSION"):
                if n in a.namelist():
                    (dest / n).write_bytes(a.read(n))
        prog(f"Installed the admin add-on v{ver}")
    except Exception as ex:
        prog(f"(admin add-on not installed: {str(ex)[:100]})")


def wait_new(ver):
    t0 = time.time()
    while time.time() - t0 < 150:
        v = C.api("app/whoami", timeout=3)
        if v and v.get("version") == ver and C.port_owner() == "self":
            return True
        if v and v.get("dir") and C.port_owner() not in ("self", None):
            prog(f"FAILED (another SekexBot copy is running from {v['dir']} and holds the port - quit it from its "
                 "tray icon, then start this copy's SekexBot.exe)")
            return False
        time.sleep(1)
    prog("FAILED (the new version didn't answer in 2.5 minutes - start SekexBot.exe, or run: sekex log)")
    return False


def restore(snap, kind):
    if not snap:
        return
    try:
        rs = C.RUN / "restore_stage"
        shutil.rmtree(rs, ignore_errors=True)
        with zipfile.ZipFile(snap) as z:
            z.extractall(rs)
        top = AND if kind == "android" else C.PKG
        (swap_android if kind == "android" else swap_windows)(rs / top)
        shutil.rmtree(rs, ignore_errors=True)
    except Exception as ex2:
        prog(f"Restore failed too: {str(ex2)[:160]}. Unzip {Path(snap).name} (in .run\\releases) over the SekexBot folder.")


def snapshot_windows(cur):
    """Before a Windows-package install: the whole code (no data, keys, libraries) as SekexBot_Windows_v<cur>.zip."""
    REL.mkdir(parents=True, exist_ok=True)
    dest = REL / f"{C.PKG}_v{cur}.zip"
    tmp = dest.with_suffix(".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(C.APP):
            rel = Path(root).relative_to(C.APP)
            if rel == Path("."):
                dirs[:] = [d for d in dirs if d not in KEEP and d not in ("runtime", "SekexBot_data", "docs")]
            dirs[:] = [d for d in dirs if d != "__pycache__" and not d.endswith(".old")]
            for f in files:
                if rel == Path(".") and (f in KEEP or f.startswith(".env") and f != ".env.example" or f.endswith((".zip", ".conf"))):
                    continue
                full = Path(root) / f
                z.write(full, str(Path(C.PKG) / full.relative_to(C.APP)))
    os.replace(tmp, dest)
    for old in sorted(REL.glob(f"{C.PKG}_v*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[2:]:
        old.unlink(missing_ok=True)
    return dest


def install(kind, new: Path, src_dir: Path | None = None):
    ver = (new / "VERSION").read_text().strip()
    cur = C.version()
    prog(f"Unpacked v{ver}" + (" (the phone release)" if kind == "android" else " (Windows package)"))
    snap = None
    try:
        snap = snapshot(cur) if kind == "android" else snapshot_windows(cur)
        prog(f"Saved v{cur} for rollback")
    except Exception as ex:
        prog(f"(couldn't save v{cur} for rollback: {str(ex)[:120]})")
    prog("Stopping SekexBot to swap files (positions keep their protection at Alpaca)")
    was_running = stop_app()
    try:
        libs = (swap_android(new) or False) if kind == "android" else swap_windows(new)
        prog("Installed the new files" + (" and libraries" if libs else ""))
    except Exception as ex:
        prog(f"Couldn't swap the files ({str(ex)[:160]}) - putting v{cur} back")
        restore(snap, kind)
        if was_running:
            start_app()
        prog("FAILED (see .run\\home\\sekexbot-update.log)")
        return 1
    note = ensure_libs()
    if note.startswith("("):
        prog(note)
    elif note:
        prog("Added the new Python libraries")
    if kind == "android" and src_dir:
        admin_addon(src_dir, ver)
    shutil.rmtree(STAGE, ignore_errors=True)
    if was_running:
        prog(f"Starting SekexBot v{ver}")
        start_app()
        if not wait_new(ver):
            return 1
    else:
        prog(f"v{ver} installed. Start SekexBot.exe to run it.")
    prog("DONE")
    return 0


def install_layer(new: Path):
    """A new Windows layer only (desktop/, SekexBot.exe, sekex.cmd ...). The phone files, data and libraries stay."""
    ver = (new / "desktop" / "SHELL_VERSION").read_text().strip()
    cur = C.shell_version()
    prog(f"Unpacked the Windows layer {ver}")
    REL.mkdir(parents=True, exist_ok=True)
    snap = REL / f"{LAYER}_v{cur}.zip"
    try:
        with zipfile.ZipFile(snap, "w", zipfile.ZIP_DEFLATED) as z:
            for n in LAYER_ITEMS:
                p = C.APP / n
                if p.is_dir():
                    for f in p.rglob("*"):
                        if f.is_file() and "__pycache__" not in f.parts:
                            z.write(f, f"{LAYER}/{f.relative_to(C.APP).as_posix()}")
                elif p.exists():
                    z.write(p, f"{LAYER}/{n}")
        for old in sorted(REL.glob(f"{LAYER}_v*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)[3:]:
            old.unlink(missing_ok=True)
        prog(f"Saved layer {cur} for rollback")
    except Exception as ex:
        prog(f"(couldn't save layer {cur}: {str(ex)[:120]})")
    prog("Stopping SekexBot to swap files (positions keep their protection at Alpaca)")
    was = stop_app()
    try:
        for n in LAYER_ITEMS:
            src, dst = new / n, C.APP / n
            if not src.exists():
                continue
            if src.is_dir():
                for f in src.rglob("*"):            # copy over (never delete: keeps anything else in assets/)
                    if f.is_file():
                        t = dst / f.relative_to(src)
                        t.parent.mkdir(parents=True, exist_ok=True)
                        _retry(shutil.copy2, f, t)
            else:
                try:
                    _retry(shutil.copy2, src, dst)
                except PermissionError:
                    if n != "SekexBot.exe":         # the launcher may still be closing; the old one works too
                        raise
        _clear_caches()
        prog(f"Installed the Windows layer {ver}")
    except Exception as ex:
        prog(f"Couldn't swap the files ({str(ex)[:160]}) - putting layer {cur} back")
        try:
            with zipfile.ZipFile(snap) as z:
                rs = C.RUN / "restore_stage"
                shutil.rmtree(rs, ignore_errors=True)
                z.extractall(rs)
            for f in (rs / LAYER).rglob("*"):
                if f.is_file():
                    t = C.APP / f.relative_to(rs / LAYER)
                    t.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, t)
        except Exception:
            pass
        if was:
            start_app()
        prog("FAILED")
        return 1
    shutil.rmtree(STAGE, ignore_errors=True)
    if was:
        prog(f"Starting SekexBot v{C.version()}")
        start_app()
        if not wait_new(C.version()):
            return 1
    prog("DONE")
    return 0


def repair():
    PROG.write_text("", encoding="utf-8")
    prog("Checking the Python libraries")
    was = stop_app()
    note = ensure_libs()
    prog(note or "Libraries are complete")
    _clear_caches()
    if was:
        prog(f"Starting SekexBot v{C.version()}")
        start_app()
        if not wait_new(C.version()):
            return 1
    prog("DONE")
    return 0


def main():
    if "--repair" in sys.argv:
        return repair()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        raise SystemExit("Usage: updater.py <SekexBot_Android_vX.Y.Z.zip | SekexBot_Windows_vX.Y.Z.zip> | --repair")
    if "--staged-layer" in sys.argv:      # handed over by the old layer's updater
        return install_layer(Path(args[0]))
    if "--staged" in sys.argv:            # handed over by an older updater: a Windows package, already unpacked
        return install("windows", Path(args[0]))
    PROG.write_text("", encoding="utf-8")
    zpath = Path(args[0]).resolve()
    kind, new = unpack(zpath)
    if kind == "windows":
        # Let the NEW Windows layer's own updater do the install (it knows its own layout).
        mine, theirs = HERE / "updater.py", new / "desktop" / "updater.py"
        if theirs.exists() and theirs.read_bytes() != mine.read_bytes():
            return subprocess.call([sys.executable, "-X", "utf8", str(theirs), str(new), "--staged"],
                                   cwd=str(C.APP), env=dict(C.py_env(), SEKEX_APP=str(C.APP)), creationflags=C.NO_WINDOW)
        return install("windows", new)
    if kind == "layer":
        mine, theirs = HERE / "updater.py", new / "desktop" / "updater.py"
        if theirs.read_bytes() != mine.read_bytes():
            return subprocess.call([sys.executable, "-X", "utf8", str(theirs), str(new), "--staged-layer"],
                                   cwd=str(C.APP), env=dict(C.py_env(), SEKEX_APP=str(C.APP)), creationflags=C.NO_WINDOW)
        return install_layer(new)
    return install("android", new, zpath.parent)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit as e:
        if isinstance(e.code, str):
            prog("FAILED: " + e.code)
        raise
