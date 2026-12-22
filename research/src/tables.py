"""Small, dependency-free readers shared by all study blocks."""

import csv
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "evidence"
FINAL = DATA / "v11"


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def write(folder, name, records):
    records = list(records)
    fields = list(dict.fromkeys(key for record in records for key in record))
    with (folder / f"{name}.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


def group(items, *keys):
    groups = defaultdict(list)
    for item in items:
        groups[tuple(item[k] for k in keys)].append(item)
    return groups


def matches(actual, expected, label):
    if actual != expected:
        raise ValueError(f"{label}: observed {actual}, expected {expected}")
