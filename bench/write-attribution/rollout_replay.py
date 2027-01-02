"""P2's transcript slice (#901 spec §6.3 P): a window of real Codex rollouts,
cut out and appended again at its original pace.

usage:
  rollout_replay.py p2-extract --window START END --out DIR [--codex-home ROOTS]
  rollout_replay.py p2-place --slice DIR --root ROOT
  rollout_replay.py p2-replay --slice DIR --root ROOT --seconds S [--time-scale X]

`p2-extract` reads rollout files read-only and keeps, per file, the lines
whose timestamps fall in [START, END] with their times relative to START, plus
the file truncated at the window start; `p2-place` writes those prefixes into the
clone's scratch root and `p2-replay` re-appends the lines at their original
relative times (`run-p2.sh` drives both inside B's setup and measured window).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import time

UTC = dt.timezone.utc


def _now_iso(at: "float | None" = None) -> str:
    moment = dt.datetime.fromtimestamp(at, UTC) if at else dt.datetime.now(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_instant(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _line_instant(raw: bytes) -> "float | None":
    try:
        stamp = json.loads(raw).get("timestamp")
        return _parse_instant(stamp) if isinstance(stamp, str) else None
    except (ValueError, TypeError, AttributeError):
        return None


def _inside(root: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    resolved = pathlib.Path(path).resolve()
    if pathlib.Path(root).resolve() not in resolved.parents:
        raise SystemExit(f"refusing to write outside the clone: {resolved}")
    return resolved


def _codex_roots(spec: "str | None") -> list[pathlib.Path]:
    raw = spec if spec is not None else os.environ.get("CODEX_HOME") or str(
        pathlib.Path.home() / ".codex")
    return [pathlib.Path(p).expanduser() for p in raw.split(",") if p.strip()]


def _walk_root(root: pathlib.Path) -> pathlib.Path:
    """The product walks `ROOT/sessions` when it exists, else ROOT itself."""
    sessions = root / "sessions"
    return sessions if sessions.is_dir() else root


def extract_file(path: pathlib.Path, start: float, end: float) -> "dict | None":
    """Prefix bytes before the first line at or after START, then the
    contiguous lines up to END with their relative times (a line without a
    timestamp keeps the previous line's), or None when nothing falls inside."""
    with open(path, "rb") as fh:
        data = fh.read()
    offset = 0
    first = None
    lines = []
    last_at = None
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break                       # a line still being written
        at = _line_instant(raw)
        if first is None:
            if at is not None and at >= start:
                first = offset
            else:
                offset += len(raw)
                continue
        effective = at if at is not None else last_at
        if effective is not None and effective > end:
            break
        effective = max(effective if effective is not None else start,
                        last_at if last_at is not None else start)
        lines.append((effective - start, raw))
        last_at = effective
        offset += len(raw)
    if first is None or not lines:
        return None
    return {"prefixBytes": first, "prefix": data[:first], "lines": lines}


def p2_extract(start: float, end: float, out: pathlib.Path, roots) -> dict:
    out = out.resolve()
    for root in roots:
        if root.resolve() == out or root.resolve() in out.parents:
            raise SystemExit("the slice may not be written inside a source root")
    out.mkdir(parents=True, exist_ok=False)
    (out / "prefix").mkdir()
    (out / "window").mkdir()
    files = []
    for root in roots:
        walk = _walk_root(root)
        for path in sorted(walk.glob("**/*.jsonl")):
            try:
                if not path.is_file() or path.stat().st_mtime < start - 3600:
                    continue
            except OSError:
                continue
            found = extract_file(path, start, end)
            if found is None:
                continue
            n = len(files)
            (out / "prefix" / f"{n}.jsonl").write_bytes(found["prefix"])
            blob = b"".join(raw for _dt, raw in found["lines"])
            (out / "window" / f"{n}.bin").write_bytes(blob)
            index, offset = [], 0
            for rel, raw in found["lines"]:
                index.append({"dt": round(rel, 3), "offset": offset,
                              "length": len(raw)})
                offset += len(raw)
            (out / "window" / f"{n}.json").write_text(json.dumps(index) + "\n")
            files.append({"id": n, "source": str(path),
                          "relative": str(path.resolve().relative_to(
                              walk.resolve())),
                          "prefixBytes": found["prefixBytes"],
                          "createdInWindow": found["prefixBytes"] == 0,
                          "lines": len(index), "bytes": len(blob)})
    manifest = {"window": {"start": _now_iso(start), "end": _now_iso(end),
                           "seconds": end - start},
                "roots": [str(r) for r in roots], "files": files,
                "bytes": sum(f["bytes"] for f in files),
                "lines": sum(f["lines"] for f in files)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def _slice_target(root: pathlib.Path, entry: dict) -> pathlib.Path:
    """Where one extracted file lives in the clone's scratch Codex root (each
    under its own id, so two roots' same-named rollouts never collide)."""
    return (pathlib.Path(root) / "scratch" / "codex" / "sessions" / "p2"
            / str(entry["id"]) / entry["relative"])


def p2_place(slice_dir: pathlib.Path, root: pathlib.Path) -> dict:
    """Each file truncated at the window start, under the clone's scratch root
    (a file created inside the window is created by the replay instead)."""
    manifest = json.loads((slice_dir / "manifest.json").read_text())
    placed = 0
    for entry in manifest["files"]:
        if entry["createdInWindow"]:
            continue
        target = _inside(root, _slice_target(root, entry))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((slice_dir / "prefix" / f"{entry['id']}.jsonl").read_bytes())
        placed += 1
    return {"placed": placed, "files": len(manifest["files"])}


def replay_schedule(slice_dir: pathlib.Path) -> list:
    """[(dt, file id, bytes)] in replay order."""
    manifest = json.loads((slice_dir / "manifest.json").read_text())
    events = []
    for entry in manifest["files"]:
        blob = (slice_dir / "window" / f"{entry['id']}.bin").read_bytes()
        for row in json.loads((slice_dir / "window" / f"{entry['id']}.json").read_text()):
            events.append((row["dt"], entry["id"],
                           blob[row["offset"]:row["offset"] + row["length"]]))
    events.sort(key=lambda e: (e[0], e[1]))
    return events


def p2_replay(slice_dir: pathlib.Path, root: pathlib.Path, seconds: float,
              time_scale: float = 1.0) -> dict:
    manifest = json.loads((slice_dir / "manifest.json").read_text())
    targets = {e["id"]: _inside(root, _slice_target(root, e))
               for e in manifest["files"]}
    started = time.monotonic()
    written = lines = 0
    late = 0.0
    for at, file_id, raw in replay_schedule(slice_dir):
        due = started + at / time_scale
        if due - started > seconds:
            break
        wait = due - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        late = max(late, time.monotonic() - due)
        target = targets[file_id]
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "ab") as fh:
            fh.write(raw)
        written += len(raw)
        lines += 1
    return {"bytes": written, "lines": lines, "maxLateS": round(late, 3),
            "timeScale": time_scale, "files": len(targets)}


# ── CLI ──────────────────────────────────────────────────────────────────────


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("p2-extract")
    p.add_argument("--window", nargs=2, required=True, metavar=("START", "END"))
    p.add_argument("--out", required=True)
    p.add_argument("--codex-home")
    p = sub.add_parser("p2-place")
    p.add_argument("--slice", required=True)
    p.add_argument("--root", required=True)
    p = sub.add_parser("p2-replay")
    p.add_argument("--slice", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--seconds", type=float, required=True)
    p.add_argument("--time-scale", type=float, default=1.0)
    args = parser.parse_args(argv)
    if args.cmd == "p2-extract":
        start, end = (_parse_instant(v) for v in args.window)
        if end <= start:
            parser.error("the window must end after it starts")
        manifest = p2_extract(start, end, pathlib.Path(args.out),
                              _codex_roots(args.codex_home))
        print(json.dumps({k: manifest[k] for k in ("window", "bytes", "lines")}
                         | {"files": len(manifest["files"])}))
        return 0
    if args.cmd == "p2-place":
        print(json.dumps(p2_place(pathlib.Path(args.slice), pathlib.Path(args.root))))
        return 0
    print(json.dumps(p2_replay(pathlib.Path(args.slice), pathlib.Path(args.root),
                               args.seconds, args.time_scale)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
