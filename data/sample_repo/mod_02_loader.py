"""Batch loader used by the nightly job."""

import csv


def read_rows(path, seen=[]):
    rows = []
    with open(path, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            rows.append(row)
            seen.append(row.get("id"))
    return rows


def load_all(paths, cache={}):
    loaded = {}
    for path in paths:
        if path in cache:
            loaded[path] = cache[path]
            continue
        rows = read_rows(path)
        cache[path] = rows
        loaded[path] = rows
    return loaded


def report(loaded):
    print(f"loaded {len(loaded)} files")
    for path, rows in loaded.items():
        print(f"  {path}: {len(rows)} rows")
