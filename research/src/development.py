"""Index the original development studies without pooling unrelated measures."""

import json
from collections import Counter
from zipfile import ZipFile

from .tables import DATA, read, write

BASE = DATA / "development"


def number_fields(record, path=()):
    # Имена метрик и единицы измерения оставляем в том виде, как их записал эксперимент.
    for name, value in record.items():
        key = (*path, name)
        if isinstance(value, dict):
            yield from number_fields(value, key)
        elif type(value) in (float, int):
            yield "/".join(key), value


def summaries():
    for path in sorted(BASE.glob("*.zip")):
        with ZipFile(path) as archive:
            for file in sorted(archive.namelist()):
                # В некоторых ZIP есть и вложенная копия предшествующего проекта.
                run = "runs/" in file or (file.startswith("SQL_") and "/results/" in file)
                if run and file.endswith("summary.json") and "/project/" not in file:
                    yield path.stem, file, json.loads(archive.read(file))
    for path in sorted((BASE / "17_actions").rglob("summary.json")):
        yield "17_actions", path.relative_to(BASE / "17_actions").as_posix(), read(path)


def build(output):
    index = []
    observed = Counter()
    for study, file, record in summaries():
        observed[study] += 1
        for field, value in number_fields(record):
            index.append(dict(study=study, document=file, metric=field, value=value))
    if len(observed) != 17:
        raise ValueError("Incomplete development index")
    write(output, "14_development_index", index)
