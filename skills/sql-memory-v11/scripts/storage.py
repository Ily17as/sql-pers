"""Per-workspace store for the v11 data structures. No pickle or executable state."""

from collections import Counter, OrderedDict, defaultdict, deque
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

LIMIT = 32 * 1024 * 1024
FORMAT = "sql-memory-v11/1"
SKIP = {
    "client",
    "schema",
    "transform",
    "_cache",
    "_derived",
    "_closed",
    "_cache_size",
    "adaptive",
    "fast",
    "self_correct",
    "generalize",
    "apply_local",
    "use_pending",
    "recover_scope",
    "link_fragments",
    "preserve_style",
}


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def encode(value):
    # Tuple keys, bounded queues and sets are essential for v11's indexes.
    if isinstance(value, dict):
        return ["map", [[encode(k), encode(v)] for k, v in value.items()]]
    if isinstance(value, deque):
        return ["deque", value.maxlen, [encode(v) for v in value]]
    if isinstance(value, (tuple, list, set, frozenset)):
        items = [encode(v) for v in value]
        if isinstance(value, (set, frozenset)):
            items.sort(key=canonical)
        return [type(value).__name__, items]
    if value is not None and type(value) not in (str, int, float, bool):
        raise ValueError("unsupported_state_type")
    return value


def decode(value):
    if not isinstance(value, list):
        if isinstance(value, dict):
            raise ValueError("bad_state_type")
        return value
    kind = value[0]
    if kind == "map":
        return {decode(k): decode(v) for k, v in value[1]}
    if kind == "deque":
        return deque((decode(v) for v in value[2]), maxlen=value[1])
    typ = {"tuple": tuple, "list": list, "set": set, "frozenset": frozenset}[kind]
    return typ(decode(v) for v in value[1])


def dump_graph(graph):
    # No raw SQL for future answer matching. Compare digests upon the next correction.
    for answer in graph._answers.values():
        if "sql" in answer:
            answer["answer_sha256"] = digest(answer.pop("sql"))
    return {k: encode(v) for k, v in vars(graph).items() if k not in SKIP}


def restore_graph(graph, encoded):
    if encoded is None:
        return
    if set(encoded) != set(vars(graph)) - SKIP:
        raise ValueError("wrong_graph_version")
    for key, data in encoded.items():
        empty = getattr(graph, key)
        restored = decode(data)
        if isinstance(empty, (Counter, OrderedDict, defaultdict)) and isinstance(restored, dict):
            empty.update(restored)
        elif type(restored) is type(empty):
            setattr(graph, key, restored)
        else:
            raise ValueError("bad_index_type")


def private_dir(directory):
    if directory.is_symlink():
        raise ValueError("unsafe_storage_path")
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.stat()
    if not directory.is_dir() or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("storage_requires_private_directory")
    ignore = directory / ".gitignore"
    if ignore.is_symlink():
        raise ValueError("unsafe_ignore_file")
    if not ignore.exists():
        with ignore.open("x") as out:
            out.write("*\n")
    if ignore.read_text().strip() != "*":
        raise ValueError("invalid_storage_ignore")
    return directory


@contextmanager
def locked(root, key):
    directory = private_dir(root / ".sql-memory-v11")
    state = directory / (digest(key) + ".json")
    fd = os.open(state.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if state.is_symlink():
            raise ValueError("unsafe_state_path")
        yield state


def read_state(path, key):
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > LIMIT or path.stat().st_mode & 0o077:
        raise ValueError("unsafe_state_file")
    try:
        box = json.loads(path.read_bytes())
        state = box["state"]
        if box["sha256"] != digest(state) or state["format"] != FORMAT or state["key"] != key:
            raise ValueError()
        return state
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("state_integrity_failure") from None


def write_state(path, state):
    data = canonical(dict(sha256=digest(state), state=state)).encode()
    if len(data) > LIMIT:
        raise ValueError("storage_limit")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
