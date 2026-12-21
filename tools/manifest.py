"""Verify the runtime provenance and skill inventory after reviewing changes."""

import argparse
from hashlib import sha256
import json
from pathlib import Path


SKILL = Path(__file__).resolve().parents[1] / "skills/sql-memory-v11"
RUNTIME = SKILL / "scripts/runtime"
MANIFEST = SKILL / "SHA256SUMS"


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def inventory():
    expected = json.loads((SKILL / "scripts/origin.json").read_text())["files"]
    actual = {p.relative_to(RUNTIME).as_posix(): digest(p) for p in RUNTIME.rglob("*.py")}
    if expected != actual:
        raise SystemExit("Runtime drift. Review the changes and their provenance.")
    records = []
    for path in sorted(SKILL.rglob("*")):
        if path.is_symlink():
            raise SystemExit("Symlinks cannot be distributed")
        if path.is_dir() or path == MANIFEST or path.name == ".DS_Store":
            continue
        name = path.relative_to(SKILL).as_posix()
        if path.suffix not in {".md", ".py", ".sh", ".yaml"} and name not in {
            "scripts/origin.json",
            "scripts/requirements.txt",
        }:
            raise SystemExit(f"Unexpected file in skill: {name}")
        records.append(f"{digest(path)}  {name}\n")
    return "".join(records)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Update the reviewed file inventory")
    listing = inventory()
    if parser.parse_args().write:
        MANIFEST.write_text(listing, encoding="utf-8")
    if MANIFEST.read_text(encoding="utf-8") != listing:
        raise SystemExit("The skill differs from SHA256SUMS")
    print(f"Verified {len(listing.splitlines())} skill files.")
