#!/usr/bin/env python3
"""The Antigravity status-line receiver (#1145 S2 spec §6.1, §6.3).

``cctally setup --antigravity`` registers this module as agy's status-line
command::

    '<interpreter>' '<lib dir>/_lib_antigravity_statusline.py'
        --registration <reg_id> --data-dir '<data dir>' [--chain '<original>']

agy pipes a JSON payload on stdin each time its status line refreshes. The
receiver validates it, hashes the account, publishes a self-verifying receipt
into the private spool and wakes the detached worker; then it renders P2's
compact quota line, or runs the chained foreign command and forwards its
output. It never reads credentials, never contacts agy or the network, never
writes stderr and always exits 0.

Deadlines, measured from start on the monotonic clock:

* stdin is read until EOF, 1 MiB or 0.25 s; anything else means no capture;
* capture runs in a daemon thread; the main thread sets ``cancelled`` at 0.6 s
  (the fence) and never waits on file-system or spawn I/O;
* a chained command gets SIGTERM at 3.6 s and SIGKILL at 3.8 s, to its group;
* ``os._exit(0)`` by 0.9 s unchained, 4.0 s chained.

Lean by contract: only the stdlib, ``_lib_antigravity_quota``,
``_lib_antigravity_paths``, ``_lib_data_dir`` and the pure ``account_key`` of
``_lib_accounts``;
never ``sqlite3``, ``bin/cctally`` or a ``_cctally_*`` module (a test walks
the import closure).
"""
import os
import sys
import threading
import time

_LIB_DIR = os.path.dirname(os.path.abspath(__file__))
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

PROVIDER = "antigravity"
FALLBACK_LINE = "cctally · Antigravity quota unavailable"
STDIN_LIMIT = 1 << 20
STDIN_WINDOW_S = 0.25
FENCE_S = 0.6
EXIT_UNCHAINED_S = 0.9
EXIT_CHAINED_S = 4.0
CHAIN_TERM_S = 3.6
CHAIN_KILL_S = 3.8
OUTPUT_BUFFER_LIMIT = 4 << 20
#: While streaming, stop reading the foreign command once this much output
#: waits for a slow sink, so a blocked sink never buffers without bound.
STREAM_BACKLOG_LIMIT = 1 << 20
PUBLISH_LOCK_WAIT_S = 0.2
PROFILE_LOCK_WAIT_S = 0.05
#: The hard watchdog exits this long before the deadline; the controller
#: stops waiting (output, the capture join) earlier still.
_WATCHDOG_MARGIN_S = 0.02
_STOP_MARGIN_S = 0.06
_CHUNK = 65536

#: Test-only pause seam (``{"before_check": s, "after_check": s}``), set only
#: by a test launcher that imports this module. Production never sets it, and
#: no environment variable reaches it.
_PAUSES = {}


def email_account_key(raw) -> str:
    """``account_key("antigravity", normalized email)``, or ``unattributed``
    (spec §6.3). The raw email exists only in this process's memory."""
    import _lib_antigravity_quota as Q
    from _lib_accounts import account_key

    email = Q.normalize_email(raw)
    return account_key(PROVIDER, email) if email else Q.UNATTRIBUTED


class _Ctx:
    def __init__(self, t0, opts, saved_err):
        self.t0 = t0
        self.registration = opts.get("registration") or None
        self.data_dir = opts.get("data_dir") or None
        self.chain = opts.get("chain")
        self.hook = bool(opts.get("hook"))
        self.saved_err = saved_err
        self.deadline = t0 + (EXIT_UNCHAINED_S if self.chain is None else EXIT_CHAINED_S)
        self.stop_at = self.deadline - _STOP_MARGIN_S
        self.cctally_path = os.path.join(_LIB_DIR, "cctally")
        self.payload = b""
        self.complete = False
        self.stdin_eof = False
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.published = False
        #: Why a capture that reached ``_publish`` did not rename: ``"fence"``
        #: when its cancel check found the fence set, else None (#1208).
        self.drop = None
        self.wrote_output = False
        self.relayed_any = False
        self.timing_base = None
        self.marks = {}
        self.wall0 = None


def main(argv=None):
    """Run once and ``os._exit(0)``; nothing ever reaches stderr."""
    t0 = time.monotonic()
    wall0 = time.time()
    ctx = None
    if os.environ.get("CCTALLY_ACCEPTANCE_PROCESS_LOG"):
        # Acceptance only (spec §11.2); unset, this is the whole cost.
        try:
            import _lib_antigravity_paths as P
            P.acceptance_process_log("receiver", sys.argv)
        except Exception:
            pass
    try:
        saved_err = _silence_stderr()
        opts = _parse_args(sys.argv[1:] if argv is None else list(argv))
        ctx = _Ctx(t0, opts, saved_err)
        ctx.wall0 = wall0
        _start_watchdog(ctx.deadline - _WATCHDOG_MARGIN_S)
        if ctx.hook:
            _run_hook(ctx)
        else:
            _run(ctx)
    except BaseException:
        try:
            if ctx is not None and ctx.hook:
                if not ctx.wrote_output:
                    _write_out(ctx, b"{}\n", t0 + EXIT_UNCHAINED_S - _STOP_MARGIN_S)
            elif ctx is None or (ctx.chain is None and not ctx.wrote_output):
                _write_out(ctx, (FALLBACK_LINE + "\n").encode("utf-8"),
                           t0 + EXIT_UNCHAINED_S - _STOP_MARGIN_S)
        except BaseException:
            pass
    os._exit(0)


def _silence_stderr():
    """Point fd 2 at /dev/null; return a private duplicate of the original
    stderr for a chained command, or None."""
    try:
        saved = os.dup(2)
    except OSError:
        saved = None
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 2)
        os.close(null)
    except OSError:
        pass
    return saved


def _parse_args(argv):
    names = {"--registration": "registration", "--data-dir": "data_dir",
             "--chain": "chain"}
    opts = {}
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--hook":
            opts["hook"] = True
            index += 1
            continue
        key, sep, value = arg.partition("=")
        if sep and key in names:
            opts[names[key]] = value
        elif arg in names and index + 1 < len(argv):
            opts[names[arg]] = argv[index + 1]
            index += 1
        index += 1
    return opts


def _start_watchdog(at):
    def run():
        while True:
            left = at - time.monotonic()
            if left <= 0:
                os._exit(0)
            time.sleep(left)

    threading.Thread(target=run, name="agq-watchdog", daemon=True).start()


def _pause(point):
    seconds = _PAUSES.get(point)
    if seconds:
        time.sleep(seconds)


def _load_libs():
    try:
        import _lib_antigravity_paths as P
        import _lib_antigravity_quota as Q
        return Q, P
    except Exception:
        return None


def _run_hook(ctx):
    """Global Antigravity lifecycle hook mode (``PostInvocation`` / ``Stop``).

    Replies ``{}`` immediately so Antigravity's synchronous hook loop never
    stalls, then detaches ``_antigravity-usage-capture`` when outside cooldown
    and not already covered by an active ``agy`` CLI ``statusLine`` receiver.
    """
    import json

    _read_stdin(ctx)
    _write_out(ctx, b"{}\n", ctx.stop_at)
    if not ctx.data_dir:
        return
    libs = _load_libs()
    if libs is None:
        return
    _Q, P = libs
    data_dir = os.path.abspath(ctx.data_dir)
    home = os.environ.get("HOME") or os.path.expanduser("~")
    if not _admitted(home, data_dir):
        return
    cli_root = P.cli_root(home)
    roots = P.protected_roots(os.environ, home, cli_root)
    if P.inside_protected(data_dir, roots) or any(
            P.inside_protected(d, roots) for d in P.state_write_dirs(data_dir)):
        return
    h_manifest = P.read_json_file(P.hooks_manifest_path(data_dir))
    if not (isinstance(h_manifest, dict) and h_manifest.get("state") == "committed"):
        return
    if ctx.registration and h_manifest.get("registration_id") != ctx.registration:
        return
    # Skip spawning `agy usage --json` for `agy` CLI turns when `statusLine`
    # is already installed and committed (the CLI delivers quota on stdin).
    transcript_path = None
    if ctx.payload:
        try:
            event = json.loads(ctx.payload.decode("utf-8", errors="replace"))
            if isinstance(event, dict) and isinstance(event.get("transcriptPath"), str):
                transcript_path = event["transcriptPath"]
        except ValueError:
            transcript_path = None
    if transcript_path:
        s_manifest = P.read_json_file(P.manifest_path(data_dir))
        if (isinstance(s_manifest, dict) and s_manifest.get("state") == "committed"
                and P.inside_protected(transcript_path, (cli_root,))):
            return
    if not P.hook_throttle_due(data_dir):
        return
    try:
        P.ensure_state_dir(data_dir)
    except OSError:
        return
    P.spawn_usage_capture(
        data_dir, interpreter=sys.executable, cctally_path=ctx.cctally_path,
        registration_id=h_manifest.get("registration_id"))


def _run(ctx):
    import datetime as dt

    _read_stdin(ctx)
    ctx.marks["stdin"] = time.monotonic() - ctx.t0
    libs = _load_libs()
    frame = None
    now = dt.datetime.now(dt.timezone.utc)
    if libs is not None and ctx.complete:
        frame = libs[0].normalize_frame(ctx.payload, now)
    if libs is not None and ctx.registration and ctx.data_dir:
        threading.Thread(target=_capture, args=(ctx,) + libs, name="agq-capture",
                         daemon=True).start()
    else:
        ctx.done.set()
    if ctx.chain is None:
        if libs is None:
            line = FALLBACK_LINE
        else:
            line = libs[0].render_compact_line(
                frame, now, frame.countdowns if frame else {},
                frame.terminal_width if frame else None)
        _write_out(ctx, (line + "\n").encode("utf-8"), ctx.stop_at)
        _wait_fence(ctx)
    else:
        _wait_fence(ctx)
        _chain(ctx)
    ctx.done.wait(max(0.0, ctx.stop_at - time.monotonic()))
    _write_timing(ctx)


def _wait_fence(ctx):
    ctx.done.wait(max(0.0, ctx.t0 + FENCE_S - time.monotonic()))
    ctx.cancelled.set()


# ── stdin ─────────────────────────────────────────────────────────────────

def _is_pipe_like(fd) -> bool:
    import stat
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)


def _set_nonblocking(fd):
    import fcntl
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)


def _read_stdin(ctx):
    """Read until EOF, more than 1 MiB, or the 0.25-s window (spec §6.1).
    Exactly 1 MiB followed by EOF is complete."""
    import select

    until = ctx.t0 + STDIN_WINDOW_S
    buf = bytearray()
    try:
        os.fstat(0)
    except OSError:
        ctx.stdin_eof, ctx.complete = True, True
        return
    if _is_pipe_like(0):
        try:
            _set_nonblocking(0)
        except OSError:
            pass
    while len(buf) <= STDIN_LIMIT:
        left = until - time.monotonic()
        if left <= 0:
            break
        try:
            ready, _, _ = select.select([0], [], [], left)
        except (OSError, ValueError):
            ready = [0]
        if not ready:
            continue
        try:
            chunk = os.read(0, _CHUNK)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError:
            ctx.stdin_eof = True
            break
        if not chunk:
            ctx.stdin_eof = True
            break
        buf += chunk
    ctx.payload = bytes(buf)
    ctx.complete = ctx.stdin_eof and len(buf) <= STDIN_LIMIT


# ── capture (spec §6.1 steps 1–4, §6.3 compare-and-publish) ───────────────

def _authorized(manifest, registration, cli_root) -> bool:
    return (isinstance(manifest, dict) and manifest.get("state") == "committed"
            and manifest.get("registration_id") == registration
            and manifest.get("cli_root") == cli_root)


def _admitted(home, data_dir) -> bool:
    """Whether the data folder may be used now (#1001 §4.4): it is not being
    moved, and it is not a copy that a move replaced. The lock is kept until the
    receiver exits."""
    try:
        import _lib_data_dir
        return _lib_data_dir.admit_path(home, data_dir).status in ("admitted", "bootstrap")
    except Exception:
        return False


def _capture(ctx, Q, P):
    started = time.monotonic()
    try:
        _capture_inner(ctx, Q, P)
    except BaseException:
        pass
    finally:
        ctx.marks["capture"] = time.monotonic() - started
        ctx.done.set()


def _capture_inner(ctx, Q, P):
    import datetime as dt

    data_dir = os.path.abspath(ctx.data_dir)
    home = os.environ.get("HOME") or os.path.expanduser("~")
    cli_root = P.cli_root(home)
    if not _admitted(home, data_dir):
        return
    # 1–2: registration and data dir present; manifest committed with R and
    # the current CLI root.
    if not _authorized(P.read_json_file(P.manifest_path(data_dir)), ctx.registration,
                       cli_root):
        return
    # 3: neither the data dir nor any state subdirectory resolves inside a
    # protected root, checked before anything is created.
    roots = P.protected_roots(os.environ, home, cli_root)
    if P.inside_protected(data_dir, roots) or any(
            P.inside_protected(d, roots) for d in P.state_write_dirs(data_dir)):
        return
    base = P.ensure_state_dir(data_dir)
    if os.path.exists(base / P.TIMING_FLAG):
        ctx.timing_base = base
    if not ctx.complete:
        reason = "oversize" if len(ctx.payload) > STDIN_LIMIT else "incomplete"
        P.append_rejected(data_dir, name="stdin", size=len(ctx.payload), reason=reason,
                          now_wall=time.time())
        return
    config = P.read_json_file(os.path.join(data_dir, P.CONFIG))
    gates = Q.alert_gates(config)
    rules = Q.extract_alert_rules(config)
    pkey = Q.profile_key(cli_root)
    lock = P.open_lock(base / P.LAST / (pkey + ".lock"))
    try:
        locked = P.flock_wait(lock, exclusive=True, timeout_s=PROFILE_LOCK_WAIT_S)
        # The capture instant is taken after the lock, so receipts published
        # under it are in capture order (an A → B → A switch stays ordered).
        now = time.time()
        captured = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        captured = captured.replace(microsecond=captured.microsecond // 1000 * 1000)
        frame = Q.normalize_frame(ctx.payload, captured)
        receipt = Q.build_receipt(
            frame, registration_id=ctx.registration, profile_key=pkey,
            account_key=email_account_key(frame.email), alert_gates=gates,
            alert_rules=rules, captured_at=captured, nonce=os.urandom(16).hex())
        if not Q.validate_receipt(receipt):
            P.append_rejected(data_dir, name="receipt", size=0, reason="invalid_receipt",
                              now_wall=now)
            return
        digest = Q.frame_digest(receipt)
        slot = Q.slot_of(captured.timestamp())
        last_path = base / P.LAST / (pkey + ".json")
        if locked:
            last = P.read_json_file(last_path)
            if (isinstance(last, dict) and last.get("digest") == digest
                    and last.get("slot") == slot):
                return
        # Without the lock the receiver publishes without comparing (R-11).
        if _publish(ctx, Q, P, data_dir, base, cli_root, receipt) and locked:
            P.atomic_write_json(last_path, {"digest": digest, "slot": slot})
    finally:
        os.close(lock)


def _publish(ctx, Q, P, data_dir, base, cli_root, receipt) -> bool:
    name = P.spool_name(receipt["captured_at"], receipt["receipt_id"])
    tmp = base / (".pub-%s.tmp" % receipt["nonce"])
    data = Q.canonical_bytes(receipt)
    fd = P.open_private(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    renamed = False
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.close(fd)
        fd = None
        publish = P.open_lock(base / P.PUBLISH_LOCK)
        try:
            # Step 1: publish.lock shared (≤0.2 s), then the manifest again.
            if not P.flock_wait(publish, exclusive=False, timeout_s=PUBLISH_LOCK_WAIT_S):
                return False
            if not _authorized(P.read_json_file(P.manifest_path(data_dir)),
                               ctx.registration, cli_root):
                return False
            # Step 2: pre-wake, so a worker owns or awaits the lease first.
            P.request_worker(data_dir, ctx.registration, interpreter=sys.executable,
                             cctally_path=ctx.cctally_path)
            # Step 3: the fence.
            _pause("before_check")
            if ctx.cancelled.is_set():
                ctx.drop = "fence"
                return False
            _pause("after_check")
            # Step 4: rename into spool/, release, wake again.
            os.rename(tmp, base / P.SPOOL / name)
            renamed = True
            ctx.published = True
        finally:
            os.close(publish)
        P.request_worker(data_dir, ctx.registration, interpreter=sys.executable,
                         cctally_path=ctx.cctally_path)
        return True
    finally:
        if fd is not None:
            os.close(fd)
        if not renamed:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ── output ────────────────────────────────────────────────────────────────

def _write_out(ctx, data, until):
    """Write ``data`` to stdout without blocking past ``until``; a sink that
    stops reading is abandoned."""
    import select

    if ctx is not None:
        ctx.wrote_output = True
    view = memoryview(data)
    pipe = _is_pipe_like(1)
    if pipe:
        try:
            _set_nonblocking(1)
        except OSError:
            pass
    while view:
        try:
            written = os.write(1, view[:_CHUNK])
        except (BlockingIOError, InterruptedError):
            left = until - time.monotonic()
            if left <= 0:
                return
            try:
                select.select([], [1], [], left)
            except (OSError, ValueError):
                return
            continue
        except OSError:
            return
        view = view[written:]
        if ctx is not None and written:
            ctx.relayed_any = True
        if time.monotonic() >= until and view:
            return


def _write_timing(ctx):
    if ctx.timing_base is None:
        return
    import json

    import _lib_antigravity_paths as P
    exit_mono, exit_wall = time.monotonic(), time.time()
    # §11.1 step 3: the start and exit instants on both clocks, so the
    # genuine-callback evidence needs nothing outside the receiver.
    entry = {
        "stdin_ms": round(ctx.marks.get("stdin", 0.0) * 1000, 3),
        "capture_ms": round(ctx.marks.get("capture", 0.0) * 1000, 3),
        "total_ms": round((exit_mono - ctx.t0) * 1000, 3),
        "published": ctx.published,
        "drop": ctx.drop,
        "chained": ctx.chain is not None,
        "pid": os.getpid(),
        "start_mono": ctx.t0,
        "exit_mono": exit_mono,
        "start_wall": ctx.wall0 if ctx.wall0 is not None else exit_wall,
        "exit_wall": exit_wall,
    }
    try:
        fd = os.open(os.fspath(ctx.timing_base / P.TIMING_LOG),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NONBLOCK,
                     0o600)
        try:
            os.write(fd, (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


# ── chaining (spec §6.1) ──────────────────────────────────────────────────

def _chain(ctx):
    """Run ``sh -c <original>`` in its own process group and pump stdin to it
    and its stdout back in one selectors loop. Output is buffered up to
    4 MiB and forwarded exactly when the command finishes; beyond 4 MiB it is
    streamed. SIGTERM at 3.6 s and SIGKILL at 3.8 s go to the group."""
    import selectors
    import signal
    import subprocess

    try:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", ctx.chain], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=ctx.saved_err if ctx.saved_err is not None else subprocess.DEVNULL,
            close_fds=True, start_new_session=True)
    except Exception:
        _write_out(ctx, (FALLBACK_LINE + "\n").encode("utf-8"), ctx.stop_at)
        return
    child_in, child_out = proc.stdin.fileno(), proc.stdout.fileno()
    for fd in (child_in, child_out):
        _set_nonblocking(fd)
    if _is_pipe_like(1):
        try:
            _set_nonblocking(1)
        except OSError:
            pass
    sel = selectors.DefaultSelector()
    registered = {}

    def want(fd, events):
        current = registered.get(fd, 0)
        if events == current:
            return True
        try:
            if not events:
                sel.unregister(fd)
                registered.pop(fd, None)
            elif current:
                sel.modify(fd, events)
                registered[fd] = events
            else:
                sel.register(fd, events)
                registered[fd] = events
            return True
        except (OSError, ValueError, KeyError):
            registered.pop(fd, None)
            return False

    pending = bytearray(ctx.payload)
    stdin_open = not ctx.stdin_eof
    stdin_selectable = True
    out_selectable = True
    in_open = True
    out_eof = False
    sink_dead = False
    streaming = False
    buffered = bytearray()
    relay = bytearray()
    term_at = ctx.t0 + CHAIN_TERM_S
    kill_at = ctx.t0 + CHAIN_KILL_S
    termed = killed = False

    def close_child_in():
        nonlocal in_open
        if in_open:
            want(child_in, 0)
            try:
                proc.stdin.close()
            except OSError:
                pass
            in_open = False

    def relay_out():
        nonlocal sink_dead
        try:
            written = os.write(1, relay[:_CHUNK])
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            sink_dead = True
            relay.clear()
            return
        del relay[:written]
        if written:
            ctx.relayed_any = True

    def read_stdin():
        nonlocal stdin_open
        try:
            chunk = os.read(0, _CHUNK)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            chunk = b""
        if chunk:
            pending.extend(chunk)
        else:
            stdin_open = False

    while True:
        now = time.monotonic()
        if not termed and now >= term_at:
            _killpg(proc.pid, signal.SIGTERM)
            termed = True
        if not killed and now >= kill_at:
            _killpg(proc.pid, signal.SIGKILL)
            killed = True
        if out_eof and (not relay or sink_dead):
            break
        if now >= ctx.stop_at:
            break
        if in_open and not pending and not stdin_open:
            close_child_in()
        if in_open:
            want(child_in, selectors.EVENT_WRITE if pending else 0)
        if stdin_open and in_open and stdin_selectable:
            stdin_selectable = want(0, selectors.EVENT_READ)
        elif 0 in registered:
            want(0, 0)
        reading = not out_eof and (not streaming or len(relay) < STREAM_BACKLOG_LIMIT)
        want(child_out, selectors.EVENT_READ if reading else 0)
        if out_selectable:
            out_selectable = want(1, selectors.EVENT_WRITE
                                  if streaming and relay and not sink_dead else 0)
        deadlines = [ctx.stop_at] + ([term_at] if not termed else []) + (
            [kill_at] if not killed else [])
        timeout = max(0.0, min(deadlines) - now)
        polling = (stdin_open and in_open and not stdin_selectable) or (
            streaming and relay and not sink_dead and not out_selectable)
        if polling:
            timeout = min(timeout, 0.005)
        events = sel.select(timeout) if registered else []
        if not registered:
            time.sleep(timeout)
        for key, _mask in events:
            fd = key.fd
            if fd == 0:
                read_stdin()
            elif fd == child_in and in_open:
                try:
                    written = os.write(child_in, pending[:_CHUNK])
                    del pending[:written]
                except (BlockingIOError, InterruptedError):
                    pass
                except OSError:
                    pending.clear()
                    stdin_open = False
                    close_child_in()
            elif fd == child_out:
                try:
                    chunk = os.read(child_out, _CHUNK)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    out_eof = True
                    want(child_out, 0)
                elif streaming:
                    relay.extend(chunk)
                else:
                    buffered.extend(chunk)
                    if len(buffered) > OUTPUT_BUFFER_LIMIT:
                        streaming = True
                        relay.extend(buffered)
                        buffered = bytearray()
            elif fd == 1:
                relay_out()
        if stdin_open and in_open and not stdin_selectable:
            read_stdin()
        if streaming and relay and not sink_dead and not out_selectable:
            relay_out()
    completed = out_eof and not termed
    if completed and not streaming:
        _write_out(ctx, bytes(buffered), ctx.stop_at)
    elif not completed and not ctx.relayed_any:
        _write_out(ctx, (FALLBACK_LINE + "\n").encode("utf-8"), ctx.stop_at)
    try:
        proc.poll()
    except Exception:
        pass


def _killpg(pid, sig):
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


if __name__ == "__main__":
    main()
