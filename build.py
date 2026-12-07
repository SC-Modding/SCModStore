"""Standard-library-only RPA authoring and isolated packaged-Ren'Py compilation."""
import hashlib
import io
import json
import os
from pathlib import Path
import pickle
import shutil
import zipfile
import subprocess
import tempfile
import zlib
import textwrap

WORK = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("RENPY_GAME_ROOT", str(WORK.parent)))

KEY = 0x4D4F4453


class IndexReader(pickle.Unpickler):
    def find_class(self, module, name):
        raise ValueError("RPA index globals are forbidden")


def read_rpa(path):
    data = Path(path).read_bytes()
    if not data.startswith(b"RPA-3.0 ") or data[33:34] != b"\n":
        raise ValueError("Expected RPA-3.0")
    offset, key = int(data[8:24], 16), int(data[25:33], 16)
    if not 34 <= offset < len(data):
        raise ValueError("Invalid RPA index offset")
    index = IndexReader(io.BytesIO(zlib.decompress(data[offset:]))).load()
    if not isinstance(index, dict):
        raise ValueError("Invalid RPA index")
    result = {}
    for name, pieces in index.items():
        safe_name(name)
        content = []
        for piece in pieces:
            start, length = piece[0] ^ key, piece[1] ^ key
            prefix = piece[2] if len(piece) > 2 else b""
            if isinstance(prefix, str):
                prefix = prefix.encode("latin-1")
            stored = length - len(prefix)
            if start < 34 or stored < 0 or start + stored > offset:
                raise ValueError("Invalid RPA member extent")
            content.append(prefix + data[start:start + stored])
        result[name] = b"".join(content)
    return result


def safe_name(name):
    if not isinstance(name, str) or not name or "\\" in name or ":" in name or name.startswith("/"):
        raise ValueError("Unsafe RPA name")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("Unsafe RPA name")
    return name


def create_rpa(path, files):
    path = Path(path)
    index, names = {}, set()
    content = bytearray(b"\x00" * 34)
    for name, payload in sorted(files.items()):
        safe_name(name)
        if name.casefold() in names or not isinstance(payload, bytes):
            raise ValueError("Duplicate member or non-byte payload")
        names.add(name.casefold())
        index[name] = [(len(content) ^ KEY, len(payload) ^ KEY)]
        content.extend(payload)
    offset = len(content)
    content.extend(zlib.compress(pickle.dumps(index, protocol=2), level=9))
    content[:34] = ("RPA-3.0 %016x %08x\n" % (offset, KEY)).encode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".build.tmp")
    if path.is_symlink() or temporary.exists() or temporary.is_symlink():
        raise ValueError("Refusing unsafe build target")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if read_rpa(temporary) != files:
            raise ValueError("Built RPA failed readback")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def runtime_env(stage):
    env = os.environ.copy()
    for name in ("RENPY_SEARCHPATH", "RENPY_AUTO_LOAD"):
        env.pop(name, None)
    env.update({"RENPY_PATH_TO_SAVES": str(stage / "saves"),
                "RENPY_PERFORMANCE_TEST": "0", "RENPY_SKIP_SPLASHSCREEN": "1",
                "SDL_VIDEODRIVER": "dummy", "SDL_AUDIODRIVER": "dummy"})
    return env


def compile_scripts(files, root=ROOT):
    root = Path(root).resolve()
    python = root / "lib" / "py3-windows-x86_64" / "python.exe"
    for required in (python, root / "SaintlyCorruption.py"):
        if not required.is_file():
            raise FileNotFoundError("Game runtime file is missing: " + str(required))
    with tempfile.TemporaryDirectory(prefix="scmodstore-compile-") as temporary:
        stage = Path(temporary)
        assert stage.resolve().parent == Path(tempfile.gettempdir()).resolve()
        game = stage / "game"
        game.mkdir()
        for name, payload in files.items():
            safe_name(name)
            destination = game / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
        result = subprocess.run([str(python), str(root / "SaintlyCorruption.py"), str(stage), "compile"],
            cwd=root, env=runtime_env(stage), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=55,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        parse_reports = (stage / "errors.txt", game / "errors.txt")
        if result.returncode or any(path.is_file() and path.stat().st_size for path in parse_reports):
            details = result.stdout + result.stderr
            for filename in ("errors.txt", "traceback.txt", "log.txt"):
                report = stage / filename
                if report.is_file():
                    details += "\n" + report.read_text(encoding="utf-8", errors="replace")
            if (game / "errors.txt").is_file():
                details += "\n" + (game / "errors.txt").read_text(encoding="utf-8", errors="replace")
            raise RuntimeError("Ren'Py compilation failed: " + details[-12000:])
        compiled = {}
        for name in files:
            if name.endswith(".rpy"):
                target = game / (name + "c")
                if not target.is_file():
                    raise RuntimeError("Missing compiled script: " + name)
                compiled[name + "c"] = target.read_bytes()
        return compiled


def build():
    metadata = json.loads((WORK / "mod.json").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict) or any(not isinstance(metadata.get(key), str) or not metadata[key].strip() for key in ("name", "version")):
        raise ValueError("mod.json must contain nonempty name and version strings")
    source = WORK / "SCModStore.rpy"
    files = {source.name: source.read_bytes()}
    files.update(compile_scripts(files))
    package = WORK / "build" / "SCModStore"
    output = create_rpa(package / "00_mod_manager.rpa", files)
    core = source.read_text(encoding="utf-8").split("init -90 python in scmodstore:\n", 1)[1].split("\ninit 990 python in scmodstore:", 1)[0]
    (package / "scmodstore_core.py").write_text(textwrap.dedent(core), encoding="utf-8")
    for name in ("mod.json", "readme.txt", "scmodstore_packages.py"):
        shutil.copy2(WORK / name, package / name)
    archive = WORK / "build" / "SCModStore.zip"
    temporary = archive.with_name(archive.name + ".build.tmp")
    if archive.is_symlink() or temporary.is_symlink() or temporary.exists():
        raise ValueError("Refusing unsafe ZIP output path")
    try:
        with zipfile.ZipFile(temporary, "x", zipfile.ZIP_DEFLATED) as bundle:
            for name in ("00_mod_manager.rpa", "mod.json", "readme.txt", "scmodstore_core.py", "scmodstore_packages.py"):
                bundle.write(package / name, arcname="SCModStore/" + name)
        os.replace(temporary, archive)
    finally:
        temporary.unlink(missing_ok=True)
    return {"archive": str(output), "package_folder": str(package),
            "zip": str(archive), "bytes": output.stat().st_size,
            "sha256": hashlib.sha256(output.read_bytes()).hexdigest(), "members": sorted(files)}


if __name__ == "__main__":
    try:
        print(json.dumps(build(), ensure_ascii=True, indent=2))
    except Exception as error:
        raise SystemExit("Build failed: " + str(error))
