"""Build catalog.json from unpacked mod directories. Uses only Python's standard library."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import zipfile

from scmodstore_packages import INDEX_LIMIT, LIMIT, MAX_FILES, RESERVED, read_manifest, state_id, version_tuple


def make_entry(folder, packages):
    folder = Path(folder).absolute()
    if not folder.is_dir() or folder != folder.resolve() or packages.is_relative_to(folder):
        raise ValueError("Choose an unpacked mod folder separate from the output")
    files = {}
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for name in dirs + names:
            path = Path(root) / name
            if path.resolve() != path.absolute():
                raise ValueError("Linked files are not package inputs")
        for name in sorted(names):
            path = Path(root) / name
            rel = path.relative_to(folder).as_posix()
            if name.startswith(".") or name.endswith(".pyc") or rel.casefold() in RESERVED:
                continue
            if not path.is_file():
                raise ValueError("Expected a regular mod file")
            files[rel] = path
    if not files:
        raise ValueError("Empty mod folder")
    if "mod.json" in files:
        if files["mod.json"].stat().st_size > INDEX_LIMIT:
            raise ValueError("Manifest too large")
        document = json.loads(files["mod.json"].read_text(encoding="utf-8-sig"))
    else:
        match = re.fullmatch(r"(.+?)[-_]v?(\d+(?:\.\d+)+.*)", folder.name)
        name, version = match.groups() if match else (folder.name, "1.0.0")
        document = dict(name=name, version=version, author="")
        files["mod.json"] = None
    meta = read_manifest(document, folder.name)
    identifier = meta["id"].lower() if meta["schema_version"] else state_id(meta["id"])
    if not identifier or folder.name.casefold() in ("scmodstore", "scmodmanager"):
        raise ValueError("Store self-update is not supported by the catalog")
    total = sum(path.stat().st_size for path in files.values() if path)
    if len(files) > MAX_FILES or total > LIMIT or len({k.casefold() for k in files}) != len(files):
        raise ValueError("Invalid package size or duplicate file")
    description = meta["name"] or folder.name
    readme = next((p for n,p in files.items() if n.casefold() in ("readme.txt", "readme.md")), None)
    if readme:
        with readme.open("rb") as stream:
            description = stream.read(65536).decode("utf-8-sig", "replace")[:4000]
    with tempfile.NamedTemporaryFile(dir=packages, delete=False) as temporary:
        tmp = Path(temporary.name)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, path in sorted(files.items()):
                member = zipfile.ZipInfo(name)  # fixed timestamp and attributes
                member.compress_type = zipfile.ZIP_DEFLATED
                member.create_system = 3
                member.external_attr = 0o100644 << 16
                with archive.open(member, "w") as target:
                    if path:
                        with path.open("rb") as source:
                            shutil.copyfileobj(source, target)
                    else:
                        target.write(json.dumps(document, ensure_ascii=False).encode("utf-8"))
        sha = hashlib.sha256()
        with tmp.open("rb") as stream:
            for block in iter(lambda: stream.read(1024*1024), b""):
                sha.update(block)
        digest, size = sha.hexdigest(), tmp.stat().st_size
        if size > LIMIT:
            raise ValueError("ZIP too large")
        leaf = identifier + "-" + digest + ".zip"
        os.replace(tmp, packages / leaf)
    finally:
        tmp.unlink(missing_ok=True)
    return identifier, dict(folder=folder.name, manifest=document, description=description,
                            install_mode="override" if any(n.casefold().startswith("game/") for n in files) else "standard",
                            archive="packages/" + leaf, bytes=size, sha256=digest, file_count=len(files))


def build_catalog(folders, output):
    output = Path(output).resolve()
    packages = output / "packages"
    packages.mkdir(parents=True, exist_ok=True)
    rows = {}
    for folder in folders:
        identifier, entry = make_entry(folder, packages)
        if identifier in rows:
            raise ValueError("Supply one current version per mod ID")
        rows[identifier] = entry
    payload = json.dumps(dict(schema_version=1, mods=[rows[key] for key in sorted(rows)]),
                         ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
    if len(payload) > INDEX_LIMIT:
        raise ValueError("Catalog too large")
    with tempfile.NamedTemporaryFile(dir=output, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(payload)
    try:
        os.replace(tmp, output / "catalog.json")
    finally:
        tmp.unlink(missing_ok=True)
    return output / "catalog.json"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("folders", nargs="+", type=Path)
    args = parser.parse_args()
    print(build_catalog(args.folders, args.output))
