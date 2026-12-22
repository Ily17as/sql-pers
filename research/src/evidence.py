"""Retrieve and validate the versioned experiment inputs using only the standard library."""

import csv
from hashlib import file_digest
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

from .tables import ROOT

NAME = "sql-pers-evidence-v11.zip"
URL = f"https://github.com/Ily17as/sql-pers/releases/download/thesis-v11.0/{NAME}"


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def verify(root, files):
    folder = root / "evidence"
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"Expected an evidence directory at {folder}")
    found = set()
    for path in folder.rglob("*"):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink: {name}")
        if path.is_dir():
            continue
        if name not in files or digest(path) != files[name]:
            raise ValueError(f"Unexpected or changed evidence: {name}")
        found.add(name)
    if found != files.keys():
        raise ValueError(f"Missing evidence: {min(files.keys() - found)}")


def prepare(archive=None, offline=False, root=ROOT):
    with (root / "sources.csv").open(encoding="utf-8", newline="") as stream:
        files = {r["path"]: r["sha256"] for r in csv.DictReader(stream)}
    if not files:
        raise ValueError("Empty evidence manifest")
    target = root / "evidence"
    expected = (root / (NAME + ".sha256")).read_text().split()[0]
    if archive is None and target.exists():
        verify(root, files)
    else:
        # Only promote a fully verified tree. Leave a previous installation untouched.
        with TemporaryDirectory(prefix=".download-", dir=root) as tmp:
            stage = Path(tmp)
            if archive is None:
                if offline:
                    raise FileNotFoundError(f"Supply --archive PATH or download {URL}")
                print(f"Downloading {URL}", flush=True)
                archive = stage / NAME
                with urlopen(URL, timeout=180) as response, archive.open("wb") as stream:
                    shutil.copyfileobj(response, stream, length=1024 * 1024)
            if digest(archive) != expected:
                raise ValueError(f"SHA-256 mismatch for {archive.name}. Expected {expected}")
            if target.exists():
                verify(root, files)
            else:
                with ZipFile(archive) as z:
                    if sorted(z.namelist()) != sorted(files):
                        raise ValueError("ZIP inventory differs from sources.csv")
                    for name in files:
                        if not name.startswith("evidence/") or ".." in Path(name).parts or "\\" in name:
                            raise ValueError(f"Invalid evidence path: {name}")
                        z.extract(name, stage)
                verify(stage, files)
                (stage / "evidence").rename(target)
    print(f"Verified {len(files)} research files.", flush=True)
    return expected
