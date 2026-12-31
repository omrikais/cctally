"""Dashboard subsystem for cctally (live web server + share endpoints).

Eager I/O sibling: bin/cctally loads this at startup. Owns the
``cctally dashboard`` user-facing surface, the stdlib HTTP +
Server-Sent-Events server, the per-panel DataSnapshot assemblers, the
share-period override pipeline + per-panel share-data builders that
power the dashboard share GUI, the JSON-envelope shape consumed by
the React client, and the bind-config validators that gate LAN
exposure:

- ``cmd_dashboard`` — ``cctally dashboard`` entry point. Resolves
  ``--host`` / ``dashboard.bind`` config / ``--tz`` overrides; binds
  the ``ThreadingHTTPServer``; spins up the snapshot sync thread, the
  update-check thread, and the SSE hub; opens a browser when
  ``--open`` is set; blocks on ``_dashboard_wait_for_signal`` for
  ``SIGINT`` / ``SIGTERM`` (lost-wakeup-proof per #154) then runs
  clean shutdown.
- ``_dashboard_wait_for_signal`` — main-thread shutdown wait built on
  ``signal.set_wakeup_fd`` + ``select`` so a single SIGINT/SIGTERM
  always tears the server down, immune to the ``threading.Event.wait()``
  lost-wakeup race (#154).
- ``DashboardHTTPHandler`` — the stdlib ``BaseHTTPRequestHandler``
  subclass that serves the static React bundle plus the entire
  ``/api/*`` surface (``data``, ``events``, ``sync``, ``refresh``,
  ``settings``, ``doctor``, ``alerts/test``, ``update`` family,
  ``share/*`` family, ``block/<window>``, ``session/<id>``). CSRF +
  Origin-header gating per ``docs/dashboard-gotchas.md``.
- ``SSEHub`` — thread-safe fan-out hub for SSE subscribers. Producers
  call ``publish(snapshot)`` (non-blocking, drops on full client
  queues so a slow browser cannot back-pressure the sync thread);
  consumers ``subscribe()`` for a ``queue.Queue`` and read with
  timeout.
- ``_SnapshotRef`` — thread-safe holder for the current
  ``DataSnapshot`` (read by handlers + SSE publisher; written by the
  sync thread; test-and-clear ``request_sync()`` flag avoids the
  ``threading.Event`` is_set/clear race).
- ``snapshot_to_envelope`` — serializes a ``DataSnapshot`` into the
  JSON envelope the React client consumes. Single source of truth
  for the wire shape; tests assert against it directly.
- ``_session_detail_to_envelope`` — sibling serializer for
  ``GET /api/session/<id>``; rebuilds ``TuiSessionDetail`` for one
  session id at request time.
- ``_dashboard_build_monthly_periods`` / ``_dashboard_build_weekly_periods``
  / ``_dashboard_build_daily_panel`` / ``_dashboard_build_blocks_panel``
  / ``_build_block_detail`` — panel data assemblers consumed by the
  sync thread (bulk rebuild) AND the share-period override pipeline
  (rebuild a single panel against a shifted ``now_utc``).
- ``_empty_dashboard_snapshot`` — minimal ``DataSnapshot`` used at
  startup before the first sync lands; gates the first-paint chrome
  while async DB fan-out is in flight.
- ``_select_current_block_for_envelope`` — picks the right
  ``five_hour_blocks`` row to embed in the envelope's
  ``current_week.five_hour_block`` field (latest open, fall through
  to latest closed if none).
- ``_build_alerts_envelope_array`` — folds percent + 5h alert
  fires (``alerts_settings.weekly_thresholds`` /
  ``five_hour_thresholds``) into the envelope's flat
  ``alerts_settings`` array consumed by the alerts panel.
- ``_format_url`` / ``_discover_lan_ip`` — opener helpers for the
  banner printed at startup; ``_format_url`` quotes IPv6 brackets
  for browser display while ``_resolve_dashboard_bind_for_runtime``
  unwraps them for ``socket.bind``.
- ``_model_breakdowns_to_models`` / ``_compute_intensity_buckets`` —
  envelope transforms (model-breakdown reshape + daily-cell color
  bucketing).
- ``_iso_z`` — formats a datetime as a Zulu ISO string with ``Z``
  suffix; used to keep wire timestamps tz-independent.
- ``_validate_dashboard_bind_value`` / ``_resolve_dashboard_bind_for_runtime``
  / ``_DASHBOARD_BIND_SEMANTIC_ALIASES`` — config validators for
  ``dashboard.bind``. Consumed by ``cmd_dashboard`` at boot and by
  ``_cctally_config.cmd_config`` (CLI + ``POST /api/settings``).
- Share-period override pipeline: ``_SHARE_PANELS_PERIOD_FIXED`` /
  ``_SHARE_PANELS_PERIOD_OVERRIDABLE`` plus
  ``_share_resolve_period`` (kind=current/previous/custom →
  now_override+start_override), ``_share_custom_window_n``
  (derives ``--last`` count from a custom date range),
  ``_share_previous_period_delta`` (per-panel "what does kind=previous
  shift mean?"), ``_share_apply_period_override`` (rebuilds the
  relevant panel field on a new ``DataSnapshot`` via
  ``dataclasses.replace``), and ``_share_apply_content_toggles``
  (post-override mutator for ``reveal-projects`` / hidden-row
  filters).
- Per-panel share-data builders: ``_build_share_panel_data`` is the
  dispatcher; ``_build_weekly_share_panel_data`` /
  ``_build_current_week_share_panel_data`` /
  ``_build_trend_share_panel_data`` /
  ``_build_daily_share_panel_data`` /
  ``_build_monthly_share_panel_data`` /
  ``_build_forecast_share_panel_data`` /
  ``_build_blocks_share_panel_data`` /
  ``_build_sessions_share_panel_data`` produce the
  panel-specific dict the share kernel renders.
- Project-side share helpers: ``_share_top_projects_for_range`` /
  ``_share_per_day_per_project_for_range`` /
  ``_share_per_block_per_project`` aggregate ``session_entries``
  joined to ``session_files`` for the per-project rows; cap at
  ``_SHARE_TOP_PROJECTS_BUILDER_CAP`` per spec.
- ``_share_empty_week_stub`` — empty-current-week placeholder
  consumed by the ``current-week`` and ``weekly`` builders when the
  selected period has no data.

What stays in bin/cctally:
- ``DataSnapshot``, ``RuntimeState``, and every ``Tui*`` dataclass
  (``TuiSessionRow``, ``TuiSessionDetail``, ``TuiPercentMilestone``,
  ``TuiTrendRow``, ``WeeklyPeriodRow``, ``MonthlyPeriodRow``,
  ``BlocksPanelRow``, ``DailyPanelRow``, ``TuiCurrentWeek``,
  ``Block``, ``ForecastOutput``) — SHARED with the TUI vertical
  (Phase F #23 has not landed yet). Both consumers reference these
  types; moving them now would break the upcoming TUI extraction.
  Moved bodies access them via ``c.X`` at call time (Python doesn't
  care whether the callable is a class or a function as long as it
  returns the expected object) — see the ``c = _cctally()``
  accessor pattern below.
- ``_TuiSyncThread`` — shared base class subclassed inline by
  ``_DashboardSyncThread`` inside ``cmd_dashboard`` (L21613 in
  pre-extract bin/cctally) AND used directly by ``cmd_tui`` for its
  own live-rebuild loop. Subclassing requires a real class reference
  at the call site; the moved ``cmd_dashboard`` body resolves it via
  ``c._TuiSyncThread`` so the base class binds at call time.
- All share-CLI helpers (``_share_load_lib``, ``_share_now_utc``,
  ``_share_now_utc_iso``, ``_share_history_recipe_id``,
  ``_share_resolve_version``, ``_share_period_label``,
  ``_share_parse_date_to_dt``, ``_share_display_tz_label``,
  ``_share_iso``, ``_share_validate_args``,
  ``_share_resolve_download_dir``, ``_share_unique_path``,
  ``_resolve_destination``, ``_emit``, ``_share_render_and_emit``,
  ``_share_open_file``) — consumed by every CLI subcommand
  (``cmd_daily``, ``cmd_monthly``, ``cmd_weekly``, ``cmd_report``,
  ``cmd_forecast``, ``cmd_project``, ``cmd_session``,
  ``cmd_five_hour_blocks``) so they must stay alongside those
  ``cmd_*`` functions. The dashboard's per-panel share-data builders
  in this sibling consume them via the module-level shims below.
- All ``_build_<panel>_snapshot`` builders (``_build_report_snapshot``,
  ``_build_daily_snapshot``, ``_build_monthly_snapshot``,
  ``_build_weekly_snapshot``, ``_build_forecast_snapshot``,
  ``_build_project_snapshot``, ``_build_five_hour_blocks_snapshot``,
  ``_build_session_snapshot``) — same reason; consumed by the CLI
  subcommands AND by the share render pipeline.
- ``ORIGINAL_SYS_ARGV`` / ``ORIGINAL_ENTRYPOINT`` /
  ``_UPDATE_WORKER`` — module-level globals that ``cmd_dashboard``
  writes via ``global`` at startup; consumed by the moved
  ``UpdateWorker`` / ``_DashboardUpdateCheckThread`` via
  ``cctally.X`` reads. The ``global`` statement only works in the
  module where the names are declared, so ``cmd_dashboard`` rebinds
  them via the cctally module proxy: ``c = _cctally();
  c.ORIGINAL_SYS_ARGV = list(sys.argv)``.
- ``eprint``, ``now_utc_iso``, ``parse_iso_datetime``, ``open_db``,
  ``load_config``, ``save_config``, ``_now_utc``, ``_command_as_of``,
  ``format_display_dt``,
  ``normalize_display_tz_value``, ``_render_migration_error_banner``,
  ``_aggregate_daily``, ``_aggregate_monthly``, ``_aggregate_weekly``,
  ``_calculate_entry_cost``, ``_canonical_5h_window_key``,
  ``_chip_for_model``, ``_short_model_name``,
  ``_compute_subscription_weeks``, ``_group_entries_into_blocks``,
  ``get_entries``, ``get_claude_session_entries``,
  ``get_latest_usage_for_week``, ``make_week_ref``,
  ``_get_alerts_config``, ``_AlertsConfigError``,
  ``_warn_alerts_bad_config_once``,
  ``_OAUTH_USAGE_DEFAULTS``, ``_load_recorded_five_hour_windows``,
  ``_make_run_sync_now``, ``_make_run_sync_now_locked``,
  ``_build_forecast_json_payload``, ``_build_alert_payload_weekly``,
  ``_build_alert_payload_five_hour``, ``_dispatch_alert_notification``,
  ``doctor_gather_state``, ``sync_cache`` — accessed via the
  ``c = _cctally(); c.X`` accessor inside each moved function or via
  the module-level callable shims below (the shim pattern matches
  ``bin/_cctally_update.py`` precedent — Python sees a bare-name
  call ``eprint(...)``, the call resolves to the shim, the shim
  delegates to ``sys.modules['cctally'].eprint(...)`` at runtime).
- ``UpdateError``, ``UpdateWorker``, ``_DashboardUpdateCheckThread``
  (live in ``_cctally_update`` since Phase F #21; re-exported through
  ``bin/cctally`` so moved dashboard code resolves them via ``c.X``
  at call time).

§5.6 audit on this extraction's monkeypatch surface
(``tests/test_dashboard_*.py`` + ``tests/test_share_*.py``: 19+ distinct
``ns["X"]`` direct-dict reads on moved symbols including
``ns["_SnapshotRef"]``, ``ns["SSEHub"]``, ``ns["DashboardHTTPHandler"]``,
``ns["_format_url"]``, ``ns["_discover_lan_ip"]``,
``ns["_compute_intensity_buckets"]``,
``ns["_dashboard_build_monthly_periods"]``,
``ns["_dashboard_build_weekly_periods"]``,
``ns["_dashboard_build_blocks_panel"]``,
``ns["_dashboard_build_daily_panel"]``,
``ns["_empty_dashboard_snapshot"]``, ``ns["_build_block_detail"]``,
``ns["_select_current_block_for_envelope"]``,
``ns["snapshot_to_envelope"]``, ``ns["_share_resolve_period"]``,
``ns["_share_custom_window_n"]``, ``ns["_share_apply_period_override"]``,
``ns["_share_top_projects_for_range"]``,
``ns["_build_weekly_share_panel_data"]``,
``ns["_build_current_week_share_panel_data"]``,
``ns["_build_daily_share_panel_data"]``,
``ns["_build_monthly_share_panel_data"]``,
``ns["_build_blocks_share_panel_data"]``, ``ns["STATIC_DIR"]``, plus
``monkeypatch.setitem`` mutations on
``_dashboard_build_weekly_periods`` and
``_dashboard_build_blocks_panel``). Forces the **eager
re-export** carve-out per spec §4.8 (same precedent as Phase E
#19/#20 + Phase F #21):

- ``ns["X"]`` reads on dataclass / function / class objects propagate
  via eager re-export; PEP 562 ``__getattr__`` does NOT fire on
  ``ns["X"]`` dict-key access because ``ns`` is the module's
  ``__dict__``, not the module proxy. Re-export at module-load time
  means cctally's ``__dict__`` carries the same object the sibling
  defines.
- ``monkeypatch.setitem(ns, "X", mock)`` mutates cctally's namespace.
  For a moved symbol that is ALSO called bare-name by another moved
  body (e.g. ``DashboardHTTPHandler._serve_api_data`` calls
  ``_dashboard_build_weekly_periods`` via the module-level shim;
  ``cmd_dashboard`` references ``STATIC_DIR`` at call time), the
  internal bare-name lookup resolves in this sibling's ``__dict__``,
  NOT cctally's — so the mock would not propagate. Pattern matches
  Phase D #17/#18 + F #21: every cross-call from one moved function
  to another moved function that's also a monkeypatch target routes
  through ``c.X`` (alias for ``sys.modules['cctally'].X``) at call
  time. The accessor resolves at every call so the latest binding
  wins; mocks propagate without sibling-side patches.

#279 S5 decomposition — four consumer-only ``_cctally_dashboard_*`` siblings
(this module re-imports every moved symbol, so all ``ns["X"]`` reads and
``sys.modules["_cctally_dashboard"].X`` reaches above keep resolving):

- ``_cctally_dashboard_share`` (F1): the five share-CLI accessor shims
  (``_share_load_lib`` … ``_share_iso``), ``_SHARE_POST_MAX_BYTES`` + the
  share-panel period constants, the share-period pipeline + the 20 per-panel
  builders, and the ten share handler methods as ``*_impl(handler, …)`` free
  functions (thin bound delegators stay on ``DashboardHTTPHandler``).
- ``_cctally_dashboard_envelope`` (F2): ``snapshot_to_envelope`` +
  ``_session_detail_to_envelope`` + ``_iso_z`` + ``_compute_intensity_buckets``
  + ``_select_current_block_for_envelope`` + ``_model_breakdowns_to_models`` +
  the five ``_envelope_rows_*`` + ``_ENVELOPE_AXIS_MAPPERS`` +
  ``_build_alerts_envelope_array``.
- ``_cctally_dashboard_cache_report`` (F3): the cache-report snapshot builder
  (``build_cache_report_snapshot`` + its dataclasses / helpers) and the
  ``cache_report`` settings validator cluster.
- ``_cctally_dashboard_conversation`` (F4): the conversation constants
  (``_CONV_SEARCH_KINDS`` / ``_CONV_FIND_KINDS`` / ``_BadConversationFilter`` /
  ``_cached_file_sigs``), the query plumbing, and the eleven
  ``_handle_get_conversation*_impl(handler, …)`` handlers (thin delegators stay
  on the class; the privacy gates + the ``/api/debug/backend`` debug surface
  STAY here).

Each sibling is bootstrapped via ``_ensure_sibling_loaded`` (self-registration
under the ``SourceFileLoader`` harness path) then honest-imported. Moved code
keeps its ``sys.modules["cctally"].X`` reaches verbatim and adds two late-
binding classes: (a) ``sys.modules["_cctally_dashboard"].X`` for symbols tests
patch on THIS module object whose call site moved —
``get_claude_session_entries`` (rebuild-parity + share) and ``open_cache_db``
(conversation-endpoints); (b) ``sys.modules["cctally"].X`` inlines of the
cctally-forwarding accessor shims (spec §2.1 "fully-qualify cross-module refs").

F5 route dispatch: ``do_GET`` / ``do_POST`` / ``do_DELETE`` are table-driven
via ``_GET_ROUTES`` / ``_POST_ROUTES`` / ``_DELETE_ROUTES`` + ``_dispatch`` —
first-match-wins, order + perf-wraps + 404/405/501 fallbacks byte-identical.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md §7.2;
      docs/superpowers/specs/2026-07-10-279-s5-dashboard-split-design.md
"""
from __future__ import annotations

import argparse
import bisect
import _lib_exact_sum
import copy
import contextlib
import dataclasses
import datetime as dt
import functools
import gc
import gzip
import hashlib
import hmac
import io
import json
import math
import os
import pathlib
import queue
import re
import secrets
import shutil
import signal as _signal
import socket
import socketserver
import select
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser as _wb
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from _lib_retained_size import retained_size_bytes


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """Bounded HTTP threads with quiet client-disconnect handling.

    A backgrounded/closed/reloaded dashboard tab hangs up mid-response, so the
    per-request thread's socket write raises one of the "peer went away"
    exceptions, which `socketserver` routes through `handle_error`. On a local
    dashboard that is expected and benign — dumping a socket-write stack trace
    to the user's console for every such disconnect is pure noise (the original
    report was repeated `BrokenPipeError` spam after hours idle). Everything
    else still gets the full traceback via `super().handle_error`.

    `daemon_threads = True` is folded in here (was an inline `srv.*` assignment):
    SSE handler threads may block up to 15s on the keep-alive timeout — let them
    die with the process.
    """

    daemon_threads = True
    request_queue_size = 256
    max_request_threads = 96
    _reject_workers_count = 4
    _reject_queue_size = 256
    _busy_body = b'{"error":"server busy"}'
    _busy_response = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: application/json\r\n"
        b"Cache-Control: no-store\r\n"
        b"Connection: close\r\n"
        + f"Content-Length: {len(_busy_body)}\r\n\r\n".encode("ascii")
        + _busy_body
    )

    def __init__(self, *args, **kwargs):
        self._request_slots = threading.BoundedSemaphore(
            self.max_request_threads)
        self._reject_queue: queue.Queue[socket.socket] = queue.Queue(
            maxsize=self._reject_queue_size)
        self._reject_stop = threading.Event()
        self._reject_start_lock = threading.Lock()
        self._reject_workers: list[threading.Thread] = []
        super().__init__(*args, **kwargs)

    def server_bind(self) -> None:
        """Bind and record the bound address without a reverse-DNS lookup.

        Replaces `http.server.HTTPServer.server_bind`, which sets `server_name`
        to `socket.getfqdn(host)`: a PTR lookup that blocks for the resolver's
        whole timeout where the resolver never answers it (35s measured on a
        LAN runner), before the dashboard can print its URL or serve (#1021).
        Nothing here reads `server_name` as a hostname, so it records the bound
        address as `getsockname()` reports it.
        """
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def _reject_request(self, request: socket.socket) -> None:
        try:
            # Read only the bounded request headers so a close with unread
            # input does not reset a client before it sees the 503. Slow peers
            # are confined to a fixed reject worker, never the accept loop.
            request.settimeout(0.25)
            received = bytearray()
            while b"\r\n\r\n" not in received and len(received) < 8192:
                chunk = request.recv(min(8192 - len(received), 4096))
                if not chunk:
                    break
                received.extend(chunk)
            request.sendall(self._busy_response)
        except OSError:
            pass  # A peer that disconnected cannot receive the overload reply.
        finally:
            self.shutdown_request(request)

    def _reject_loop(self) -> None:
        while not self._reject_stop.is_set():
            try:
                request = self._reject_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._reject_request(request)
            finally:
                self._reject_queue.task_done()

    def _queue_rejection(self, request: socket.socket) -> None:
        with self._reject_start_lock:
            if not self._reject_workers:
                for index in range(self._reject_workers_count):
                    worker = threading.Thread(
                        target=self._reject_loop,
                        name=f"cctally-http-reject-{index}", daemon=True,
                    )
                    worker.start()
                    self._reject_workers.append(worker)
        try:
            self._reject_queue.put_nowait(request)
        except queue.Full:
            # This last-resort reply is nonblocking. It keeps the accept loop
            # responsive even if the bounded reject queue also saturates.
            try:
                request.setblocking(False)
                request.send(self._busy_response)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)

    def process_request(self, request, client_address):
        if not self._request_slots.acquire(blocking=False):
            self._queue_rejection(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def server_close(self):
        self._reject_stop.set()
        while True:
            try:
                request = self._reject_queue.get_nowait()
            except queue.Empty:
                break
            self.shutdown_request(request)
            self._reject_queue.task_done()
        for worker in self._reject_workers:
            worker.join(timeout=0.5)
        super().server_close()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError, socket.timeout)):
            # Client hung up mid-response (or stalled past the handler timeout);
            # benign on a local dashboard. #279 S1 F3 adds socket.timeout.
            return
        super().handle_error(request, client_address)


@dataclass
class _DiagnosisFlight:
    """One exact-scope diagnosis shared by concurrent request threads."""

    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None
    callers: int = 0
    deadline: float = 0.0


class _DiagnosisOverloaded(Exception):
    """The bounded diagnosis admission has no room for another caller."""


class _DiagnosisTimedOut(Exception):
    """A diagnosis did not finish within its flight's deadline."""


class _DiagnosisClientGone(Exception):
    """The requesting peer disconnected while its diagnosis was pending."""


def _diagnosis_peer_gone(connection: socket.socket) -> bool:
    """Check a waiting GET socket without consuming any request bytes."""
    try:
        if not select.select([connection], [], [], 0)[0]:
            return False
        return not connection.recv(
            1, socket.MSG_PEEK | getattr(socket, "MSG_DONTWAIT", 0))
    except (OSError, ValueError):
        return True


def _diagnosis_flight_key(
    scope, transcripts_visible: bool, reveal_projects: bool,
) -> tuple[Any, bool, bool]:
    """The complete build-authorization identity for one diagnosis request.

    ``DiagnosisScope`` is frozen and includes source, account, half-open range,
    effective speed, display timezone and label.  Transcript visibility is a
    separate authorization input to plan stage 1, so it must be part of the
    identity even when every other selector matches.  Project reveal changes
    the response shaping and is included so the admission covers both the
    transient fact populations and their complete wire projection.
    """
    return scope, bool(transcripts_visible), bool(reveal_projects)


class _DiagnosisAdmission:
    """One process-wide diagnosis build with exact-scope single-flight.

    ``ThreadingHTTPServer`` admits one thread per tab/client.  The diagnosis's
    All-provider path can in turn launch an isolated Codex worker and retain
    both providers' largest transient populations.  A process-wide admission
    slot bounds that process tree; the flight table prevents identical queued
    callers from repeating the same read once admitted.  Completed reports are
    never retained, so this adds no stale report cache or periodic work.
    """

    def __init__(self, *, max_callers: int = 32, max_per_key: int = 16,
                 max_keys: int = 8, deadline_seconds: float = 15.0) -> None:
        if min(max_callers, max_per_key, max_keys) < 1 or deadline_seconds <= 0:
            raise ValueError("diagnosis admission limits must be positive")
        self._changed = threading.Condition()
        self._admission = threading.BoundedSemaphore(1)
        self._flights: dict[tuple[Any, bool, bool], _DiagnosisFlight] = {}
        self._callers = 0
        self._max_callers = max_callers
        self._max_per_key = max_per_key
        self._max_keys = max_keys
        self._deadline_seconds = deadline_seconds

    def _finish(self, key, flight, *, result=None, error=None) -> None:
        with self._changed:
            if flight.done.is_set():
                return
            flight.result = result
            flight.error = error
            flight.done.set()
            if self._flights.get(key) is flight:
                del self._flights[key]
            self._changed.notify_all()

    def _produce(self, key, flight, build, bounded_build) -> None:
        remaining = max(0.0, flight.deadline - time.monotonic())
        acquired = self._admission.acquire(timeout=remaining)
        if not acquired:
            self._finish(key, flight, error=_DiagnosisTimedOut())
            return
        # A worker whose retirement the bounded build could not show (#1087
        # §4.10, plan §R G1-G2): its `_RetirementPending`, or the `wait()`s
        # it appended to RETIREMENT after delivering its result.
        retirement = []
        pending = None
        try:
            # A queued flight may have expired while a prior producer held the
            # single process-wide slot. It must never start a late build.
            if flight.done.is_set() or time.monotonic() >= flight.deadline:
                self._finish(key, flight, error=_DiagnosisTimedOut())
                return
            try:
                remaining = max(0.0, flight.deadline - time.monotonic())
                # #787 / #861 spec 5.1: a new thread has no authority; the
                # diagnosis is a read route's work, so its producer reads at
                # the route's `query(interactive)` ceiling.
                with _cctally_core.establish_authority(
                        "query", policy="interactive"), \
                        _cctally_core.operation_boundary("diagnosis"):
                    if bounded_build is not None:
                        result = bounded_build(remaining,
                                               retirement=retirement)
                    else:
                        result = build()
                    _cctally_core.check_publishable()
            except TimeoutError as exc:
                if callable(getattr(exc, "wait", None)):
                    pending = _cctally_core.without_tracebacks(exc).wait
                self._finish(key, flight, error=_DiagnosisTimedOut())
            except BaseException as exc:
                self._finish(
                    key, flight,
                    error=(_DiagnosisTimedOut()
                           if time.monotonic() >= flight.deadline else exc),
                )
            else:
                if time.monotonic() >= flight.deadline:
                    self._finish(key, flight, error=_DiagnosisTimedOut())
                else:
                    self._finish(key, flight, result=result)
        finally:
            # Production passes a bounded worker build that retires its
            # worker tree itself. The slot is released only once that tree is
            # shown retired: at once when the build showed it, otherwise from
            # a daemon thread after the pending retirement's `wait()`, so a
            # worker tree that may still run never has a second started
            # beside it (later flights time out on their own deadlines).
            # Direct in-process builds remain available only to focused unit
            # callers whose producer is known to terminate.
            waits = ([pending] if pending is not None else []) + list(retirement)
            if waits:
                self._release_after(waits)
            else:
                self._admission.release()
            del flight      # as in `run`

    def _release_after(self, waits) -> None:
        def retire():
            try:
                for wait in waits:
                    wait()
            finally:
                self._admission.release()
        try:
            threading.Thread(target=retire, name="cctally-diagnosis-retire",
                             daemon=True).start()
        except BaseException:
            # No thread: this producer, itself a daemon thread, waits.
            retire()

    def run(self, key: tuple[Any, bool, bool], build, *, peer_gone=None,
            bounded_build=None):
        with self._changed:
            flight = self._flights.get(key)
            owner = flight is None
            if self._callers >= self._max_callers:
                raise _DiagnosisOverloaded()
            if owner:
                if len(self._flights) >= self._max_keys:
                    raise _DiagnosisOverloaded()
                flight = _DiagnosisFlight(
                    deadline=time.monotonic() + self._deadline_seconds,
                )
                self._flights[key] = flight
            elif flight.callers >= self._max_per_key:
                raise _DiagnosisOverloaded()
            flight.callers += 1
            self._callers += 1
            self._changed.notify_all()
        try:
            if owner:
                try:
                    threading.Thread(
                        target=self._produce,
                        args=(key, flight, build, bounded_build),
                        name="cctally-diagnosis", daemon=True,
                    ).start()
                except BaseException as exc:
                    self._finish(
                        key, flight,
                        error=_cctally_core.without_tracebacks(exc))
            while not flight.done.is_set():
                if peer_gone is not None and peer_gone():
                    raise _DiagnosisClientGone()
                remaining = flight.deadline - time.monotonic()
                if remaining <= 0:
                    break
                flight.done.wait(min(0.1, remaining))
            if not flight.done.is_set():
                self._finish(key, flight, error=_DiagnosisTimedOut())
            with self._changed:
                if flight.error is not None:
                    raise flight.error
                return flight.result
        finally:
            with self._changed:
                flight.callers -= 1
                self._callers -= 1
                self._changed.notify_all()
            # The flight keeps the error raised here, whose traceback holds
            # this frame (#1104).
            del flight


_DIAGNOSIS_ADMISSION = _DiagnosisAdmission()


class _StaticValidatorCache:
    """Bounded validators for bytes already served by this process."""

    def __init__(self, max_entries: int = 128) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[pathlib.Path, bool],
                                   tuple[tuple[int, ...], str]] = OrderedDict()
        self._max_entries = max_entries

    @staticmethod
    def fingerprint(stat_result: os.stat_result) -> tuple[int, ...]:
        # ctime catches a rewrite that restores size and mtime. Device/inode
        # distinguishes replacement of a mutable-name shell during a build.
        return (stat_result.st_dev, stat_result.st_ino, stat_result.st_size,
                stat_result.st_mtime_ns, stat_result.st_ctime_ns)

    def get(self, key, fingerprint) -> str | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry[0] != fingerprint:
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, key, fingerprint, etag: str) -> None:
        with self._lock:
            self._entries[key] = (fingerprint, etag)
            self._entries.move_to_end(key)
            if len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


_STATIC_VALIDATORS = _StaticValidatorCache()


def _cctally():
    """Resolve the current ``cctally`` module at call-time (spec §5.5)."""
    return sys.modules["cctally"]


class _QuotaProjectionIncompleteUnavailable(BaseException):
    """The unmatchable stand-in `_quota_projection_incomplete_cls` falls back to.

    A `BaseException` subclass nothing raises, so an `except` clause given this
    class matches no exception and the handler below it runs unchanged.
    """


def _quota_projection_incomplete_cls():
    """`QuotaProjectionIncomplete`, resolved at call time (#496 S5b).

    Call-time for the same reason `assert_projection_readable` is imported
    inside its handlers: this module reaches `_cctally_quota` lazily, and an
    `except` clause is evaluated only when an exception is being handled, so a
    module-level import would buy nothing and add an import-order constraint.

    Resolving it is therefore an import evaluated WHILE another exception is
    already propagating, and an `ImportError` raised there would replace the
    original exception and skip the generic handler that owns it. Both failure
    modes answer with an unmatchable sentinel instead, so a resolution failure
    degrades to the generic handler rather than to a different exception. The
    class is deliberately NOT cached across calls: `_cctally_quota` is
    re-imported into a fresh namespace by the test harness, and a cached class
    object from an earlier namespace would stop matching the exception the
    current one raises.
    """
    try:
        import _cctally_quota

        return _cctally_quota.QuotaProjectionIncomplete
    except (ImportError, AttributeError):
        return _QuotaProjectionIncompleteUnavailable


# === Honest imports from extracted homes ===================================
# Spec 2026-05-17-cctally-core-kernel-extraction.md §3.3: kernel symbols
# import from _cctally_core; already-decentralized buckets (X = _lib_*,
# Y = _cctally_*) import from their natural home. These bypass the
# legacy shim pattern entirely.
import _cctally_core
import _lib_data_dir
from _cctally_core import (
    eprint,
    now_utc_iso,
    parse_iso_datetime,
    _now_utc,
    _command_as_of,
    open_db,
    get_latest_usage_for_week,
    make_week_ref,
    _get_alerts_config,
    _AlertsConfigError,
    _get_budget_config,
    _BudgetConfigError,
)
from _lib_display_tz import (
    format_display_dt,
    normalize_display_tz_value,
    _compute_display_block,
)
from _lib_aggregators import (
    _aggregate_daily,
    _aggregate_monthly,
    _aggregate_weekly,
    _new_bucket_acc,
    _fold_entry,
    _finalize_bucket,
)
from _lib_fmt import stable_sum
from _lib_pricing import (_calculate_entry_cost, _chip_for_model,
                          _short_model_name, claude_usage_dict)
from _lib_five_hour import _canonical_5h_window_key, _round_to_ten_minutes
import _lib_five_hour_close
from _lib_subscription_weeks import (
    WeekEvidence, _compute_subscription_weeks, _subscription_anchor_rows,
    _subweek_reset_event_rows,
)
from _lib_blocks import (
    _group_entries_into_blocks,
    pack_recorded_anchors,
    unpack_recorded_anchors,
)
# #279 S2 F3: stdlib-logging chokepoint — server errors reach stderr via
# the real log_error override below (leaf import, no cycle).
import _lib_log
from _lib_dashboard_json import (
    DELIVERY_GATE,
    DeliveryContext,
    VisibleValue,
    dashboard_wire_bound,
    delivery_checkpoint,
    encode_dashboard_json,
    encode_dashboard_json_bytes,
    encode_delivery_template,
    iter_dashboard_json_segments,
)
# #513 S1: the one map that says which settings leaves this endpoint writes,
# which it accepts and ignores, and which it rejects. Pure and import-free, so
# tests/test_config_documentation.py can read the same contract without
# loading the dashboard.
from _lib_dashboard_settings_contract import (
    KNOWN_IGNORED as _SETTINGS_KNOWN_IGNORED,
    SETTINGS_LEAF_DISPOSITIONS,
    SETTINGS_OBJECT_PATHS,
    SETTINGS_REQUIRED_LEAVES,
    SETTINGS_TOP_LEVEL_BLOCKS,
)
from _cctally_config import save_config, _load_config_unlocked
from _cctally_db import _render_migration_error_banner
from _cctally_cache import (
    get_entries as _facade_get_entries, iter_entries, iter_entries_with_id,
    open_cache_db as _raw_open_cache_db,
    open_conversations_db, sync_cache, sync_claude_conversations,
    sync_claude_rollup, discovery_sync, CodexRollupAttributionClock,
    sync_codex_conversations, read_codex_startup_deferral_facts,
    # #780 read-route admission. Imported here so the conversation route module
    # reaches them the same way it reaches `open_conversations_db` — through
    # `sys.modules["_cctally_dashboard"]`, which is the seam its tests patch.
    open_conversations_db_readonly,
    ConversationReaderUnavailable, MaintenanceInProgress,
    SchemaBehind, SchemaAhead, LegacyBridgePending,
    pricing_refusal_cause_phrase,
    _prune_orphaned_cache_entries,
)
from _lib_snapshot_cache import (
    build_cached_group_a,
    bump_generation,
    reset_cache_report_state,
    reset_group_a_state,
    reset_projects_env_state,
    reset_session_cache_state,
    reset_weekref_cost_state,
    _max_id as _snapshot_max_id,
    _reset_sig as _snapshot_reset_sig,
)
# #862 Task B: the owner threads' process-wide CPU pacer.
import _lib_cpu_pacer
import _lib_tick_stats
import _lib_write_io


# === F22a: count the silent Group A cache-open failures (#583 S1 §1.6) =====
# `_group_a_daily_buckets`, `_group_a_weekly_buckets` and
# `_group_a_monthly_buckets` each wrap their cache open (since #787 / #861 the
# `open_cache_query_counted()` query session) in
# `try: … except Exception: return None`, where `None` means "fall back to the
# wide from-scratch fetch". Output stays byte-identical, so no golden moves and
# nothing surfaces — the failure is invisible even to `doctor`.
#
# The count is taken from OUTSIDE those three functions, for two reasons. From
# outside them a `None` return cannot distinguish a disabled cache, an open
# failure and a later fallback, so this wrapper is the only place the open
# failure is observable as itself. And session S5 owns those three helpers, so
# counting here leaves all three byte-for-byte unchanged and leaves no
# overlapping hunk to merge.

_GROUP_A_CACHE_OPENERS = (
    ("_group_a_daily_buckets", "daily"),
    ("_group_a_weekly_buckets", "weekly"),
    ("_group_a_monthly_buckets", "monthly"),
)


def _group_a_cache_failure_kind(code):
    """Which Group A bucket builder owns this code object, or None.

    Matched by ``__code__`` IDENTITY, never by ``co_name``: a name match can be
    satisfied by an unrelated function of the same name, and a diagnostic that
    credits the wrong counter is worse than one that credits none. Resolved
    against the live module globals rather than a memo so it cannot go stale.
    """
    for name, kind in _GROUP_A_CACHE_OPENERS:
        if getattr(globals().get(name), "__code__", None) is code:
            return kind
    return None


def open_cache_db_owner(*args, **kwargs):
    """The owner cache opener (`_cctally_cache.open_cache_db`), for the
    dashboard's owner phases only (#787 / #861 spec 5.7, X14): it may create,
    migrate and recover, so it runs at the `process` authority of an owner
    thread, never under a request ceiling or a snapshot build's query scope.
    """
    return _raw_open_cache_db(*args, **kwargs)


def open_cache_query_counted(*, policy: str = "interactive",
                             codex_milestones: bool = False):
    """A cache.db query session for one read unit, plus the Group A failure
    count (#583 S1 §1.6; #787 / #861 spec 5.7).

    Returns a connection-shaped `HeldSessionConnection` whose ``close()``
    ends the session (AD21: the calling function is the read unit). It never
    creates, migrates or recovers: an unreadable store raises
    `StoreUnavailable`, which every caller already degrades on as an open
    failure.

    The caller is identified BEFORE entering the service frames, so a Group
    A bucket builder's refusal increments its fixed counter exactly once, and
    the original exception is re-raised unchanged. It fails open in both
    directions: on no caller match, or on any failure of the frame
    introspection itself, it increments nothing and still re-raises. A
    diagnostic must never replace the error it was observing.
    """
    try:
        caller = sys._getframe(1).f_code
    except Exception:  # noqa: BLE001 — introspection never blocks the open
        caller = None
    try:
        if codex_milestones:
            # #1215: a cycle published during 050 remains navigable only
            # while this request's own snapshot passes the index's proof.
            return _store_access().held_dashboard_cache()
        return _store_access().held_session("cache", policy=policy)
    except Exception:
        try:
            kind = (_group_a_cache_failure_kind(caller)
                    if caller is not None else None)
            if kind is not None:
                _lib_tick_stats.note_cache_open_failure(kind)
        except Exception:  # noqa: BLE001 — never mask the original failure
            pass
        raise


def _store_access():
    """`_cctally_store_access`, resolved at call time (conftest reloads it)."""
    import _cctally_store_access
    return _cctally_store_access


def _query_held(primary: str, **kwargs):
    """One query read unit over `primary` as a closeable connection
    (`HeldSessionConnection`): stats gets ``sqlite3.Row`` rows, as its owner
    connection did; cache and conversations plain tuples."""
    if primary == "stats":
        kwargs.setdefault("row_factory", sqlite3.Row)
    return _store_access().held_session(primary, **kwargs)


def _reads_through_query() -> bool:
    """Whether this thread reads as a query caller (#787 / #861 spec 5.11):
    a request ceiling or a narrowed query scope, which holds no WRITE. An
    owner phase (`process`) and a thread with no authority keep the owner
    facades, as before."""
    return _store_access().reads_through_query()


def get_entries(range_start, range_end, *, project=None, skip_sync=False,
                account_key=None, consume=None):
    """The dashboard's entry read. Inside a query scope (a request route; a
    snapshot build once it is narrowed) it is a pure query read that never
    syncs (`query_entries`, spec 5.11); in an owner phase it is the owner
    facade, unchanged.

    ``consume`` (#1157 §3.1, internal): fold the entries through this reducer
    inside the read's query session and return its value."""
    cache = _cctally()._load_sibling("_cctally_cache")
    if _reads_through_query():
        return cache.query_entries(
            "entries", range_start, range_end, project=project,
            account_key=account_key, consume=consume)
    if consume is None:
        return _facade_get_entries(range_start, range_end, project=project,
                                   skip_sync=skip_sync,
                                   account_key=account_key)
    return cache.consume_owner_read(
        _facade_get_entries, consume, range_start, range_end,
        project=project, skip_sync=skip_sync, account_key=account_key)


# === #279 S5: consumer-only dashboard siblings ============================
# The share / envelope / cache-report / conversation seams live in four
# ``_cctally_dashboard_*`` siblings (spec §2). They are consumer-only —
# only THIS module imports them at body-time — so, like the S4 ``_lib_*``
# kernels, they were deliberately kept OUT of ``bin/cctally``'s eager
# ``_load_sibling`` block to keep ``bin/cctally`` byte-untouched (re-export
# continuity). Under the ``SourceFileLoader`` harness path (``bin/`` absent
# from ``sys.path``) a bare ``from _cctally_dashboard_X import`` would miss,
# so this pre-registers each sibling ``__file__``-relative first (mirrors
# ``bin/_cctally_record.py``'s ``_ensure_sibling_loaded``). The honest
# ``from _cctally_dashboard_X import (...)`` that follows re-binds every
# moved symbol as an attribute of THIS module, so ``bin/cctally``'s
# re-exports and the direct ``sys.modules["_cctally_dashboard"].X`` reaches
# (TUI, reconcile harness, pytest) keep resolving unchanged.
import importlib.util as _ilu


def _ensure_sibling_loaded(name: str) -> None:
    """Register a NON-eager-loaded ``_cctally_dashboard_*`` sibling in ``sys.modules``.

    The four S5 siblings — ``_cctally_dashboard_share``,
    ``_cctally_dashboard_envelope``, ``_cctally_dashboard_cache_report``,
    ``_cctally_dashboard_conversation`` — are consumer-only and NOT in
    ``bin/cctally``'s eager-load block, so a plain ``from … import`` would
    miss under the ``SourceFileLoader`` harness path (``bin/`` off
    ``sys.path``). Pre-register the sibling ``__file__``-relative first
    (mirrors ``bin/_cctally_record.py:_ensure_sibling_loaded`` and
    ``_cctally_cache._load_lib``); the honest ``from … import`` that
    follows is then a ``sys.modules`` hit in every load context (prod
    script, conftest, harness).
    """
    if name in sys.modules:
        return
    try:
        __import__(name)  # bin/ on sys.path: prod script / conftest / pytest
        return
    except ModuleNotFoundError:
        pass
    _p = os.path.join(os.path.dirname(__file__), f"{name}.py")
    _spec = _ilu.spec_from_file_location(name, _p)
    _mod = _ilu.module_from_spec(_spec)
    sys.modules[name] = _mod
    _spec.loader.exec_module(_mod)


_ensure_sibling_loaded("_cctally_dashboard_cache_report")
from _cctally_dashboard_cache_report import (
    CACHE_REPORT_WINDOW_DAYS,
    CACHE_REPORT_ANOMALY_WINDOW_DAYS,
    CacheReportDailyRow,
    CacheReportBreakdownRow,
    CacheReportTodaySpotlight,
    _cache_report_snapshot_to_dict,
    CacheReportSnapshot,
    _cache_report_load_kernel,
    _cache_report_needed_closed_dates,
    _day_start,
    _cache_report_empty,
    build_cache_report_snapshot,
    _CacheReportSettings,
    _CacheReportConfigError,
    _CACHE_REPORT_ALLOWED_KEYS,
    _validate_cache_report_settings,
)

_ensure_sibling_loaded("_cctally_dashboard_envelope")
from _cctally_dashboard_envelope import (
    snapshot_to_envelope,
    _session_detail_to_envelope,
    _iso_z,
    _compute_intensity_buckets,
    _select_current_block_for_envelope,
    _envelope_rows_weekly,
    _envelope_rows_five_hour,
    _envelope_rows_budget_family,
    _envelope_rows_projected,
    _envelope_rows_project_budget,
    _ENVELOPE_AXIS_MAPPERS,
    _alert_account_resolver,
    _build_alerts_envelope_array,
    _build_meter_rate_change_array,
    _model_breakdowns_to_models,
)

_ensure_sibling_loaded("_cctally_dashboard_sources")
from _cctally_dashboard_sources import (
    SourceCapabilityUnavailable,
    SourceResourceNotFound,
    SourceResourceStale,
    shutdown_codex_source_memory_worker,
    source_detail_lookup,
    source_rows_for_key,
)
from _lib_dashboard_sources import dashboard_resource_key


#: What a Codex block row says about the limits that share its window (#1074).
#: Each is absent, never null, where it does not apply.
_CODEX_BLOCK_POOL_FIELDS = ("model_scoped", "model_pool", "model_pools")


def _source_safe_native_detail(row: Mapping, *, source: str,
                               resource: str, key: str) -> dict[str, Any]:
    """Return a provider-native detail envelope without raw source identity.

    The published source adapter supplies resource-specific normalized facts;
    details deliberately omit display-only labels and every raw identity field.
    This keeps an opaque key opaque while preserving the provider's native
    vocabulary (inclusive Codex tokens, qualified project totals, or quota
    window state).
    """
    common = {"detail_kind": f"{source}_{resource}", "key": key}
    allowed = {
        "session": (
            "label", "project", "started_at", "duration_min", "last_activity",
            "cost_usd", "input_tokens", "cached_input_tokens",
            "output_tokens", "reasoning_output_tokens", "total_tokens", "models",
            "model_breakdowns",
        ),
        "project": (
            "label", "first_seen", "last_seen", "range_start", "range_end",
            "cost_usd", "input_tokens",
            "cached_input_tokens", "output_tokens", "reasoning_output_tokens",
            "total_tokens", "session_count", "sessions_count", "models", "sessions",
        ),
        "block": (
            "label", "start_at", "end_at", "resets_at", "current_percent",
            "orphaned", "is_active", "cost_usd", "model_breakdowns", "forecast",
            "window_minutes", "observed_slot", "milestones",
            *_CODEX_BLOCK_POOL_FIELDS,
        ),
    }[resource]
    common.update({name: row[name] for name in allowed if name in row})
    return common


def _codex_model_breakdowns(rows) -> list[dict[str, Any]]:
    """Copy canonical Codex model totals into the safe dashboard vocabulary."""
    result: list[dict[str, Any]] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        result.append({
            name: row[name]
            for name in (
                "modelName", "inputTokens", "cachedInputTokens", "outputTokens",
                "reasoningOutputTokens", "totalTokens", "cost", "isFallback",
            )
            if name in row
        })
    return result


def _codex_totals_wire(totals) -> dict[str, Any]:
    return {
        "cost_usd": float(getattr(totals, "cost_usd", 0.0)),
        "input_tokens": int(getattr(totals, "input_tokens", 0)),
        "cached_input_tokens": int(getattr(totals, "cached_input_tokens", 0)),
        "output_tokens": int(getattr(totals, "output_tokens", 0)),
        "reasoning_output_tokens": int(getattr(totals, "reasoning_output_tokens", 0)),
        "total_tokens": int(getattr(totals, "total_tokens", 0)),
    }


def _codex_detail_context(snapshot):
    """Open ONE sync-free Codex read context for a detail route (#815).

    Yields exactly one ``DashboardReadContext`` and nothing else. Each resource
    then loads only what it reads.

    The retired ``_codex_detail_inputs`` loaded a full year of qualified Codex
    accounting — ``range_start = now_utc - timedelta(days=365)`` — plus a
    35-day, 1,000-row quota read, before either builder selected a row.
    Measured on the production cache at S9 kickoff, every one of the 216,165
    ``codex_session_entries`` rows falls inside that year predicate, so the
    year bounded nothing and each detail click loaded the whole corpus. The
    block builder received no qualified entries at all and read none, and the
    third value that function yielded — ``_codex_entries_from_qualified(
    qualified)`` — was consumed by neither builder.
    """
    from _cctally_dashboard_sources import (
        DashboardReadContext,
        resolve_dashboard_source_semantics,
    )

    now_utc = getattr(snapshot, "generated_at", None) or _command_as_of()
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    now_utc = now_utc.astimezone(dt.timezone.utc)
    range_start = now_utc - dt.timedelta(days=365)
    config = sys.modules["cctally"].load_config()
    codex_state = snapshot.source_bundle.sources["codex"]
    data = codex_state.data if isinstance(codex_state.data, Mapping) else {}
    periods = data.get("periods") if isinstance(data.get("periods"), Mapping) else {}
    daily = periods.get("daily") if isinstance(periods.get("daily"), Mapping) else {}
    display_tz_name = daily.get("display_tz")
    if not isinstance(display_tz_name, str) or not display_tz_name:
        display_tz_name = "UTC"
    semantics = resolve_dashboard_source_semantics(
        config, display_tz_name=display_tz_name,
    )
    # #787 / #861 (spec 5.12, AD21): detail assembly is one read unit; both
    # stores are query sessions, closed in reverse order of opening.
    cache_conn = open_cache_query_counted()
    try:
        stats_conn = _query_held("stats")
    except BaseException:
        cache_conn.close()
        raise
    try:
        context = DashboardReadContext(
            cache_conn=cache_conn,
            stats_conn=stats_conn,
            range_start=range_start,
            now_utc=now_utc,
            display_tz_name=semantics.display_tz_name,
            week_start_idx=semantics.week_start_idx,
            week_start_name=semantics.week_start_name,
            speed=semantics.speed,
            codex_budget=semantics.codex_budget,
            codex_quota_actual_thresholds=semantics.codex_quota_actual_thresholds,
            codex_quota_projected_thresholds=semantics.codex_quota_projected_thresholds,
            cache_report_anomaly_threshold_pp=semantics.cache_report_anomaly_threshold_pp,
            # #1108 spec §3.2: the published snapshot's read scope (None
            # included); a request path never discovers.
            codex_root_scope=getattr(snapshot, "codex_root_scope", None),
        )
        yield context
    finally:
        stats_conn.close()
        cache_conn.close()


def _codex_generation_metadata_state(snapshot) -> str:
    """The FROZEN generation's typed verdict on qualified project attribution.

    #769 S6 / #781. `metadata_availability` used to be set only by
    `_codex_partial_source_detail`, and that branch was selected by
    `QualifiedMetadataUnavailable` escaping the expensive builder. A path that
    never calls the builder can never raise it, so the status is decided here
    instead, from what the published generation already carries.

    #834 S2 (#828, #829) repoints it from the Projects CAPABILITY to the typed
    `metadata_health`, for two reasons. The capability is decided over the
    generation's ~30-day accounting window while both detail routes read a
    YEAR, so a malformed row aged thirty-one to three hundred and sixty-five
    days set no flag at all and the page rendered in full with that row's cost
    silently absent. And the capability is one boolean, so a deterministically
    unqualifiable row and a health read that FAILED published the same partial
    explanation — the reader was told to rebuild the cache over a transient
    SQLite error.

    An absent or unreadable carrier answers `transient_read_failure` rather
    than `healthy`: the route reaches this only after `source_detail_lookup`
    read the same state, so it is defensive, and a claim of complete
    attribution is the wrong thing to guess.
    """
    try:
        health = snapshot.source_bundle.sources["codex"].metadata_health
    except (AttributeError, KeyError, TypeError):
        return "transient_read_failure"
    if not isinstance(health, Mapping):
        return "transient_read_failure"
    state = health.get("state")
    return state if isinstance(state, str) and state else "transient_read_failure"


def _codex_generation_metadata_partial(snapshot) -> bool:
    """Whether this generation's attribution is anything other than healthy."""
    return _codex_generation_metadata_state(snapshot) != "healthy"


#: What each non-healthy state tells the reader. #834 S2 (#829): these are two
#: different situations with two different remedies, and before the typed
#: carrier they published the same sentence — so a reader met by a transient
#: SQLite error was told to rebuild their Codex cache.
_METADATA_PARTIAL_REASONS = {
    "malformed_row_partial": "Project metadata is unavailable for this item.",
    "transient_read_failure": (
        "This build could not check project metadata health; it will retry on "
        "the next refresh."
    ),
}
#: An unrecognized state is explained as a transient failure rather than left
#: unexplained, matching `_codex_generation_metadata_state`'s own fallback.
_METADATA_UNKNOWN_REASON = _METADATA_PARTIAL_REASONS["transient_read_failure"]


def _metadata_detail_fields(state: str, *, missing: bool) -> dict[str, Any]:
    """The two metadata keys every Codex detail carries, healthy or not.

    #834 S2 (#829). Healthy details used to OMIT both keys, and
    `tests/test_codex_session_detail_rows.py` asserted their absence. They are
    explicitly null now, which is a deliberate wire change: a client cannot
    tell an omitted key from a key this build could not fill, and that is the
    exact ambiguity the typed health result exists to end. The schema bump to
    12 carries it.
    """
    if state == "healthy" or not missing:
        return {"metadata_availability": None, "metadata_reason": None}
    return {
        "metadata_availability": "partial",
        "metadata_reason": _METADATA_PARTIAL_REASONS.get(
            state, _METADATA_UNKNOWN_REASON),
    }


def _build_codex_session_detail(snapshot, row: Mapping, *,
                                key: str) -> dict[str, Any]:
    """Build the session detail from the row the route already looked up.

    #769 S6 / #781. `source_detail_lookup` reads the frozen published bundle
    with no I/O, matches `data["sessions"]["rows"]` by key and enforces account
    ownership. The published row is a strict superset of the accounting fields
    this detail returns, so no accounting query is required — which also means
    no refresh can mix a newer database row into an older published row.

    The retired implementation reloaded a full year of qualified Codex entries,
    rebuilt every session row and linearly rescanned them, recomputing
    `dashboard_resource_key` per row, to find the same row again. It also built
    that key from `row.codex_root` raw while `_session_wire` builds it from
    `identity_path(row.codex_root)`; with an alias active the two constructions
    named different rows and the request 404ed. Serving from the published row
    leaves exactly one construction.

    No read of `private_session_labels` is introduced. That map is populated
    unconditionally and request privacy is applied later to request-local
    envelope copies, so reading it here would bypass the gate. The label
    continues to arrive through the route's existing row merge.
    """
    if not isinstance(row, Mapping) or not row:
        raise SourceResourceNotFound()
    detail: dict[str, Any] = {
        "detail_kind": "codex_session",
        "key": key,
        "last_activity": row.get("last_activity"),
        "cost_usd": row.get("cost_usd"),
        "input_tokens": row.get("input_tokens"),
        "cached_input_tokens": row.get("cached_input_tokens"),
        "output_tokens": row.get("output_tokens"),
        "reasoning_output_tokens": row.get("reasoning_output_tokens"),
        "total_tokens": row.get("total_tokens"),
        "models": list(row.get("models") or ()),
        "model_breakdowns": _codex_model_breakdowns(
            row.get("model_breakdowns") or ()),
    }
    # The same rule the partial branch applied, over the same two inputs: a
    # session is partial only when the generation's attribution is incomplete
    # AND this row resolved no project of its own. Both keys are now always
    # present, null when the session is not partial.
    detail.update(_metadata_detail_fields(
        _codex_generation_metadata_state(snapshot),
        missing=not row.get("project"),
    ))
    return detail


def _build_codex_project_detail(context, *, key: str) -> dict[str, Any]:
    """Serve one Codex project from that project's OWN accounting rows (#815).

    The published project row cannot replace this read, unlike the session
    case: it carries neither `models` nor a per-session breakdown, and it is
    built over roughly thirty calendar days while this detail is built over a
    year, so substituting it would silently change every number reported.
    What the read stops doing is loading the OTHER projects' rows.

    `opaque_project_key` is not reversible and `dashboard_resource_key` is a
    second non-reversible digest over it, so neither identifier becomes a SQL
    predicate. The scoped reader re-derives each candidate's opaque key over
    the metadata tables and this matcher decides, which is why it is a
    predicate rather than a value.
    """
    from _lib_source_analytics import build_codex_project_result
    from _cctally_source_analytics import load_codex_project_scoped_entries

    qualified = load_codex_project_scoped_entries(
        context.range_start,
        context.now_utc + dt.timedelta(microseconds=1),
        speed=context.speed,
        matches_project_key=lambda candidate: (
            dashboard_resource_key("project", "codex", candidate) == key
        ),
        cache_conn=context.cache_conn,
        root_scope=context.codex_root_scope,
    )
    # `blocks` and `allocation_entries` are GONE, and removing them is what
    # makes a scoped read legitimate rather than a silent numeric change. They
    # feed only `quota_attributions`, which this detail has never emitted.
    # There is genuine cross-project allocation: `allocation_entries` supplies
    # the whole root-and-window cost denominator while the project's own
    # entries supply the numerator, so passing the scoped population as
    # `allocation_entries` would set the project's quota share to 100%.
    # Removing the argument is correct; narrowing it is not.
    result = build_codex_project_result(
        qualified,
        range_start=context.range_start,
        range_end=context.now_utc + dt.timedelta(microseconds=1),
        as_of=context.now_utc,
        include_breakdown=True,
    )
    data = result.data
    if data is None:
        raise SourceResourceNotFound()
    for row in data.projects:
        if dashboard_resource_key("project", "codex", row.project_key) != key:
            continue
        selected = tuple(entry for entry in qualified if entry.project_key == row.project_key)
        by_session: dict[str, list[object]] = {}
        for entry in selected:
            by_session.setdefault(entry.conversation_key, []).append(entry)
        sessions = []
        for ordinal, values in enumerate(
            sorted(by_session.values(), key=lambda group: max(item.timestamp for item in group), reverse=True),
            start=1,
        ):
            totals = sys.modules["_lib_source_analytics"]._totals(values)
            sessions.append({
                "label": f"Session {ordinal}",
                "last_activity": max(item.timestamp for item in values).astimezone(dt.timezone.utc).isoformat(),
                **_codex_totals_wire(totals),
            })
        return {
            "detail_kind": "codex_project",
            "key": key,
            "range_start": data.range_start.astimezone(dt.timezone.utc).isoformat(),
            "range_end": data.range_end.astimezone(dt.timezone.utc).isoformat(),
            "first_seen": row.first_seen.astimezone(dt.timezone.utc).isoformat(),
            "last_seen": row.last_seen.astimezone(dt.timezone.utc).isoformat(),
            "session_count": row.session_count,
            **_codex_totals_wire(row.totals),
            "models": [
                {"model": model, **_codex_totals_wire(totals)}
                for model, totals in row.models
            ],
            "sessions": sessions,
        }
    raise SourceResourceNotFound()


def _build_codex_block_detail(context, *, key: str,
                              row: "Mapping | None" = None) -> dict[str, Any]:
    """Serve one Codex quota block from its OWN physical group (#815).

    The candidate is resolved FIRST and the evidence load is scoped to it,
    which inverts the previous ordering for a reason: the candidate supplies
    the coordinates the load is scoped to.

    The retired shape loaded the last 35 days capped at 1,000 rows before this
    ran. That bound is on CARDINALITY, not on the answer — it can return rows
    belonging to windows nobody asked about while dropping rows belonging to
    the window that was asked about, and ``block.observations``,
    ``percent_milestones``, ``quota_freshness`` and ``forecast_quota`` are then
    all recomputed from a set missing members. A group larger than the cap, or
    an already-reset window sorted behind an active one, starved the requested
    window completely and the route answered a spurious 404.
    """
    import _lib_accounts
    from _lib_quota import build_blocks, forecast_quota, percent_milestones, quota_freshness
    from _cctally_quota import (
        assert_projection_readable,
        codex_unit_loading_closure,
        load_codex_quota_observations,
    )
    from _lib_codex_pools import codex_five_hour_election_key
    from _lib_quota_ledger import loading_unit_from_identity

    published = row if isinstance(row, Mapping) else {}
    # BEFORE the SQL, per #496 S5b section 4.7.
    assert_projection_readable(context.stats_conn)
    # PREDICATED ON THE PUBLISHED ROW. The candidate read was `ORDER BY
    # resets_at_utc DESC … LIMIT 250` with no predicate, so a request for a
    # block beyond the 250th most recent was not found at all — and the
    # account constraint below would have shared that cap across accounts.
    # `source_detail_lookup` has already validated and returned the published
    # row, and `_codex_quota_block_rows` builds both that row's `resets_at`
    # field and the resource key from the SAME stored `resets_at_utc`, and its
    # `window_minutes` from the same stored column. A match therefore REQUIRES
    # both to be equal, so filtering on them cannot reject a block the
    # unfiltered scan would have matched.
    predicate = ""
    params: tuple[object, ...] = ()
    published_reset = published.get("resets_at")
    published_minutes = published.get("window_minutes")
    if isinstance(published_reset, str) and published_reset:
        try:
            minutes = int(published_minutes)
        except (TypeError, ValueError):
            minutes = None
        if minutes is not None:
            predicate = " AND resets_at_utc=? AND window_minutes=?"
            params = (published_reset, minutes)
    # #1074: from here on, whether the answer belongs to a row the reader
    # clicked, and so has to agree with it.
    opens_row = bool(predicate)
    # #1108: under a withholding read scope the candidates are resolved on
    # the CURRENT roots first, so a retired root's newer blocks cannot take the
    # 250-row cap; a key found on no current root then resolves over every
    # retained root exactly as before (historical lookup is unchanged).
    scope = getattr(context, "codex_root_scope", None)
    passes: list[tuple[str, tuple[object, ...]]] = []
    if scope is not None and scope.recognized_root_keys:
        current_keys = tuple(sorted(scope.configured_root_keys))
        if current_keys:
            passes.append((
                predicate + " AND source_root_key IN ("
                + ",".join("?" for _ in current_keys) + ")",
                (*params, *current_keys),
            ))
    passes.append((predicate, params))
    # THE ACCOUNT IS PART OF THE BLOCK'S UNIQUENESS BUT NOT OF THE KEY. Two
    # accounts agreeing on root, limit key, slot, window and reset produce one
    # resource key, and the `ORDER BY` alone decided which one this loop
    # returned — so a request qualified to A could be answered with B's block.
    # The published row carries `account_key` only under decoration, and
    # decoration is active only above one REAL account, which is also the only
    # condition under which two blocks can collide. A single-account store
    # therefore takes no predicate and its payload stays byte-identical.
    #
    # #1074: a published row is one ELECTED member of its window, and two
    # members can share its key without the row naming an account. So a clicked
    # row's candidates are read to the end of the pass, by keyset pages, and
    # the list's own election picks among those with its key, a live one before
    # an orphaned one. The first match stays the answer without a row.
    owner = published.get("account_key")
    matched = None
    for pass_predicate, pass_params in passes:
        members: list[tuple] = []
        after: tuple[object, ...] = ()
        while True:
            rows = context.stats_conn.execute(
                "SELECT source_root_key, logical_limit_key, observed_slot, window_minutes, "
                "limit_name, resets_at_utc, current_percent, orphaned_at, account_key, "
                "last_observed_at_utc "
                "FROM quota_window_blocks WHERE source='codex'" + pass_predicate + " "
                + ("AND (source_root_key, logical_limit_key, observed_slot, "
                   "account_key) > (?, ?, ?, ?) " if after else "")
                + "ORDER BY resets_at_utc DESC, source_root_key, logical_limit_key, "
                "observed_slot, account_key LIMIT 250",
                (*pass_params, *after),
            ).fetchall()
            members.extend(rows)
            if not opens_row or len(rows) < 250:
                break
            after = (*rows[-1][:3], rows[-1][8])
        elected = None
        for candidate_row in members:
            candidate = dashboard_resource_key(
                "block", "codex", candidate_row[0], candidate_row[1],
                candidate_row[2], candidate_row[3], candidate_row[5],
            )
            if candidate != key:
                continue
            # The SAME coercion the wire applies (`_codex_quota_block_rows` builds
            # `block_account` as `str(block_account or UNATTRIBUTED)`). The column
            # is `TEXT NOT NULL DEFAULT 'unattributed'` so a NULL is unreachable
            # today, but coercing it to `""` here while the wire published
            # `unattributed` would make the two sides disagree and 404.
            if owner is not None and str(
                candidate_row[8] or _lib_accounts.UNATTRIBUTED
            ) != str(owner):
                continue
            if not opens_row:
                matched = candidate_row
                break
            try:
                observed_at = parse_iso_datetime(
                    str(candidate_row[9]), "codex.block.last_observed_at")
            except ValueError:
                observed_at = None
            rank = (candidate_row[7] is not None, codex_five_hour_election_key(
                candidate_row[1], candidate_row[4], candidate_row[6],
                observed_at))
            if elected is None or rank < elected:
                elected, matched = rank, candidate_row
        if matched is not None:
            break
    if matched is None:
        raise SourceResourceNotFound()
    matched_account = str(matched[8] or _lib_accounts.UNATTRIBUTED)
    reset_at = parse_iso_datetime(str(matched[5]), "codex.block.resets_at")
    # THE ORDER IS LOAD-BEARING. The loader matches RAW stored coordinates, and
    # rows are stored under whichever spelling the provider sent, so the
    # interpreted block tuple has to be converted to its loading unit and then
    # closed over every stored spelling of that unit before it can name a
    # stored row. Passing the interpreted tuple straight through matches
    # nothing and turns this route into a silent 404 generator. The closure
    # (#1071) reaches the `modelPool` key a Spark row is stored under as well
    # as the minute jitter: the unit is pool-free, so a snap-only closure of it
    # asked for the ordinary key alone and rendered a Spark block from the
    # ordinary-key rows whose observed model is Spark — a partial series, or a
    # 404 for a block stored only under the pool key.
    groups = codex_unit_loading_closure(context.cache_conn, {
        loading_unit_from_identity(
            source_root_key=str(matched[0]),
            logical_limit_key=str(matched[1]),
            observed_slot=str(matched[2]),
            window_minutes=int(matched[3]),
            canonical_reset_iso=str(matched[5]),
        ),
    })
    # The whole ACCOUNT-INDEPENDENT group, never pre-filtered by account, so
    # `adopt_unidentified_observations` still sees every witness.
    #
    # `source_root_keys` is the matched block's own root, which NARROWS the
    # loader's root-scoped operator-attribution overlay rather than avoiding
    # it. Spec §9 residual 4 stays open: the overlay still runs, and on the
    # production Codex shape — one root per account — the set it reaches is
    # IDENTICAL to what it reached before, so the narrowing buys nothing on a
    # single-root store. It bounds the overlay only where several roots exist.
    # Spec §3.3 would also have permitted skipping the overlay under a
    # validated non-weekly scope; scoping it is the more conservative of the
    # two, and it is why the residual is narrowed and not closed.
    withheld: list[str] = []
    observations = load_codex_quota_observations(
        source_root_keys=(str(matched[0]),),
        cache_conn=context.cache_conn, withhold_during_recovery=True,
        active_at=context.now_utc,
        physical_groups=groups,
        withheld_reason_out=withheld,
    )
    if opens_row:
        # A reading stored after the page was built is not part of what the
        # reader clicked; the headline below is the row's own for that reason.
        observations = tuple(
            observation for observation in observations
            if observation.captured_at <= context.now_utc)
    matching_observations = tuple(
        observation for observation in observations
        if observation.identity.source_root_key == matched[0]
        and observation.identity.logical_limit_key == matched[1]
        and observation.identity.observed_slot == matched[2]
        and observation.identity.window_minutes == matched[3]
        # CANONICAL, never the raw reset (#416 §4.1). `quota_window_blocks
        # .resets_at_utc` — which `matched[5]` is — became the tolerance-anchored
        # anchor, so a raw comparison here is no longer the same axis: it keeps
        # only the members that happen to spell their reset the way the anchor
        # does, and `block.observations`, `percent_milestones`,
        # `quota_freshness` and `forecast_quota` are then all recomputed from
        # that truncated set — reintroducing the very fragmentation §4.1
        # removes. It is also a 404 generator: this read is BOUNDED (35 days /
        # 1,000 rows) while the anchor was resolved UNBOUNDED at ingest, so
        # whenever the anchor-establishing observation falls outside the bounds
        # — or was another account's, since the anchor group excludes the
        # account deliberately — a raw filter keeps nothing at all and
        # `build_blocks(()) == ()` raises `SourceResourceNotFound`. The line
        # below is already anchor-vs-anchor (`QuotaBlock.resets_at` is the
        # anchor), so both sides now agree.
        and observation.canonical_resets_at == reset_at
    )
    # THE ACCOUNT SELECTS THE BLOCK, NOT ONLY THE CANDIDATE ROW. The load above
    # is deliberately account-independent so `adopt_unidentified_observations`
    # sees every witness, and `build_blocks` keys each block on the full
    # `QuotaWindowIdentity`, which carries `account_key` (`_lib_quota.py:375`).
    # One physical window observed by two accounts therefore yields TWO blocks
    # at the same `resets_at`, and matching on the reset alone returned
    # whichever `identity_sort_key` ordered first — the account ASCENDING
    # (`:547`). The route then rendered the matched row's `current_percent`
    # beside the OTHER account's `observations`, and with them its
    # `milestones`, `forecast` and `freshness`, all of which derive from
    # `block.observations` below.
    #
    # The predicate is the matched candidate row's own account rather than the
    # published `owner`, because `matched[8]` is defined on every path —
    # including an undecorated store and a direct builder call with no
    # published row — and because it is the same row that supplies the rendered
    # `current_percent`, which is what makes the payload internally consistent.
    block = next(
        (
            item for item in build_blocks(matching_observations)
            if item.resets_at == reset_at
            and item.identity.account_key == matched_account
        ),
        None,
    )
    # A listed row whose readings are no longer retained still states what is
    # stored about it. A read WITHHELD while the store recovers is not that.
    if block is None and (withheld or not opens_row):
        raise SourceResourceNotFound()
    common = {
        "detail_kind": "codex_block",
        "key": key,
        "label": matched[4] or "Codex quota",
        "observed_slot": matched[2],
        "window_minutes": matched[3],
        "resets_at": reset_at.astimezone(dt.timezone.utc).isoformat(),
        "current_percent": (
            published.get("current_percent", matched[6])
            if opens_row else matched[6]),
        "orphaned": matched[7] is not None,
    }
    if block is not None and opens_row:
        # A reading captured before the page was built can be stored after it.
        # The series ends at the last reading that has the row's percentage;
        # without one it is not the row's series, and is not shown.
        shown = next((
            index for index in range(len(block.observations), 0, -1)
            if block.observations[index - 1].used_percent
            == common["current_percent"]), None)
        block = None if shown is None else dataclasses.replace(
            block, observations=block.observations[:shown])
    if block is None:
        return {**common, "freshness": "unavailable", "observations": [],
                "milestones": [], "forecast": None}
    forecast = forecast_quota(block.observations, context.now_utc)
    freshness = quota_freshness(block.observations, context.now_utc)
    return {
        **common,
        "freshness": freshness.state,
        "observations": [
            {
                "captured_at": item.captured_at.astimezone(dt.timezone.utc).isoformat(),
                "used_percent": item.used_percent,
                "resets_at": item.resets_at.astimezone(dt.timezone.utc).isoformat(),
            }
            for item in block.observations[-250:]
        ],
        "milestones": [
            {
                "percent": milestone.percent,
                "captured_at": milestone.captured_at.astimezone(dt.timezone.utc).isoformat(),
            }
            for milestone in percent_milestones(block)
        ],
        "forecast": {
            "status": forecast.status,
            "current_percent": forecast.current_percent,
            "projected_percent": forecast.projected_percent,
            "resets_at": (
                forecast.resets_at.astimezone(dt.timezone.utc).isoformat()
                if forecast.resets_at else None
            ),
        },
    }


def _build_codex_source_detail(snapshot, *, resource: str, key: str,
                               row: "Mapping | None" = None) -> dict[str, Any]:
    if resource == "session":
        # #769 S6 / #781. The session detail is served from the published row,
        # so this resource opens no read context at all. #769 S9 / #815 then
        # removed the year-long qualified load from the other two: the block
        # route never read what it loaded, and the project route reads only its
        # own project's rows through `load_codex_project_scoped_entries`. No
        # route pays a year-long unscoped accounting read any more.
        return _build_codex_session_detail(snapshot, row or {}, key=key)
    # THE DEGRADED PATH IS PRESERVED DELIBERATELY (#815, spec §3.1). The
    # year-long qualified load these routes used to share was value-dead for
    # the block route but not BEHAVIOUR-dead: a `QualifiedMetadataUnavailable`
    # raised while qualifying is caught around this builder and routes the
    # request into the published-row partial fallback, so on a store with
    # incomplete Codex metadata both routes degrade today. Deleting the load
    # would have removed that silently. The frozen generation already decided
    # the same question, so it is consulted here instead of being provoked
    # through a read neither route needs.
    #
    # THE GATE COVERS THE PROJECT ROUTE TOO, and deliberately. Restricting it
    # to the block route, as spec §3.1 literally prescribes, would leave a
    # malformed accounting row outside the resolved project raising nothing at
    # all, which makes the disclosure loss larger rather than smaller.
    #
    # WHAT THE TWO WINDOWS ACTUALLY ARE. The generation's accounting window is
    # `context.range_start`, roughly thirty calendar days from
    # `resolve_shared_range(..., n=30)` and at most about thirty-one once the
    # configured Codex budget month widens it. That is a SUBSET of this
    # detail's 365 days, not a superset. Because
    # `_CODEX_PROJECT_METADATA_HEALTH_SQL` mirrors the qualifier's own
    # acceptance rule over the same rows, a partial generation always implies
    # the retired detail read would already have raised, so no request that
    # used to render a full page degrades to a partial one now.
    #
    # THE NARROWING IS IN THE OTHER DIRECTION, and spec §9 records it: a
    # malformed row aged thirty-one to three hundred and sixty-five days used
    # to degrade both detail routes through the year-long load, and it now sets
    # no flag at all — the page renders in full with that row's cost silently
    # absent from the totals.
    # The carrier's own verdict has to TRAVEL with this raise, because this
    # exception is manufactured from the generation rather than thrown by a
    # read. Left to the constructor default (`transient=True`, chosen because
    # an unclassified read failure is safer read as transient), a
    # `malformed_row_partial` generation published the transient retry sentence
    # on every project detail while its own status chip advised the cache
    # rebuild — two surfaces naming opposite remedies for one cause, and the
    # retry was never going to arrive, because `retryable` on that carrier is
    # false. Every deterministic raise site in `_cctally_source_analytics`
    # states `transient` explicitly; so must this one.
    carrier_state = _codex_generation_metadata_state(snapshot)
    if carrier_state != "healthy":
        raise sys.modules["_cctally_source_analytics"].QualifiedMetadataUnavailable(
            "Codex qualified project metadata is unavailable",
            transient=carrier_state == "transient_read_failure",
        )
    for context in _codex_detail_context(snapshot):
        detail = (
            _build_codex_project_detail(context, key=key)
            if resource == "project"
            else _build_codex_block_detail(context, key=key, row=row)
        )
        # Only a HEALTHY generation reaches here — the predicate above raises
        # otherwise — so both keys are published explicitly null rather than
        # omitted. #834 S2 (#829): an omitted key and a key this build could
        # not fill look identical to a client.
        detail.update(_metadata_detail_fields("healthy", missing=False))
        return detail
    raise SourceResourceNotFound()


def _codex_partial_source_detail(snapshot, row: Mapping, *, resource: str,
                                 key: str,
                                 read_failure_transient: "bool | None" = None,
                                 ) -> dict[str, Any]:
    """Keep a published cache-only row usable when project metadata is partial."""
    detail = _source_safe_native_detail(
        row, source="codex", resource=resource, key=key,
    )
    metadata_missing = resource != "session" or not row.get("project")
    # The CAUSE decides here, not the generation carrier. A project or block
    # reaches this fallback because THIS request's year-long live read raised,
    # and a healthy published carrier cannot speak to that: it measured a
    # different read over a different window at a different instant. Consulting
    # it published `metadata_availability: null` over the truncated cache-only
    # payload this function exists to serve, so a degraded serve reported
    # complete attribution. `transient` distinguishes the two remedies exactly
    # as it does on the generation path.
    if read_failure_transient is None:
        state = _codex_generation_metadata_state(snapshot)
    else:
        state = (
            "transient_read_failure" if read_failure_transient
            else "malformed_row_partial"
        )
    detail.update(_metadata_detail_fields(state, missing=metadata_missing))
    if resource == "session":
        detail.setdefault("models", [])
        detail.setdefault("model_breakdowns", [])
    elif resource == "project":
        generated_at = getattr(snapshot, "generated_at", None)
        detail.setdefault("range_start", detail.get("first_seen"))
        detail.setdefault(
            "range_end",
            generated_at.astimezone(dt.timezone.utc).isoformat()
            if isinstance(generated_at, dt.datetime) else detail.get("last_seen"),
        )
        detail.setdefault("models", [])
        detail.setdefault("sessions", [])
    return detail


def _source_safe_claude_session_detail(
    detail, *, key: str, project_key: str | None = None, label: str | None = None,
) -> dict[str, Any]:
    """Adapt the existing Claude session detail builder to S4's safe route."""
    payload = _session_detail_to_envelope(detail)
    return {
        "detail_kind": "claude_session",
        "key": key,
        "label": label or "Claude session",
        "project_label": payload["project_label"],
        "project_key": (
            dashboard_resource_key("project", "claude", project_key)
            if project_key else None
        ),
        "started_utc": payload["started_utc"],
        "last_activity_utc": payload["last_activity_utc"],
        "duration_min": payload["duration_min"],
        "models": payload["models"],
        "input_tokens": payload["input_tokens"],
        "cache_creation_tokens": payload["cache_creation_tokens"],
        "cache_read_tokens": payload["cache_read_tokens"],
        "output_tokens": payload["output_tokens"],
        "cache_hit_pct": payload["cache_hit_pct"],
        "cost_per_model": payload["cost_per_model"],
        "cost_total_usd": payload["cost_total_usd"],
        "privacy_note": (
            "Native session identity and source files are withheld to preserve "
            "opaque identity. Cache rebuild history belongs to the private "
            "conversation-detail surface and is intentionally not exposed by "
            "this qualified accounting route."
        ),
    }


def _source_safe_claude_project_detail(
    detail: Mapping, *, key: str, label: str,
) -> dict[str, Any]:
    """Drop legacy raw bucket/session identifiers from a Claude project drill."""
    return {
        "detail_kind": "claude_project",
        "key": key,
        "label": label,
        "window_weeks": detail.get("window_weeks"),
        "window_start_at": detail.get("window_start_at"),
        "window_end_at": detail.get("window_end_at"),
        "window_cost_usd": detail.get("window_cost_usd"),
        "window_attributed_pct": detail.get("window_attributed_pct"),
        "models": detail.get("models", []),
        "sessions": [
            {
                "key": dashboard_resource_key(
                    "session", "claude", item.get("session_id"),
                ),
                "started_at": item.get("started_at"),
                "last_activity_at": item.get("last_activity_at"),
                "primary_model": item.get("primary_model"),
                "cost_usd": item.get("cost_usd"),
            }
            for item in detail.get("sessions", [])
            if isinstance(item, Mapping)
        ],
        "models_total": detail.get("models_total", 0),
        "sessions_total": detail.get("sessions_total", 0),
    }


def _source_safe_claude_block_detail(detail: Mapping, *, key: str) -> dict[str, Any]:
    """Reuse the shipped block builder while retaining source-safe fields."""
    allowed = (
        "start_at", "end_at", "actual_end_at", "anchor", "is_active",
        "entries_count", "cost_usd", "total_tokens", "input_tokens",
        "output_tokens", "cache_creation_tokens", "cache_read_tokens",
        "cache_hit_pct", "facts_source", "cost_basis", "last_observed_at",
        "models", "burn_rate", "projection", "samples",
    )
    return {
        "detail_kind": "claude_block",
        "key": key,
        **{name: detail[name] for name in allowed if name in detail},
    }


def _owner_resolved_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` refuses a store for a reason its owner resolves (#787 /
    #861 spec 5.11: absent, behind, ahead, a pending recovery or bridge;
    `_cctally_core.OWNER_RESOLVED_REASONS`)."""
    return (isinstance(exc, _cctally_core.StoreUnavailable)
            and exc.reason in _cctally_core.OWNER_RESOLVED_REASONS)


def _source_rebuilding_cls():
    """The refusal a read raises for a provider with no finished read."""
    import _cctally_read_model_serving as serving
    return serving.SourceRebuilding


def _send_source_rebuilding(handler, exc=None) -> None:
    """#862 §5.6: the answer of a route whose provider is being refilled —
    the detail-unavailable shape (503, ``Retry-After``) carrying the
    existing source-availability reason, so a client neither treats the
    row as gone nor shows a partial detail. #1196 §6.8: ``exc`` (the
    ``SourceRebuilding`` refusal) supplies its reason, the failed-walk one
    for a provider a failed refresh holds."""
    import _cctally_read_model_serving as serving
    body = encode_dashboard_json_bytes(
        serving.rebuilding_body() if exc is None
        else serving.rebuilding_body(exc.warning))
    handler.send_response(503)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Retry-After", "1")
    handler.end_headers()
    handler.wfile.write(body)


def _send_detail_unavailable(handler, what: str) -> None:
    """The typed, retryable answer a detail route gives a store that is not
    readable now (spec 5.11, AD10): 503 with ``Retry-After``, never "not
    found" and never the generic failure. The shape `/api/block` sends."""
    body = encode_dashboard_json_bytes({"error": f"{what} unavailable"})
    handler.send_response(503)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Retry-After", "1")
    handler.end_headers()
    handler.wfile.write(body)


def _answer_detail_refusal(handler, exc: BaseException, route: str,
                           what: str) -> bool:
    """Answer a query-layer refusal of a store as `_send_detail_unavailable`
    (#1199): the detail exists or not, this read could not tell. A store its
    owner resolves is handed to it, as on `/api/project`. False, with nothing
    sent, for corruption and for every other failure."""
    refusal = _store_access().query_refusal(exc)
    if refusal is None:
        return False
    if _owner_resolved_refusal(refusal):
        _cctally_core.notify_owner(
            refusal.store, _cctally_core.Readiness(
                refusal.store, False, refusal.reason, frozenset()))
    handler.log_message("%s store not ready: %s", route, refusal.reason)
    _send_detail_unavailable(handler, what)
    return True


def _claude_session_row_for_source_key(snapshot, key: str):
    for row in getattr(snapshot, "sessions", ()) or ():
        session_id = getattr(row, "session_id", None)
        if isinstance(session_id, str) and session_id and (
            dashboard_resource_key("session", "claude", session_id) == key
        ):
            return row
    return None


def _claude_session_id_for_source_key(snapshot, key: str) -> str | None:
    """Resolve a qualified session key without exposing its native identity.

    The published source bundle contains the bounded dashboard rows.  A project
    drill can legitimately link to a recent session outside that panel slice,
    so fall back to the compact ``session_files`` identity index and compare
    opaque hashes.  This never scans transcript entries or returns a raw ID to
    the client.
    """
    row = _claude_session_row_for_source_key(snapshot, key)
    if row is not None:
        return getattr(row, "session_id", None)
    try:
        conn = open_cache_query_counted()
    except _cctally_core.StoreUnavailable as exc:
        # #787 / #861 spec 5.11: "detail routes never turn unavailability
        # into 'not found'". A store that cannot be read now (the owner
        # resolving it, maintenance, contention, an unusable store) is
        # answered retryably by the route; corruption keeps its path.
        if exc.reason != "corrupt":
            raise
        return None
    except (sqlite3.DatabaseError, OSError):
        return None
    try:
        rows = conn.execute(
            "SELECT DISTINCT session_id FROM session_files "
            "WHERE session_id IS NOT NULL AND session_id <> '' "
            "ORDER BY session_id"
        )
        for (session_id,) in rows:
            if (
                isinstance(session_id, str)
                and dashboard_resource_key(
                    "session", "claude", session_id,
                ) == key
            ):
                return session_id
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return None


def _claude_project_key_for_path(snapshot, project_path: object) -> str | None:
    """Map one private project path back to its public display key."""
    if not isinstance(project_path, str) or not project_path:
        return None
    env = getattr(snapshot, "projects_envelope", None)
    if not isinstance(env, Mapping):
        return None
    candidates: list[object] = []
    current = env.get("current_week")
    if isinstance(current, Mapping):
        candidates.extend(current.get("rows") or ())
    trend = env.get("trend")
    if isinstance(trend, Mapping):
        candidates.extend(trend.get("projects") or ())
    for row in candidates:
        if not isinstance(row, Mapping) or row.get("bucket_path") != project_path:
            continue
        project_key = row.get("key")
        if isinstance(project_key, str) and project_key:
            return project_key
    return None


def _claude_aggregate_project_rows(snapshot) -> "tuple":
    """The published bounded project rows, or an empty tuple.

    They live on the frozen source bundle rather than on the legacy envelope,
    and a provider whose bounded fold failed publishes none.
    """
    bundle = getattr(snapshot, "source_bundle", None)
    try:
        data = bundle.sources["claude"].data
    except (AttributeError, KeyError, TypeError):
        return ()
    if not isinstance(data, Mapping):
        return ()
    projects = data.get("projects")
    aggregate = projects.get("aggregate") if isinstance(projects, Mapping) else None
    rows = aggregate.get("rows") if isinstance(aggregate, Mapping) else None
    return tuple(rows) if isinstance(rows, (list, tuple)) else ()


# The window sizes `GET /api/source/<source>/project/<key>?weeks=N` accepts.
PROJECT_WINDOW_WEEKS_CHOICES = (1, 4, 8, 12)


def resolve_aggregate_project_window_weeks(
    requested: int, *, shared_start_at: object, current_week_start_at: object,
    interval_starts: object = None,
) -> int:
    """The drill window a row published by the All ranking must resolve with.

    The two windows are anchored differently and one does not contain the
    other. The ranking is ``n`` calendar days ending today. The drill is
    ``weeks_back`` weeks anchored at the CURRENT MONDAY —
    ``[cw_start - 7 * (weeks_back - 1), cw_start + 7)`` — so at the default four
    weeks it reaches twenty-one days before that Monday, which is twenty-one to
    twenty-seven days before today. Against a thirty-day ranking that leaves up
    to nine days at the start of the ranking window ranked and undrillable: a
    row published at a real dollar figure opens a modal reporting
    ``window_cost_usd: 0.0`` and no sessions.

    So the window is the SMALLEST accepted choice whose span reaches the
    resolved shared start, and never narrower than the caller asked for. When
    NO accepted choice reaches it — a shared start further back than twelve
    weeks before the current Monday — the widest choice is returned instead,
    which is the closest the accepted set can come rather than a span that
    reaches. It is not silent either way: ``window_weeks`` is in the payload
    and the detail states the resolved span it covered, so a window that falls
    short says so rather than implying it reached. When either bound is
    unresolvable the caller's value stands, because guessing a wider window
    over an unknown range would state a span nothing established.

    Pure. ``_build_claude_source_detail`` supplies the two bounds.
    """
    if not isinstance(shared_start_at, str) or not isinstance(
        current_week_start_at, str,
    ):
        return requested
    try:
        shared_start = parse_iso_datetime(
            shared_start_at, "aggregates.range.start_at",
        )
        cw_start = parse_iso_datetime(
            current_week_start_at, "projects.current_week.week_start_at",
        )
    except ValueError:
        return requested
    # #750 S4 §4.7: a choice's span comes from the SELECTED INTERVAL
    # IDENTITIES when the caller has them. `cw_start - 7 * (weeks - 1)` assumes
    # every cycle is seven calendar days, and a credited week adds a cycle
    # WITHOUT adding seven days — so the arithmetic can decide that four cycles
    # cover a shared start the last four emitted intervals do not reach. The
    # instants are `projects.trend.weeks[].week_start_at`, oldest first. Absent
    # or unparseable, the seven-day walk stands: it is what an envelope
    # predating that field supports, and it is unchanged there.
    parsed_starts: list = []
    if isinstance(interval_starts, (list, tuple)):
        for value in interval_starts:
            if not isinstance(value, str):
                continue
            try:
                parsed_starts.append(parse_iso_datetime(
                    value, "projects.trend.week_start_at"))
            except ValueError:
                continue
        parsed_starts.sort()

    def _span_start(weeks: int) -> "dt.datetime":
        if len(parsed_starts) >= weeks:
            return parsed_starts[-weeks]
        return cw_start - dt.timedelta(days=7 * (weeks - 1))

    covering = [
        weeks for weeks in PROJECT_WINDOW_WEEKS_CHOICES
        if _span_start(weeks) <= shared_start
    ]
    if not covering:
        return max(PROJECT_WINDOW_WEEKS_CHOICES[-1], requested)
    return max(min(covering), requested)


def _published_aggregate_start_at(snapshot) -> object:
    """``sources.all.data.aggregates.range.start_at``, or ``None``."""
    bundle = getattr(snapshot, "source_bundle", None)
    try:
        data = bundle.sources["all"].data
    except (AttributeError, KeyError, TypeError):
        return None
    if not isinstance(data, Mapping):
        return None
    aggregates = data.get("aggregates")
    published = (
        aggregates.get("range") if isinstance(aggregates, Mapping) else None
    )
    return published.get("start_at") if isinstance(published, Mapping) else None


def _project_window_weeks_for_key(snapshot, key: str, requested: int) -> int:
    """Widen the drill window for a key the All ranking published.

    A key absent from the published aggregate rows was not ranked over the
    shared range, so nothing about that range describes it and the caller's
    window stands unchanged.
    """
    if not any(
        isinstance(row, Mapping) and row.get("key") == key
        for row in _claude_aggregate_project_rows(snapshot)
    ):
        return requested
    env = getattr(snapshot, "projects_envelope", None)
    current = env.get("current_week") if isinstance(env, Mapping) else None
    trend = env.get("trend") if isinstance(env, Mapping) else None
    weeks = trend.get("weeks") if isinstance(trend, Mapping) else None
    return resolve_aggregate_project_window_weeks(
        requested,
        shared_start_at=_published_aggregate_start_at(snapshot),
        current_week_start_at=(
            current.get("week_start_at") if isinstance(current, Mapping) else None
        ),
        interval_starts=[
            w.get("week_start_at") for w in (weeks or ())
            if isinstance(w, Mapping)
        ],
    )


def _claude_project_key_for_source_key(snapshot, key: str) -> str | None:
    env = getattr(snapshot, "projects_envelope", None)
    candidates: list[object] = []
    if isinstance(env, Mapping):
        current = env.get("current_week")
        if isinstance(current, Mapping):
            candidates.extend(current.get("rows") or ())
        trend = env.get("trend")
        if isinstance(trend, Mapping):
            candidates.extend(trend.get("projects") or ())
    for row in candidates:
        if not isinstance(row, Mapping):
            continue
        project_key = row.get("key")
        if isinstance(project_key, str) and project_key and (
            dashboard_resource_key("project", "claude", project_key) == key
        ):
            return project_key
    # #556 S2 remediation: there is deliberately NO fallback to the published
    # aggregate rows here. A retained bundle outlives the per-tick envelope
    # rebuild, so its labels can be stale, and `_project_detail_for_window`
    # resolves whatever this returns against the CURRENT envelope. Labels are
    # population-sensitive, so a stale label either misses there anyway — the
    # same 404, reached one step later — or names a DIFFERENT bucket and serves
    # another project's sessions under this key. A guarded fallback would be
    # dead code besides: the aggregate key is minted from its label by the same
    # rule the loop above inverts, so any label the current envelope still
    # carries has already matched.
    return None


def _claude_block_start_for_published_row(row: Mapping, key: str) -> dt.datetime | None:
    """The start of the Claude block that the published row ``row`` names.

    #1153: ``source_detail_lookup`` has already matched ``row`` to ``key``,
    its provider and its account, so the published row is the authority for
    which block the key names. The detail therefore no longer scans
    ``snapshot.blocks_panel``: that scan passed a parsed datetime to the
    key builder, which refuses one, so every block after the first answered
    400; and a panel rebuilt beside a retained earlier bundle need not hold
    every published row's block.

    The key was minted from the row's published start string
    (``_tui_project_claude_source_data``). Re-deriving it confirms the row
    was minted from that start, not from the ordinal fallback a row without
    a start carries.
    """
    raw_start = row.get("start_at") if isinstance(row, Mapping) else None
    if not isinstance(raw_start, str) or not raw_start:
        return None
    if dashboard_resource_key("block", "claude", raw_start) != key:
        return None
    try:
        start_at = parse_iso_datetime(raw_start, "source.block.start_at")
    except ValueError:
        return None
    return start_at.astimezone(dt.timezone.utc)


class _ClaudeBlockListing(NamedTuple):
    """The listing a Claude block detail is answered for (#1168): its packed
    recorded anchors, None for a lookup of today's readings, and, when the
    listing is no longer current, the row the detail must still match."""

    anchors: "tuple | None"
    retained_row: "Mapping | None"


def _claude_block_listing(snapshot, start_at: dt.datetime,
                          key: "str | None" = None) -> _ClaudeBlockListing:
    """The listing that names the Claude block starting at ``start_at``.

    ``_load_recorded_five_hour_windows`` resolves conflicting recorded resets
    with a selection that depends on the interval it is given and on every
    reading recorded so far, so selecting again at request time can regroup
    a listed block (#1153, #1168). A listed block is therefore grouped with
    the anchors its own listing was grouped with.

    ``key`` names a row of the published (All view) listing. A build that
    could not refresh Claude keeps the prior listing beside a newer panel;
    the row is then answered from its own listing's anchors, or
    `SourceResourceStale` is raised. Without a key only the current panel is
    asked: a start it does not show is looked up in the readings around the
    block, whatever a retained listing shows, so a saved link or an alert
    keeps its meaning."""
    current_rows = [
        row for row in getattr(snapshot, "blocks_panel", ()) or ()
        if _utc_instant_or_none(getattr(row, "start_at", None)) == start_at]
    current = _ClaudeBlockListing(
        getattr(snapshot, "blocks_panel_anchors", None)
        if current_rows else None, None)
    if key is None:
        return current
    bundle = getattr(snapshot, "source_bundle", None)
    rows = source_rows_for_key(bundle, "claude", "block", key)
    if not rows or _utc_instant_or_none(rows[0].get("start_at")) != start_at:
        raise SourceResourceStale()
    row = rows[0]
    if ("claude" not in getattr(snapshot, "retained_providers", ())
            and any(_claude_block_identity(vars(shown))
                    == _claude_block_identity(row)
                    and shown.cost_usd == row["cost_usd"]
                    for shown in current_rows)):
        return current
    anchors = (bundle.sources["claude"].clock_data or {}).get(
        _cctally()._cctally_tui._CLAUDE_BLOCK_ANCHORS_KEY)
    # Rows that share a start share their key, so it does not say which one
    # was opened.
    if anchors is None or len(rows) > 1:
        raise SourceResourceStale()
    return _ClaudeBlockListing(anchors, row)


def _claude_block_anchors(listing: _ClaudeBlockListing, start_at: dt.datetime,
                          end_at: dt.datetime) -> dict:
    """The anchor arguments to group ``listing``'s block with."""
    if listing.anchors is not None:
        return unpack_recorded_anchors(listing.anchors)
    recorded_windows, block_start_overrides, canonical_intervals = (
        _load_recorded_five_hour_windows(
            start_at - BLOCK_DURATION, end_at + BLOCK_DURATION,
            raise_refusal=True))
    return {
        "recorded_windows": recorded_windows,
        "block_start_overrides": block_start_overrides,
        "canonical_intervals": canonical_intervals,
    }


def _claude_block_identity(block: Mapping) -> tuple:
    """A listed or detailed block's start and end instants and its anchor
    kind."""
    return (_utc_instant_or_none(block["start_at"]),
            _utc_instant_or_none(block["end_at"]), block["anchor"])


def _require_block_as_listed(detail: Mapping, row: "Mapping | None") -> None:
    """Raise `SourceResourceStale` unless ``detail`` is the block the
    retained ``row`` states (None: the listing is current, nothing to check).

    The entries are read at request time, and the total is the one figure the
    row states about them. A row published as active may have grown since:
    another process ingests into the open block all the time."""
    if row is None:
        return
    growth = detail["cost_usd"] - row["cost_usd"]
    if (_claude_block_identity(detail) != _claude_block_identity(row)
            or not (abs(growth) <= 1e-9 or (row["is_active"] and growth > 0))):
        raise SourceResourceStale()


def _utc_instant_or_none(raw: object) -> dt.datetime | None:
    """``raw`` parsed as an instant in UTC (naive read as UTC, not as the
    host zone), or None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def _held_snapshot_or_none(handler):
    """The handler's current snapshot, or None when none is installed."""
    ref = getattr(handler, "snapshot_ref", None)
    return ref.get() if ref is not None else None


def _build_claude_source_detail(
    snapshot, *, resource: str, key: str, row: Mapping,
    window_weeks: int = 4,
) -> dict[str, Any]:
    """Map a bounded legacy row to its existing, cache-only detail builder."""
    now_utc = getattr(snapshot, "generated_at", None) or _command_as_of()
    if resource == "session":
        session_row = _claude_session_row_for_source_key(snapshot, key)
        session_id = (
            getattr(session_row, "session_id", None)
            if session_row is not None
            else _claude_session_id_for_source_key(snapshot, key)
        )
        if not isinstance(session_id, str) or not session_id:
            raise SourceResourceNotFound()
        detail = sys.modules["cctally"]._tui_build_session_detail(
            session_id, now_utc=now_utc,
        )
        if detail is None:
            raise SourceResourceNotFound()
        project_key = (
            getattr(session_row, "project_key", None)
            if session_row is not None
            else _claude_project_key_for_path(
                snapshot, getattr(detail, "project_path", None),
            )
        )
        return _source_safe_claude_session_detail(
            detail,
            key=key,
            project_key=project_key,
            label=str(row.get("title") or row.get("label") or "Claude session"),
        )

    if resource == "project":
        project_key = _claude_project_key_for_source_key(snapshot, key)
        if project_key is None:
            raise SourceResourceNotFound()
        # #556 S2 remediation: a row the All ranking published states a figure
        # over the shared range, so its detail has to reach that range. The
        # default four-week drill is anchored at the current Monday and misses
        # up to nine days at the start of a thirty-day ranking.
        window_weeks = _project_window_weeks_for_key(
            snapshot, key, window_weeks,
        )
        # One read unit (AD21): stats with cache attached read-only as
        # `cache_db`, the TEMP views inside the session; its close drops them.
        conn = _query_held("stats", attach=("cache",))
        try:
            conn.execute("CREATE TEMP VIEW session_entries AS SELECT * FROM cache_db.session_entries")
            conn.execute("CREATE TEMP VIEW session_files AS SELECT * FROM cache_db.session_files")
            # #862 T12 (§5.8): the route's own matching Claude cut.
            with _rm_query().route_cut(("claude",)):
                detail = _project_detail_for_window(
                    conn,
                    project_key=project_key,
                    weeks_back=window_weeks,
                    now_utc=now_utc,
                    current_week=getattr(snapshot, "current_week", None),
                    projects_envelope=getattr(
                        snapshot, "projects_envelope", None),
                )
        finally:
            conn.close()
        if detail is None:
            raise SourceResourceNotFound()
        return _source_safe_claude_project_detail(
            detail, key=key, label=project_key,
        )

    start_at = _claude_block_start_for_published_row(row, key)
    if start_at is None:
        raise SourceResourceNotFound()
    listing = _claude_block_listing(snapshot, start_at, key)
    end_at = start_at + BLOCK_DURATION
    cache_conn = open_cache_query_counted()
    try:
        entries = list(iter_entries(cache_conn, start_at, end_at))
    finally:
        cache_conn.close()
    entry_membership: dict[int, list[UsageEntry]] = {}
    blocks = _group_entries_into_blocks(
        entries,
        mode="auto",
        **_claude_block_anchors(listing, start_at, end_at),
        now=now_utc,
        _entry_membership=entry_membership,
    )
    target = next(
        (block for block in blocks if not block.is_gap and block.start_time == start_at),
        None,
    )
    if target is None:
        raise SourceResourceStale()
    block_entries = entry_membership[id(target)]
    # #1153: the same retained facts `/api/block` serves, so a frozen block's
    # issued key answers the accounting its panel row and modal show rather
    # than a recomputation over cache contents that grew after the close.
    detail = _build_block_detail(
        target, block_entries,
        frozen_facts=_retained_block_facts_or_none(
            target, raise_refusal=True),
    )
    _require_block_as_listed(detail, listing.retained_row)
    return _source_safe_claude_block_detail(detail, key=key)


def build_source_detail(*, snapshot, source: str, resource: str,
                        key: str, window_weeks: int = 4,
                        account: "str | None" = None) -> dict[str, Any]:
    """Resolve one qualified opaque key to a provider-native read-only detail.

    The frozen published bundle is the first bounded key index.  Claude then
    invokes the existing detail builders with cache-only reads; Codex returns
    the native S1-S3 adapter detail without a Claude fallback or a rollout
    parse.  Every branch preserves the generic handler errors above it.

    ``account`` (#341 Task 4): the modal-captured account qualifier. When set,
    ``source_detail_lookup`` verifies row ownership before returning, so an
    account-focused modal can never surface another account's row.
    """
    try:
        row = source_detail_lookup(
            snapshot.source_bundle, source, resource, key, account=account,
        )
    except SourceResourceNotFound:
        # A Claude project drill can expose a recent session outside the
        # dashboard panel's bounded published slice.  The provider adapter
        # resolves that opaque key against session_files below; all other
        # resources retain the strict frozen-bundle membership gate.
        if source != "claude" or resource != "session":
            raise
        row = {}
    if source == "claude":
        return _build_claude_source_detail(
            snapshot,
            resource=resource,
            key=key,
            row=row,
            window_weeks=window_weeks,
        )
    try:
        detail = _build_codex_source_detail(
            snapshot, resource=resource, key=key, row=row,
        )
        if resource == "session":
            for field in ("label", "project", "started_at", "duration_min"):
                detail[field] = row.get(field)
        elif resource == "project":
            detail["label"] = row.get("label")
        elif resource == "block":
            for field in (
                "label", "start_at", "end_at", "is_active", "cost_usd",
                "model_breakdowns",
            ):
                detail[field] = row.get(field)
            detail.update({
                name: row[name] for name in _CODEX_BLOCK_POOL_FIELDS
                if name in row})
        return detail
    except sys.modules["_cctally_source_analytics"].QualifiedMetadataUnavailable as exc:
        return _codex_partial_source_detail(
            snapshot, row, resource=resource, key=key,
            read_failure_transient=bool(getattr(exc, "transient", True)),
        )

_ensure_sibling_loaded("_cctally_dashboard_share")
from _cctally_dashboard_share import (
    # accessor shims (still forward late-binding to sys.modules["cctally"])
    _share_load_lib,
    _share_now_utc,
    _share_now_utc_iso,
    _share_history_recipe_id,
    _share_iso,
    # constants
    _SHARE_POST_MAX_BYTES,
    _SHARE_PANELS_PERIOD_FIXED,
    _SHARE_PANELS_PERIOD_OVERRIDABLE,
    _SHARE_TOP_PROJECTS_BUILDER_CAP,
    # share-period pipeline + per-panel builders
    _share_resolve_period,
    _share_custom_window_n,
    _share_previous_period_delta,
    _share_apply_period_override,
    _share_apply_content_toggles,
    _share_top_projects_for_range,
    _share_per_day_per_project_for_range,
    _share_per_block_per_project,
    _build_share_panel_data,
    _share_empty_week_stub,
    _build_weekly_share_panel_data,
    _build_current_week_share_panel_data,
    _build_trend_share_panel_data,
    _build_daily_share_panel_data,
    _build_monthly_share_panel_data,
    _build_forecast_share_panel_data,
    _build_blocks_share_panel_data,
    _build_sessions_share_panel_data,
    _build_projects_share_panel_data,
    # handler impls (the ten thin class delegators call these)
    _share_load_templates_module_impl,
    _handle_share_templates_get_impl,
    _handle_share_render_post_impl,
    _handle_share_compose_post_impl,
    _handle_share_presets_get_impl,
    _handle_share_presets_post_impl,
    _handle_share_presets_rename_post_impl,
    _handle_share_presets_delete_impl,
    _handle_share_history_get_impl,
    _handle_share_history_post_impl,
    _handle_share_history_delete_impl,
)

_ensure_sibling_loaded("_cctally_dashboard_conversation")
from _cctally_dashboard_conversation import (
    # constants / helpers
    _CONV_SEARCH_KINDS,
    _CONV_FIND_KINDS,
    _BadConversationFilter,
    _cached_file_sigs,
    # query plumbing + handler impls (the class delegators call these)
    _conversation_query_impl,
    _parse_search_kind_impl,
    _run_conversation_query_impl,
    _parse_conversation_filters_impl,
    _handle_get_conversations_impl,
    _handle_get_conversations_facets_impl,
    _handle_get_conversation_detail_impl,
    _handle_get_conversation_events_impl,
    _handle_get_conversation_search_impl,
    _handle_get_conversation_payload_impl,
    _handle_get_conversation_outline_impl,
    _handle_get_conversation_outline_transfer_impl,
    _handle_delete_conversation_outline_transfer_impl,
    _handle_get_conversation_prompts_impl,
    _handle_get_conversation_export_impl,
    _handle_get_conversation_anon_map_impl,
    _handle_get_conversation_find_impl,
    _handle_get_conversation_media_impl,
)


# #268 Group A cached-bucket path master switch. Normally True: the
# calendar builders (daily / monthly / weekly) assemble their per-bucket
# aggregates through the module-level BucketCache and recompute only the
# current/dirty slice. Flip to False to force the from-scratch wide-fetch
# path (the pre-#268 behavior) — the parity tests toggle it to prove the
# cached and from-scratch rebuilds are byte-identical, and the builders
# fall back to it automatically if the cache DB can't be opened.
_GROUP_A_CACHE_ENABLED = True


# === Module-level back-ref shims for helpers that STAY in bin/cctally ======
# Each shim resolves ``sys.modules['cctally'].X`` at CALL TIME (not bind
# time), so monkeypatches on cctally's namespace propagate into the moved
# code unchanged. `load_config` and `get_claude_session_entries` STAY as
# shims even though their natural homes are decentralized (_cctally_config
# / _cctally_cache) — tests monkeypatch them via `ns["X"]` (21 sites total,
# audited 2026-05-17); direct imports would silently bypass the patches.
# See spec §3.5 (carve-out) and §3.7 (stays-on-shim allowlist).
def load_config(*args, **kwargs):
    return sys.modules["cctally"].load_config(*args, **kwargs)


def get_claude_session_entries(range_start, range_end, *, project=None,
                               skip_sync=False, account_key=None,
                               consume=None, guard=None):
    """The joined Claude entry read; a pure query read inside a query scope
    (spec 5.11), the owner facade in an owner phase (see `get_entries`,
    including its internal ``consume``). A ``guard`` needs the query read's
    own transaction, so it always takes that one."""
    cache = _cctally()._load_sibling("_cctally_cache")
    if guard is not None or _reads_through_query():
        return cache.query_entries(
            "claude_session_entries", range_start, range_end,
            project=project, account_key=account_key, consume=consume,
            guard=guard)
    facade = sys.modules["cctally"].get_claude_session_entries
    if consume is None:
        return facade(range_start, range_end, project=project,
                      skip_sync=skip_sync, account_key=account_key)
    return cache.consume_owner_read(
        facade, consume, range_start, range_end, project=project,
        skip_sync=skip_sync, account_key=account_key)


def _warn_alerts_bad_config_once(*args, **kwargs):
    return sys.modules["cctally"]._warn_alerts_bad_config_once(*args, **kwargs)


def _load_recorded_five_hour_windows(*args, **kwargs):
    return sys.modules["cctally"]._load_recorded_five_hour_windows(*args, **kwargs)


def _next_deadline(t0: float, interval: float, work: float) -> float:
    """Monotonic deadline for the next sync iteration (#313 P2 / F10).

    The iteration's work ended at ``t0 + work``; cool down from there for
    ``max(interval, work)``. So the period is ``work + max(interval, work)``:

    - work >= interval  → period = ``2 * work``  → CPU duty capped at 50% of one
      core, scale-independent (a slow rebuild on a huge cache can never peg a
      full core — the exact #313 symptom).
    - work <  interval  → period = ``work + interval`` — byte-identical to the
      prior loop (rebuild then a fixed ``interval`` sleep), so normal-cadence
      behavior and its goldens are unchanged.

    NOTE (spec deviation): the spec §3 pseudocode's ``deadline = t0 + max(
    interval, work)`` cools down from ``t0`` (before the work), which for
    work >= interval yields a ZERO cooldown (period = work, 100% duty) — it does
    not meet the spec's own stated "period = 2*work / duty <= 50%" property or
    §1's "<= 50% of one core" success criterion, and would leave the peg unfixed
    (in fact worse than the old work+interval cadence). This formula cools down
    from the work's END, which is what those properties require.
    """
    return (t0 + work) + max(interval, work)


def _conversation_next_deadline(
    t0: float, interval: float, work: float
) -> float:
    """Monotonic deadline for the next conversation sync pass (#583 S4 / F5).

    Same algebra as `_next_deadline`, and deliberately a SEPARATE function. The
    two loops' bounds are independent regressions: sharing one helper would let
    a later change to the main loop's scheduling silently remove this thread's
    duty bound, which is the defect F5 exists to fix. A test asserts the two
    currently agree, so a divergence has to be a deliberate act.

    work >= interval -> period = 2*work -> duty capped at 50% of one core,
    scale-independently. work < interval -> period = work + interval, which is
    the fixed-sleep cadence this replaced, so a small install sees no
    behavioural change.
    """
    return (t0 + work) + max(interval, work)


def _log_sync_iteration_failure() -> None:
    """Route an escaped sync-iteration exception through the log chokepoint.

    The traceback is the operator signal; the loop deliberately continues, so
    without this the failure would be entirely silent.
    """
    import traceback
    try:
        _lib_log.get_logger("dashboard").error(
            "sync iteration failed:\n%s", traceback.format_exc(),
        )
    except Exception:  # noqa: BLE001 — logging must never kill the drainer
        pass


def _make_dashboard_run_iteration(
    *, sync_lock, run_sync_now, run_sync_now_locked, skip_sync,
    monotonic=time.monotonic, heal_interval_seconds=60.0,
):
    """Return the dashboard sync thread's whole-iteration callable.

    Module-level for the same reason ``_make_run_sync_now_locked`` is: the
    body is the only place the #583 S2 §4 contract "one OAuth refresh
    immediately before one rebuild, holding ``sync_lock`` across both" exists,
    and as a closure inside ``cmd_dashboard`` no test could reach it.

    ``run_iteration`` performs one WHOLE iteration — the rebuild plus the
    orphan self-heal maintenance — so the loop's measured duration drives the
    cooldown deadline (#313 P2 / F10), not just the rebuild.

    The refresh leg runs only for a batch carrying the refresh bit, and never
    under ``skip_sync``: ``--no-sync`` freezes the data and performs no network
    calls. Preserve 9's rule applies here rather than in the handler, so the
    periodic path cannot fire a redundant rebuild between the two steps, and
    many queued ``refresh=1`` requests collapse to one OAuth call because
    ``capture_batch`` ORs their intents.

    ``_refresh_usage_inproc`` and ``_dashboard_self_heal_orphans`` are called
    by bare name on purpose, so a test patching either on this module (or on
    the ``cctally`` namespace the shim delegates to) reaches this body.
    """
    last_heal = [monotonic()]

    def run_iteration(batch=None) -> dict:
        warnings: list = []
        if batch is not None and batch[1] and not skip_sync:
            # #862 Task B (Codex Q2, I8y): queue in the owner class before
            # taking sync_lock; holding it is a store scope for the CPU
            # arbiter (no admission queues inside it).
            predict = getattr(run_sync_now_locked, "_ingest_prediction", None)
            _lib_cpu_pacer.admit_owner(
                predict(skip_sync) if predict is not None else 0.0,
                "refresh")
            with sync_lock, _lib_cpu_pacer.store_scope():
                result = _refresh_usage_inproc()
                if result.status != "ok":
                    warnings.append({"code": result.status})
                frame = run_sync_now_locked(skip_sync=skip_sync)
        else:
            frame = run_sync_now(skip_sync=skip_sync)
        # #1196 §6.9: the refresh returns the frame it published; one that
        # records a sync error settles the queued request with
        # ``sync_failed``. The status stays as it is: it drives the cooldown.
        if getattr(frame, "last_sync_error", None):
            warnings.append({"code": "sync_failed"})
        # Self-heal removed-worktree orphans on a ~60s cadence (far rarer than
        # the sync tick — a deleted worktree is not urgent). Non-blocking on
        # the flock, so a contended tick just retries next cadence; gated off
        # under --no-sync.
        if (not skip_sync
                and monotonic() - last_heal[0] >= heal_interval_seconds):
            last_heal[0] = monotonic()
            _dashboard_self_heal_orphans(skip_sync=skip_sync)
        # A queued request has no HTTP response, so a deferred refresh's
        # warnings ride the settlement frame instead.
        return {"warnings": warnings}

    return run_iteration


def _make_sync_loop_collaborators(*, ref, hub) -> dict:
    """Bind a `_SnapshotRef` to an `SSEHub` for `_dashboard_sync_loop`.

    Returns the loop's collaborator keyword arguments, which are the three
    publication points of #583 S2 spec §6.2 that the loop owns: point 2
    (``rebuilding=true`` with ``started_id`` advanced, immediately before work
    begins), point 4 (``rebuilding=false`` plus the settled fields), and the
    batchless equivalent of both. The reference re-stamps its held snapshot on
    every mutation, so ``ref.get()`` already carries the new counters.

    Extracted to module level so a test can drive the loop through the SAME
    wiring the dashboard's sync thread uses. A test that rebuilt these three
    closures itself would assert only that its own copy publishes.
    """
    def capture_batch():
        batch = ref.capture_batch()
        hub.publish(ref.get())
        return batch

    def settle(batch_id, status, warnings=()) -> None:
        ref.settle(batch_id, status, warnings)
        hub.publish(ref.get())

    def mark_rebuilding(value) -> None:
        # Publish only on a real transition. A requested tick has already
        # published through capture_batch/settle, which set the same flag.
        if ref.mark_rebuilding(value):
            hub.publish(ref.get())

    return {
        "pending_request": ref.pending_request,
        "capture_batch": capture_batch,
        "settle": settle,
        "mark_rebuilding": mark_rebuilding,
    }


@contextlib.contextmanager
def _rebuilding_claim(mark_rebuilding, *, prepare=None):
    """Bracket one owner-scoped rebuilding claim, including preparation.

    ``prepare`` may itself publish/claim (``_SnapshotRef.capture_batch`` does),
    so it belongs inside the same structural cleanup boundary as the explicit
    mark.  This is the single guard used by the periodic loop and both
    synchronous HTTP rebuild routes; a future exception between claim and work
    therefore cannot strand ``rebuilding=true`` for the process lifetime.
    """
    prepared = None
    try:
        if prepare is not None:
            prepared = prepare()
        if mark_rebuilding is not None:
            mark_rebuilding(True)
        yield prepared
    finally:
        if mark_rebuilding is not None:
            mark_rebuilding(False)


def _dashboard_sync_loop(
    *,
    stop,
    interval: float,
    run_iteration,
    take_sync_request=None,
    monotonic=time.monotonic,
    sleep=time.sleep,
    wait_for_wake=None,
    pending_request=None,
    capture_batch=None,
    settle=None,
    mark_rebuilding=None,
    attention=None,
    between_ticks=None,
    between_ticks_spacing: float = 1.0,
    conversation_duty=None,
    initial_population=None,
    next_due=None,
) -> None:
    """Periodic rebuild loop with a #313-preserving request floor (#583 S2).

    #789 spec 5.9. ``initial_population`` answers, after a successful
    iteration, whether its final publication completed the process's initial
    population (a fully hydrated, coherent frame). The first iteration that
    does is not charged to the cooldown: ``deadline = returned + interval``
    and ``floor = returned``, once per process; a failed iteration stays
    charged. ``next_due``, called after every iteration, returns the next
    time-driven due instant on this loop's monotonic clock (or None). Once
    reached it is latched until an iteration starts, and admits one through
    the duty floor like attention. Catch-up is admitted and funded against
    ``next_start = min(deadline, max(floor, wake_at))``, and every sleep
    target is a future instant. Without either collaborator the loop is
    unchanged.

    ``between_ticks`` (#862 M1 D3) runs in the cooldown; it decides itself
    whether it has work (the read-model catch-up step does nothing outside a
    bootstrap or a backlog). #862 §1 F1.4 schedules it from actual returns:
    the first step comes ``between_ticks_spacing`` after ``run_iteration``
    returned (pacer pauses included), also when the work reached the
    interval, and each later step that spacing after the previous step
    returned. A due refresh has priority: a step starts only when its whole
    window (``_CATCH_UP_STEP_WINDOW_SECONDS``: the 250 ms owner tick plus the
    0.5 s pause budget, which caps the admission wait before ``sync_lock``
    too) ends by the next due refresh, the duty floor while a request or
    owner attention is pending and the automatic deadline otherwise. It is
    also funded: the slot's allowance is ``_CATCH_UP_DUTY_CEILING`` of the
    slot (``t0`` to the deadline), less the refresh's thread CPU and the
    conversation loop's share (``conversation_duty()``, a fraction of one
    core), and each step's actual thread CPU is spent from it; a step starts
    only while ``_CATCH_UP_STEP_CPU_SECONDS`` of it is left.

    #862 §1 F3.10 (Q11): while the backlog is *progressing* the spacing is
    ``_CATCH_UP_PROGRESS_SPACING_SECONDS`` (250 ms) instead: after the
    refresh's return when ``between_ticks.progressing()`` holds (the last
    owner tick left work and advanced it), and after a step's return when
    the step returned True (it advanced a backlog that is still pending).
    Such a step is *accelerated* and is called ``between_ticks(accelerated=
    True)``: it runs only on a funded pacer grant. A step that returned
    anything else (False: contended, unfunded or no progress; None: nothing
    to do) is followed by the ``between_ticks_spacing`` retry, counted for a
    yielded accelerated attempt from the return of the refresh or step it
    followed, so a yield never delays the next step past the unaccelerated
    cadence. The window,
    the due refresh and the allowance govern accelerated steps exactly as
    the others, so acceleration spends only the slot's funded headroom.

    ``attention`` (#787 / #861 spec 5.5) is the owner-attention event a query
    sets for a stats state or an obligation the owner drains; like a queued
    request, it starts the next iteration early, never before the duty floor.
    Each iteration runs inside one `operation_boundary`; a
    `QueryAuthorityViolation` (a BaseException) is logged, that iteration's
    publication is skipped (snapshot publication refuses on the latch) and the
    loop continues (spec 5.2).

    ``run_iteration`` performs one whole automatic iteration (rebuild plus any
    orphan self-heal / retention maintenance the thread does), so its measured
    duration — not just the rebuild — drives the deadline (F10).

    Automatic cadence is unchanged: ``_next_deadline(t0, interval, work)``. A
    queued request may start a batch earlier, but never before ``t0 + 2*work``,
    which is exactly the ``period >= 2*work`` that caps CPU duty at 50% of one
    core, scale-independently. When ``work >= interval`` the automatic deadline
    already equals ``t0 + 2*work``, so the floor coincides with it and a request
    changes nothing; the floor binds only when ``work < interval``, where it
    turns a 5.5 s wait into a 1.0 s one for a 0.5 s rebuild.

    The floor is never later than the deadline, so a pending request is always
    serviced at or before the automatic tick it would otherwise wait for.

    ``pending_request`` PEEKS and never consumes: a poll firing before the floor
    is met must not discard the request (spec §5.2). ``capture_batch`` claims
    every outstanding request atomically at the moment work starts, and
    ``settle`` records the batch's terminal state. ``take_sync_request`` is the
    legacy test-and-clear flag and is left injectable for callers that still
    drive the loop that way.

    ``mark_rebuilding`` publishes the in-flight flag for EVERY iteration,
    requested or automatic, and clears it on every exit path. It is separate
    from ``capture_batch``/``settle`` on purpose: those two also move the
    settlement counters, which must not advance for a batch that never existed.
    """
    exempted = False
    due_at = None
    due_latched = False
    while not stop.is_set() and _data_dir_usable():
        prepare = None
        if (pending_request is not None and capture_batch is not None
                and pending_request()):
            prepare = capture_batch
        # Claim publication stays BEFORE t0, preserving #313's measured-work
        # algebra, but the shared guard begins before capture_batch because that
        # preparation also claims this thread's owner id.
        with _rebuilding_claim(mark_rebuilding, prepare=prepare) as batch:
            due_at, due_latched = None, False   # an iteration starts
            t0 = monotonic()
            cpu_t0 = time.thread_time()
            status, warnings = "ok", ()
            if attention is not None:
                attention.clear()   # this iteration's owner phase drains it
            # #862 Task B: the iteration is one paced owner unit. The time it
            # slept for CPU is not work, so the cooldown below measures work
            # exactly as an unpaced iteration's: pacing spreads a burst
            # within the tick without lengthening the cadence.
            paced = _lib_cpu_pacer.owner_unit("refresh")
            unit = paced.__enter__()
            try:
                with _cctally_core.operation_boundary("snapshot-build"):
                    result = (run_iteration(batch=batch) if batch is not None
                              else run_iteration())
                if isinstance(result, dict):
                    warnings = tuple(result.get("warnings") or ())
            except (Exception, _cctally_core.QueryAuthorityViolation):  # noqa: BLE001 — see below
                # An escaped exception must not kill the only drainer: an
                # accepted 202 would then never reach a terminal state.
                status = "failed"
                _log_sync_iteration_failure()
            finally:
                paced.__exit__(None, None, None)
                # Failure time is charged to the cooldown exactly like success
                # time, so a crash loop cannot busy-spin.
                returned = monotonic()
                work = max(0.0, returned - t0 - unit.paused)
                refresh_cpu = max(0.0, time.thread_time() - cpu_t0)
                if batch is not None and settle is not None:
                    settle(batch[0], status, warnings)

        deadline = _next_deadline(t0, interval, work)
        floor = t0 + 2.0 * work
        if (not exempted and status == "ok"
                and initial_population is not None):
            try:
                completed = bool(initial_population())
            except Exception:  # noqa: BLE001 — unknown: charged as today
                completed = False
            if completed:
                # #789 spec 5.9 (A15): the startup floor, once per process.
                exempted = True
                deadline = returned + interval
                floor = returned
        if next_due is not None:
            try:
                due_at = next_due()
            except Exception:  # noqa: BLE001 — no instant: today's cadence
                due_at = None
        # #862 §1 F1.4: catch-up starts one spacing after the ACTUAL return.
        # Before, the first step waited for the duty floor, which equals the
        # deadline once work >= interval, so a long refresh starved it.
        # #862 §1 F3.10 (Q11): the shorter spacing while the backlog
        # progresses (D-R3B: the 1 s spacing, not the allowance, bounded
        # catch-up at 2.40 steps per 5.42 s slot and 5.3 % duty).
        fast_spacing = min(_CATCH_UP_PROGRESS_SPACING_SECONDS,
                           between_ticks_spacing)
        accelerate = False
        progressing = getattr(between_ticks, "progressing", None)
        if progressing is not None:
            try:
                accelerate = bool(progressing())
            except Exception:  # noqa: BLE001 — unknown progress: the retry
                accelerate = False
        next_between = returned + (fast_spacing if accelerate
                                   else between_ticks_spacing)
        # The return the 1 s cadence counts from: the refresh's, then each
        # step's that advanced or was not accelerated. A yielded accelerated
        # attempt (contended, unfunded, no progress) does not move it, so
        # its retry comes when the unaccelerated cadence would have run.
        anchor = returned
        share = spent = 0.0
        if between_ticks is not None and conversation_duty is not None:
            try:
                share = max(0.0, float(conversation_duty()))
            except Exception:  # noqa: BLE001 — unknown share funds nothing
                share = _CATCH_UP_DUTY_CEILING

        def wake_pending():
            return ((pending_request is not None and capture_batch is not None
                     and pending_request())
                    or (attention is not None and attention.is_set())
                    or due_latched)

        while not stop.is_set():
            # Read once: the readiness check and the wait below must agree.
            woken = attention is not None and attention.is_set()
            now = monotonic()
            if due_at is not None and not due_latched and now >= due_at:
                due_latched = True       # held until an iteration starts
            ready = (pending_request is not None and capture_batch is not None
                     and now >= floor and pending_request())
            if not ready and now >= floor and (woken or due_latched):
                ready = True
            if ready or now >= deadline:
                break
            if take_sync_request is not None and take_sync_request():
                break            # legacy test-and-clear path, unchanged
            # #789 spec 5.9: the earliest admissible start of the next
            # iteration. Catch-up is admitted and funded against it, so it
            # never spends past an earlier admissible iteration, including
            # one a scheduled instant will admit.
            if wake_pending():
                wake_at = now
            elif due_at is not None:
                wake_at = due_at
            else:
                wake_at = float("inf")
            next_start = min(deadline, max(floor, wake_at))
            if between_ticks is not None and now >= next_between:
                allowance = ((_CATCH_UP_DUTY_CEILING - share)
                             * (next_start - t0) - refresh_cpu)
                if (allowance - spent >= _CATCH_UP_STEP_CPU_SECONDS
                        and now + _CATCH_UP_STEP_WINDOW_SECONDS
                        <= next_start):
                    # #862 Task B: the step's projector ticks are owner work
                    # on this thread; unenrolled they ran unpaced (the
                    # refresh thread alone read 51-58 % between ticks at
                    # full size). Its pauses are capped so it delays the
                    # next iteration by at most the cap.
                    step_cpu0 = time.thread_time()
                    with _lib_cpu_pacer.owner_unit("catch-up"), \
                            _lib_cpu_pacer.bounded(
                                _CATCH_UP_PAUSE_BUDGET_SECONDS):
                        outcome = (between_ticks(accelerated=True)
                                   if accelerate else between_ticks())
                    spent += max(0.0, time.thread_time() - step_cpu0)
                    # #862 §1 F3.10 (Q11): only a step that advanced a
                    # still-pending backlog earns the shorter spacing; an
                    # accelerated attempt that did not keeps the cadence of
                    # the return before it.
                    stepped = monotonic()
                    if outcome is True or not accelerate:
                        anchor = stepped
                        next_between = stepped + (
                            fast_spacing if outcome is True
                            else between_ticks_spacing)
                    else:
                        next_between = max(stepped,
                                           anchor + between_ticks_spacing)
                    accelerate = outcome is True
                    continue
            # Every target is a FUTURE instant (#789 spec 5.9): one already
            # past is never slept toward, so an unfunded step cannot spin.
            target = deadline
            if between_ticks is not None and now < next_between:
                target = min(target, next_between)
            if now < floor and (pending_request is not None
                                or attention is not None or due_latched):
                target = min(target, floor)
            if due_at is not None and not due_latched:
                due_target = max(floor, due_at)
                if due_target > now:
                    target = min(target, due_target)
            if wait_for_wake is not None:
                wait_for_wake(woken, target - now)
            else:
                sleep(min(0.1, max(0.0, target - now)))


#: #862 Task B: the most the CPU pacer may sleep inside one read-model
#: catch-up step (each step is one bounded 250 ms owner tick).
_CATCH_UP_PAUSE_BUDGET_SECONDS = 0.5

#: #862 §1 F1.4: one catch-up step's projection budget, the read-model owner
#: tick (``_cctally_read_model_owner.OWNER_TICK_SECONDS``). It is also the
#: CPU a step is assumed to cost when it is funded: thread CPU cannot exceed
#: the wall time the tick may project for.
_CATCH_UP_STEP_CPU_SECONDS = 0.25

#: #862 §1 F1.4: the wall time one step may take before the next due
#: refresh: its owner tick plus every pacer pause it may take, the
#: admission wait before ``sync_lock`` included (``bounded`` caps both).
_CATCH_UP_STEP_WINDOW_SECONDS = (_CATCH_UP_STEP_CPU_SECONDS
                                 + _CATCH_UP_PAUSE_BUDGET_SECONDS)

#: #862 §1 F3.10 (Q11): the return-to-start spacing while a projector
#: backlog is progressing (the refresh's or the preceding step's actual
#: return to the next step), in place of the 1 s retry that follows
#: contention, no progress or an idle step. One ordinary 250 ms owner tick
#: still runs at a time, and each step is still funded and windowed.
_CATCH_UP_PROGRESS_SPACING_SECONDS = 0.25

#: #862 §1 F1.4 / Amendment C1: the combined-duty ceiling (main plus
#: conversation, a fraction of one core) that funds catch-up. Refresh and
#: conversation CPU are charged first; a step is admitted only from what
#: they leave of it in the slot.
_CATCH_UP_DUTY_CEILING = 0.25


def _make_read_model_catch_up_step(*, sync_lock):
    """The dashboard sync loop's ``between_ticks`` (#862 M1 D3).

    While the last owner tick left projection work (``catch_up_pending``: a
    bootstrap or an event backlog), one more bounded owner tick (250 ms, each
    transaction within D4), under ``sync_lock`` so it never overlaps an
    iteration or a requested rebuild; a held lock skips the step without
    waiting. Outside catch-up it does nothing, so steady-state duty is
    unchanged.

    #862 §1 F1.4: the step's thread CPU, admission included, is charged to
    main duty through ``_lib_tick_stats.charge_catch_up_cpu``; the next tick
    record, whose backward period spans the step, carries it.

    #862 §1 F3.10 (Q11): the step returns True when its owner tick advanced
    a backlog that is still pending (the loop's shorter spacing follows),
    False when it was contended (a held lock, an accelerated step's
    unfunded grant) or made no progress, and None when there was nothing to
    do. ``step.progressing()`` tells the loop, after a refresh, whether the
    backlog is progressing. An accelerated step (``accelerated=True``) runs
    only on a funded pacer grant: an admission its deadline ended unfunded
    yields without taking the lock.
    """
    last_cpu = [0.0]

    def progressing() -> bool:
        import _cctally_read_model_owner as _rm
        return bool(_rm.catch_up_pending() and _rm.last_tick_advanced())

    def step(*, accelerated: bool = False) -> "bool | None":
        import _cctally_read_model_owner as _rm
        if not _rm.catch_up_pending():
            return None
        step_cpu0 = time.thread_time()
        try:
            # #862 Task B (Codex Q2, I8y): queue in the owner class before
            # the lock, booking the last step's thread CPU; inside the lock
            # nothing waits for admission.
            _lib_cpu_pacer.admit_owner(last_cpu[0], "catch-up")
            if accelerated and not _lib_cpu_pacer.owner_grant_funded():
                return False
            if not sync_lock.acquire(blocking=False):
                return False
            try:
                cpu0 = time.thread_time()
                with _cctally_core.operation_boundary("read-model-catch-up"), \
                        _lib_cpu_pacer.store_scope():
                    _rm.owner_tick()
                last_cpu[0] = max(0.0, time.thread_time() - cpu0)
            finally:
                sync_lock.release()
            return progressing()
        finally:
            _lib_tick_stats.charge_catch_up_cpu(
                round(max(0.0, time.thread_time() - step_cpu0) * 1e9))

    step.progressing = progressing
    return step


def _frozen_deferral_settle_loop(
    *,
    stop,
    interval: float,
    ref,
    sync_lock,
    run_locked,
    mark_rebuilding,
    is_deferred,
    monotonic=time.monotonic,
    wait=None,
) -> None:
    """Retry a frozen dashboard's no-ingest build until recovery permits it (#932).

    `--no-sync` starts no sync thread, so a frozen dashboard whose first build
    DEFERRED (an older-epoch index, or a corruption heal running detached) would
    otherwise hold that data-less deferral frame for its whole life. This loop
    retries the dashboard's existing locked publisher with ``skip_sync=True``
    (the same no-ingest build a manual ``POST /api/sync`` runs: no ingest, no
    OAuth refresh, no derivations) only while the held frame still awaits
    stats.db (``is_deferred``, `_tui_snapshot_retries_stats`: an explicit
    deferral, since #1199 a data-less frame a refused read left, or since
    #1103 older rows kept because another process held stats.db), and returns
    on any other outcome — a populated or empty success, a crash, an
    exhausted corruption retry.

    Cadence: one ``interval`` before the first attempt, then
    ``_next_deadline(t0, interval, work)``, the #313 cooldown that bounds duty
    to 50 %. The ``sync_lock`` acquire is NON-blocking; contention skips that
    cadence. Every attempt does all of its work under the lock and rechecks
    ``stop`` right after acquiring it, which is what makes
    `_retire_frozen_deferral_settle`'s lock fence exact. ``wait(seconds)``
    returns True when stopped (``stop.wait`` in production).
    """
    if wait is None:
        wait = stop.wait
    deadline = monotonic() + interval
    while True:
        if (wait(max(0.0, deadline - monotonic())) or stop.is_set()
                or not _data_dir_usable()):
            return
        if not is_deferred(ref.get()):
            return   # settled elsewhere (a manual sync): no extra build
        # #862 Task B (Codex Q2, I8y): the attempt is an owner admission,
        # queued before the lock and held across the build it guards.
        admission = _lib_cpu_pacer.admit("frozen-settle",
                                         cls=_lib_cpu_pacer.OWNER)
        admission.__enter__()
        if not sync_lock.acquire(blocking=False):
            admission.__exit__(None, None, None)
            deadline = monotonic() + interval
            continue
        try:
            if stop.is_set() or not is_deferred(ref.get()):
                return
            t0 = monotonic()
            try:
                with _rebuilding_claim(mark_rebuilding), \
                        _cctally_core.operation_boundary("snapshot-build"), \
                        _lib_cpu_pacer.store_scope():
                    run_locked(skip_sync=True)
            except _cctally_core.QueryAuthorityViolation:
                # Logged, that publication skipped; the next cadence retries
                # (spec 5.2: an owner thread survives a violation).
                _log_sync_iteration_failure()
                deadline = monotonic() + interval
                continue
            except Exception:  # noqa: BLE001 — logged; the loop is done
                _log_sync_iteration_failure()
                return
            work = monotonic() - t0
            still_deferred = is_deferred(ref.get())
        finally:
            sync_lock.release()
            admission.__exit__(None, None, None)
        if not still_deferred:
            return
        deadline = _next_deadline(t0, interval, work)


def _make_frozen_deferral_settle_thread(
    *, stop, wanted, interval, ref, hub, sync_lock, run_sync_now_locked,
) -> threading.Thread:
    """The daemon thread running `_frozen_deferral_settle_loop` (#932) each
    time ``wanted`` is set: at startup, and after every rebuild a request ran
    (#1103), because a `--no-sync` dashboard has nothing else to finish one
    that stats.db maintenance refused. It sleeps in between."""
    collaborators = _make_sync_loop_collaborators(ref=ref, hub=hub)
    tui = _cctally()._cctally_tui

    def settle_when_wanted() -> None:
        while True:
            wanted.wait()
            # Cleared first: a request that publishes while the loop below is
            # ending sets it again and is served by the next pass.
            wanted.clear()
            if stop.is_set():
                return
            _frozen_deferral_settle_loop(
                stop=stop,
                interval=float(interval),
                ref=ref,
                sync_lock=sync_lock,
                run_locked=run_sync_now_locked,
                mark_rebuilding=collaborators["mark_rebuilding"],
                is_deferred=tui._tui_snapshot_retries_stats,
            )

    return threading.Thread(
        target=_owner_thread_target(settle_when_wanted),
        daemon=True,
        name="dashboard-frozen-deferral-settle",
    )


def _retire_frozen_deferral_settle(
        *, stop, wanted, sync_lock, thread) -> None:
    """Retire the settle thread before the resources its attempts use (#932).

    A lock fence, not a timed join: set ``stop``, end the thread's sleep
    (``wanted``), then acquire and release
    ``sync_lock`` (blocking, no timeout), which waits out any attempt already
    in flight — its build, verifier submission, ``set_final`` and publish all
    run under the lock — and no attempt can start after it, because each
    rechecks ``stop`` right after acquiring. The join that follows only
    collects a thread that is waiting on ``stop`` or returning. The lock is
    released before the caller retires the memory verifiers, whose unsafe
    completion takes the same lock. Intentionally unbounded: it drains
    whichever holder has the lock.
    """
    stop.set()
    wanted.set()
    sync_lock.acquire()
    sync_lock.release()
    thread.join()


def _dashboard_startup_schema_migration(
        *, run_derivations: "bool | None" = True,
        derivations_child: bool = False) -> None:
    """Advance both stores to head once, at startup, in EVERY mode (#780).

    Under `--no-sync` nothing else will: `_dashboard_self_heal_orphans` is a
    no-op with `skip_sync=True` and `_make_conversation_sync_thread` returns
    None, so no process in that mode ever opens the store write-capable. The
    read-only reader refuses a store that is behind head — correctly, because
    it must never migrate from a request thread — and without an owner here a
    `--no-sync` dashboard would serve a degraded conversation surface forever
    with nothing able to fix it.

    This performs the SCHEMA work only: one full open, which applies the schema
    and runs the migration dispatcher, and then closes. It ingests nothing, so
    it does not reintroduce the writing that `--no-sync` exists to suppress.
    It never raises: a store that cannot be opened leaves the reader degraded,
    which is the state it was already in.

    #769 S6 / #802: "the SCHEMA work only" was not true of the open itself.
    `_open_conversations_db_unlocked` runs `_import_legacy_conversation_rows`
    and `_ensure_codex_conversation_contract` AFTER the dispatcher, as two
    separate calls the dispatcher does not own, and the second consumes
    `conversation_rebuild_codex_pending` and rebuilds the retained Codex
    corpus — the measured 135-second startup. `run_derivations=False` bounds
    this open to what the docstring already claimed. The caller ALSO sets the
    process-level policy, because the read-route fallback and the live-tail
    opener each reach the same full opener from a request thread.

    #1157 spec §3.2: the dashboard suppresses the derivations in both modes
    and passes ``run_derivations=None`` (follow that policy), so no dashboard
    thread derives. ``derivations_child`` (the sync-mode schema writer) then
    admits a derivations-only child when `pending_conversation_derivations`
    reports owed work; under `--no-sync` none runs and the marker survives.
    """
    # #787 spec 5.1: owner entry, guarded in its own frame.
    _cctally_core.require_capability("STARTUP", entry="_dashboard_startup_schema_migration")
    try:
        conn = sys.modules["cctally"].open_conversations_db(
            run_derivations=run_derivations)
    except Exception as exc:  # noqa: BLE001
        eprint(f"[conversations] startup schema migration skipped: {exc}")
        return
    owed = False
    try:
        if derivations_child:
            owed = _cctally()._load_sibling(
                "_cctally_cache").pending_conversation_derivations(conn)
    except Exception:  # noqa: BLE001 — undecidable: the next pass decides
        owed = False
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    if owed:
        try:
            import _lib_bulk_operations
            _lib_bulk_operations.run_derivations_child()
        except Exception as exc:  # noqa: BLE001 — the pass's child retries
            eprint(f"[conversations] derivations child failed: {exc}")


#: The one-shot wake-up dispatch state. `_SCHEMA_WAKE_THREAD` is the migration
#: thread currently in flight, or None, and `_SCHEMA_WAKE_LOCK` serializes the
#: check-and-start so eight simultaneous schema-behind requests start one
#: migration rather than eight.
_SCHEMA_WAKE_LOCK = threading.Lock()
_SCHEMA_WAKE_THREAD: "threading.Thread | None" = None


def _reset_schema_wake_state() -> None:
    """Drop the recorded wake-up thread. Test seam only."""
    global _SCHEMA_WAKE_THREAD
    with _SCHEMA_WAKE_LOCK:
        _SCHEMA_WAKE_THREAD = None


def _join_schema_wake_thread(timeout: float = 30.0) -> None:
    """Wait for an in-flight wake-up to finish. Test seam only."""
    with _SCHEMA_WAKE_LOCK:
        thread = _SCHEMA_WAKE_THREAD
    if thread is not None:
        thread.join(timeout)


#: #787 / #861 spec 5.5: the derivation policy a wake-up open runs with.
#: #1157 spec §3.2: False in both modes, so no dashboard thread derives; in
#: sync mode `_SCHEMA_WAKE_DERIVATIONS_CHILD` admits a derivations-only child
#: instead, and under `--no-sync` nothing derives.
_SCHEMA_WAKE_RUN_DERIVATIONS = False
#: #1157 spec §3.2: whether a wake-up's schema-only open is followed by the
#: derivations-only child when derivations are owed (`cmd_dashboard` sets it
#: to ``not --no-sync``).
_SCHEMA_WAKE_DERIVATIONS_CHILD = False


def _wake_schema_writer(*, run_derivations: "bool | None" = None) -> None:
    """`SCHEMA_WAKE_HOOK`: a reader found a store behind head (#780).

    The reader raised rather than migrating, because a request thread must
    never run the dispatcher. This performs the same schema-only open the
    startup owner does, so the next request is admitted.

    IT MUST NOT DO THAT WORK HERE. `_gate_reader_schema` calls this hook
    inline, on the request thread, immediately before that thread returns its
    degraded envelope — and the work is a full `open_conversations_db()`
    including `_run_pending_migrations`, measured at 39.55 s for migration 009
    plus its backfill on the production-shaped store. Running it here holds the
    request open for that long and contradicts both the spec ("The opener never
    migrates from a request thread") and the retry comment in this file. So the
    hook dispatches onto one daemon thread and returns.

    One at a time. Every schema-behind request reaches this hook, so an
    unguarded dispatch would start one full open per request against a store
    that is already behind, which adds write contention rather than progress.
    The guard is per-flight, not permanent: once the thread finishes, a store
    that falls behind again can wake a writer again.

    Best-effort and silent on failure either way: the reader has already
    answered with its typed degraded envelope.

    THE START IS INSIDE THE LOCK, and that is the whole guard. `is_alive()` is
    False for a thread that has been constructed but not started yet, so a
    start outside the lock leaves a window in which a second caller reads a
    non-None, not-alive thread, passes the guard, and dispatches the second
    39.55-second migration this exists to prevent. Holding the lock across the
    start costs only the microseconds `Thread.start` takes to hand off; the
    migration itself runs on the new thread, outside the lock.
    """
    global _SCHEMA_WAKE_THREAD
    with _SCHEMA_WAKE_LOCK:
        if _SCHEMA_WAKE_THREAD is not None and _SCHEMA_WAKE_THREAD.is_alive():
            return
        derivations = (_SCHEMA_WAKE_RUN_DERIVATIONS if run_derivations is None
                       else bool(run_derivations))
        child = _SCHEMA_WAKE_DERIVATIONS_CHILD and not derivations
        thread = threading.Thread(
            target=_owner_thread_target(
                lambda: _dashboard_startup_schema_migration(
                    run_derivations=derivations,
                    derivations_child=child)),
            name="cctally-schema-wake",
            daemon=True,
        )
        _SCHEMA_WAKE_THREAD = thread
        try:
            thread.start()
        except RuntimeError as exc:  # interpreter shutdown, thread limit
            eprint(f"[conversations] schema wake-up not dispatched ({exc})")
            _SCHEMA_WAKE_THREAD = None


#: #787 / #861 spec 5.5 owner attention. The event is the one wake signal for
#: stats states and readable-store obligations; the `--no-sync` flag decides
#: whether a Codex-debt-only notification is acted on (it never is: draining
#: that debt can ingest, V1). `_OWNER_ATTENTION_DEBT_DEFERRED` counts the
#: notifications recorded and not acted on, for tests and diagnostics.
_OWNER_ATTENTION_EVENT = threading.Event()

#: #789 spec 5.9: the conversation loop's own wake. A discovery record (the
#: producer's write, or an observer's wake-only stream) sets it beside
#: `_OWNER_ATTENTION_EVENT`; each loop clears only its own event, so one
#: consumer never consumes the other's wake.
_CONVERSATION_WAKE_EVENT = threading.Event()

#: #1218: the longest an owner loop sleeps before it looks at its flags again.
#: Every wake source sets the loop's wake event, so this only bounds a missed
#: one. Both loops polled every 100 ms before, which was about 0.2 % of a core
#: on an idle dashboard.
_LOOP_WAIT_CAP_SECONDS = 1.0


def _wait_for_wake(stop, wake, woken: bool, seconds: float) -> None:
    """Sleep up to ``seconds``, ending early when ``wake`` is set (#1218).

    ``woken`` is what the caller read of ``wake`` when it chose to wait. A
    wake it saw stays set until the next iteration starts, so a loop held
    back by its duty floor sleeps on ``stop`` instead of returning at once
    and spinning. A wake set after that read ends the wait at once. Whoever
    sets ``stop`` also sets ``wake``."""
    (stop if woken else wake).wait(
        min(_LOOP_WAIT_CAP_SECONDS, max(0.0, seconds)))


#: #789 spec 5.11: every reason the `discovery` diagnostics block (and the
#: dashboard's plan trace) may name. Closed: anything else is ``other``.
def _discovery_wake() -> None:
    """A discovery record arrived: wake both consumer loops (§5.9)."""
    _OWNER_ATTENTION_EVENT.set()
    _CONVERSATION_WAKE_EVENT.set()


def _initial_population_signal(ref):
    """The accounting loop's completion signal (#789 spec 5.9, A15): the
    latest publication is a fully hydrated, coherent frame. The sync-mode
    seed, a deferral frame and an A2 partial copy are hydrating; a frame kept
    over the seed or a refused store leg is not coherent."""
    def signal() -> bool:
        snapshot = ref.get()
        if snapshot is None or getattr(snapshot, "hydrating", False):
            return False
        tui = sys.modules.get("_cctally_tui") or _cctally()._cctally_tui
        return bool(tui._tui_dashboard_frame_is_coherent(snapshot))
    return signal


def _conversation_initial_population(status) -> bool:
    """The conversation loop's completion signal: an ``ok`` pass whose drain
    evidence is census-complete (a deferral or an error is not)."""
    if str(status) != "ok":
        return False
    drain = getattr(status, "drain", None) or {}
    return bool(drain.get("census_complete"))


#: #789 spec 5.9: the rolling windows whose membership changes with time
#: alone (the budgets' trailing day).
_ROLLING_MEMBERSHIP_WINDOW = dt.timedelta(hours=24)

#: #888 S2 (review F1): rolling exits wake the loop at whole multiples of
#: this many seconds. There is one exit per retained cost event, so an exact
#: wake per exit would tick once per event of yesterday's busy hour, admitted
#: down to the duty floor; the regular interval already reprices the trailing
#: day on every tick, so a wake here only bounds the latency of the rare
#: interval that runs longer than a minute.
_ROLLING_EXIT_WAKE_QUANTUM_SECONDS = 60


def _coalesced_rolling_exit(instant: dt.datetime) -> dt.datetime:
    """``instant`` rounded UP to the next whole quantum (an exact multiple is
    kept), so every exit of one quantum shares one wake at or after it."""
    q = _ROLLING_EXIT_WAKE_QUANTUM_SECONDS
    return dt.datetime.fromtimestamp(math.ceil(instant.timestamp() / q) * q,
                                     tz=dt.timezone.utc)


def _snapshot_rolling_exits(source_bundle):
    """When a retained cost event leaves a rolling window: each
    ``*_cost_events`` carrier in a source state's server-private
    ``clock_data`` (per account too), plus the window length."""
    sources = getattr(source_bundle, "sources", None)
    # #888 S2 (the W3 twin): a published bundle freezes `sources`, each
    # state's `clock_data` and every per-account carrier into
    # `MappingProxyType`s, which are no `dict`.
    if not isinstance(sources, Mapping):
        return
    for state in sources.values():
        clock = getattr(state, "clock_data", None)
        if not isinstance(clock, Mapping):
            continue
        for key, value in clock.items():
            if not str(key).endswith(("_cost_events",
                                      "_cost_events_by_account")):
                continue
            groups = (value.values() if isinstance(value, Mapping)
                      else (value,))
            for events in groups:
                if not isinstance(events, (list, tuple)):
                    continue
                for event in events:
                    instant = (event[0] if isinstance(event, (list, tuple))
                               and event else None)
                    if isinstance(instant, dt.datetime):
                        yield instant + _ROLLING_MEMBERSHIP_WINDOW


def _snapshot_next_due_at(snapshot, now_wall: float, *, display_tz=None,
                          freshness=None) -> "float | None":
    """The earliest FUTURE wall-clock instant (epoch seconds) at which
    ``snapshot`` goes stale with no source change (#789 spec 5.9, D8), or
    None: the idle gate's period boundaries and evidence maturity (the same
    helpers `_snapshot_period_rolled_over` and `_tui_evidence_matured` read),
    the Codex decision deadline, Antigravity's next own change (#1146),
    rolling-membership exits (coalesced to whole minutes) and the
    reading-freshness label thresholds."""
    if snapshot is None:
        return None
    tui = sys.modules.get("_cctally_tui") or _cctally()._cctally_tui
    candidates = []
    day_start = tui._snapshot_next_day_start(snapshot, display_tz)
    if day_start is not None:
        candidates.append(day_start)
    candidates.extend(tui._snapshot_forward_boundaries(snapshot))
    eligible = getattr(snapshot, "evidence_eligible_at", None)
    if eligible is not None:
        candidates.append(eligible)
    bundle = getattr(snapshot, "source_bundle", None)
    for state in (getattr(bundle, "sources", None) or {}).values():
        clock = getattr(state, "clock_data", None)
        # #888 S2 (W3): a published `SourceDashboardState` freezes its
        # `clock_data` into a `MappingProxyType`, which is no `dict`.
        if isinstance(clock, Mapping):
            for key in ("codex_next_decision_at", "antigravity_next_due_at"):
                decision = clock.get(key)
                if isinstance(decision, dt.datetime):
                    candidates.append(decision)
    # #888 S2 (review F1): coalesced, at most one wake per quantum.
    candidates.extend(_coalesced_rolling_exit(instant)
                      for instant in _snapshot_rolling_exits(bundle))
    # The card's confirming reading, and each account child's (#960).
    cards = [getattr(snapshot, "current_week", None)] + [
        child.current_week
        for child in tui._available_account_weeks(snapshot)]
    readings = {
        reading for reading in (
            getattr(card, "latest_weekly_reading_at", None) for card in cards)
        if isinstance(reading, dt.datetime)}
    if readings:
        cfg = freshness
        if cfg is None:
            try:
                c = _cctally()
                cfg = c._get_oauth_usage_config(c.load_config())
            except Exception:  # noqa: BLE001 — no thresholds known
                cfg = None
        if cfg:
            for key in ("fresh_threshold_seconds", "stale_after_seconds"):
                try:
                    threshold = dt.timedelta(seconds=float(cfg[key]))
                except (KeyError, TypeError, ValueError):
                    continue
                candidates.extend(reading + threshold for reading in readings)
    best = None
    for instant in candidates:
        if not isinstance(instant, dt.datetime) or instant.tzinfo is None:
            continue
        wall = instant.timestamp()
        if wall > now_wall and (best is None or wall < best):
            best = wall
    return best


def _make_sync_loop_schedule(*, ref, monotonic=time.monotonic,
                             wall=time.time) -> dict:
    """The dashboard sync loop's #789 spec 5.9 collaborators: the startup
    floor's completion signal and the deadline scheduler. A due instant is
    recomputed after every publication and converted to the loop's monotonic
    clock at that moment, so a wall-clock step moves it only at the next
    recomputation."""
    def next_due():
        try:
            c = _cctally()
            override = getattr(DashboardHTTPHandler,
                               "display_tz_pref_override", None)
            display_tz = _resolve_display_tz_obj(
                _apply_display_tz_override(c.load_config(), override))
        except Exception:  # noqa: BLE001 — host-local, as the gate's fallback
            display_tz = None
        now_wall = wall()
        due = _snapshot_next_due_at(ref.get(), now_wall,
                                    display_tz=display_tz)
        if due is None:
            return None
        return monotonic() + (due - now_wall)

    return {"initial_population": _initial_population_signal(ref),
            "next_due": next_due}


def _discovery_reason_codes() -> frozenset:
    import _lib_discovery_producer as _dp
    import _lib_ingest_frontier as _fr
    return frozenset(
        {"none", "covered", "other", "pricing_changed", "source_truncated",
         "targeted_uncertified", "outstanding_full", "explicit",
         "no_baseline", "unseeded", "maintenance_pending",
         "incomplete_store", "source_removed", "source_replaced",
         "alias_changed",
         "cursor_gap", "debt_hold", "certificate_expired",
         "ledger_epoch_changed", "ledger_cursor_beyond_tail",
         "ledger_tail_missing", "ledger_damaged", "ledger_sequence_gap",
         "ledger_sequence_duplicated", "ledger_sequence_regressed",
         "ledger_legacy_record", "ledger_acknowledgements_irreconcilable",
         "activity", "ambiguous_activity", "recent_activity",
         "configuration_generation_changed", "target_outside_scope",
         "unchanged", "codex_cursor_unavailable", "filesystem_changed",
         "identity_torn", "truncation", "generation_changed",
         "generation_disagreement", "publication_backlog",
         "rebuild_pending", "schema_ahead", "schema_behind", "root_drift",
         "inventory_pending", "finalization_debt", "replay_pending",
         "cache_replay_pending", "cache_heal_pending",
         "rollup_traversal_pending", "rollup_traversal_incomplete",
         "legacy_bridge_pending", "stamp_backfill_pending",
         "quota_index_pending", "barrier_unavailable",
         "insufficient_free_space", "pricing_write_refused",
         "pending_global_flags", "requalification", "targeted_clean"}
        | {f"discovery_rescan:{r}" for r in _fr.RESCAN_REASONS}
        | {_fr.CERTIFICATE_SEPARATED_REASON}
        | set(_fr.CONVERSATION_REFUSAL_REASONS)
        | set(_dp.UNPROVEN_REASONS))


#: #789 spec 5.8: this process's discovery producer (`_DiscoveryProducer`),
#: or None (``--no-sync``, or not started yet).
_DISCOVERY_PRODUCER = None


class _DiscoveryProducer:
    """The dashboard's discovery producer (#789 spec 5.3, 5.8, 5.9).

    Holder: it holds the lease (`discovery-producer.lock`), pumps the
    streams, runs upkeep and the binding watchdog on their cadences, and
    wakes both consumer loops after any record it writes. Observer: another
    process holds the lease; wake-only streams over the roots and this
    store's directory (the registry journal) wake both loops on any event,
    and the lease is retried every `LEASE_RETRY_SECONDS`. With the mechanism
    unavailable it holds nothing and arms nothing (role ``none``). It touches
    only registry files, never a store (§5.10), so it needs no authority.

    `step()` is one iteration; `run()` loops it until ``stop`` is set and
    releases on exit. Every failure is logged as its type only and the loop
    continues (consumers then plan their fallback).

    #789 fix8 R-DURABLE: a stream delivery wakes the loop at once
    (`_lib_fsevents.set_delivery_notify`), so a record lands as soon as its
    event is delivered (§9's durable bound). ``STEP_SECONDS`` is only the
    longest wait, for upkeep, the lease retry and the watchdog, so an idle
    producer costs what it did; a burst coalesces into the pumps that drain
    it, never one per event.
    """

    LEASE_RETRY_SECONDS = 5.0
    STEP_SECONDS = 0.25

    def __init__(self, *, producer_factory=None, clock=time.monotonic,
                 wake=None):
        self._factory = producer_factory or self._default_factory
        self._clock = clock
        self._wake = wake or _discovery_wake
        self._producer = None
        self._candidate = None
        self._observer_streams: list = []
        self._next_lease_at = None
        self._last_bindings = None
        #: Set by a stream delivery (on its run-loop thread) or `wake()`.
        self._delivered = threading.Event()
        self.role = "none"
        self.last_failure = None
        import _lib_ingest_frontier as _fr
        #: Rescans this process requested, by closed reason (§5.11).
        self.rescans_by_reason = {r: 0 for r in _fr.RESCAN_REASONS}
        #: The holder's acquisition replay: outcome, seconds, events.
        self.last_replay = None

    @staticmethod
    def _default_factory():
        import _lib_discovery_producer as _dp
        cache_mod = _cctally()._load_sibling("_cctally_cache")
        return _dp.Producer(_cctally_core.APP_DIR,
                            root_specs=cache_mod.discovery_root_specs,
                            role=_dp.ROLE_HOLDER)

    def holding(self) -> bool:
        return self._producer is not None

    def wake(self) -> None:
        """End the loop's current wait now (a delivery, or a stop)."""
        self._delivered.set()

    def producer(self):
        return self._producer

    def _records_written(self) -> int:
        counts = self._producer.diagnostics()
        return int(counts.get("changes", 0)) + int(counts.get("rescans", 0))

    def step(self) -> None:
        if not _data_dir_usable():
            return
        import _lib_fsevents as _fse
        now = self._clock()
        if not _fse.available():
            self._stop_observer()
            self.role = "none"
            return
        if self._producer is None and (self._next_lease_at is None
                                       or now >= self._next_lease_at):
            self._next_lease_at = now + self.LEASE_RETRY_SECONDS
            candidate = self._factory()
            self._count_rescans(candidate)
            started = time.monotonic()
            if candidate.acquire():
                self._stop_observer()
                self._producer = candidate
                self._last_bindings = now
                self.role = "holder"
                candidate.pump()
                self.last_replay = self._replay_outcome(
                    candidate, time.monotonic() - started)
                self._wake()        # coverage may hold now: plan again
            else:
                self.role = "observer"
                if not self._observer_streams:
                    self._arm_observer()
        if self._producer is not None:
            import _lib_discovery_producer as _dp
            before = self._records_written()
            self._producer.pump()
            if self._producer.upkeep_due():
                self._producer.upkeep()
            if now - self._last_bindings >= _dp.WATCHDOG_INTERVAL_S:
                self._last_bindings = now
                self._producer.check_bindings()
            if self._records_written() != before:
                self._wake()
            return
        woke = False
        for stream in self._observer_streams:
            while stream.drain(1024):
                woke = True
        if woke:
            self._wake()

    def _count_rescans(self, candidate) -> None:
        real = getattr(candidate, "_rescan", None)
        if not callable(real):
            return
        counts = self.rescans_by_reason

        def counting(provider, reason):
            if reason in counts:
                counts[reason] += 1
            return real(provider, reason)

        candidate._rescan = counting

    @staticmethod
    def _replay_outcome(producer, seconds: float) -> dict:
        """The acquisition replay's closed outcome (§5.11)."""
        unproven = set(getattr(producer, "unproven", {}).values())
        if "uncovered_root" in unproven:
            outcome = "uncovered_root"
        elif "no_history" in unproven:
            outcome = "no_history"
        elif "budget" in unproven:
            outcome = "budget"
        elif unproven or getattr(producer, "rescanned", None):
            outcome = "loss"
        else:
            outcome = "complete"
        try:
            events = int(producer.diagnostics().get("events", 0))
        except Exception:  # noqa: BLE001
            events = 0
        return {"outcome": outcome, "seconds": round(max(0.0, seconds), 3),
                "events": events}

    def observer_stream_counts(self) -> "tuple[int, int]":
        streams = list(self._observer_streams)
        return (len(streams),
                sum(1 for st in streams
                    if getattr(st.binding, "history_uuid", None)))

    def _arm_observer(self) -> None:
        """Wake-only streams (spec 5.4): one per root, filtered by the
        producer's own relevance and source predicates, and one on the data directory
        that wakes only on the registry journal (a holder's append) or a
        loss flag. The observer's own store commits, WAL writes and logs
        never wake it (#789 CR4)."""
        import _lib_discovery_producer as _dp
        import _lib_fsevents as _fse
        import _lib_ingest_frontier as _fr
        cache_mod = _cctally()._load_sibling("_cctally_cache")
        app_dir = _cctally_core.APP_DIR
        journal = os.path.join(os.path.realpath(os.fspath(app_dir)),
                               _fr.activity_marker_path(app_dir).name)
        loss = frozenset({"user_dropped", "kernel_dropped", "ids_wrapped"})

        def journal_only(path, flags):
            return path == journal or bool(flags & loss)

        # #789 fix12: no Codex-only stream (Codex is never covered).
        # #789 fix13: a root's file event wakes only when the Claude source
        # predicate the holder maps with names it a source.
        targets = [(spec.path, _dp.observer_event_filter(spec, app_dir))
                   for spec in _dp.covered_specs(
                       cache_mod.discovery_root_specs())]
        targets.append((str(app_dir), journal_only))
        for target, keep in targets:
            try:
                stream = _fse.Stream(_fse.root_binding(target),
                                     _fse.SINCE_NOW, keep=keep)
                if stream.start():
                    self._observer_streams.append(stream)
            except OSError:
                continue

    def _stop_observer(self) -> None:
        streams, self._observer_streams = self._observer_streams, []
        for stream in streams:
            try:
                stream.stop()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self._stop_observer()
        producer, self._producer = self._producer, None
        self.role = "none"
        if producer is not None:
            if _lib_data_dir.still_admitted():
                producer.release()
            else:
                # Its last publication would be written into the folder that
                # took the place of ours (#1001 §4.4).
                producer._stop_streams()

    def run(self, stop) -> None:
        import _lib_fsevents as _fse
        _fse.set_delivery_notify(self.wake)
        try:
            while not stop.is_set():
                # Cleared before the step, so a delivery during it ends the
                # next wait at once (its events may be queued after the
                # step's pump drained).
                self._delivered.clear()
                try:
                    self.step()
                except Exception as exc:  # noqa: BLE001 — never the loop's
                    self.last_failure = type(exc).__name__
                    eprint(f"[discovery] producer step failed: "
                           f"{type(exc).__name__}")
                if stop.is_set():
                    break
                self._delivered.wait(self.STEP_SECONDS)
        finally:
            _fse.set_delivery_notify(None)
            try:
                self.close()
            except Exception as exc:  # noqa: BLE001
                eprint(f"[discovery] producer release failed: "
                       f"{type(exc).__name__}")


def _debug_discovery_defaults() -> dict:
    import _lib_ingest_frontier as _fr
    return {
        "mechanism": "unavailable", "role": "none",
        "coverage": {"state": "absent", "streams": 0, "historyStreams": 0,
                     "rootsCovered": 0, "incompleteProviders": 0,
                     "secondsSinceHeartbeat": None},
        "lastReplay": None,
        "counts": {"recordsWritten": 0,
                   "rescans": {r: 0 for r in _fr.RESCAN_REASONS},
                   "directoryExpansions": 0, "rotationsDeferred": 0,
                   "repairs": 0, "rearms": 0, "orphanCandidates": 0},
        "consumers": [],
        "work": {"dirEnumerations": {"claude": 0, "codex": 0},
                 "scopeEnumerations": {"codex": 0},
                 "sourceStats": {"claude": 0, "codex": 0},
                 "cursorRows": {}, "rollupChecks": 0},
    }


def _antigravity_dashboard():
    """The Antigravity source module, loaded when first asked for."""
    import _cctally_dashboard_antigravity
    return _cctally_dashboard_antigravity


#: What `POST /api/sync` can be asked to read (#1146 §6.10).
_SYNC_SOURCES = ("claude", "codex", "antigravity", "all")


def _debug_antigravity_ingest() -> "dict | None":
    """The `/api/debug/backend` ``antigravity_ingest`` object (#1146 §6.10):
    the ingest worker's counts, or None for a server that reads nothing."""
    worker = _antigravity_dashboard().active_worker()
    return None if worker is None else worker.debug()


def _debug_discovery() -> dict:
    """The `/api/debug/backend` ``discovery`` block (#789 spec 5.11, §11).

    Every string comes from a closed enum and every other value is a count,
    a duration or a boolean: no path, root identifier, volume label, account
    or transcript content, and a reason outside the closed set is ``other``.
    Each section fails closed to its defaults."""
    import _lib_discovery_producer as _dp
    import _lib_fsevents as _fse
    import _lib_ingest_frontier as _fr
    import _lib_work_counters as _work
    block = _debug_discovery_defaults()
    producer = _DISCOVERY_PRODUCER
    holder = producer.producer() if producer is not None else None
    try:
        block["mechanism"] = "fsevents" if _fse.available() else "unavailable"
        role = getattr(producer, "role", "none")
        block["role"] = role if role in ("holder", "observer") else "none"
    except Exception:  # noqa: BLE001 -- diagnostics fail closed.
        pass
    try:
        cov = _dp._read_coverage(_cctally_core.APP_DIR)
        coverage = block["coverage"]
        state = cov.get("state")
        coverage["state"] = (state if state in ("live", "released")
                             else "absent")
        roots = [r for r in (cov.get("roots") or ()) if isinstance(r, dict)]
        coverage["rootsCovered"] = len(roots)
        incomplete = cov.get("incomplete")
        listed = {entry.get("provider") for entry in (incomplete or ())
                  if isinstance(entry, dict)}
        # #789 fix9 (spec 5.5): a transcripts pass refused at the pass level
        # lists its provider incomplete until a later pass certifies.
        cache_mod = _cctally()._load_sibling("_cctally_cache")
        listed |= cache_mod.discovery_refused_providers()
        # #789 fix12 (spec 5.5, 5.11): a provider coverage never proves
        # (Codex, ``incomplete:held_open_writers``) is always incomplete
        # while the mechanism is available.
        if _fse.available():
            listed |= {spec.provider
                       for spec in cache_mod.discovery_root_specs()
                       if not _fr.discovery_covers(spec.provider)}
        coverage["incompleteProviders"] = len(listed)
        beat = _dp._parse_iso(cov.get("heartbeat_at"))
        if beat is not None:
            coverage["secondsSinceHeartbeat"] = round(
                max(0.0, time.time() - beat), 3)
        if holder is not None:
            diag = holder.diagnostics()
            coverage["streams"] = int(diag.get("streams_live", 0))
            coverage["historyStreams"] = sum(
                1 for r in holder.roots.values()
                if r.stream is not None and r.binding is not None
                and r.binding.history_uuid)
        elif producer is not None:
            streams, history = producer.observer_stream_counts()
            coverage["streams"], coverage["historyStreams"] = streams, history
    except Exception:  # noqa: BLE001 -- diagnostics fail closed.
        pass
    try:
        counts = block["counts"]
        if producer is not None:
            block["lastReplay"] = (dict(producer.last_replay)
                                   if producer.last_replay else None)
            counts["rescans"] = {r: int(producer.rescans_by_reason.get(r, 0))
                                 for r in _fr.RESCAN_REASONS}
        if holder is not None:
            diag = holder.diagnostics()
            counts["recordsWritten"] = (int(diag.get("changes", 0))
                                        + int(diag.get("rescans", 0)))
            counts["directoryExpansions"] = int(diag.get("expansions", 0))
            counts["rearms"] = int(diag.get("rearms", 0))
        registry = _fr.registry_counters()
        counts["rotationsDeferred"] = int(registry.get(
            "rotations_deferred", 0))
        counts["repairs"] = int(registry.get("repairs", 0))
        cache_mod = _cctally()._load_sibling("_cctally_cache")
        counts["orphanCandidates"] = int(
            cache_mod._DISCOVERY_ORPHAN_CANDIDATES[0])
        consumers = []
        for entry in cache_mod.discovery_consumer_states():
            if (entry.get("store") not in ("cache", "conversations")
                    or entry.get("provider") not in ("claude", "codex")
                    or entry.get("lastPlan") not in (
                        "full", "targeted", "caught_up")):
                continue
            consumers.append({
                "store": entry["store"], "provider": entry["provider"],
                "lagRecords": int(entry.get("lagRecords", 0)),
                "lastPlan": entry["lastPlan"],
                "reason": discovery_reason_code(entry.get("reason")),
                "outstanding": int(entry.get("outstanding", 0)),
                "polled": int(entry.get("polled", 0))})
        block["consumers"] = consumers
    except Exception:  # noqa: BLE001 -- diagnostics fail closed.
        pass
    try:
        snap = _work.snapshot()
        work = block["work"]
        for provider in ("claude", "codex"):
            work["dirEnumerations"][provider] = int(
                snap.get(_work.DIR_ENUMERATIONS, {}).get(provider, 0))
            work["sourceStats"][provider] = int(
                snap.get(_work.SOURCE_STATS, {}).get(provider, 0))
        work["scopeEnumerations"]["codex"] = int(
            snap.get(_work.SCOPE_ENUMERATIONS, {}).get("codex", 0))
        # Cursor tables are code-defined names, never data.
        work["cursorRows"] = {
            str(table): int(n)
            for table, n in sorted(snap.get(_work.CURSOR_ROWS, {}).items())
            if str(table).replace("_", "").isalnum()}
        work["rollupChecks"] = int(sum(
            snap.get(_work.ROLLUP_CHECKS, {}).values()))
    except Exception:  # noqa: BLE001 -- diagnostics fail closed.
        pass
    return block


def _discovery_producer_thread(stop_event) -> None:
    """The producer thread's body (#789 spec 5.8): started with the sync
    thread, never under ``--no-sync``."""
    global _DISCOVERY_PRODUCER
    producer = _DiscoveryProducer()
    _DISCOVERY_PRODUCER = producer
    producer.run(stop_event)


def _make_discovery_producer_thread(*, stop, no_sync):
    """The producer thread, or None under ``--no-sync`` (no producer and no
    stream: a passive dashboard stays unchanged)."""
    if no_sync:
        return None
    return threading.Thread(target=_discovery_producer_thread, args=(stop,),
                            daemon=True, name="dashboard-discovery-producer")


def _discovery_current_role() -> str:
    """``holder`` while this process's producer holds the lease, otherwise
    ``observer`` (another process may hold it; with none, coverage is
    unproven and the plans fall back)."""
    producer = _DISCOVERY_PRODUCER
    try:
        if producer is not None and producer.holding():
            return "holder"
    except Exception:  # noqa: BLE001
        pass
    return "observer"


def discovery_reason_code(reason) -> str:
    """``reason`` when it is in the closed set of spec 5.11 (§6's reasons and
    today's frontier reasons), otherwise ``other``: a fallback reason can
    carry an exception's text, which may name a path."""
    if reason is None:
        return "none"
    text = str(reason)
    try:
        codes = _discovery_reason_codes()
    except Exception:  # noqa: BLE001
        return "other"
    return text if text in codes else "other"

_OWNER_ATTENTION_NO_SYNC = False
_OWNER_ATTENTION_DEBT_DEFERRED = 0
#: Not-readable reasons no owner work resolves: contention ends by itself, and
#: a conversations store ahead of head waits for a newer binary.
_OWNER_ATTENTION_NOT_OWNER_WORK = frozenset({"maintenance", "busy",
                                             "schema_ahead"})
#: Stores whose version-ahead state today's owner opens heal (revision 32,
#: R32-2): the owner cache open trims cache.db back to the known head, and
#: owner `open_db` defers a version-ahead stats index to the epoch rebuild
#: worker, which rebuilds it from the journal.
_OWNER_HEALS_SCHEMA_AHEAD = frozenset({"cache", "stats"})


def _not_owner_work(store: str, reason) -> bool:
    """Whether a not-readable `store` reported with `reason` is nobody's
    owner work: contention (`maintenance`, `busy`) ends by itself, and a
    conversations store ahead of this binary stays refused as today (the
    binary cannot read a newer conversations schema). A version-ahead
    cache.db or stats.db is owner work (spec 5.5, revision 32: a reason
    today's full opener resolved inline, #787 / #861)."""
    if reason == "schema_ahead" and store in _OWNER_HEALS_SCHEMA_AHEAD:
        return False
    return reason in _OWNER_ATTENTION_NOT_OWNER_WORK


def _dashboard_owner_attention(store, readiness) -> None:
    """`register_owner_attention` callback (spec 5.5 Notification).

    Conversations and cache not-readable states go to `_wake_schema_writer`
    (its full conversations open also opens the cache owner first); stats
    states and every readable-store obligation set the owner-attention event,
    which the sync thread or the `--no-sync` obligation thread consumes.
    Never blocks, never opens a store: it runs on the reporting thread.
    """
    global _OWNER_ATTENTION_DEBT_DEFERRED
    reason = getattr(readiness, "reason", None)
    readable = bool(getattr(readiness, "readable", False))
    if not readable and _not_owner_work(store, reason):
        return
    if not readable and store in ("cache", "conversations"):
        _wake_schema_writer()
        return
    obligations = frozenset(getattr(readiness, "obligations", ()) or ())
    if store == _cctally_core.DOCTOR_OWNER_STORE:
        # AD28: a Doctor block to recompute. The sync thread's next build
        # does that; under `--no-sync` the obligation thread does.
        _OWNER_ATTENTION_EVENT.set()
        return
    if (readable and _OWNER_ATTENTION_NO_SYNC
            and obligations <= {"codex_maintenance_debt"}):
        # V1: a `--no-sync` dashboard records Codex debt (and a request's
        # pending ingest, which only a sync drains) and leaves it pending.
        _OWNER_ATTENTION_DEBT_DEFERRED += 1
        return
    _OWNER_ATTENTION_EVENT.set()
    if readable and "codex_maintenance_debt" in obligations:
        # A request's Codex debt can be conversations work too (a stale
        # contract, a from-zero replay's transcript half), which the full
        # conversations open performs; before #787 the live-tail ran that
        # open itself, so the owner runs it now rather than at the next
        # conversation-sync interval (parity rule).
        _wake_schema_writer()


#: Obligations the `--no-sync` obligation thread's owner opens drain (5.5).
_OBLIGATION_THREAD_DRAINS = frozenset({
    "quota_projection_incomplete", "content_revision_missing",
    "migration_error_sentinel", "legacy_migration_pending",
})


def _obligation_readiness(store: str):
    """The obligation thread's outstanding-work probe (revision 33, R32-V2):
    `QueryService.readiness` without the owner notification, so a refusal
    the probe observes never wakes the thread itself and resets its backoff;
    a state the owner cannot heal is retried on the backoff alone."""
    return _store_access().QueryService.readiness(store, notify=False)


def _cache_repair_marker_present() -> bool:
    """Whether a cache.db repair marker exists (revision 33, R32-V1): a
    stat, never an open. A query reads a marker whose owner PID is alive as
    `maintenance` without checking the owner's identity, so only an owner
    cache open recovers a stale one; the obligation thread runs that open
    once per interval while a marker exists."""
    import _cctally_db
    return _cctally_db._repair_marker_path(
        pathlib.Path(_cctally_core.CACHE_DB_PATH)).exists()


def _obligation_outstanding(readiness_of) -> bool:
    """True while a state the obligation thread drains is still reported.

    ``readiness_of(store)`` is `_obligation_readiness` (it never notifies).
    A conversations legacy bridge is not one: `--no-sync` never runs the
    bridge (5.5). A cache.db repair marker (R32-V1) is not counted here: the
    loop's own marker cadence (``marker_present`` / ``marker_drain``) runs
    only the owner cache open for it, never the whole drain."""
    for store in ("stats", "cache", "conversations"):
        try:
            r = readiness_of(store)
        except Exception:  # noqa: BLE001 — undecidable: keep the cadence
            return True
        if not r.readable:
            if _not_owner_work(store, r.reason):
                if r.reason == "schema_ahead":
                    continue
                return True     # contention: retry after it ends
            if store == "conversations" and r.reason == "legacy_bridge_pending":
                continue
            return True
        if frozenset(r.obligations or ()) & _OBLIGATION_THREAD_DRAINS:
            return True
    return False


def _dashboard_obligation_drain() -> None:
    """One `--no-sync` obligation pass (AD12): exactly the owner opens a
    `--no-sync` request thread performed before #787, and nothing else.

    Owner `open_db()` (cutover, content revision, migration-error
    reconciliation, the armed incomplete-projection reconcile, epoch deferral
    and its rebuild-worker launch), owner `open_cache_db()` (schema,
    migration, recovery; it launches no worker) and, for a conversations store
    that is not readable, `_wake_schema_writer(run_derivations=False)`. It
    never calls a `sync_*` or request entry and never requests a Codex drain,
    replay, inventory-bootstrap or quota-index worker, so recorded
    `codex_maintenance_debt` stays pending (V1)."""
    try:
        conn = open_db()
    except _cctally().StatsRebuildDeferred:
        pass    # a rebuild worker owns the index now; the next pass reads
    except Exception as exc:  # noqa: BLE001 — logged; the next pass retries
        eprint(f"[dashboard] obligation pass: stats open failed ({exc})")
    else:
        conn.close()
    try:
        open_cache_db_owner().close()
    except Exception as exc:  # noqa: BLE001
        eprint(f"[dashboard] obligation pass: cache open failed ({exc})")
    access = _store_access()
    conversations = access.QueryService.readiness("conversations")
    if (not conversations.readable
            and not _not_owner_work("conversations", conversations.reason)):
        _wake_schema_writer(run_derivations=False)


def _cache_repair_marker_identity():
    """The cache.db repair marker's file identity (device, inode, mtime), or
    None when it cannot be stat'ed: what "once per marker" keys on."""
    import _cctally_db
    try:
        st = os.stat(_cctally_db._repair_marker_path(
            pathlib.Path(_cctally_core.CACHE_DB_PATH)))
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns)


def _make_dashboard_marker_drain():
    """The marker-only obligation pass (revision 33, R32-V1; round 9 F5):
    exactly the owner cache open, whose full identity check recovers a stale
    marker and refuses a live one. A refusal is logged once per marker, not
    once per interval, so a repair that runs long (or hangs) does not print
    the same line forever."""
    logged = [object()]     # a sentinel no marker identity equals

    def marker_drain() -> None:
        try:
            open_cache_db_owner().close()
        except Exception as exc:  # noqa: BLE001 — the next interval retries
            identity = _cache_repair_marker_identity()
            if identity != logged[0]:
                logged[0] = identity
                eprint(f"[dashboard] obligation pass: cache open failed ({exc})")

    return marker_drain


#: The longest wait between timed obligation passes that drain nothing.
_OBLIGATION_BACKOFF_CAP_S = 300.0


def _dashboard_obligation_loop(*, stop, attention, interval, drain,
                               outstanding, marker_present=None,
                               marker_drain=None) -> None:
    """`_DashboardObligationThread`'s loop (AD12): wake on owner attention, or
    on a timer only while an obligation it drains is outstanding.

    The timer starts at ``interval``. A timed pass that leaves an obligation
    outstanding doubles it, up to `_OBLIGATION_BACKOFF_CAP_S`, so an
    obligation the owner opens cannot drain (a migration that fails the same
    way each time, an armed projection reconcile that swallows its failure
    after reading the whole journal) is not retried every interval for the
    dashboard's lifetime. Owner attention or a pass that drains everything
    resets it to ``interval``: a query that meets the obligation is a reason
    to try again now, as a `--no-sync` request did before #787.

    ``marker_present()`` (revision 33, R32-V1), when given, is a stat of the
    cache.db repair marker. Nothing notifies the owner about a marker (a
    query reads a live-looking one as `maintenance`, which is nobody's owner
    work), so the thread checks it once per ``interval``, and while one
    exists it runs ``marker_drain()`` (the owner cache open alone, which
    applies the full identity check, recovers a stale marker and refuses a
    live one) once per ``interval``, without backoff, between the whole
    drain's own passes (round 9 F5). When the marker is gone, one whole pass
    drains whatever the repair left behind. A stat that raises counts as a
    marker, retried on the next interval (F8). Without ``marker_drain`` the
    marker pass is ``drain``.

    Each pass runs inside its own `operation_boundary`, and a violation is
    logged and the loop continues (spec 5.2). ``stop`` is honoured on every
    wake; the shutdown path also sets ``attention`` so a blocked wait ends."""
    interval = max(0.05, float(interval))
    wait_s = interval
    remaining = wait_s  # of the whole drain's timed wait
    pending = True      # the first pass checks what startup left behind
    after_marker = False

    def _marker_outstanding() -> bool:
        if marker_present is None:
            return False
        try:
            return bool(marker_present())
        except Exception:  # noqa: BLE001 — unreadable: treat as outstanding
            return True

    def _pass(body) -> bool:
        if not _data_dir_usable():
            return False    # The shutdown that this reports ends the loop.
        try:
            with _cctally_core.operation_boundary("obligation-pass"):
                body()
            return True
        except (Exception, _cctally_core.QueryAuthorityViolation):  # noqa: BLE001
            _log_sync_iteration_failure()
            return False

    while not stop.is_set():
        if pending:
            timeout = remaining
            if _marker_outstanding():
                timeout = min(timeout, interval)
        elif marker_present is None:
            timeout = None
        else:
            timeout = interval
        woken = attention.wait(timeout=timeout)
        if stop.is_set():
            return
        if not woken:
            if pending:
                remaining -= timeout
            if not (pending and remaining <= 1e-9):
                if _marker_outstanding():
                    _pass(marker_drain or drain)
                    after_marker = True
                    continue
                if not after_marker:
                    continue
                # The marker is gone: one whole pass for what it left.
        attention.clear()
        after_marker = False
        drained = False

        def _whole():
            nonlocal drained
            drain()
            drained = not outstanding()

        _pass(_whole)
        pending = not drained
        if woken or not pending:
            wait_s = interval
        else:
            wait_s = min(_OBLIGATION_BACKOFF_CAP_S, wait_s * 2.0)
        remaining = wait_s


def _dashboard_doctor_recovery(*, ref, hub, sync_lock, runtime_bind) -> bool:
    """The `--no-sync` Doctor-only obligation (AD28): when the published
    snapshot's Doctor block is missing or records a gather exception
    (``_error``), recompute it (bypassing the memo, which may hold the very
    block being replaced), replace only ``doctor_payload`` and republish.
    The frozen accounting data is untouched. Returns whether the block still
    awaits an owner afterwards (the gather failed again).

    The gather runs outside ``sync_lock``; the patch and its publish run
    inside it, serialized with every other publisher (the update thread's
    republish has the same shape)."""
    tui = _cctally()._cctally_tui
    if not tui._tui_doctor_payload_needs_owner(ref.get()):
        return False
    payload = tui._tui_precompute_doctor_payload(
        dt.datetime.now(dt.timezone.utc), runtime_bind, use_memo=False)
    # #862 Task B (Codex Q2, I8y): queued in the owner class before the lock;
    # holding it is a store scope (nothing waits for admission inside).
    with _lib_cpu_pacer.admit("doctor-recovery", cls=_lib_cpu_pacer.OWNER), \
            sync_lock, _lib_cpu_pacer.store_scope():
        if not tui._tui_doctor_payload_needs_owner(ref.get()):
            return False   # a publisher replaced it meanwhile
        fresh = ref.replace_fields(doctor_payload=payload)
        hub.publish(fresh)
    return "_error" in payload


class _DoctorRecovery:
    """`_dashboard_doctor_recovery` bound to one dashboard's publishers."""

    def __init__(self, *, ref, hub, sync_lock, runtime_bind):
        self.ref = ref
        self._kwargs = dict(ref=ref, hub=hub, sync_lock=sync_lock,
                            runtime_bind=runtime_bind)

    def __call__(self) -> bool:
        return _dashboard_doctor_recovery(**self._kwargs)


def _make_dashboard_obligation_thread(*, stop, attention, interval,
                                      doctor_recovery=None):
    """The `--no-sync` obligation owner thread (AD12), at ``process``.

    ``doctor_recovery()``, when given, is the AD28 Doctor-only obligation:
    it runs after the store drain on every pass, and a block that still
    awaits an owner keeps the pass pending, so it retries on the same
    backoff."""

    def drain():
        _dashboard_obligation_drain()
        if doctor_recovery is not None:
            doctor_recovery()

    def outstanding():
        if _obligation_outstanding(_obligation_readiness):
            return True
        if doctor_recovery is None:
            return False
        return _cctally()._cctally_tui._tui_doctor_payload_needs_owner(
            doctor_recovery.ref.get())

    return threading.Thread(
        target=_owner_thread_target(lambda: _dashboard_obligation_loop(
            stop=stop, attention=attention,
            interval=max(5.0, float(interval)),
            drain=drain,
            outstanding=outstanding,
            marker_present=_cache_repair_marker_present,
            marker_drain=_make_dashboard_marker_drain(),
        )),
        daemon=True,
        name="dashboard-obligations",
    )


_INSTALL_WATCH = None


def _start_install_watch(boot):
    """Own the install watch on its own lifecycle thread, in every mode (#868).

    Not started from a git checkout, where file changes are development work,
    not installs.
    """
    global _INSTALL_WATCH
    if _cctally_core._is_dev_checkout():
        return None
    if _INSTALL_WATCH is not None:
        return _INSTALL_WATCH
    try:
        watch = InstallWatch(
            boot, worker_fn=lambda: getattr(_cctally(), "_UPDATE_WORKER", None))
        watch.start()
    except Exception as exc:  # noqa: BLE001
        eprint(f"[update] install watch not started ({exc})")
        return None
    _INSTALL_WATCH = watch
    return watch


def _stop_install_watch() -> None:
    global _INSTALL_WATCH
    watch, _INSTALL_WATCH = _INSTALL_WATCH, None
    if watch is not None:
        watch.stop()


def _dashboard_maybe_prune_retention() -> None:
    """#313 P3 (F7): throttled transcript retention prune driven from the
    independent conversation sync thread. Opens a dedicated transcript
    connection (no provider flock, no open transaction) for the orchestrator.
    No-op when retention is disabled; never raises (a prune failure must not
    crash the sync thread). In the dashboard this visit is what services the
    forced-retention debt (#1157 spec §3.8 rule 6): armed debt makes it due,
    and the visit completing an enumeration started under the current debt
    generation settles it."""
    try:
        c = sys.modules["cctally"]
        from _cctally_config import resolve_prune_retention_days
        import _lib_conversation_retention as retention
        retention_days = resolve_prune_retention_days(c.load_config())
        if retention_days <= 0:
            return
        conn = c.open_conversations_db(attach_cache=False)
        try:
            # #862 Task B: the enumeration of expired groups is bounded per
            # pass and resumed on the next (a cold full enumeration held this
            # thread ~27 s at full size), and paced between groups within the
            # bound a held provider flock allows.
            with _lib_cpu_pacer.bounded(
                    _lib_cpu_pacer.LOCKED_PAUSE_BUDGET_SECONDS):
                retention._maybe_prune_conversation_retention(
                    conn,
                    now_utc=dt.datetime.now(dt.timezone.utc),
                    retention_days=retention_days,
                    record_phase=_lib_tick_stats.record_maintenance_phase,
                    scan_budget_s=retention.SCAN_SLICE_SECONDS,
                    scan_checkpoint=_lib_cpu_pacer.pace,
                )
        finally:
            conn.close()
    except Exception:
        pass


def _conversation_frontier_context():
    """Roots, hook guards and trust decisions for transcript fast-negatives.

    This mirrors the main ingest frontier's evidence contract.  It is kept at
    call time because tests and dev instances redirect every path after module
    import, and because Codex hook roots are provider-root dependent.
    """
    frontier_mod = _cctally()._load_sibling("_lib_ingest_frontier")
    claude_roots = tuple(_cctally_core._resolve_claude_projects_dirs())
    codex_homes = tuple(_cctally()._codex_home_roots())
    # #970: native-home recognition, never a hard-coded `<home>/sessions`, so
    # an archive directory is certified evidence and a permitted location.
    codex_roots = frontier_mod.codex_frontier_roots(codex_homes)
    claude_guards = (_cctally_core.CLAUDE_SETTINGS_PATH,)

    try:
        codex_hooks_mod = _cctally()._load_sibling("_lib_codex_hooks")
        hook_roots = codex_hooks_mod.codex_hook_roots(codex_homes)
        # config.toml joins the guard set (#719 §2.6a): a certificate seeded
        # while the handler was enabled must not survive Codex flipping
        # `enabled = false` under it.
        codex_guards = codex_hooks_mod.codex_frontier_guard_paths(hook_roots)
    except Exception:
        codex_hooks_mod = None
        hook_roots = ()
        codex_guards = ()

    def claude_trusted():
        try:
            setup_mod = _cctally()._load_sibling("_cctally_setup")
            settings = setup_mod._load_claude_settings()
            hooks = settings.get("hooks", {})
            return all(
                any(
                    frontier_mod.is_dashboard_activity_claude_hook_handler(handler)
                    for group in hooks.get(event, ())
                    if isinstance(group, dict)
                    for handler in group.get("hooks", ())
                )
                for event in _cctally().SETUP_HOOK_EVENTS
            )
        except Exception:
            return False

    def codex_trusted():
        # Counting owned handlers proved nothing about whether Codex would
        # run them (#719). Route through the one shared kernel, which is
        # fail-closed on every state that is not `installed_enabled`.
        if codex_hooks_mod is None:
            return False
        return codex_hooks_mod.codex_hook_roots_all_enabled(hook_roots)

    return frontier_mod, {
        "claude": (claude_roots, claude_guards, claude_trusted()),
        "codex": (codex_roots, codex_guards, codex_trusted()),
    }


def _conversation_frontier_plans(conn):
    """Return `(frontier, cutoff, context, plans)` or None for safe full work."""
    try:
        # A lightweight fake connection used by the scheduling algebra tests
        # has no `execute`; production connections always do.  The fallback is
        # the pre-#682 full pass, never a skipped sync.
        if not callable(getattr(conn, "execute", None)):
            return None
        frontier_mod, context = _conversation_frontier_context()
        app_dir = _cctally_core.APP_DIR
        frontier = getattr(_conversation_sync_pass, "_frontier", None)
        if frontier is None or frontier.app_dir != app_dir:
            frontier = frontier_mod.ConversationSyncFrontier(app_dir)
            _conversation_sync_pass._frontier = frontier
        cutoff = frontier.capture_cutoff()
        cache_mod = _cctally()._load_sibling("_cctally_cache")
        role = _discovery_current_role()
        plans = {}
        engaged = {}
        for provider, (roots, guards, _trusted) in context.items():
            # #789 spec 5.8: covered or fallback while discovery is engaged
            # (whenever the mechanism is available, spec D11); otherwise
            # today's planner unchanged.
            try:
                engaged[provider] = bool(
                    cache_mod._discovery_engaged(conn, provider))
            except Exception:  # noqa: BLE001 — unreadable: today's planner
                engaged[provider] = False
            if engaged[provider]:
                plans[provider] = cache_mod.discovery_plan(
                    frontier, provider, "transcripts", conn, role=role,
                    fallback=(lambda provider=provider, roots=roots,
                              guards=guards: frontier.plan_provider(
                                  provider, conn, roots=roots,
                                  guard_paths=guards)))
            else:
                plans[provider] = frontier.plan_provider(
                    provider, conn, roots=roots, guard_paths=guards)
        _CONVERSATION_DISCOVERY_ENGAGED.clear()
        _CONVERSATION_DISCOVERY_ENGAGED.update(engaged)
        return frontier_mod, frontier, cutoff, context, plans
    except Exception:
        # Missing/malformed evidence is not a background-worker failure.  It is
        # authorization for the original exhaustive pass.
        return None


#: #789 spec 5.8: per provider, whether the conversation pass's latest plan
#: went through discovery (read by the pass on the same thread).
_CONVERSATION_DISCOVERY_ENGAGED: "dict[str, bool]" = {}


def _covered(plan) -> bool:
    return bool(getattr(getattr(plan, "discovery", None), "covered", False))


class _ConversationPassStatus(str):
    """Validated status string carrying fixed-size pass diagnostics.

    ``drain`` is the pass's evidence for writeIo's startup admission hold
    (#939 D5, `_conversation_drain_info`), or ``None``. ``changed_rows`` says
    whether the pass changed any row on its connection (unknown reads as
    changed) and ``fts_eligible`` whether the conversation FTS verification
    is automatically due on the store (``None`` when it could not be read);
    the loop's `_ConversationFtsStep` reads both (#1094 D6)."""

    def __new__(cls, status, *, modes=None, files=None, drain=None,
                changed_rows=True, fts_eligible=None):
        obj = str.__new__(cls, status)
        obj.modes = dict(modes or {})
        obj.files = dict(files or {})
        obj.drain = drain
        obj.changed_rows = bool(changed_rows)
        obj.fts_eligible = fts_eligible
        return obj


def _conversation_fts_eligible(conn) -> "bool | None":
    """Whether the conversation FTS verification is automatically due on the
    pass's store (#1094 D5/D6), read on the pass's own connection; ``None``
    when it cannot be read (a double without ``execute``, a store error)."""
    if not callable(getattr(conn, "execute", None)):
        return None
    try:
        import _lib_conversation_fts_integrity as fts
        return bool(fts.automatically_eligible(
            fts.read_state(conn), now=dt.datetime.now(dt.timezone.utc)))
    except Exception:  # noqa: BLE001 — diagnostic only: unknown eligibility
        return None


class _ConversationFtsStep:
    """The dashboard's automatic conversation FTS verification (#1094 D6).

    The conversation loop calls `maybe_run` after every pass. The step runs
    after a pass that ended ``ok`` and changed no rows, or after any ``ok``
    pass once the store has been automatically eligible for
    ``POSTPONE_SECONDS`` without such an idle pass, so a dashboard that
    ingests on every pass cannot postpone it forever. It runs in its own
    write-I/O maintenance interval, outside the pass, which writeIo excludes
    from its steady statistic as index maintenance from the moment it begins
    (review F1, C2); a failure is logged and swallowed.

    An outcome that commits no ``lastAttemptAt`` leaves the store eligible,
    so the step backs off in this process (review F5): ``RETRY_AFTER_SECONDS``
    per outcome, ``RETRY_AFTER_FAILURE_SECONDS`` after an exception (its
    failure line is logged once per attempt), and never again after
    ``unavailable``. The other outcomes commit ``lastAttemptAt``, whose
    24-hour cooldown makes the pass read the store ineligible. A backoff
    does not restart the postponement clock (review C3): the step runs at
    the first idle ``ok`` pass after the retry deadline, or at the first
    ``ok`` pass after both the deadline and ``POSTPONE_SECONDS`` from when
    the store became eligible.

    `pending` feeds writeIo's startup hold: eligible on the pass's own
    reading, and no outcome other than ``busy`` yet in this process (a
    failure counts as an outcome, so a store the step cannot open never holds
    admission for the dashboard's life). A step that has only ever been
    ``busy`` stops holding once the store has been eligible for
    ``POSTPONE_SECONDS``: writeIo's hold has no maximum of its own."""

    POSTPONE_SECONDS = 3600.0
    RETRY_AFTER_SECONDS = {"busy": 300.0, "deferred": 900.0,
                           "skipped": 900.0, "unavailable": math.inf}
    RETRY_AFTER_FAILURE_SECONDS = 3600.0

    def __init__(self, run=None):
        self._run = run if run is not None else self._verify
        self._settled = False
        self._busy = False
        self._eligible_since = None
        self._first_eligible = None
        self._retry_after = 0.0
        self._retry_at = None

    @staticmethod
    def _verify():
        import _lib_conversation_fts_integrity as fts
        return fts.verify_conversation_fts(mode="automatic", notice=eprint)

    def pending(self, eligible, now=None) -> bool:
        # Only a positive reading holds: an error pass cannot read the store,
        # and the step never runs after one.
        if eligible is not True or self._settled:
            return False
        if now is not None:
            if self._first_eligible is None:
                self._first_eligible = now
            elif (self._busy and now - self._first_eligible
                    >= self.POSTPONE_SECONDS):
                return False
        return True

    def maybe_run(self, status, monotonic) -> "float | None":
        """Run the step when this pass calls for it; return the monotonic
        time it ended (the next pass's anchor), or None when it did not run."""
        if status != "ok":
            return None
        eligible = getattr(status, "fts_eligible", None)
        now = monotonic()
        if eligible is False:
            self._eligible_since = None
            return None
        if self._first_eligible is None and eligible is True:
            self._first_eligible = now
        # The postponement clock runs through a retry backoff (review C3):
        # only an ineligible reading or an outcome that records an attempt
        # restarts it.
        if self._eligible_since is None:
            self._eligible_since = now
        if self._retry_at is not None and now < self._retry_at:
            return None
        idle = not getattr(status, "changed_rows", True)
        if not idle and now - self._eligible_since < self.POSTPONE_SECONDS:
            return None
        self.run()
        if self._retry_after <= 0:
            self._eligible_since = None
        ended = monotonic()
        self._retry_at = (ended + self._retry_after
                          if self._retry_after > 0 else None)
        return ended

    def run(self) -> "str | None":
        import _lib_conversation_fts_integrity as fts
        interval = _lib_write_io.begin_interval("maintenance")
        raised = False
        try:
            # Excluded from the steady statistic from its start (review C2),
            # not only once it has ended.
            _lib_write_io.open_index_maintenance(interval)
            try:
                outcome = getattr(self._run(), "outcome", None)
            except Exception as exc:  # noqa: BLE001 — never stops ingest
                eprint(fts.TEXT_CHECK_FAILED.format(
                    kind=type(exc).__name__, error=exc))
                outcome = None
                raised = True
        finally:
            _lib_write_io.mark_index_maintenance(
                _lib_write_io.end_interval(interval), interval=interval)
        if raised:
            self._retry_after = self.RETRY_AFTER_FAILURE_SECONDS
        else:
            self._retry_after = self.RETRY_AFTER_SECONDS.get(outcome, 0.0)
        if outcome == "busy":
            self._busy = True
        else:
            self._settled = True
        return outcome


def _conversation_drain_info(conn, status, modes, plans, results,
                             certifiable) -> dict:
    """What one ``ok`` pass tells writeIo's admission hold (#939 D5).

    Per provider: its census and residual (``None`` for ``caught_up``, which
    carries the previous one forward), plus an empty ``"pass"`` status entry
    (an error pass's is non-empty: `_conversation_failed_drain`). For Codex,
    its unpublished deferrals and, while the hold is placed, the stored facts
    of every deferral the evaluator tracks, read at the pass's end. The pass
    is census-complete only when its status is ``ok``, both censuses are
    complete, the facts could be read and no detached Codex worker is in
    progress at its end.
    """
    import _lib_ingest_frontier as frontier_lib
    providers = {"pass": {"mode": "full", "residual": ()}}
    census = status == "ok"
    for provider in ("claude", "codex"):
        mode = modes.get(provider, "not_observed")
        stats = results.get(provider)
        plan = plans.get(provider) if plans else None
        expected = len(plan.paths) if plan is not None else 0
        census = census and frontier_lib.conversation_census_complete(
            mode, stats, expected_paths=expected)
        providers[provider] = {
            "mode": mode,
            "residual": (None if mode == "caught_up"
                         else _lib_write_io.conversation_residual(stats)),
        }
    codex_mode = modes.get("codex")
    deferrals = (None if codex_mode == "caught_up" or "codex" not in results
                 else _lib_write_io.unpublished_deferrals(results.get("codex")))
    facts = {}
    if conn is not None and _lib_write_io.admission_held():
        entries = dict(_lib_write_io.startup_watch())
        for path, (identity, _covered, keys) in (deferrals or {}).items():
            prior = entries.get(path)
            entries[path] = (identity,
                             frozenset(keys) | (prior[1] if prior else frozenset()))
        entries = {path: entry for path, entry in entries.items()
                   if entry[0] is not None}
        if entries:
            try:
                facts = read_codex_startup_deferral_facts(conn, entries)
            except Exception as exc:  # noqa: BLE001 — missing facts keep the hold
                eprint(f"[conversations] startup facts unavailable: {exc}")
                census = False
    if census:
        census = not _codex_worker_in_progress()
    return {"census_complete": bool(census), "certifiable": bool(certifiable),
            "providers": providers, "deferrals": deferrals, "facts": facts}


def _bulk_shutdown_fence() -> None:
    try:
        import _lib_bulk_pass
        import _lib_child_admission
        _lib_bulk_pass.shutdown_fence()
        _lib_child_admission.admission().close()
    except Exception as exc:  # noqa: BLE001 — teardown continues
        eprint(f"[dashboard] bulk-pass shutdown fence failed: {exc}")


def _install_bulk_coordinator() -> None:
    """Enable the admission point and install the bulk coordinator, with
    the build identity computed once at boot (#1157 §3.3, §3.5)."""
    import _lib_bulk_pass
    import _lib_child_admission
    adm = _lib_child_admission.admission()
    adm.enable()
    if _lib_bulk_pass.coordinator() is not None:
        return
    bin_dir = _lib_bulk_pass.BIN_DIR
    _lib_bulk_pass.install_coordinator(_lib_bulk_pass.BulkCoordinator(
        admission=adm, build=_lib_bulk_pass.build_identity(bin_dir),
        bin_dir=bin_dir, pacer=_lib_cpu_pacer.PACER))


def _codex_worker_in_progress() -> bool:
    """Whether a detached Codex worker is requested or running (#939 D5); an
    unknown worker state counts as one (it keeps the hold)."""
    import _lib_codex_worker_lifecycle as lifecycle
    try:
        # #1157 §3.5: a Codex worker the admission point holds (queued,
        # starting, live, or a drain that exec'd into its verify and is not
        # yet reaped) is in progress even before its attempt record exists.
        import _lib_child_admission
        if _lib_child_admission.admission().held(
                {"replay-drain", "prune-drain", "inventory-bootstrap"}):
            return True
        return bool(lifecycle.any_in_progress(
            _cctally_core.APP_DIR, now=time.time()))
    except Exception:  # noqa: BLE001 — unknown worker state: keep the hold
        return True


def _connection_changes(conn) -> "int | None":
    """``conn.total_changes``: rows changed on the connection since it was
    created, including the store open's own migrations, imports and replays
    (#939 R9-01) and changes later rolled back; None when it cannot be read
    (unknown reads as changed). A double without the attribute changes
    nothing."""
    try:
        return int(getattr(conn, "total_changes", 0) or 0)
    except Exception:  # noqa: BLE001
        return None


def _conversation_failed_drain(status: str, error_name: str, *,
                               changed_rows: bool) -> dict:
    """What a pass that ended in ``error`` or ``store_unavailable`` tells
    writeIo's admission hold (#939 D5).

    A failure can commit work before it propagates (D1's prepared prefix, a
    Codex publication unit), and no residual can prove that work was not
    catch-up progress (#939 R7-01, R8-01). So a failing pass that changed any
    row on its own connection since its creation, the open's migrations
    included (``changed_rows``, R9-01), and a failed open, which leaves no
    connection to ask (R10-01), are incomplete censuses: they never anchor a
    settle. A pass that opened and changed nothing can repeat for the dashboard's whole life, so it is
    census-complete (unless a detached Codex worker is in progress) with its
    status and exception class as its residual: an identical failure settles,
    and a later ``ok`` pass, whose status entry is empty, changes the digest.
    It is never certifiable, so it never releases as drained. The provider
    residuals and deferrals carry forward."""
    return {"census_complete": (not changed_rows
                                and not _codex_worker_in_progress()),
            "certifiable": False,
            "providers": {"pass": {
                "mode": "full",
                "residual": (("status", status),
                             ("exception", error_name))}},
            "deferrals": None, "facts": {}}


#: #862 Task B: the CPU each conversation provider's last sync of a plan mode
#: spent (the conversation thread's own), reserved before the next one; a
#: mode not measured yet in this process reserves its cold cost
#: (`_lib_cpu_pacer.cold_cost`, I8z), never nothing.
_CONVERSATION_SYNC_COSTS: "dict[tuple[str, str], float]" = {}


#: #789 spec 5.7: when the covered conversation owner runs the Codex
#: rollup-attribution detector.
_CONVERSATION_ROLLUP_CLOCK = CodexRollupAttributionClock()


def _conversation_rollup_clock():
    return _CONVERSATION_ROLLUP_CLOCK


def _conversation_rollup_attribution(conn) -> None:
    """A covered caught-up pass's due rollup-attribution detector (#789 spec
    5.7): a reconcile-only Codex conversation sync, under its own lock. A
    transient store error is logged and retried at the next due pass."""
    clock = _conversation_rollup_clock()
    now = time.monotonic()
    if not clock.due(conn, now=now):
        return
    try:
        # #789/#863 D12: through the one sync adapter.
        discovery_sync(conn, "codex", "transcripts", role="holder",
                       sync_fn=sync_codex_conversations, only_paths=set(),
                       reconcile_rollups=True)
    except (OSError, sqlite3.OperationalError) as exc:
        eprint(f"[conversations] codex rollup attribution deferred: "
               f"{type(exc).__name__}")
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return
    clock.ran(conn, now=now)


@contextlib.contextmanager
def _conversation_walk_report(provider, plan, reports):
    """A full discovery-engaged walk's report (#789 spec 5.5)."""
    if not (_CONVERSATION_DISCOVERY_ENGAGED.get(provider)
            and plan.mode == "full"):
        yield None
        return
    with _cctally()._load_sibling("_cctally_cache").collect_walk_report(
            provider) as report:
        reports[provider] = report
        yield report


#: #1157 spec §3.4: this pass's bulk children's committed change counts,
#: summed; None once any child's outcome is unknown (possibly changed). Reset
#: at each pass's start, read in its `finally` with the connection's own.
_CONVERSATION_CHILD_CHANGES = threading.local()


def _http_refresh_scope(handler_cls):
    """#1157 spec §3.2: an HTTP request thread's locked refresh never starts
    a bulk child. Inside this scope a bulk pass is handed to the periodic
    owner (`request_sync(refresh=False)` plus the owner wake) and the
    provider is treated as ``lock_contended``; the scope's ``request_id`` is
    then set. A null scope when no coordinator is installed."""
    bulk_pass = sys.modules.get("_lib_bulk_pass")
    if bulk_pass is None or bulk_pass.coordinator() is None:
        return contextlib.nullcontext()
    import _lib_bulk_operations

    def hand_off():
        request_id = handler_cls.snapshot_ref.request_sync(refresh=False)
        _OWNER_ATTENTION_EVENT.set()
        return request_id

    return _lib_bulk_operations.http_refresh_scope(hand_off)


def _conversation_child_changes() -> "int | None":
    return getattr(_CONVERSATION_CHILD_CHANGES, "value", 0)


def _locked_sync_pauses(provider, mode):
    """The one pause bound a provider's locked transcript sync shares (#862
    Task B). A Codex whole-tree walk opens its own, split between discovery
    and what follows it (#1218, `_cctally_cache._paced_codex_walk`)."""
    if provider == "codex" and mode != "targeted":
        return contextlib.nullcontext()
    return _lib_cpu_pacer.bounded(_lib_cpu_pacer.LOCKED_PAUSE_BUDGET_SECONDS)


def _conversation_provider_sync(conn, provider, sync_fn, *, mode,
                                report=None, **sync_kwargs):
    """One provider's transcript sync (#1157 spec §3.2): a bulk pass runs in
    an exiting child this thread waits for, any other in-process exactly as
    before. Records the pass's CPU (the child's actual CPU when it ran) as
    this mode's learned cost, and the child's change evidence."""
    cpu0 = time.thread_time()
    routed = None
    bulk_pass = sys.modules.get("_lib_bulk_pass")
    if bulk_pass is not None and bulk_pass.coordinator() is not None:
        import _lib_bulk_operations
        routed = _lib_bulk_operations.dispatch(
            conn, f"{provider}-conversations",
            only_paths=sync_kwargs.get("only_paths"),
            rebuild=bool(sync_kwargs.get("rebuild")),
            args={"reconcile_rollups":
                  bool(sync_kwargs.get("reconcile_rollups"))},
            report=report)
    if routed is None:
        # #789/#863 D12: through the one sync adapter.
        stats = discovery_sync(
            conn, provider, "transcripts", role="holder",
            sync_fn=sync_fn, **sync_kwargs).stats
        _CONVERSATION_SYNC_COSTS[(provider, mode)] = max(
            0.0, time.thread_time() - cpu0)
        if provider == "codex":
            # #1157 spec §3.2: an in-process pass's decode-error skips feed
            # the bulk predicate's memo, as a child's reply does.
            import _lib_bulk_predicate
            _lib_bulk_predicate.remember_decode_errors(stats)
        return stats
    previous = _conversation_child_changes()
    _CONVERSATION_CHILD_CHANGES.value = (
        None if previous is None or routed.changes is None
        else previous + routed.changes)
    if not (routed.failed or routed.handed_off):
        _CONVERSATION_SYNC_COSTS[(provider, mode)] = max(0.0, routed.cpu_s)
    return routed.stats


def _codex_owed_plan(conn, plan):
    """The caught-up Codex plan, or a whole-scope plan when the store still
    owes one (#1157 spec §3.8 rule 5): an armed slice fence, which the
    whole-scope pass clears (in-process when the predicate finds no bulk
    work). Armed forced-retention debt is not owed pass work (rule 6): the
    ordinary budgeted visit after this pass services it. The plan's reason
    names what was owed."""
    try:
        owed = _cctally()._load_sibling(
            "_cctally_cache").codex_conversation_owed(conn)
    except Exception:  # noqa: BLE001 — the planner's answer stands
        return plan
    if owed is None:
        return plan
    try:
        return replace(plan, mode="full", paths=frozenset(), reason=owed)
    except TypeError:
        return plan


def _codex_rollups_reconciled(stats) -> bool:
    """Whether a Codex conversation pass ran its rollup reconciliation to
    the end: not a stopped slice, not contended or failed, not deferred."""
    return (stats is not None
            and not getattr(stats, "slice_stopped", False)
            and not getattr(stats, "lock_contended", False)
            and not getattr(stats, "deferred_reason", None))


def _conversation_sync_pass() -> str:
    """One WHOLE transcript-ingest pass (#583 S4 / F5).

    Store open, both provider syncs, the retention prune and the close. The
    loop measures this callable's duration as `work`, so anything left outside
    it would be work outside the duty denominator — exactly the F5 defect.

    Returns a status from `_lib_tick_stats.CONVERSATION_STATUSES`. The prune is
    attempted whenever the store OPENED, including after a failing sync: the
    documented contract is a throttled prune driven by this thread, not a prune
    conditional on a successful ingest.

    #780 makes the prune's own phases visible without moving them out of this
    measured body. The plan asked for retention to leave the measured body; it
    must not, because F5 above is exactly the rule that anything left outside it
    is work outside the duty denominator, and reclaim is real work this thread
    performs. What the reclaim actually needed was its own reporting, not its
    own denominator: `delete`, `reclaim` and `checkpoint` are each recorded in
    `_lib_tick_stats`'s separate maintenance ring with a duration, an outcome
    and a pending flag, so a long reclaim can no longer hide inside one
    `conversation_sync status="ok"` while the duty bound still covers it.

    The returned status describes the OPEN and the two SYNCS, and nothing else.
    `_dashboard_maybe_prune_retention`'s outcome is discarded here and that
    function ends in `except Exception: pass`, so a pass that ingested cleanly
    and then failed only in the prune reports `ok`. Widening the status to
    cover the prune would mean widening `CONVERSATION_STATUSES`, which is a
    closed set by design.

    When the primary open FAILS the pass must not prune, and this is a
    constraint rather than a detail. `_dashboard_maybe_prune_retention` opens
    its own conversations connection and reaches the retention due/throttle
    check only after that open, so an unconditional prune would attempt a
    second open of the same unopenable store on every pass, swallow the
    failure, and repeat. The duty bound would cap CPU share while doing nothing
    about the duplicated migration, recovery and I/O pressure. The invariant is
    therefore NO SECOND OPEN ATTEMPT AFTER A FAILED OPEN — stated that narrowly
    because a successful pass opens the store twice by design, once here and
    once inside the prune.
    """
    try:
        conn = open_conversations_db()
    except (OSError, sqlite3.DatabaseError) as exc:
        eprint(f"[conversations] background sync unavailable: {exc}")
        # The open can commit work before it fails (a resumable migration's
        # chunks), and with no connection to ask nothing proves it did not:
        # file metadata cannot (a reused WAL keeps its size, mtimes are
        # coarse), so a failed open is inconclusive, read as changed
        # (#939 R9-01, R10-01).
        return _ConversationPassStatus(
            "store_unavailable",
            drain=_conversation_failed_drain(
                "store_unavailable", type(exc).__name__, changed_rows=True))
    status = "ok"
    error_name = None
    # Rows changed on this pass's connection, from its creation (#939 R8-01,
    # R9-01): the open's migrations and imports run on it too.
    changed_rows = True
    modes = {"claude": "not_observed", "codex": "not_observed"}
    files = {"claude": 0, "codex": 0}
    results = {}
    plans = None
    certifiable = False
    drain = None
    fts_eligible = None
    _CONVERSATION_CHILD_CHANGES.value = 0
    try:
        # #789: this pass's engagement only; the planner records it.
        _CONVERSATION_DISCOVERY_ENGAGED.clear()
        planned = _conversation_frontier_plans(conn)
        if planned is None:
            modes = {"claude": "full", "codex": "full"}
            # #862 Task B: each locked sync's pauses share one bound (below),
            # and (Codex Q2, I8y) each queues its expected CPU in the owner
            # class before its writer flock, outside any transaction, as the
            # targeted branch does.
            for provider, sync_fn in (
                    ("claude", sync_claude_conversations),
                    ("codex", sync_codex_conversations)):
                if _lib_cpu_pacer.outside_transaction(conn):
                    _lib_cpu_pacer.reserve(_CONVERSATION_SYNC_COSTS.get(
                        (provider, "full"), _lib_cpu_pacer.cold_cost("full")))
                with _locked_sync_pauses(provider, "full"):
                    results[provider] = _conversation_provider_sync(
                        conn, provider, sync_fn, mode="full")
            import _lib_ingest_frontier as frontier_lib
            certifiable = all(
                frontier_lib.conversation_sync_certifiable(
                    "full", results.get(provider))
                for provider in ("claude", "codex"))
        else:
            frontier_mod, frontier, cutoff, context, plans = planned
            walk_reports = {}
            modes = {
                provider: plans[provider].mode
                for provider in ("claude", "codex")
            }
            for provider, sync_fn in (
                ("claude", sync_claude_conversations),
                ("codex", sync_codex_conversations),
            ):
                plan = plans[provider]
                if provider == "codex" and plan.mode == "caught_up":
                    # #1157 spec §3.8 rule 5: an armed slice fence is
                    # serviced past the shortcut (armed debt is not, rule 6).
                    plan = plans[provider] = _codex_owed_plan(conn, plan)
                    modes[provider] = plan.mode
                if plan.mode == "caught_up":
                    if provider == "claude":
                        # #1072 §4.12: accounting changes and durable rollup
                        # work reach a pass even when no transcript changed.
                        # The result leaves the certificate as it is: what
                        # this step cannot finish leaves a durable pending key
                        # (a full plan next) or is retried next tick, so a
                        # transient store error here (a `database is locked`)
                        # is logged and costs this tick neither its Codex leg
                        # nor a `store_unavailable` status. Only operational
                        # and I/O errors are transient: a malformed store
                        # (`sqlite3.DatabaseError`) still reaches the tick's
                        # store handler.
                        try:
                            sync_claude_rollup(conn)
                        except (OSError, sqlite3.OperationalError) as exc:
                            eprint("[conversations] claude rollup step "
                                   f"deferred: {exc}")
                            try:
                                conn.rollback()
                            except Exception:  # noqa: BLE001 — best effort
                                pass
                    elif (getattr(plan, "reason", None)
                          == _cctally()._load_sibling(
                              "_lib_ingest_frontier").DEBT_HOLD_REASON):
                        # #862 §1 F2.4(d), FIX14 item 2: the conversation
                        # frontier holds a debt-only store, whose hold read
                        # pending `codex_conversation_prune_debt`, without
                        # the walk that asked for its drain, and no hook
                        # writes conversations.db, so the request (dropped
                        # while the first build ran, or throttled) is
                        # re-derived here, in the order that lets the
                        # drain's settlement run (the inventory bootstrap
                        # while the identity inventory is pending). The
                        # drain's spawn throttle bounds it.
                        try:
                            _cctally()._load_sibling(
                                "_cctally_cache"
                            ).request_codex_prune_drain_in_order()
                        except Exception as exc:  # noqa: BLE001
                            eprint("[conversations] codex prune drain "
                                   f"request failed: {exc}")
                    if (provider == "codex"
                            and _CONVERSATION_DISCOVERY_ENGAGED.get("codex")
                            and _covered(plan)):
                        _conversation_rollup_attribution(conn)
                    results[provider] = None
                    continue
                sync_kwargs = {}
                rollup_due = False
                if plan.mode == "targeted":
                    sync_kwargs["only_paths"] = set(plan.paths)
                    if (provider == "codex"
                            and _CONVERSATION_DISCOVERY_ENGAGED.get("codex")
                            and _covered(plan)
                            and _CONVERSATION_ROLLUP_CLOCK.due(
                                conn, now=time.monotonic())):
                        # #789 spec 5.7: the detector, due by cadence or a
                        # thread-metadata revision, under this sync's lock.
                        sync_kwargs["reconcile_rollups"] = True
                        rollup_due = True
                elif plan.reason == "source_replaced":
                    # Conversation ingesters deliberately size-skip ordinary
                    # same-length files. A ticketed mtime change at the stored
                    # size is therefore replacement evidence and needs the
                    # provider's from-zero replay before it can be certified.
                    sync_kwargs["rebuild"] = True
                # #862 Task B: a provider's sync holds the conversations
                # writer lock throughout, where the CPU pacer may not sleep,
                # so its expected CPU (its last sync of this mode) is reserved
                # first, outside any transaction.
                if _lib_cpu_pacer.outside_transaction(conn):
                    _lib_cpu_pacer.reserve(_CONVERSATION_SYNC_COSTS.get(
                        (provider, plan.mode),
                        _lib_cpu_pacer.cold_cost(plan.mode)))
                # #862 Task B (M7's "conversation alone" peaks): the locked
                # walk past discovery checkpoints between files and
                # conversations with no transaction open
                # (`_lib_cpu_pacer.locked_checkpoint`); every pause under the
                # provider's writer flock, discovery's included, shares this
                # one bound.
                with _locked_sync_pauses(provider, plan.mode), \
                        _conversation_walk_report(
                            provider, plan, walk_reports) as walk_report:
                    results[provider] = _conversation_provider_sync(
                        conn, provider, sync_fn, mode=plan.mode,
                        report=walk_report, **sync_kwargs)
                if (provider == "codex"
                        and _CONVERSATION_DISCOVERY_ENGAGED.get("codex")
                        and (rollup_due or plan.mode == "full")
                        and _codex_rollups_reconciled(results[provider])):
                    # A full walk reconciles every rollup itself; a stopped
                    # slice, a contended or failed pass, or a deferral
                    # reconciled nothing (#1157 spec §3.8 rule 7).
                    _CONVERSATION_ROLLUP_CLOCK.ran(conn, now=time.monotonic())

            files = {
                provider: int(getattr(results.get(provider), "files_total", 0) or 0)
                for provider in ("claude", "codex")
            }

            cache_mod = _cctally()._load_sibling("_cctally_cache")
            for provider in ("claude", "codex"):
                if _CONVERSATION_DISCOVERY_ENGAGED.get(provider):
                    # #789 spec 5.5: completion before acknowledgement,
                    # per provider (an uncertifiable covered result arms
                    # its own escalation, F11).
                    cache_mod.discovery_complete(
                        frontier, provider, "transcripts", conn,
                        plans[provider], results.get(provider),
                        walk_report=walk_reports.get(provider))
            certifiable = all(
                frontier_mod.conversation_sync_certifiable(
                    plans[provider].mode, results.get(provider),
                    expected_paths=len(plans[provider].paths))
                for provider in ("claude", "codex")
            )
            if certifiable:
                for provider in ("claude", "codex"):
                    roots, guards, trusted = context[provider]
                    plan = plans[provider]
                    if (_CONVERSATION_DISCOVERY_ENGAGED.get(provider)
                            and _covered(plan) and plan.mode != "full"):
                        continue        # a covered plan's certificate is its ack
                    # #862 Task B: the seed walks the source directories
                    # (40-75 ms at full size, right after the Codex sync's
                    # locked tail); no lock and no transaction is held here.
                    if _lib_cpu_pacer.outside_transaction(conn):
                        _lib_cpu_pacer.pace()
                    if plan.mode == "full":
                        frontier.seed_provider(
                            provider, conn, roots=roots,
                            guard_paths=guards, trusted=trusted, cutoff=cutoff)
                    else:
                        frontier.commit_provider(
                            plan, conn, roots=roots, guard_paths=guards,
                            trusted=trusted, cutoff=cutoff)
        fts_eligible = _conversation_fts_eligible(conn)
        try:
            drain = _conversation_drain_info(
                conn, status, modes, plans, results, certifiable)
        except Exception as exc:  # noqa: BLE001 — the hold's evidence is
            # diagnostic: it must never fail a pass that ingested. A missing
            # record is read as a pass that did not cover its census.
            eprint(f"[conversations] startup drain evidence unavailable: {exc}")
            drain = None
    except (OSError, sqlite3.DatabaseError) as exc:
        eprint(f"[conversations] background sync unavailable: {exc}")
        status = "store_unavailable"
        error_name = type(exc).__name__
    except Exception as exc:  # noqa: BLE001
        # Transcript parsing/normalization is deliberately outside the core
        # freshness loop. Keep this worker alive so a later clean tick can
        # self-heal instead of permanently stopping after one malformed
        # provider record.
        eprint(
            "[conversations] background sync failed: "
            f"{type(exc).__name__}: {exc}"
        )
        status = "error"
        error_name = type(exc).__name__
    finally:
        changes = _connection_changes(conn)
        # #1157 spec §3.4: a bulk child's committed changes count with the
        # connection's own; an unknown child outcome counts as changed.
        child_changes = _conversation_child_changes()
        changed_rows = (changes is None or changes > 0
                        or child_changes is None or child_changes > 0)
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _lib_cpu_pacer.pace()
    _dashboard_maybe_prune_retention()
    for provider in ("claude", "codex"):
        if provider in results:
            files[provider] = int(
                getattr(results.get(provider), "files_total", 0) or 0)
    if status != "ok":
        # An error or an unavailable store ended the pass: its status is its
        # residual, so a failure that repeats identically settles (#939 D5).
        # An error pass is never drained.
        drain = _conversation_failed_drain(status, error_name or "Exception",
                                           changed_rows=changed_rows)
    elif drain is None:
        # An ok pass whose evidence could not be built: not census-complete.
        drain = {"census_complete": False, "certifiable": False,
                 "providers": {}, "deferrals": None, "facts": {}}
    return _ConversationPassStatus(status, modes=modes, files=files,
                                   drain=drain, changed_rows=changed_rows,
                                   fts_eligible=fts_eligible)


def _conversation_sync_loop(
    *,
    stop,
    interval: float,
    run_iteration,
    monotonic=time.monotonic,
    thread_time_ns=None,
    wait=None,
    record=None,
    fts_step=None,
    wake=None,
    initial_population=None,
) -> None:
    """Transcript ingest loop, bounded like the main one (#583 S4 / F5).

    Extracted from a closure inside `cmd_dashboard` so the duty property can be
    driven by a virtual clock rather than merely asserted. `run_iteration`
    performs one WHOLE pass, so its measured duration is what drives the
    deadline.

    The previous fixed `wait(interval)` prevented literal 100% duty for finite
    work but provided no scale-independent ceiling below it: a 30 s pass ran
    30-on/5-off, about 86% duty, and nothing bounded that as the store grew.

    #939 D5: every completed pass is fed to writeIo's startup admission hold,
    whose verdict ("drained" or "settled") releases it; the loop's end
    releases it in a ``finally`` ("loopExit"), so a dead loop never holds
    admission. An exception from the evaluator is logged once and read as no
    verdict (the hold stays), never as the end of ingest.

    #1094 D6: ``fts_step`` (a `_ConversationFtsStep`; production passes one)
    runs the conversation FTS verification after the pass, outside its
    measured `work`, and the next deadline is anchored at the step's end;
    while the step is pending the pass's drain evidence says so and the
    evaluator withholds its verdict.
    """
    try:
        _conversation_sync_loop_body(
            stop=stop, interval=interval, run_iteration=run_iteration,
            monotonic=monotonic, thread_time_ns=thread_time_ns, wait=wait,
            record=record, fts_step=fts_step, wake=wake,
            initial_population=initial_population)
    finally:
        _lib_write_io.release_admission("loopExit")


def _conversation_sync_loop_body(
    *, stop, interval, run_iteration, monotonic, thread_time_ns, wait, record,
    fts_step=None, wake=None, initial_population=None,
) -> None:
    if thread_time_ns is None:
        thread_time_ns = time.thread_time_ns
    polled = wait is not None       # a virtual clock advances by its waits
    if wait is None:
        wait = stop.wait
    seq = 0
    evaluator_failed = False
    exempted = False
    while not stop.is_set() and _data_dir_usable():
        if wake is not None:
            wake.clear()        # this pass consumes only its own wake (§5.9)
        t0 = monotonic()
        cpu0 = thread_time_ns()
        written = _lib_write_io.begin_interval("conversation")
        # #862 Task B: one paced owner unit; its CPU sleep is not work (as in
        # `_dashboard_sync_loop`).
        paced = _lib_cpu_pacer.owner_unit("conversation")
        unit = paced.__enter__()
        try:
            with _cctally_core.operation_boundary("conversation-sync"):
                status = run_iteration() or "ok"
        except (Exception, _cctally_core.QueryAuthorityViolation):  # noqa: BLE001 — the worker must outlive one bad pass
            _log_sync_iteration_failure()
            status = "error"
        finally:
            paced.__exit__(None, None, None)
        observation = _lib_write_io.end_interval(written)
        elapsed = max(0.0, monotonic() - t0)
        # #1157 §3.4: a bulk child's admission wait and its own pauses are
        # paused time too (`external_paused`), so the duty floor measures
        # this loop's work, not its waiting for the shared slot.
        work = max(0.0, elapsed - unit.paused
                   - getattr(unit, "external_paused", 0.0))
        cpu_ns = max(0, thread_time_ns() - cpu0)
        seq += 1
        drain = getattr(status, "drain", None)
        if fts_step is not None and drain is not None:
            # #1094 D6: the startup hold waits for the FTS step to settle.
            drain = dict(drain, fts_pending=fts_step.pending(
                getattr(status, "fts_eligible", None), monotonic()))
        try:
            verdict = _lib_write_io.observe_conversation_pass(
                drain, started_ns=int(t0 * 1e9), seq=seq)
            if verdict is not None:
                _lib_write_io.release_admission(verdict)
        except Exception as exc:  # noqa: BLE001 — an evaluator bug must not
            # stop ingest: the verdict is read as None (the hold stays, fail
            # closed like every other missing-evidence path) and the loop
            # keeps running. Logged once per loop.
            if not evaluator_failed:
                evaluator_failed = True
                eprint("[conversations] writeIo startup evaluator failed: "
                       f"{type(exc).__name__}: {exc}")
        if record is not None:
            record(
                seq=seq,
                started_ns=int(t0 * 1e9),
                ended_ns=int((t0 + elapsed) * 1e9),
                duration_ns=int(elapsed * 1e9),
                cpu_ns=cpu_ns,
                # No period is passed: `period_ns` is the FORWARD interval, so
                # the recorder stamps it onto the PREVIOUS record when this
                # pass's start closes it. Pairing a pass's CPU with the
                # interval that preceded it would shift the denominator by one
                # pass and publish a share with no upper bound.
                status=status,
                claude_mode=getattr(status, "modes", {}).get(
                    "claude", "not_observed"),
                codex_mode=getattr(status, "modes", {}).get(
                    "codex", "not_observed"),
                claude_files=getattr(status, "files", {}).get("claude", 0),
                codex_files=getattr(status, "files", {}).get("codex", 0),
                # #901 §5.5: the pass's process write delta. It includes the
                # main loop's concurrent work, which `write_overlap` flags; it
                # is never summed with a tick's.
                process_write_bytes=observation.process_write_bytes,
                write_status=observation.status,
                write_overlap=observation.overlap,
            )
        deadline = _conversation_next_deadline(t0, interval, work)
        floor = t0 + 2.0 * work
        if not exempted and initial_population is not None:
            try:
                completed = bool(initial_population(status))
            except Exception:  # noqa: BLE001 — unknown: charged as today
                completed = False
            if completed:
                # #789 spec 5.9 (A15): the conversation loop's own one-time
                # startup floor, with its own completion signal.
                exempted = True
                deadline = t0 + elapsed + interval
                floor = t0 + elapsed
        if fts_step is not None and not stop.is_set():
            # #1094 D6: the step runs after the pass's interval, in its own
            # maintenance interval, and is not `work`: the next pass starts
            # one bound after the step's END, not one step-duration later.
            step_end = fts_step.maybe_run(status, monotonic)
            if step_end is not None:
                deadline += max(0.0, step_end - (t0 + elapsed))
                floor += max(0.0, step_end - (t0 + elapsed))
        if wake is None:
            remaining = deadline - monotonic()
            if remaining > 0:
                wait(remaining)
            continue
        # #789 spec 5.9: a record wake starts the next pass early, never
        # before the duty floor; otherwise the cadence is unchanged.
        while not stop.is_set():
            now = monotonic()
            woken = wake.is_set()
            if now >= deadline or (woken and now >= floor):
                break
            target = min(deadline, floor) if woken else deadline
            if polled:
                wait(min(0.1, target - now))
            else:
                _wait_for_wake(stop, wake, woken, target - now)


def _make_conversation_sync_thread(*, stop, sync_interval, no_sync):
    """Build the bounded conversation-sync thread, or None under --no-sync.

    #320: transcript/search ingestion runs on its own thread and SQLite file, so
    a multi-GB first rebuild or a contended conversations.db cannot delay
    `_run_sync_now`, its `last_sync_at` stamp, or core SSE publication. #583 S4
    gives that thread the main loop's 50%-duty bound and publishes each pass
    into the second `_lib_tick_stats` ring.
    """
    if no_sync:
        return None
    return threading.Thread(
        target=_owner_thread_target(lambda: _conversation_sync_loop(
            stop=stop,
            interval=max(5.0, float(sync_interval)),
            run_iteration=_conversation_sync_pass,
            record=_lib_tick_stats.record_conversation_pass,
            fts_step=_ConversationFtsStep(),
            wake=_CONVERSATION_WAKE_EVENT,
            initial_population=_conversation_initial_population,
        )),
        daemon=True,
        name="dashboard-conversations-sync",
    )


def _pacer_safe_region() -> bool:
    """The CPU pacer's automatic checkpoints (phase entries, the query
    connections' progress handler) pace a thread only at ``query`` authority:
    the snapshot build narrows to it, and a query scope can take no write, so
    no writer transaction or writer flock is open across the pause (#862
    Task B). Owner work at ``process`` authority paces at its explicit
    boundaries only."""
    authority = _cctally_core.current_authority()
    return authority is not None and authority.kind == "query"


def _owner_thread_target(body):
    """Wrap a dashboard owner thread's body (#787 / #861 spec 5.1): a new
    thread has no authority, so it establishes `process` at its entry, with
    today's unbounded owner waits (AD7: owner threads keep ``None``)."""
    def target():
        with _cctally_core.establish_authority("process"):
            return body()
    return target


def _make_run_sync_now(*args, **kwargs):
    return sys.modules["cctally"]._make_run_sync_now(*args, **kwargs)


def _make_run_sync_now_locked(*args, **kwargs):
    return sys.modules["cctally"]._make_run_sync_now_locked(*args, **kwargs)


def _register_faulthandler_sigusr1():
    """Register a SIGUSR1 handler that dumps all-thread tracebacks (#268 M6.1).

    So any future dashboard spin (a sync thread stuck in a rebuild) is
    self-diagnosing — ``kill -USR1 <pid>`` prints every thread's stack to stderr
    — without needing a root py-spy. Guarded for platforms lacking SIGUSR1
    (Windows), where it is a silent no-op. Idempotent; returns True when the
    handler was registered, False when SIGUSR1 is unavailable."""
    import faulthandler
    import signal
    if not hasattr(signal, "SIGUSR1"):
        return False
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    return True


def _dashboard_self_heal_orphans(*, skip_sync):
    """Prune removed-worktree orphans from the cache using a throwaway
    connection. No-op under frozen (--no-sync) mode. Non-blocking on the
    cache lock (retries on the next cadence if contended). Never raises.

    #268 M5.2 (spec §7 / Codex F4): a prune that actually deleted rows rewrites
    history in place — which `MAX(id)` alone can't detect (deleting a NON-max
    row leaves the max unchanged). So on any real deletion, bump the
    cache-generation counter (a composite-signature leg, so the next rebuild
    can't idle-short-circuit) AND clear the Group A / session caches, forcing a
    correct cold recompute on the next tick. The prune runs AFTER the tick's
    publish on the same sync thread, so the very next tick recomputes."""
    if skip_sync:
        return None
    try:
        conn = open_cache_db_owner()
        try:
            # #789 spec 5.7: under coverage, the accounting consumer's
            # candidates through the named-path gates (none: no work at all);
            # without coverage or past the cap, today's census.
            scope = _cctally()._load_sibling(
                "_cctally_cache").orphan_heal_scope(conn)
            if scope is not None and not scope:
                return None
            result = _prune_orphaned_cache_entries(
                conn, lock_timeout=None, candidates=scope)
        finally:
            conn.close()
    except Exception:
        return None
    if result is not None and (result.pruned_entries or result.pruned_files):
        try:
            bump_generation()
            reset_group_a_state()
            reset_session_cache_state()
            # #269 M3.2 (spec §6): the shared per-weekref immutable-cost cache
            # (B1 trend/weekly-history + B3 forecast) rides the SAME prune-site
            # clear — a non-max deletion the reconcile's max-id regression check
            # can't catch.
            reset_weekref_cost_state()
            # #272: the per-day cache-report cache rides the same prune-site
            # clear — a non-max deletion inside a closed day the reconcile's
            # max-id / mutation-seq regression check can't catch.
            reset_cache_report_state()
            # #269 M4.5 (spec §14 Win 2): the projects-envelope per-(project,
            # week) cache rides the same prune-site clear for the same reason.
            reset_projects_env_state()
            # #269 (final reviewer): the per-(project, week) cache clear above is
            # NOT sufficient on its own. `_build_projects_envelope` consults the
            # whole-envelope memo `_PROJECTS_ENV_MEMO` FIRST — and its memo_key is
            # `(max_id, max_wus_id, entry_mutation_seq, cw_key, weeks_back)`, which
            # carries NO generation counter. A prune that deletes only NON-max
            # `session_entries` rows leaves `max_id` unchanged, so the memo_key
            # still matches and the memo would stale-serve the pre-prune envelope
            # (still showing the deleted project + its cost) before the fresh
            # per-week cache path is ever reached. Clear the memo too so a real
            # prune actually changes the envelope output.
            _projects_reset_memo()
        except Exception:
            # Invalidation must never turn a successful prune into a failure;
            # a stale-cache tick is self-corrected once the signature next moves.
            pass
    if result is not None and result.prune_refused:
        # #729: the deletions committed and the rollup re-derive that should
        # have followed them did not. The cache invalidation above still runs,
        # because those caches are keyed on the deletions and the deletions
        # happened; this adds the two things a refusal needs on top.
        #
        # The certificate goes because the prune mutates the transcript store
        # OUTSIDE a sync pass, so no stats object reaches
        # `provider_sync_certifiable` and nothing else would notice. Claude
        # only: the orphan prune surface is Claude-only, and Codex certifies on
        # its own evidence.
        # #769 S3: name the cause the prune actually recorded. Since #728 a
        # refusal has three possible causes and only one of them is a pricing
        # version difference.
        eprint(
            f"[dashboard] orphan prune: the conversation rollup re-derive was "
            f"refused for {result.prune_refused_files} file(s) — "
            f"{pricing_refusal_cause_phrase(result.prune_refused_state)}"
            f". The rollup backfill is armed for the next authorized process."
        )
        try:
            frontier = getattr(_conversation_sync_pass, "_frontier", None)
            if frontier is not None:
                # #769 S3 A9 — the bound this drop carries, stated. The pop
                # happens on the sync-loop thread while the conversation sync
                # thread reads the same dict. Both operations are single
                # bytecodes under the GIL, so neither can observe a torn
                # mapping; what the drop cannot do is reach a plan the other
                # thread already captured. A pass that read its certificate
                # microseconds before this line proceeds against a certificate
                # this drop has invalidated, for that one pass. The next pass
                # re-reads and finds nothing, so the window is one pass wide
                # and self-closing — which is why this is a comment rather than
                # a lock. Widening it into a lock would mean holding one across
                # a whole conversation sync pass.
                frontier.drop_provider("claude")
        except Exception:
            # Same posture as the invalidation above: never turn a prune that
            # did commit its deletions into a raised exception on this
            # best-effort background path.
            pass
    return result


def _build_forecast_json_payload(*args, **kwargs):
    return sys.modules["cctally"]._build_forecast_json_payload(*args, **kwargs)


def _build_alert_payload_weekly(*args, **kwargs):
    return sys.modules["cctally"]._build_alert_payload_weekly(*args, **kwargs)


def synthetic_preview_week_start(*args, **kwargs):
    return sys.modules["cctally"].synthetic_preview_week_start(*args, **kwargs)


def _build_alert_payload_five_hour(*args, **kwargs):
    return sys.modules["cctally"]._build_alert_payload_five_hour(*args, **kwargs)


def _build_alert_payload_budget(*args, **kwargs):
    return sys.modules["cctally"]._build_alert_payload_budget(*args, **kwargs)


def _build_alert_payload_projected(*args, **kwargs):
    return sys.modules["cctally"]._build_alert_payload_projected(*args, **kwargs)


def _build_alert_payload_project_budget(*args, **kwargs):
    return sys.modules["cctally"]._build_alert_payload_project_budget(
        *args, **kwargs
    )


def _build_alert_payload_codex_budget(*args, **kwargs):
    return sys.modules["cctally"]._build_alert_payload_codex_budget(
        *args, **kwargs
    )


def _build_alert_payload_antigravity_budget(*args, **kwargs):
    import _cctally_alerts
    return _cctally_alerts._build_alert_payload_antigravity_budget(
        *args, **kwargs)


def _dispatch_alert_notification(*args, **kwargs):
    return sys.modules["cctally"]._dispatch_alert_notification(*args, **kwargs)


def doctor_gather_state(*args, **kwargs):
    return sys.modules["cctally"].doctor_gather_state(*args, **kwargs)


def _apply_display_tz_override(*args, **kwargs):
    return sys.modules["cctally"]._apply_display_tz_override(*args, **kwargs)


def _refresh_usage_inproc(*args, **kwargs):
    return sys.modules["cctally"]._refresh_usage_inproc(*args, **kwargs)


def _get_oauth_usage_config(*args, **kwargs):
    return sys.modules["cctally"]._get_oauth_usage_config(*args, **kwargs)


def _freshness_label(*args, **kwargs):
    return sys.modules["cctally"]._freshness_label(*args, **kwargs)


def _resolve_display_tz_obj(*args, **kwargs):
    return sys.modules["cctally"]._resolve_display_tz_obj(*args, **kwargs)


def get_display_tz_pref(*args, **kwargs):
    return sys.modules["cctally"].get_display_tz_pref(*args, **kwargs)


def _load_update_state(*args, **kwargs):
    return sys.modules["cctally"]._load_update_state(*args, **kwargs)


def _load_update_suppress(*args, **kwargs):
    return sys.modules["cctally"]._load_update_suppress(*args, **kwargs)


def _do_update_skip(*args, **kwargs):
    return sys.modules["cctally"]._do_update_skip(*args, **kwargs)


def _do_update_remind_later(*args, **kwargs):
    return sys.modules["cctally"]._do_update_remind_later(*args, **kwargs)


def _validate_update_check_ttl_hours_value(*args, **kwargs):
    return sys.modules["cctally"]._validate_update_check_ttl_hours_value(*args, **kwargs)


def _config_known_value(*args, **kwargs):
    return sys.modules["cctally"]._config_known_value(*args, **kwargs)


# === POST /api/settings path classification (#513 S1, spec §1.3) =========
# One rule for the whole endpoint: every submitted terminal path is looked up
# in SETTINGS_LEAF_DISPOSITIONS. A writable leaf is validated and merged, a
# known-ignored leaf is accepted and disclosed on the echo, and anything else
# is a 400 naming that dotted path. This replaces the per-block unknown-key
# loops that used to carry the same knowledge in five separate tuples.

#: The six blocks in the order the "at least one of" message names them. The
#: SET is asserted against the contract by
#: tests/test_config_settings_dispositions.py; the ORDER is presentation.
_SETTINGS_BLOCK_ORDER = (
    "display", "alerts", "update", "cache_report", "budget", "dashboard",
)

#: Leaves that are refused for a specific, explainable reason rather than
#: because nobody has heard of them. The classification adds a field pointer
#: to these messages and changes nothing else -- a generic "unknown settings
#: key" would be a worse answer than the sentence already written here.
_SETTINGS_PURPOSE_WRITTEN_REJECTIONS = {
    "alerts.command_template": (
        "alerts.command_template is CLI/config-only "
        "(not settable via the dashboard)"
    ),
    "dashboard.bind": (
        "dashboard.bind is not settable via the dashboard "
        "(bind-time / privacy-gate setting)"
    ),
    "dashboard.expose_transcripts": (
        "dashboard.expose_transcripts is not settable via the dashboard "
        "(bind-time / privacy-gate setting)"
    ),
}

#: Unknown-key wording that shipped before the classification existed, keyed
#: by the parent object path. Kept because harness cases pin these exact
#: strings; paths without an entry get the generic dotted form.
_SETTINGS_LEGACY_UNKNOWN_MESSAGES = {
    "update": "unknown update settings key: {leaf}",
    "update.check": "unknown update.check key: {leaf}",
    "dashboard": "unknown dashboard settings key: {leaf}",
}


def _settings_unknown_message(path: str) -> str:
    """The 400 message for a submitted path this endpoint does not accept."""
    purpose_written = _SETTINGS_PURPOSE_WRITTEN_REJECTIONS.get(path)
    if purpose_written is not None:
        return purpose_written
    parent, _, leaf = path.rpartition(".")
    legacy = _SETTINGS_LEGACY_UNKNOWN_MESSAGES.get(parent)
    if legacy is not None:
        return legacy.format(leaf=leaf)
    return f"unknown settings key: {path}"


def _classify_settings_payload(payload: dict) -> tuple:
    """Classify every terminal path in a settings body.

    Returns ``(rejection, ignored_fields)``. ``rejection`` is ``None`` or the
    ``(message, field)`` pair for the FIRST unacceptable path, walked in the
    request's own key order so the pointer is stable for a given body.
    ``ignored_fields`` is the sorted list of known-ignored paths present.

    A non-dict value sitting at an interior path is deliberately NOT a
    finding here: that is a structural failure, and the block's own
    "must be an object" check owns it and words it better.
    """
    ignored: list[str] = []
    rejection: "tuple[str, str] | None" = None

    def walk(path: str, value: object) -> None:
        nonlocal rejection
        if rejection is not None:
            return
        disposition = SETTINGS_LEAF_DISPOSITIONS.get(path)
        if disposition is not None:
            if disposition == _SETTINGS_KNOWN_IGNORED:
                ignored.append(path)
            return
        if path in SETTINGS_OBJECT_PATHS:
            if isinstance(value, dict):
                for leaf, sub_value in value.items():
                    walk(f"{path}.{leaf}", sub_value)
            return
        rejection = (_settings_unknown_message(path), path)

    for block, block_value in payload.items():
        walk(block, block_value)
    return rejection, sorted(ignored)


def _merge_antigravity_alerts(merged: dict, submitted) -> tuple:
    """Apply a submitted ``budget.antigravity`` to ``merged`` (#1146 §6.10):
    ``(refusal, arming)``, where ``refusal`` is a 400 body or None and
    ``arming`` says the alert switch goes from off to on. Only the switch can
    be set here; a budget is never invented."""
    import _cctally_config
    block = "budget.antigravity"

    def refuse(message: str, field: str = block) -> tuple:
        return {"error": message, "field": field}, False

    if not isinstance(submitted, dict):
        return refuse(f"{block} must be an object")
    if "alerts_enabled" not in submitted:
        return None, False
    wanted = submitted["alerts_enabled"]
    if not isinstance(wanted, bool):
        return refuse(f"{block}.alerts_enabled must be a boolean",
                      f"{block}.alerts_enabled")
    try:
        before = _cctally_core._get_antigravity_budget_config(merged)
        if before is None:
            return refuse(
                "no Antigravity budget configured — set one via the CLI first "
                "(cctally budget set <amount> --vendor antigravity)")
        _cctally_config.apply_antigravity_budget(
            merged, f"{block}.alerts_enabled", "true" if wanted else "false")
    except _BudgetConfigError as exc:
        return refuse(str(exc), exc.field or block)
    return None, wanted and not before["alerts_enabled"]


def _settings_missing_required_leaf(payload: dict) -> "str | None":
    """Return the first required leaf a named block failed to supply.

    The emptiness rule operates on BLOCKS, not leaves: a named block carrying
    no leaves is an ordinary partial-PUT no-op, which is what
    ``{"cache_report": {}}`` relies on when a combined save's UI never opened
    that tab. ``display`` is the one block that declares a required leaf.
    """
    for block, required in SETTINGS_REQUIRED_LEAVES.items():
        if block not in payload:
            continue
        block_value = payload[block]
        present = (
            {f"{block}.{leaf}" for leaf in block_value}
            if isinstance(block_value, dict)
            else set()
        )
        missing = sorted(required - present)
        if missing:
            return missing[0]
    return None


def config_writer_lock(*args, **kwargs):
    return sys.modules["cctally"].config_writer_lock(*args, **kwargs)


# Dataclass shims — Python doesn't care whether the callable is a class
# or a function as long as ``isinstance`` is not used downstream; these
# wrappers delegate construction to the real classes in cctally so the
# moved bodies' bare-name constructor calls keep working unchanged. The
# shared dataclasses STAY in cctally (Phase F #23 / TUI vertical).
def DataSnapshot(*args, **kwargs):
    return sys.modules["cctally"].DataSnapshot(*args, **kwargs)


def DailyPanelRow(*args, **kwargs):
    return sys.modules["cctally"].DailyPanelRow(*args, **kwargs)


def WeeklyPeriodRow(*args, **kwargs):
    return sys.modules["cctally"].WeeklyPeriodRow(*args, **kwargs)


def MonthlyPeriodRow(*args, **kwargs):
    return sys.modules["cctally"].MonthlyPeriodRow(*args, **kwargs)


def BlocksPanelRow(*args, **kwargs):
    return sys.modules["cctally"].BlocksPanelRow(*args, **kwargs)


# Update-vertical types consumed at call time by the dashboard handlers
# + cmd_dashboard. UpdateError / UpdateWorker / _DashboardUpdateCheckThread
# live in _cctally_update (Phase F #21); the names below resolve through
# cctally's re-exported namespace so monkeypatches on cctally propagate.
#
# UpdateError is NOT a callable shim — exception classes used in `except`
# clauses must be the class object itself, not a function that returns
# one (Python rejects non-class objects in `except` with TypeError).
# All `except UpdateError:` sites in this file use the explicit
# `except sys.modules["cctally"].UpdateError:` form (3 sites; same
# pattern as `_AlertsConfigError` per Phase D #18 precedent).
def UpdateWorker(*args, **kwargs):
    return sys.modules["cctally"].UpdateWorker(*args, **kwargs)


def _DashboardUpdateCheckThread(*args, **kwargs):
    return sys.modules["cctally"]._DashboardUpdateCheckThread(*args, **kwargs)


def capture_install_boot_state(*args, **kwargs):
    return sys.modules["cctally"].capture_install_boot_state(*args, **kwargs)


def InstallWatch(*args, **kwargs):
    return sys.modules["cctally"].InstallWatch(*args, **kwargs)


# Module-level __getattr__ — lazy-resolves a handful of cctally globals at
# attribute-access time (used for the ``except cctally.SomeError`` sites
# that need real class identity, and for non-callable constants that the
# bare-name shim pattern can't wrap). PEP 562 fires on
# ``module.X``-shaped access from outside this module; bare-name lookups
# in function bodies bypass it. The rare bare-name read sites for
# _OAUTH_USAGE_DEFAULTS / _SHARE_HISTORY_RING_CAP / SKIP_USE_STATE_LATEST
# / config_writer_lock are rewritten to ``sys.modules["cctally"].X`` at
# their call sites; this __getattr__ handles the test-harness
# ``ns["_AlertsConfigError"]`` etc. access pattern.
_LAZY_ATTRS = (
    "_AlertsConfigError",
    "_OAUTH_USAGE_DEFAULTS",
    "_SHARE_HISTORY_RING_CAP",
    "SKIP_USE_STATE_LATEST",
    "config_writer_lock",
)


def __getattr__(name):  # pylint: disable=invalid-name
    if name in _LAZY_ATTRS:
        return getattr(sys.modules["cctally"], name)
    raise AttributeError(name)


# Module-level bindings pulled from cctally at sibling-load time. These
# are pure constants / read-only objects whose identity is stable across
# the process lifetime; binding them once at load time keeps bare-name
# reads in moved bodies working without per-call attribute lookups.
# Path constants and tunables that tests monkeypatch (STATIC_DIR) are
# eager-re-exported FROM the sibling at bin/cctally so monkeypatches
# propagate; this block carries things that are NEVER patched at runtime.
BLOCK_DURATION = sys.modules["cctally"].BLOCK_DURATION


# === STATIC_DIR — dashboard static-asset root ==============================
STATIC_DIR = pathlib.Path(__file__).resolve().parent.parent / "dashboard" / "static"


# === Dashboard bind validators (config + cmd_dashboard) ====================

_DASHBOARD_BIND_SEMANTIC_ALIASES = {
    "lan": "0.0.0.0",
    "loopback": "127.0.0.1",
}




def _validate_dashboard_bind_value(raw) -> str:
    """Validate and canonicalize a dashboard.bind config value.

    Accepts: 'lan' | 'loopback' | any non-empty whitespace-free host string
    (IPv4, IPv6, hostname). Returns the canonicalized stored form.
    Raises ValueError on unknown shape.
    """
    if not isinstance(raw, str):
        raise ValueError(
            f"dashboard.bind must be a string, got {type(raw).__name__}")
    s = raw.strip()
    if not s:
        raise ValueError("dashboard.bind must be a non-empty string")
    if s != raw or any(ch.isspace() for ch in s):
        # Reject any embedded whitespace (spaces, tabs, newlines) — IP/host
        # literals don't contain whitespace; users hand-typing 'not a host'
        # should fail loud.
        raise ValueError(f"dashboard.bind has invalid host shape: {raw!r}")
    if s.startswith("[") or s.endswith("]"):
        # Bracketed IPv6 form is for URL display only; socket.bind() needs the
        # bare address. Storing '[::1]' would surface as a confusing
        # gaierror at server-start.
        raise ValueError(
            f"dashboard.bind: do not use bracketed IPv6 form for bind "
            f"(use '::1' not '[::1]'): {raw!r}")
    return s


def _resolve_dashboard_bind_for_runtime(stored: str) -> str:
    """Map stored dashboard.bind value to a literal host for socket bind.

    'lan' -> '0.0.0.0', 'loopback' -> '127.0.0.1', everything else passes through.
    """
    return _DASHBOARD_BIND_SEMANTIC_ALIASES.get(stored, stored)


# === Dashboard server core: _SnapshotRef + SSEHub + envelope builders =====
# Pre-extract location: bin/cctally L16265.

class _SnapshotRef:
    """Thread-safe holder for the current DataSnapshot and the sync queue.

    #583 S2. This object is the SINGLE authority for queue and activity
    state. Builders must never construct activity counters themselves: A2
    and the final publish both replace the snapshot wholesale, so a request
    accepted mid-build would otherwise have its counter overwritten by the
    older snapshot the builder had already assembled. Every mutator below
    re-stamps the held snapshot, and ``set()`` merges the authoritative
    activity in and RETURNS the merged object so a publish site can send
    exactly what the reference now holds.

    The legacy ``_sync_requested`` flag and ``take_sync_request()`` are the
    TUI's mechanism (bin/_cctally_tui.py:5581 and :5832) and keep their
    exact test-and-clear semantics. The dashboard uses the counters.
    """

    def __init__(self, initial: DataSnapshot) -> None:
        import threading
        import uuid
        self._lock = threading.Lock()
        self._sync_requested = False
        # Fixed 16 chars: the envelope's byte count must stay deterministic
        # for bench/baselines/envelope-oracle.json to remain comparable.
        self.server_epoch = uuid.uuid4().hex[:16]
        self._requested_id = 0
        self._requested_refresh = False
        self._started_id = 0
        self._settled_id = 0
        self._settled_status = None
        self._settled_warnings = ()
        # OWNER-SCOPED, not a single process-wide boolean. Two independent
        # rebuilders write this state — the periodic sync loop and any HTTP
        # handler thread that wins the non-blocking `sync_lock` acquire — and a
        # boolean gives neither of them a way to know who set it. A clear must
        # therefore remove only the clearing thread's own claim; `rebuilding`
        # is then true exactly while at least one rebuilder holds one.
        #
        # Owner scoping makes a leaked claim permanent: another thread cannot
        # discard this thread's id. All three rebuilding routes therefore use
        # `_rebuilding_claim`, whose boundary begins before any preparation
        # that can claim and ends after the terminal publish.
        self._rebuilding_owners: set[int] = set()
        self._snap = self._stamped_locked(initial)

    def _activity_locked(self) -> dict:
        return {
            "server_epoch": self.server_epoch,
            "rebuilding": bool(self._rebuilding_owners),
            "requested_id": self._requested_id,
            "started_id": self._started_id,
            "settled_id": self._settled_id,
            "settled_status": self._settled_status,
            "settled_warnings": self._settled_warnings,
        }

    def _stamped_locked(self, snap: DataSnapshot) -> DataSnapshot:
        import dataclasses
        return dataclasses.replace(snap, sync_activity=self._activity_locked())

    def _restamp_locked(self) -> None:
        self._snap = self._stamped_locked(self._snap)

    def activity(self) -> dict:
        with self._lock:
            return self._activity_locked()

    def get(self) -> DataSnapshot:
        with self._lock:
            return self._snap

    def set(self, snap: DataSnapshot) -> DataSnapshot:
        """Store ``snap`` with the authoritative activity merged in.

        Returns the merged object. Publish sites must send the RETURN value,
        not their local build result, or a request accepted mid-build has its
        counter erased by the older snapshot the builder assembled.
        """
        # #787 / #861 spec 5.2: a build that recorded a violation publishes
        # nothing.
        _cctally_core.check_publishable()
        # #1196 §6.2: every frame the reference holds carries a failed
        # walk's provider at its retained generation (a pure guard that
        # reads no store).
        import _cctally_read_model_serving
        snap = _cctally_read_model_serving.retain_failed(snap)
        with self._lock:
            self._snap = self._stamped_locked(snap)
            return self._snap

    def replace_fields(self, **changes) -> DataSnapshot:
        """Atomically apply narrow field changes to the latest snapshot.

        Out-of-band publishers compute small derived fields independently of
        the main snapshot builder. They must not read a whole snapshot, do
        that work, then call ``set()``: a sync can publish in between and the
        stale whole-object write would erase its newer data. This method keeps
        the read/replace/write sequence under the reference lock and re-stamps
        the authoritative activity state before returning the publishable
        object.
        """
        import dataclasses
        _cctally_core.check_publishable()   # #787 spec 5.2
        with self._lock:
            self._snap = self._stamped_locked(
                dataclasses.replace(self._snap, **changes)
            )
            return self._snap

    def set_final(self, snap: DataSnapshot) -> DataSnapshot:
        """Store ``snap`` as the iteration's TERMINAL state: the merge of
        ``set()`` plus dropping THIS thread's claim on ``_rebuilding_owners``,
        under one lock acquisition.

        Without this a rebuild costs three published frames — the flag going
        up, the build's own final publish, and the flag coming back down — and
        the third exists only because the loop clears the flag after the
        rebuild has already published. Each extra frame is one shared
        ``snapshot_to_envelope`` plus one byte-ready JSON frame per variant,
        and one whole-store replacement in each connected browser, which is
        the opposite of what a dashboard-performance session is for.

        Storing and clearing through two calls would not help: the frame
        published between them would carry ``rebuilding: true`` and the third
        frame would come back. The clear has to be part of the same store.

        The clear drops THIS thread's claim only. Clearing outright would end
        one rebuilder's build by declaring every rebuilder idle: a handler
        thread that finished first would publish ``rebuilding: false`` over a
        periodic rebuild that had already marked itself and was still blocked on
        ``sync_lock``, and nothing would correct that until the next tick.
        """
        _cctally_core.check_publishable()   # #787 spec 5.2
        import _cctally_read_model_serving
        snap = _cctally_read_model_serving.retain_failed(snap)  # #1196 §6.2
        with self._lock:
            self._rebuilding_owners.discard(threading.get_ident())
            self._snap = self._stamped_locked(snap)
            return self._snap

    def request_sync(self, refresh: bool = False) -> int:
        """Enqueue a coalescing sync request; returns its identifier.

        ``refresh`` defaults False so the TUI's argument-less call site is
        unchanged.
        """
        with self._lock:
            self._sync_requested = True
            self._requested_id += 1
            self._requested_refresh = self._requested_refresh or bool(refresh)
            self._restamp_locked()
            return self._requested_id

    def take_sync_request(self) -> bool:
        # Atomic test-and-clear — threading.Event's is_set()/clear() pair
        # could drop a request_sync() call racing between them.
        with self._lock:
            taken, self._sync_requested = self._sync_requested, False
            return taken

    def pending_request(self) -> bool:
        """Peek, never consume. A poll firing before the service floor must
        not clear the request (#583 S2 spec 5.2)."""
        with self._lock:
            return self._requested_id > self._started_id

    def capture_batch(self) -> tuple:
        """Atomically claim every outstanding request as one batch."""
        with self._lock:
            self._started_id = self._requested_id
            refresh = self._requested_refresh
            self._requested_refresh = False
            self._rebuilding_owners.add(threading.get_ident())
            self._restamp_locked()
            return (self._started_id, refresh)

    def mark_rebuilding(self, value: bool) -> bool:
        """Set the in-flight flag alone; return True iff it CHANGED.

        Deliberately narrow. ``rebuilding`` must be true for the duration of
        every sync iteration, but ``capture_batch``/``settle`` run only when a
        request is pending, so an automatic tick — the normal case on a
        dashboard nobody is clicking — left the flag permanently false.
        Widening those two to batchless ticks is the wrong fix: ``settle``
        would advance ``settled_id``/``settled_status``/``settled_warnings``
        for a batch that never existed, and spec §6.2 says those three
        describe the most recently SETTLED batch.

        The changed/unchanged return lets the loop's collaborator publish
        exactly once per transition: on a requested tick ``capture_batch`` has
        already set the flag and published, so this reports no change and adds
        no duplicate frame.

        A mark adds or drops the CALLING thread's claim, and the transition is
        the emptiness of the owner set changing. Publish-on-transition is
        preserved exactly, because a transition is now empty-to-nonempty or
        nonempty-to-empty. The set is not a counter, so a claim is idempotent
        per thread and one thread cannot hold two nested claims.
        """
        with self._lock:
            ident = threading.get_ident()
            before = bool(self._rebuilding_owners)
            if value:
                self._rebuilding_owners.add(ident)
            else:
                self._rebuilding_owners.discard(ident)
            after = bool(self._rebuilding_owners)
            if before == after:
                return False
            self._restamp_locked()
            return True

    def settle(self, batch_id: int, status: str, warnings=()) -> None:
        """Record a batch's terminal state.

        ``settled_status`` and ``settled_warnings`` describe the most recently
        settled batch and are retained across subsequent automatic frames:
        clearing them on the next ordinary tick would tell a client its request
        settled while destroying the warnings explaining how, and the queued
        contract removed the HTTP response that used to carry them.
        """
        with self._lock:
            self._settled_id = max(self._settled_id, int(batch_id))
            self._settled_status = status
            self._settled_warnings = tuple(warnings)
            # This thread's claim only — `capture_batch` added it, and another
            # rebuilder's concurrent claim is not this batch's to end.
            self._rebuilding_owners.discard(threading.get_ident())
            self._restamp_locked()


_SSE_DELIVERY_MAX_ENTRIES = 4
_SSE_DELIVERY_MAX_BYTES = 32 * 1024 * 1024

# #862 §5.11, §1 Amendment F1 (F1.1): the delivery admission. Each published
# snapshot carries its wire bound (`_snapshot_wire_bound`, computed once at
# publication). A delivery whose bound is unknown or above the admission is
# never constructed, encoded, compressed or cached whole: its source trees are
# walked in place and streamed in segments of at most 64 KiB, into a spool
# (memory up to the spool bound, then a temporary file in the data directory)
# for `/api/data`'s Content-Length framing, or into the connection's
# compressor for SSE. At or under it delivery is unchanged.
_DELIVERY_ADMISSION_BYTES = 32 * 1024 * 1024
_DELIVERY_SPOOL_MEMORY_BYTES = 8 * 1024 * 1024
_DELIVERY_COPY_BYTES = 64 * 1024

#: The request-local overlay `dashboard_wire_bound` cannot count from the
#: publication's own envelope: the `current_week.freshness.label` chosen by
#: the connection's oauth_usage thresholds (one of `fresh`, `aging`, `stale`,
#: five bytes each). The clocks are covered by its integer widening, the
#: transcript gate by sizing the open variant and `transcriptsEnabled` as
#: `false`, the longer of its two values.
_DELIVERY_OVERLAY_MARGIN_BYTES = 64


def _snapshot_wire_bound(snapshot, *, now_utc, monotonic_now) -> "int | None":
    """An upper bound of every delivery's body for ``snapshot``, or None when
    none can be stated from the snapshot (#862 §1 Amendment F1, F1.1).

    Computed ONCE, when the snapshot is published, and carried on its
    delivery, so `/api/data`, every SSE subscriber and every reconnect admit
    from it without sizing anything. The bound walks the publication's own
    envelope with the transcript gate open (every title at every site it can
    occupy, the frozen source trees walked in place, never copied, with their
    sizes kept across the snapshots that share them), counts each integer at
    its widest encoding so no request clock can exceed it, and adds the
    oauth_usage label margin.

    Unknown (None, which streams) when the projection is not a function of the
    snapshot: no `envelope_precompute` (configuration read per call) or no
    `doctor_payload` (the doctor gathered per call). A live tick carries both.
    """
    if (not _delivery_is_shareable(snapshot)
            or getattr(snapshot, "doctor_payload", None) is None):
        return None
    handler = DashboardHTTPHandler
    # The envelope module's own function: this is the publication's sizing
    # pass, not a delivery's projection. #862 §1 F3.2 (Q2b): it is the
    # publication's envelope, every delivery-specific value a typed slot
    # counted at its widest, kept for `_publication_template`.
    constants = (handler.display_tz_pref_override, handler.cctally_host)
    env = sys.modules["_cctally_dashboard_envelope"].snapshot_to_envelope(
        snapshot,
        now_utc=now_utc,
        monotonic_now=monotonic_now,
        oauth_usage_cfg=None,
        display_tz_pref_override=constants[0],
        runtime_bind=constants[1],
        transcripts_visible=True,
        lazy_sources=True,
        delivery_slots=True,
    )
    env["transcriptsEnabled"] = VisibleValue(True, False)
    limit = _DELIVERY_ADMISSION_BYTES
    bound = dashboard_wire_bound(env, limit) + _DELIVERY_OVERLAY_MARGIN_BYTES
    _PUBLICATION_ENVELOPE.last = (snapshot, env, constants)
    return bound


#: The publication envelope `_snapshot_wire_bound` built on this thread,
#: handed to `_publication_template` by the same publication.
_PUBLICATION_ENVELOPE = threading.local()


def _publication_template(snapshot, bound):
    """The publication's `DeliveryTemplate` (#862 §1 F3.2, Q2b): its
    envelope encoded once, on the publishing thread and outside every lock,
    into fixed fragments and delivery slots, or None when the publication
    has none (an unknown bound, a bound over the admission, which streams,
    or a shape the template does not split, which is delivered eagerly)."""
    last = getattr(_PUBLICATION_ENVELOPE, "last", None)
    _PUBLICATION_ENVELOPE.last = None
    if last is None or last[0] is not snapshot:
        return None
    if bound is None or bound > _DELIVERY_ADMISSION_BYTES:
        return None
    try:
        return encode_delivery_template(last[1], constants=last[2])
    except Exception:  # noqa: BLE001 — the delivery falls back, never fails
        return None


def _template_window(snapshot, pinned_now_utc):
    """``(from, until)``: the clocks at which bytes projected at
    ``pinned_now_utc`` still hold for every account's own week (#960), or
    None without one. A template's slots move clocks, not which values are
    withheld: from ``until`` on it would show an ended week or an expired
    five-hour reading, and before ``from`` (a clock stepped back) it could
    withhold a live one."""
    tui = sys.modules.get("_cctally_tui") or _cctally()._cctally_tui
    if not tui._available_account_weeks(snapshot):
        return None
    return pinned_now_utc, min(
        tui._account_week_boundaries(snapshot, pinned_now_utc), default=None)


def _usable_template(delivery, handler_cls, now_utc):
    """``delivery``'s template when it was encoded for this handler's
    process constants (the display-tz override and the bind) and still holds
    at the delivery's own clock ``now_utc``, else None."""
    template = getattr(delivery, "template", None)
    if template is None or template.constants != (
            handler_cls.display_tz_pref_override, handler_cls.cctally_host):
        return None
    window = getattr(delivery, "template_window", None)
    if window is not None:
        start, until = window
        if now_utc < start or (until is not None and now_utc >= until):
            return None
    return template


def _delivery_clock():
    """A delivery's pinned clocks: UTC wall time and the monotonic clock."""
    return dt.datetime.now(dt.timezone.utc), time.monotonic()


def _monotonic() -> float:
    """`/api/data`'s monotonic clock (a seam for the byte oracle)."""
    return time.monotonic()


def _gzip_chunks(chunks) -> "list[bytes]":
    """``chunks`` as one gzip member, compressed chunk by chunk (a handoff
    check between chunks) and never joined whole (#862 §1 F3.2)."""
    comp = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    out = []
    for index, chunk in enumerate(chunks):
        if index:
            delivery_checkpoint()
        data = comp.compress(chunk)
        if data:
            out.append(data)
    out.append(comp.flush())
    return out


def _segmented_body(value, *, prefix: bytes = b"",
                    suffix: bytes = b"") -> "list[bytes]":
    """``value``'s strict ``ensure_ascii=False`` body in bounded segments
    (an admitted delivery without a template)."""
    out = [prefix] if prefix else []
    out.extend(iter_dashboard_json_segments(value, ensure_ascii=False))
    if suffix:
        out.append(suffix)
    return out


class _SegmentedFrame(tuple):
    """An admitted SSE ``update`` frame as its bounded segments, from the
    publication's template; cached like a whole frame."""

    __slots__ = ()


def _delivery_streams(delivery) -> bool:
    """Whether ``delivery`` is above the admission or has no known bound."""
    bound = getattr(delivery, "wire_bound", None)
    return bound is None or bound > _DELIVERY_ADMISSION_BYTES


class _StreamedFrame:
    """An SSE ``update`` frame over the delivery admission: its envelope,
    encoded lazily per connection in bounded segments, never cached."""

    __slots__ = ("envelope",)

    def __init__(self, envelope) -> None:
        self.envelope = envelope

    def segments(self):
        yield b"event: update\ndata: "
        yield from iter_dashboard_json_segments(
            self.envelope, ensure_ascii=False)
        yield b"\n\n"


def _spool_dashboard_json(value, *, gzip_on: bool):
    """``value``'s strict ``ensure_ascii=False`` body, gzip-wrapped when
    negotiated, written segment by segment into a spool positioned at its
    start (#862 §5.11). Returns ``(spool, length)``; the caller closes it."""
    spool = tempfile.SpooledTemporaryFile(
        max_size=_DELIVERY_SPOOL_MEMORY_BYTES, dir=str(_cctally_core.APP_DIR))
    try:
        comp = (zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
                if gzip_on else None)
        for segment in iter_dashboard_json_segments(value, ensure_ascii=False):
            data = segment if comp is None else comp.compress(segment)
            # #862 §1 F3.2: file I/O is outside the delivery unit.
            with DELIVERY_GATE.outside():
                spool.write(data)
        if comp is not None:
            data = comp.flush()
            with DELIVERY_GATE.outside():
                spool.write(data)
        length = spool.tell()
        spool.seek(0)
    except BaseException:
        spool.close()
        raise
    return spool, length


class _SSEFrameCache:
    """One aggregate retained-frame owner for every delivery in an SSE hub.

    Publications and per-subscriber fresh-clock seeds are distinct delivery
    objects, but their encoded frames share this ONE admission budget.  Thus a
    reconnect storm can evict older variants, never multiply the 32 MiB cap by
    the number of subscribers.
    """

    def __init__(self) -> None:
        self._cache: "OrderedDict[object, bytes]" = OrderedDict()
        self._sizes: dict[object, int] = {}
        self._bytes = 0
        self._evictions = 0
        self._fallbacks = 0
        self._lock = threading.Lock()

    def stats(self) -> Mapping[str, int]:
        with self._lock:
            return {
                "estimatedBytes": int(self._bytes),
                "maxBytes": int(_SSE_DELIVERY_MAX_BYTES),
                "entryCount": len(self._cache),
                "maxEntries": int(_SSE_DELIVERY_MAX_ENTRIES),
                "evictionCount": int(self._evictions),
                "fallbackCount": int(self._fallbacks),
            }

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._sizes.clear()
            self._bytes = 0

    def encoded(self, cache_key, project_fn) -> bytes:
        hit = self._cache.get(cache_key)
        if hit is not None:
            return hit
        # #862 §1 F3.2: a blocking lock acquisition is outside the delivery
        # unit, so a thread parked while building a frame here never holds
        # the drain through a second thread waiting for it.
        with DELIVERY_GATE.outside():
            self._lock.acquire()
        try:
            hit = self._cache.get(cache_key)
            if hit is not None:
                return hit
            built = project_fn(cache_key[1])
            if isinstance(built, _StreamedFrame):
                self._fallbacks += 1
                return built
            entry_bytes = retained_size_bytes(
                (cache_key, built), stop_after=_SSE_DELIVERY_MAX_BYTES)
            if entry_bytes > _SSE_DELIVERY_MAX_BYTES:
                self._fallbacks += 1
                return built
            while self._cache and (
                len(self._cache) >= _SSE_DELIVERY_MAX_ENTRIES
                or self._bytes + entry_bytes > _SSE_DELIVERY_MAX_BYTES
            ):
                old_key, _old_value = self._cache.popitem(last=False)
                self._bytes -= self._sizes.pop(old_key)
                self._evictions += 1
            self._cache[cache_key] = built
            self._sizes[cache_key] = entry_bytes
            self._bytes += entry_bytes
            return built
        finally:
            self._lock.release()


class _SSEDelivery:
    """One publication, projected and encoded at most once per variant.

    #583 S3 §5. ``_serve_api_events`` used to call ``snapshot_to_envelope`` plus
    ``encode_dashboard_json`` inside its per-connection loop, so N connected
    clients projected and encoded the same data N times per tick — about
    3.4 MB each on a production-scale store.

    The clock is pinned HERE, once, so every client served from this delivery
    agrees on the age fields instead of differing by the fan-out latency.
    ``SSEHub.subscribe`` deliberately builds a FRESH delivery for its seed
    rather than handing out a stored one, because a client connecting between
    ticks would otherwise render an age frozen at the previous publication.

    The cache lock is PER DELIVERY. The hub's own lock must never be held
    across a multi-megabyte projection.

    Sharing is only sound when the projection is a function of the snapshot
    plus the variant key. ``_serve_api_events`` therefore refuses to share a
    snapshot that carries no ``envelope_precompute``: ``snapshot_to_envelope``
    then reads configuration inline and runs the real doctor gather per call,
    neither of which is keyed. It also captures ``_channel_env_fragment``'s
    preview-channel process state, which is process-global rather than
    connection-specific — stated so the "function of its key" claim is
    complete.
    """

    __slots__ = ("snapshot", "pinned_now_utc", "pinned_monotonic",
                 "wire_bound", "template", "template_window",
                 "_frame_cache", "_cache_token")

    def __init__(
        self, snapshot, pinned_now_utc, pinned_monotonic, *, frame_cache=None,
        wire_bound=None, template=None, template_window=None,
    ) -> None:
        self.snapshot = snapshot
        self.pinned_now_utc = pinned_now_utc
        self.pinned_monotonic = pinned_monotonic
        # #862 §1 F1.1: the snapshot's delivery bound, computed once at
        # publication (`SSEHub.publish`) and shared by every delivery of it.
        self.wire_bound = wire_bound
        # #862 §1 F3.2 (Q2b): the publication's fragments and slots, encoded
        # once at publication and filled by every delivery of it.
        self.template = template
        # #960: outside it a delivery projects its own envelope instead
        # (`_usable_template`).
        self.template_window = template_window
        self._frame_cache = frame_cache or _SSEFrameCache()
        self._cache_token = object()

    def cache_stats(self) -> Mapping[str, int]:
        return self._frame_cache.stats()

    def encoded(self, variant_key, project_fn) -> bytes:
        """Return complete SSE frame bytes for ``variant_key``, building once.

        Double-checked: the fast path is a lock-free dict read, and the slow
        path re-checks under the lock so two threads racing on the same missing
        variant produce one projection, JSON encoding and frame assembly. The
        cached value is byte-ready so fan-out never repeats UTF-8 encoding for
        each connection. A MISS for any valid variant computes that variant —
        normalizing an INVALID privacy input to False is the CALLER's job, done
        before the key is built. Those are different situations and conflating
        them either leaks or breaks the gate.
        """
        return self._frame_cache.encoded(
            (self._cache_token, variant_key), project_fn)


# #583 S3 §5. A distinct slot for "no oauth_usage configuration at all", so it
# cannot collide with an EMPTY configuration. Both used to canonicalize to `()`.
_OAUTH_CFG_ABSENT = ("\x00cctally:oauth-usage-absent",)


def _canonical_oauth_key(cfg):
    """A hashable canonical form of the oauth_usage config block.

    #583 S3 §5. The delivery cache is keyed by a tuple, and the resolved
    ``oauth_usage`` config is a dict, which is unhashable. Sorted items give a
    stable key for two connections that resolved the same configuration, which
    is the normal case — every connection reads the same file.

    An ABSENT configuration and an EMPTY one are different configurations and
    get different keys. Collapsing them is unreachable today, because
    ``_get_oauth_usage_config`` is defaults-filled and never returns an empty
    mapping — which is precisely why it would go unnoticed if a later change
    made it reachable, inside a key whose entire job is keeping two
    configurations apart. Callers pass a mapping or ``None``.
    """
    if cfg is None:
        return _OAUTH_CFG_ABSENT
    return tuple(sorted((str(k), repr(v)) for k, v in cfg.items()))


# #583 S3 §6. The SSE keep-alive interval, as a module constant so a test can
# drive the keep-alive path without waiting fifteen seconds. It matters that
# the path is testable: under compression a raw `wfile.write` of the keep-alive
# comment corrupts everything after it, and the failure is silent for one
# interval and then permanent for that connection.
_SSE_KEEPALIVE_SECONDS = 15


def _accepts_gzip(header_value: "str | None") -> bool:
    """Whether this client accepts gzip, parsed on token boundaries.

    #583 S3 §6. A substring test for "gzip" compresses for a client sending
    ``gzip;q=0``, which is an explicit refusal, and for an unrelated token such
    as ``notgzip`` or ``x-gzip``. A malformed quality value falls back to
    identity rather than raising, because this runs on the publish path and
    must never take a connection down.

    ``*`` is honoured as a wildcard, but an explicit ``gzip`` entry wins over
    it in either direction: ``gzip;q=0, *`` is a refusal even though the
    wildcard would otherwise accept.
    """
    if not header_value:
        return False
    wildcard = None
    for part in header_value.split(","):
        token, _, params = part.strip().partition(";")
        token = token.strip().lower()
        if token not in ("gzip", "*"):
            continue
        q = 1.0
        malformed = False
        for param in params.split(";"):
            name, _, value = param.strip().partition("=")
            if name.strip().lower() != "q":
                continue
            try:
                q = float(value.strip())
            except ValueError:
                malformed = True
                break
        if malformed:
            return False
        if token == "gzip":
            return q > 0.0
        if wildcard is None:
            wildcard = q
    return bool(wildcard is not None and wildcard > 0.0)


def _delivery_is_shareable(snapshot) -> bool:
    """Whether one projection of ``snapshot`` may be shared across clients.

    #583 S3 §5. Sharing is sound only when the projection is a function of the
    snapshot plus the stated variant key. The gate keys on ONE field,
    ``envelope_precompute``: without it ``snapshot_to_envelope`` reads
    ``config.json`` inline (``bin/_cctally_dashboard_envelope.py:1194``), so two
    calls with the same key can differ and the result is not cacheable. Those
    snapshots are fixtures, the initial empty snapshot and positionally-
    constructed ones — never a live tick.

    The doctor block is NOT part of this gate, and saying it was would misstate
    what the predicate reads. It is guarded separately by ``doctor_payload``
    (``:1627``), which is set independently of ``envelope_precompute`` because
    each catches its own failure, so a snapshot can carry the precompute and
    still run the real gather. That is sound to share anyway: the gather is
    process-global rather than connection-specific, and both of its inputs —
    ``now_utc`` and ``runtime_bind`` — are already fixed by the delivery's pin
    and by the variant key.
    """
    return getattr(snapshot, "envelope_precompute", None) is not None


def _drain_to_newest(q, first):
    """Return the newest delivery queued on ``q``, discarding older ones.

    #583 S3 §5 originally allowed a four-delivery backlog. #684 reduces the
    default queue to one shared delivery and also drains here, so an explicitly
    larger test/integration queue still preserves the same latest-wins rule.
    Each delivery pins its clock at publication; replaying any backlog would
    render ages several publish periods stale.

    ``first`` is the item the caller already took off the queue with its own
    blocking ``get``, so the ``queue.Empty`` keep-alive path stays where it is.
    """
    import queue as _queue
    newest = first
    while True:
        try:
            newest = q.get_nowait()
        except _queue.Empty:
            return newest


class SSEHub:
    """Thread-safe fan-out hub for SSE clients.

    Producers call `publish(snapshot)` — non-blocking, drops on full
    client queues so a slow browser cannot back-pressure the sync thread.
    Consumers call `subscribe()` to obtain a `queue.Queue`, then read
    with a timeout; call `unsubscribe()` on disconnect or at teardown.

    #583 S3 §5: what the queues carry is a `_SSEDelivery` wrapping the
    published snapshot, not the snapshot itself, so one tick projects and
    encodes once per variant instead of once per connected client. The
    queueing behaviour below is latest-wins and non-blocking. #684 caps the
    default at one queued delivery per subscriber and releases every retained
    delivery during shutdown.
    """

    def __init__(self, maxsize: int = 1, *, on_publish=None) -> None:
        import threading
        import queue as _queue
        self._lock = threading.Lock()
        self._queues: list[_queue.Queue] = []
        self._maxsize = maxsize
        self._closed = False
        # #787 / #861 revision 34 L1: told of every snapshot this hub
        # publishes, after it is enqueued. `cmd_dashboard` passes
        # `_StartupHeapFreeze.observe`, which reads attributes only.
        self._on_publish = on_publish
        self._frame_cache = _SSEFrameCache()
        # Held so we can send the current state to a newly-subscribed
        # client without waiting for the next sync tick.
        self._last: object | None = None

    def subscribe(self):
        import queue as _queue
        q = _queue.Queue(maxsize=self._maxsize)
        with self._lock:
            if self._closed:
                return q
            self._queues.append(q)
            if self._last is not None:
                # Seed the new subscriber so it renders immediately.
                # #583 S3 §5: a FRESH delivery over the same snapshot, with the
                # clock sampled NOW. Handing out `self._last` would render this
                # client's ages frozen at the previous publication, which for a
                # tab opened late in a publish period is visibly wrong.
                pinned_now_utc, pinned_monotonic = _delivery_clock()
                seed = _SSEDelivery(
                    snapshot=self._last.snapshot,
                    pinned_now_utc=pinned_now_utc,
                    pinned_monotonic=pinned_monotonic,
                    frame_cache=self._frame_cache,
                    # #862 §1 F1.1: the publication's bound, not a new walk.
                    wire_bound=self._last.wire_bound,
                    # #862 §1 F3.2: and its template, filled with the seed's
                    # fresh clocks.
                    template=self._last.template,
                    template_window=self._last.template_window,
                )
                try:
                    q.put_nowait(seed)
                except _queue.Full:
                    pass
        return q

    def latest(self):
        """The most recently published delivery, or None before the first.

        #583 S3 §7: `/api/data` serves the most recently PUBLISHED state. The
        snapshot reference is mutated by four operations that publish
        separately, so reading the reference could report a `hydrating` flag no
        client was ever sent (#600).
        """
        with self._lock:
            return self._last

    def unsubscribe(self, q) -> None:
        with self._lock:
            try:
                self._queues.remove(q)
            except ValueError:
                pass

    def close(self) -> None:
        """Release the last snapshot and every queued delivery at shutdown."""
        import queue as _queue
        with self._lock:
            self._closed = True
            self._last = None
            self._frame_cache.clear()
            for q in self._queues:
                while True:
                    try:
                        q.get_nowait()
                    except _queue.Empty:
                        break
            self._queues.clear()

    def memory_stats(self) -> Mapping[str, int]:
        """Bounded delivery ownership; snapshots are shared across queues."""
        with self._lock:
            latest = self._last
            subscribers = len(self._queues)
            queued = sum(q.qsize() for q in self._queues)
        delivery = self._frame_cache.stats()
        return {
            **delivery,
            "subscriberCount": subscribers,
            "queuedDeliveryCount": queued,
            "maxQueuedPerSubscriber": self._maxsize,
        }

    def publish(self, snapshot) -> None:
        import queue as _queue
        _cctally_core.check_publishable()   # #787 spec 5.2
        with self._lock:
            if self._closed:
                return
        # #583 S3 §5: wrap ONCE, outside the hub lock, so every queue and
        # `_last` share one projection cache for this tick. Built before the
        # lock because construction must not run under it.
        pinned_now_utc, pinned_monotonic = _delivery_clock()
        # #862 §1 F1.1: the one sizing walk of this snapshot, published with
        # it. A failure leaves the bound unknown, which streams.
        #
        # F1.4: a publish outside an open tick record on an owner thread
        # (the activity, rebuilding, settle and capture-batch publishes)
        # charges the walk's thread CPU to main duty through the catch-up
        # charge, which the next tick record takes as `catch_up_cpu_ns`. A
        # publish inside a tick is already in that tick's `cpu_ns`, and a
        # request thread's CPU is its route's (`requestCpu`).
        charge_walk = (_lib_tick_stats.current() is None
                       and getattr(_REQUEST_CPU_LOCAL, "route", None) is None)
        walk_cpu0 = time.thread_time() if charge_walk else 0.0
        # #862 §1 F3.2 (Q2b): the sizing walk and the template's encoding
        # are this publication's delivery units, in bounded steps outside
        # every lock; their CPU is charged with the walk's.
        with DELIVERY_GATE.unit():
            try:
                wire_bound = _snapshot_wire_bound(
                    snapshot, now_utc=pinned_now_utc,
                    monotonic_now=pinned_monotonic)
            except Exception:  # noqa: BLE001 — never fail a publication on it
                wire_bound = None
            template = _publication_template(snapshot, wire_bound)
        if charge_walk:
            _lib_tick_stats.charge_catch_up_cpu(
                round(max(0.0, time.thread_time() - walk_cpu0) * 1e9))
        delivery = _SSEDelivery(
            snapshot=snapshot,
            pinned_now_utc=pinned_now_utc,
            pinned_monotonic=pinned_monotonic,
            frame_cache=self._frame_cache,
            wire_bound=wire_bound,
            template=template,
            template_window=(
                None if template is None
                else _template_window(snapshot, pinned_now_utc)),
        )
        with self._lock:
            if self._closed:
                return
            self._last = delivery
            # Latest-wins coalescing (#278 §2.6, tightened by #684): every
            # published snapshot is a COMPLETE state replacement, so a client
            # only ever needs the newest. Discard every queued delivery before
            # enqueuing the replacement. Doing this only after a four-slot queue
            # became full let each stalled client retain four full snapshots;
            # consumer-side draining fixed freshness but not retained memory.
            #
            # Held under the hub lock so concurrent producers (the sync tick +
            # the update-check thread) can't interleave a get/put on the same
            # queue. All ops are non-blocking (put_nowait / get_nowait), so
            # holding the lock never back-pressures the producer, and the SSE
            # consumer only ever get()s (never puts), so after we make room the
            # re-put cannot lose to it.
            for q in self._queues:
                while True:
                    try:
                        q.get_nowait()
                    except _queue.Empty:
                        break
                try:
                    q.put_nowait(delivery)
                except _queue.Full:
                    # Defensive: only this publisher writes while holding the
                    # hub lock; a consumer can remove but never add an item.
                    pass
        if self._on_publish is not None:
            self._on_publish(snapshot)


class _StartupHeapFreeze:
    """The dashboard's collector policy: no full collection walks the whole
    heap (#1104), and the first complete publication ends with one collection
    and `gc.freeze()` (#787 / #861 revision 34 L1).

    A dashboard tracks about 2.6 million objects once its first real build is
    held, and a large rebuild makes most of them again. A full (generation 2)
    collection walks every object that is not frozen while it holds the GIL,
    so one pass over that heap stopped every thread for 0.6 to 2.3 s, most of
    the time to free nothing.

    `start` therefore freezes what each full collection leaves. The next one
    walks only the objects made since, about a quarter of a million, while the
    sync thread's first build fills the heap as well as in every rebuild after
    it. (A `--no-sync` dashboard makes its first build before `start`, when
    nothing is served yet.) Freezing is a constant-time list merge. Raising
    the threshold instead does not help: each pass still walks the whole heap.

    A frozen object still dies by reference count, so a replaced snapshot is
    freed as before. Only a reference cycle that dies after it was frozen
    stays, on whichever thread it was made: a request's as well as a build's.
    Code this process runs must therefore break its own cycles. The usual ones
    are a nested function that calls itself (`retained_size_bytes`), two
    objects that name each other (`CutHandle.release`) and a kept exception
    (`_cctally_core.without_tracebacks`). `gc.unfreeze()` followed by a
    collection under `gc.DEBUG_SAVEALL` lists what leaked.

    `run` is the step that walks the whole heap. The first one frees the
    garbage the first build made after its last full collection. A later one
    thaws the heap first, and runs only when a publication finds more than
    `GROWTH_LIMIT` times the blocks the last one left and they stay for ten
    seconds: a cycle that nobody broke must not fill the machine's memory. It
    stops the page once, for as long as every full collection did before this
    policy.

    `observe` is the hub's publication observer. It reads attributes and
    counts blocks (about 0.1 ms for 10 million). A frame requests the first
    step when it is not hydrating and `_tui_dashboard_frame_is_coherent`
    holds: the sync-mode seed, a deferral frame and an A2 partial copy are
    hydrating, and a frame kept over the seed, a crash over it and a build
    that recorded a refused store leg are not coherent, so a first build that
    fails or keeps a pending frame requests nothing until a complete
    publication follows. Both modes publish through the same hub, so a
    `--no-sync` dashboard takes the step after its initial build, or after the
    publication that settles it.

    Each step runs on one thread, started by `cmd_dashboard`, so the
    publisher returns at once: a request thread that publishes the first
    complete frame (a settings rebuild, a frozen dashboard's manual sync)
    never answers late on its account. The TUI publishes through no hub and is
    unchanged (bugfix-only maintenance). One instance per `cmd_dashboard`,
    which runs once per process.
    """

    THREAD_NAME = "dashboard-heap-freeze"

    #: A build's old and new data are both alive around its publication (up to
    #: 2.3 times what the first step left), so one count proves nothing. In
    #: the ten seconds after a publication the lowest count of a healthy
    #: dashboard was at most 1.2 times, on both corpora and in eight runs.
    GROWTH_LIMIT = 1.5
    SETTLE_COUNTS = 10
    SETTLE_SECONDS = 1.0

    def __init__(self, *, collect=None, freeze=None, thaw=None,
                 blocks=None) -> None:
        # Resolved at run time, so the process's `gc` is the default.
        self._collect = collect
        self._freeze = freeze
        self._thaw = thaw
        self._blocks = blocks or sys.getallocatedblocks
        self._wake = threading.Event()
        self._requested = False
        self._stopped = threading.Event()
        #: Allocated blocks when the last step ended; None before the first.
        self.left: "int | None" = None

    def start(self) -> None:
        """Freeze what every full collection leaves, until `stop`."""
        gc.callbacks.append(self._collected)

    def _collected(self, phase, info) -> None:
        # A collection can start inside any allocation: take no lock here.
        if phase == "stop" and info["generation"] == 2:
            (self._freeze or gc.freeze)()

    def observe(self, snapshot) -> None:
        if self.pending() or getattr(snapshot, "hydrating", False):
            return
        if self.left is not None:
            # Whatever the frame: a failing store is what leaks most.
            if not self._grown():
                return
        elif not _cctally()._cctally_tui._tui_dashboard_frame_is_coherent(
                snapshot):
            return
        self._requested = True
        self._wake.set()

    def requested(self) -> bool:
        return self._requested

    def pending(self) -> bool:
        return self._wake.is_set()

    def _grown(self) -> bool:
        return self._blocks() > self.left * self.GROWTH_LIMIT

    def _stays_grown(self) -> bool:
        for _ in range(self.SETTLE_COUNTS):
            if self._stopped.wait(self.SETTLE_SECONDS) or not self._grown():
                return False
        return True

    def run(self) -> None:
        perf = _cctally()._load_sibling("_lib_perf")
        while not self._stopped.is_set():
            self._wake.wait()
            if self._stopped.is_set():
                return
            if self.left is not None and not self._stays_grown():
                self._wake.clear()
                continue
            # #862 §1 F3.2 (Q2c): coordinated with the owner's installs — it
            # waits for the install in progress, and installs defer while it
            # is pending or running.
            with DELIVERY_GATE.collection(), \
                    perf.phase("dashboard.heap_freeze"):
                if self.left is not None:
                    (self._thaw or gc.unfreeze)()
                (self._collect or gc.collect)()
                (self._freeze or gc.freeze)()
            self.left = self._blocks()
            self._wake.clear()

    def stop(self) -> None:
        if self._collected in gc.callbacks:
            gc.callbacks.remove(self._collected)
        self._stopped.set()
        self._wake.set()


class _StartupMaintenanceRelease:
    """No Codex maintenance child before the first full build attempt has
    exited (#862 §1 F2.4(d), revision 5).

    At full size the first build peaks at 1.25-1.32 GB around 200 s, and the
    prune drain it requested 34 s in, with the verify that drain spawned,
    put the process tree at 2.24 GB against R6's 1.5 GiB. Constructing this
    defers every Codex maintenance spawn in the process
    (`_cctally_cache.defer_codex_maintenance_spawns`): until the release, a
    requester returns ``deferred`` and spawns, stamps and keeps nothing,
    and each request is re-derived from durable debt after it. The release
    is the actual exit of the first full build attempt, whatever its
    outcome (published, degraded, failed or raised): `iteration_exited` runs
    in the sync thread's iteration ``finally``
    (`_startup_maintenance_iteration`), so no publication has to be
    recognized. The 3,600 s safety cap from construction is evaluated by
    the requester itself when it asks, so a first build that never exits
    needs no timer to end it. Every iteration also reaps the detached
    children this process spawned (`_cctally_update.reap_detached_children`,
    ``waitpid(WNOHANG)`` on their pids), so none stays a zombie past one
    tick.

    `close` (the exit cleanup) ends the deferral only when no sync owner is
    running: the sync thread starts before the HTTP bind, so a bind that
    fails (or a shutdown whose bounded join returns first) runs the cleanup
    while the first build may still be in flight, and opening admission
    then would let a request spawn beside its peak (final recheck P2 on
    revision 4). The owner announces itself (`owner_starting`, on the
    starting thread before `start`) and its exit (`owner_exited`, in its
    thread's ``finally``) releases instead."""

    def __init__(self, *, monotonic=time.monotonic) -> None:
        self._cache = _cctally()._load_sibling("_cctally_cache")
        self._lock = threading.Lock()
        self._owner_running = False
        self._cache.defer_codex_maintenance_spawns(monotonic=monotonic)

    def owner_starting(self) -> None:
        """The sync owner thread is about to start: from now until
        `owner_exited`, `close` leaves the deferral to the owner."""
        with self._lock:
            self._owner_running = True

    def owner_exited(self) -> None:
        """The sync owner thread ended (or never started): release."""
        with self._lock:
            self._owner_running = False
        self._cache.release_codex_maintenance_spawns()

    def iteration_exited(self) -> None:
        """One sync iteration ended: release (idempotent: only the first
        does anything) and reap the exited children."""
        self._cache.release_codex_maintenance_spawns()
        try:
            _cctally()._load_sibling("_cctally_update").reap_detached_children()
        except Exception as exc:  # noqa: BLE001 - the next tick reaps
            eprint(f"[dashboard] maintenance child reaping failed: {exc}")

    def close(self) -> None:
        with self._lock:
            if self._owner_running:
                return          # the owner's exit releases (`owner_exited`)
        self._cache.release_codex_maintenance_spawns()


def _startup_maintenance_iteration(build_iteration, maintenance_release):
    """The sync thread's iteration with the startup maintenance release
    (#862 §1 F2.4(d), (e)): ``build_iteration`` itself without a release (a
    ``--no-sync`` dashboard), else wrapped so that every iteration's exit,
    whatever its outcome, reaches the release on this owner thread: the
    first one's exit is the first full build attempt's, which ends the
    deferral, and every one reaps the exited children."""
    if maintenance_release is None:
        return build_iteration

    def run_iteration(**kwargs):
        try:
            return build_iteration(**kwargs)
        finally:
            try:
                maintenance_release.iteration_exited()
            except Exception:  # noqa: BLE001 - never the loop's
                _log_sync_iteration_failure()

    return run_iteration


def _format_url(host: str, port: int) -> str:
    """Build a browser-ready URL, bracketing IPv6 hosts per RFC 3986.

    `http://::1:8789/` is malformed (the second `:` is ambiguous);
    `http://[::1]:8789/` is the correct form. Already-bracketed hosts pass
    through unchanged.
    """
    if host.startswith("["):
        return f"http://{host}:{port}/"
    if ":" in host:
        return f"http://[{host}]:{port}/"
    return f"http://{host}:{port}/"


def _dashboard_auth_url(url: str, token: "str | None") -> str:
    """Append a per-run token as a fragment, never as a server-visible query."""
    if token is None:
        return url
    return f"{url}#token={urllib.parse.quote(token, safe='')}"


def _dashboard_lan_auth_token(
        bind_host: str, enabled: bool, *,
        token_factory=secrets.token_urlsafe) -> "str | None":
    """Mint one process-local token only for authenticated non-loopback binds."""
    gate = sys.modules["cctally"]._load_sibling("_lib_transcript_access")
    if not enabled or gate.is_loopback(gate.authority_host(bind_host)):
        return None
    return token_factory(32)


def _dashboard_token_from_cookie(raw_cookie: str) -> "str | None":
    """Return the sole dashboard session-token cookie, rejecting duplicates."""
    values = []
    for part in (raw_cookie or "").split(";"):
        name, separator, value = part.strip().partition("=")
        if separator and name == "cctally_dashboard_token":
            values.append(value)
    return values[0] if len(values) == 1 and values[0] else None


def _discover_lan_ip() -> "str | None":
    """Return the kernel's chosen IPv4 source address for off-host traffic.

    Uses the UDP-no-send trick: connect() on an unconnected UDP socket
    populates getsockname() with the right interface IP without sending a
    packet. Returns None on any OSError (offline, IPv6-only, restrictive
    firewall) so callers can fall back to localhost-only banner output.

    Honors CCTALLY_TEST_LAN_IP for fixture-stable banner goldens:
      - any non-empty value other than '__SUPPRESS__' is returned verbatim
      - '__SUPPRESS__' returns None unconditionally
    """
    forced = os.environ.get("CCTALLY_TEST_LAN_IP")
    if forced == "__SUPPRESS__":
        return None
    if forced:
        return forced
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 1))   # TEST-NET-1; not routed
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


# ── #862 T9: the period panels from the read-model projections ───────────────
#
# Inside a build that captured a matching Claude cut
# (`_cctally_read_model_query.read_through`) the daily, monthly and weekly
# panels take their per-bucket `BucketUsage` lists from the projections instead
# of re-folding the bucket's entries: complete slots from `accounting_rollup`,
# the partial slot at `now` from base rows. Each bucket's set is exactly the
# Group A fetch's (`iter_entries`' inclusive text range, the display-zone day
# or month, and for weeks `_aggregate_weekly`'s first-match-wins ownership), the
# `<synthetic>` skip and the `-fast` model key are `_fold_entry`'s, and models
# keep their first-seen order. Census row 15 (spec §4.2 item 1): each bucket's
# and each model's cost was a left fold and is now its exact sum rounded once.
# Outside such a build (CLI, share overrides, `--no-sync` without a cut) the
# Group A / wide-fetch paths below run unchanged.

def _rm_query():
    import _cctally_read_model_query
    return _cctally_read_model_query


def _rm_bucket_usage(totals, labels) -> "tuple":
    """``BucketUsage`` rows, in ``labels`` order, from projected per-key
    totals (a label with no admitted entry has no row, as in Group A)."""
    import _lib_aggregators
    out = []
    for label in labels:
        node = totals.get(label)
        if node is None or not node.count:
            continue
        breakdowns = [
            {
                "modelName": model,
                "inputTokens": t.token("input"),
                "outputTokens": t.token("output"),
                "cacheCreationTokens": t.token("cache_create"),
                "cacheReadTokens": t.token("cache_read"),
                "cost": t.cost("auto", "ieee"),
            }
            for model, t in node.models
        ]
        breakdowns.sort(key=lambda m: m["cost"], reverse=True)
        out.append(_lib_aggregators.BucketUsage(
            bucket=label,
            input_tokens=node.token("input"),
            output_tokens=node.token("output"),
            cache_creation_tokens=node.token("cache_create"),
            cache_read_tokens=node.token("cache_read"),
            total_tokens=node.total_tokens,
            cost_usd=node.cost("auto", "ieee"),
            models=[model for model, _t in node.models],
            model_breakdowns=breakdowns,
        ))
    return tuple(out)


def _rm_daily_buckets(now_utc, *, n, display_tz, conn=None):
    """The daily panel's ``BucketUsage`` list from the build's cut, or
    ``MISS`` (``_group_a_daily_buckets``' labels and windows)."""
    rmq = _rm_query()

    def read(cut):
        range_start = now_utc - dt.timedelta(days=n + 1)
        today = rmq.local_date(now_utc, display_tz)
        days = [today - dt.timedelta(days=i) for i in range(n - 1, -1, -1)]
        pieces = rmq.day_intervals(days, display_tz, lo=range_start,
                                   hi=now_utc)
        return _rm_bucket_usage(
            rmq.claude_intervals(cut, pieces, conn=conn),
            [d.isoformat() for d in days])
    return rmq.read_through("claude", read)


def _rm_monthly_buckets(now_utc, *, range_start, display_tz, conn=None):
    """The monthly panel's ``BucketUsage`` list from the build's cut, or
    ``MISS`` (``_group_a_monthly_buckets``' labels and windows, the
    boundary-spillover month included)."""
    rmq = _rm_query()

    def read(cut):
        first = rmq.local_date(range_start, display_tz)
        last = rmq.local_date(now_utc, display_tz)
        months = []
        y, m = first.year, first.month
        while (y, m) <= (last.year, last.month):
            months.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        pieces = rmq.month_intervals(months, display_tz, lo=range_start,
                                     hi=now_utc)
        return _rm_bucket_usage(
            rmq.claude_intervals(cut, pieces, conn=conn),
            [f"{yy:04d}-{mm:02d}" for yy, mm in months])
    return rmq.read_through("claude", read)


def _rm_weekly_buckets(now_utc, *, weeks, conn=None):
    """The weekly panel's ``BucketUsage`` list from the build's cut, or
    ``MISS``: each SubWeek's ``[start, min(end, now)]`` fetch, restricted to
    the entries ``_aggregate_weekly`` assigns to it (first match wins where
    reset-day drift makes two weeks overlap)."""
    rmq = _rm_query()

    def read(cut):
        bounds = [
            (parse_iso_datetime(w.start_ts, "week.start_ts"),
             parse_iso_datetime(w.end_ts, "week.end_ts"), w.segment_key)
            for w in weeks
        ]
        starts = [b[0] for b in bounds]

        def owner(ts):
            idx = bisect.bisect_right(starts, ts) - 1
            if idx < 0:
                return None
            while idx > 0 and bounds[idx - 1][0] <= ts < bounds[idx - 1][1]:
                idx -= 1
            s_dt, e_dt, key = bounds[idx]
            return key if s_dt <= ts < e_dt else None

        text = {
            key: (s.astimezone(dt.timezone.utc).isoformat(),
                  min(e, now_utc).astimezone(dt.timezone.utc).isoformat())
            for s, e, key in bounds
        }
        pieces = rmq.owned_intervals(
            [(key, s, e) for s, e, key in bounds], owner,
            lo=min(starts), hi=now_utc, text=text)
        return _rm_bucket_usage(
            rmq.claude_intervals(cut, pieces, conn=conn),
            [w.segment_key for w in weeks])
    if not weeks:
        return rmq.MISS
    return rmq.read_through("claude", read)


def _group_a_monthly_buckets(now_utc, *, n, range_start, display_tz):
    """Assemble the monthly panel's per-month ``BucketUsage`` list via the
    #268 Group A cache, or ``None`` to fall back to the wide fetch (spec §5.1).

    ``all_bucket_labels`` is the contiguous set of display-tz ``"%Y-%m"``
    months spanned by the wide window ``[range_start, now_utc]`` — from
    ``range_start``'s display-tz month (the oldest an entry in the window can
    bucket into, including the west-of-UTC boundary-spillover month) up to
    the current display-tz month — in ascending order. ``build_monthly_view``
    then reverses + caps to ``n``, dropping any spillover month exactly as
    the from-scratch path does. Each recompute fetches a ±2-day-padded window
    (clamped to the wide window) and filters ``_aggregate_monthly`` to the
    target month, so the boundary follows ``display_tz`` and per-bucket
    first-seen model order matches the wide pass byte-for-byte.
    """
    if not _GROUP_A_CACHE_ENABLED:
        return None
    try:
        cache_conn = open_cache_query_counted()
    except Exception:
        return None
    try:
        def _tz_month(instant):
            local = (
                instant.astimezone(display_tz) if display_tz is not None
                # internal fallback: host-local intentional
                else instant.astimezone()
            )
            return local.year, local.month

        oldest_y, oldest_m = _tz_month(range_start)
        newest_y, newest_m = _tz_month(now_utc)
        # Contiguous months oldest → newest (ascending).
        labels: list[str] = []
        y, m = oldest_y, oldest_m
        while (y, m) <= (newest_y, newest_m):
            labels.append(f"{y:04d}-{m:02d}")
            m += 1
            if m == 13:
                m = 1
                y += 1
        current_label = f"{newest_y:04d}-{newest_m:02d}"
        tz_sig = display_tz.key if display_tz is not None else "local"

        def _month_bounds(label):
            yy, mm = (int(x) for x in label.split("-"))
            start = dt.datetime(yy, mm, 1, tzinfo=dt.timezone.utc)
            ny, nm = (yy + 1, 1) if mm == 12 else (yy, mm + 1)
            nxt = dt.datetime(ny, nm, 1, tzinfo=dt.timezone.utc)
            return start, nxt

        def _fetch(label):
            start, nxt = _month_bounds(label)
            # ±2 days of slack covers the display-tz month boundary for any
            # offset; clamp to the wide window so nothing after now_utc /
            # before range_start leaks in.
            lo = max(start - dt.timedelta(days=2), range_start)
            hi = min(nxt + dt.timedelta(days=2), now_utc)
            if hi <= lo:
                return []
            return iter_entries(cache_conn, lo, hi)

        def _agg_one(label, entries):
            for b in _aggregate_monthly(entries, tz=display_tz):
                if b.bucket == label:
                    return b
            return None

        def _end_of(label):
            _start, nxt = _month_bounds(label)
            return nxt + dt.timedelta(days=2)

        # #271: current-bucket accumulator inputs. `_membership` IS
        # `_aggregate_monthly`'s own key (display-tz `%Y-%m`);
        # `_all_fetch`/`_delta_fetch` reuse `_fetch`'s ±2-day-padded month
        # window (clamped to now_utc) via the `(id, UsageEntry)` delta sibling.
        def _membership(e):
            local = (
                e.timestamp.astimezone(display_tz) if display_tz is not None
                # internal fallback: host-local intentional
                else e.timestamp.astimezone()
            )
            return local.strftime("%Y-%m") == current_label

        def _current_window(label):
            start, nxt = _month_bounds(label)
            lo = max(start - dt.timedelta(days=2), range_start)
            hi = min(nxt + dt.timedelta(days=2), now_utc)
            return lo, hi

        def _all_fetch(label):
            lo, hi = _current_window(label)
            return [] if hi <= lo else iter_entries_with_id(cache_conn, lo, hi)

        def _delta_fetch(label, after_seq, after_ts):
            lo, hi = _current_window(label)
            return [] if hi <= lo else iter_entries_with_id(
                cache_conn, lo, hi, after_seq=after_seq, after_ts=after_ts)

        _RM_COLD_CACHES_DROPPED.discard("group_a")  # #862 T11
        buckets = build_cached_group_a(
            "monthly",
            cache_conn=cache_conn,
            all_bucket_labels=labels,
            current_label=current_label,
            bucket_end_of=_end_of,
            fetch_bucket_entries=_fetch,
            aggregate_one=_agg_one,
            extra_signature=("monthly", tz_sig),
            use_current_accumulator=True,
            now_utc=now_utc,
            current_all_fetch=_all_fetch,
            current_delta_fetch=_delta_fetch,
            membership_of=_membership,
        )
        return tuple(buckets)
    finally:
        cache_conn.close()


def _dashboard_build_monthly_periods(conn: "sqlite3.Connection",
                                     now_utc: "dt.datetime",
                                     *, n: int = 12,
                                     skip_sync: bool = False,
                                     use_group_a_cache: bool = False,
                                     display_tz: "ZoneInfo | None" = None) -> "list[MonthlyPeriodRow]":
    """Latest n calendar months as MonthlyPeriodRow, newest-first.

    Thin wrapper around ``build_monthly_view`` (spec §6.2). The view
    owns the aggregator call, boundary-spillover drop, delta_cost_pct
    derivation, and ``is_current`` flagging — this function just
    fetches the trailing window of entries and returns ``view.rows``.

    The sync thread separately captures ``view.total_cost_usd`` /
    ``view.total_tokens`` for the envelope; see
    ``_tui_build_snapshot`` and ``DataSnapshot.monthly_total_*``.
    """
    # Compute window start = first day of the month that is (n - 1) months
    # before the current month. _aggregate_monthly walks all entries and
    # groups by local month; passing a wide window keeps it simple.
    cur_year = now_utc.year
    cur_month = now_utc.month
    months_back = n - 1
    # Roll back month-by-month so calendar arithmetic stays clear.
    sy, sm = cur_year, cur_month
    for _ in range(months_back):
        sm -= 1
        if sm == 0:
            sm = 12
            sy -= 1
    range_start = dt.datetime(sy, sm, 1, tzinfo=dt.timezone.utc)
    range_end = now_utc

    # #268 Group A cache: assemble the per-month BucketUsage list through the
    # module cache (recompute only the current + watermark-dirty months;
    # serve immutable past months from memory) and hand it to
    # build_monthly_view as aggregated_override. Gated on ``use_group_a_cache``
    # — set ONLY by the sync-thread rebuild, never by ``skip_sync`` (the
    # share-period-override path also runs ``skip_sync=True`` but on an HTTP
    # thread with a shifted PAST now, which would pollute the shared cache with
    # a partial past-month bucket — see ``_dashboard_build_daily_panel``). Every
    # non-sync-thread caller falls through to the from-scratch wide fetch. Also
    # falls back when disabled / cache DB unavailable.
    # #862 T9: a build's matching cut serves the buckets from the
    # projections; without one, Group A as before. #862 T12 (§5.8): a share
    # period override's route cut serves them the same way, at its instant.
    aggregated_override = None
    projected = _rm_monthly_buckets(
        now_utc, range_start=range_start, display_tz=display_tz)
    if projected is not _rm_query().MISS:
        aggregated_override = projected
    elif use_group_a_cache:
        aggregated_override = _group_a_monthly_buckets(
            now_utc, n=n, range_start=range_start, display_tz=display_tz,
        )
    c = _cctally()
    if aggregated_override is None:
        # #1157 §3.1: the wide window is folded into its monthly buckets
        # inside the read's query session (no materialized entry list); the
        # view's reverse, cap and deltas then run over those buckets, exactly
        # as ``build_monthly_view`` runs them over its own aggregation.
        aggregated_override = get_entries(
            range_start, range_end, skip_sync=skip_sync,
            consume=lambda entries: _aggregate_monthly(
                entries, tz=display_tz))
    view = c.build_monthly_view((), now_utc=now_utc, n=n,
                                display_tz=display_tz,
                                aggregated_override=aggregated_override)
    return list(view.rows)


def _group_a_weekly_buckets(stats_conn, now_utc, *, weeks):
    """Assemble the weekly panel's per-week ``BucketUsage`` list via the #268
    Group A cache, or ``None`` to fall back to the wide fetch (spec §5.1).

    ``all_bucket_labels`` = each SubWeek's ``segment_key`` in
    ascending order (matching ``_aggregate_weekly``'s sorted-key output);
    ``current_label`` = the SubWeek containing ``now_utc`` (always recomputed
    as the open week). Each recompute fetches ``[week.start_ts, min(week.end_ts,
    now_utc)]`` (clamped to now, matching the wide fetch's ``range_end`` bound)
    and runs ``_aggregate_weekly`` over the FULL ``weeks`` list — extracting
    the target week's bucket — so overlapping SubWeeks (reset-day drift) keep
    their first-match-wins assignment byte-for-byte with the wide pass.

    Weekly is the multi-table case (spec §5.1): the SubWeek boundaries derive
    from ``weekly_usage_snapshots`` + the reset-event tables, so the cached raw
    aggregate could shift when any of those move. ``extra_signature`` folds in
    ``MAX(weekly_usage_snapshots.id)`` / ``MAX(weekly_cost_snapshots.id)`` /
    the reset-event change-signal — a change to any full-invalidates the weekly
    namespace (the scoped M2.4 fallback: recompute-all on a weekly-relevant
    change, cache-hit only when nothing weekly-relevant moved — still the idle
    win, and trivially byte-identical). Pure session-entry adds stay per-week
    via the watermark. The overlay presentation reruns fresh each tick, so a
    snapshot change is reflected even on a cache-served bucket.
    """
    if not _GROUP_A_CACHE_ENABLED:
        return None
    try:
        cache_conn = open_cache_query_counted()
    except Exception:
        return None
    try:
        # Keyed on ``segment_key``, not ``start_date``: the two billing
        # cycles of an in-place-credited week share the latter, and a
        # date-keyed label map serves one of the pair under both labels.
        sw_by_label = {w.segment_key: w for w in weeks}
        labels = [w.segment_key for w in weeks]  # ascending
        # current_label = the SubWeek that contains now_utc (the open week);
        # fall back to the newest week if none contains it.
        current_label = None
        for w in weeks:
            try:
                s = parse_iso_datetime(w.start_ts, "week.start_ts")
                e = parse_iso_datetime(w.end_ts, "week.end_ts")
            except ValueError:
                continue
            if s <= now_utc < e:
                current_label = w.segment_key
                break
        if current_label is None:
            current_label = max(weeks, key=lambda w: w.segment_key).segment_key

        # Weekly-relevant signature legs: any change full-invalidates.
        extra_signature = (
            _snapshot_max_id(stats_conn, "weekly_usage_snapshots"),
            _snapshot_max_id(stats_conn, "weekly_cost_snapshots"),
            _snapshot_reset_sig(stats_conn),
        )

        def _fetch(label):
            w = sw_by_label[label]
            s = parse_iso_datetime(w.start_ts, "week.start_ts")
            e = parse_iso_datetime(w.end_ts, "week.end_ts")
            hi = min(e, now_utc)  # cap the open week at now, like the wide fetch
            if hi <= s:
                return []
            return iter_entries(cache_conn, s, hi)

        def _agg_one(label, entries):
            # Aggregate against the FULL weeks list so overlapping SubWeeks
            # resolve first-match-wins exactly as the wide pass does; extract
            # the target week's bucket.
            for b in _aggregate_weekly(entries, weeks):
                if b.bucket == label:
                    return b
            return None

        def _end_of(label):
            w = sw_by_label[label]
            try:
                return parse_iso_datetime(w.end_ts, "week.end_ts")
            except ValueError:
                return None

        # #271: current-bucket accumulator inputs. Membership REUSES
        # _aggregate_weekly's exact bisect + first-match-wins assignment
        # (bin/_lib_aggregators.py::_week_key_or_none) — the parsed-bounds list
        # is built identically (same order, same parse) so an entry in an
        # overlap region (reset-day drift) keys to the SAME week the full pass
        # assigns it. _all_fetch/_delta_fetch reuse _fetch's
        # [week.start, min(week.end, now_utc)] window via the (id, UsageEntry)
        # delta sibling.
        _parsed_bounds = [
            (parse_iso_datetime(w.start_ts, "week.start_ts"),
             parse_iso_datetime(w.end_ts, "week.end_ts"),
             w.segment_key)
            for w in weeks
        ]
        _bound_starts = [b[0] for b in _parsed_bounds]

        def _week_key(e):
            ts = e.timestamp
            idx = bisect.bisect_right(_bound_starts, ts) - 1
            if idx < 0:
                return None
            while idx > 0 and (
                _parsed_bounds[idx - 1][0] <= ts < _parsed_bounds[idx - 1][1]
            ):
                idx -= 1
            s_dt, e_dt, key = _parsed_bounds[idx]
            return key if s_dt <= ts < e_dt else None

        def _membership(e):
            return _week_key(e) == current_label

        def _current_window(label):
            w = sw_by_label[label]
            s = parse_iso_datetime(w.start_ts, "week.start_ts")
            e = parse_iso_datetime(w.end_ts, "week.end_ts")
            return s, min(e, now_utc)

        def _all_fetch(label):
            s, hi = _current_window(label)
            return [] if hi <= s else iter_entries_with_id(cache_conn, s, hi)

        def _delta_fetch(label, after_seq, after_ts):
            s, hi = _current_window(label)
            return [] if hi <= s else iter_entries_with_id(
                cache_conn, s, hi, after_seq=after_seq, after_ts=after_ts)

        _RM_COLD_CACHES_DROPPED.discard("group_a")  # #862 T11
        buckets = build_cached_group_a(
            "weekly",
            cache_conn=cache_conn,
            all_bucket_labels=labels,
            current_label=current_label,
            bucket_end_of=_end_of,
            fetch_bucket_entries=_fetch,
            aggregate_one=_agg_one,
            extra_signature=extra_signature,
            use_current_accumulator=True,
            now_utc=now_utc,
            current_all_fetch=_all_fetch,
            current_delta_fetch=_delta_fetch,
            membership_of=_membership,
        )
        return tuple(buckets)
    finally:
        cache_conn.close()


def _dashboard_build_weekly_periods(conn: "sqlite3.Connection",
                                    now_utc: "dt.datetime",
                                    *, n: int = 12,
                                    skip_sync: bool = False,
                                    use_group_a_cache: bool = False,
                                    anchor_rows=None) -> "list[WeeklyPeriodRow]":
    """Latest n subscription weeks as WeeklyPeriodRow, newest-first.

    Thin builder-using prelude on top of ``view.rows``.
    ``build_weekly_view`` (in ``bin/_lib_view_models.py``) owns the
    bucket+overlay walk — this function calls it, swaps two presentation
    fields (``label`` ← ``display_start_date`` for post-early-reset weeks;
    ``is_current`` ← SubWeek-containing-now_utc with snapshot fallback so the
    "Now" pill tracks wall time), then recomputes ``delta_cost_pct``
    newest-first.

    A week credited in place arrives here as TWO ``SubWeek`` segments from
    ``_apply_reset_events_to_subweeks``, so it renders as two rows with no
    work in this function. Until v1.x this function synthesized the
    pre-credit row itself ("Bug K") from its own ``MIN(week_start_at)``
    query and its own re-fold; that presentation-layer copy was removed when
    the applier learned the split, because running both produced three rows
    and double-counted the pre-credit cost.

    ``n`` counts SEGMENTS, not calendar weeks — a credited week consumes two
    of the slots, which is the same thing ``report`` already does.

    Note: weekly bucketing intentionally does NOT take ``display_tz`` —
    SubWeek bucket keys come from server-anchored stored anchors and the
    panel labels are date-only (``%m-%d``), so the output is tz-independent
    by construction. The asymmetry vs. the daily/monthly/sessions panel
    builders (which DO localize) is deliberate; do not "fix" it.
    """
    range_end = now_utc
    range_start = now_utc - dt.timedelta(days=7 * (n + 1))
    # account_key=None is the merged read (#341).
    weeks = _compute_subscription_weeks(
        conn, range_start, range_end, account_key=None,
        evidence=(None if anchor_rows is None
                  else WeekEvidence(anchor_rows.rows(conn, None))))
    if not weeks:
        return []
    fetch_start = min(
        range_start,
        parse_iso_datetime(weeks[0].start_ts, "week_start_at"),
    )
    as_of_utc = (
        range_end.astimezone(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    # #268 Group A cache: assemble the per-week BucketUsage list through the
    # module cache (recompute only the current + watermark-dirty weeks; serve
    # immutable past weeks from memory) and hand it to build_weekly_view as
    # aggregated_override. Gated on ``use_group_a_cache`` — set ONLY by the
    # sync-thread rebuild, never by ``skip_sync``. The share-period-override
    # path also runs ``skip_sync=True`` but on an HTTP thread with a shifted
    # PAST now; routing it through the shared cache would clamp the
    # now_override-current week to a partial aggregate and cache it under a real
    # PAST-week label (weekly is the worst case — its extra_signature is
    # stats-only, so nothing invalidates the polluted week until a data change
    # lands). Every non-sync-thread caller falls through to the from-scratch
    # wide fetch, as does the cache-disabled / cache-unavailable case. The
    # overlay + delta + is_current presentation always reruns fresh over the
    # assembled list.
    # #862 T9: a build's matching cut serves the buckets from the
    # projections; without one, Group A as before. #862 T12 (§5.8): a share
    # period override's route cut serves them the same way, at its instant.
    aggregated_override = None
    projected = _rm_weekly_buckets(now_utc, weeks=weeks)
    if projected is not _rm_query().MISS:
        aggregated_override = projected
    elif use_group_a_cache:
        aggregated_override = _group_a_weekly_buckets(conn, now_utc,
                                                      weeks=weeks)
    c = _cctally()
    if aggregated_override is None:
        entries = get_entries(fetch_start, range_end, skip_sync=skip_sync)
        view = c.build_weekly_view(
            conn, entries, weeks=weeks, now_utc=now_utc,
            display_tz=None, as_of_utc=as_of_utc,
        )
    else:
        view = c.build_weekly_view(
            conn, (), weeks=weeks, now_utc=now_utc,
            display_tz=None, as_of_utc=as_of_utc,
            aggregated_override=aggregated_override,
        )
    if not view.rows:
        return []

    # Prefer the SubWeek that actually contains `now_utc` so the "Now" pill
    # tracks wall time even when `weekly_usage_snapshots` is stale (e.g.,
    # status line hasn't fired yet this week but cost entries already exist).
    # Mid-week resets are still handled correctly: the post-reset window IS
    # a SubWeek, and `now_utc` lands inside it. Fall back to the latest
    # snapshot's week_start_date for boundary edge cases, then to the newest
    # computed week as last resort.
    #
    # Resolved to a `segment_key`, not a `start_date`: the two billing cycles
    # of an in-place-credited week share `start_date`, so a date-valued answer
    # marks BOTH of them current and the panel shows two "Now" pills.
    cur_week_key: str | None = None
    for w in weeks:
        start_dt = parse_iso_datetime(w.start_ts, "week_start_at")
        end_dt = parse_iso_datetime(w.end_ts, "week_end_at")
        if start_dt <= now_utc < end_dt:
            cur_week_key = w.segment_key
            break
    if cur_week_key is None:
        latest_usage = conn.execute(
            "SELECT week_start_date FROM weekly_usage_snapshots "
            "ORDER BY captured_at_utc DESC, id DESC LIMIT 1"
        ).fetchone()
        wsd = (
            latest_usage["week_start_date"] if latest_usage is not None else None
        )
        if wsd is not None:
            # The snapshot names a week, not a segment. Take that week's LAST
            # segment — the live one — so the pill lands on the open cycle.
            # When the named week is NOT among the computed ones (the newest
            # snapshot predates the window), leave `cur_week_key` None so NO
            # row is marked current. Falling through to the newest computed
            # week instead would put a "Now" pill on a week that is not
            # current, which is what this branch did before the credit split.
            matching = [w for w in weeks if w.start_date.isoformat() == wsd]
            if matching:
                cur_week_key = max(
                    matching, key=lambda w: w.segment_key
                ).segment_key
        else:
            cur_week_key = max(weeks, key=lambda w: w.segment_key).segment_key

    # SubWeek lookup by (start_ts, end_ts) — the builder identifies each row
    # by these ISO strings on ``WeeklyPeriodRow``, which match SubWeek 1:1
    # post _aggregate_weekly invariant.
    sw_by_window = {(w.start_ts, w.end_ts): w for w in weeks}

    # Convert builder rows (newest-first) → oldest-first, then override the
    # two presentation fields that diverge between CLI/share (which use
    # ``start_date`` + "now in window" semantics) and the dashboard panel
    # (which uses ``display_start_date`` + "current SubWeek" semantics).
    rows_oldest_first: list[WeeklyPeriodRow] = []
    for r in reversed(view.rows):
        sw = sw_by_window.get((r.week_start_at, r.week_end_at))
        if sw is not None:
            # The label is NOT re-derived here any more (#750 S4 §3.2a).
            # `build_weekly_view` already builds it from
            # `sw.display_start_date` and then applies D5's collision suffix
            # to the segments of a credited week that render one calendar
            # day. Overwriting it with a bare `%m-%d` here would strip that
            # suffix and put the two cycles back under one label — which is
            # what this panel is supposed to stop doing.
            #
            # is_current keys on segment identity on both sides of the
            # comparison; display_start_date may diverge for reset-event
            # weeks but that is intentional — display vs. lookup are kept
            # separate.
            r.is_current = (sw.segment_key == cur_week_key)
        # delta_cost_pct: builder computed it in asc order; reset and
        # recompute newest-first below so every row participates.
        r.delta_cost_pct = None
        rows_oldest_first.append(r)

    # Reverse so caller gets newest-first; compute delta_cost_pct vs the
    # immediately older row in that orientation.
    rows = list(reversed(rows_oldest_first))
    for i, r in enumerate(rows):
        prev = rows[i + 1] if i + 1 < len(rows) else None
        if prev is not None and prev.cost_usd > 0:
            r.delta_cost_pct = (r.cost_usd - prev.cost_usd) / prev.cost_usd
    # Cap to n.
    return rows[:n]


def _retained_facts_from_rows(parent, children) -> "dict[str, Any] | None":
    """Shape one parent row plus its child rows into retained facts.

    Returns None when the retained facts fail their own internal
    invariant: the parent and its children are two tables read at
    request time with no transaction that makes them agree, so a child
    set that does not sum to its parent, or a parent with no children at
    all, is a disagreement in stored data rather than a reason to fail
    the request. Raising there returned an HTTP 500 to the client, which
    is the failure `367761bf4` was written to eliminate; a parent with
    no children would also have served `entries_count: 0` beside a
    nonzero `cost_usd`.
    """
    if not children:
        return None
    parent_cost = float(parent["total_cost_usd"] or 0.0)
    child_cost = stable_sum(float(c["cost_usd"] or 0.0) for c in children)
    if abs(child_cost - parent_cost) >= 1e-9:
        return None
    return {
        "cost_usd": parent_cost,
        "input_tokens": int(parent["total_input_tokens"] or 0),
        "output_tokens": int(parent["total_output_tokens"] or 0),
        "cache_creation_tokens": int(parent["total_cache_create_tokens"] or 0),
        "cache_read_tokens": int(parent["total_cache_read_tokens"] or 0),
        "entries_count": sum(int(c["entry_count"] or 0) for c in children),
        "model_breakdowns": [
            {"modelName": c["model"], "cost": float(c["cost_usd"] or 0.0)}
            for c in children
        ],
        "cost_basis": _lib_five_hour_close.cost_basis(
            True, parent["pricing_provenance_json"]),
        "last_observed_at": parent["last_observed_at_utc"],
    }


def _retained_block_facts_many(conn, blocks) -> "dict[int, dict[str, Any]]":
    """The frozen parent and child facts for every journal-stamped closed
    block in `blocks`, keyed by ``id(block)``.

    A closed block carrying a `journal_id` is immutable: later
    observations and newly discovered cache rows cannot rewrite its
    totals or its child membership (#399). A reader that recomputes from
    the cache therefore reports something the rest of the estate does not
    agree with, which is what `/api/block` did and what the Blocks panel
    behind it did (#751a review P2-2).

    A block is absent from the result whenever the retained facts are not
    unambiguously its own — no row, no stamp, still open, more than one
    account's row on the same physical window (closed or not: a closed block
    beside a pending one is not the interval's whole cost, #876), or facts
    that fail the internal invariant above. Recomputing is the honest answer there; a
    guess between two accounts' rows is not.

    Two queries regardless of how many blocks are asked about, because
    the Blocks panel asks about a whole week of them on every tick.
    """
    wanted: "dict[tuple[int, int], list[Any]]" = {}
    for block in blocks:
        start = getattr(block, "start_time", None)
        end = getattr(block, "end_time", None)
        if start is None or end is None or getattr(block, "is_gap", False):
            continue
        key = (
            int(start.astimezone(dt.timezone.utc).timestamp()),
            int(end.astimezone(dt.timezone.utc).timestamp()),
        )
        wanted.setdefault(key, []).append(block)
    if not wanted:
        return {}
    start_epochs = sorted({key[0] for key in wanted})
    try:
        placeholders = ",".join("?" for _ in start_epochs)
        parent_rows = conn.execute(
            f"""
            SELECT id,
                   unixepoch(block_start_at)      AS bs_epoch,
                   unixepoch(five_hour_resets_at) AS rs_epoch,
                   total_input_tokens, total_output_tokens,
                   total_cache_create_tokens, total_cache_read_tokens,
                   total_cost_usd, pricing_provenance_json,
                   last_observed_at_utc, is_closed, journal_id
              FROM five_hour_blocks
             WHERE unixepoch(block_start_at) IN ({placeholders})
            """,
            start_epochs,
        ).fetchall()
        claims: "dict[tuple[int, int], list[Any]]" = {}
        for row in parent_rows:
            claims.setdefault(
                (int(row["bs_epoch"]), int(row["rs_epoch"])), [],
            ).append(row)
        parents = {
            key: rows[0] for key, rows in claims.items()
            if key in wanted and len(rows) == 1
            and rows[0]["is_closed"] == 1
            and rows[0]["journal_id"] is not None
        }
        block_ids = [int(row["id"]) for row in parents.values()]
        children_by_block: "dict[int, list[Any]]" = {}
        if block_ids:
            placeholders = ",".join("?" for _ in block_ids)
            child_rows = conn.execute(
                f"SELECT block_id, model, cost_usd, entry_count "
                f"  FROM five_hour_block_models "
                f" WHERE block_id IN ({placeholders}) "
                f" ORDER BY cost_usd DESC, model ASC",
                block_ids,
            ).fetchall()
            for row in child_rows:
                children_by_block.setdefault(
                    int(row["block_id"]), [],
                ).append(row)
    except sqlite3.DatabaseError:
        return {}
    out: "dict[int, dict[str, Any]]" = {}
    for key, claimants in wanted.items():
        parent = parents.get(key)
        if parent is None:
            continue
        facts = _retained_facts_from_rows(
            parent, children_by_block.get(int(parent["id"]), []),
        )
        if facts is None:
            continue
        for block in claimants:
            out[id(block)] = facts
    return out


def _retained_block_facts(conn, block: "Block") -> "dict[str, Any] | None":
    """The frozen parent and child facts for one journal-stamped closed
    block, or None. Single-block entry point onto
    ``_retained_block_facts_many``; the withholding rules are stated
    there and are deliberately stated only once.
    """
    return _retained_block_facts_many(conn, [block]).get(id(block))


def _retained_block_facts_or_none(block: "Block", *,
                                  raise_refusal: bool = False,
                                  ) -> "dict[str, Any] | None":
    """One block detail's retained facts, read through a held stats query.

    A journal-stamped closed block is frozen, so a detail reads its facts
    rather than recomputing them from cache contents that may have grown
    since the close (#399, #751a). ``None`` (compute instead) when the block
    is not frozen or stats.db cannot be opened for the read. Shared by
    `/api/block` and the qualified Claude block detail (#1153), which pass
    ``raise_refusal``: a refused stats.db is raised, since whether the block
    is frozen is then unknown and a recomputed total can differ (#1199).
    """
    try:
        stats = _query_held("stats")
    except Exception as exc:
        if raise_refusal:
            _store_access().raise_if_unread(exc)
        return None
    try:
        return _retained_block_facts(stats, block)
    finally:
        stats.close()


def _build_block_detail(block: "Block",
                        entries: "list[UsageEntry]",
                        *,
                        display_tz: "ZoneInfo | None" = None,
                        frozen_facts: "dict[str, Any] | None" = None) -> "dict[str, Any]":
    """Build the JSON payload for ``GET /api/block/:start_at``.

    Pure function over a single Block plus its constituent entries (already
    filtered to the block's window by the caller). All time-relative state
    (``is_active``, ``burn_rate``, ``projection``) is already encoded on
    the ``Block`` by ``_group_entries_into_blocks``, so this helper takes
    no ``now`` argument.

    Per-entry cumulative samples are computed using ``_calculate_entry_cost``
    so the chart line is the literal cost trajectory the panel sums up.
    The final cumulative MUST equal ``block.cost_usd`` within 1e-9 USD —
    this is the project's standard reconcile tolerance (see CLAUDE.md
    "Reconcile invariants"). An assert enforces it so a future pricing
    drift fails loud rather than silently misaligning the chart.
    """
    # Per-entry cumulative samples (sorted by timestamp).
    sorted_entries = sorted(entries, key=lambda e: e.timestamp)
    samples: list[dict[str, Any]] = []
    # #862 F10: the cumulative samples and the per-model costs are money
    # nodes (former left folds); on the block route (exact money) each is
    # its exact sum rounded once, as the published block's are.
    running = _lib_exact_sum.money_zero()
    per_model_acc: dict[str, Any] = {}
    for e in sorted_entries:
        c = _calculate_entry_cost(
            e.model, e.usage, mode="auto", cost_usd=e.cost_usd,
            request_at=e.timestamp,
        )
        running = _lib_exact_sum.money_add(running, c)
        per_model_acc[e.model] = _lib_exact_sum.money_add(
            per_model_acc.get(e.model, _lib_exact_sum.money_zero()), c)
        samples.append({
            "t":   e.timestamp.astimezone(dt.timezone.utc).isoformat(),
            "cum": _lib_exact_sum.money_value(running),
        })
    running = _lib_exact_sum.money_value(running)
    per_model_cost: dict[str, float] = {
        name: _lib_exact_sum.money_value(acc)
        for name, acc in per_model_acc.items()}

    # Reconcile invariant: per-entry sum equals Block.cost_usd within
    # 1e-9. Off only if pricing-dict drifted between block aggregation
    # and now. Both sides derive in-process from the one entry list the
    # grouping pass assigned to this block, so the invariant holds
    # whether or not the headline below is served from retained facts.
    # Restricting it to the computed path would drop it for the whole
    # journal-stamped closed population — the population #751a most
    # affects — which is why it sits above the split (#769 S2 review
    # P1-2, prior art `367761bf4`).
    assert abs(running - block.cost_usd) < 1e-9, (
        f"_build_block_detail reconcile mismatch: per-entry sum "
        f"{running!r} vs block.cost_usd {block.cost_usd!r}"
    )

    if frozen_facts is None:
        headline = {
            "cost_usd": block.cost_usd,
            "input_tokens": block.input_tokens,
            "output_tokens": block.output_tokens,
            "cache_creation_tokens": block.cache_creation_tokens,
            "cache_read_tokens": block.cache_read_tokens,
            "entries_count": block.entries_count,
        }
        model_breakdowns = [
            {"modelName": name, "cost": cost}
            for name, cost in sorted(
                per_model_cost.items(), key=lambda kv: -kv[1],
            )
        ]
    else:
        # The frozen path renders retained facts, so the per-entry sum is
        # NOT expected to equal them — the cache may have grown since the
        # close, and that growth is exactly what a frozen block ignores.
        # The retained set's own internal invariant (children sum to their
        # parent) is checked in `_retained_block_facts`, which withholds
        # the facts rather than raising here: a live read route must not
        # return a 500 because two stored tables disagree.
        headline = {
            key: frozen_facts[key] for key in (
                "cost_usd", "input_tokens", "output_tokens",
                "cache_creation_tokens", "cache_read_tokens",
                "entries_count",
            )
        }
        model_breakdowns = list(frozen_facts["model_breakdowns"])

    models = _model_breakdowns_to_models(
        model_breakdowns, headline["cost_usd"],
    )

    # Cache-hit %: cache_read / (input + cache_creation + cache_read) * 100.
    # Same denominator as the canonical _compute_cache_hit_percent helper —
    # cache_creation contributes to the input-side token count and must be
    # in the divisor or the ratio inflates toward 100% on heavy-cache blocks.
    denom = (headline["input_tokens"]
             + headline["cache_creation_tokens"]
             + headline["cache_read_tokens"])
    cache_hit_pct = (
        (headline["cache_read_tokens"] / denom) * 100.0 if denom > 0 else None
    )

    # Active blocks expose burn_rate / projection in snake_case (the Block
    # dataclass uses camelCase for legacy parity with ccusage CLI JSON).
    burn_rate_out: dict[str, float] | None = None
    projection_out: dict[str, Any] | None = None
    if block.burn_rate is not None:
        burn_rate_out = {
            "tokens_per_minute": block.burn_rate["tokensPerMinute"],
            "cost_per_hour":     block.burn_rate["costPerHour"],
        }
    if block.projection is not None:
        projection_out = {
            "total_tokens":      block.projection["totalTokens"],
            "total_cost_usd":    block.projection["totalCost"],
            "remaining_minutes": block.projection["remainingMinutes"],
        }

    return {
        "start_at":      block.start_time.astimezone(dt.timezone.utc).isoformat(),
        "end_at":        block.end_time.astimezone(dt.timezone.utc).isoformat(),
        "actual_end_at": (block.actual_end_time.astimezone(dt.timezone.utc).isoformat()
                          if block.actual_end_time else None),
        "anchor":   block.anchor,
        "is_active": bool(block.is_active and block.entries_count > 0),
        # ``label`` rounds the shown start to the nearest 10-min boundary
        # (reset-jitter normalization); ``start_at`` / ``end_at`` above stay
        # exact — they echo the canonical interval and the lookup matches
        # ``start_at`` by exact equality (issue #76).
        "label":    format_display_dt(
            _round_to_ten_minutes(block.start_time),
            display_tz, fmt="%H:%M %b %d", suffix=True,
        ),

        "entries_count": headline["entries_count"],
        "cost_usd":      headline["cost_usd"],
        "total_tokens":  (headline["input_tokens"]
                          + headline["output_tokens"]
                          + headline["cache_creation_tokens"]
                          + headline["cache_read_tokens"]),
        "input_tokens":  headline["input_tokens"],
        "output_tokens": headline["output_tokens"],
        "cache_creation_tokens": headline["cache_creation_tokens"],
        "cache_read_tokens":     headline["cache_read_tokens"],
        "cache_hit_pct":         cache_hit_pct,
        # Which body of evidence the numbers above came from. A frozen
        # closed block reports its retained facts; everything else is
        # computed from the entries this block owns.
        "facts_source":  "computed" if frozen_facts is None else "retained",
        # #876: what the retained cost covers, and the block's last usage
        # reading. Null on a computed block.
        "cost_basis":       (frozen_facts or {}).get("cost_basis"),
        "last_observed_at": (frozen_facts or {}).get("last_observed_at"),

        "models":     models,
        "burn_rate":  burn_rate_out,
        "projection": projection_out,
        "samples":    samples,
    }


def _dashboard_build_blocks_view(conn: "sqlite3.Connection",
                                  now_utc: "dt.datetime",
                                  *,
                                  week_start_at: "dt.datetime",
                                  week_end_at: "dt.datetime",
                                  skip_sync: bool = False,
                                  display_tz: "ZoneInfo | None" = None):
    """Build a ``BlocksView`` for the dashboard Blocks panel window
    ``[week_start_at, week_end_at)`` (issue #56).

    Two-layer composition (mirrors `_dashboard_build_daily_panel`'s
    pattern):

    1. ``build_blocks_view`` (in ``bin/_lib_view_models.py``) is the
       data plane — `_group_entries_into_blocks` plus per-block model
       enrichment plus totals derivation.
    2. This function is the presentation adapter — owns the
       recorded-windows-widening trick (loads reset windows from
       ``[start - BLOCK_DURATION, end + BLOCK_DURATION]`` so a recorded
       reset just outside the visible window can still anchor blocks
       inside it) and the post-group block-overlap filter.

    #620 S1 D8: the entry set is grouped into native blocks FIRST and the
    week filter is then applied to whole blocks, retaining every block whose
    interval overlaps ``[week_start_at, week_end_at)`` with its full native
    totals. It used to filter ENTRIES to the week before grouping, so a
    block straddling a week boundary was folded from only the part of itself
    that fell inside the week — while ``/api/block/<iso>`` fetches the
    block's own native window and applies no week clip, so the panel and its
    own drilldown reported different totals for the same ``start_at`` and
    the panel's was permanently short. Selecting a block that overlaps the
    week is the deliberate part of the contract and stays; clipping a
    selected block's contents was the defect.

    The fetch already read one block duration on each side, so this needs no
    additional query.

    Returning the full ``BlocksView`` (rows + totals) lets the sync
    thread populate ``DataSnapshot.blocks_total_cost_usd`` /
    ``blocks_total_tokens`` for the envelope without a second pass.
    """
    # Widen the entry window slightly so a recorded-reset window straddling
    # the boundary still picks up its entries.
    fetch_start = week_start_at - BLOCK_DURATION
    fetch_end = week_end_at + BLOCK_DURATION
    recorded_windows, block_start_overrides, canonical_intervals = (
        _load_recorded_five_hour_windows(fetch_start, fetch_end)
    )
    # #862 T9: a build with a matching Claude cut groups the blocks from the
    # projections (`_rm_blocks`); otherwise the entries are fetched.
    projected = _rm_blocks(
        now_utc, fetch_start=fetch_start, fetch_end=fetch_end,
        recorded_windows=recorded_windows,
        block_start_overrides=block_start_overrides,
        canonical_intervals=canonical_intervals)
    if projected is _rm_query().MISS:
        entries = get_entries(fetch_start, fetch_end, skip_sync=skip_sync)
        precomputed = {}
    else:
        entries = ()
        precomputed = {"blocks": projected[0], "model_costs": projected[1]}
    c = _cctally()
    view = c.build_blocks_view(
        entries,
        now_utc=now_utc,
        recorded_windows=recorded_windows,
        block_start_overrides=block_start_overrides,
        canonical_intervals=canonical_intervals,
        range_start=week_start_at,
        range_end=week_end_at,
        display_tz=display_tz,
        mode="auto",
        **precomputed,
    )
    # #1168: a detail opened from these rows regroups with these anchors, so
    # they stay with the rows.
    view = dataclasses.replace(view, recorded_anchors=pack_recorded_anchors(
        recorded_windows, block_start_overrides, canonical_intervals))
    view = _blocks_view_with_retained_facts(conn, view)
    return _blocks_view_overlapping_week(
        view, week_start_at=week_start_at, week_end_at=week_end_at,
    )


#: A projection slot is 15 minutes; a heuristic block starts on an hour.
_RM_SLOT_US = 900 * 1_000_000


def _rm_blocks(now_utc, *, fetch_start, fetch_end, recorded_windows,
               block_start_overrides, canonical_intervals, conn=None):
    """#862 T9: the Blocks panel's grouped blocks and per-block model costs
    from the build's matching Claude cut, or ``MISS``.

    Ownership is ``_lib_blocks``' own (#751a): ``owned_intervals`` evaluates
    ``resolve_owning_window`` once per elementary interval between window
    bounds, so each recorded window's owned region is one key and the
    leftover region is split at every 15-minute slot. A heuristic block
    starts at the hour of its first leftover entry and spans whole hours,
    so it never splits a slot: grouping one pseudo-entry at each key's
    first and last ``(ts_us, id)`` witness through
    ``_group_entries_into_blocks`` reproduces the cold grouping, clamps and
    gap rows exactly. Each block's aggregates are then the exact union of
    its keys' totals: tokens and counts as integers, ``models`` the sorted
    raw-model set (``<synthetic>`` included, as the cold fold keeps it),
    ``actual_end_time`` the last witness. Census rows 6-7 (spec 4.2 item
    1): a block's cost and each model's cost are exact sums rounded once."""
    import types
    import _lib_blocks
    rmq = _rm_query()

    def read(cut):
        windows = _lib_blocks.recorded_owned_windows(
            recorded_windows, block_start_overrides, canonical_intervals)

        def owner(ts):
            window = _lib_blocks.resolve_owning_window(ts, windows)
            return ("leftover",) if window is None else ("recorded",
                                                         window.key)

        coarse = rmq.owned_intervals(
            [(("recorded", w.key), w.start, w.reset) for w in windows],
            owner, lo=fetch_start, hi=fetch_end)
        pieces = []
        for piece in coarse:
            if piece.key[0] == "recorded":
                pieces.append(piece)
                continue
            cut_at = piece.start_us
            while cut_at < piece.end_us:
                nxt = min(piece.end_us,
                          (cut_at // _RM_SLOT_US + 1) * _RM_SLOT_US)
                pieces.append(piece._replace(
                    key=("leftover", cut_at), start_us=cut_at, end_us=nxt))
                cut_at = nxt
        nodes = rmq.claude_intervals(cut, pieces, group="model",
                                     skip_synthetic=False, conn=conn)
        pseudo = []
        for key, node in nodes.items():
            if not node.count:
                continue
            for witness in dict.fromkeys((node.first, node.last)):
                pseudo.append(types.SimpleNamespace(
                    timestamp=rmq.rm.ts_from_us(witness[0]), model="",
                    usage={}, cost_usd=0.0, rm_key=key))
        membership: dict = {}
        grouped = _lib_blocks._group_entries_into_blocks(
            pseudo, mode="auto", recorded_windows=recorded_windows,
            block_start_overrides=block_start_overrides,
            canonical_intervals=canonical_intervals, now=now_utc,
            _entry_membership=membership)
        blocks = []
        model_costs: dict = {}
        for block in grouped:
            if block.is_gap:
                blocks.append(block)
                continue
            keys = dict.fromkeys(e.rm_key for e in membership[id(block)])
            total = rmq.merge_totals(nodes[k].totals for k in keys)
            per_model: dict = {}
            for k in keys:
                for model, totals in nodes[k].models:
                    per_model.setdefault(model, []).append(totals)
            merged = sorted(
                ((model, rmq.merge_totals(group))
                 for model, group in per_model.items()),
                key=lambda kv: (kv[1].first, kv[0]))
            cost = total.cost("auto", "ieee")
            burn_rate, projection = _lib_blocks.block_burn_and_projection(
                total.total_tokens, cost, block.start_time, block.end_time,
                now_utc)
            rebuilt = dataclasses.replace(
                block,
                actual_end_time=rmq.rm.ts_from_us(total.last[0]),
                entries_count=total.count,
                input_tokens=total.token("input"),
                output_tokens=total.token("output"),
                cache_creation_tokens=total.token("cache_create"),
                cache_read_tokens=total.token("cache_read"),
                total_tokens=total.total_tokens,
                cost_usd=cost,
                models=sorted(per_model),
                burn_rate=burn_rate,
                projection=projection,
            )
            model_costs[id(rebuilt)] = [
                (model, t.cost("auto", "ieee")) for model, t in merged]
            blocks.append(rebuilt)
        return blocks, model_costs
    return rmq.read_through("claude", read)


def _blocks_view_with_retained_facts(conn, view):
    """Serve each journal-stamped CLOSED block from the facts retained at
    its close, rather than from cache contents that have moved on.

    Spec line 174 binds readers, plural: `/api/block` was named because
    it was the reader that recomputed, not because it is the only reader
    the requirement binds. The Blocks panel behind that route recomputed
    too, so clicking a row changed the number — on an install written
    before #751a because the retained figure is the double-counted one,
    and on any install because the retained figure stops at the block's
    last observation while a recompute runs to the reset (#769 S2 review
    P2-2).

    Applied here in the dashboard adapter rather than in
    ``build_blocks_view``: that builder is shared with ``cctally
    blocks``, which is a ccusage drop-in computing from JSONL and has no
    stats connection to read. `cctally five-hour-blocks` already renders
    the same materialized ``total_cost_usd``, so this brings the panel
    into agreement with it rather than away from it.

    Applied BEFORE ``_blocks_view_overlapping_week``, which re-derives
    the footer totals from the retained blocks, so rows, ``aggregated``
    and totals all move together.
    """
    if conn is None:
        return view
    blocks = list(view.aggregated)
    facts_by_block = _retained_block_facts_many(conn, blocks)
    if not facts_by_block:
        return view
    rows_by_start = {r.start_at: r for r in view.rows}
    for index, block in enumerate(blocks):
        facts = facts_by_block.get(id(block))
        if facts is None:
            continue
        tokens = (facts["input_tokens"] + facts["output_tokens"]
                  + facts["cache_creation_tokens"]
                  + facts["cache_read_tokens"])
        blocks[index] = dataclasses.replace(
            block,
            entries_count=facts["entries_count"],
            input_tokens=facts["input_tokens"],
            output_tokens=facts["output_tokens"],
            cache_creation_tokens=facts["cache_creation_tokens"],
            cache_read_tokens=facts["cache_read_tokens"],
            total_tokens=tokens,
            cost_usd=facts["cost_usd"],
            models=[mb["modelName"] for mb in facts["model_breakdowns"]],
        )
        iso = block.start_time.astimezone(dt.timezone.utc).isoformat()
        row = rows_by_start.get(iso)
        if row is not None:
            rows_by_start[iso] = dataclasses.replace(
                row,
                cost_usd=facts["cost_usd"],
                models=_model_breakdowns_to_models(
                    facts["model_breakdowns"], facts["cost_usd"],
                ),
                facts_source="retained",
                cost_basis=facts["cost_basis"],
                last_observed_at=facts["last_observed_at"],
            )
    return dataclasses.replace(
        view,
        rows=tuple(rows_by_start[r.start_at] for r in view.rows),
        aggregated=tuple(blocks),
    )


def _blocks_view_overlapping_week(view, *, week_start_at, week_end_at):
    """Retain only the blocks whose interval overlaps
    ``[week_start_at, week_end_at)``, keeping each retained block's FULL
    native totals (#620 S1 D8).

    Overlap is the standard half-open test ``start < week_end and end >
    week_start``: a block that merely touches a bound (its end exactly at
    ``week_start_at``, or its start exactly at ``week_end_at``) shares no
    instant with the week and is not retained.

    Totals are re-derived from the retained non-gap blocks so the React
    panel's ``footer total == sum(visible rows)`` invariant still holds, and
    ``aggregated`` is filtered in lockstep so no consumer can read a block
    set that disagrees with ``rows``.
    """
    kept_blocks = []
    total_cost = _lib_exact_sum.money_zero()
    total_tokens = 0
    kept_starts = set()
    for b in view.aggregated:
        start = getattr(b, "start_time", None)
        end = getattr(b, "end_time", None)
        if start is None or end is None:
            # API-anchored views carry dicts, not Blocks. This adapter only
            # ever sees the heuristic path, but degrade by retaining rather
            # than silently dropping a shape we cannot classify.
            kept_blocks.append(b)
            continue
        if not (start < week_end_at and end > week_start_at):
            continue
        kept_blocks.append(b)
        if getattr(b, "is_gap", False):
            continue
        # Plain `+=` rather than `stable_sum`, deliberately: this mirrors
        # `build_blocks_view`'s own accumulation (`bin/_lib_view_models.py`),
        # and this function exists to publish the SAME totals that view
        # publishes. A different fold here could disagree with it in the last
        # ULP, which is the divergence the function was written to remove.
        total_cost = _lib_exact_sum.money_add(total_cost, b.cost_usd)
        total_tokens += b.total_tokens
        kept_starts.add(start.astimezone(dt.timezone.utc).isoformat())
    rows = tuple(r for r in view.rows if r.start_at in kept_starts)
    return dataclasses.replace(
        view,
        rows=rows,
        aggregated=tuple(kept_blocks),
        total_cost_usd=_lib_exact_sum.money_value(total_cost),
        total_tokens=total_tokens,
    )


def _dashboard_build_blocks_panel(conn: "sqlite3.Connection",
                                   now_utc: "dt.datetime",
                                   *,
                                   week_start_at: "dt.datetime",
                                   week_end_at: "dt.datetime",
                                   skip_sync: bool = False,
                                   display_tz: "ZoneInfo | None" = None) -> "list[BlocksPanelRow]":
    """Activity blocks (`is_gap=False`) inside ``[week_start_at, week_end_at)``,
    newest-first.

    Thin presentation shim over ``_dashboard_build_blocks_view`` —
    returns just ``view.rows`` so existing call sites (sync thread,
    share-data override resolver, monkeypatch surfaces) keep their
    ``list[BlocksPanelRow]`` contract.
    """
    view = _dashboard_build_blocks_view(
        conn, now_utc,
        week_start_at=week_start_at,
        week_end_at=week_end_at,
        skip_sync=skip_sync,
        display_tz=display_tz,
    )
    return list(view.rows)


def _group_a_daily_buckets(now_utc, *, n, display_tz):
    """Assemble the daily panel's per-day ``BucketUsage`` list via the #268
    Group A cache, or ``None`` to signal the caller should take the
    from-scratch wide-fetch path (spec §5.1).

    Returns a tuple of ``BucketUsage`` in ascending date order (matching
    ``_aggregate_daily``'s sorted output), so ``build_daily_view`` consumes
    it as ``aggregated_override`` with no reorder. Each recompute fetches a
    ±1-day-padded window and filters ``_aggregate_daily`` to the target date,
    so the day boundary follows ``display_tz`` exactly (DST-safe) and the
    per-bucket first-seen model order reproduces the wide pass byte-for-byte.
    ``None`` is returned when the cache path is disabled or the cache DB is
    unavailable — the builder then does the original wide aggregation.
    """
    if not _GROUP_A_CACHE_ENABLED:
        return None
    try:
        cache_conn = open_cache_query_counted()
    except Exception:
        return None
    try:
        # The from-scratch path fetches exactly [range_start, now_utc]; the
        # per-day fetches below clamp to the SAME window so the current day's
        # bucket never picks up an entry after now_utc (and nothing outside
        # the wide window leaks in) — byte-identical to the wide fetch.
        range_start = now_utc - dt.timedelta(days=n + 1)
        today_local = (
            now_utc.astimezone(display_tz) if display_tz is not None
            # internal fallback: host-local intentional
            else now_utc.astimezone()
        ).date()
        # Contiguous n-day window, oldest → newest (ascending, so the
        # assembled list matches _aggregate_daily's sorted-key order).
        labels = [
            (today_local - dt.timedelta(days=i)).isoformat()
            for i in range(n - 1, -1, -1)
        ]
        current_label = today_local.isoformat()
        tz_sig = display_tz.key if display_tz is not None else "local"

        def _fetch(label):
            d = dt.date.fromisoformat(label)
            base = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
            # ±1 day of slack fully covers the display-tz day for any tz
            # offset; the aggregate filter below selects exactly the label's
            # entries, so over-fetch is harmless and DST-robust. Clamp to the
            # wide [range_start, now_utc] window for exact parity.
            lo = max(base - dt.timedelta(days=1), range_start)
            hi = min(base + dt.timedelta(days=2), now_utc)
            if hi <= lo:
                return []
            return iter_entries(cache_conn, lo, hi)

        def _agg_one(label, entries):
            for b in _aggregate_daily(entries, tz=display_tz):
                if b.bucket == label:
                    return b
            return None

        def _end_of(label):
            d = dt.date.fromisoformat(label)
            # Over-estimate the day's UTC end (true end ≤ (d+1) 12:00 UTC for
            # any tz); over-marking dirty is safe, under-marking is not.
            return (
                dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
                + dt.timedelta(days=2)
            )

        # #271: current-bucket accumulator inputs. `_membership` IS
        # `_aggregate_daily`'s own key (display-tz `%Y-%m-%d`), so the id-bounded
        # fetch keeps exactly the entries the full pass assigns to the current
        # day, byte-identically. `_all_fetch`/`_delta_fetch` reuse `_fetch`'s
        # ±1-day-padded window (clamped to now_utc) via the `(id, UsageEntry)`
        # delta sibling.
        def _membership(e):
            local = (
                e.timestamp.astimezone(display_tz) if display_tz is not None
                # internal fallback: host-local intentional
                else e.timestamp.astimezone()
            )
            return local.strftime("%Y-%m-%d") == current_label

        def _current_window(label):
            d = dt.date.fromisoformat(label)
            base = dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
            lo = max(base - dt.timedelta(days=1), range_start)
            hi = min(base + dt.timedelta(days=2), now_utc)
            return lo, hi

        def _all_fetch(label):
            lo, hi = _current_window(label)
            return [] if hi <= lo else iter_entries_with_id(cache_conn, lo, hi)

        def _delta_fetch(label, after_seq, after_ts):
            lo, hi = _current_window(label)
            return [] if hi <= lo else iter_entries_with_id(
                cache_conn, lo, hi, after_seq=after_seq, after_ts=after_ts)

        _RM_COLD_CACHES_DROPPED.discard("group_a")  # #862 T11
        buckets = build_cached_group_a(
            "daily",
            cache_conn=cache_conn,
            all_bucket_labels=labels,
            current_label=current_label,
            bucket_end_of=_end_of,
            fetch_bucket_entries=_fetch,
            aggregate_one=_agg_one,
            extra_signature=("daily", tz_sig),
            use_current_accumulator=True,
            now_utc=now_utc,
            current_all_fetch=_all_fetch,
            current_delta_fetch=_delta_fetch,
            membership_of=_membership,
        )
        return tuple(buckets)
    finally:
        cache_conn.close()


def materialise_daily_calendar(
    view_rows,
    *,
    now_utc: "dt.datetime",
    n: int = 30,
    display_tz: "ZoneInfo | None" = None,
) -> "list[DailyPanelRow]":
    """Materialize the contiguous ``n``-day calendar. Pure, no I/O.

    ``view_rows`` is ``build_daily_view``'s gap-free newest-first row sequence,
    which carries the data-plane fields and leaves ``label`` and
    ``intensity_bucket`` at dataclass defaults (spec §4.4). This adapter
    overlays those rows onto the calendar window, adds a zero-cost row for
    every gap day so the heatmap shows a faded cell, and fills the two
    presentation-only fields.

    #556 S2 §6.3a extracted this from ``_dashboard_build_daily_panel``, which
    opens its own connection through Group A or ``get_entries`` and cannot be
    called from the pinned source-bundle fold. Unlike that function, this one
    emits a COMPLETE shape for an empty provider rather than nothing: under All
    an empty provider is a zero leg, and a zero leg still has a shape, so the
    client never needs a second source for the calendar it renders.
    """
    rows_by_date = {r.date: r for r in (view_rows or ())}
    today_local = (
        now_utc.astimezone(display_tz) if display_tz is not None
        # internal fallback: host-local intentional
        else now_utc.astimezone()
    ).date()

    rows: list[DailyPanelRow] = []
    for i in range(n):
        d = today_local - dt.timedelta(days=i)
        date_str = d.isoformat()
        existing = rows_by_date.get(date_str)
        if existing is not None:
            # Use the view-model row but fill the presentation-only
            # ``label`` (intensity_bucket is set by
            # ``_compute_intensity_buckets`` below).
            rows.append(dataclasses.replace(existing, label=date_str[5:]))
        else:
            # Zero-cost gap day: tokens default to 0, cache_hit_pct to None
            # (avoids /0 and signals 'no data' cleanly to the modal tile).
            rows.append(DailyPanelRow(
                date=date_str,
                label=date_str[5:],
                cost_usd=0.0,
                is_today=(d == today_local),
                intensity_bucket=0,
                models=[],
            ))

    _compute_intensity_buckets(rows)
    return rows


def daily_panel_row_to_wire(row: "DailyPanelRow") -> dict:
    """One wire shape for a daily row, whichever sibling published it.

    ``snapshot_to_envelope``'s ``_daily_row_to_dict`` delegates here, so the
    All-only ``periods.daily_aggregate.rows`` sibling and the legacy
    ``periods.daily.rows`` cannot drift into two shapes the client would have
    to tell apart.
    """
    return {
        "date":             row.date,
        "label":            row.label,
        "cost_usd":         row.cost_usd,
        "is_today":         row.is_today,
        "intensity_bucket": row.intensity_bucket,
        "models":           list(row.models),
        # ---- v2.3 additions ----
        "input_tokens":          row.input_tokens,
        "output_tokens":         row.output_tokens,
        "cache_creation_tokens": row.cache_creation_tokens,
        "cache_read_tokens":     row.cache_read_tokens,
        "total_tokens":          row.total_tokens,
        "cache_hit_pct":         row.cache_hit_pct,
    }


def _dashboard_build_daily_panel(conn: "sqlite3.Connection",
                                  now_utc: "dt.datetime",
                                  *,
                                  n: int = 30,
                                  skip_sync: bool = False,
                                  use_group_a_cache: bool = False,
                                  display_tz: "ZoneInfo | None" = None) -> "list[DailyPanelRow]":
    """Latest n display-tz dates as DailyPanelRow, newest-first.

    Two-layer composition (spec §4.4, §6.1):

    1. ``build_daily_view`` (in ``bin/_lib_view_models.py``) is the
       data plane — gap-free rows + totals derived from the
       aggregator output.
    2. This function is the presentation adapter — materializes the
       contiguous N-day calendar window (gap days as zero-cost rows
       so the heatmap shows them as faded cells), fills the
       presentation-only ``label`` (``MM-DD``) and
       ``intensity_bucket`` (quintile via
       ``_compute_intensity_buckets``) fields.

    Bucketing and the ``is_today`` reference both follow
    ``display_tz`` so users on a non-host display zone see days
    grouped consistently with the rest of the UI.

    Sync-thread totals: the caller sums over the materialized rows
    this function returns and stashes the result on
    ``DataSnapshot.daily_total_cost_usd`` / ``daily_total_tokens`` for
    the envelope adapter. Sum-over-visible-rows preserves the
    structural-equality invariant the dashboard footer reads
    (`total === rows.reduce(...)`); gap days carry ``cost_usd=0.0`` /
    ``total_tokens=0`` so the sum stays gap-free semantically. Doing
    it at the sync-thread site keeps this function's return type
    stable (preserving the dashboard / TUI / test fixture monkeypatch
    surface that consumes a plain ``list[DailyPanelRow]``).
    """
    # Wide trailing window — n days of slack on either side keeps it
    # forgiving of tz boundary issues.
    range_start = now_utc - dt.timedelta(days=n + 1)
    range_end = now_utc

    # #268 Group A cache: assemble the per-day BucketUsage list through the
    # module-level cache (recompute only the current + watermark-dirty days;
    # serve immutable past days from memory) and hand it to build_daily_view
    # as ``aggregated_override`` so every downstream derivation stays
    # single-sourced. Gated on ``use_group_a_cache`` — set ONLY by the
    # sync-thread rebuild (``_tui_build_snapshot``), which runs on a
    # process-consistent ``now``. NOT gated on ``skip_sync``: the
    # share-period-override path (``_share_apply_period_override``) also runs
    # ``skip_sync=True`` but on an HTTP handler thread with a shifted (PAST)
    # ``now_override`` — routing it through the shared module cache would clamp
    # the now_override-current bucket to a partial aggregate and cache it under
    # a real PAST-period label, truncating the live dashboard's past day (and
    # would mutate the module cache unlocked, off the sync thread). So every
    # non-sync-thread caller (default ``use_group_a_cache=False``) takes the
    # original from-scratch wide fetch. Also falls back when the cache is
    # disabled (parity tests) or the cache DB can't be opened.
    # #862 T9: a build's matching cut serves the buckets from the
    # projections; without one, Group A as before. #862 T12 (§5.8): a share
    # period override's route cut serves them the same way, at its instant.
    aggregated_override = None
    projected = _rm_daily_buckets(now_utc, n=n, display_tz=display_tz)
    if projected is not _rm_query().MISS:
        aggregated_override = projected
    elif use_group_a_cache:
        aggregated_override = _group_a_daily_buckets(now_utc, n=n,
                                                     display_tz=display_tz)

    c = _cctally()
    if aggregated_override is None:
        entries = get_entries(range_start, range_end, skip_sync=skip_sync)
        view = c.build_daily_view(entries, now_utc=now_utc,
                                  display_tz=display_tz)
    else:
        view = c.build_daily_view((), now_utc=now_utc,
                                  display_tz=display_tz,
                                  aggregated_override=aggregated_override)
    if not view.rows:
        return []

    # Materialize the contiguous N-day window. #556 S2 §6.3a extracted the
    # block below into ``materialise_daily_calendar`` so the All-only Claude
    # daily leg can reach it without this function's I/O; the Claude tab's
    # behaviour is unchanged, including the empty-provider early return above.
    return materialise_daily_calendar(
        view.rows, now_utc=now_utc, n=n, display_tz=display_tz,
    )


# --- Projects panel / modal (spec 2026-05-19-projects-panel-design.md) ------
#
# Per-tick projects envelope builder. Runs on the sync thread that
# populates ``DataSnapshot``; the dashboard's pure ``snapshot_to_envelope``
# reads it back unchanged and assigns to ``envelope["projects"]`` so the
# serializer stays DB-free.
#
# See spec §5.2 (envelope shape), §6.2 (signatures), §6.4 (memoization),
# §9.2 (R-PROJ1..R-PROJ5 reconcile invariants).
#
# Identity:
#   - ``key``         = disambiguated ``ProjectKey.display_key`` via
#                       ``_lib_render._project_disambiguate_labels``.
#                       Stable within a single envelope (a `foo` collision
#                       resolves to `foo (parent_dir)`).
#   - ``bucket_path`` = canonical equality key (``ProjectKey.bucket_path``)
#                       — the absolute on-disk path. Privacy-sensitive;
#                       _lib_share.render()/compose() prepare it away on
#                       the share path.

# Per-tick memo (spec §6.4 + memory: *Pre-probe before sync_cache*).
# Keyed on (max(session_entries.id), current_week.week_start_at,
# weeks_back); single entry, in-process only. Bounded per-tick cost on
# large caches: subsequent calls within the same sync tick hit the
# memo and skip the aggregation walk.
_PROJECTS_ENV_MEMO: dict = {"key": None, "value": None}


def _projects_reset_memo() -> None:
    """Clear the projects envelope memo. Used by unit tests that want to
    measure the inner aggregation cost in isolation."""
    _PROJECTS_ENV_MEMO["key"] = None
    _PROJECTS_ENV_MEMO["value"] = None


def _projects_week_start_monday_utc(ts: "dt.datetime") -> "dt.datetime":
    """Anchor ``ts`` to its containing ISO-Monday 00:00 UTC subscription
    week start. Fallback shape used when no snapshot anchor is available
    — mirrors ``cmd_project``'s Monday fallback (bin/cctally:4711)."""
    base = ts.astimezone(dt.timezone.utc)
    return (base - dt.timedelta(days=base.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )


class _ProjectsWeekGrid:
    """The ordered half-open subscription intervals the Projects panel
    attributes cost into (#620 S1 D1).

    ``_projects_week_start_monday_utc`` above is the fallback used when no
    snapshot anchor is available; this is what replaces it when one IS
    available. Intervals come from ``_compute_subscription_weeks``, the same
    kernel ``cmd_project`` buckets by, so the panel and the CLI describe one
    set of weeks rather than two.

    Intervals are half-open ``[start, end)`` and are NOT assumed to be seven
    days long: Anthropic's reset day drifts, and a drifted cycle produces a
    genuinely short week. ``end_for`` therefore returns the interval's own
    end, never ``start + 7d``.
    """

    __slots__ = ("starts", "ends", "_end_by_start", "_start_by_date",
                 "_segment_by_start", "segments")

    def __init__(self, bounds: "list[tuple[dt.datetime, dt.datetime]]",
                 segments=None):
        ordered = sorted(bounds, key=lambda b: b[0])
        self.starts = [b[0] for b in ordered]
        self.ends = [b[1] for b in ordered]
        self._end_by_start = {s: e for s, e in ordered}
        # #750 S4 §2.3: the grid keeps the emitted `SubWeek` beside each
        # interval instead of being handed bare `(start, end)` tuples, so the
        # segment's own identity survives into the percentage read. Flattening
        # it away is what left the panel unable to tell two cycles of one
        # credited week apart (#737).
        self.segments = list(segments or ())
        self._segment_by_start = {}
        for sw in self.segments:
            try:
                key = parse_iso_datetime(
                    sw.start_ts, "projects segment.start_ts",
                ).astimezone(dt.timezone.utc)
            except (TypeError, ValueError):
                continue
            self._segment_by_start[key] = sw
        # `weekly_usage_snapshots.week_start_date` is the date-only lookup
        # key a legacy row carries when it has no `week_start_at`. A date that
        # resolves to MORE THAN ONE interval is genuinely ambiguous — both
        # cycles of a credited week share it — so it resolves to nothing
        # rather than to a guess (#737). `tests/test_620_projects_unresolvable
        # _week.py` already requires an unresolvable week to contribute
        # nothing rather than be attributed somewhere.
        self._start_by_date = {}
        _ambiguous: set = set()
        for s in self.starts:
            if s.date() in self._start_by_date:
                _ambiguous.add(s.date())
            self._start_by_date[s.date()] = s
        for day in _ambiguous:
            self._start_by_date.pop(day, None)

    def segment_for(self, start: "dt.datetime"):
        """The emitted `SubWeek` whose start is ``start``, or None."""
        return self._segment_by_start.get(start)

    def segments_for_week(self, start_date):
        """Every segment of the WEEK whose shared `start_date` is given.

        `start_date` is the join key into
        `weekly_usage_snapshots.week_start_date`, which epic invariant 3
        keeps identical across a credited week's cycles. It identifies the
        week; `segment_key` identifies the cycle.
        """
        return [sw for sw in self.segments if sw.start_date == start_date]

    def __bool__(self) -> bool:
        return bool(self.starts)

    def week_for(self, ts: "dt.datetime") -> "dt.datetime | None":
        """The start of the interval containing ``ts``, or None when ``ts``
        falls outside every interval.

        First-match-wins on the reset-day-drift overlap the clamp can leave
        behind — the same walk-back `cmd_project._week_start_for` performs,
        so an entry near a drifted boundary lands in the same week on both
        surfaces.
        """
        ts_utc = ts.astimezone(dt.timezone.utc)
        idx = bisect.bisect_right(self.starts, ts_utc) - 1
        if idx < 0:
            return None
        while idx > 0 and self.starts[idx - 1] <= ts_utc < self.ends[idx - 1]:
            idx -= 1
        if self.starts[idx] <= ts_utc < self.ends[idx]:
            return self.starts[idx]
        return None

    def start_for_date(self, day: "dt.date") -> "dt.datetime | None":
        """The interval start whose own date is ``day``, for a legacy
        snapshot row that carries ``week_start_date`` but no
        ``week_start_at``.

        ``None`` when ``day`` resolves to more than one interval. That is a
        credited week, whose cycles share the date, and picking the later one
        would attribute a whole week's spend to whichever cycle happened to
        sort last (#750 S4 §2.3 / #737)."""
        return self._start_by_date.get(day)

    def end_for(self, start: "dt.datetime") -> "dt.datetime":
        """The interval's real end. Falls back to ``start + 7d`` only for a
        start this grid does not know, which the padding below produces."""
        return self._end_by_start.get(start, start + dt.timedelta(days=7))

    def window_ending_at(
        self, cw_start: "dt.datetime", weeks_back: int,
    ) -> "list[tuple[dt.datetime, dt.datetime]]":
        """The last ``weeks_back`` intervals up to and including the one
        starting at ``cw_start``, oldest first.

        When the grid holds fewer than ``weeks_back`` intervals at or before
        ``cw_start``, the head is padded backwards in seven-day steps. The
        padding is a genuine no-anchor tail — history older than any snapshot
        — so the seven-day assumption is the right one there.

        The walk itself lives in ``_lib_subscription_weeks`` because
        ``cmd_project`` performs the same one; a copy here is how the two
        surfaces drifted apart in the first place.
        """
        return _cctally().subscription_window_ending_at(
            list(zip(self.starts, self.ends)), cw_start, weeks_back,
        )


def _projects_week_grid(
    conn: "sqlite3.Connection",
    *,
    anchor_utc: "dt.datetime",
    weeks_back: int,
    account_key: "str | None" = None,
    anchor_rows=None,
) -> "_ProjectsWeekGrid | None":
    """Build the panel's subscription-week grid, or None when no snapshot
    row carries an anchor.

    Returning None is the deliberate no-anchor path: the caller then keeps
    ``_projects_week_start_monday_utc`` throughout, which is what that
    function was written for and what every anchorless fixture already
    exercises byte-identically.

    Cost: a presence probe that stops at the first anchored row, one
    grouped read of ``weekly_usage_snapshots`` plus the reset-event
    join `_compute_subscription_weeks` already performs. It adds no walk over
    ``session_entries`` and nothing per entry, so this does not re-open the
    per-tick rescan #583 owns.
    """
    acct_pred = "" if account_key is None else " AND account_key = ?"
    acct_params: tuple = () if account_key is None else (account_key,)
    read_anchors = (_subscription_anchor_rows if anchor_rows is None
                    else anchor_rows.rows)
    # #1218: one read unit for the rows, and none across the week arithmetic.
    with _store_access().read_group(conn):
        # #862 F3: a presence probe, bounded by its answer rather than by the
        # retained status-line history (it runs on every envelope memo miss).
        try:
            row = conn.execute(
                "SELECT 1 FROM weekly_usage_snapshots "
                "WHERE week_start_at IS NOT NULL "
                "  AND week_end_at IS NOT NULL "
                "  AND week_start_date IS NOT NULL"
                f"{acct_pred} LIMIT 1",
                acct_params,
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if not row:
            return None
        try:
            evidence = WeekEvidence(
                read_anchors(conn, account_key),
                _subweek_reset_event_rows(conn, account_key))
        except Exception:
            # The same fallback as a malformed anchor, below.
            return None

    # A generous provisional range, defined once in `_lib_subscription_weeks`
    # because `cmd_project` needs the identical range: the extrapolation
    # anchor `_compute_subscription_weeks` picks is relative to `range_start`,
    # so two callers asking the same question over different ranges can be
    # handed differently-phased intervals for the same history.
    range_start, range_end = _cctally().subscription_window_probe_range(
        anchor_utc, weeks_back,
    )
    try:
        subweeks = _cctally()._compute_subscription_weeks(
            conn, range_start, range_end, account_key=account_key,
            evidence=evidence,
        )
    except Exception:
        # A malformed anchor must not take the panel down; the Monday
        # fallback still renders a coherent (if approximate) window.
        return None
    bounds: "list[tuple[dt.datetime, dt.datetime]]" = []
    kept: list = []
    for sw in subweeks:
        try:
            s = parse_iso_datetime(
                sw.start_ts, "projects week.start_ts",
            ).astimezone(dt.timezone.utc)
            e = parse_iso_datetime(
                sw.end_ts, "projects week.end_ts",
            ).astimezone(dt.timezone.utc)
        except (TypeError, ValueError):
            continue
        if e > s:
            bounds.append((s, e))
            # The segment record travels with its interval (#750 S4 §2.3).
            kept.append(sw)
    if not bounds:
        return None
    return _ProjectsWeekGrid(bounds, kept)


def _projects_week_label(week_start: "dt.datetime") -> str:
    """Render a `Mon DD` label for the trend chart x-axis and grid columns.

    The `wk ` prefix is gone (#750 S4 D6). These columns are billing CYCLES,
    not weeks — a credited week contributes one column per cycle — and the
    panel heading plus the pills' unit label carry the noun instead. Dropping
    it also frees the width D5's collision time suffix needs.

    UTC-anchored so JSON output is tz-agnostic. The FIELD name stays
    `week_label`: it is a frozen wire name.
    """
    return week_start.strftime("%b %d")


def _projects_iter_session_entries(conn: "sqlite3.Connection",
                                   *,
                                   since: "dt.datetime",
                                   until: "dt.datetime",
                                   after_seq: "int | None" = None):
    """Read ``session_entries`` joined with ``session_files`` over
    [since, until]. Yields rows directly off the passed conn — no
    cache.db monkeypatch, no production ``get_claude_session_entries``
    pipeline. The fixture DBs co-locate both schemas in one file; the
    production wiring opens both DBs and ATTACHes cache.db as a schema
    on the stats conn (see ``_run_dashboard_sync_tick``).

    ``after_seq`` (#270 §8, re-key of Codex-P2b — #271 §20): when set, the
    current-week accumulator's warm delta seeks by the **mutation_seq range**
    (``WHERE e.mutation_seq > ?``) with the ``[since, until]`` timestamp bounds
    applied as a residual filter. Two hints keep the planner on the
    ``idx_entries_mutation_seq`` seek (``SEARCH e USING INDEX
    idx_entries_mutation_seq (mutation_seq>?)``) instead of a full ``SCAN`` /
    ``idx_entries_timestamp`` window scan (which would re-read the whole ~12K-entry
    current week and let the ~63ms floor creep back): (1) the unary-plus no-op
    ``+e.timestamp_utc`` deprioritizes ``idx_entries_timestamp`` (a TRUE no-op —
    it preserves the TEXT value AND the string comparison, unlike ``+ 0``); and
    (2) ``ORDER BY e.mutation_seq`` matches the index's leading column so the
    planner satisfies the order from the seek itself. ``INDEXED BY`` is NOT usable
    here — production runs this against a TEMP VIEW (``session_entries`` over the
    ATTACHed ``cache_db.session_entries``), and a view has no indexes; the hint
    pair drives the same seek on both the view and a base-table fixture. Unlike
    the old ``e.id > ?`` leg (a free INTEGER PRIMARY KEY rowid range), a bare
    ``e.mutation_seq > ?`` lets the planner fall back to a scan on a small table,
    so the hints are load-bearing. Re-keying from ``e.id`` to ``e.mutation_seq``
    catches an id-stable in-place finalization (it advances the seq while
    ``MAX(id)`` stays flat, so the pre-#270 ``e.id > ?`` leg missed it); on a
    pure-insert tick ``{mutation_seq > ?}`` == ``{id > ?}`` (seq monotone with
    id), so the delta row SET is byte-identical. The caller (``_fetch_delta_rows``)
    re-sorts the small result by ``(timestamp_utc, id)`` to reproduce the full
    pass's fold order, so the ``mutation_seq``-ASC SQL order is irrelevant
    downstream. An ``EXPLAIN QUERY PLAN`` regression asserts the mutation_seq
    index seek (``tests/test_projects_envelope.py``).
    """
    # The SQL bounds are an outward-widened CANDIDATE filter; the real
    # membership test is the Python one every caller applies
    # (`_fold_projects_entry`'s interval gate, `_week_for`, or
    # `_fetch_delta_rows`' own pre-filter). #620 S1: the lower bound is
    # widened by one second because ingestion stores
    # `timestamp.astimezone(utc).isoformat()`, which keeps a `+00:00`
    # offset, while this predicate spells its bound `Z` — and SQLite
    # compares the column lexically, where `+` (0x2B) sorts BELOW `Z`
    # (0x5A). An entry stored at exactly `since`, or in the first second
    # after it, therefore sorts below the bound and is dropped before any
    # Python gate runs. That was unreachable while a week always started at
    # Monday 00:00 UTC, which carries no entries; a real subscription week
    # starts at the reset instant, and an entry lands on it routinely. The
    # widening admits at most one extra second of candidates, which the
    # Python gate then rejects, so no caller's result changes except the one
    # that was silently losing the boundary entry.
    since_iso = (
        since.astimezone(dt.timezone.utc) - dt.timedelta(seconds=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    until_iso = until.astimezone(dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    if after_seq is not None:
        cur = conn.execute(
            "SELECT e.id, e.timestamp_utc, e.model, e.input_tokens, "
            "       e.output_tokens, e.cache_create_tokens, e.cache_read_tokens, "
            "       e.cost_usd_raw, e.source_path, "
            "       sf.session_id, sf.project_path, "
            "       e.cache_create_1h_tokens, e.speed "
            "FROM session_entries e "
            "LEFT JOIN session_files sf ON sf.path = e.source_path "
            "WHERE e.mutation_seq > ? AND +e.timestamp_utc >= ? AND +e.timestamp_utc <= ? "
            "ORDER BY e.mutation_seq ASC",
            (after_seq, since_iso, until_iso),
        )
    else:
        cur = conn.execute(
            "SELECT e.id, e.timestamp_utc, e.model, e.input_tokens, "
            "       e.output_tokens, e.cache_create_tokens, e.cache_read_tokens, "
            "       e.cost_usd_raw, e.source_path, "
            "       sf.session_id, sf.project_path, "
            "       e.cache_create_1h_tokens, e.speed "
            "FROM session_entries e "
            "LEFT JOIN session_files sf ON sf.path = e.source_path "
            "WHERE e.timestamp_utc >= ? AND e.timestamp_utc <= ? "
            "ORDER BY e.timestamp_utc ASC, e.id ASC",
            (since_iso, until_iso),
        )
    for row in cur:
        yield row


# === #556 S2 — the shared cross-provider aggregate range (spec §3.2, §3.4) ===
#
# One UTC interval, resolved once per tick and passed immutably to both Claude
# folds. Membership is ``shared_start <= parsed_timestamp < shared_end_exclusive``
# enforced on PARSED datetimes with microseconds preserved.
#
# ``_projects_iter_session_entries`` deliberately cannot serve this read. It
# implements an inclusive ``[since, until]`` query, truncates both bounds to
# whole seconds and spells them with a ``Z`` suffix, and compares with ``<=``.
# Production ingestion writes ``timestamp.astimezone(utc).isoformat()``
# (``bin/_cctally_cache.py``), so a stored value keeps its ``+00:00`` offset and
# its microseconds. SQLite compares that TEXT column lexically, and ``+`` (0x2B)
# sorts BELOW ``Z`` (0x5A) — so an entry exactly at the lower bound would be
# dropped, while an entry inside the closing second would be admitted past the
# exclusive upper bound. This iterator therefore uses the SQL predicate only as
# an outward-widened CANDIDATE filter and enforces the real comparison in Python.
#
# The published range's `kind` and `label` are NOT declared here. They live once,
# beside the canonicaliser that emits them, as `AGGREGATE_RANGE_KIND` and
# `AGGREGATE_RANGE_LABEL` in `bin/_lib_dashboard_sources.py`.


def resolve_shared_range(daily_panel, *, now_utc, display_tz, n: int = 30):
    """Return ``(shared_start, shared_end_exclusive)`` for the All aggregates.

    ``shared_start`` is the earliest day of the already-built ``n``-day daily
    panel, taken at midnight in the resolved display timezone.
    ``shared_end_exclusive`` is ``now_utc + 1 microsecond``, which is the bound
    the Codex projects read already applies, so the Codex tab stays
    byte-stable.

    BOTH branches floor to display-timezone midnight, and the fallback branch
    resolves the same calendar day the panel branch would have named **provided
    the panel is exactly ``n`` contiguous days ending today**. Every production
    panel has that shape (``materialise_daily_calendar`` gap-fills a contiguous
    calendar), so the two branches agree there. They do NOT agree in general: a
    caller that hands in a sparse or shorter panel gets that panel's own oldest
    day from the first branch and ``today - (n - 1) days`` from the fallback.
    Two separate defects require the flooring, and neither is visible with a
    pinned bound:

    1. The start is folded into version material at DAY granularity
       (``aggregate_scope_identity``), while ``compose_all_aggregates`` compares
       the two providers' carriers on the exact canonical string. A start that
       moves within a day therefore passes the reuse gate for an unchanged
       provider while a rebuilt provider records the newer instant, and the two
       carriers then disagree. The old fallback, ``now_utc - 30 days``, is a
       microsecond-precise instant that advances on every tick, so on a
       Claude-inactive, Codex-active install every tick withheld both
       aggregates as ``retained_range_mismatch`` and published no range at all.
    2. ``daily_aggregate.rows`` is ``n`` CALENDAR days ending today
       (``materialise_daily_calendar``). A rolling ``n * 24h`` fallback started
       part-way through a further day, so the published range stated a span the
       row table did not cover.
    """
    now_utc = now_utc.astimezone(dt.timezone.utc)
    if daily_panel:
        # The panel is newest-first, so the oldest of its FIRST `n` rows is the
        # `n`-day floor. Reading `daily_panel[-1]` unconditionally ignored `n`,
        # so a caller asking for a shorter window than the panel it passed got
        # the panel's full extent from this branch and the shorter window from
        # the fallback — two branches describing different spans under one
        # parameter.
        earliest_day = dt.date.fromisoformat(
            daily_panel[min(max(n, 1), len(daily_panel)) - 1].date,
        )
    else:
        today_local = (
            now_utc.astimezone(display_tz) if display_tz is not None
            # internal fallback: host-local intentional
            else now_utc.astimezone()
        ).date()
        earliest_day = today_local - dt.timedelta(days=n - 1)
    if display_tz is not None:
        start = dt.datetime.combine(
            earliest_day, dt.time.min, tzinfo=display_tz,
        ).astimezone(dt.timezone.utc)
    else:
        # internal fallback: host-local intentional
        start = dt.datetime.combine(
            earliest_day, dt.time.min,
        ).astimezone(dt.timezone.utc)
    return start, now_utc + dt.timedelta(microseconds=1)


def _shared_range_candidate_bounds(start, end_exclusive):
    """Whole-second SQL bounds widened OUTWARD on both ends.

    One second of slack in each direction is what makes the candidate set a
    strict superset regardless of how a stored timestamp spells its offset
    (``+00:00`` or ``Z``) or whether it carries a fractional part.
    """
    low = start.astimezone(dt.timezone.utc).replace(
        microsecond=0,
    ) - dt.timedelta(seconds=1)
    high = end_exclusive.astimezone(dt.timezone.utc).replace(
        microsecond=0,
    ) + dt.timedelta(seconds=1)
    return low.isoformat(), high.isoformat()


def iter_shared_range_entries(conn, *, start, end_exclusive):
    """Yield ``session_entries`` rows inside ``[start, end_exclusive)``.

    Column order matches ``_projects_iter_session_entries`` exactly, so
    ``_fold_projects_entry``'s per-row arithmetic consumes these rows unchanged
    (spec §3.4 — reuse the arithmetic, not the week-bucket gate).

    Two stages: an indexed candidate ``SELECT`` over widened whole-second
    bounds, then the authoritative half-open comparison on parsed datetimes.
    """
    since_iso, until_iso = _shared_range_candidate_bounds(start, end_exclusive)
    cur = conn.execute(
        "SELECT e.id, e.timestamp_utc, e.model, e.input_tokens, "
        "       e.output_tokens, e.cache_create_tokens, e.cache_read_tokens, "
        "       e.cost_usd_raw, e.source_path, "
        "       sf.session_id, sf.project_path, "
        "       e.cache_create_1h_tokens, e.speed "
        "FROM session_entries e "
        "LEFT JOIN session_files sf ON sf.path = e.source_path "
        "WHERE e.timestamp_utc >= ? AND e.timestamp_utc <= ? "
        "ORDER BY e.timestamp_utc ASC, e.id ASC",
        (since_iso, until_iso),
    )
    for row in cur:
        ts = parse_iso_datetime(row[1], "session_entries.timestamp_utc")
        if start <= ts < end_exclusive:
            yield row


def _shared_range_row_to_usage_entry(row):
    """Rebuild the ``UsageEntry`` the daily aggregator consumes.

    Field-for-field identical to ``_cctally_cache.iter_entries``, including
    ``datetime.fromisoformat`` rather than ``parse_iso_datetime`` — the daily
    aggregate has to reproduce what the legacy daily panel would compute over
    the same rows, so this construction must not diverge from that one.
    """
    (_entry_id, ts_iso, model, input_tok, output_tok,
     cache_create, cache_read, cost_raw, source_path,
     _session_id, _project_path, cache_1h, speed) = row
    return _cctally().UsageEntry(
        timestamp=dt.datetime.fromisoformat(ts_iso),
        model=model,
        usage=claude_usage_dict(   # #195 chokepoint
            input_tokens=input_tok,
            output_tokens=output_tok,
            cache_creation_tokens=cache_create,
            cache_read_tokens=cache_read,
            cache_1h_tokens=cache_1h,
            speed=speed,
        ),
        cost_usd=cost_raw,
        source_path=source_path,
    )


def _shared_range_row_to_priced_usage_entry(row):
    """Prepare one shared row's effective cost once for both range folds."""
    entry = _shared_range_row_to_usage_entry(row)
    if entry.model == "<synthetic>":
        return entry
    return _cctally().UsageEntry(
        timestamp=entry.timestamp,
        model=entry.model,
        usage=entry.usage,
        cost_usd=_calculate_entry_cost(
            entry.model,
            entry.usage,
            mode="auto",
            cost_usd=entry.cost_usd,
            request_at=entry.timestamp,
        ),
        source_path=entry.source_path,
    )


def _fold_prepared_daily_entries(
    accumulators, entries, *, display_tz=None, mode: str = "auto",
):
    """Append prepared entries through the canonical daily fold primitive."""
    for entry in entries:
        if entry.model == "<synthetic>":
            continue
        key = entry.timestamp.astimezone(display_tz).strftime("%Y-%m-%d")
        accumulator = accumulators.get(key)
        if accumulator is None:
            accumulator = _new_bucket_acc()
            accumulators[key] = accumulator
        _fold_entry(accumulator, entry, mode)


def _finalize_daily_accumulators(accumulators):
    return [
        _finalize_bucket(key, accumulators[key])
        for key in sorted(accumulators)
    ]


def fold_daily_over_range(
    rows, *, display_tz=None, mode: str = "auto", prepared_entries=None,
):
    """Fold the shared candidate stream into per-day ``BucketUsage``.

    Consumes the SAME already-materialised sequence the projects fold reads
    (spec §3.4 — one candidate read, two folds). ``_aggregate_daily`` skips
    ``<synthetic>`` rows itself, so both folds share that policy.
    """
    entries = (
        prepared_entries
        if prepared_entries is not None and mode == "auto"
        else [_shared_range_row_to_usage_entry(row) for row in rows]
    )
    return _aggregate_daily(entries, mode=mode, tz=display_tz)


def build_daily_aggregate_rows(
    rows,
    *,
    now_utc: "dt.datetime",
    display_tz=None,
    n: int = 30,
    mode: str = "auto",
    prepared_entries=None,
) -> "list[DailyPanelRow]":
    """The complete canonical thirty-day shape for the All Daily aggregate.

    Pure apart from the caller's already-completed read. Folds the shared
    candidate stream, runs it through the same ``build_daily_view`` data plane
    the legacy panel uses, then materializes the contiguous calendar — so an
    empty Claude provider still publishes a full zero-cost shape (§6.3a).
    """
    buckets = fold_daily_over_range(
        rows,
        display_tz=display_tz,
        mode=mode,
        prepared_entries=prepared_entries,
    )
    return _build_daily_aggregate_rows_from_buckets(
        buckets,
        now_utc=now_utc,
        display_tz=display_tz,
        n=n,
        mode=mode,
    )


def _build_daily_aggregate_rows_from_buckets(
    buckets,
    *,
    now_utc,
    display_tz=None,
    n: int = 30,
    mode: str = "auto",
):
    view = _cctally().build_daily_view(
        (), now_utc=now_utc, display_tz=display_tz, mode=mode,
        aggregated_override=buckets,
    )
    return materialise_daily_calendar(
        view.rows, now_utc=now_utc, n=n, display_tz=display_tz,
    )


class _ProjWeekBucket(NamedTuple):
    """One (bucket_path, week) immutable aggregate for the projects-envelope
    per-week cache (#269 §14 Win 2).

    All fields are entry-local — each entry belongs to exactly one bucket and
    one week — so a CLOSED week's values are stable and reproduce the
    full-window walk's contribution for that week byte-for-byte.

    ``first_seen`` / ``last_seen`` are the min / max PARSED event datetimes
    (emitted via ``_iso_z``). ``first_order`` / ``first_id`` / ``first_key`` are
    the SQL-FIRST entry for this bucket in this week (first-encountered under
    ``ORDER BY timestamp_utc ASC, id ASC``): ``first_order`` is the RAW
    ``timestamp_utc`` string, so the ``key_by_bucket`` reconstruction argmin
    reproduces the from-scratch global first-seen exactly (Codex-M4 P1 — the
    no-git ``display_key`` makes ``key_by_bucket[bp]`` non-deterministic per
    bucket_path; the envelope picks by global first-seen order).
    """
    cost_usd: float
    sessions_count: int
    first_seen: "dt.datetime"
    last_seen: "dt.datetime"
    first_order: str
    first_id: int
    first_key: "Any"
    # Retained so selected-window totals can deduplicate a session that is
    # active in more than one subscription bucket (#634). The default keeps
    # older fixture constructors source-compatible.
    session_ids: "frozenset[str]" = frozenset()


def _fold_projects_entry(
    mut: dict,
    row: tuple,
    *,
    resolver_cache: dict,
    week_start: "dt.datetime | None",
    week_end: "dt.datetime | None" = None,
    prepared_daily_entries: "list | None" = None,
    priced_entry=None,
) -> "float | None":
    """Fold ONE ``_projects_iter_session_entries`` row onto ``mut`` (the shared
    per-row body, #271 §20 Codex-P1a).

    Used by BOTH the full-window cold fold (``_aggregate_projects_week_raw``)
    and the current-week accumulator's warm incremental append, so their
    per-bucket cost sums, session sets, and first/last-seen captures are
    byte-identical BY CONSTRUCTION. Returns the entry cost, or ``None`` when the
    row is filtered out (``<synthetic>`` model, or its Monday-anchored week ≠
    ``week_start``) — the caller then skips ``week_total`` / ``tail`` advance.

    The membership gate is the half-open interval ``[week_start, week_end)``
    (#620 S1 D1). It was a ``_projects_week_start_monday_utc(ts) ==
    week_start`` equality, which is the SAME predicate whenever ``week_start``
    is a Monday 00:00 UTC and ``week_end`` is ``week_start + 7d`` — so every
    Monday-anchored caller is byte-unchanged — but the interval form also
    admits a real subscription week that neither starts on a Monday nor runs
    a full seven days. ``week_end`` defaults to ``week_start + 7d`` for a
    caller that has not been threaded through yet.

    ``mut[bp]`` is the running mutable dict ``{"cost_usd": float,
    "sessions": set, "first_seen": dt, "last_seen": dt, "first_order": ts_iso,
    "first_id": int, "first_key": ProjectKey}``. The first row seen for a
    ``bucket_path`` captures ``first_order`` / ``first_id`` / ``first_key`` —
    order-safe for the warm append because every delta row sorts strictly after
    ``tail`` (#271 §20), so a delta row is never the first-seen of a bucket that
    already exists in ``mut``.

    ``week_start=None`` (#556 S2 §3.4) disables ONLY the week-bucket gate, for
    the range-native fold that ranks projects over one absolute interval. Every
    other caller passes a real week start and is byte-unchanged. The gate is the
    single line below; the cost, identity, session and first/last-seen
    arithmetic beneath it is what both callers share, and sharing it is what
    keeps the dashboard reconcilable with the CLI.
    """
    c = _cctally()
    (entry_id, ts_iso, model, input_tok, output_tok,
     cache_create, cache_read, cost_raw, source_path,
     session_id, project_path, cache_1h, speed) = row
    if model == "<synthetic>":
        return None
    ts = parse_iso_datetime(ts_iso, "session_entries.timestamp_utc")
    if week_start is not None:
        w_end = (
            week_end if week_end is not None
            else week_start + dt.timedelta(days=7)
        )
        if not (week_start <= ts < w_end):
            return None
    if priced_entry is None:
        usage = claude_usage_dict(   # #195 chokepoint
            input_tokens=input_tok,
            output_tokens=output_tok,
            cache_creation_tokens=cache_create,
            cache_read_tokens=cache_read,
            cache_1h_tokens=cache_1h,
            speed=speed,
        )
        entry_cost = _calculate_entry_cost(
            model,
            usage,
            mode="auto",
            cost_usd=cost_raw,
            request_at=ts,
        )
    else:
        usage = priced_entry.usage
        entry_cost = priced_entry.cost_usd
    if prepared_daily_entries is not None:
        # #567: preserve the canonical daily entry and aggregator while
        # handing off the effective cost this pass already computed.
        prepared_daily_entries.append(
            priced_entry if priced_entry is not None else c.UsageEntry(
                timestamp=dt.datetime.fromisoformat(ts_iso),
                model=model,
                usage=usage,
                cost_usd=entry_cost,
                source_path=source_path,
            )
        )
    pkey = c._resolve_project_key(project_path, "git-root", resolver_cache)
    bp = pkey.bucket_path
    a = mut.get(bp)
    if a is None:
        a = {
            # #862 §5.3a: an exact sum inside a build, else the left fold.
            "cost_usd": _lib_exact_sum.money_zero(),
            "sessions": set(),
            "first_seen": ts,
            "last_seen": ts,
            "first_order": ts_iso,
            "first_id": entry_id,
            "first_key": pkey,
        }
        mut[bp] = a
    a["cost_usd"] = _lib_exact_sum.money_add(a["cost_usd"], entry_cost)
    if session_id:
        a["sessions"].add(session_id)
    elif source_path:
        a["sessions"].add(source_path)
    if ts < a["first_seen"]:
        a["first_seen"] = ts
    if ts > a["last_seen"]:
        a["last_seen"] = ts
    return entry_cost


def fold_projects_over_range(
    rows, *, resolver_cache=None, prepared_daily_entries=None,
    priced_entries=None,
) -> "dict[str, dict]":
    """Fold an ALREADY-MATERIALISED candidate stream into per-bucket totals.

    #556 S2 §3.4. Takes rows rather than a connection because one candidate read
    serves both All-only Claude folds: reopening or rescanning would price the
    same thirty-day population twice and extend the pinned cache snapshot's
    WAL-holding lifetime for no gain.

    Returns the RAW ``mut`` shape ``_fold_projects_entry`` maintains —
    ``{bucket_path: {"cost_usd", "sessions" (a set), "first_seen", "last_seen",
    "first_order", "first_id", "first_key" (the ``ProjectKey``)}}``. The
    ``ProjectKey`` is retained deliberately: §3.8 disambiguates labels over
    exactly this bounded population, and the legacy builder's collision-safe
    label has already been replaced by an opaque key by the time the source
    bundle sees ``claude_data``, so there is nothing left to capture there.

    No ``attributed_pct`` is computed. Weekly quota attribution divides by a
    subscription week's total (``_build_projects_envelope`` does it later), which
    is not meaningful for an absolute-range ranking.
    """
    mut: "dict[str, dict]" = {}
    cache = {} if resolver_cache is None else resolver_cache
    if priced_entries is not None and len(priced_entries) != len(rows):
        raise ValueError("priced shared-range entries do not match source rows")
    for index, row in enumerate(rows):
        _fold_projects_entry(
            mut,
            row,
            resolver_cache=cache,
            week_start=None,
            prepared_daily_entries=prepared_daily_entries,
            priced_entry=(
                priced_entries[index] if priced_entries is not None else None),
        )
    return mut


def legacy_project_labels(projects_envelope: object) -> "dict[str, str]":
    """``bucket_path`` -> legacy display key, over the two published collections.

    These are exactly the collections ``_project_detail_for_window`` resolves a
    requested display key against (`current_week.rows`, then `trend.projects`),
    so this is the population in which agreement between the aggregate identity
    and the legacy one is both possible and useful. A bucket outside it cannot
    be served by the drill-down under either label.

    Pure; the caller supplies the envelope the sync thread already built.
    """
    mapped: "dict[str, str]" = {}
    env = projects_envelope if isinstance(projects_envelope, Mapping) else {}
    current = env.get("current_week")
    trend = env.get("trend")
    collections = (
        (current.get("rows") if isinstance(current, Mapping) else None),
        (trend.get("projects") if isinstance(trend, Mapping) else None),
    )
    for collection in collections:
        for row in collection or ():
            if not isinstance(row, Mapping):
                continue
            bucket_path = row.get("bucket_path")
            display_key = row.get("key")
            if isinstance(bucket_path, str) and bucket_path and (
                isinstance(display_key, str) and display_key
            ):
                mapped.setdefault(bucket_path, display_key)
    return mapped


def build_project_aggregate_rows(
    rows,
    *,
    resolver_cache=None,
    legacy_labels=None,
    prepared_daily_entries=None,
) -> "list[dict]":
    """Published `providers.claude.projects.aggregate.rows` (spec §3.5.1).

    Folds the shared candidate stream, labels each bucket, and publishes it as
    ``{key, label, source, cost_usd, sessions_count, drillable}``.

    **The label is the legacy display key wherever the legacy population knows
    the bucket, and the bounded disambiguated label otherwise.** The opaque key
    is minted from whichever label is published, through the same rule the
    legacy Claude project rows use (``dashboard_resource_key("project",
    "claude", <display key>)``).

    **The published population is not the routable one, and each row says
    which it is in.** The legacy population is not a superset of the bounded
    one on either axis. It is not a superset in COST, because ``trend_projects``
    skips a bucket whose cost is 0.0 across every trend week and
    ``current_week.rows`` carries only buckets with a current-week entry. It is
    not a superset in TIME either: the envelope walks
    ``[weeks_full[0], cw_start + 7d]`` and drops any entry whose
    Monday-anchored week falls outside ``weeks_full``, so an entry after the
    current week's nominal end is invisible to it while this fold correctly
    reaches ``now``. ``tests/fixtures/dashboard/tz-override`` is that shape: one
    priced project at exactly ``now``, published in the aggregate and absent
    from both legacy collections.

    Filtering the published rows to the legacy population would drop that real
    row rather than fix it, and widening ``_build_projects_envelope``'s window
    is out of scope here because the Claude tab and the reconcile harness both
    read it. So the gap is resolved at the SEAM instead: ``drillable`` states,
    per row, whether the drill-down can reach that bucket, computed from the
    same collections ``_claude_project_key_for_source_key`` searches. A
    ``False`` row keeps its rank, its label and its cost — the ranking stays
    complete — and the client renders it without a drill affordance rather
    than offering an interaction that 404s.

    ``drillable`` is exactly ``bucket_path in legacy_labels``. That is the
    condition under which the published label IS a legacy display key, so the
    minted opaque key is the one the route inverts. Deliberately NOT "the
    published label happens to appear among the legacy display keys": for a
    bucket the legacy population does not carry, a bounded label that collided
    with some OTHER bucket's legacy key would resolve, and serve that other
    project's sessions under this row's identity. A mis-route is worse than a
    withheld drill, so the predicate names the bucket, not the string.

    The split is what makes the aggregate rows ROUTABLE. Labels are
    population-sensitive by design (`bin/_cctally_project.py`), so
    disambiguating over the bounded thirty-day population and over the legacy
    twelve-week one can produce different overrides for the same project — a
    project sharing a basename with an older root forces an override in one
    population and not in the other. Two labels means two opaque keys, and the
    drill-down resolves the requested key against the LEGACY display keys
    (`_claude_project_key_for_source_key` -> `_project_detail_for_window`), so
    a bounded-only key 404s even for a project both collections know.
    Preferring the legacy key where one exists makes the two identities agree
    by construction, and it does not weaken §9.2's twin-pair requirement:
    the legacy population disambiguates that pair too, so the two rows keep
    distinct labels and distinct identities.

    ``legacy_labels`` is ``{bucket_path: display_key}`` from
    ``legacy_project_labels``. A bucket it does not carry falls back to the
    bounded disambiguated label. ``None`` means "no legacy population was
    supplied" and is NOT a production path: production withholds the aggregate
    when no envelope was built (`_tui_build_claude_aggregates`), because
    publishing rows against an unknown routable population is the silent
    identity change this rule exists to prevent. It is kept for kernel callers
    that fold a store with no envelope beside it.

    No ``attributed_pct``: quota attribution divides by a subscription week's
    total and means nothing over an absolute range. No ``bucket_path``, git
    root or raw source path — opaque keys stay non-reversible.
    """
    folded = fold_projects_over_range(
        rows,
        resolver_cache=resolver_cache,
        prepared_daily_entries=prepared_daily_entries,
    )
    return _project_aggregate_rows_from_folded(folded, legacy_labels)


def _project_aggregate_rows_from_folded(folded, legacy_labels):
    """Finalize cached/raw project accumulators into the public row shape."""
    c = _cctally()
    bucket_paths_sorted = sorted(folded)
    augmented_by_idx = c._project_disambiguate_labels(
        [{"key": folded[bp]["first_key"]} for bp in bucket_paths_sorted],
    )
    legacy = legacy_labels if isinstance(legacy_labels, Mapping) else {}
    published: "list[dict]" = []
    for idx, bucket_path in enumerate(bucket_paths_sorted):
        accumulator = folded[bucket_path]
        legacy_label = legacy.get(bucket_path)
        label = legacy_label or augmented_by_idx.get(
            idx, accumulator["first_key"].display_key,
        )
        published.append({
            "key": dashboard_resource_key("project", "claude", label),
            "label": label,
            "source": "claude",
            # Whether `GET /api/source/claude/project/<key>` can resolve this
            # row. See the docstring: the predicate names the BUCKET, so a
            # bounded label that collides with an unrelated legacy key never
            # advertises a drill that would serve the wrong project.
            "drillable": legacy_label is not None,
            # NOT rounded, for the same reason `current_week.rows` is not:
            # `round(..., 6)` introduces ~1e-6 error that breaks the 1e-9
            # reconcile tolerance.
            "cost_usd": _lib_exact_sum.money_value(accumulator["cost_usd"]),
            "sessions_count": len(accumulator["sessions"]),
        })
    # Desc by cost, ties broken by label so the ranking is byte-stable.
    published.sort(key=lambda row: (-row["cost_usd"], row["label"]))
    return published


_CLAUDE_RANGE_AGGREGATE_MEMO: dict[str, object] = {"state": None}


#: #862 T9: the source generation under which the build's matching cut last
#: served both All-only Claude legs from the projections (``None`` once the
#: cold accumulator is in use again). With `_CLAUDE_RANGE_AGGREGATE_MEMO`'s
#: ``base[3]`` it is what `committed_range_aggregate_generation` reports.
_RM_RANGE_SERVED: dict[str, object] = {"generation": None}


def reset_claude_range_aggregate_memo() -> None:
    """Drop the process-local #567 range-fold accumulator."""
    _CLAUDE_RANGE_AGGREGATE_MEMO["state"] = None
    _RM_RANGE_SERVED["generation"] = None


def committed_range_aggregate_generation() -> "int | None":
    """The source generation the All-only Claude range legs last committed
    under: the projection-served generation when the build's cut served them
    (#862 T9), else the #567 accumulator's ``base[3]``. ``None`` when
    neither committed. The regroup acknowledgement's (b3) check."""
    served = _RM_RANGE_SERVED.get("generation")
    if served is not None:
        return int(served)
    state = _CLAUDE_RANGE_AGGREGATE_MEMO.get("state")
    base = state.get("base") if isinstance(state, dict) else None
    if not isinstance(base, tuple) or len(base) < 4:
        return None
    return int(base[3])


def _shared_range_store_identity(conn):
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            if not path:
                return (f":memory:{id(conn)}", None, None)
            try:
                stat = os.stat(path)
            except OSError:
                return (str(path), None, None)
            return (str(path), int(stat.st_dev), int(stat.st_ino))
    return f":connection:{id(conn)}"


def _shared_range_entry_signature(conn) -> tuple[int, int]:
    max_id = int(conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM main.session_entries"
    ).fetchone()[0])
    try:
        max_seq = int(conn.execute(
            "SELECT COALESCE(MAX(mutation_seq), 0) FROM main.session_entries"
        ).fetchone()[0])
    except sqlite3.OperationalError:
        max_seq = 0
    return max_id, max_seq


def _shared_range_session_files_signature(conn) -> tuple[int, int]:
    """Cheap identity signal for lazy session/project metadata backfills."""
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM session_files"
        ).fetchone()
    except sqlite3.Error:
        return (0, 0)
    return int(row[0]), int(row[1])


def _shared_range_entries_after_id(conn, after_id: int):
    """Yield appended rows in canonical timestamp/id fold order."""
    cur = conn.execute(
        "SELECT e.id, e.timestamp_utc, e.model, e.input_tokens, "
        "       e.output_tokens, e.cache_create_tokens, e.cache_read_tokens, "
        "       e.cost_usd_raw, e.source_path, "
        "       sf.session_id, sf.project_path, "
        "       e.cache_create_1h_tokens, e.speed "
        "FROM session_entries e "
        "LEFT JOIN session_files sf ON sf.path = e.source_path "
        "WHERE e.id > ? "
        "ORDER BY e.timestamp_utc ASC, e.id ASC",
        (after_id,),
    )
    yield from cur


def _shared_range_prior_row_mutated(
    conn, *, after_seq: int, through_id: int,
) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM main.session_entries "
            "WHERE mutation_seq > ? AND id <= ? LIMIT 1",
            (after_seq, through_id),
        ).fetchone()
    except sqlite3.OperationalError:
        return True
    return row is not None


def _shared_range_cache_base(
    conn, *, shared_start, display_tz, generation: int,
):
    tz_key = getattr(display_tz, "key", None)
    if tz_key is None:
        tz_key = str(display_tz) if display_tz is not None else "local"
    return (
        _shared_range_store_identity(conn),
        shared_start.astimezone(dt.timezone.utc).isoformat(),
        tz_key,
        int(generation),
        _shared_range_session_files_signature(conn),
        int(conn.execute(
            "SELECT COALESCE(MIN(id), 0) FROM main.session_entries"
        ).fetchone()[0]),
    )


def _shared_range_cache_payload(
    state,
    *,
    legacy_labels,
    now_utc,
    display_tz,
):
    project_rows = _project_aggregate_rows_from_folded(
        state["project_mut"], legacy_labels,
    )
    daily_buckets = _finalize_daily_accumulators(state["daily_accumulators"])
    daily_rows = _build_daily_aggregate_rows_from_buckets(
        daily_buckets, now_utc=now_utc, display_tz=display_tz,
    )
    c = _cctally()
    return {
        "projects": project_rows,
        "daily": [c.daily_panel_row_to_wire(row) for row in daily_rows],
    }


@dataclass(frozen=True)
class ClaudeRangeAggregateCapture:
    """Cache-owned inputs for one post-transaction Claude range fold."""

    base: tuple
    max_entry_id: int
    entry_mutation_seq: int
    shared_end_exclusive: object
    prior: object
    delta_rows: tuple
    full_rows: tuple | None


#: The withheld-leg outcome `_tui_build_claude_aggregates_from_capture`
#: publishes (`_cctally_tui._AGGREGATE_FOLD_FAILED`).
_RM_AGGREGATE_FOLD_FAILED = {"state": "failed", "code": "claude_fold_failed"}


def _rm_claude_range_aggregates(*, shared_start, shared_end_exclusive,
                                now_utc, display_tz, legacy_labels,
                                generation=None, conn=None):
    """#862 T9: the All-only Claude legs ``(payload, outcomes)`` over
    ``[shared_start, shared_end_exclusive)`` from the build's matching
    Claude cut, or ``MISS``.

    The range is ``iter_shared_range_entries``' half-open interval on the
    parsed instant (no text predicate). The daily leg is
    ``fold_daily_over_range``'s per display-zone day ``BucketUsage`` (the
    ``<synthetic>`` skip and ``-fast`` key of ``_fold_entry``) through the
    same calendar materialisation; the projects leg is
    ``fold_projects_over_range``'s per bucket accumulator (the per raw
    project totals and session identities of ``claude_project_intervals``,
    the project and session identity rules of ``_rm_projects_buckets``)
    through the same labelling. A missing
    projects envelope withholds the projects leg exactly as the cold build
    does. Spec 4.2 item 1 (the ``projects.aggregate`` and ``daily_aggregate``
    census rows): row and per-model costs are exact sums rounded once.
    Serving both legs records ``generation`` (the source generation the
    cold accumulator would stamp as ``base[3]``) for
    `committed_range_aggregate_generation`; a withheld projects leg records
    nothing, as a cold build with a failed fold commits no memo."""
    rmq = _rm_query()
    c = _cctally()
    lo_us, hi_us = rmq.to_us(shared_start), rmq.to_us(shared_end_exclusive)

    def read(cut):
        payload: dict = {}
        outcomes: dict = {"projects": {"state": "ok"},
                          "daily": {"state": "ok"}}
        first = rmq.local_date(shared_start, display_tz)
        last = rmq.local_date(
            shared_end_exclusive - dt.timedelta(microseconds=1), display_tz)
        days = [first + dt.timedelta(days=i)
                for i in range(max(0, (last - first).days + 1))]
        pieces = []
        for day in days:
            s_us = max(lo_us, rmq.to_us(rmq.local_midnight(day, display_tz)))
            e_us = min(hi_us, rmq.to_us(rmq.local_midnight(
                day + dt.timedelta(days=1), display_tz)))
            if s_us < e_us:
                pieces.append(rmq.Interval(day.isoformat(), s_us, e_us))
        buckets = _rm_bucket_usage(
            rmq.claude_intervals(cut, pieces, conn=conn),
            [d.isoformat() for d in days])
        if legacy_labels is None:
            outcomes["projects"] = dict(_RM_AGGREGATE_FOLD_FAILED)
        else:
            found = rmq.claude_project_intervals(
                cut, [rmq.Interval("range", lo_us, hi_us)] if lo_us < hi_us
                else [], members=True, conn=conn)
            members = found.members.get("range", {})
            resolver_cache: dict = {}
            grouped: dict = {}
            for project, totals in found.totals.get("range", {}).items():
                pkey = c._resolve_project_key(project, "git-root",
                                              resolver_cache)
                grouped.setdefault(pkey.bucket_path, []).append(
                    (project, totals, pkey))
            folded: dict = {}
            for bucket_path, group in grouped.items():
                merged = rmq.merge_totals(t for _p, t, _k in group)
                earliest = min(group, key=lambda g: g[1].first)
                sessions = set()
                for project, _t, _k in group:
                    sessions.update(members.get(project, ()))
                first_seen = rmq.rm.ts_from_us(merged.first[0])
                folded[bucket_path] = {
                    "cost_usd": merged.cost("auto", "ieee"),
                    "sessions": sessions,
                    "first_seen": first_seen,
                    "last_seen": rmq.rm.ts_from_us(merged.last[0]),
                    "first_order": first_seen.isoformat(),
                    "first_id": merged.first[1],
                    "first_key": earliest[2],
                }
            payload["projects"] = _project_aggregate_rows_from_folded(
                folded, legacy_labels)
        payload["daily"] = [
            c.daily_panel_row_to_wire(row)
            for row in _build_daily_aggregate_rows_from_buckets(
                buckets, now_utc=now_utc, display_tz=display_tz, n=30,
                mode="auto")
        ]
        return payload, outcomes
    projected = rmq.read_through("claude", read)
    if projected is not rmq.MISS:
        _rm_drop_cold_cache(
            "range_aggregates",
            lambda: _CLAUDE_RANGE_AGGREGATE_MEMO.__setitem__("state", None))
        if "projects" in projected[0]:
            _RM_RANGE_SERVED["generation"] = generation
    return projected


def capture_cached_claude_range_aggregates(
    conn,
    *,
    shared_start,
    shared_end_exclusive,
    display_tz,
    max_entry_id: "int | None" = None,
    entry_mutation_seq: "int | None" = None,
    generation: int = 0,
):
    """Capture only cache-backed inputs for the #567 append accumulator.

    This half may run under `_tui_build_source_bundle`'s pinned transaction. It
    performs no deepcopy, pricing, project fold, daily fold, payload assembly,
    or memo mutation. The returned rows are ordinary immutable SQLite tuples,
    so the caller can end the read transaction before consuming them.
    """
    # #862 T9: the memo is in use again; a later projection-served build
    # drops it once more (`_rm_drop_cold_cache`).
    _RM_COLD_CACHES_DROPPED.discard("range_aggregates")
    _RM_RANGE_SERVED["generation"] = None
    if max_entry_id is None or entry_mutation_seq is None:
        observed_id, observed_seq = _shared_range_entry_signature(conn)
        if max_entry_id is None:
            max_entry_id = observed_id
        if entry_mutation_seq is None:
            entry_mutation_seq = observed_seq
    max_entry_id = int(max_entry_id)
    entry_mutation_seq = int(entry_mutation_seq)
    base = _shared_range_cache_base(
        conn,
        shared_start=shared_start,
        display_tz=display_tz,
        generation=generation,
    )
    prior = _CLAUDE_RANGE_AGGREGATE_MEMO.get("state")
    delta_rows: tuple = ()
    full_rows: tuple | None = None
    if isinstance(prior, dict) and prior.get("base") == base:
        monotone = (
            max_entry_id >= prior["max_entry_id"]
            and entry_mutation_seq >= prior["entry_mutation_seq"]
            and shared_end_exclusive >= prior["end_exclusive"]
        )
        old_row_changed = (
            entry_mutation_seq != prior["entry_mutation_seq"]
            and _shared_range_prior_row_mutated(
                conn,
                after_seq=prior["entry_mutation_seq"],
                through_id=prior["max_entry_id"],
            )
        )
        if monotone and not old_row_changed:
            delta_by_id = {}
            for row in _shared_range_entries_after_id(
                conn, prior["max_entry_id"],
            ):
                ts = parse_iso_datetime(
                    row[1], "session_entries.timestamp_utc",
                )
                if shared_start <= ts < shared_end_exclusive:
                    delta_by_id[row[0]] = row
            if shared_end_exclusive > prior["end_exclusive"]:
                for row in iter_shared_range_entries(
                    conn,
                    start=prior["end_exclusive"],
                    end_exclusive=shared_end_exclusive,
                ):
                    if row[0] <= prior["max_entry_id"]:
                        delta_by_id[row[0]] = row
            delta_rows = tuple(sorted(
                delta_by_id.values(),
                key=lambda row: (row[1], row[0]),
            ))
            prior_tail = prior["tail"]
            if not (prior_tail is None or all(
                (row[1], row[0]) > prior_tail
                for row in delta_rows
                if row[2] != "<synthetic>"
            )):
                # An out-of-order append cannot be folded onto the accumulator.
                # Capture the cold carrier while the same snapshot is pinned;
                # discovering this after rollback would require a second read
                # generation.
                full_rows = tuple(iter_shared_range_entries(
                    conn, start=shared_start,
                    end_exclusive=shared_end_exclusive,
                ))
                delta_rows = ()
        else:
            full_rows = tuple(iter_shared_range_entries(
                conn, start=shared_start,
                end_exclusive=shared_end_exclusive,
            ))
    else:
        full_rows = tuple(iter_shared_range_entries(
            conn, start=shared_start, end_exclusive=shared_end_exclusive,
        ))
    return ClaudeRangeAggregateCapture(
        base=base,
        max_entry_id=max_entry_id,
        entry_mutation_seq=entry_mutation_seq,
        shared_end_exclusive=shared_end_exclusive,
        prior=prior,
        delta_rows=delta_rows,
        full_rows=full_rows,
    )


def build_cached_claude_range_aggregates_from_capture(
    capture: ClaudeRangeAggregateCapture,
    *,
    now_utc,
    display_tz,
    legacy_labels,
    tolerate_leg_failures: bool = False,
):
    """Fold and publish one captured Claude range accumulator outside the pin.

    ``tolerate_leg_failures`` is the source-bundle path's typed degradation
    seam. Project identity resolution and the daily calendar are independent
    folds over the same captured rows, so a project-only fault must not discard
    a valid daily result. The one-shot compatibility wrapper keeps the legacy
    raise-on-any-fault contract by leaving it false.
    """
    prior = capture.prior
    incremental = capture.full_rows is None and isinstance(prior, dict)
    rows = capture.delta_rows if incremental else (capture.full_rows or ())
    payload: dict[str, object] = {}
    outcomes = {
        "projects": {"state": "ok"},
        "daily": {"state": "ok"},
    }
    failures: dict[str, Exception] = {}
    project_mut = None
    resolver_cache = None
    daily_accumulators = None

    try:
        prepared = tuple(
            _shared_range_row_to_priced_usage_entry(row) for row in rows)
    except Exception as exc:
        prepared = ()
        failures["projects"] = exc
        failures["daily"] = exc
        outcomes["projects"] = {
            "state": "failed", "code": "claude_fold_failed"}
        outcomes["daily"] = {
            "state": "failed", "code": "claude_fold_failed"}

    try:
        if "projects" in failures:
            raise failures["projects"]
        # #1059: observing memos, so a spelling first resolved on an
        # incremental tick is registered for the identity sweep too. A flip
        # bumps the generation in `base`, which forces the cold branch below
        # with a fresh memo in the same build.
        _sc = _cctally()._load_sibling("_lib_snapshot_cache")
        if incremental:
            project_mut = copy.deepcopy(prior["project_mut"])
            resolver_cache = _sc.observing_project_memo(prior["resolver_cache"])
            for row, priced_entry in zip(rows, prepared):
                _fold_projects_entry(
                    project_mut,
                    row,
                    resolver_cache=resolver_cache,
                    week_start=None,
                    priced_entry=priced_entry,
                )
        else:
            _sc.note_project_work("rangeFullRefolds")
            resolver_cache = _sc.observing_project_memo()
            project_mut = fold_projects_over_range(
                rows,
                resolver_cache=resolver_cache,
                priced_entries=prepared,
            )
        payload["projects"] = _project_aggregate_rows_from_folded(
            project_mut, legacy_labels)
    except Exception as exc:
        failures["projects"] = exc
        outcomes["projects"] = {
            "state": "failed", "code": "claude_fold_failed"}

    try:
        if "daily" in failures:
            raise failures["daily"]
        daily_accumulators = (
            copy.deepcopy(prior["daily_accumulators"])
            if incremental else {}
        )
        _fold_prepared_daily_entries(
            daily_accumulators, prepared, display_tz=display_tz)
        daily_buckets = _finalize_daily_accumulators(daily_accumulators)
        daily_rows = _build_daily_aggregate_rows_from_buckets(
            daily_buckets, now_utc=now_utc, display_tz=display_tz)
        c = _cctally()
        payload["daily"] = [
            c.daily_panel_row_to_wire(row) for row in daily_rows]
    except Exception as exc:
        failures["daily"] = exc
        outcomes["daily"] = {
            "state": "failed", "code": "claude_fold_failed"}

    if incremental:
        tail = prior["tail"]
        real_delta = [
            row for row in capture.delta_rows if row[2] != "<synthetic>"
        ]
        if real_delta:
            last = real_delta[-1]
            tail = (last[1], last[0])
    else:
        real_rows = [row for row in rows if row[2] != "<synthetic>"]
        tail = None
        if real_rows:
            last = real_rows[-1]
            tail = (last[1], last[0])

    if not failures:
        state = {
            "base": capture.base,
            "max_entry_id": capture.max_entry_id,
            "entry_mutation_seq": capture.entry_mutation_seq,
            "end_exclusive": capture.shared_end_exclusive,
            "tail": tail,
            "project_mut": project_mut,
            "daily_accumulators": daily_accumulators,
            "resolver_cache": resolver_cache,
        }
        _cctally()._load_sibling("_lib_snapshot_cache")._assert_owner()
        _CLAUDE_RANGE_AGGREGATE_MEMO["state"] = state

    try:
        if failures and not tolerate_leg_failures:
            raise next(iter(failures.values()))
    finally:
        # Each error's traceback holds this frame, and so its rows (#1104).
        failures.clear()
    if tolerate_leg_failures:
        return payload, outcomes
    return payload


def build_cached_claude_range_aggregates(
    conn,
    *,
    shared_start,
    shared_end_exclusive,
    now_utc,
    display_tz,
    legacy_labels,
    max_entry_id: "int | None" = None,
    entry_mutation_seq: "int | None" = None,
    generation: int = 0,
):
    """One-shot compatibility wrapper for non-pinned focused callers."""
    capture = capture_cached_claude_range_aggregates(
        conn,
        shared_start=shared_start,
        shared_end_exclusive=shared_end_exclusive,
        display_tz=display_tz,
        max_entry_id=max_entry_id,
        entry_mutation_seq=entry_mutation_seq,
        generation=generation,
    )
    return build_cached_claude_range_aggregates_from_capture(
        capture,
        now_utc=now_utc,
        display_tz=display_tz,
        legacy_labels=legacy_labels,
    )


def _aggregate_projects_week_raw(
    conn: "sqlite3.Connection",
    *,
    week_start: "dt.datetime",
    week_end: "dt.datetime",
    resolver_cache: dict,
) -> "tuple[dict, float, tuple | None]":
    """Full-window fold for one Monday-anchored subscription week, returning the
    RAW mutable ``mut`` (sessions kept as SETS, so the current-week accumulator
    can dedup across ticks), the entry-order ``week_total`` float, and the
    ``tail`` ``(ts_iso, id)`` of the last folded CURRENT-WEEK entry (``None``
    when no row folded).

    Shared by the finalizing ``_aggregate_projects_week`` wrapper (closed-week
    cache path) and the current-week accumulator's cold seed (#271 §20
    Codex-P1a — the finalized public shape discards the sessions SET into a
    count, so cold seeding needs the raw ``mut``). Byte-identical to the
    original single-loop aggregate: same ``timestamp_utc ASC, id ASC`` order,
    same per-row ``_fold_projects_entry`` arithmetic, same entry-order
    ``week_total`` left-fold.
    """
    mut: "dict[str, dict]" = {}
    week_total = _lib_exact_sum.money_zero()
    tail: "tuple | None" = None
    for row in _projects_iter_session_entries(
        conn, since=week_start, until=week_end,
    ):
        entry_cost = _fold_projects_entry(
            mut, row, resolver_cache=resolver_cache,
            week_start=week_start, week_end=week_end,
        )
        if entry_cost is None:
            continue
        week_total = _lib_exact_sum.money_add(week_total, entry_cost)
        tail = (row[1], row[0])  # (ts_iso, id)
    return mut, week_total, tail


def _finalize_projects_mut(mut: dict) -> "dict[str, _ProjWeekBucket]":
    """Finalize a raw ``mut`` (sessions SETS) into ``{bucket_path:
    _ProjWeekBucket}`` — ``sessions_count = len(sessions)``, the rest copied
    through. The public shape both the closed-week cache and the current-week
    accumulator return (#271 §20).
    """
    return {
        bp: _ProjWeekBucket(
            cost_usd=_lib_exact_sum.money_value(a["cost_usd"]),
            sessions_count=len(a["sessions"]),
            first_seen=a["first_seen"],
            last_seen=a["last_seen"],
            first_order=a["first_order"],
            first_id=a["first_id"],
            first_key=a["first_key"],
            session_ids=frozenset(a["sessions"]),
        )
        for bp, a in mut.items()
    }


def _aggregate_projects_week(
    conn: "sqlite3.Connection",
    *,
    week_start: "dt.datetime",
    week_end: "dt.datetime",
    resolver_cache: dict,
) -> "tuple[dict[str, _ProjWeekBucket], float]":
    """Aggregate one Monday-anchored subscription week's entry slice.

    Returns ``({bucket_path: _ProjWeekBucket}, week_total_cost)``. Byte-identical
    to the contribution the full-window walk in ``_build_projects_envelope``
    makes for this week: the per-week query returns entries in the same
    ``timestamp_utc ASC, id ASC`` order, filtered to those whose
    Monday-anchored week equals ``week_start``, so the per-bucket cost sum, the
    entry-order ``week_total`` sum, the session set, and the first/last-seen +
    SQL-first-entry captures all reproduce the full pass. ``week_end`` is the
    inclusive query bound (``<= ?``); the exact next-Monday boundary entry is
    fetched but filtered out (it belongs to the next week) — the next week's
    slice keeps it, so no entry is lost or double-counted.

    Thin wrapper over ``_aggregate_projects_week_raw`` + ``_finalize_projects_mut``
    (#271 §20 Codex-P1a); the public shape is unchanged for the closed-week
    cache path.
    """
    mut, week_total, _tail = _aggregate_projects_week_raw(
        conn, week_start=week_start, week_end=week_end,
        resolver_cache=resolver_cache,
    )
    return _finalize_projects_mut(mut), _lib_exact_sum.money_value(week_total)


#: #862 T9: the snapshot caches a projection-served build has cleared once.
#: A served value never reads or keeps its seq-gated cold cache, so that cache
#: is dropped the first time the projections serve after a cold build used it;
#: a later build without a cut (a provider rebuilding, a cut lost mid-build)
#: then rebuilds from scratch instead of serving rows whose deletes the
#: reconcile never saw.
_RM_COLD_CACHES_DROPPED: "set[str]" = set()


def _rm_drop_cold_cache(name: str, reset) -> None:
    # #862 §5.8: a request route's cut serves only that request; the cold
    # caches belong to the owner's builds, which retire them themselves.
    if _rm_query().in_route():
        return
    if name not in _RM_COLD_CACHES_DROPPED:
        reset()
        _RM_COLD_CACHES_DROPPED.add(name)


def _rm_projects_buckets(*, week_bounds, since_dt, until_dt, grid,
                         resolver_cache, conn=None):
    """#862 T9: ``(buckets, total_cost_by_week, key_by_bucket)`` in the
    full-window walk's shape, from the build's matching Claude cut, or
    ``MISS``.

    Membership is the walk's own: the instant's week under the grid's
    first-match ``week_for`` (or the Monday fallback), kept only when it is
    one of ``week_bounds`` (the SQL bounds are a widened candidate filter, so
    no text predicate applies). ``claude_project_intervals`` totals each week
    per raw project (``<synthetic>`` skipped) from the per raw-project slot
    rollup, and reads its session identities from the project session
    membership (``session_files.session_id`` when the file row carries one,
    else the path itself), so the read is bounded by the published projects,
    weeks and membership incidences, never by the paths behind them (#862
    F3, Amendment R5a). Each raw project resolves through the production
    resolver (#1059's live mapping); a ProjectKey depends on the raw project
    alone, so ``key_by_bucket`` takes the ProjectKey of the bucket's
    earliest raw project (first ``(ts_us, id)`` witness), the walk's
    first-seen row. Spec 4.2 item 1 (the Projects rows, totals and
    attributed-% census nodes): a bucket's and a week's cost are exact sums
    rounded once instead of left folds.

    A path whose ``session_files`` row has no ``session_id`` (the lazy
    backfill window) counts as its own session, by path, as the walk counts
    it (#862 F8)."""
    rmq = _rm_query()
    c = _cctally()
    end_by_week = {s: e for s, e in week_bounds}

    def owner(ts):
        if grid is not None:
            wstart = grid.week_for(ts)
            if wstart is None:
                return None
        else:
            wstart = _projects_week_start_monday_utc(ts)
        return wstart if wstart in end_by_week else None

    def read(cut):
        pieces = [
            piece._replace(text=None)
            for piece in rmq.owned_intervals(
                [(s, s, e) for s, e in week_bounds], owner,
                lo=since_dt, hi=until_dt)
        ]
        found = rmq.claude_project_intervals(cut, pieces, members=True,
                                             conn=conn)
        pkeys = {}
        for by_project in found.totals.values():
            for project in by_project:
                if project not in pkeys:
                    pkeys[project] = c._resolve_project_key(
                        project, "git-root", resolver_cache)
        first_by_project: dict = {}
        buckets: dict = {}
        total_cost_by_week: dict = {}
        for wstart in sorted(found.totals):
            by_project = found.totals[wstart]
            week = rmq.merge_totals(by_project.values())
            if not week.count:
                continue
            total_cost_by_week[wstart] = week.cost("auto", "ieee")
            week_members = found.members.get(wstart, {})
            grouped: dict = {}
            for project, totals in by_project.items():
                previous = first_by_project.get(project)
                if previous is None or totals.first < previous:
                    first_by_project[project] = totals.first
                grouped.setdefault(pkeys[project].bucket_path, []).append(
                    (project, totals))
            for bucket_path, members in grouped.items():
                merged = rmq.merge_totals(t for _p, t in members)
                sessions = set()
                for project, _t in members:
                    sessions.update(week_members.get(project, ()))
                earliest = min(members, key=lambda m: m[1].first)[0]
                buckets[(bucket_path, wstart)] = {
                    "key": pkeys[earliest],
                    "cost_usd": merged.cost("auto", "ieee"),
                    "sessions": sessions,
                    "first_seen": rmq.rm.ts_from_us(merged.first[0]),
                    "last_seen": rmq.rm.ts_from_us(merged.last[0]),
                }
        key_by_bucket: dict = {}
        for project in sorted(first_by_project,
                              key=lambda p: first_by_project[p]):
            key_by_bucket.setdefault(pkeys[project].bucket_path,
                                     pkeys[project])
        return buckets, total_cost_by_week, key_by_bucket
    return rmq.read_through("claude", read)


def _assemble_projects_via_cache(
    conn: "sqlite3.Connection",
    *,
    week_bounds: "list[tuple[dt.datetime, dt.datetime]]",
    cw_start: "dt.datetime",
    cw_end: "dt.datetime",
    cur_max_id: int,
    cur_max_seq: int,
    resolver_cache: "dict | None" = None,
) -> "tuple[dict, dict, dict]":
    """Flag-ON assembly (#269 §14 Win 2): recompute only the CURRENT week each
    warm tick; serve CLOSED weeks from the per-(project, week) cache on a hit and
    RECOMPUTE-AND-POPULATE on a miss (cold / Monday rollover / window slide,
    Codex-M4 P2). Returns ``(buckets, total_cost_by_week, key_by_bucket)`` in the
    exact shape the from-scratch walk produces, so the downstream disambiguation
    / attribution / trend assembly runs unchanged and byte-identically.

    #271 M4 (spec §20): the CURRENT week is no longer re-folded from scratch each
    warm tick — it goes through the single-slot ``accumulate_projects_current_week``
    accumulator, which folds only the changed-row delta (or finalizes the cached
    running ``mut`` unchanged on an empty-delta tick), byte-identically.
    ``cur_max_id`` is the tick's ``MAX(session_entries.id)`` (the regression
    backstop + pre-existing-row cold-refold trigger); ``cur_max_seq`` is the
    tick's ``MAX(mutation_seq)`` (the #270 §8 delta watermark, so an id-stable
    in-place finalization is caught). The accumulator is single-writer here (this
    runs only on the sync-thread ``use_projects_env_cache=True`` path).

    #1059: the memo is an OBSERVING memo (``resolver_cache`` when the caller
    supplies one), because every resolution here can be retained — by the
    current-week accumulator, a cold seed or a closed-week miss — and a
    retained resolution the identity sweep cannot see would keep a stale
    grouping until a restart.
    """
    c = _cctally()
    sc = c._load_sibling("_lib_snapshot_cache")
    if resolver_cache is None:
        resolver_cache = sc.observing_project_memo()
    buckets: dict = {}
    total_cost_by_week: dict = {}
    key_by_bucket: dict = {}
    # Reconstruct key_by_bucket by the GLOBAL first-seen SQL order
    # (timestamp_utc ASC, id ASC): per bucket_path, the argmin of
    # (first_order, first_id) across its assembled weeks (Codex-M4 P1).
    best_order: dict = {}

    def _merge_week(w, week_buckets, week_total):
        # `total_cost_by_week` mirrors the from-scratch dict, which is only
        # populated for weeks that had entries (an empty week stays absent and
        # falls back to `.get(w, 0.0)` downstream).
        if week_buckets:
            total_cost_by_week[w] = week_total
        for bp, wb in week_buckets.items():
            buckets[(bp, w)] = {
                "cost_usd": wb.cost_usd,
                # Window totals union these identities so a resumed session
                # crossing a reset is counted once. The range fallback serves
                # test/legacy constructors that predate ``session_ids``.
                "sessions": (
                    wb.session_ids
                    if wb.session_ids
                    else frozenset(
                        (w, index) for index in range(wb.sessions_count)
                    )
                ),
                "first_seen": wb.first_seen,
                "last_seen": wb.last_seen,
            }
            cand = (wb.first_order, wb.first_id)
            if bp not in best_order or cand < best_order[bp]:
                best_order[bp] = cand
                key_by_bucket[bp] = wb.first_key

    def _fetch_all_raw():
        return _aggregate_projects_week_raw(
            conn, week_start=cw_start, week_end=cw_end,
            resolver_cache=resolver_cache,
        )

    def _fetch_delta_rows(after_seq):
        # Index-seek the changed-row delta (mutation_seq > after_seq, #270 §8)
        # over the current-week window, then PRE-FILTER to genuine current-week
        # non-synthetic rows (mirrors _fold_projects_entry's membership filter) so
        # the accumulator's fold-order gate compares a REAL current-week entry as
        # rows[0]. Sort by (ts_iso, id) to reproduce the full pass's fold order
        # exactly (SQLite BINARY collation on the Z-normalized ISO string ==
        # Python str compare).
        out = []
        for r in _projects_iter_session_entries(
            conn, since=cw_start, until=cw_end, after_seq=after_seq,
        ):
            if r[2] == "<synthetic>":  # r[2] = model
                continue
            ts = parse_iso_datetime(r[1], "session_entries.timestamp_utc")
            if not (cw_start <= ts < cw_end):
                continue
            out.append(r)
        out.sort(key=lambda r: (r[1], r[0]))  # (ts_iso, id)
        return out

    # The cache identity below is `(start, end)`, while the spec named
    # "account, exact start, exact end". The account axis is omitted
    # deliberately, not by oversight: this panel always folds merged
    # (`_projects_week_grid` is called here with `account_key=None`), so
    # every entry in this cache was produced by the one merged read and two
    # scopes cannot collide in it. Adding a constant third component would
    # be a key that never varies. If the panel ever gains an account scope,
    # the axis has to be added at the same time — an account-scoped fold
    # served from a merged slot is a wrong answer, not a stale one.
    for w, w_end in week_bounds:
        if w == cw_start:
            week_buckets, week_total = sc.accumulate_projects_current_week(
                # #620 S1: the accumulator's identity is the INTERVAL. An
                # early reset that moves the current week's bounds must
                # cold-refold the slot rather than keep appending to a
                # running aggregate folded over the old window.
                week_key=sc.projects_env_week_key(cw_start, cw_end),
                cur_max_id=cur_max_id,
                cur_max_seq=cur_max_seq,
                fetch_all_raw=_fetch_all_raw,
                fetch_delta_rows=_fetch_delta_rows,
                finalize=_finalize_projects_mut,
                fold=lambda mut, row: _fold_projects_entry(
                    mut, row, resolver_cache=resolver_cache,
                    week_start=cw_start, week_end=cw_end,
                ),
            )
        else:
            week_iso = sc.projects_env_week_key(w, w_end)
            hit = sc.projects_env_week_get(week_iso)
            if hit is not None:
                week_buckets, week_total = hit
            else:
                # #1059 SD3: counted when attempted, so a raising compute is
                # still visible as work.
                sc.note_project_work("closedWeekComputes")
                week_buckets, week_total = _aggregate_projects_week(
                    conn, week_start=w, week_end=w_end,
                    resolver_cache=resolver_cache,
                )
                sc.projects_env_week_put(week_iso, week_buckets, week_total)
        _merge_week(w, week_buckets, week_total)
    return buckets, total_cost_by_week, key_by_bucket


def _projects_week_usage_rows(
    conn: "sqlite3.Connection", since_date: str, end_date: str,
) -> list:
    """The anchored, non-NULL weekly readings of the projects window, oldest
    capture first: ``(week_start_date, week_start_at, weekly_percent,
    captured_at_utc, id)`` for every week date in ``[since_date, end_date)``.

    The window holds ``weeks_back`` weeks of status-line readings, which is
    not a bound on a sorter, so the rows are ordered here rather than by an
    ``ORDER BY`` that built a temp b-tree over all of them on every build
    (#901 Q11). ``(captured_at_utc, id)`` is a total order — ``id`` is the
    primary key and ``captured_at_utc`` is NOT NULL TEXT, which Python
    compares in the same code-point order as SQLite's BINARY collation — so
    the result is exactly the former ``ORDER BY captured_at_utc ASC, id ASC``.
    """
    # #1218: one read unit for the column probe and the read, not the sort.
    with _store_access().read_group(conn):
        rows = conn.execute(
            " SELECT week_start_date, week_start_at, weekly_percent,"
            " captured_at_utc, id"
            " FROM weekly_usage_snapshots"
            # Held rows excluded: these rows feed `latest_usage_by_segment`,
            # which is a weekly read, and the pre-fetch must select the same
            # population the reducer would select for itself (#769 S11, #824).
            " WHERE week_start_date >= ? AND week_start_date < ?"
            " AND date(week_start_date) IS NOT NULL"
            " AND weekly_percent IS NOT NULL"
            + _cctally_core.weekly_held_exclusion(conn),
            (since_date, end_date),
        ).fetchall()
    rows.sort(key=lambda row: (row[3], row[4]))
    return rows


def _projects_content_revision_leg(conn: "sqlite3.Connection") -> str:
    """The Claude content revision memo leg read on ``conn`` (#1050) for a
    call without a dispatch leg (tests, the drill-down fallback).

    A ``current`` store's leg is its token. Any other state names itself, so a
    store with no revision tracking (a bare fixture database) memoizes exactly
    as it did before #1050 instead of missing on every call; the tick never
    takes this path, and its own dispatch leg on such a store is a fresh nonce.
    """
    import _lib_stats_content_revision as k
    try:
        revision = k.read_claude_content_revision(conn)
    except k.StatsContentRevisionUnreadable:
        return "?unreadable"
    if revision.state == k.STATE_CURRENT:
        return revision.token
    return f"?{revision.state}"


def _build_projects_envelope(
    conn: "sqlite3.Connection",
    *,
    now_utc: "dt.datetime",
    current_week: "Any | None" = None,
    weeks_back: int = 12,
    use_projects_env_cache: bool = False,
    content_revision_leg: "str | None" = None,
    project_resolver_cache: "dict | None" = None,
    use_envelope_memo: bool = True,
    stats_legs: "tuple | None" = None,
    anchor_rows=None,
) -> dict:
    """Build the ``projects.{current_week, trend}`` envelope block.

    ``stats_legs`` (#862): the dispatch signature's stats legs the build
    read (``_tui_week_index_legs``), which let the per-cycle capture bounds
    be reused while they hold; ``None`` recomputes them. ``anchor_rows``
    (#1218): the build attempt's shared ``BuildAnchorRows``.

    Reuses ``cmd_project``'s identity model — per-(``ProjectKey``, week)
    rollup over ``session_entries`` with display-key disambiguation via
    ``_project_disambiguate_labels`` — but emits the simpler envelope
    shape from spec §5.2 (no per-model breakdowns, no first/last seen
    per session, no per-row $/1%; just cost / attributed_pct / sessions).

    Week boundaries are the real subscription intervals (#620 S1 D1):
    ``_projects_week_grid`` derives them from ``_compute_subscription_weeks``,
    the same kernel ``cmd_project`` buckets by, so the two surfaces attribute
    the same projects over the same weeks. A ``weekly_usage_snapshots`` row
    is matched onto an interval by its ``week_start_at`` anchor, falling back
    to ``week_start_date`` for a legacy row that carries no anchor; a row
    that matches no interval contributes nothing, leaving ``attributed_pct``
    None rather than attributing over a mismatched population. Only a store
    with no anchored snapshot at all falls back to
    ``_projects_week_start_monday_utc``, which is what that function was
    written for.

    ``current_week`` is passed through opaquely — if non-None and carrying a
    ``.week_start_at`` UTC datetime, that instant selects which interval is
    the current week. None (the default) uses ``now_utc``.

    Determinism: same conn + same ``now_utc`` ⇒ byte-identical JSON
    (R-PROJ5 invariant). Per-tick memoized on
    ``(max(session_entries.id), max_wus_id, max(mutation_seq), cw_week_start,
    weeks_back)`` — the ``mutation_seq`` leg (#270 §7d) busts the memo on an
    id-stable in-place finalization.

    ``content_revision_leg`` (#1050 spec 4.5 item 7) is the dashboard tick's
    dispatch leg of the stats.db Claude content revision, read before this
    lookup; the memo key carries it, so an in-place ``weekly_percent``
    correction (which moves no ``MAX(id)``) rebuilds the envelope. ``None``
    reads it here, on ``conn``.

    #1059: ``project_resolver_cache`` is the resolver memo of the full-window
    walk, passed through to the cached assembly; ``None`` keeps a fresh plain
    dict (the walk) or an observing memo (the assembly). An owner build that
    retains this result passes an observing memo so the identity sweep sees
    every spelling. ``use_envelope_memo=False`` neither reads nor writes
    ``_PROJECTS_ENV_MEMO``, for request-thread callers.
    """
    c = _cctally()

    # ---- Pre-probe gate / memoization (spec §6.4) -----------------------
    # `attributed_pct` and trend `total_pct` are functions of
    # `weekly_usage_snapshots.weekly_percent`, which the throttled OAuth
    # refresh path can advance between session_entries writes. Probe
    # `MAX(weekly_usage_snapshots.id)` so the memo invalidates on that
    # surface too (mirrors the operational-error guard the attribution
    # SELECT uses below).
    with _store_access().read_group(conn):      # #1218: one read unit
        cur = conn.execute("SELECT COALESCE(MAX(id), 0) FROM session_entries")
        max_id = cur.fetchone()[0]
        stats_readable = True
        try:
            cur = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM weekly_usage_snapshots"
            )
            max_wus_id = cur.fetchone()[0]
        except sqlite3.OperationalError:
            max_wus_id = 0
            stats_readable = False
        # The store the segment bounds' memo is keyed by, read here so that a
        # reuse of them needs no read unit of its own.
        stats_file = None
        if stats_legs is not None:
            try:
                stats_file = next(
                    (str(row[2]) for row in conn.execute(
                        "PRAGMA database_list") if row[1] == "main"), None)
            except sqlite3.Error:
                pass        # the bounds read it themselves
        # #1050 spec 4.5 item 7: the attributed percentages are functions of the
        # stored `weekly_percent`, which a correction rewrites in place. The leg is
        # the dispatch's; a caller without one reads it here, before the lookup.
        # A connection with no stats tables publishes no stats-derived value, so
        # it keys on no leg; an untrusted or unreadable identity is a fresh nonce.
        if content_revision_leg is None:
            content_revision_leg = (
                _projects_content_revision_leg(conn) if stats_readable else "")
        # #270 (§7d, Codex-2b): this OUTER whole-envelope memo returns BEFORE the
        # inner per-(project, week) reconcile cache, so an id-stable in-place
        # finalization — which leaves MAX(id)/MAX(wus id) flat — would serve the
        # stale envelope regardless of the inner seq fix. Fold the mutation signal
        # into the memo key so it busts on any changed row. `MAX(mutation_seq)` is
        # read off the SAME `session_entries` surface as `max_id` (an id-stable
        # UPSERT advances it), index-backed by `idx_entries_mutation_seq`, and
        # degrades to 0 where the column is absent (old fixtures) — byte-identical.
        # Deliberately `MAX(mutation_seq)`, NOT the `cache_meta` counter the reconciles
        # read via `_entry_mutation_seq` (this conn is a project-detail view without a
        # `cache_meta` surface). The two are consistent — the counter is always
        # >= MAX(mutation_seq), and no row exists strictly between them at read time —
        # so do not "unify" them here (the divergence is intentional; see #270 §M3-1).
        try:
            cur = conn.execute(
                "SELECT COALESCE(MAX(mutation_seq), 0) FROM session_entries"
            )
            entry_mutation_seq = cur.fetchone()[0]
        except sqlite3.OperationalError:
            entry_mutation_seq = 0
    cw_key: "dt.datetime | None" = None
    if current_week is not None:
        cw_key = getattr(current_week, "week_start_at", None)
    # #862 T9: a build whose matching Claude cut will serve the buckets keys
    # the memo on that cut too. The probes above cannot see an interior
    # delete (it moves neither MAX(id) nor MAX(mutation_seq)), but every
    # source change advances the feed the cut reflects, so a projection-served
    # envelope never outlives the state it was read from; a key without a cut
    # never matches one with one, so a later cold build recomputes.
    rm_cut = (_rm_query().build_cut("claude")
              if use_projects_env_cache else None)
    rm_leg = None
    if rm_cut is not None:
        rm_pc = rm_cut.of("claude")
        rm_leg = (rm_cut.incarnation, rm_pc.generation, rm_pc.applied_seq,
                  rm_pc.feed_epoch)
    memo_key = (max_id, max_wus_id, entry_mutation_seq, cw_key, weeks_back,
                content_revision_leg, rm_leg,
                __import__("_lib_exact_sum").exact_money())
    cached = _PROJECTS_ENV_MEMO.get("value") if use_envelope_memo else None
    if cached is not None and _PROJECTS_ENV_MEMO.get("key") == memo_key:
        return cached

    # ---- Week-start anchor (current subscription week) ------------------
    # #620 S1 D1. The panel buckets cost into the REAL subscription
    # intervals — the ones `_compute_subscription_weeks` derives from the
    # retained reset anchors, and the ones `cmd_project` already buckets by.
    # `_projects_week_start_monday_utc` remains what its own docstring says
    # it is: the fallback for when no anchor is available. It used to be
    # applied to the anchor itself, which discarded the very thing it was
    # written to defer to, so the cost window and the quota window described
    # different intervals for every account whose reset is not exactly
    # Monday midnight UTC — in practice almost all of them.
    #
    # ``TuiCurrentWeek.week_start_at`` after ``_apply_midweek_reset_override``
    # is the in-week reset instant rather than the week's start. It is used
    # here only to locate the containing interval, never as a bucket key, so
    # a shifted value resolves to the same week the entry walk uses and no
    # activity is stranded. Regression:
    # ``tests/fixtures/dashboard/reset-week/`` +
    # ``test_current_week_rows_populated_after_midweek_reset``.
    anchor_instant = cw_key if cw_key is not None else now_utc
    grid = _projects_week_grid(
        conn, anchor_utc=anchor_instant, weeks_back=weeks_back,
        anchor_rows=anchor_rows,
    )
    cw_start = grid.week_for(anchor_instant) if grid is not None else None
    if cw_start is None:
        # No anchor covers `now` — the genuine fallback path, byte-identical
        # to the pre-#620 behaviour for a store with no anchored snapshots.
        grid = None
        cw_start = _projects_week_start_monday_utc(anchor_instant)
        cw_end = cw_start + dt.timedelta(days=7)
        week_bounds = [
            (
                cw_start - dt.timedelta(days=7 * (weeks_back - 1 - i)),
                cw_start - dt.timedelta(days=7 * (weeks_back - 2 - i)),
            )
            for i in range(weeks_back)
        ]
    else:
        cw_end = grid.end_for(cw_start)
        week_bounds = grid.window_ending_at(cw_start, weeks_back)

    # Week starts, oldest → newest, of length ``weeks_back``. Clamping to
    # actual history happens after the entry walk reveals what weeks
    # have any activity.
    weeks_full = [b[0] for b in week_bounds]
    end_by_week = {s: e for s, e in week_bounds}
    since_dt = week_bounds[0][0]
    until_dt = cw_end  # exclusive end; SQL is `>= since AND <= until`

    # ---- Bucket entries per (ProjectKey, week_start) --------------------
    # The three structures the downstream disambiguation / attribution /
    # trend assembly consume:
    #   buckets[(bucket_path, week_start)] -> {cost_usd, sessions, first/last_seen}
    #   total_cost_by_week[week_start]     -> attribution denominator
    #   key_by_bucket[bucket_path]         -> global first-seen ProjectKey
    # Flag ON (#269 §14 Win 2, sync-thread only): the CURRENT week is recomputed
    # fresh each warm tick; CLOSED weeks are served from the per-(project, week)
    # cache (hit) or recomputed-and-populated (miss). Flag OFF (CLI / tests /
    # HTTP-drill): the original single full-window walk, byte-unchanged.
    projected = _rm_query().MISS
    if use_projects_env_cache:
        # #862 T9: the build's matching cut serves the buckets from the
        # projections; without one, the per-(project, week) cache as before.
        projected = _rm_projects_buckets(
            week_bounds=week_bounds, since_dt=since_dt, until_dt=until_dt,
            grid=grid,
            resolver_cache=(
                {} if project_resolver_cache is None
                else project_resolver_cache))
    if projected is not _rm_query().MISS:
        buckets, total_cost_by_week, key_by_bucket = projected
        _rm_drop_cold_cache(
            "projects",
            c._load_sibling("_lib_snapshot_cache").reset_projects_env_state)
    elif use_projects_env_cache:
        _RM_COLD_CACHES_DROPPED.discard("projects")
        buckets, total_cost_by_week, key_by_bucket = _assemble_projects_via_cache(
            conn, week_bounds=week_bounds, cw_start=cw_start, cw_end=cw_end,
            cur_max_id=max_id, cur_max_seq=entry_mutation_seq,
            resolver_cache=project_resolver_cache,
        )
    else:
        # `_resolve_project_key` is the production resolver; we use git-root
        # mode (default for `cmd_project --group` absent) — matches the
        # CLI's default.
        _resolve_project_key = c._resolve_project_key
        resolver_cache: dict = (
            {} if project_resolver_cache is None else project_resolver_cache)
        c._load_sibling("_lib_snapshot_cache").note_project_work(
            "fullWindowProjectWalks")

        buckets = {}
        total_cost_by_week = {}
        # First-seen ProjectKey per bucket_path (feeds `_project_disambiguate_labels`).
        key_by_bucket = {}

        def _week_for(ts: dt.datetime) -> "dt.datetime | None":
            if grid is not None:
                wstart = grid.week_for(ts)
                if wstart is None:
                    return None
            else:
                wstart = _projects_week_start_monday_utc(ts)
            if wstart not in end_by_week:
                return None
            return wstart

        # Orphan handling: `_projects_iter_session_entries` LEFT JOINs
        # `session_files` so entries whose source_path has no
        # `session_files` row return `project_path = NULL`. Below,
        # `_resolve_project_key(None, ...)` maps that to the
        # `(unknown)` bucket — same identity the drill-down's explicit
        # orphan scan in `_project_detail_for_window` (see the
        # ``if unknown_bucket:`` branch around the
        # `orphan_cur` SELECT) collects via a NULL-side LEFT JOIN. The
        # two paths converge on the same `(unknown)` source_path set.
        for row in _projects_iter_session_entries(
            conn, since=since_dt, until=until_dt,
        ):
            (entry_id, ts_iso, model, input_tok, output_tok,
             cache_create, cache_read, cost_raw, source_path,
             session_id, project_path, cache_1h, speed) = row
            if model == "<synthetic>":
                continue
            # Parse timestamp; assume Z / +00:00 — production iterators do
            # the same via `parse_iso_datetime`.
            ts = parse_iso_datetime(ts_iso, "session_entries.timestamp_utc")
            wstart = _week_for(ts)
            if wstart is None:
                continue

            # Entry cost via the shared pricing chokepoint.
            entry_cost = _calculate_entry_cost(
                model,
                claude_usage_dict(   # #195 chokepoint
                    input_tokens=input_tok,
                    output_tokens=output_tok,
                    cache_creation_tokens=cache_create,
                    cache_read_tokens=cache_read,
                    cache_1h_tokens=cache_1h,
                    speed=speed,
                ),
                mode="auto",
                cost_usd=cost_raw,
                request_at=ts,
            )

            # Project-key identity (`git_root` mode = production default).
            pkey = _resolve_project_key(project_path, "git-root", resolver_cache)
            bkey = (pkey.bucket_path, wstart)
            b = buckets.get(bkey)
            if b is None:
                b = {
                    "key": pkey,
                    "cost_usd": _lib_exact_sum.money_zero(),
                    "sessions": set(),
                    "first_seen": ts,
                    "last_seen": ts,
                }
                buckets[bkey] = b
            b["cost_usd"] = _lib_exact_sum.money_add(b["cost_usd"], entry_cost)
            if session_id:
                b["sessions"].add(session_id)
            elif source_path:
                # Fallback: treat one source_path as one session when
                # session_files.session_id is NULL (lazy population).
                b["sessions"].add(source_path)
            if ts < b["first_seen"]:
                b["first_seen"] = ts
            if ts > b["last_seen"]:
                b["last_seen"] = ts
            total_cost_by_week[wstart] = _lib_exact_sum.money_add(
                total_cost_by_week.get(wstart, _lib_exact_sum.money_zero()),
                entry_cost,
            )
            # Remember first-seen ProjectKey for each bucket_path so the
            # disambiguator pass below sees consistent ProjectKey instances.
            if pkey.bucket_path not in key_by_bucket:
                key_by_bucket[pkey.bucket_path] = pkey
        # #862 §5.3a: each bucket and each week total is rounded once.
        for b in buckets.values():
            b["cost_usd"] = _lib_exact_sum.money_value(b["cost_usd"])
        total_cost_by_week = {
            w: _lib_exact_sum.money_value(total)
            for w, total in total_cost_by_week.items()
        }

    # ---- Load weekly_usage_snapshots for attribution --------------------
    # weekly_percent keyed by week_start (UTC datetime, Monday). We
    # match on `week_start_date` (date-only) since that's the canonical
    # cross-table key per the CLAUDE.md weekly handling notes.
    #
    # We use the LATEST snapshot per week_start_date — NOT MAX — because
    # the "weekly_percent is monotonic within a week" invariant breaks
    # on weeks that receive an in-place credit (see CLAUDE.md "In-place
    # 5h credit" / `week_reset_events` notes). MAX would lock attribution
    # to the pre-credit high-water mark even after Anthropic credits the
    # week back down, overstating Used % on the Projects panel/modal
    # forever. The "latest row" pattern matches `_select_last_known_snapshot`
    # (bin/cctally:1162-1168) and the doctor credited-week check
    # (bin/cctally:8706-8714).
    #
    # #750 S4 §2.2: the SQL no longer ranks rows away before Python sees
    # them. `ROW_NUMBER() OVER (PARTITION BY week_start_date ...)` kept
    # exactly ONE row per calendar date, and both cycles of a credited week
    # share that date, so the panel could never give the second cycle its own
    # reading however the Python below resolved intervals — #731's defect in
    # a different surface. Every anchored NON-NULL row now crosses into
    # Python, carrying `captured_at_utc` and `id`, and the shared reducer
    # applies the segment capture bounds and picks the latest inside each
    # cycle. NULL rows never erased the prior known value in the former
    # ascending fold, so they are still excluded. The date bounds keep
    # historical status-line ticks out of the scan. Do not LIMIT before
    # Python resolves legacy date keys: an unresolvable key must not evict a
    # valid rendered-week row (#620 S1 A3).
    weekly_pct_by_week: dict[dt.datetime, float] = {}
    try:
        rows = _projects_week_usage_rows(
            conn, since_dt.date().isoformat(), cw_end.date().isoformat())
    except sqlite3.OperationalError:
        # No weekly_usage_snapshots table — leaves attributed_pct = None
        # throughout (acceptable per spec §2.7).
        rows = []
    # (segment_key, captured_at_utc, id, weekly_percent) for the reducer, plus
    # the interval each segment key belongs to so the result can be keyed the
    # way this function's consumers already key it.
    reducer_rows: list = []
    start_by_segment_key: dict = {}
    fallback_rows: list = []
    for week_date_str, week_start_at, weekly_pct, captured_at, row_id in rows:
        try:
            wd = dt.date.fromisoformat(week_date_str)
        except (TypeError, ValueError):
            continue
        wstart: "dt.datetime | None" = None
        if grid is not None:
            # #620 S1 D1. Resolve the row onto the SAME interval the entry
            # walk buckets into, so the numerator, the denominator and this
            # percentage are all taken from one half-open window before the
            # multiplication below.
            if week_start_at:
                try:
                    anchor = parse_iso_datetime(
                        week_start_at, "weekly_usage_snapshots.week_start_at",
                    ).astimezone(dt.timezone.utc)
                except (TypeError, ValueError):
                    anchor = None
                if anchor is not None:
                    wstart = grid.week_for(anchor)
            if wstart is None:
                # A legacy row carrying only the date-only boundary. One
                # shared interval still serves both the cost and the
                # percentage; taking them from different intervals is never
                # acceptable, so an unresolvable row contributes nothing and
                # `attributed_pct` stays None (#620 S1 A3).
                wstart = grid.start_for_date(wd)
            if wstart is None:
                continue
            segment = grid.segment_for(wstart)
            if segment is None:
                # An interval the grid knows without a segment record behind
                # it (the seven-day padding `window_ending_at` produces). It
                # cannot carry capture bounds, so it keeps the last-capture
                # rule the fold already applied.
                fallback_rows.append((wstart, captured_at, row_id, weekly_pct))
                continue
            # The row's `week_start_at` anchor names the WEEK, never the
            # cycle: every capture of a credited week carries the week's
            # unchanged anchor, so resolving it to one interval would hand
            # both cycles' observations to the head and leave the tail empty.
            # The row is offered to every segment of that week and the
            # reducer's half-open capture bounds decide which cycle owns it —
            # exactly one does, because the bounds are contiguous and
            # disjoint (#750 S4 §1.2).
            for sibling in grid.segments_for_week(segment.start_date):
                try:
                    sibling_start = parse_iso_datetime(
                        sibling.start_ts, "projects segment.start_ts",
                    ).astimezone(dt.timezone.utc)
                except (TypeError, ValueError):
                    continue
                start_by_segment_key[sibling.segment_key] = sibling_start
                reducer_rows.append(
                    (sibling.segment_key, captured_at, row_id, weekly_pct))
            continue
        # No anchor anywhere in the store: the genuine Monday fallback.
        wstart = _projects_week_start_monday_utc(dt.datetime.combine(
            wd, dt.time(0, 0, 0), tzinfo=dt.timezone.utc,
        ))
        fallback_rows.append((wstart, captured_at, row_id, weekly_pct))

    # The bound-and-latest decision is the SHARED one (#750 S4 §2.1): the CLI
    # and this panel resolve a cycle's percentage through one implementation,
    # so they cannot answer the same question differently. The rows were
    # fetched and resolved here because only this function knows the interval
    # grid; the reducer is handed them rather than opening a second read
    # against a connection that already holds a transaction.
    if reducer_rows and grid is not None and grid.segments:
        # #1218: bounds the memo still holds read nothing, so open no unit.
        with _store_access().read_group(conn):
            bounds = _cctally_core.segment_capture_bounds(
                conn, grid.segments, account_key=None, memo_legs=stats_legs,
                store=stats_file)
        for segment_key, pct in c.latest_usage_by_segment(
            conn, grid.segments, account_key=None, rows=reducer_rows,
            bounds=bounds,
        ).items():
            wstart = start_by_segment_key.get(segment_key)
            if wstart is not None and pct is not None:
                weekly_pct_by_week[wstart] = float(pct)
    for wstart, _captured, _row_id, weekly_pct in fallback_rows:
        if weekly_pct is not None:
            weekly_pct_by_week[wstart] = float(weekly_pct)

    # ---- Disambiguate display_keys across the union of projects --------
    # `_project_disambiguate_labels` expects a list of dicts each with a
    # `key` field that's a ProjectKey. Sort by bucket_path for stable
    # indexing.
    bucket_paths_sorted = sorted(key_by_bucket.keys())
    disambig_rows = [
        {"key": key_by_bucket[bp]} for bp in bucket_paths_sorted
    ]
    augmented_by_idx = c._project_disambiguate_labels(disambig_rows)
    display_key_by_bucket: dict[str, str] = {}
    for idx, bp in enumerate(bucket_paths_sorted):
        pkey = key_by_bucket[bp]
        display_key_by_bucket[bp] = augmented_by_idx.get(
            idx, pkey.display_key,
        )

    # ---- Determine actual weeks emitted (clamp to history) -------------
    weeks_with_activity = sorted(
        ws for ws in {ws for (_bp, ws) in buckets.keys()}
    )
    if weeks_with_activity:
        # Window = inclusive [oldest_active_week, cw_start]. Always emits
        # cw_start (panel + trend share the same current_week column).
        # Keyed by the SAME rule as the current week (#620 S1 D1) — the
        # subscription intervals themselves, not a seven-day walk, because
        # a mixed keying inside one panel is the defect restated.
        oldest = min(weeks_with_activity[0], cw_start)
        trend_weeks = [w for w in weeks_full if oldest <= w <= cw_start]
    else:
        trend_weeks = [cw_start]

    # ---- current_week.rows ---------------------------------------------
    cw_rows = []
    cw_pct = weekly_pct_by_week.get(cw_start)
    cw_total_cost = total_cost_by_week.get(cw_start, 0.0)
    for bp in bucket_paths_sorted:
        b = buckets.get((bp, cw_start))
        if b is None:
            continue
        if cw_pct is not None and cw_total_cost > 0:
            attributed = (b["cost_usd"] / cw_total_cost) * cw_pct
        else:
            attributed = None
        cw_rows.append({
            "key":              display_key_by_bucket[bp],
            "bucket_path":      bp,
            # NOTE: NOT rounded — `round(..., 6)` introduces ~1e-6 error
            # that breaks the R-PROJ1/R-PROJ2 1e-9 reconcile tolerance.
            # The JSON serializer emits up to 17 significant digits;
            # network bandwidth is negligible (KB-scale payloads).
            "cost_usd":         b["cost_usd"],
            "attributed_pct":   attributed,
            "sessions_count":   len(b["sessions"]),
        })
    # Desc by cost (ties broken by key for byte-stability across runs).
    cw_rows.sort(key=lambda r: (-r["cost_usd"], r["key"]))

    cw_block = {
        "week_label":      _projects_week_label(cw_start),
        "week_start_date": cw_start.date().isoformat(),
        "week_start_at":   _iso_z(cw_start),
        "total_cost_usd":  cw_total_cost,
        "rows":            cw_rows,
    }

    # ---- trend.weeks[] + trend.projects[] ------------------------------
    trend_weeks_blocks = []
    for w in trend_weeks:
        wpct = weekly_pct_by_week.get(w)
        trend_weeks_blocks.append({
            "week_start_date": w.date().isoformat(),
            # #750 S4 §3.1/§3.5: the instant, additive, so a consumer can
            # tell two cycles of a credited week apart. `week_start_date` is
            # the shared join key and cannot; `ProjectsTrendChart` keys its
            # x-axis on this.
            "week_start_at":   _iso_z(w),
            "week_label":      _projects_week_label(w),
            "total_cost_usd":  total_cost_by_week.get(w, 0.0),
            "total_pct":       wpct,
        })

    trend_projects = []
    for bp in bucket_paths_sorted:
        weekly_cost: list[float] = []
        weekly_pct_arr: list[float | None] = []
        sessions_per_week: list[int] = []
        first_seen_per_week: list[str | None] = []
        last_seen_per_week: list[str | None] = []
        for w in trend_weeks:
            b = buckets.get((bp, w))
            if b is None:
                weekly_cost.append(0.0)
                weekly_pct_arr.append(None)
                sessions_per_week.append(0)
                first_seen_per_week.append(None)
                last_seen_per_week.append(None)
                continue
            week_total = total_cost_by_week.get(w, 0.0)
            week_pct = weekly_pct_by_week.get(w)
            if week_pct is not None and week_total > 0:
                attributed = (b["cost_usd"] / week_total) * week_pct
            else:
                attributed = None
            weekly_cost.append(b["cost_usd"])
            weekly_pct_arr.append(attributed)
            sessions_per_week.append(len(b["sessions"]))
            first_seen_per_week.append(_iso_z(b["first_seen"]))
            last_seen_per_week.append(_iso_z(b["last_seen"]))
        session_counts_by_window: dict[str, int] = {}
        for window_weeks in PROJECT_WINDOW_WEEKS_CHOICES:
            selected_weeks = trend_weeks[-window_weeks:]
            # Cached real buckets contribute string identities; the
            # source-compatible fallback contributes opaque tuple identities.
            window_sessions: set[object] = set()
            for selected_week in selected_weeks:
                selected_bucket = buckets.get((bp, selected_week))
                if selected_bucket is not None:
                    window_sessions.update(selected_bucket["sessions"])
            session_counts_by_window[str(window_weeks)] = len(
                window_sessions,
            )
        # Skip projects with zero total cost across the entire window
        # (the bucket-loop only enters projects that have at least one
        # entry, so this is mainly a safety check).
        if all(c == 0.0 for c in weekly_cost):
            continue
        trend_projects.append({
            "key":                 display_key_by_bucket[bp],
            "bucket_path":         bp,
            "weekly_cost":         weekly_cost,
            "weekly_pct":          weekly_pct_arr,
            "sessions_per_week":   sessions_per_week,
            "session_counts_by_window": session_counts_by_window,
            "first_seen_per_week": first_seen_per_week,
            "last_seen_per_week":  last_seen_per_week,
        })
    # Stable sort: desc by total window cost, ties broken by key.
    trend_projects.sort(
        key=lambda p: (-stable_sum(p["weekly_cost"]), p["key"]),
    )

    trend_block = {
        "window_weeks": len(trend_weeks),
        "weeks":        trend_weeks_blocks,
        "projects":     trend_projects,
    }

    result = {
        "current_week": cw_block,
        "trend":        trend_block,
    }
    if use_envelope_memo:
        _PROJECTS_ENV_MEMO["key"] = memo_key
        _PROJECTS_ENV_MEMO["value"] = result
    return result


def _rm_project_detail_rows(bucket_path: str, bounds, resolver_cache: dict):
    """#862 T12 (§5.8): the entry rows of ``bucket_path`` inside the
    half-open ``bounds`` (the cold walk's columns, unordered) over a request
    route's (or a build's) matching Claude cut; ``MISS`` without one. The
    raw projects present in the window's slots are resolved through the
    production resolver (#1059's live mapping, as the Projects panel groups
    them), and only those of this bucket are read. When the window names
    none of them, no rows (``[]``) if some path of the bucket holds entries
    at all (decided over the distinct raw projects, ``claude_path_projects``,
    never every ``session_files`` row), else None: the cold walk then
    decides between the empty drill and a zero one."""
    rmq = _rm_query()
    c = _cctally()
    spans = [(rmq.to_us(start), rmq.to_us(end)) for start, end in bounds]

    def read(cut):
        projects = [
            project for project in sorted(
                rmq.claude_window_projects(cut, spans),
                key=lambda p: (p is None, p or ""))
            if c._resolve_project_key(
                project, "git-root", resolver_cache).bucket_path == bucket_path
        ]
        if not projects:
            if any(c._resolve_project_key(
                    project, "git-root", resolver_cache).bucket_path
                    == bucket_path
                    for project in rmq.claude_path_projects(cut)):
                return []
            return None
        return rmq.claude_project_detail_rows(cut, projects, spans)
    return rmq.read_through("claude", read)


def _project_detail_for_window(
    conn: "sqlite3.Connection",
    *,
    project_key: str,
    weeks_back: int,
    now_utc: "dt.datetime",
    current_week: "Any | None" = None,
    projects_envelope: "dict | None" = None,
) -> "dict | None":
    """Build the drill payload for ``GET /api/project/<key>?weeks=N``
    (spec §5.3).

    Resolves ``project_key`` against the same disambiguated display
    keys the envelope emits. Returns ``None`` on miss → caller maps to
    HTTP 404. Top-N sessions by ``last_activity`` desc (cap=5 per spec
    §5.3); models list is desc by cost. ``window_attributed_pct`` is
    the across-window sum of ``(project_cost_in_week / week_total) *
    week_pct`` — ``None`` when no contributing week has a snapshot.

    Identity invariant (CLAUDE.md spec §9.2 R-PROJ3 + Codex F6):
    ``project_key`` is matched against the DISAMBIGUATED display_key
    (`foo (repos)` etc.), NOT a substring filter — the CLI
    ``--project <pattern>`` form does NOT reliably round-trip
    disambiguated keys. The reconcile harness asserts this by
    ``bucket_path`` identity, not pattern.

    Performance — two layered optimizations make this O(project-rows-
    in-window) instead of O(all-rows-in-window):

    1. ``projects_envelope`` (HTTP path passes ``snap.projects_envelope``):
       reuse the sync thread's already-built envelope for the
       ``project_key`` → ``bucket_path`` resolution and the trend-pct
       lookup, instead of rebuilding. On an active dashboard, the
       per-process memo on ``_build_projects_envelope`` invalidates
       every time ``session_entries.id`` advances — between the sync
       tick and the user's click, that's almost always — so the memo
       saves nothing on the HTTP path. Plumbing the snapshot's
       envelope through skips ~1-2s of redundant work per drill.

    2. SQL-side bucket filter: resolve ``bucket_path`` → set of
       ``session_files.path`` once (cheap — ``session_files`` is
       ~8k rows vs ``session_entries`` 150k+), stage into a TEMP TABLE,
       and INNER JOIN the entries walk so the engine only touches this
       project's rows. Eliminates the Python-side
       ``if pkey.bucket_path != bucket_path: continue`` filter that
       previously discarded ~99% of rows after paying for parse +
       resolve + cost-compute on each.
    """
    c = _cctally()

    # Resolve the projects envelope: prefer the snapshot-provided one
    # (sync thread already built it for this tick) over rebuilding
    # locally. ``None`` keeps the legacy behavior for callers that
    # don't have a snapshot (tests, the reconcile harness).
    if projects_envelope is not None:
        env = projects_envelope
    else:
        # #1059: this fallback runs on a request thread (the `/api/project`
        # handler passes `None` after a failed envelope build), so it must
        # neither read nor write the owner's process-wide envelope memo.
        env = _build_projects_envelope(
            conn,
            now_utc=now_utc,
            current_week=current_week,
            weeks_back=weeks_back,
            use_envelope_memo=False,
        )

    # Resolve project_key → bucket_path via the envelope's identity map.
    bucket_path: "str | None" = None
    matching_trend: "dict | None" = None
    for tp in env["trend"]["projects"]:
        if tp["key"] == project_key:
            bucket_path = tp["bucket_path"]
            matching_trend = tp
            break
    if bucket_path is None:
        # The project may have shown up in current_week (panel only)
        # but had 0 cost across the window — fall back to that.
        for r in env["current_week"]["rows"]:
            if r["key"] == project_key:
                bucket_path = r["bucket_path"]
                break
    if bucket_path is None:
        return None

    # ---- Window bounds, from the envelope's own current-week anchor ----
    # That anchor is the account's real subscription week start; the
    # Monday-midnight snap is only the no-anchor fallback (#620).
    cw_start = parse_iso_datetime(
        env["current_week"]["week_start_at"],
        "projects.current_week.week_start_at",
    ).astimezone(dt.timezone.utc)

    # The drill resolves the SAME interval union its panel resolved, by
    # rebuilding the panel's grid rather than stepping back in seven-day
    # multiples. Subscription reset shifts can leave gaps between buckets;
    # the outer start/end pair is only a candidate-query bound, while
    # ``window_intervals`` is the authoritative membership contract.
    # `_ProjectsWeekGrid` exists because a drifted reset day produces a
    # genuinely short week: on `non-monday-anchor` at `weeks_back=4` the grid
    # starts the window at 2026-03-27T09:00Z while a seven-day walk yields
    # 2026-03-26T09:00Z, and an early reset that shortens the current week
    # would likewise leave a `cw_start + 7d` end counting cost past the
    # week's real end. `window_start_at` / `window_end_at` publish these
    # bounds to the client as authoritative, so a divergence here renders a
    # window the panel never computed.
    #
    # The grid is rebuilt from the PANEL'S OWN anchor, not from `cw_start`.
    # `_projects_week_grid` derives its provisional range from an ISO-Monday
    # snap of whatever anchor it is handed, and `cw_start` is the interval
    # START while the panel anchors on `current_week.week_start_at` — which
    # after `_apply_midweek_reset_override` is the in-week reset instant and
    # can sit up to a week later. The two therefore snap to different Mondays
    # and `_compute_subscription_weeks` can pick a different extrapolation
    # anchor for each, so window equality would rest on a coincidence rather
    # than on the two surfaces asking the same question. `cw_start` remains
    # the anchor `window_ending_at` walks back from, because that walk needs
    # an interval start.
    panel_anchor = getattr(current_week, "week_start_at", None)
    if not isinstance(panel_anchor, dt.datetime):
        panel_anchor = now_utc
    detail_grid = _projects_week_grid(
        conn, anchor_utc=panel_anchor, weeks_back=weeks_back,
    )
    detail_bounds = (
        detail_grid.window_ending_at(cw_start, weeks_back)
        if detail_grid is not None else []
    )
    if detail_bounds:
        since_dt = detail_bounds[0][0]
        until_dt = detail_bounds[-1][1]
    else:
        # No anchor covers this start — the same no-anchor tail the panel
        # falls back to, where the seven-day assumption is the right one.
        since_dt = cw_start - dt.timedelta(days=7 * (weeks_back - 1))
        until_dt = cw_start + dt.timedelta(days=7)
        detail_bounds = [(since_dt, until_dt)]
    detail_bounds_utc = [
        (
            start.astimezone(dt.timezone.utc),
            end.astimezone(dt.timezone.utc),
        )
        for start, end in detail_bounds
    ]
    window_intervals = [
        {"start_at": _iso_z(start), "end_at": _iso_z(end)}
        for start, end in detail_bounds_utc
    ]
    since_iso = since_dt.astimezone(dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    until_iso = until_dt.astimezone(dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    # SQL candidate bound, NOT the published one. Ingestion stores
    # `timestamp_utc` as `…+00:00` while these bounds are spelled `…Z`, and
    # SQLite compares that column lexically with `+` (0x2B) below `Z` (0x5A).
    # So the lower bound drops an entry sitting exactly on it and the upper
    # bound admits one sitting exactly on it — an asymmetry in both
    # directions. Widening the lower bound by a second makes SQL an outward
    # candidate filter at both ends; the half-open membership test is then
    # enforced on the PARSED datetime in the entry loop, which is the only
    # place it can be stated honestly.
    since_sql_iso = (
        since_dt.astimezone(dt.timezone.utc) - dt.timedelta(seconds=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    # #862 T12 (§5.8): over a request route's matching Claude cut, the
    # window's entry rows come from the projections by windowed identity
    # enumeration (`_rm_project_detail_rows`): neither expired paths nor rows
    # outside the requested window are read. Without a cut the cold walk
    # below runs.
    resolver_cache: dict = {}
    projected = _rm_project_detail_rows(
        bucket_path, detail_bounds_utc, resolver_cache)
    # None: no path holding entries resolves to the bucket the published
    # envelope named (its entries were all removed since, or a regroup moved
    # them). Whether a `session_files` row without entries still does is
    # the cold walk's to decide (an empty drill or a zero one), so it runs.
    if projected is not None and projected is not _rm_query().MISS:
        entries_cur = sorted(
            (row for row in projected
             if since_sql_iso <= str(row[1]) <= until_iso),
            key=lambda row: (str(row[1]), int(row[0])))
    else:
        # ---- Build bucket → source_paths map for SQL-side scoping ----------
        # Walk session_files (~8k rows) once instead of session_entries
        # (~150k+ rows). _resolve_project_key gets called at most ~distinct-
        # project_paths times (~127 on real DBs) instead of once per entry,
        # and most of that is hashmap lookups via resolver_cache.
        _resolve_project_key_fn = c._resolve_project_key
        unknown_bucket = bucket_path == "(unknown)"
        bucket_source_paths: set[str] = set()
        sf_cur = conn.execute(
            "SELECT path, project_path FROM session_files"
        )
        for sf_path, sf_project_path in sf_cur:
            pkey = _resolve_project_key_fn(
                sf_project_path, "git-root", resolver_cache,
            )
            if pkey.bucket_path == bucket_path:
                bucket_source_paths.add(sf_path)
        if unknown_bucket:
            # session_entries rows whose source_path has no session_files
            # row at all LEFT-JOIN to NULL project_path → resolve to
            # ``(unknown)`` via _resolve_project_key. session_files-only
            # scan misses those.
            #
            # This explicit orphan scan is the drill-down's mirror of the
            # envelope's implicit orphan path: the envelope walk in
            # `_build_projects_envelope` (see the `_projects_iter_session_entries`
            # loop above) routes the same orphan source_paths through the
            # LEFT-JOIN→NULL→`_resolve_project_key(None, ...)` chain into the
            # ``(unknown)`` bucket. Both surfaces converge on the same
            # source_path set so envelope row counts/costs and drill row
            # counts/costs reconcile.
            orphan_cur = conn.execute(
                "SELECT DISTINCT e.source_path "
                "FROM session_entries e "
                "LEFT JOIN session_files sf ON sf.path = e.source_path "
                "WHERE sf.path IS NULL AND e.source_path IS NOT NULL"
            )
            for (sp,) in orphan_cur:
                bucket_source_paths.add(sp)

        if not bucket_source_paths:
            # Project visible in envelope but no contributing source_paths
            # for this conn (rare edge — e.g. an envelope built off a
            # different conn). Emit an empty drill so the 404 path stays
            # reserved for "key unknown."
            return {
                "key":                    project_key,
                "bucket_path":            bucket_path,
                "window_weeks":           weeks_back,
                "window_start_at":        since_iso,
                "window_end_at":          until_iso,
                "window_intervals":       window_intervals,
                "window_cost_usd":        0.0,
                "window_attributed_pct":  None,
                "models":                 [],
                "sessions":               [],
                "models_total":           0,
                "sessions_total":         0,
            }

        # Stage bucket source_paths into a TEMP TABLE so the entries walk
        # can INNER JOIN an indexed lookup. ``IN (?, ?, ?, ...)`` would
        # collide with SQLite's parameter cap (~999 bindings) on heavy
        # multi-cwd projects. DROP-then-CREATE makes the function
        # re-entrant on a reused conn (the HTTP handler closes the conn
        # per request, but tests share conns across calls).
        conn.execute("DROP TABLE IF EXISTS temp._drill_paths")
        conn.execute(
            "CREATE TEMP TABLE _drill_paths(path TEXT PRIMARY KEY)"
        )
        conn.executemany(
            "INSERT OR IGNORE INTO _drill_paths(path) VALUES (?)",
            [(p,) for p in bucket_source_paths],
        )

        # ---- Walk session_entries (project-scoped) once -------------------
        # INNER JOIN to _drill_paths drops every row whose source_path
        # doesn't belong to this bucket. The Python-side filter that
        # previously discarded ~99% of rows post-resolve is gone.
        entries_cur = conn.execute(
            "SELECT e.id, e.timestamp_utc, e.model, e.input_tokens, "
            "       e.output_tokens, e.cache_create_tokens, "
            "       e.cache_read_tokens, e.cost_usd_raw, e.source_path, "
            "       sf.session_id, sf.project_path, e.cache_create_1h_tokens, "
            "       e.speed "
            "FROM session_entries e "
            "INNER JOIN _drill_paths dp ON dp.path = e.source_path "
            "LEFT JOIN session_files sf ON sf.path = e.source_path "
            "WHERE e.timestamp_utc >= ? AND e.timestamp_utc <= ? "
            "ORDER BY e.timestamp_utc ASC, e.id ASC",
            (since_sql_iso, until_iso),
        )

    # Per-model rollup: {model -> {cost_usd, sessions, in, out, cache_*}}
    models: dict[str, dict] = {}
    # Per-session rollup: {session_id -> {cost_usd, last_activity,
    #                                     started_at, primary_model}}
    sessions: dict[str, dict] = {}
    # Aggregate scalars across the window. #862 F10: the window, per-model
    # and per-session costs are money nodes (former left folds); on the
    # project route (exact money) each is its exact sum rounded once.
    _money_add = _lib_exact_sum.money_add
    window_cost = _lib_exact_sum.money_zero()
    window_input_t = 0
    window_output_t = 0

    for row in entries_cur:
        (entry_id, ts_iso, model, input_tok, output_tok,
         cache_create, cache_read, cost_raw, source_path,
         session_id, project_path, cache_1h, speed) = row
        if model == "<synthetic>":
            continue
        # No need to call _resolve_project_key here — the INNER JOIN
        # on _drill_paths already restricted the result set to entries
        # whose source_path belongs to this bucket.
        ts = parse_iso_datetime(ts_iso, "session_entries.timestamp_utc")
        # The half-open membership test. The SQL bounds above are a widened
        # candidate filter that admits a second on each side, because the
        # column's stored offset spelling and the bound's spelling do not
        # compare the way the interval means; this is where the interval is
        # actually decided.
        ts_utc = ts.astimezone(dt.timezone.utc)
        if not any(
            interval_start <= ts_utc < interval_end
            for interval_start, interval_end in detail_bounds_utc
        ):
            continue
        entry_cost = _calculate_entry_cost(
            model,
            claude_usage_dict(   # #195 chokepoint
                input_tokens=input_tok,
                output_tokens=output_tok,
                cache_creation_tokens=cache_create,
                cache_read_tokens=cache_read,
                cache_1h_tokens=cache_1h,
                speed=speed,
            ),
            mode="auto",
            cost_usd=cost_raw,
            request_at=ts,
        )
        window_cost = _money_add(window_cost, entry_cost)
        window_input_t += int(input_tok or 0)
        window_output_t += int(output_tok or 0)

        # Per-model rollup.
        m = models.get(model)
        if m is None:
            m = {
                "model":          model,
                "cost_usd":       _lib_exact_sum.money_zero(),
                "sessions":       set(),
                "tokens_input":   0,
                "tokens_output":  0,
            }
            models[model] = m
        m["cost_usd"] = _money_add(m["cost_usd"], entry_cost)
        m["tokens_input"] += int(input_tok or 0)
        m["tokens_output"] += int(output_tok or 0)
        if session_id:
            m["sessions"].add(session_id)
        elif source_path:
            m["sessions"].add(source_path)

        # Per-session rollup.
        sid = session_id or source_path
        if not sid:
            continue
        s = sessions.get(sid)
        if s is None:
            s = {
                "session_id":       sid,
                "started_at":       ts,
                "last_activity_at": ts,
                "primary_model":    model,
                "cost_usd":         _lib_exact_sum.money_zero(),
            }
            sessions[sid] = s
        else:
            if ts < s["started_at"]:
                s["started_at"] = ts
            if ts > s["last_activity_at"]:
                s["last_activity_at"] = ts
        s["cost_usd"] = _money_add(s["cost_usd"], entry_cost)

    window_cost = _lib_exact_sum.money_value(window_cost)
    for _node in (*models.values(), *sessions.values()):
        _node["cost_usd"] = _lib_exact_sum.money_value(_node["cost_usd"])

    # Models desc by cost (ties broken by model name for stability).
    models_list = sorted(
        models.values(),
        key=lambda m: (-m["cost_usd"], m["model"]),
    )
    models_out = []
    for m in models_list:
        models_out.append({
            "model":          m["model"],
            "cost_usd":       m["cost_usd"],
            "sessions_count": len(m["sessions"]),
            "tokens_input":   m["tokens_input"],
            "tokens_output":  m["tokens_output"],
        })

    # Sessions: top-5 by last_activity_at desc (per spec §5.3).
    sessions_sorted = sorted(
        sessions.values(),
        key=lambda s: s["last_activity_at"],
        reverse=True,
    )
    sessions_out = []
    for s in sessions_sorted[:5]:
        sessions_out.append({
            "session_id":       s["session_id"],
            "started_at":       _iso_z(s["started_at"]),
            "last_activity_at": _iso_z(s["last_activity_at"]),
            "primary_model":    s["primary_model"],
            "cost_usd":         s["cost_usd"],
        })

    # window_attributed_pct: prefer the trend projection (already
    # computed correctly). Sum across weeks within the requested
    # ``weeks_back`` window; None when all contributing weeks lack
    # snapshots.
    #
    # IMPORTANT: when the HTTP path reuses ``snap.projects_envelope``
    # (built by the sync thread with ``weeks_back=12``),
    # ``matching_trend["weekly_pct"]`` is always a 12-element array even
    # when the drill is requested with ``?weeks=1|4|8``. Slice to the
    # trailing ``weeks_back`` entries — same pattern as
    # ``snapshot_to_share_envelope`` at line 1629 — so the answer doesn't
    # depend on whether the envelope was rebuilt or reused.
    win_pct: "float | None" = None
    if matching_trend is not None:
        weekly_pct_arr = matching_trend.get("weekly_pct") or []
        n = len(weekly_pct_arr)
        take = min(weeks_back, n) if n > 0 else 0
        sliced = weekly_pct_arr[-take:] if take > 0 else []
        wp = [p for p in sliced if p is not None]
        if wp:
            win_pct = stable_sum(wp)

    # Best-effort cleanup of the per-call TEMP TABLE so a reused conn
    # doesn't carry path state into the next drill (tests share conns;
    # production HTTP closes the conn so this is a no-op there).
    try:
        conn.execute("DROP TABLE IF EXISTS temp._drill_paths")
    except sqlite3.Error:
        pass

    return {
        "key":                    project_key,
        "bucket_path":            bucket_path,
        "window_weeks":           weeks_back,
        "window_start_at":        since_iso,
        "window_end_at":          until_iso,
        "window_intervals":       window_intervals,
        "window_cost_usd":        window_cost,
        "window_attributed_pct":  win_pct,
        "models":                 models_out,
        "sessions":               sessions_out,
        "models_total":           len(models_out),
        "sessions_total":         len(sessions),
    }


# Test-surface impl. The HTTP handler `_handle_get_project_detail`
# delegates here so unit tests can exercise the path parser + dispatch
# logic without spinning up a real server. ``handler`` is anything that
# exposes ``self.path`` (the URL path + query), ``send_response``,
# ``send_header``, ``end_headers``, ``send_error``, and ``wfile.write``
# — that's the BaseHTTPRequestHandler surface plus the
# ``test_dashboard_project_endpoint._FakeHandler`` stand-in.
def _handle_get_project_detail_impl(handler, *,
                                    conn: "sqlite3.Connection") -> None:
    """Shared impl for ``GET /api/project/<key>?weeks=N``.

    Parses the percent-decoded key + the ``weeks`` query param,
    validates ``weeks ∈ {1, 4, 8, 12}``, then delegates to
    ``_project_detail_for_window``. 400 on missing/invalid weeks,
    404 on unknown key, 200 with the detail JSON otherwise.
    """
    import urllib.parse as _urlparse
    raw_path = handler.path
    path_only, sep, query_str = raw_path.partition("?")
    # Strip the route prefix; what remains is the percent-encoded key.
    raw_key = path_only[len("/api/project/"):]
    project_key = _urlparse.unquote(raw_key)
    # Parse `weeks` from the query string.
    query = _urlparse.parse_qs(query_str)
    weeks_vals = query.get("weeks", [None])
    weeks_raw = weeks_vals[0] if weeks_vals else None
    try:
        weeks = int(weeks_raw) if weeks_raw is not None else None
    except (TypeError, ValueError):
        weeks = None
    if weeks not in {1, 4, 8, 12}:
        body = encode_dashboard_json_bytes({"error": "invalid weeks param"})
        handler.send_response(400)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return

    # ``now_utc`` should mirror the current snapshot's generated_at so
    # the endpoint stays consistent with the panel rows the user just
    # clicked through. Pull it from the snapshot when available;
    # otherwise fall back to _command_as_of (CCTALLY_AS_OF honored).
    snap = None
    try:
        snap_ref = getattr(handler, "snapshot_ref", None)
        if snap_ref is not None:
            snap = snap_ref.get()
    except Exception:
        snap = None
    if snap is not None and getattr(snap, "generated_at", None) is not None:
        now_utc = snap.generated_at
    else:
        now_utc = _command_as_of()
    current_week = getattr(snap, "current_week", None) if snap else None
    # Reuse the sync-thread-built envelope when available. The per-process
    # memo invalidates on every session_entries.id advance, so on an
    # active dashboard the drill would otherwise rebuild the envelope
    # from scratch on each click (~1-2s wasted). Plumbing it through
    # skips that work; tests don't set ``projects_envelope`` on the
    # fake snapshot and fall back to the legacy build path.
    projects_envelope = getattr(snap, "projects_envelope", None) if snap else None

    try:
        # #862 T12 (§5.8): the route's own matching Claude cut.
        with _rm_query().route_cut(("claude",)):
            detail = _project_detail_for_window(
                conn,
                project_key=project_key,
                weeks_back=weeks,
                now_utc=now_utc,
                current_week=current_week,
                projects_envelope=projects_envelope,
            )
    except Exception as exc:
        handler.log_error("/api/project failed: %r", exc)
        body = encode_dashboard_json_bytes(
            {"error": "project detail failed"}
        )
        handler.send_response(500)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return
    if detail is None:
        body = encode_dashboard_json_bytes(
            {"error": "project not found", "key": project_key},
        )
        handler.send_response(404)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return
    body = encode_dashboard_json_bytes(detail, ensure_ascii=False)
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)


def _empty_dashboard_snapshot() -> "DataSnapshot":
    """A minimal DataSnapshot used at startup before the first sync
    completes. All panels render placeholders; the sync thread replaces
    this with real data within one tick."""
    now = dt.datetime.now(dt.timezone.utc)
    return DataSnapshot(
        current_week=None,
        forecast=None,
        trend=[],
        sessions=[],
        last_sync_at=None,
        last_sync_error=None,
        generated_at=now,
        percent_milestones=[],
        weekly_history=[],
        weekly_periods=[],
        monthly_periods=[],
        blocks_panel=[],
        daily_panel=[],
    )


def _resolve_dashboard_port(port_arg):
    """Effective dashboard port: an explicit --port always wins; otherwise
    8790 under the preview channel (CCTALLY_CHANNEL=preview), else 8789.
    Byte-stable when the marker is unset because any explicit port (incl. 0)
    short-circuits before the env check — the golden harness passes --port 0,
    so the port default is never exercised there."""
    if port_arg is not None:
        return port_arg
    if _cctally_core.is_preview_channel():
        return 8790
    return 8789


def _channel_env_fragment() -> dict:
    """`{'channel': 'preview'}` under the preview channel, else `{}` — so the
    envelope key is omitted when the marker is unset (additive-optional, keeps
    the dashboard goldens byte-identical). Spliced into the envelope via `**`."""
    if _cctally_core.is_preview_channel():
        return {"channel": "preview"}
    return {}



# Upper bound on the ONE blocking `sync_lock` acquire left in the tree: a
# manual `POST /api/sync` under `--no-sync`. Every other path either acquires
# non-blocking or enqueues. #583 S2 removed the old bounded acquire along with
# its 503, which left this one bare — and a bare acquire pins an HTTP handler
# thread forever when a rebuild wedges (a `cache.db` read that never returns, a
# hung builder), with no diagnostic at all.
#
# 30s rather than the old 2s because the holder in this mode is a whole
# synchronous rebuild (measured 1.9-6.3 s), not a periodic tick, so the bound
# has to be a wedge detector rather than a contention timeout. On expiry the
# endpoint answers 200 with a `sync_busy` warning: that stays inside its
# declared status vocabulary, does NOT reintroduce 503, and does not strand the
# client the way a 202 would in a mode where nothing drains the queue.
#
# Recorded, not resolved: 30 s also outlives any plausible browser fetch
# timeout, so on a real wedge the client aborts first and this handler writes
# its 200 to a socket nobody is reading — broken-pipe noise in the dashboard's
# terminal. That interaction is exactly why the earlier 2.0 s bound was chosen
# against a 3.0 s client timeout
# (docs/superpowers/specs/2026-06-13-refresh-usage-dashboard-nudge-design.md,
# the "Timeout chosen above the server's lock-wait" bullet). Deciding between
# the two needs the client-side timeout in view as well, which is out of scope
# here; a later session should pick one with both numbers in front of it.
_DASHBOARD_NO_SYNC_LOCK_TIMEOUT_SECONDS = 30.0


# === DashboardHTTPHandler (the /api/* + static surface) ===================
# Pre-extract location: bin/cctally L17694.


def _qs_int(q: dict, key: str, default: int) -> int:
    """Parse a single query-string int with a fallback.

    ``q`` is a ``urllib.parse.parse_qs`` mapping (list-valued). A missing key,
    an empty value, or a non-integer spelling all fall back to ``default`` —
    the kernels clamp bounds, so this only needs to be permissive, not strict.
    """
    vals = q.get(key, [None])
    raw = vals[0] if vals else None
    try:
        return int(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default


def _qs_str(q: dict, key: str, default: str | None) -> str | None:
    """Parse a single query-string value with a fallback.

    ``q`` is a ``urllib.parse.parse_qs`` mapping (list-valued). A missing key
    or an empty list falls back to ``default``. The string sibling of
    ``_qs_int`` — collapses the ``(q.get(key, [default]) or [default])[0]``
    idiom the conversation handlers hand-respelled (a ``None`` default is fine,
    so the reader's ``after`` cursor routes through it too).
    """
    vals = q.get(key, [default])
    return vals[0] if vals else default


def _qs_flag(q: dict, key: str) -> bool:
    """Parse a single query-string boolean.

    A bare `?flag` and `?flag=1` are both true; `0`, `false` and `no` are
    false. Written out rather than spelled `bool(_qs_str(...))`, because that
    reads `?reveal_projects=0` as a REQUEST to reveal — the string "0" is
    truthy — which is the wrong direction for a privacy switch.
    """
    raw = _qs_str(q, key, None)
    if raw is None:
        return False
    return raw.strip().lower() not in ("0", "false", "no", "off")


class _DiagnosisSelectorError(Exception):
    """A `/api/diagnosis` request whose selectors are wrong (#620 S2).

    Distinct from `EstablishmentFailure`, whose codes are the closed
    report-establishment enum. A selector this route rejects — an unknown
    source, an account combined with `source=all` — never reached the point of
    establishing a report, so it carries its own code rather than borrowing one
    from that enum and claiming a stage it never got to.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ── /api/debug/backend on-demand cache-state helpers (issue #276, Session A) ──

# #862 I8d: request-thread CPU per routed handler, a debug-only counter.
# `_dispatch` opens a span on the request's thread and closes it when the
# handler returns; a long-lived stream (the SSE routes) also adds what it has
# spent at each loop iteration through `_request_cpu_checkpoint`, so a
# connection that never ends is still visible. CPU is the calling thread's
# (`time.thread_time_ns`), so the figure excludes the server's accept loop
# and the request-line parse before dispatch. Reported as
# `/api/debug/backend` `requestCpu`: handler name -> completed requests and
# cumulative nanoseconds. Names only; never paths or parameters.
_REQUEST_CPU_LOCK = threading.Lock()
_REQUEST_CPU: "dict[str, list[int]]" = {}
_REQUEST_CPU_LOCAL = threading.local()


def _request_cpu_begin(name: str) -> None:
    _REQUEST_CPU_LOCAL.route = name
    _REQUEST_CPU_LOCAL.mark = time.thread_time_ns()


def _request_cpu_checkpoint(*, finished: bool = False) -> None:
    route = getattr(_REQUEST_CPU_LOCAL, "route", None)
    if route is None:
        return
    now = time.thread_time_ns()
    spent = max(0, now - _REQUEST_CPU_LOCAL.mark)
    _REQUEST_CPU_LOCAL.mark = now
    with _REQUEST_CPU_LOCK:
        row = _REQUEST_CPU.setdefault(route, [0, 0])
        row[1] += spent
        if finished:
            row[0] += 1
    if finished:
        _REQUEST_CPU_LOCAL.route = None


def _debug_request_cpu() -> dict:
    with _REQUEST_CPU_LOCK:
        return {route: {"requests": count, "cpuNs": cpu}
                for route, (count, cpu) in sorted(_REQUEST_CPU.items())}


def _debug_write_io() -> dict:
    """`writeIo` for the debug surfaces (#901 §5.5). A telemetry fault never
    takes the diagnostic down, and is never reported as a zero."""
    try:
        return _lib_write_io.write_io_payload()
    except Exception:  # noqa: BLE001 — diagnostics fail closed
        return {"status": "unavailable", "reason": "counter_error"}

# All read-only, cheap, and privacy-safe: they leak ONLY row counts, signature
# legs (ints/tuples), pending-flag names, and the tool version — never prompt /
# prose / paths. Computed on demand so cache_state is available even with
# tracing off (the phase tree, by contrast, is present only when traced).

# Safe cache-table names surfaced as `dataset` row counts (no content read).
_DEBUG_CACHE_TABLES = (
    "session_entries",
    "session_files",
    "codex_session_entries",
    "codex_session_files",
)


def _debug_counter_reader(cache_conn):
    """#862 §5.10: a row-count reader for the debug surfaces. Once the 054
    feed is armed, a table with a seeded ``read_model_counts`` row is served
    from that row (kept by the triggers in each writer's own transaction, so
    a commit on any connection is visible at once); an unseeded count, a
    disarmed feed or a pre-054 store falls back to a live ``COUNT(*)``."""
    import _cctally_db
    keys = {table.table: table.count_key
            for table in _cctally_db.ACCOUNTING_FED_TABLES
            if table.count_key is not None}
    try:
        armed = bool(_cctally_db.accounting_feed_armed(cache_conn))
    except sqlite3.Error:
        armed = False

    def count(table: str, where: "str | None" = None) -> int:
        key = keys.get(table)
        if armed and key is not None:
            try:
                row = cache_conn.execute(
                    "SELECT n FROM read_model_counts WHERE count_key = ?"
                    " AND seeded = 1", (key,)).fetchone()
            except sqlite3.Error:
                row = None
            if row is not None:
                return int(row[0])
        predicate = f" WHERE {where}" if where else ""
        row = cache_conn.execute(
            f"SELECT COUNT(*) FROM {table}{predicate}"  # noqa: S608 -- fixed allowlist
        ).fetchone()
        return int(row[0])

    return count


def _debug_cache_table_counts(cache_conn) -> dict:
    """Row counts per known cache table. Absent tables (partially-migrated /
    fresh cache) are omitted rather than erroring."""
    counts: dict = {}
    count = _debug_counter_reader(cache_conn)
    for table in _DEBUG_CACHE_TABLES:
        try:
            counts[table] = count(table)
        except sqlite3.Error:
            pass
    return counts


def _debug_read_models(cache_conn) -> dict:
    """#862 T7: each provider's serving read-model generation and applied
    sequence (both None when none is served), opaque integers only."""
    out = {provider: {"generation": None, "appliedSeq": None}
           for provider in ("claude", "codex")}
    if cache_conn is None:
        return out
    import _cctally_read_model_owner
    for provider in out:
        try:
            generation = _cctally_read_model_owner.serving_generation(
                cache_conn, provider)
        except sqlite3.Error:
            generation = None
        if generation is not None:
            out[provider] = {"generation": int(generation.generation),
                             "appliedSeq": int(generation.applied_seq)}
    return out


_DEBUG_SOURCE_CACHE_TABLES = {
    "claude": (("session_entries", None), ("session_files", None)),
    "codex": (
        ("codex_session_entries", None),
        ("codex_session_files", None),
        ("codex_source_roots", None),
        ("quota_window_snapshots", "source='codex'"),
    ),
}

_DEBUG_SOURCE_STATS_TABLES = {
    "codex": (
        ("quota_window_blocks", "source='codex'"),
        ("quota_percent_milestones", "source='codex'"),
        ("quota_threshold_events", "source='codex'"),
        ("budget_milestones", "vendor='codex'"),
        ("projected_milestones", "metric='codex_budget_usd'"),
    ),
}


def _debug_source_state_wire(bundle, source: str) -> dict:
    """Return only public availability/version state from a published bundle."""
    try:
        state = bundle.sources[source]
        availability = getattr(state, "availability", "unavailable")
        freshness = getattr(state, "freshness", "stale")
        version = getattr(state, "data_version", None)
        data = getattr(state, "data", None)
    except (AttributeError, KeyError, TypeError):
        availability, freshness, version, data = "unavailable", "stale", None, None
    def resource_count(domain: str) -> int:
        try:
            value = data[domain]["rows"]
            return len(value) if isinstance(value, (list, tuple)) else 0
        except (KeyError, TypeError):
            return 0
    return {
        "availability": availability if availability in ("ok", "empty", "partial") else "unavailable",
        "freshness": freshness if freshness in ("fresh", "stale") else "stale",
        "data_version": version if isinstance(version, str) else None,
        "tables": {},
        "resources": {
            "projects": resource_count("projects"),
            "alerts": resource_count("alerts"),
        },
    }


def _debug_stats_fault(exc: BaseException, leg: str) -> dict:
    """The wire form of a stats attribution these debug reads may report.

    #496 S3 §8 records a DELIBERATE deviation from F16's literal wording. F16
    asks that every path meeting a corrupt index produce a typed attribution
    AND reach the heal. The two debug helpers deliver the attribution WITHOUT
    the heal: they are short-lived diagnostic reads that bypass the corruption
    boundary for cost, and making a debug endpoint able to trigger a rebuild is
    a worse outcome than making it honest. The dashboard's main build path
    already reaches the heal, so a fault attributed here is healed on the next
    tick.

    The shape is exactly the mapping `_sync_failure_envelope`'s attribution
    reader already accepts, so this travels on the established vocabulary
    rather than inventing a second one. No database probe is needed: the
    connection these helpers were opening is the stats index by construction.
    """
    return {
        "leg": leg,
        "database": "stats",
        "corruption": bool(_cctally()._is_sqlite_corruption_error(exc)),
    }


class _DebugStatsSession:
    """One stats session shared by a debug request's two stats readers.

    #862 I8d: `_debug_cache_state` and `_debug_source_counts` each opened
    their own diagnostic stats session (~1.5 ms apiece at full size). The
    request now opens one, lazily, and hands both readers the same outcome:
    the connection, or the open error each reader reports under its own leg
    exactly as before.

    #862 I8p: ``replay`` (a `_DebugStoreReplay` for stats.db) answers the
    readers from the previous request's reads while stats.db is unchanged,
    and opens the store only when it is not; the connection the readers get
    is that replay either way."""

    def __init__(self, replay: "_DebugStoreReplay | None" = None) -> None:
        self._opened = False
        self.conn = None
        self.error: "BaseException | None" = None
        self._replay = replay

    def connection(self):
        if not self._opened:
            self._opened = True
            try:
                if self._replay is None:
                    self.conn = _stats_ro_guarded()
                else:
                    self._replay.open_unless_replayable()
                    self.conn = self._replay
            except sqlite3.Error as exc:
                self.error = exc
        if self.error is not None:
            raise self.error
        return self.conn

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def _debug_source_counts(cache_conn, bundle, *, faults=None,
                         stats_session=None) -> dict:
    """Bounded, source-owned counts and opaque state for the debug endpoint.

    Every table and predicate is fixed here.  This deliberately reports no
    values from rows: roots, paths, logical limits, conversation IDs, and
    project labels never cross the diagnostic boundary.

    ``faults`` collects `_debug_stats_fault` mappings for a stats read this
    diagnostic could not complete, so the endpoint reports the fault instead of
    silently degrading a stats failure into a missing count.
    """
    result = {
        source: _debug_source_state_wire(bundle, source)
        for source in ("claude", "codex", "all")
    }
    if cache_conn is None:
        return result
    count = _debug_counter_reader(cache_conn)
    for source, tables in _DEBUG_SOURCE_CACHE_TABLES.items():
        for table, where in tables:
            try:
                result[source]["tables"][table] = count(table, where)
            except sqlite3.Error:
                pass
    stats_conn = None
    try:
        stats_conn = (_stats_ro_guarded() if stats_session is None
                      else stats_session.connection())
        for source, tables in _DEBUG_SOURCE_STATS_TABLES.items():
            for table, where in tables:
                try:
                    row = stats_conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE {where}"  # noqa: S608 -- fixed allowlist
                    ).fetchone()
                    result[source]["tables"][table] = int(row[0])
                except sqlite3.Error:
                    pass
    except sqlite3.Error as exc:
        if faults is not None:
            faults.append(_debug_stats_fault(exc, "debug-source-counts"))
    finally:
        if stats_conn is not None and stats_session is None:
            stats_conn.close()
    return result


def _stats_ro_guarded():
    """A `mode=ro` stats connection that participates in the #386 opener protocol.

    A read-only opener is NOT exempt. Measured on this platform: a `mode=ro`
    connection to a WAL database whose sidecars are absent CREATES both
    `stats.db-shm` and `stats.db-wal`. That is exactly the cross-generation
    sidecar pairing spec §1.2 identifies as where SQLite's crash guarantees stop
    applying once another process renames the main file underneath — so these
    diagnostics must observe the repair marker and the quarantine-pending record
    under maintenance-shared like every other opener.

    Raises `StatsDbMaintenanceError` (an `sqlite3.OperationalError`) during a
    replacement; both callers already degrade on `sqlite3.Error`.

    #787 / #861 spec 5.12: a diagnostic query session (``mode=ro`` under
    diagnostic admission, recovery suppressed, ``cached_statements=0``). It
    used to be `stats_open_guarded` with its default
    ``recover_interruptions=True``, so a diagnostic route could resume a
    stats recovery. Every refusal is a `sqlite3.Error`.
    """
    access = _store_access()
    try:
        return access.held_session("stats", policy="diagnostic")
    except _cctally_core.StoreUnavailable as exc:
        mapped = access._command_unavailable(exc)
        if mapped is None:
            raise
        raise mapped from exc


def _debug_cache_state(cache_conn, *, faults=None, stats_session=None) -> dict:
    """On-demand signature legs + pending-reingest flags + generation.

    The signature legs are the canonical ``compute_signature`` fields (ints /
    a small tuple). stats.db is opened READ-ONLY via a dispatcher-free URI
    connection so this diagnostic never forward-migrates or creates a DB; if it
    is absent the stats legs degrade (each ``_max_id`` / ``_reset_sig`` already
    returns 0 on a missing table)."""
    c = _cctally()
    sc = c._load_sibling("_lib_snapshot_cache")
    state: dict = {"generation": sc.current_generation()}
    stats_conn = None
    try:
        stats_conn = (_stats_ro_guarded() if stats_session is None
                      else stats_session.connection())
    except sqlite3.Error as exc:
        stats_conn = None
        if faults is not None:
            faults.append(_debug_stats_fault(exc, "debug-cache-state"))
    try:
        if stats_conn is not None:
            sig = sc.compute_signature(
                cache_conn, stats_conn, generation=sc.current_generation()
            )
            state["signature"] = {
                "max_entry_id": sig.max_entry_id,
                "max_wus_id": sig.max_wus_id,
                "max_wcs_id": sig.max_wcs_id,
                "reset_sig": list(sig.reset_sig),
                "max_codex_id": sig.max_codex_id,
                "entry_mutation_seq": sig.entry_mutation_seq,
            }
        else:
            state["signature"] = {
                "max_entry_id": sc._max_id(cache_conn, "session_entries"),
                "entry_mutation_seq": sc._entry_mutation_seq(cache_conn),
            }
    except sqlite3.Error:
        state["signature"] = {"status": "unavailable"}
    finally:
        if stats_conn is not None and stats_session is None:
            stats_conn.close()
    # Pending reingest / backfill flag NAMES (never values) set in cache_meta.
    try:
        rows = cache_conn.execute(
            "SELECT key FROM cache_meta "
            "WHERE key LIKE '%_pending' AND value IS NOT NULL"
        ).fetchall()
        state["pending_reingest"] = sorted(r[0] for r in rows)
    except sqlite3.Error:
        state["pending_reingest"] = []
    # Walk-complete sentinel presence (bool only — no timestamp leak).
    try:
        state["walk_complete"] = cache_conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='claude_ingest_walk_complete'"
        ).fetchone() is not None
    except sqlite3.Error:
        state["walk_complete"] = False
    return state


#: #862 I8p: the debug route's store reads, recorded per store. The soak
#: harness polls `/api/debug/backend` in a closed loop (a blocking GET, then
#: 50 ms) inside the gated sustained run, where it cost 0.080 core at full
#: size (M5: 15.7 GETs/s at 5.14 ms). I8d's one memo was keyed on both
#: stores together and on their shared directory's stat, so a commit to
#: either store, or any file created, replaced or removed in the data
#: directory (the ingest-activity ledger, stats.db's rollback journal),
#: re-opened BOTH stores and re-ran every read, counting four tables twice.
#: Now each store's reads are a recording, ``{(sql, params): rows}``, reused
#: while that store's key (`_debug_store_keys`) is unchanged.
_DEBUG_RECORDINGS_LOCK = threading.Lock()
_DEBUG_RECORDINGS: "dict[str, tuple]" = {}


def _debug_store_keys() -> dict:
    """``{store: key}`` for cache.db and stats.db: what a debug read of
    each is a function of, or None for a store whose key cannot be read.

    The stat identity (device, inode, size, mtime and ctime in nanoseconds)
    of the store's main file, WAL and rollback journal: a commit writes the
    WAL (cache) or the main file and its journal (stats, which never runs in
    WAL); a checkpoint, a truncation, a replacement or a rebuild rewrites a
    file or renames one. Then the names in the data directory that begin
    with the store's file name, which is every artifact a session's
    pre-check consults (`_cctally_store_access._precheck`): the repair
    marker, the quarantine-pending record, the side files, the stats
    rebuild artifacts and publication marker. And the directory's identity,
    mode and owner, which `_private_data_dir_ok` checks. Not the
    directory's mtime: a file replaced beside the stores is not a store
    change. The keys are taken BEFORE the reads, so a commit racing them
    can only leave a newer result under an older key, which no later
    request presents. Any error returns None for that store: read
    directly."""
    keys: dict = {}
    listings: dict = {}
    for store in ("cache", "stats"):
        try:
            path = str(_store_access()._store_db_path(store))
            legs: list = []
            for leg in (path, path + "-wal", path + "-journal"):
                try:
                    st = os.stat(leg)
                except FileNotFoundError:
                    legs.append(None)
                    continue
                legs.append((st.st_dev, st.st_ino, st.st_size,
                             st.st_mtime_ns, st.st_ctime_ns))
            parent, name = os.path.split(path)
            if parent not in listings:
                directory = os.stat(parent)
                listings[parent] = ((directory.st_dev, directory.st_ino,
                                     directory.st_mode, directory.st_uid),
                                    sorted(os.listdir(parent)))
            identity, names = listings[parent]
            legs.append(identity)
            legs.append(tuple(n for n in names if n.startswith(name)))
            keys[store] = (path, tuple(legs))
        except Exception:  # noqa: BLE001 — a diagnostic reads directly
            keys[store] = None
    return keys


class _DebugReplayMiss(BaseException):
    """A replayed request asked for a read the recording does not hold.
    BaseException, so no reader's error handling can mistake it for a store
    fault; the request is read again from the stores."""


class _DebugStoreReplay:
    """One store's connection for one debug request.

    With ``recording`` (the previous request's reads, valid for the store's
    unchanged key) every read is answered from it and the store is never
    opened; a read it does not hold raises `_DebugReplayMiss`. Without one,
    the store is opened (``opener``, whose errors propagate exactly as the
    readers expect) and each read runs once: a read repeated within the
    request (the dataset and the per-source counts read the same four
    tables, and both feed-armed checks are one statement) returns the rows
    the first one returned. ``recorded`` is this request's recording; it is
    ``clean`` when no read raised."""

    def __init__(self, opener, recording: "dict | None") -> None:
        self._opener = opener
        self._replay = recording
        self._conn = None
        self.opened = False
        self.clean = True
        self.recorded: dict = {} if recording is None else recording

    def open_unless_replayable(self) -> None:
        if self._replay is None and self._conn is None:
            self._conn = self._opener()
            self.opened = True

    def execute(self, sql, params=()):
        try:
            key = (sql, (("named", tuple(sorted(params.items())))
                         if isinstance(params, Mapping) else tuple(params)))
            hash(key)
        except TypeError:
            key = None
        if key is not None and key in self.recorded:
            return _DebugRows(self.recorded[key])
        if self._replay is not None:
            raise _DebugReplayMiss(sql)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except BaseException:
            self.clean = False
            raise
        if key is None:
            self.clean = False
        else:
            self.recorded[key] = rows
        return _DebugRows(rows)

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None


class _DebugRows:
    """The cursor surface the debug readers use, over recorded rows."""

    __slots__ = ("_rows", "_next")

    def __init__(self, rows) -> None:
        self._rows = rows
        self._next = 0

    def fetchone(self):
        if self._next >= len(self._rows):
            return None
        self._next += 1
        return self._rows[self._next - 1]

    def fetchall(self):
        rest = self._rows[self._next:]
        self._next = len(self._rows)
        return list(rest)

    def __iter__(self):
        return iter(self.fetchall())


def _debug_recording(store: str, key):
    """The recording kept for ``store`` at ``key``, or None."""
    if key is None:
        return None
    with _DEBUG_RECORDINGS_LOCK:
        hit = _DEBUG_RECORDINGS.get(store)
    return hit[1] if hit is not None and hit[0] == key else None


def _debug_recording_put(store: str, key, replay: _DebugStoreReplay) -> None:
    """Keep ``replay``'s reads for ``store`` at ``key``: only a complete,
    clean recording of a store that was actually read."""
    if key is None or not replay.opened or not replay.clean:
        return
    with _DEBUG_RECORDINGS_LOCK:
        _DEBUG_RECORDINGS[store] = (key, replay.recorded)


def _debug_store_reads(source_bundle, keys=None) -> tuple:
    """``(dataset, cache_state, sources, read_models, stats_faults,
    recordings)`` for one debug request: each store's reads replayed while
    that store is unchanged, else read (the stats store lazily, as before).
    ``recordings`` is the pair of recording objects the values were
    computed from, or None when they were not both clean replays."""
    if keys is None:
        keys = _debug_store_keys()
    for replaying in (True, False):
        recordings = {store: (_debug_recording(store, keys[store])
                              if replaying else None)
                      for store in keys}
        dataset: dict = {}
        cache_state: dict = {}
        stats_faults: list = []
        sources = _debug_source_counts(None, source_bundle,
                                       faults=stats_faults)
        read_models = _debug_read_models(None)
        cache = _DebugStoreReplay(
            lambda: open_cache_query_counted(policy="diagnostic"),
            recordings["cache"])
        stats = _DebugStoreReplay(_stats_ro_guarded, recordings["stats"])
        try:
            # #787 / #861 spec 5.12: a diagnostic session, never the owner
            # opener (which may create, migrate or recover from a request).
            cache.open_unless_replayable()
            stats_session = _DebugStatsSession(stats)
            try:
                dataset = _debug_cache_table_counts(cache)
                cache_state = _debug_cache_state(
                    cache, faults=stats_faults, stats_session=stats_session)
                sources = _debug_source_counts(
                    cache, source_bundle, faults=stats_faults,
                    stats_session=stats_session,
                )
                read_models = _debug_read_models(cache)
            finally:
                try:
                    stats_session.close()
                finally:
                    cache.close()
        except _DebugReplayMiss:
            continue
        except Exception:  # noqa: BLE001 -- a diagnostic must not expose raw errors.
            return (dataset, {"status": "unavailable"}, sources, read_models,
                    stats_faults, None)
        if not stats_faults:
            _debug_recording_put("cache", keys["cache"], cache)
            _debug_recording_put("stats", keys["stats"], stats)
        replayed = (None if cache.opened or stats.opened or stats_faults
                    else (recordings["cache"], recordings["stats"]))
        return (dataset, cache_state, sources, read_models, stats_faults,
                replayed)
    raise AssertionError("unreachable: a cold read never replays")


#: #862 I8g: each tick ring's encoded JSON, kept per ring state. A ring is an
#: immutable tuple of frozen records that `_lib_tick_stats` rebinds only when a
#: record lands, so the tuple's identity is its state; the memo holds the tuple,
#: so that identity cannot be reused while it is a key.
_DEBUG_RING_MEMO_LOCK = threading.Lock()
_DEBUG_RING_MEMO: "dict[str, tuple]" = {}
#: Placeholders spliced out of the encoded body; NUL never occurs unescaped in
#: an encoded value and the token is per process, so nothing else matches.
_DEBUG_RING_TOKEN = secrets.token_hex(16)


def _debug_ring_placeholder(name: str) -> str:
    return f"\x00{_DEBUG_RING_TOKEN}:{name}\x00"


#: The placeholder's encoded halves around its name.
_DEBUG_PLACEHOLDER_LEAD = encode_dashboard_json(
    _debug_ring_placeholder("|")).split("|")[0]
_DEBUG_PLACEHOLDER_TAIL = encode_dashboard_json(
    _debug_ring_placeholder("|")).split("|")[1]


def _debug_ring_json(name: str, ring) -> str:
    """The encoded ``[r.as_wire() for r in ring]``, once per ring state."""
    with _DEBUG_RING_MEMO_LOCK:
        hit = _DEBUG_RING_MEMO.get(name)
        if hit is not None and hit[0] is ring:
            return hit[1]
    encoded = encode_dashboard_json([r.as_wire() for r in ring])
    with _DEBUG_RING_MEMO_LOCK:
        _DEBUG_RING_MEMO[name] = (ring, encoded)
    return encoded


#: #862 I8p: encoded response fragments, each kept against the objects it was
#: built from (compared by identity; the memo holds them, so no identity can
#: be reused while it is a key) and any values (compared by equality).
_DEBUG_FRAGMENT_LOCK = threading.Lock()
_DEBUG_FRAGMENTS: "dict[str, tuple]" = {}


def _debug_fragment_get(name: str, objects: tuple, values: tuple):
    """The fragment kept under ``name`` for these objects and values, or
    None."""
    with _DEBUG_FRAGMENT_LOCK:
        hit = _DEBUG_FRAGMENTS.get(name)
    if (hit is not None and len(hit[0]) == len(objects)
            and all(a is b for a, b in zip(hit[0], objects))
            and hit[1] == values):
        return hit[2]
    return None


def _debug_fragment_put(name: str, objects: tuple, values: tuple,
                        fragment) -> None:
    with _DEBUG_FRAGMENT_LOCK:
        _DEBUG_FRAGMENTS[name] = (objects, values, fragment)


def _debug_fragment(name: str, objects: tuple, render) -> str:
    """``render()`` (encoded JSON text), reused while ``objects`` are the
    same objects."""
    hit = _debug_fragment_get(name, objects, ())
    if hit is None:
        hit = render()
        _debug_fragment_put(name, objects, (), hit)
    return hit


def _debug_reuse_reset() -> None:
    """Forget every reused read and fragment (a cold next request)."""
    with _DEBUG_RECORDINGS_LOCK:
        _DEBUG_RECORDINGS.clear()
    with _DEBUG_RING_MEMO_LOCK:
        _DEBUG_RING_MEMO.clear()
    with _DEBUG_FRAGMENT_LOCK:
        _DEBUG_FRAGMENTS.clear()


def _encode_debug_text(value, rings: dict, fragments=None) -> str:
    """Encode ``value`` with each ``rings`` entry's placeholder replaced by
    its ring's memoized encoding and each ``fragments`` entry's placeholder
    by that encoded text (a fragment may itself hold a later placeholder):
    the same text as encoding the values inline, because the default
    encoder writes a nested value exactly as it writes that value alone.
    One split and one join, so each byte of the body is copied once."""
    pieces = {name: _debug_ring_json(name, ring) for name, ring in rings.items()}
    pieces.update(fragments or {})
    text = encode_dashboard_json(value)
    lead = _DEBUG_PLACEHOLDER_LEAD
    parts = text.split(lead)
    out = [parts[0]]
    pending = list(parts[1:])
    while pending:
        part = pending.pop(0)
        name, _sep, rest = part.partition(_DEBUG_PLACEHOLDER_TAIL)
        if name not in pieces:
            # Not this call's to fill (the tick fragment's clock).
            out.append(lead + part)
            continue
        inner = pieces[name].split(lead)
        out.append(inner[0])
        if len(inner) > 1:
            # The fragment holds placeholders: resolve them before `rest`.
            inner[-1] += rest
            pending[:0] = inner[1:]
        else:
            out.append(rest)
    return "".join(out)


def _encode_debug_body(body: dict, rings: dict, fragments=None) -> bytes:
    return _encode_debug_text(body, rings, fragments).encode("utf-8")


def _debug_tick_fragment(tick_state) -> str:
    """The encoded ``tick`` object, once per tick-stats state (a whole-state
    object `_lib_tick_stats` rebinds on every change, never mutates), with
    its ``conversation_sync_clock`` left as a placeholder: the clock is
    read on every GET."""
    def render() -> str:
        tick = {
            "dispatch_counts": dict(tick_state.dispatch_counts),
            "cache_open_failures": dict(tick_state.cache_open_failures),
            "tick_seq": tick_state.tick_seq,
            # #862 I8g: the three rings are spliced in encoded, once per
            # ring state.
            "records": _debug_ring_placeholder("records"),
            "standalone": (
                tick_state.standalone.as_wire()
                if tick_state.standalone is not None else None
            ),
            # #583 S4: the SECOND work loop's ring, published under the
            # same object and behind the same loopback gate. An empty list
            # is a reachable steady state (`--no-sync` never starts the
            # thread), so the key is always present.
            "conversation_sync": _debug_ring_placeholder("conversation_sync"),
            # #939 D5: the records' `started_ns`/`ended_ns` clock (the
            # process monotonic clock) anchored to wall time in this
            # response, so a harness can place its own judgements before
            # or after a pass. One pair, not a field per record: the ring
            # sits at the frozen 65,536-byte state budget.
            "conversation_sync_clock": _debug_ring_placeholder(
                "conversation_sync_clock"),
            # #780: the maintenance phases, published beside the sync ring
            # rather than inside it. A reclaim that ran for its whole budget
            # used to be indistinguishable from a fast one, because both
            # were one `conversation_sync` record reporting `ok`. Empty is
            # a reachable steady state, so the key is always present.
            "maintenance": _debug_ring_placeholder("maintenance"),
        }
        return _encode_debug_text(tick, {
            "records": tick_state.records,
            "conversation_sync": tick_state.conversation_records,
            "maintenance": tick_state.maintenance_records,
        })
    return _debug_fragment("tick", (tick_state,), render)


#: The store-derived fields, in body order.
_DEBUG_STORE_FIELDS = ("dataset", "cache_state", "sources", "stats_faults",
                       "readModels")


def _debug_store_fragments(source_bundle) -> dict:
    """The encoded store-derived fields of one debug request. While both
    stores are unchanged (each replays its recording) and the publication
    is the same, the texts built from those recordings are reused without
    running the readers; ``cache_state.generation`` is a key value."""
    generation = _cctally()._load_sibling(
        "_lib_snapshot_cache").current_generation()
    keys = _debug_store_keys()
    recordings = (_debug_recording("cache", keys["cache"]),
                  _debug_recording("stats", keys["stats"]))
    if None not in recordings:
        hit = _debug_fragment_get(
            "store", (*recordings, source_bundle), (generation,))
        if hit is not None:
            return hit
    (dataset, cache_state, sources, read_models, stats_faults,
     replayed) = _debug_store_reads(source_bundle, keys)
    texts = {
        "dataset": encode_dashboard_json(dataset),
        "cache_state": encode_dashboard_json(cache_state),
        "sources": encode_dashboard_json(sources),
        "stats_faults": encode_dashboard_json(stats_faults),
        "readModels": encode_dashboard_json(read_models),
    }
    if replayed is not None:
        _debug_fragment_put(
            "store", (*replayed, source_bundle), (generation,), texts)
    return texts


_DEBUG_TOOL_VERSION_MEMO: "list[tuple]" = []


def _debug_tool_version() -> str:
    """The running tool version (latest stamped CHANGELOG header), or
    ``"unknown"``. Safe to expose (already on the public update surface).

    #862 I8d: re-read only when the CHANGELOG file's identity, size or mtime
    changed (the parse cost ~0.9 ms on every debug request at full size)."""
    try:
        path = _cctally_core.CHANGELOG_PATH
        try:
            st = os.stat(path)
            key = (str(path), st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            key = None
        memo = _DEBUG_TOOL_VERSION_MEMO[:1]
        if key is not None and memo and memo[0][0] == key:
            return memo[0][1]
        v = _cctally()._load_sibling(
            "_lib_changelog"
        )._read_latest_changelog_version()
        version = v[0] if v else "unknown"
        if key is not None:
            _DEBUG_TOOL_VERSION_MEMO[:] = [(key, version)]
        return version
    except Exception:  # noqa: BLE001 — diagnostic must never raise
        return "unknown"


_DASHBOARD_PROCESS_MEMORY_CEILING_BYTES = 1536 * 1024 * 1024


def _debug_memory_owner(stats, *, prefix: str = "") -> dict:
    """Normalize one owner's safe numeric counters for the debug endpoint."""
    source = dict(stats or {})
    def field(name, default=0):
        key = f"{prefix}{name}" if prefix else name[0].lower() + name[1:]
        return max(0, int(source.get(key, default) or 0))
    return {
        "estimatedBytes": field("EstimatedBytes"),
        "maxBytes": field("MaxBytes"),
        "entryCount": field("EntryCount"),
        "maxEntries": field("MaxEntries"),
        "evictionCount": field("EvictionCount"),
        "fallbackCount": field("FallbackCount"),
    }


def _debug_project_work() -> dict:
    """#1059 SD3: the project work counters, or ``{}`` when unreadable."""
    cctally = sys.modules.get("cctally")
    loader = getattr(cctally, "_load_sibling", None)
    if not callable(loader):
        return {}
    try:
        return dict(loader("_lib_snapshot_cache").project_work_stats())
    except Exception:  # noqa: BLE001 -- diagnostics fail closed.
        return {}


def _debug_project_identity() -> dict:
    """#1059: the project-identity sweep block, or ``{}`` when unreadable."""
    cctally = sys.modules.get("cctally")
    loader = getattr(cctally, "_load_sibling", None)
    if not callable(loader):
        return {}
    try:
        return dict(loader("_lib_snapshot_cache").project_identity_stats())
    except Exception:  # noqa: BLE001 -- diagnostics fail closed.
        return {}


_FRONTIER_MEMORY_MEMO_LOCK = threading.Lock()
_FRONTIER_MEMORY_MEMO: "dict[int, tuple]" = {}


def _frontier_memory_key(frontier, states):
    """``(pinned objects, identity key)`` of a frontier's certificates, or
    ``None`` when they do not have the reusable shape. ``dict.copy()`` takes
    the states in one C call, so a concurrent admit or pop cannot change the
    table's size during the read."""
    if not isinstance(states, dict):
        return None
    try:
        pinned = tuple(
            (provider, state, tuple(vars(state).values()))
            for provider, state in states.copy().items())
    except TypeError:
        return None
    key = (id(states), getattr(frontier, "_fallback_count", None), tuple(
        (provider, id(state), tuple(map(id, values)))
        for provider, state, values in pinned))
    return pinned, key


def _frontier_memory_stats(frontier) -> dict:
    """``frontier.memory_stats()``, recomputed only when its state changed.

    #862 I8d. The estimate walks every retained object of the frontier's
    per-provider certificates (`retained_size_bytes`), which at full size
    took ~14 ms per frontier on every `/api/debug/backend` request, about two
    thirds of the endpoint's CPU, while the states change only when an
    ingest seeds or commits. The walk's result is a function of the objects
    it reaches, so it is reused while the frontier holds the same objects:
    the key is the identity of the states dict, of each provider's state and
    of each of that state's attribute values, plus the fallback counter.
    Every writer of a certificate replaces a state or rebinds an attribute
    (`_admit_frontier_state`, `commit_provider`, the pops); none mutates an
    attribute's container in place, so an unchanged key is an unchanged
    walk. The memo holds the keyed objects, so no identity can be reused by
    a new object while it is the key. Anything that does not have that shape
    is measured directly, every call.

    #862 I8f: the ingest thread can commit while the walk runs, so the walk
    may measure objects the pre-walk key does not name. Its result is kept
    only when the key read again after the walk is unchanged; otherwise it
    is returned for this request and not reused."""
    states = getattr(frontier, "_states", None)
    if not isinstance(states, dict):
        return frontier.memory_stats()
    pinned_key = _frontier_memory_key(frontier, states)
    if pinned_key is None:
        return frontier.memory_stats()
    pinned, key = pinned_key
    with _FRONTIER_MEMORY_MEMO_LOCK:
        hit = _FRONTIER_MEMORY_MEMO.get(id(frontier))
        if hit is not None and hit[0] is frontier and hit[1] == key:
            return dict(hit[3])
    stats = frontier.memory_stats()
    if stats is None:
        return stats
    after = _frontier_memory_key(frontier, getattr(frontier, "_states", None))
    if after is None or after[1] != key:
        return dict(stats)
    with _FRONTIER_MEMORY_MEMO_LOCK:
        _FRONTIER_MEMORY_MEMO[id(frontier)] = (
            frontier, key, (states, pinned), dict(stats))
    return dict(stats)


def _debug_retained_memory(hub, *, main_frontier_stats=None) -> dict:
    """Numeric retained-owner ceilings; never values, keys or source paths."""
    owners: dict[str, dict] = {}
    sources = sys.modules.get("_cctally_dashboard_sources")
    if sources is not None:
        source_stats = dict(
            sources.codex_source_accelerator_memory_stats())
        owners["codexSourceAccelerators"] = _debug_memory_owner(source_stats)
        owners["codexSourceAccelerators"].update({
            "measuredGeneration": int(
                source_stats.get("measuredGeneration", -1)),
            "currentGeneration": int(
                source_stats.get("currentGeneration", 0)),
            "measurementPending": int(
                source_stats.get("measurementPending", 1)),
            "measurementErrorCount": int(
                source_stats.get("measurementErrorCount", 0)),
            # A WRITE-TIME admission refusal, which is a different event from
            # `fallbackCount`: that counts an admission pass finding an
            # oversized bucket already resident, this counts an entry refused
            # by the write that would have retained it. `_debug_memory_owner`
            # returns a fixed six-key set, so without this line the counter
            # reached neither `/api/debug/backend` nor `cctally dashboard-perf`
            # and a refusal nobody could see was a diagnostic nobody had.
            "admissionRefusalCount": int(
                source_stats.get("admissionRefusalCount", 0)),
            "workerAlive": int(source_stats.get("workerAlive", 0)),
        })
        # #862 §1 Amendment F1 (F1.5): the retained legacy source graph a
        # published snapshot holds (an uncovered provider's cold build, or
        # F1.3's per-provider fallback). Counters maintained at charge and
        # release; this read walks nothing.
        legacy_stats = getattr(sources, "legacy_source_graph_memory_stats",
                               None)
        if callable(legacy_stats):
            legacy = dict(legacy_stats())
            owners["legacySourceGraph"] = _debug_memory_owner(legacy)
            owners["legacySourceGraph"].update({
                "holderCount": int(legacy.get("holderCount", 0)),
                "chargeWalkCount": int(legacy.get("chargeWalkCount", 0)),
                "releaseCount": int(legacy.get("releaseCount", 0)),
            })

    cctally = sys.modules.get("cctally")
    loader = getattr(cctally, "_load_sibling", None)
    if callable(loader):
        try:
            snapshot_stats = dict(
                loader("_lib_snapshot_cache").snapshot_accelerator_memory_stats())
            owners["snapshotAccelerators"] = _debug_memory_owner(snapshot_stats)
            owners["snapshotAccelerators"].update({
                "measuredGeneration": int(
                    snapshot_stats.get("measuredGeneration", -1)),
                "currentGeneration": int(
                    snapshot_stats.get("currentGeneration", 0)),
                "measurementPending": int(
                    snapshot_stats.get("measurementPending", 1)),
                "measurementErrorCount": int(
                    snapshot_stats.get("measurementErrorCount", 0)),
                "workerAlive": int(snapshot_stats.get("workerAlive", 0)),
            })
        except Exception:
            pass
        try:
            owners["claudeAssembly"] = _debug_memory_owner(
                loader("_lib_conversation_query").conversation_assembly_cache_stats())
        except Exception:
            pass
        try:
            codex_stats = loader(
                "_lib_codex_conversation_query").codex_conversation_cache_stats()
            owners["codexOutline"] = _debug_memory_owner(
                codex_stats, prefix="outline")
            owners["codexOutlineDerivation"] = _debug_memory_owner(
                codex_stats, prefix="derivation")
        except Exception:
            pass
        try:
            # #862 I8q (§5.11): the Codex browse page-cost reuse (I8o).
            owners["codexPageCost"] = _debug_memory_owner(
                loader("_lib_codex_conversation_query").page_cost_cache_stats(),
                prefix="pageCost")
        except Exception:
            pass
        try:
            owners["outlineTransfers"] = _debug_memory_owner(
                loader("_cctally_dashboard_conversation").outline_transfer_cache_stats())
        except Exception:
            pass
        try:
            # #862 I8g: the browse rail's reuse of unchanged-store reads.
            owners["conversationBrowse"] = _debug_memory_owner(
                loader("_cctally_dashboard_conversation").browse_reuse_cache_stats())
        except Exception:
            pass

    sse_stats = hub.memory_stats() if hub is not None else {
        "estimatedBytes": 0, "maxBytes": _SSE_DELIVERY_MAX_BYTES,
    }
    owners["sseDelivery"] = _debug_memory_owner(sse_stats)
    owners["sseDelivery"].update({
        "subscriberCount": int(sse_stats.get("subscriberCount", 0) or 0),
        "queuedDeliveryCount": int(sse_stats.get("queuedDeliveryCount", 0) or 0),
        "maxQueuedPerSubscriber": int(
            sse_stats.get("maxQueuedPerSubscriber", 1) or 1),
    })

    if callable(main_frontier_stats):
        try:
            stats = main_frontier_stats()
            if stats is not None:
                owners["mainIngestFrontier"] = _debug_memory_owner(stats)
        except Exception:
            pass
    conversation_frontier = getattr(_conversation_sync_pass, "_frontier", None)
    if conversation_frontier is not None:
        owners["conversationIngestFrontier"] = _debug_memory_owner(
            _frontier_memory_stats(conversation_frontier))
    # #862 §5.11: the read models' closed-window LRU, charged on admission.
    try:
        closed = _rm_query().closed_window_stats()
        owners["closedWindows"] = _debug_memory_owner({
            "estimatedBytes": closed["bytes"],
            "maxBytes": closed["maxBytes"],
            "entryCount": closed["entries"],
            "maxEntries": closed["maxEntries"],
            "evictionCount": closed["evictions"],
            "fallbackCount": closed["rejections"],
        })
    except Exception:
        pass

    process_memory = sys.modules.get("_lib_process_memory")
    if process_memory is None:
        import _lib_process_memory as process_memory
    return {
        "ownerEstimatedBytes": sum(
            row["estimatedBytes"] for row in owners.values()),
        "ownerCeilingBytes": sum(row["maxBytes"] for row in owners.values()),
        "processCeilingBytes": _DASHBOARD_PROCESS_MEMORY_CEILING_BYTES,
        "threadCount": threading.active_count(),
        "maxThreadCount": 64,
        "owners": owners,
        # #862 §5.11: reported beside the process-tree series, never for it.
        "allocationHighWater": process_memory.allocation_high_water(),
        "childLifecycle": process_memory.child_lifecycle(),
        # #1157 §5: the high-memory admission point's launch-and-reap ledger
        # and state, and the bulk coordinator's lifecycle (additive).
        "childAdmission": _debug_child_admission(),
    }


def _debug_child_admission() -> dict:
    try:
        import _lib_child_admission
        import _lib_bulk_pass
        adm = _lib_child_admission.admission()
        coord = _lib_bulk_pass.coordinator()
        return {"state": adm.snapshot(), "ledger": adm.ledger(),
                "bulkPasses": [] if coord is None else coord.lifecycle()}
    except Exception:  # noqa: BLE001 — a diagnostic never fails the payload
        return {"state": None, "ledger": [], "bulkPasses": []}


# === Table-driven route dispatch (#279 S5 F5, spec §7) =====================
# Ordered, first-match-wins tables — evaluated top-to-bottom so semantics are
# if/elif-identical to the pre-S5 chains. Each entry is
#   (kind, pattern, handler_method_name, perf, wants_path)
# where:
#   kind        ∈ {"exact", "prefix", "prefix+suffix"} ("prefix+suffix" pattern
#               is a (prefix, suffix) pair, matched startswith AND endswith).
#   perf        None | ("scope", label) | ("phase", label) — the 11 per-route
#               conversation instrumentation wraps (8 _perf_scope + 3
#               _perf_gate().phase); their clean-exit stash_last feeds
#               /api/debug/backend's #276 trace, so this column is load-bearing
#               even though goldens run trace-off (gate P2-1).
#   wants_path  True → the handler is called with the query-stripped path
#               (the 11 path-taking handlers); False → called with no args.
# ``_dispatch`` resolves getattr(self, name) at request time (a monkeypatched
# handler method still intercepts). CSRF / privacy gates stay INSIDE the
# handlers — the table carries no security semantics. Order copies the former
# do_GET/do_POST/do_DELETE chains verbatim: the exact /api/conversations +
# /api/conversation/search entries and the seven /api/conversation/<id>/<suffix>
# prefix+suffix entries ALL precede the bare /api/conversation/ catch-all.
_GET_ROUTES = (
    ("exact", "/api/data", "_serve_api_data", None, False),
    ("exact", "/api/events", "_serve_api_events", None, False),
    ("prefix", "/api/source/", "_handle_get_source_detail", None, True),
    ("prefix", "/api/session/", "_handle_get_session_detail", None, True),
    ("prefix", "/api/project/", "_handle_get_project_detail", None, False),
    ("prefix", "/api/block/", "_handle_get_block_detail", None, True),
    ("prefix", "/api/milestones/", "_handle_get_milestones_week", None, True),
    ("exact", "/api/update/status", "_handle_get_update_status", None, False),
    ("prefix", "/api/update/stream/", "_handle_get_update_stream", None, True),
    ("exact", "/api/share/templates", "_handle_share_templates_get", None, False),
    ("exact", "/api/share/presets", "_handle_share_presets_get", None, False),
    ("exact", "/api/share/history", "_handle_share_history_get", None, False),
    ("exact", "/api/doctor", "_handle_get_doctor", None, False),
    # #620 S2 — the on-demand diagnosis. Exact, so it can neither shadow nor
    # be shadowed by the parameterized conversation routes below (dispatch
    # compares exact paths first, so the placement here is a convention).
    ("exact", "/api/diagnosis", "_handle_get_diagnosis",
     ("scope", "endpoint.diagnosis"), False),
    ("exact", "/api/debug/backend", "_handle_get_debug_backend", None, False),
    ("exact", "/api/debug/backend/write-io", "_handle_get_debug_backend_write_io", None, False),
    ("exact", "/api/conversations/facets", "_handle_get_conversations_facets",
     ("scope", "endpoint.conversations_facets"), False),
    ("exact", "/api/conversations", "_handle_get_conversations",
     ("scope", "endpoint.conversations"), False),
    ("exact", "/api/conversation/search", "_handle_get_conversation_search",
     ("scope", "endpoint.conversation_search"), False),
    ("prefix", "/api/conversation/outline-transfer/",
     "_handle_get_conversation_outline_transfer",
     ("scope", "endpoint.conversation_outline_transfer"), True),
    ("prefix+suffix", ("/api/conversation/", "/payload"),
     "_handle_get_conversation_payload",
     ("phase", "endpoint.conversation_payload"), True),
    ("prefix+suffix", ("/api/conversation/", "/media"),
     "_handle_get_conversation_media",
     ("phase", "endpoint.conversation_media"), True),
    ("prefix+suffix", ("/api/conversation/", "/outline"),
     "_handle_get_conversation_outline",
     ("scope", "endpoint.conversation_outline"), True),
    ("prefix+suffix", ("/api/conversation/", "/find"),
     "_handle_get_conversation_find",
     ("scope", "endpoint.conversation_find"), True),
    ("prefix+suffix", ("/api/conversation/", "/events"),
     "_handle_get_conversation_events",
     ("phase", "endpoint.conversation_events"), True),
    ("prefix+suffix", ("/api/conversation/", "/export"),
     "_handle_get_conversation_export",
     ("scope", "endpoint.conversation_export"), True),
    ("prefix+suffix", ("/api/conversation/", "/anon-map"),
     "_handle_get_conversation_anon_map",
     ("scope", "endpoint.conversation_anon_map"), True),
    ("prefix+suffix", ("/api/conversation/", "/prompts"),
     "_handle_get_conversation_prompts",
     ("scope", "endpoint.conversation_prompts"), True),
    ("prefix", "/api/conversation/", "_handle_get_conversation_detail",
     ("scope", "endpoint.conversation_detail"), True),
)

#: Each route's request ceiling (#787 / #861 spec 5.1 orchestration table,
#: AD13). A route not named here runs under `query(interactive)`, including
#: those that touch no store (`/api/data`, `/api/events`, the update routes).
#: The snapshot routes render the owner's published Doctor block; one with
#: none renders the deferred placeholder and notifies the owner, and never
#: gathers (AD28, which supersedes AD27's `diagnostic` ceiling here).
def _route_source_detail_providers(_handler, path: str) -> tuple:
    source = path[len("/api/source/"):].split("/", 1)[0]
    return (source,) if source in ("claude", "codex") else ()


def _route_milestones_providers(_handler, path: str) -> tuple:
    # Claude's milestone history reads stats.db only; a Codex cycle's spend
    # reads its accounting.
    source = path[len("/api/milestones/"):].split("/week/", 1)[0]
    return ("codex",) if source == "codex" else ()


def _route_diagnosis_providers(handler, _path: str) -> tuple:
    import urllib.parse as _urlparse
    query = _urlparse.parse_qs(_urlparse.urlparse(handler.path).query)
    source = (query.get("source") or ["claude"])[0] or "claude"
    return (source,) if source in ("claude", "codex", "all") else ()


#: #862 §5.6 (R4): the routes that read a provider's accounting from the
#: store (not from the published snapshot), and which providers a request
#: of each reads. ``_dispatch`` answers 503 while one of them is being
#: refilled. Share render/compose decide inside the share builder (only a
#: period override reads the store); the conversation routes read the
#: conversations store, which a refill does not touch.
_ROUTE_ACCOUNTING_PROVIDERS = {
    "_handle_get_session_detail": lambda _h, _p: ("claude",),
    "_handle_get_block_detail": lambda _h, _p: ("claude",),
    "_handle_get_project_detail": lambda _h, _p: ("claude",),
    "_handle_get_source_detail": _route_source_detail_providers,
    "_handle_get_milestones_week": _route_milestones_providers,
    "_handle_get_diagnosis": _route_diagnosis_providers,
}


#: #862 F10 (spec §4.2 items 1 and 3, §5.8): the request routes that compute
#: accounting money on the request thread — session, block, project and
#: source detail, the milestone week and cycle detail, and share render and
#: compose (a period override rebuilds panels; the share data digest, version
#: 3, hashes their values) — publish exact sums rounded once, as the build
#: does, so a detail equals its published row and one digest version names
#: one arithmetic. The diagnosis keeps the `explain` kernel's own arithmetic
#: (§5.8), and every CLI command keeps its folds.
_EXACT_MONEY_ROUTES = frozenset({
    "_handle_get_session_detail", "_handle_get_block_detail",
    "_handle_get_project_detail", "_handle_get_source_detail",
    "_handle_get_milestones_week", "_handle_share_render_post",
    "_handle_share_compose_post",
})


@contextlib.contextmanager
def _route_money(name: str):
    """Exact money arithmetic for the block when ``name`` is one of
    ``_EXACT_MONEY_ROUTES`` (a context variable: this request's thread
    only)."""
    if name not in _EXACT_MONEY_ROUTES:
        yield
        return
    token = _lib_exact_sum.set_exact_money(True)
    try:
        yield
    finally:
        _lib_exact_sum.reset_exact_money(token)


_ROUTE_CEILINGS = {
    # Diagnostics: diagnostic sessions and the metadata reader, recovery
    # suppressed (spec 5.12).
    "_handle_get_debug_backend": "diagnostic",
    "_handle_get_debug_backend_write_io": "diagnostic",
    "_handle_post_alerts_test": "diagnostic",
    # Writes one small file and opens no store (#1185).
    "_handle_post_pricing_dismiss": "query",
    # Live-tail: the read phase narrows to `query(interactive)` per cycle,
    # the ingest phase runs the request entries at this ceiling (5.9).
    "_handle_get_conversation_events": "request_writer",
    # Effectful routes: today's refresh and persistence (AD6, AD13).
    "_handle_get_doctor": "process",
    "_handle_post_sync": "process",
    "_handle_post_settings": "process",
}

_POST_ROUTES = (
    ("exact", "/api/auth", "_handle_post_auth", None, False),
    ("exact", "/api/sync", "_handle_post_sync", None, False),
    ("exact", "/api/settings", "_handle_post_settings", None, False),
    ("exact", "/api/alerts/test", "_handle_post_alerts_test", None, False),
    ("exact", "/api/update", "_handle_post_update", None, False),
    ("exact", "/api/update/dismiss", "_handle_post_update_dismiss", None, False),
    ("exact", "/api/pricing/dismiss", "_handle_post_pricing_dismiss", None, False),
    ("exact", "/api/share/render", "_handle_share_render_post", None, False),
    ("exact", "/api/share/compose", "_handle_share_compose_post", None, False),
    ("exact", "/api/share/presets", "_handle_share_presets_post", None, False),
    ("exact", "/api/share/presets/rename", "_handle_share_presets_rename_post",
     None, False),
    ("exact", "/api/share/history", "_handle_share_history_post", None, False),
    ("exact", "/api/debug/backend/trace", "_handle_post_debug_backend_trace",
     None, False),
)

_DELETE_ROUTES = (
    ("prefix", "/api/conversation/outline-transfer/",
     "_handle_delete_conversation_outline_transfer", None, True),
    ("prefix", "/api/share/presets/", "_handle_share_presets_delete", None, False),
    ("exact", "/api/share/history", "_handle_share_history_delete", None, False),
)


def _doctor_route_owner_phase(state) -> None:
    """`GET /api/doctor`'s owner step after its gather (AD6): it runs at the
    route's `process` ceiling. The dashboard's gather is shallow
    (``deep=False``), so it produces no #1054 scan checkpoint and there is
    nothing to publish; the step is the seam where a publication belongs."""
    return None


class DashboardHTTPHandler(BaseHTTPRequestHandler):
    """Routes:
        GET /                       → dashboard.html
        GET /static/<path>          → file in STATIC_DIR
        GET /api/data               → one-shot JSON snapshot   (Task 4)
        GET /api/events             → SSE stream                (Task 5)
        GET /api/session/:id        → per-session detail JSON   (v2)
        GET /api/block/:start_at    → per-block detail JSON     (v3)
        GET /api/doctor             → full doctor report JSON   (spec §5.6)
        POST /api/sync              → trigger a sync tick       (v2)
    Anything else → 404.

    Class attributes set by cmd_dashboard before serve_forever():
        hub            : SSEHub
        snapshot_ref   : _SnapshotRef
        static_dir     : pathlib.Path
        sync_lock      : threading.Lock  (v2)
        run_sync_now   : () -> None      (v2, staticmethod)
    """

    # #279 S1 F3: bound request-parse reads and stalled sends. SSE streams
    # write keep-alives every <=15s, so a 60s stalled send == dead client;
    # http.server treats a socket timeout as close_connection. Slow-loris guard.
    timeout = 60

    hub: "SSEHub" = None                     # type: ignore[assignment]
    snapshot_ref: "_SnapshotRef" = None       # type: ignore[assignment]
    static_dir: pathlib.Path = STATIC_DIR
    sync_lock: "threading.Lock" = None        # type: ignore[assignment]
    run_sync_now: "staticmethod" = None        # type: ignore[assignment]
    # Mirrors cmd_dashboard's --no-sync arg so request handlers respect
    # the same intent as the panel build path. Default False keeps
    # detail-handler behavior symmetric with the panel under both modes.
    no_sync: bool = False
    # F3: canonical tz token from `--tz` (or None). When non-None, every
    # request handler that builds an envelope or resolves the display zone
    # routes through `_apply_display_tz_override` so the override wins
    # over `config.display.tz`. Set by cmd_dashboard before serve_forever.
    display_tz_pref_override: "str | None" = None
    # Doctor (spec §5.5, §7.4): the host the dashboard process is
    # ACTUALLY bound to (`args.host`). Threaded into `doctor_gather_state`
    # so `safety.dashboard_bind` reflects the running state — the CLI
    # path leaves this None and only sees the `config.json` view, which
    # is the Codex H4 finding. Set by cmd_dashboard before serve_forever.
    cctally_host: "str | None" = None
    # Conversation viewer (Plan 2, spec §5): the resolved
    # `dashboard.expose_transcripts` opt-in. False = transcript endpoints
    # are served only over loopback; True = LAN devices reach them at the
    # bind's IP literal (anti-DNS-rebinding still rejects hostnames). Set by
    # cmd_dashboard before serve_forever; the per-request gate
    # (`_require_transcripts_allowed`) ANDs this with the request Host.
    cctally_expose_transcripts: bool = False
    # Per-process LAN API token. None preserves the byte-stable loopback and
    # explicit opt-out behavior; a value gates every /api/* request.
    cctally_api_token: "str | None" = None

    # Access log stays silent (deliberate — noisy in the parent terminal),
    # but server errors are REAL as of #279 S2: log_error routes through
    # the _lib_log chokepoint. stdlib send_error() calls
    # log_error("code %d, message %s", code, message) for EVERY error
    # response — routine 400/403/404 rejections included — so the
    # stdlib-generated form is filtered: <500 drops, >=500 logs (covers
    # send_error(500) sites with no explicit log_error call).
    # Handler-authored log_error calls always log.
    def log_message(self, fmt: str, *args) -> None:
        pass

    def log_error(self, fmt: str, *args) -> None:
        if fmt.startswith("code ") and args and isinstance(args[0], int) \
                and args[0] < 500:
            return
        _lib_log.get_logger("dashboard").error(
            "%s - %s", self.address_string(),
            (fmt % args) if args else fmt,
        )

    def _method_not_allowed_for_settings(self) -> bool:
        """If the request targets /api/settings, send 405 and return True.

        Per spec §error-matrix and RFC 9110 §15.5.6: non-POST requests to
        /api/settings must return 405 Method Not Allowed with an Allow
        header listing the supported methods. Using send_error would
        lose the Allow header, so we hand-roll the response via
        _respond_json plus an explicit Allow header.
        """
        if self.path.split("?", 1)[0] == "/api/settings":
            encoded = encode_dashboard_json_bytes(
                {"error": "method not allowed"}
            )
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
            return True
        return False

    def _dispatch(self, table) -> bool:
        """First-match-wins dispatch over a module-level route table (§7).

        Returns True when a route matched (and its handler ran), False when
        none matched — the caller then sends the method's exact 404/501
        fallback. Byte-identical to the former if/elif chains: same order,
        same match predicates, same per-route perf wrap. ``getattr`` resolves
        the handler at request time so a monkeypatched method still
        intercepts; ``wants_path`` threads the query-stripped path into the
        eleven path-taking handlers. (NOTE: returning a bool, not ``fn()`` —
        the void handlers all return None, so a None-return contract could not
        tell "handled" from "unmatched".)
        """
        path = self.path.split("?", 1)[0]
        for kind, pattern, name, perf, wants_path in table:
            if kind == "exact":
                hit = path == pattern
            elif kind == "prefix":
                hit = path.startswith(pattern)
            else:  # "prefix+suffix": pattern is (prefix, suffix)
                hit = path.startswith(pattern[0]) and path.endswith(pattern[1])
            if not hit:
                continue
            fn = getattr(self, name)
            args = (path,) if wants_path else ()
            _request_cpu_begin(name)
            try:
                with self._route_ceiling(name), _route_money(name):
                    if (self._refuse_rebuilding_route(name, path)
                            or self._refuse_antigravity_conversation(name, path)):
                        return True
                    if perf is None:
                        fn(*args)
                    elif perf[0] == "scope":
                        with self._perf_scope(perf[1]):
                            fn(*args)
                    else:  # "phase"
                        with self._perf_gate().phase(perf[1]):
                            fn(*args)
            finally:
                _request_cpu_checkpoint(finished=True)
            return True
        return False

    @staticmethod
    def _request_cpu_checkpoint() -> None:
        """A long-lived stream's per-iteration CPU checkpoint (#862 I8d)."""
        _request_cpu_checkpoint()

    def _refuse_rebuilding_route(self, name: str, path: str) -> bool:
        """#862 §5.6 (R4): a detail route that reads a provider's accounting
        from the store answers the existing source-availability reason with
        a retryable 503 while that provider's base rows are being refilled,
        instead of reading the partial refill (a detail of a row the frozen
        publication shows would otherwise be "not found" or partial). True
        when it answered."""
        reader = _ROUTE_ACCOUNTING_PROVIDERS.get(name)
        providers = reader(self, path) if reader is not None else ()
        if not providers:
            return False
        import _cctally_read_model_serving as serving
        try:
            serving.refuse_rebuilding(providers)
        except serving.SourceRebuilding as exc:
            _send_source_rebuilding(self, exc)
            return True
        return False

    def _refuse_antigravity_conversation(self, name: str, path: str) -> bool:
        """Answer a conversation route asked for Antigravity with the typed
        refusal (#1146 §6.10): that provider has no conversation reader yet.
        A request the transcript gate refuses is left to its handler's 403.
        True when it answered."""
        if "conversation" not in name:
            return False
        import _lib_conversation_dispatch as dispatch
        asked = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query).get("source") == ["antigravity"]
        if not asked:
            key = urllib.parse.unquote(
                path.removeprefix("/api/conversation/").split("/", 1)[0])
            identity = dispatch._decode_identity_v1(key) or {}
            asked = identity.get("source") == "antigravity"
        if not asked or not self._transcripts_visible_to_request():
            return False
        self._respond_json(400, {
            "error": "Antigravity conversations aren't available here yet.",
            "code": "antigravity_conversations_unavailable",
        })
        return True

    @contextlib.contextmanager
    def _route_ceiling(self, name: str):
        """Run one routed request under its ceiling (#787 / #861 spec 5.1,
        AD13): a fresh `operation_boundary` (the request's violation latch)
        and the route's authority from `_ROUTE_CEILINGS`, both cleared on
        exit, so a keep-alive request served next on this thread starts with
        no authority and no latch.

        A `QueryAuthorityViolation` (a BaseException, so no handler's
        ``except Exception`` swallowed it) is logged and answered with the
        existing privacy-safe 500 when no response has started; after the
        headers, the only valid recovery is closing the connection.
        `send_response` refuses publication while the latch is set (5.2).

        A read route's stats.db reads run beside a live writer, waiting for a
        commit only inside their own budget (#1199, `stats_beside_writer`)."""
        kind = _ROUTE_CEILINGS.get(name, "query")
        policy = {"query": "interactive", "request_writer": "interactive",
                  "diagnostic": "diagnostic"}.get(kind)
        self._cctally_response_started = False
        self._cctally_refusing = False
        beside_writer = (_store_access().stats_beside_writer()
                         if kind in ("query", "request_writer")
                         else contextlib.nullcontext())
        try:
            with _cctally_core.operation_boundary(f"http:{name}"):
                with _cctally_core.establish_authority(kind, policy=policy):
                    with beside_writer:
                        yield
        except _cctally_core.QueryAuthorityViolation as exc:
            self.log_error("%s refused: store authority violation: %s",
                           name, exc)
            if self._cctally_response_started:
                self.close_connection = True
                return
            self._cctally_refusing = True
            try:
                self._respond_json(500, {"error": "internal error"})
            except OSError:
                self.close_connection = True
        finally:
            self._cctally_refusing = False

    def send_response(self, code, message=None) -> None:
        """Every response status goes through here: refuse publication when
        the request's operation recorded a store-authority violation, even
        one a handler swallowed (#787 / #861 spec 5.2)."""
        if not getattr(self, "_cctally_refusing", False):
            _cctally_core.check_publishable()
        self._cctally_response_started = True
        super().send_response(code, message)

    def _require_api_auth(self) -> bool:
        """Authenticate an API request before any route or method dispatch."""
        if not self.path.split("?", 1)[0].startswith("/api/"):
            return True
        token = type(self).cctally_api_token
        if token is None:
            return True

        authorization = self.headers.get_all("Authorization", [])
        supplied = None
        if authorization:
            if (len(authorization) == 1
                    and authorization[0].startswith("Bearer ")):
                candidate = authorization[0][len("Bearer "):]
                if candidate:
                    supplied = candidate
        else:
            supplied = _dashboard_token_from_cookie(
                self.headers.get("Cookie", "")
            )
        if (supplied is not None and supplied.isascii()
                and hmac.compare_digest(supplied, token)):
            return True

        encoded = encode_dashboard_json_bytes({"error": "unauthorized"})
        self.send_response(401)
        self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(encoded)
        return False

    def do_GET(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        if self._method_not_allowed_for_settings():
            return
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._serve_static_file(self.static_dir / "dashboard.html",
                                    "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            # #207 D11 — serve the SVG favicon for the browser's default
            # /favicon.ico request so it stops 404-ing even absent the
            # <link rel="icon"> in dashboard.html. Vite copies public/ verbatim
            # into the build output, so favicon.svg lands under static_dir.
            self._serve_static_file(self.static_dir / "favicon.svg",
                                    "image/svg+xml")
            return
        if path.startswith("/static/"):
            # Defense in depth: a lexical ".." pre-check is bypassable via
            # percent-encoding (e.g., %2e%2e), so the authoritative guard is the
            # resolve() + relative_to() containment check below. The pre-check
            # stays as a fast rejection for plain-text ".." and absolute paths.
            rel = path[len("/static/"):]
            if ".." in rel.split("/") or rel.startswith("/"):
                self.send_error(400, "bad path")
                return
            candidate = (self.static_dir / rel).resolve()
            try:
                candidate.relative_to(self.static_dir.resolve())
            except ValueError:
                self.send_error(403, "forbidden")
                return
            ctype = self._content_type_for(candidate)
            self._serve_static_file(candidate, ctype)
            return
        if not self._dispatch(_GET_ROUTES):
            self.send_error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        # No _method_not_allowed_for_settings() guard here (gate P1-3): POST
        # /api/settings must route to _handle_post_settings, not 405.
        if not self._dispatch(_POST_ROUTES):
            self.send_error(404, "not found")

    # --- 405 overrides for /api/settings -------------------------------
    # BaseHTTPRequestHandler answers unknown methods with 501 Not
    # Implemented. Spec §error-matrix mandates 405 Method Not Allowed
    # (with Allow: POST) for non-POST requests against /api/settings.
    # For other paths we fall through to send_error(501) so the rest of
    # the surface keeps stdlib semantics.
    def do_PUT(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        if self._method_not_allowed_for_settings():
            return
        self.send_error(501, "Unsupported method ('PUT')")

    def do_DELETE(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        if self._method_not_allowed_for_settings():
            return
        if not self._dispatch(_DELETE_ROUTES):
            self.send_error(501, "Unsupported method ('DELETE')")

    def do_PATCH(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        if self._method_not_allowed_for_settings():
            return
        self.send_error(501, "Unsupported method ('PATCH')")

    def do_HEAD(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        if self._method_not_allowed_for_settings():
            return
        self.send_error(501, "Unsupported method ('HEAD')")

    def do_OPTIONS(self) -> None:  # noqa: N802 — stdlib API
        if not self._require_api_auth():
            return
        if self._method_not_allowed_for_settings():
            return
        self.send_error(501, "Unsupported method ('OPTIONS')")

    def _handle_post_auth(self) -> None:
        """Bridge an accepted Bearer token to a browser-native session cookie."""
        token = type(self).cctally_api_token
        if token is None:
            self.send_error(404, "not found")
            return
        self.send_response(204)
        self.send_header(
            "Set-Cookie",
            f"cctally_dashboard_token={token}; Path=/api; "
            "HttpOnly; SameSite=Strict",
        )
        self.end_headers()

    @classmethod
    def publish_activity(cls) -> None:
        """Republish the held snapshot so a new counter reaches clients now.

        #583 S2 spec 6.2 publication point 1: acknowledge an accepted request
        without waiting for a rebuild. The reference re-stamps its held
        snapshot on every mutation, so ``get()`` already carries the new
        ``requested_id``.
        """
        ref = getattr(cls, "snapshot_ref", None)
        hub = getattr(cls, "hub", None)
        if ref is None or hub is None:
            return
        hub.publish(ref.get())

    @classmethod
    def mark_rebuilding(cls, value: bool) -> None:
        """Publish the in-flight flag for a HANDLER-driven rebuild.

        #583 S2 §6.3. `rebuilding` describes the rebuild, not the thread that
        started it, and an UNCONTENDED manual refresh rebuilds synchronously
        right here — `202 queued` is only the contended branch. Without this
        pair a user clicking the sync chip ran a multi-second rebuild during
        which every other connected tab published `rebuilding: false` and could
        not tell a busy dashboard from a wedged one.

        Publishes only on a real transition, exactly like the sync loop's
        collaborator, so the rebuild's own terminal publish (`set_final`) leaves
        the trailing mark with nothing to say.
        """
        ref = getattr(cls, "snapshot_ref", None)
        hub = getattr(cls, "hub", None)
        if ref is None or hub is None:
            return
        if ref.mark_rebuilding(value):
            hub.publish(ref.get())

    def _handle_post_sync(self) -> None:
        """Trigger refresh-usage + snapshot rebuild on user demand.

        Flow:
          1. Origin/Host CSRF check.
          2. Non-blocking acquire. A machine nudge, or a held lock, enqueues
             on ``_SnapshotRef`` and answers 202 with the request identifier
             and this process's server epoch.
          3. Lock free, human click: exactly the pre-#583 path — under
             --no-sync skip refresh; otherwise call ``_refresh_usage_inproc()``;
             always call run_sync_now_locked.
          4. Return 204 on clean success, 200 + JSON warnings on
             non-ok refresh status or a rebuild whose published frame
             records a sync error (``sync_failed``, #1196 §6.9), 500 on
             unexpected exception.

        Lock scope spans both refresh + rebuild so the periodic background
        thread cannot fire a redundant rebuild between the two steps.
        run_sync_now_locked assumes the caller holds sync_lock - that's the
        whole point of the Task 0 lock split.

        #583 S2. The bounded acquire and its 503 are gone. A click landing
        inside the periodic thread's lock-hold used to wait up to ~2s and then
        503 on stuck contention, which silently dropped the user's intent; it
        now queues, is serviced by the sync loop under the duty floor, and its
        settlement arrives on the published frame. This endpoint's status
        vocabulary is 403 / 202 / 200 / 204 / 500. The two other 503 sites
        (quota_projection_incomplete) are untouched.

        A MACHINE NUDGE always queues, even when the lock is free. This is
        load-bearing: cmd_record_usage fires at Claude Code's status-line
        cadence, so a nudge taking the synchronous path would rebuild at that
        frequency and reopen the #313 peg, bypassing the loop's floor. The
        nudge is identified by an explicit ``queue=1``; an older refresh-usage
        binary posting without it takes the synchronous path, which is today's
        behaviour.

        --no-sync mode: refresh skipped (frozen mode preserves "no network
        calls"), rebuild still runs with skip_sync=True (the wired
        staticmethod closes over args.no_sync, so the no-arg call DTRT). A
        manual request there acquires sync_lock BLOCKING rather than
        non-blocking, because nothing would drain a queue in that mode —
        bounded by ``_DASHBOARD_NO_SYNC_LOCK_TIMEOUT_SECONDS``, past which it
        answers 200 with a ``sync_busy`` warning rather than pinning the
        handler thread on a wedged rebuild. A
        machine nudge is REFUSED there with 204 and enqueues nothing: the
        documented contract freezes data to the startup snapshot, and a queued
        nudge serviced by a skip_sync rebuild would read newly persisted rows
        and unfreeze it. A manual refresh=1 states the skip with a
        ``refresh_skipped_no_sync`` warning instead of performing no refresh
        silently.

        Refresh failures DO NOT cause 500 - they surface as warnings in the
        200 envelope and the rebuild still runs so the snapshot stays
        fresh. Only an unexpected rebuild crash produces 500.

        ``?source=`` (#1146 §6.10): absent, ``claude`` and ``codex`` are the
        flow above. ``antigravity`` never refreshes usage: it asks the ingest
        worker for a check and answers 202 with that request's number, whose
        result arrives in ``sources.antigravity.sync``; with no worker
        (``--no-sync``) it is the rebuild alone. ``all`` is the flow above
        plus such a request, whose number joins the answer.
        """
        if not self._check_origin_csrf():
            return
        cls = type(self)
        sync_lock = cls.sync_lock
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
        named = query.get("source", ["claude"])
        if len(named) != 1 or named[0] not in _SYNC_SOURCES:
            self._respond_json(400, {
                "code": "unknown_source",
                "error": "source must be " + ", ".join(_SYNC_SOURCES[:-1])
                         + f" or {_SYNC_SOURCES[-1]}",
            })
            return
        antigravity_only = named[0] == "antigravity"
        worker = (_antigravity_dashboard().active_worker()
                  if named[0] in ("antigravity", "all") else None)
        antigravity_request = None if worker is None else worker.request_check()
        if antigravity_only and worker is not None:
            self._respond_json(202, {
                "source": "antigravity",
                "request_id": antigravity_request,
                "server_epoch": cls.snapshot_ref.server_epoch,
            })
            return

        def answer(status, payload):
            """Today's answer, with the Antigravity request under ``all``."""
            if antigravity_request is not None:
                payload["antigravity_request_id"] = antigravity_request
            self._respond_json(status, payload)

        do_refresh = (not antigravity_only
                      and query.get("refresh", ["1"])[0] != "0")
        is_machine_nudge = query.get("queue", ["0"])[0] == "1"

        if is_machine_nudge and cls.no_sync:
            self.send_response(204)
            self.end_headers()
            return

        # Under --no-sync a manual request WAITS for the lock rather than
        # queueing. Nothing drains a queue in that mode (`sync_thread` is None),
        # and the lock is not always free there: POST /api/settings calls
        # `run_sync_now()`, which takes it blocking precisely so a config change
        # propagates in a mode whose periodic thread never runs. A click landing
        # inside that hold used to answer 202 for a batch nobody could capture,
        # leaving `requested_id > started_id` true forever. The holder in that
        # mode is always another short synchronous rebuild, so the wait is
        # bounded. The machine-nudge refusal above is unaffected.
        if cls.no_sync and not is_machine_nudge:
            if not sync_lock.acquire(
                    timeout=_DASHBOARD_NO_SYNC_LOCK_TIMEOUT_SECONDS):
                # A wedged rebuild, not ordinary contention: the holder in this
                # mode is one short synchronous rebuild. Say so instead of
                # pinning this thread for the life of the process.
                answer(200, {
                    "status": "ok",
                    "warnings": [{"code": "sync_busy"}],
                })
                return
            acquired = True
        else:
            acquired = not is_machine_nudge and sync_lock.acquire(blocking=False)
        if not acquired:
            # `cls.no_sync` is UNREACHABLE-false here today, so the guard never
            # subtracts anything: a manual request under --no-sync took the
            # bounded blocking acquire above and either holds the lock or has
            # already answered, and a machine nudge under --no-sync answered 204
            # before either branch. The guard is kept because it states the
            # invariant the queue depends on — nothing drains a queue under
            # --no-sync, so a queued batch there must never carry an OAuth
            # intent — and a future queueing path in that mode would silently
            # violate it if this were dropped as dead code.
            request_id = cls.snapshot_ref.request_sync(
                refresh=do_refresh and not cls.no_sync
            )
            _OWNER_ATTENTION_EVENT.set()    # end the loop's wait (#1218)
            cls.publish_activity()          # acknowledge before responding
            answer(202, {
                "status": "queued",
                "request_id": request_id,
                "server_epoch": cls.snapshot_ref.server_epoch,
            })
            return
        try:
            with _rebuilding_claim(cls.mark_rebuilding):
                warnings: list = []
                if antigravity_only:
                    warnings.append({"code": "antigravity_sync_skipped_no_sync"})
                frame = None
                if do_refresh:
                    if cls.no_sync:
                        warnings.append({"code": "refresh_skipped_no_sync"})
                    else:
                        result = _refresh_usage_inproc()
                        if result.status != "ok":
                            warnings.append({"code": result.status})
                try:
                    with _http_refresh_scope(cls) as handed:
                        # #1196 §6.9: the outcome is the frame this refresh
                        # published, read inside the lock hold, never the
                        # reference afterwards (another publisher may have
                        # replaced it).
                        frame = cls.run_sync_now_locked()
                except Exception as exc:
                    self.log_error("/api/sync rebuild failed: %r", exc)
                    self.send_error(500, "sync failed")
                    return
        finally:
            sync_lock.release()

        request_id = getattr(handed, "request_id", None)
        if request_id is not None:
            # #1157 spec §3.2: the refresh met a bulk pass and handed it to
            # the periodic owner (no ingest here); answer with the existing
            # queued shape, keeping any refresh warning gathered before it.
            cls.publish_activity()
            queued = {
                "status": "queued",
                "request_id": request_id,
                "server_epoch": cls.snapshot_ref.server_epoch,
            }
            if warnings:
                queued["warnings"] = warnings
            answer(202, queued)
            return
        if getattr(frame, "last_sync_error", None):
            warnings.append({"code": "sync_failed"})
        if warnings:
            answer(200, {"status": "ok", "warnings": warnings})
        elif antigravity_request is not None:
            answer(200, {"status": "ok"})       # a 204 has no body for it
        else:
            self.send_response(204)
            self.end_headers()

    def _check_origin_csrf(self) -> bool:
        """Return True if Origin matches the request's Host header; else 403.

        Host-header parity: the browser's ``Origin`` header (host:port) must
        equal its ``Host`` header (host:port), case-insensitive. This blocks
        cross-origin browser attacks regardless of what the server bound to
        (no need to know own LAN IP at startup) AND preserves loopback
        aliasing for free (localhost ↔ 127.0.0.1 ↔ ::1 all flow through
        naturally because Host and Origin both come from the URL bar).
        Missing Origin or Host → 403. Shared across /api/sync,
        /api/settings, and /api/alerts/test.
        """
        import urllib.parse as _urlparse  # stdlib — local import (matches existing pattern in this module)
        origin = self.headers.get("Origin", "")
        host_header = self.headers.get("Host", "")
        if not origin or not host_header:
            self._respond_403("origin missing")
            return False
        try:
            origin_authority = _urlparse.urlsplit(origin).netloc
        except ValueError:
            self._respond_403("origin malformed")
            return False
        if not origin_authority:
            self._respond_403("origin malformed")
            return False
        if origin_authority.lower() != host_header.lower():
            self._respond_403("origin mismatch")
            return False
        return True

    def _respond_403(self, reason: str) -> None:
        """Send 403 in the right body shape for the calling endpoint.

        /api/sync uses send_error (text body) for backwards compat with
        existing fixture goldens; /api/settings + /api/alerts/test use
        the JSON shape every other 4xx response on those paths uses.
        """
        path = self.path.split("?", 1)[0]
        if path == "/api/sync":
            self.send_error(403, reason.title())
        else:
            self._respond_json(403, {"error": reason})

    @staticmethod
    def _transcript_gate():
        """Lazy-load the pure transcript-access gate kernel (Plan 2, §5)."""
        return sys.modules["cctally"]._load_sibling("_lib_transcript_access")

    def _transcripts_visible_to_request(self) -> bool:
        """Single source of truth for "may transcripts be served to THIS
        request?" Composes the bind gate (`transcripts_allowed`) with the
        per-request Host allowlist (`host_allowed_for_transcripts`,
        anti-DNS-rebinding). Spec §5.

        `_require_transcripts_allowed` (the GET-route 403 gate) and the
        `transcriptsEnabled` client signal on BOTH the `/api/data` route
        (`_serve_api_data`) and the SSE stream (`_serve_api_events`) route
        through this predicate so they are contractually identical — a future
        one-line drift can never re-introduce the enabled-then-403 desync.
        """
        ta = self._transcript_gate()
        expose = bool(type(self).cctally_expose_transcripts)
        return (ta.transcripts_allowed(type(self).cctally_host, expose)
                and ta.host_allowed_for_transcripts(
                    self.headers.get("Host", ""), expose))

    def _require_transcripts_allowed(self) -> bool:
        """True if transcripts may be served to THIS request; else emit 403 and
        return False. Spec §5.
        """
        if not self._transcripts_visible_to_request():
            self._respond_403("transcripts not exposed")
            return False
        return True

    @staticmethod
    def _perf_gate():
        """Lazy-load the opt-in backend phase-instrumentation collector (#276).
        Near-noop when tracing is off (``phase()`` returns a shared singleton),
        so the coarse ``endpoint.*`` wraps in ``do_GET`` cost nothing by
        default."""
        return sys.modules["cctally"]._load_sibling("_lib_perf")

    @contextlib.contextmanager
    def _perf_scope(self, name):
        """Like ``_perf_gate().phase(name)`` but ALSO stashes the completed root
        so the loopback ``/api/debug/backend`` surface can read a CONVERSATION
        trace, not just the ``/api/data`` snapshot tree (Session C / M5 — the
        Session A dead-end: no ``stash_last`` ran on a request thread). On enter
        it ``reset_thread()``s (each conversation handler runs on its own request
        thread, so this can't clobber the snapshot-build thread's tree) and opens
        ``phase(name)``; on clean exit it stashes ``current_root()``. Near-noop
        when ``CCTALLY_PERF_TRACE`` is off — ``phase()`` returns ``_NULL_PHASE``,
        no root is pushed, so ``current_root()`` is ``None`` and ``stash_last``
        early-returns. Used ONLY for the short-lived, assembly-relevant routes;
        the long-lived ``/events`` SSE keeps a plain, non-stashing wrap (Codex F3)
        so it can never overwrite the last useful assembly trace on disconnect."""
        perf = self._perf_gate()
        perf.reset_thread()
        with perf.phase(name):
            yield
        try:
            perf.stash_last(
                perf.current_root(),
                generated_at=dt.datetime.now(dt.timezone.utc).isoformat())
        except Exception:  # noqa: BLE001 — a diagnostic stash must never 500
            pass

    def _require_debug_backend_allowed(self) -> bool:
        """Gate for ``/api/debug/backend`` (issue #276) — STRICTER than the
        transcript gate.

        PRIMARY: the TCP peer (``client_address[0]``) must be loopback — the
        unspoofable signal (the dashboard can bind ``0.0.0.0``, so a
        ``Host``-only check is spoofable). DEFENSE-IN-DEPTH: the ``Host``
        authority must ALSO be an IP-literal loopback (anti-DNS-rebinding).
        ``expose_transcripts`` is NEVER consulted. 403 + ``False`` otherwise.
        """
        ta = self._transcript_gate()
        peer = self.client_address[0] if self.client_address else ""
        host = self.headers.get("Host")
        if not ta.debug_backend_allowed(peer, host):
            self._respond_403("forbidden")
            return False
        return True

    def _handle_get_debug_backend(self) -> None:
        """GET ``/api/debug/backend`` — loopback-only backend diagnostic (#276).

        Returns the last completed snapshot build's phase-timing tree (present
        only if the dashboard was started with ``CCTALLY_PERF_TRACE=1``; else
        ``null`` + a ``tracing_disabled`` note) plus on-demand cache-table row
        counts and signature legs. Leaks no prompt / prose / paths — timings,
        counts, flag names, and safe cache-table names only. ``schemaVersion``
        is 1 but the surface is documented UNSTABLE (a diagnostic, not a
        consumer contract): phase names / nesting / fields may change without a
        version bump.
        """
        if not self._require_debug_backend_allowed():
            return
        perf = self._perf_gate()
        last = perf.last_backend_perf()
        last_ingest = perf.last_ingest_perf()
        try:
            source_bundle = self.snapshot_ref.get().source_bundle
        except Exception:  # noqa: BLE001 -- diagnostics fail closed.
            source_bundle = None
        # #862 I8p: the store reads are replayed per store while that store
        # is unchanged (`_debug_store_keys`), and every part of the body that
        # is a function of a state object (the phase trees, the tick-stats
        # state, the store recordings with the publication) is encoded once
        # per state. Fresh on every GET: the conversation-sync clock,
        # `writeIo`, `requestCpu`, and `memory` (its thread count and
        # allocation high-water mark are read now; its owners' counters,
        # `activity`, `tracing`, `projectWork` and `projectIdentity` are
        # observed now).
        fragments = dict(_debug_store_fragments(source_bundle))
        fragments["phases"] = _debug_fragment(
            "phases", (last,),
            lambda: encode_dashboard_json((last or {}).get("phases")))
        fragments["ingest_phases"] = _debug_fragment(
            "ingest_phases", (last_ingest,),
            lambda: encode_dashboard_json((last_ingest or {}).get("phases")))
        tick_state = _lib_tick_stats.snapshot()
        fragments["tick"] = _debug_tick_fragment(tick_state)
        fragments["conversation_sync_clock"] = encode_dashboard_json({
            "monotonic_ns": time.monotonic_ns(),
            "unix_ns": time.time_ns(),
        })
        requested, applied = perf.pending_state()
        memory = _debug_retained_memory(
            type(self).hub,
            main_frontier_stats=getattr(
                type(self), "ingest_frontier_stats", None),
        )
        ph = _debug_ring_placeholder
        body = {
            "schemaVersion": 1,
            "version": _debug_tool_version(),
            "generated_at": (last or {}).get("generated_at"),
            "dataset": ph("dataset"),
            "phases": ph("phases"),
            "ingest_phases": ph("ingest_phases"),
            "ingest_generated_at": (last_ingest or {}).get("generated_at"),
            # #583 S1 §3.1 asked for the stored tree's instant beside
            # `phases`, so a GET after `--trace off` cannot present an old tree
            # as current — disabling tracing does not clear the stored tree.
            # It was already there: the top-level `generated_at` above IS the
            # tree's instant, read from the same slot. A `phases_generated_at`
            # key was added and measured byte-identical to it on a live
            # endpoint, so it is not repeated here.
            "tick": ph("tick"),
            "tracing": {
                "requested": requested,
                "applied": applied,
                "applies_at": perf.applies_at(),
            },
            "cache_state": ph("cache_state"),
            "sources": ph("sources"),
            "memory": memory,
            "activity": self.snapshot_ref.activity(),
            # Additive, and named rather than folded into `cache_state`: a
            # stats fault is not cache state, and #496 S3 §8 exists because a
            # stats failure reported as a cache one sends the user to
            # `cctally cache-sync --rebuild`.
            "stats_faults": ph("stats_faults"),
            # #901 §5.5: kernel-accounted process writes, the trailing
            # five-minute statistic and its budget verdict. Additive camelCase.
            "writeIo": _debug_write_io(),
            # #1059 SD3: cumulative counts at the project work sites, so a
            # warm-tick measurement can prove no closed week was rebuilt.
            # Additive and opaque, like every field of this diagnostic.
            "projectWork": _debug_project_work(),
            # #1059: the identity registry and sweep diagnostics, reported
            # separately from the accelerator memory budget.
            "projectIdentity": _debug_project_identity(),
            # #862 T7: the serving read-model generation and applied sequence
            # per provider. Additive camelCase, opaque integers.
            "readModels": ph("readModels"),
            # #862 I8d: request-thread CPU per routed handler. Additive
            # camelCase; this request's own span is not yet in it.
            "requestCpu": _debug_request_cpu(),
            # #862 Task B: the owner threads' CPU pacer, including each
            # recent walk extension and where it ran out. Additive camelCase.
            "cpuPacer": _lib_cpu_pacer.PACER.stats(),
            "discovery": _debug_discovery(),
            "antigravity_ingest": _debug_antigravity_ingest(),
        }
        if (last or {}).get("phases") is None:
            body["note"] = "tracing_disabled"
        # Body order: each placeholder appears once; the clock sits inside
        # the tick fragment, so it is spliced after it.
        order = ("dataset", "phases", "ingest_phases", "tick",
                 "conversation_sync_clock", "cache_state", "sources",
                 "stats_faults", "readModels")
        self._respond_encoded_json(200, _encode_debug_body(
            body, {}, {name: fragments[name] for name in order}))

    def _handle_get_debug_backend_write_io(self) -> None:
        """GET ``/api/debug/backend/write-io`` — the ``writeIo`` object alone
        (#901 §5.6): what ``cctally doctor`` reads from a running dashboard
        inside its bounded timeout, without ``/api/debug/backend``'s
        on-demand cache-table counts. Same gates, same order: the bearer
        (``_require_api_auth``, before dispatch), then the loopback TCP peer
        and the IP-literal ``Host``. No bypass exists."""
        if not self._require_debug_backend_allowed():
            return
        self._respond_json(200, {"schemaVersion": 1,
                                 "writeIo": _debug_write_io()})

    def _handle_post_debug_backend_trace(self) -> None:
        """POST ``/api/debug/backend/trace`` — arm the deep phase trace (§3.2).

        Body ``{"enabled": true|false}``; any other shape is 400.

        Gated in three layers, in this order. ``_require_api_auth`` runs first,
        automatically for any ``/api/*`` path in ``do_POST``, and enforces the
        bearer whenever the dashboard minted a token. ``_require_debug_backend_
        allowed`` then applies the loopback TCP peer plus the IP-literal
        ``Host``. ``_check_origin_csrf`` applies Origin/Host parity last.

        Retaining the CSRF layer matters even though the peer is already known
        to be loopback: the loopback and anti-rebinding checks do not stop a
        malicious page aiming a simple form POST straight at
        ``http://127.0.0.1:8789``. It is also why a command-line client must
        send an ``Origin`` matching the ``Host`` it calls — `_check_origin_csrf`
        rejects a request with none. That is not a weakening, because a
        non-browser client can set arbitrary headers regardless; the check
        exists to stop a page making the BROWSER issue the request.

        The flip itself happens at the rebuild boundary in `_lib_perf.
        apply_pending`, not here, which is why the response reports `applied`
        as it is now and `applies_at` names when the request takes effect.
        """
        if not self._require_debug_backend_allowed():
            return
        if not self._check_origin_csrf():
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length <= 0 or length > 4096:
            self._respond_json(400, {"error": "body required (<=4 KB)"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._respond_json(400, {"error": "malformed JSON body"})
            return
        if (not isinstance(body, dict) or set(body) != {"enabled"}
                or not isinstance(body.get("enabled"), bool)):
            self._respond_json(
                400, {"error": 'body must be {"enabled": true|false}'})
            return
        perf = self._perf_gate()
        perf.request_enabled(body["enabled"])
        requested, applied = perf.pending_state()
        self._respond_json(200, {
            "requested": requested,
            "applied": applied,
            "applies_at": perf.applies_at(),
        })

    def _handle_post_settings(self) -> None:
        """Persist a settings update and trigger an immediate SSE broadcast.

        Body shape: ``{"display"?: {"tz": "..."}, "alerts"?: {...},
        "update"?: {"check"?: {"enabled"?: bool, "ttl_hours"?: int}},
        "cache_report"?: {"anomaly_threshold_pp"?: int},
        "budget"?: {"weekly_usd"?: number|null, "alerts_enabled"?: bool,
        "alert_thresholds"?: int[], "projected_enabled"?: bool,
        "codex"?: {"alerts_enabled"?: bool, "projected_enabled"?: bool}}}``
        — every top-level key is optional; any subset may be sent together
        (combined save). Unknown top-level keys are rejected with 400.

        One classification rule (#513 S1). Every submitted terminal path is
        looked up in ``SETTINGS_LEAF_DISPOSITIONS``
        (``bin/_lib_dashboard_settings_contract.py``). A writable leaf is
        validated and merged; a known-ignored leaf is accepted, not
        persisted, and disclosed on the echo via ``ignored_fields``; anything
        else is a 400 naming that dotted path in ``field``. Classification
        runs BEFORE the per-block validators and before the ``budget.codex``
        fail-closed guard, so an unknown leaf under ``budget.codex`` reports
        itself rather than the prerequisite.

        The emptiness rule operates on BLOCKS, not leaves: the body must name
        at least one known block, but a named block carrying no leaves is an
        ordinary partial-PUT no-op that still echoes its cooked block.
        ``{"cache_report": {}}`` depends on this — it is what a combined save
        sends when the user never opened that tab. ``display`` is the one
        block declaring a required leaf (``SETTINGS_REQUIRED_LEAVES``), so
        ``{"display": {}}`` stays a 400.

        Every 400 carries a ``field``. Whole-document failures (over-cap
        body, zero-length body, malformed JSON, non-object payload, no known
        block) use ``"$"``; everything else names a block or a dotted leaf.

        Per-block validation:
          * ``display.tz`` — "local", "utc", or a valid IANA zone (via
            ``normalize_display_tz_value``); 400 on invalid.
          * ``alerts`` — must be a dict; ``alerts.enabled`` and
            ``alerts.projected_enabled`` must each be a JSON boolean
            (string "yes"/"true" rejected, per spec). Merged block is
            validated via ``_get_alerts_config(merged)``;
            ``_AlertsConfigError`` → 400.
          * ``update.check.enabled`` — JSON bool; 400 on type mismatch.
          * ``update.check.ttl_hours`` — JSON int (NOT string), in
            ``[1, 720]``; 400 on out-of-range or non-int. Bool is rejected
            (Python ``True`` is an int subclass, so a permissive check
            would silently accept ``true`` for a numeric field).
          * ``cache_report.anomaly_threshold_pp`` — JSON int (NOT bool /
            float / string), in ``[1, 100]``; 400 with
            ``{error, field: "cache_report.anomaly_threshold_pp"}`` on
            out-of-range or non-int. The validator raises the bare leaf
            name and this handler qualifies it, so the response carries
            the same dotted form every other rejection uses. Spec §6.1
            hardcodes ``anomaly_window_days``; F10 tracks lifting that.
          * ``budget`` — must be a dict; the inbound leaves
            (``weekly_usd`` / ``alerts_enabled`` / ``alert_thresholds`` /
            ``projected_enabled``) are merged onto the persisted ``budget``
            block and validated via ``_get_budget_config(merged)`` (issue
            #19, projected toggle #121); ``_BudgetConfigError`` → 400.
            Budget is its OWN config block, distinct from ``alerts``.
            ``budget.codex`` (#134) is a nested partial-merge: only the two
            toggles (``alerts_enabled`` / ``projected_enabled``) are
            dashboard-writable — ``amount_usd`` / ``period`` /
            ``alert_thresholds`` stay CLI-only and are preserved from the
            persisted block. A non-dict ``budget.codex`` → 400; toggling
            ``budget.codex.*`` when no Codex budget is configured → 400
            (fail-closed; amounts are never invented from the dashboard).

        Atomic merged write: if all touched blocks validate, the merged
        config is persisted in a single ``save_config`` call inside the
        ``config_writer_lock``. If any block fails validation, nothing
        is persisted — no partial commits.

        Security: Origin must match the request's Host header (Host-header
        parity; see ``_check_origin_csrf``). Missing Origin → 403.

        F3 ``--tz`` pin: when the operator launched the dashboard with
        ``--tz``, attempts to change ``display.tz`` are refused with 409.
        The pin protection scopes to the display block only — alerts
        writes proceed normally even under ``--tz``.

        F2 fix per spec: after `save_config` succeeds, call
        ``run_sync_now()`` synchronously so a fresh DataSnapshot lands on
        the SSE hub before this response returns. Each subscribed client's
        next read rebuilds the envelope through `snapshot_to_envelope`,
        which re-reads `load_config()` and therefore picks up the new
        config values. Critical under ``--no-sync`` where no periodic
        tick would deliver the new envelope on its own. Broadcast
        failures are logged and swallowed so the user-visible 200 still
        reflects the persisted config.

        Response 200 body: subset of touched blocks. ``display`` (when
        sent) is the full computed block from ``_compute_display_block``
        (preserves ``tz`` / ``resolved_tz`` / ``offset_label`` /
        ``offset_seconds`` shape consumers rely on). ``alerts`` (when
        sent) is the full validated block from ``_get_alerts_config``,
        except the raw ``command_template`` is redacted to the boolean
        ``command_configured`` (it routinely holds secrets — webhook URLs
        / bearer tokens — and the echo is returned to the client; the
        SSE ``alerts_settings`` mirror redacts identically). Do NOT
        re-add the raw template to the echo.
        ``ignored_fields`` — a sorted array of the known-ignored dotted
        paths this request carried — is present only when that set is
        non-empty, which is what keeps the field additive for clients
        written before it existed.
        ``saved_at`` is included for backward compat.
        """
        if not self._check_origin_csrf():
            return

        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        # Whole-document failures name "$" as their field: there is no leaf
        # to point at when the body itself is the problem.
        if length <= 0 or length > 4096:
            self._respond_json(
                400, {"error": "body required (<=4 KB)", "field": "$"}
            )
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._respond_json(400, {"error": "malformed json", "field": "$"})
            return
        if not isinstance(payload, dict):
            self._respond_json(
                400, {"error": "expected JSON object", "field": "$"}
            )
            return

        # Reject unknown top-level keys (forward-compat hygiene).
        for k in payload.keys():
            if k not in SETTINGS_TOP_LEVEL_BLOCKS:
                self._respond_json(
                    400, {"error": f"unknown settings key: {k}", "field": k}
                )
                return

        # Body must name at least one known block.
        if not (set(payload) & SETTINGS_TOP_LEVEL_BLOCKS):
            self._respond_json(
                400,
                {"error": (
                    "body must contain at least one of: "
                    + ", ".join(_SETTINGS_BLOCK_ORDER)
                ), "field": "$"},
            )
            return

        # Classify every submitted path against the one contract. This runs
        # BEFORE the per-block validators and before the budget.codex
        # fail-closed guard, so {"budget":{"codex":{"bogus":1}}} reports the
        # unknown leaf rather than the prerequisite.
        settings_rejection, ignored_fields = _classify_settings_payload(payload)
        if settings_rejection is not None:
            message, field_path = settings_rejection
            self._respond_json(400, {"error": message, "field": field_path})
            return

        # A named block with no leaves is a no-op; `display` is the one block
        # that declares a required leaf.
        missing_leaf = _settings_missing_required_leaf(payload)
        if missing_leaf is not None:
            self._respond_json(
                400, {"error": f"missing {missing_leaf}", "field": missing_leaf}
            )
            return

        # Pre-validate cache_report block (spec 2026-05-21 §6.2). Outside
        # the config_writer_lock so a 400 short-circuit doesn't take the
        # lock unnecessarily. Returns HTTP 400 (NOT 422) on validation
        # error — matches the convention every other block here uses.
        #
        # Validator returns a dict of ONLY the keys present in the input
        # (partial-PUT semantics, mirroring the ``update.check`` block
        # at ~line 5277). The handler below merges this into the
        # existing persisted ``cache_report`` block so a combined save
        # that omits ``anomaly_threshold_pp`` does not clobber the
        # user's persisted threshold with the default.
        cache_report_validated: "dict | None" = None
        if "cache_report" in payload:
            cache_report_block = payload["cache_report"]
            if not isinstance(cache_report_block, dict):
                self._respond_json(
                    400,
                    {"error": "cache_report must be an object",
                     "field": "cache_report"},
                )
                return
            try:
                cache_report_validated = _validate_cache_report_settings(
                    cache_report_block
                )
            except _CacheReportConfigError as exc:
                # The validator names the bare leaf (its pure-function tests
                # pin that); the HTTP contract is dotted end to end, so
                # qualify it here rather than changing the kernel.
                field_path = exc.field or "cache_report"
                if field_path != "cache_report":
                    field_path = f"cache_report.{field_path}"
                self._respond_json(
                    400, {"error": str(exc), "field": field_path},
                )
                return

        # Pre-validate display block (outside the config_writer_lock so a
        # 400 short-circuit doesn't take the lock unnecessarily).
        display_canonical: "str | None" = None
        if "display" in payload:
            display_block = payload["display"]
            try:
                display_canonical = normalize_display_tz_value(display_block["tz"])
            except ValueError:
                self._respond_json(
                    400,
                    {"error": f"invalid IANA zone: {display_block['tz']!r}",
                     "field": "display.tz"},
                )
                return
            # F3: refuse to overwrite the persisted preference while
            # `--tz` pins the runtime tz. Pin scope: display only —
            # alerts writes proceed even under --tz pin.
            if type(self).display_tz_pref_override is not None:
                self._respond_json(
                    409,
                    {"error": ("display.tz is pinned by --tz; restart "
                               "without --tz to change persisted preference"),
                     "field": "display.tz"},
                )
                return

        # Pre-validate alerts shape (the structural type checks; the full
        # cross-key validation runs inside the lock against the merged
        # config so future cross-field rules see the actually-persisted
        # state).
        if "alerts" in payload:
            alerts_block = payload["alerts"]
            if not isinstance(alerts_block, dict):
                self._respond_json(
                    400, {"error": "alerts must be an object", "field": "alerts"}
                )
                return
            if "enabled" in alerts_block and not isinstance(
                alerts_block["enabled"], bool
            ):
                self._respond_json(
                    400,
                    {"error": "alerts.enabled must be a JSON boolean",
                     "field": "alerts.enabled"},
                )
                return
            if "projected_enabled" in alerts_block and not isinstance(
                alerts_block["projected_enabled"], bool
            ):
                self._respond_json(
                    400,
                    {"error": "alerts.projected_enabled must be a JSON boolean",
                     "field": "alerts.projected_enabled"},
                )
                return
            # `alerts.command_template` is refused by the classification pass
            # above (it routinely holds secrets and the dashboard echoes
            # settings back to the client); its purpose-written message lives
            # in _SETTINGS_PURPOSE_WRITTEN_REJECTIONS.
            #
            # `notifier` is settable (the backend selector). Structural type
            # check only; the enum + cross-field rule (command needs a stored
            # template) is enforced free by `_get_alerts_config(merged)` below.
            if "notifier" in alerts_block and not isinstance(
                alerts_block["notifier"], str
            ):
                self._respond_json(
                    400, {"error": "alerts.notifier must be a string",
                          "field": "alerts.notifier"}
                )
                return

        # Pre-validate budget shape (the structural type check; full
        # cross-key validation runs inside the lock via
        # ``_get_budget_config(merged)``). Budget is its OWN config block
        # (issue #19), not part of ``alerts``.
        if "budget" in payload:
            budget_block = payload["budget"]
            if not isinstance(budget_block, dict):
                self._respond_json(
                    400, {"error": "budget must be an object", "field": "budget"}
                )
                return

        # Pre-validate the dashboard block (spec §5). The writable leaves are
        # JSON booleans (string/int rejected, mirroring the strict bool check
        # for ``alerts.enabled``). ``dashboard.bind`` /
        # ``dashboard.expose_transcripts`` are bind-time / privacy-gate
        # settings, NOT live-mutable; the classification pass above refuses
        # them by name with their purpose-written message, and refuses every
        # other unknown leaf under this block. Outside the config_writer_lock
        # so a 400 short-circuit doesn't take the lock.
        dashboard_validated: "dict | None" = None
        if "dashboard" in payload:
            dashboard_block = payload["dashboard"]
            if not isinstance(dashboard_block, dict):
                self._respond_json(
                    400,
                    {"error": "dashboard must be an object", "field": "dashboard"},
                )
                return
            dashboard_validated = {}
            for _leaf in ("cache_failure_markers", "live_tail", "lan_auth"):
                if _leaf in dashboard_block:
                    if not isinstance(dashboard_block[_leaf], bool):
                        self._respond_json(
                            400,
                            {"error": f"dashboard.{_leaf} must be a JSON boolean",
                             "field": f"dashboard.{_leaf}"},
                        )
                        return
                    dashboard_validated[_leaf] = dashboard_block[_leaf]

        # Pre-validate update shape. Only `update.check.{enabled,ttl_hours}`
        # and `update.channel` are settable today; the classification pass
        # above refuses any other key under `update` or `update.check`, so
        # adding e.g. `update.banner.*` later is forward compatible.
        # `enabled` must be a JSON bool; `ttl_hours` an int (bools rejected —
        # see _validate_update_check_ttl_hours_value).
        update_check_validated: "dict | None" = None
        update_channel_validated: "str | None" = None
        if "update" in payload:
            update_in = payload["update"]
            if not isinstance(update_in, dict):
                self._respond_json(
                    400, {"error": "update must be an object", "field": "update"}
                )
                return
            # Release channel opt-in (beta-channel, spec 2026-07-21 §3). Enum
            # {stable,beta}; 400 on invalid. Mirrors the config-key validator.
            if "channel" in update_in:
                try:
                    update_channel_validated = (
                        _cctally()._validate_update_channel_value(
                            update_in["channel"]
                        )
                    )
                except ValueError as exc:
                    self._respond_json(
                        400,
                        {"error": str(exc), "field": "update.channel"},
                    )
                    return
            check_in = update_in.get("check", {})
            if not isinstance(check_in, dict):
                self._respond_json(
                    400,
                    {"error": "update.check must be an object",
                     "field": "update.check"},
                )
                return
            update_check_validated = {}
            if "enabled" in check_in:
                if not isinstance(check_in["enabled"], bool):
                    self._respond_json(
                        400,
                        {"error": "update.check.enabled must be a JSON boolean",
                         "field": "update.check.enabled"},
                    )
                    return
                update_check_validated["enabled"] = check_in["enabled"]
            if "ttl_hours" in check_in:
                try:
                    update_check_validated["ttl_hours"] = (
                        _validate_update_check_ttl_hours_value(check_in["ttl_hours"])
                    )
                except ValueError as exc:
                    self._respond_json(
                        400,
                        {"error": str(exc),
                         "field": "update.check.ttl_hours"},
                    )
                    return

        # Acquire config_writer_lock so a concurrent `cctally config set`
        # in another shell can't interleave its write between our load
        # and save (issue #17). Lock is process-cross via fcntl.flock,
        # complementing the in-process serialization done by the
        # dashboard's single-threaded settings handler.
        #
        # MUST use _load_config_unlocked() inside the lock — fcntl.flock
        # is per-fd not per-process, so calling load_config() (which
        # acquires the lock) would self-deadlock.
        with config_writer_lock():
            config = _load_config_unlocked()
            merged = dict(config)
            arm_antigravity = False

            if display_canonical is not None:
                merged_display = dict(merged.get("display") or {})
                merged_display["tz"] = display_canonical
                merged["display"] = merged_display

            if "alerts" in payload:
                # Pre-merge type guard: a hand-edited config with a
                # non-dict stored alerts block (e.g. ``"alerts": "bad"``)
                # would make the dict() copy below raise inside the
                # request handler, bypassing the _AlertsConfigError → 400
                # mapping and surfacing as a 500 to the Settings UI.
                # Return the documented 400 + actionable message so the
                # user can recover (e.g. by hand-editing config.json).
                existing_alerts = merged.get("alerts")
                if existing_alerts is not None and not isinstance(
                    existing_alerts, dict
                ):
                    self._respond_json(
                        400, {"error": "alerts must be an object",
                              "field": "alerts"}
                    )
                    return
                merged_alerts = dict(existing_alerts or {})
                alerts_in = payload["alerts"]
                if "enabled" in alerts_in:
                    merged_alerts["enabled"] = alerts_in["enabled"]
                if "projected_enabled" in alerts_in:
                    merged_alerts["projected_enabled"] = (
                        alerts_in["projected_enabled"]
                    )
                # #661 S2 section 6.2's PUSH gate. Assigned VERBATIM, like
                # every sibling here: the boolean rule lives in
                # `_get_alerts_config`, which runs against the merged block
                # below, so a `bool()` here would coerce "yes" to True and
                # destroy the evidence before the canonical validator could
                # refuse it.
                if "rate_change_enabled" in alerts_in:
                    merged_alerts["rate_change_enabled"] = (
                        alerts_in["rate_change_enabled"]
                    )
                if "notifier" in alerts_in:
                    merged_alerts["notifier"] = alerts_in["notifier"]
                merged["alerts"] = merged_alerts
                # Final cross-field validation against the merged block.
                # _AlertsConfigError → 400 (no partial write since
                # save_config has not yet been called).
                try:
                    _get_alerts_config(merged)
                except _AlertsConfigError as exc:
                    self._respond_json(
                        400,
                        {"error": str(exc), "field": exc.field or "alerts"},
                    )
                    return

            if "budget" in payload:
                # Same hand-edited-junk guard as alerts: a non-dict stored
                # ``budget`` block in config.json should surface as a
                # recoverable 400, not a 500. Budget is its OWN config
                # block (issue #19); the inbound keys are
                # ``weekly_usd`` / ``alerts_enabled`` / ``alert_thresholds``.
                existing_budget = merged.get("budget")
                if existing_budget is not None and not isinstance(
                    existing_budget, dict
                ):
                    self._respond_json(
                        400, {"error": "budget must be an object",
                              "field": "budget"}
                    )
                    return
                merged_budget = dict(existing_budget or {})
                budget_in = payload["budget"]
                for leaf in (
                    "weekly_usd", "alerts_enabled", "alert_thresholds",
                    "projected_enabled", "project_alerts_enabled",
                ):
                    if leaf in budget_in:
                        merged_budget[leaf] = budget_in[leaf]
                # Nested partial-merge for the Codex sub-block (#134). Mirrors
                # the ``update.check`` nested-dict merge below: only the two
                # alert toggles (``alerts_enabled`` / ``projected_enabled``) are
                # dashboard-writable — ``amount_usd`` / ``period`` /
                # ``alert_thresholds`` stay CLI-only (ignored if sent), and the
                # merge preserves them from the persisted block rather than
                # replacing the whole ``codex`` dict (the clobber regression).
                if "codex" in budget_in:
                    incoming_codex = budget_in["codex"]
                    if not isinstance(incoming_codex, dict):
                        self._respond_json(
                            400, {"error": "budget.codex must be an object",
                                  "field": "budget.codex"}
                        )
                        return
                    existing_codex = merged_budget.get("codex")
                    if existing_codex is None:
                        # Fail closed: the dashboard only TOGGLES an existing
                        # Codex budget — amounts are CLI-only — so it must never
                        # invent one. The frontend disables the toggle, this
                        # backstops a direct POST. Reached only when every
                        # submitted leaf is known: classification runs first.
                        self._respond_json(400, {"error": (
                            "no Codex budget configured — set one via the CLI "
                            "first (cctally budget set <amount> --vendor codex)"
                        ), "field": "budget.codex"})
                        return
                    merged_codex = dict(existing_codex)
                    for sub in ("alerts_enabled", "projected_enabled"):
                        if sub in incoming_codex:
                            # Assigned verbatim. A bool() here would coerce
                            # "yes" to True and destroy the evidence before
                            # _get_budget_config could reject it, which is
                            # exactly how this leaf came to disagree with its
                            # Claude sibling (#513 F5). One boolean rule, and
                            # it lives in the canonical validator.
                            merged_codex[sub] = incoming_codex[sub]
                    merged_budget["codex"] = merged_codex
                merged["budget"] = merged_budget
                if "antigravity" in budget_in:
                    # #1146 §6.10: one toggle, over the config writer's own
                    # validation. It re-reads nothing and takes no lock, so
                    # it can run in this hold.
                    refusal, arm_antigravity = _merge_antigravity_alerts(
                        merged, budget_in["antigravity"])
                    if refusal is not None:
                        self._respond_json(400, refusal)
                        return
                # Final validation against the merged block.
                # _BudgetConfigError → 400 (no partial write — save_config
                # has not yet been called).
                try:
                    _get_budget_config(merged)
                except _BudgetConfigError as exc:
                    self._respond_json(
                        400,
                        {"error": str(exc), "field": exc.field or "budget"},
                    )
                    return

            if (
                update_check_validated is not None
                or update_channel_validated is not None
            ):
                # Same hand-edited-junk guard as alerts: a non-dict
                # `update` or `update.check` block in config.json should
                # surface as a recoverable 400, not a 500.
                existing_update = merged.get("update")
                if existing_update is not None and not isinstance(
                    existing_update, dict
                ):
                    self._respond_json(
                        400, {"error": "update must be an object",
                              "field": "update"}
                    )
                    return
                merged_update = dict(existing_update or {})
                if update_check_validated is not None:
                    existing_check = merged_update.get("check")
                    if existing_check is not None and not isinstance(
                        existing_check, dict
                    ):
                        self._respond_json(
                            400, {"error": "update.check must be an object",
                                  "field": "update.check"}
                        )
                        return
                    merged_check = dict(existing_check or {})
                    merged_check.update(update_check_validated)
                    merged_update["check"] = merged_check
                if update_channel_validated is not None:
                    # Partial-PUT: preserve the sibling `update.check` block.
                    merged_update["channel"] = update_channel_validated
                merged["update"] = merged_update

            if cache_report_validated is not None:
                # Same hand-edited-junk guard as alerts / update: a non
                # -dict ``cache_report`` block in config.json should
                # surface as a recoverable 400, not a 500.
                existing_cr = merged.get("cache_report")
                if existing_cr is not None and not isinstance(existing_cr, dict):
                    self._respond_json(
                        400, {"error": "cache_report must be an object",
                              "field": "cache_report"}
                    )
                    return
                # Partial-PUT merge: preserve keys the request didn't
                # touch (mirrors the update.check block at ~line 5371).
                # Becomes load-bearing once F10 lifts
                # ``anomaly_window_days`` to config — until then it
                # still defends a combined save (e.g. display + empty
                # cache_report) from clobbering ``anomaly_threshold_pp``
                # with the default.
                merged_cr = dict(existing_cr or {})
                merged_cr.update(cache_report_validated)
                merged["cache_report"] = merged_cr

            if dashboard_validated is not None:
                # Same hand-edited-junk guard as the other blocks: a non-dict
                # stored ``dashboard`` block should surface as a recoverable
                # 400, not a 500. Partial-merge so the (bind-time, CLI-only)
                # ``bind`` / ``expose_transcripts`` siblings are PRESERVED —
                # cache_failure_markers writes must never clobber them.
                existing_dash = merged.get("dashboard")
                if existing_dash is not None and not isinstance(existing_dash, dict):
                    self._respond_json(
                        400, {"error": "dashboard must be an object",
                              "field": "dashboard"}
                    )
                    return
                merged_dash = dict(existing_dash or {})
                merged_dash.update(dashboard_validated)
                merged["dashboard"] = merged_dash

            # Nothing after this can refuse the save. The thresholds already
            # crossed are recorded BEFORE the switch is on, in the hold that
            # turns it on, so no reader of the config can announce them.
            if arm_antigravity and not _antigravity_dashboard().latch_before_arming(
                    merged, now_utc=_command_as_of()):
                self._respond_json(409, {
                    "error": (
                        "What Antigravity already spent this period is not "
                        "known yet, so its alerts were not turned on. Try "
                        "again in a moment, or run `cctally cache-sync "
                        "--source antigravity`."),
                    "code": "antigravity_not_read",
                    "field": "budget.antigravity.alerts_enabled",
                })
                return
            save_config(merged)

        # Build the response: subset of touched blocks.
        out: dict = {}
        if display_canonical is not None:
            out["display"] = _compute_display_block(
                merged, dt.datetime.now(dt.timezone.utc)
            )
        if "alerts" in payload:
            # Echo the full validated alerts block (defaults filled) so the
            # SettingsOverlay can repaint without a follow-up GET — but
            # redact the raw `command_template` (secrets) the same way the
            # SSE snapshot mirror does: replace it with a boolean
            # `command_configured`.
            _a = dict(_get_alerts_config(merged))
            _a["command_configured"] = _a.pop("command_template", None) is not None
            out["alerts"] = _a
        if "budget" in payload:
            # Echo the full validated budget block (defaults filled) so the
            # SettingsOverlay can repaint without a follow-up GET.
            validated_budget = _get_budget_config(merged)
            out["budget"] = validated_budget
            if "antigravity" in payload["budget"]:
                out["budget"] = {
                    **validated_budget,
                    "antigravity": _cctally_core._get_antigravity_budget_config(merged)}
            # Forward-only reconcile (mirrors `budget set` / `config set
            # budget.*`): enabling/raising a budget while already past a
            # threshold records the crossed thresholds as already-alerted so
            # the next record-usage tick does NOT dispatch retroactive alerts.
            # Runs AFTER save_config (config persisted first); best-effort —
            # never breaks the 200 response. Config write already left the
            # config_writer_lock, so the helper's open_db never nests.
            #
            # Gate each axis on the touched leaves (parity with `config set`):
            # running on an unrelated leaf would latch a currently-over-but-
            # not-yet-dispatched threshold, permanently suppressing the next
            # tick's dispatch. The dashboard accepts no `projects` leaf (the
            # map is CLI-only), so the per-project axis keys on
            # project_alerts_enabled/alert_thresholds.
            budget_in = payload["budget"]
            touched = (
                set(budget_in.keys()) if isinstance(budget_in, dict) else set()
            )
            # ``period`` included (#143 §5.4 fold-in): switching budget.period
            # via the dashboard while already over a threshold must reconcile
            # forward-only, exactly like the CLI `config set budget.period` path
            # (`_cctally_config.py`) — else the next record-usage tick would
            # instant-popup retroactive alerts under the new period window.
            # 6f writer reroute: the DYNAMIC per-leaf axis union is UNCHANGED,
            # but the reconciles now run THROUGH the ingest cycle (opportunistic
            # + exception-wrapped) so their latched crossings are journaled and
            # rebuild-replayable — the last budget-config write site off the
            # bespoke-stats.db-connection path. `touched_projects=None` (the
            # dashboard write is wholesale, never project-scoped).
            _reconcile_axes: set = set()
            if touched & {"weekly_usd", "alerts_enabled", "alert_thresholds", "period"}:
                _reconcile_axes.add("budget")
            if touched & {"project_alerts_enabled", "alert_thresholds"}:
                _reconcile_axes.add("project_budget")
            # Codex actual-spend reconcile (#134). Key it on the ``alerts_enabled``
            # SUB-leaf specifically — NOT ``"codex" in touched``. The helper
            # (`_reconcile_codex_budget_on_config_write`) is itself gated on
            # alerts_enabled && amount && thresholds, so a coarse "codex touched"
            # check would run it whenever alerts is already True — meaning a
            # ``projected_enabled``-only toggle would latch (silently suppress) a
            # still-unfired actual-spend crossing. Keying on the sub-leaf means
            # flipping alerts ON latches already-crossed thresholds (intended),
            # while toggling projected reconciles nothing (projected stays
            # live-pace, Q4).
            codex_in = budget_in.get("codex")
            if isinstance(codex_in, dict) and "alerts_enabled" in codex_in:
                _reconcile_axes.add("codex_budget")
            if _reconcile_axes:
                import _cctally_journal as _jr
                _jr.reconcile_budget_config(validated_budget, axes=_reconcile_axes)
        if (
            update_check_validated is not None
            or update_channel_validated is not None
        ):
            # Echo the touched update leaves (cooked defaults included) so the
            # SettingsOverlay can repaint without a follow-up GET. The channel
            # echo uses the read-surface name `configured_channel` (spec §3
            # naming), mirrored from the merged config via the single resolver.
            out_update: dict = {}
            if update_check_validated is not None:
                out_update["check"] = {
                    "enabled": _config_known_value(
                        merged, "update.check.enabled"
                    ),
                    "ttl_hours": _config_known_value(
                        merged, "update.check.ttl_hours"
                    ),
                }
            if update_channel_validated is not None:
                out_update["configured_channel"] = (
                    _cctally().resolve_update_channel(merged)
                )
            out["update"] = out_update
        if cache_report_validated is not None:
            # Echo the full cooked block (resolved defaults included) so
            # the dashboard composer can repaint without a follow-up GET
            # — mirrors the update.check echo at ~line 5402. Read from
            # the merged cache_report we just wrote; fall back to the
            # documented default when neither the request nor the
            # persisted config carries an explicit value.
            persisted_cr = merged.get("cache_report") or {}
            # #443 S3 F17: the echo is a fifth reader of this setting. It used
            # to carry its own hard-coded 15, so a hand-edited non-integer in
            # config.json would be echoed verbatim to the settings composer
            # while both read paths classified at the default.
            stored_threshold = _cache_report_load_kernel().resolve_cache_report_threshold(
                persisted_cr.get("anomaly_threshold_pp")
            )
            out["cache_report"] = {
                "anomaly_threshold_pp": stored_threshold,
            }
        if dashboard_validated is not None:
            # Echo the persisted dashboard-writable leaves (cache_failure_markers
            # + live_tail) so the SettingsOverlay can repaint without a
            # follow-up GET. Default true (opt-out) when nothing is persisted.
            persisted_dash = merged.get("dashboard") or {}
            persisted_lan_auth = persisted_dash.get("lan_auth", True)
            out["dashboard"] = {
                "cache_failure_markers": bool(
                    persisted_dash.get("cache_failure_markers", True)
                ),
                "live_tail": bool(persisted_dash.get("live_tail", True)),
                "lan_auth": (
                    persisted_lan_auth
                    if isinstance(persisted_lan_auth, bool)
                    else True
                ),
            }
            if "lan_auth" in dashboard_validated:
                out["restart_required"] = ["dashboard.lan_auth"]
        if ignored_fields:
            # Disclosure, not a new capability: these leaves were always
            # accepted-and-not-persisted, and a client had no way to tell
            # that from a plain 200. Additive and emitted only when
            # non-empty, so an ordinary write keeps its exact current shape.
            # snake_case matches the surrounding legacy echo
            # (`command_configured`, `saved_at`); CRUD echoes carry no
            # schemaVersion (docs/cli-contract.md).
            out["ignored_fields"] = ignored_fields
        out["saved_at"] = (
            dt.datetime.now(dt.timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        )

        # F2: synchronous SSE broadcast so --no-sync mode propagates the
        # new config before the next periodic tick (which never fires
        # under --no-sync). run_sync_now is the same path POST /api/sync
        # uses; under skip_sync=True it still rebuilds + publishes via
        # hub.publish, which is what each SSE listener pulls.
        #
        # #583 S2 §6.3: this rebuild is the same multi-second locked rebuild
        # POST /api/sync runs, so it reports itself the same way. The mark is
        # outside the acquire because `run_sync_now` takes `sync_lock` itself;
        # a wait for a rebuild already in flight is honestly in-flight too.
        try:
            with _rebuilding_claim(type(self).mark_rebuilding), \
                    _http_refresh_scope(type(self)):
                type(self).run_sync_now()
        except Exception as exc:
            eprint(f"warning: settings broadcast failed: {exc!r}")

        self._respond_json(200, out)

    def _handle_post_alerts_test(self) -> None:
        """Send a synthetic alert through the dispatch pipeline (T7).

        Mirrors the CLI ``cctally alerts test`` path: builds a synthetic
        payload via the same ``_build_alert_payload_*`` helpers, calls
        ``_dispatch_alert_notification(..., mode="test")``, returns the
        dispatch status string in the JSON response.

        Body (all fields optional): ``{"axis":
        "weekly"|"five_hour"|"budget"|"projected"|"project_budget"|
        "codex_budget"|"antigravity_budget",
        "threshold": 1..100, "metric": "weekly_pct"|"budget_usd"}``. Defaults:
        axis="weekly", threshold=90, metric="weekly_pct". ``metric`` is only
        consulted for the ``projected`` axis (mirrors the CLI ``alerts test
        --axis projected --metric`` surface); it is ignored for the other
        axes. The ``project_budget`` axis dispatches a synthetic example
        project ($26 of $25) — no real ``budget.projects`` entry required.

        IMPORTANT: ``axis`` uses the underscore form (``"five_hour"``)
        in the JSON API to match the dispatch payload's internal axis
        discriminator. The CLI uses ``five-hour`` for argparse — that's
        a CLI-only convention.

        Always returns 200 when the request is well-formed (the dispatch
        helper is the source of "did it work"; the HTTP layer is just a
        transport). Body: ``{"alert": <payload>, "dispatch":
        "queued"|"spawn_error: ..."}``.

        Test alerts intentionally bypass ``alerts.enabled`` and the full
        config validation — users can verify the dispatch pipeline
        BEFORE turning on alerts (spec §5.3 Q&A).
        """
        if not self._check_origin_csrf():
            return

        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 4096:
            self._respond_json(400, {"error": "body too large (<=4 KB)"})
            return
        if length == 0:
            body: dict = {}
        else:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._respond_json(400, {"error": "malformed json"})
                return
            if not isinstance(body, dict):
                self._respond_json(400, {"error": "expected JSON object"})
                return

        axis = body.get("axis", "weekly")
        if axis not in (
            "weekly", "five_hour", "budget", "projected", "project_budget",
            "codex_budget", "antigravity_budget",
        ):
            self._respond_json(
                400,
                {"error": (
                    "axis must be 'weekly', 'five_hour', 'budget', "
                    "'projected', 'project_budget', 'codex_budget' or "
                    "'antigravity_budget', "
                    f"got {axis!r}"
                )},
            )
            return
        # ``metric`` discriminates the projected axis (weekly_pct vs
        # budget_usd vs codex_budget_usd); the other axes ignore it. Validate
        # only when it matters so a stray metric on a weekly/budget test isn't
        # a 400.
        metric = body.get("metric", "weekly_pct")
        if axis == "projected" and metric not in (
            "weekly_pct", "budget_usd", "codex_budget_usd",
        ):
            self._respond_json(
                400,
                {"error": (
                    "metric must be 'weekly_pct', 'budget_usd' or "
                    f"'codex_budget_usd', got {metric!r}"
                )},
            )
            return
        try:
            threshold = int(body.get("threshold", 90))
        except (TypeError, ValueError):
            self._respond_json(
                400, {"error": "threshold must be an integer in [1, 100]"}
            )
            return
        if not (1 <= threshold <= 100):
            self._respond_json(
                400, {"error": "threshold must be in [1, 100]"}
            )
            return

        if axis == "weekly":
            # Mirrors the CLI `alerts test --axis weekly` branch: the preview
            # carries the reset INSTANT a real crossing carries, so it renders
            # the instant form rather than the day-granularity fallback.
            preview_week_start = synthetic_preview_week_start()
            payload = _build_alert_payload_weekly(
                threshold=threshold,
                crossed_at_utc=now_utc_iso(),
                week_start_date=preview_week_start.date().isoformat(),
                week_start_at=preview_week_start.isoformat().replace(
                    "+00:00", "Z"
                ),
                cumulative_cost_usd=1.23,
                dollars_per_percent=0.01,
            )
        elif axis == "budget":
            # Synthetic budget payload — mirrors the CLI cmd_alerts_test
            # budget branch (NO DB writes, test/real divergence contract).
            # spent scaled to the threshold so the body reads plausibly
            # (e.g. 100% → $300 of $300).
            payload = _build_alert_payload_budget(
                threshold=threshold,
                crossed_at_utc=now_utc_iso(),
                week_start_at=dt.date.today().isoformat(),
                budget_usd=300.0,
                spent_usd=300.0 * threshold / 100.0,
                consumption_pct=float(threshold),
            )
        elif axis == "project_budget":
            # Synthetic per-project budget payload — mirrors the CLI
            # ``alerts test --axis project_budget`` branch (NO DB writes,
            # test/real divergence contract). Uses a fixed example project
            # ($26 of $25 = 104%) so no real ``budget.projects`` entry is
            # required; ``project_key`` is a placeholder canonical path.
            payload = _build_alert_payload_project_budget(
                threshold=threshold,
                crossed_at_utc=now_utc_iso(),
                week_start_at=dt.date.today().isoformat(),
                project="example-project",
                project_key="/example/repos/example-project",
                budget_usd=25.0,
                spent_usd=26.0,
                consumption_pct=104.0,
            )
        elif axis == "codex_budget":
            # Synthetic Codex budget payload — mirrors the CLI
            # ``alerts test --axis codex-budget`` branch (NO DB writes,
            # test/real divergence contract, NO real budget.codex entry
            # required). A $200 calendar-month budget reads plausibly; spent
            # scaled to the threshold so the body line reads as the
            # at-crossing snapshot the dashboard would render (R4).
            payload = _build_alert_payload_codex_budget(
                threshold=threshold,
                crossed_at_utc=now_utc_iso(),
                period_start_at=dt.date.today().replace(day=1).isoformat(),
                period="calendar-month",
                budget_usd=200.0,
                spent_usd=200.0 * threshold / 100.0,
                consumption_pct=float(threshold),
            )
        elif axis == "antigravity_budget":
            # Mirrors the CLI ``alerts test --axis antigravity-budget``
            # branch: a $50 calendar month, no DB write, no real budget.
            today = dt.datetime.now(dt.timezone.utc)
            payload = _build_alert_payload_antigravity_budget(
                threshold=threshold,
                crossed_at_utc=now_utc_iso(),
                period_start_at=today.replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0,
                ).isoformat(timespec="seconds"),
                period="calendar-month",
                budget_usd=50.0,
                spent_usd=50.0 * threshold / 100.0,
                consumption_pct=float(threshold),
                coverage="complete",
            )
        elif axis == "projected":
            # Synthetic projected-pace payload — mirrors the CLI
            # cmd_alerts_test projected branch (NO DB writes, test/real
            # divergence contract). The metric discriminator picks the
            # wiring; projected_value is the threshold's denominator-relative
            # value (so the body reads plausibly, e.g. weekly 100% → "~100% of
            # cap", budget 100% → "$300 of $300"). denominator is the
            # at-crossing target the row would carry (Codex P0-4): 100.0 for
            # weekly_pct, $300 for budget_usd, $200 for codex_budget_usd
            # (matching the codex_budget axis test-alert budget).
            if metric == "budget_usd":
                denominator = 300.0
                projected_value = 300.0 * threshold / 100.0
            elif metric == "codex_budget_usd":
                denominator = 200.0
                projected_value = 200.0 * threshold / 100.0
            else:  # weekly_pct
                denominator = 100.0
                projected_value = float(threshold)
            payload = _build_alert_payload_projected(
                metric=metric,
                threshold=threshold,
                projected_value=projected_value,
                denominator=denominator,
                week_start_at=dt.date.today().isoformat(),
            )
        else:
            payload = _build_alert_payload_five_hour(
                threshold=threshold,
                crossed_at_utc=now_utc_iso(),
                five_hour_window_key=int(
                    dt.datetime.now(dt.timezone.utc).timestamp()
                ),
                block_start_at=now_utc_iso(),
                block_cost_usd=1.23,
                primary_model="claude-sonnet-4-6",
            )
        status = _dispatch_alert_notification(payload, mode="test")
        # Dispatch and alerts.log keep the builder's internal snake_case key.
        # The response is an AlertEntry-shaped toast preview, so its public
        # account fields must follow the same R8 gate as real envelope rows.
        # Work on a copy: removing the key from `payload` would also change
        # what the native notifier and test log receive.
        response_alert = {k: v for k, v in payload.items() if k != "account_key"}
        provider = (
            "codex" if axis == "codex_budget" or (
                axis == "projected" and metric == "codex_budget_usd"
            ) else "antigravity" if axis == "antigravity_budget" else "claude"
        )
        if _cctally_core.DB_PATH.exists():
            try:
                conn = _stats_ro_guarded()
                try:
                    response_alert.update(_alert_account_resolver(conn)(
                        provider, payload.get("account_key"),
                    ))
                finally:
                    conn.close()
            except (OSError, sqlite3.Error):
                # A rehearsal still works without a readable account registry;
                # no writable DB open or synthetic milestone is needed.
                pass
        self._respond_json(200, {"alert": response_alert, "dispatch": status})


    # ---- share endpoints (spec §5.1) — thin delegators to the F1 sibling ----
    # Bodies live in bin/_cctally_dashboard_share.py as *_impl(handler, …) free
    # functions (#279 S5 F1); these keep the DashboardHTTPHandler method surface
    # + the privacy/CSRF gating identical (the getattr(self, name) route dispatch
    # + any monkeypatched-method interception still resolve on the class).
    def _share_load_templates_module(self):
        return _share_load_templates_module_impl(self)

    def _handle_share_templates_get(self) -> None:
        return _handle_share_templates_get_impl(self)

    def _handle_share_render_post(self) -> None:
        return _handle_share_render_post_impl(self)

    def _handle_share_compose_post(self) -> None:
        return _handle_share_compose_post_impl(self)

    def _handle_share_presets_get(self) -> None:
        return _handle_share_presets_get_impl(self)

    def _handle_share_presets_post(self) -> None:
        return _handle_share_presets_post_impl(self)

    def _handle_share_presets_rename_post(self) -> None:
        return _handle_share_presets_rename_post_impl(self)

    def _handle_share_presets_delete(self) -> None:
        return _handle_share_presets_delete_impl(self)

    def _handle_share_history_get(self) -> None:
        return _handle_share_history_get_impl(self)

    def _handle_share_history_post(self) -> None:
        return _handle_share_history_post_impl(self)

    def _handle_share_history_delete(self) -> None:
        return _handle_share_history_delete_impl(self)

    # ---- helpers ----

    def _respond_json(self, status: int, body: dict) -> None:
        self._respond_encoded_json(status, encode_dashboard_json_bytes(body))

    def _respond_encoded_json(self, status: int, encoded: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    @staticmethod
    def _content_type_for(p: pathlib.Path) -> str:
        return {
            ".html": "text/html; charset=utf-8",
            ".css":  "text/css; charset=utf-8",
            ".js":   "application/javascript; charset=utf-8",
            ".svg":  "image/svg+xml",
            ".txt":  "text/plain; charset=utf-8",
            ".json": "application/json; charset=utf-8",
        }.get(p.suffix.lower(), "application/octet-stream")

    @staticmethod
    def _is_hashed_static_asset(path: pathlib.Path) -> bool:
        """Whether Vite made ``path`` content-addressed and immutable.

        Only files beneath the build's ``assets`` directory qualify.  Root
        resources such as ``dashboard.html``, ``icons.svg`` and the favicon
        keep their mutable-name revalidation contract even if a future name
        happens to contain a dash.
        """
        return (
            path.parent.name == "assets"
            and re.fullmatch(
                r".+-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+", path.name
            )
            is not None
        )

    @staticmethod
    def _etag_matches(if_none_match: str | None, etag: str) -> bool:
        """Apply GET/HEAD weak comparison to an ``If-None-Match`` list."""
        if not if_none_match:
            return False
        for candidate in if_none_match.split(","):
            candidate = candidate.strip()
            if candidate == "*":
                return True
            if candidate.startswith("W/"):
                candidate = candidate[2:].lstrip()
            if candidate == etag:
                return True
        return False

    def _serve_static_file(self, path: pathlib.Path, ctype: str) -> None:
        compressible = (
            ctype.startswith("text/")
            or ctype.startswith("application/javascript")
            or ctype.startswith("image/svg+xml")
        )
        gzip_on = compressible and _accepts_gzip(
            self.headers.get("Accept-Encoding")
        )
        cache_control = (
            "public, max-age=31536000, immutable"
            if self._is_hashed_static_asset(path)
            else "no-cache"
        )
        validator = self.headers.get("If-None-Match")
        key = (path, gzip_on)
        try:
            before = _STATIC_VALIDATORS.fingerprint(path.stat())
        except (FileNotFoundError, IsADirectoryError):
            self.send_error(404, "not found")
            return

        # Only a validator derived from bytes previously served for this exact
        # encoding and unchanged file identity can answer before I/O. In
        # particular, a mutable dashboard.html replacement invalidates this.
        if validator:
            warm_etag = _STATIC_VALIDATORS.get(key, before)
            if warm_etag and self._etag_matches(validator, warm_etag):
                self.send_response(304)
                self.send_header("ETag", warm_etag)
                self.send_header("Cache-Control", cache_control)
                if compressible:
                    self.send_header("Vary", "Accept-Encoding")
                if gzip_on:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                return

        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self.send_error(404, "not found")
            return
        except IsADirectoryError:
            self.send_error(404, "not found")
            return

        encoded = gzip.compress(body, compresslevel=6, mtime=0) if gzip_on else body
        etag = f'"{hashlib.sha256(encoded).hexdigest()}"'
        try:
            after = _STATIC_VALIDATORS.fingerprint(path.stat())
        except (FileNotFoundError, IsADirectoryError):
            after = None
        if after == before:
            _STATIC_VALIDATORS.put(key, before, etag)

        if after == before and self._etag_matches(validator, etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            if gzip_on:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("ETag", etag)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if gzip_on:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(encoded)

    def _serve_api_data(self) -> None:
        # #583 S3 §6/§7. TWO phases. Preparation may answer a JSON 500 because
        # nothing has been sent yet. Commit may NOT: once `send_response` has
        # run, a second `_respond_json` writes another HTTP response onto an
        # already-committed stream. The old handler wrapped both in one `try`
        # and did exactly that on any partial write.
        # #600 / §7: the LAST PUBLISHED state, not the reference. The dashboard
        # mutates the reference through four operations — `set`,
        # `capture_batch`, `settle`, `mark_rebuilding` — and publication is a
        # separate call in every case, so reading the reference can report a
        # `hydrating` flag no client was ever sent. There is no atomic boundary
        # to read instead, and creating one would mean editing `_SnapshotRef`
        # and the sync loop, so this endpoint is DEFINED as serving the most
        # recently published state. Deliberately no silent fallback to the
        # reference: that fallback is the disagreement this fixes.
        #
        # #583 S3 §6: `hub.latest()` gets its own guard, and the 503 is answered
        # OUTSIDE the preparation `try` below. Writing the 503 inside that `try`
        # meant a failure part-way through it was caught by the same `except`
        # that answers a JSON 500, appending a SECOND HTTP response onto a
        # stream this handler had already committed — the very defect the
        # prepare/commit split exists to remove, on the one path it did not
        # cover. The duplicated 500 arm below is the price of that separation.
        try:
            delivery = self.hub.latest()
        except Exception as exc:  # noqa: BLE001
            self.log_error("api/data failed before commit: %r", exc)
            self._respond_json(500, {"error": "internal error"})
            return
        if delivery is None:
            self._respond_json(503, {"error": "no snapshot published yet"})
            return

        try:
            # ---- preparation ---------------------------------------------
            snap = delivery.snapshot
            # Resolve oauth_usage cfg out here so snapshot_to_envelope stays
            # pure (no per-request FS read on the dashboard hot path).
            # Tolerate user config typos -- fall back to defaults rather than
            # 500 the dashboard endpoint.
            try:
                cfg_oauth = _get_oauth_usage_config(load_config())
            except OauthUsageConfigError:
                cfg_oauth = dict(sys.modules["cctally"]._OAUTH_USAGE_DEFAULTS)
            # Resolve the per-request transcript gate ONCE and use it for both the
            # in-envelope session `title` gate (#264 S3) and the `transcriptsEnabled`
            # client signal below — one predicate, two consumers, desync impossible.
            visible = self._transcripts_visible_to_request()
            # #862 §1 F1.1: admission from the published bound, decided
            # before any envelope exists; an oversized or unknown one is
            # built with its source trees in place and streamed.
            streamed = _delivery_streams(delivery)
            gzip_on = _accepts_gzip(self.headers.get("Accept-Encoding"))
            spool = None
            chunks = None
            # `_now_utc()` honors CCTALLY_AS_OF for harness determinism;
            # zero production impact (the env var is never set outside
            # fixture tests). Without this, the doctor block's now_utc
            # flows from wall clock and severity flips on borderline-age
            # checks between parallel test runs, churning goldens.
            now_utc, monotonic_now = _now_utc(), _monotonic()
            # #862 §1 F3.2 (Q2b): an admitted publication's body is its
            # template's fragments with this request's slots filled, while
            # the template holds at this request's clock (#960).
            template = (None if streamed
                        else _usable_template(delivery, type(self), now_utc))
            # #862 §1 F3.2 (Q2a): the delivery's CPU is one gated unit with
            # handoff checks inside it; the socket writes below are not.
            with DELIVERY_GATE.unit():
                if template is not None:
                    chunks = template.chunks(DeliveryContext(
                        now_utc=now_utc, monotonic_now=monotonic_now,
                        oauth_usage_cfg=cfg_oauth, visible=visible))
                else:
                    env = snapshot_to_envelope(
                        snap,
                        now_utc=now_utc,
                        monotonic_now=monotonic_now,
                        oauth_usage_cfg=cfg_oauth,
                        display_tz_pref_override=(
                            type(self).display_tz_pref_override),
                        runtime_bind=type(self).cctally_host,
                        transcripts_visible=visible,
                        **({"lazy_sources": True} if streamed else {}),
                    )
                    # Conversation viewer (Plan 2, spec §5): inject the client
                    # signal PER-REQUEST and Host-aware — NOT inside
                    # snapshot_to_envelope (the request-independent SSE
                    # snapshot has no Host header). Routes through the SAME
                    # predicate as the transcript GET-route gate so a
                    # LAN-hostname request that the transcript GETs would 403
                    # shows transcriptsEnabled=false, never enabled-then-403
                    # (the pass-2 P2 finding) — one predicate, two consumers,
                    # desync impossible. A template's slot is that predicate.
                    env["transcriptsEnabled"] = visible
                    if streamed:
                        spool, length = _spool_dashboard_json(
                            env, gzip_on=gzip_on)
                    else:
                        chunks = _segmented_body(env)
                    env = None
                if chunks is not None:
                    if gzip_on:
                        chunks = _gzip_chunks(chunks)
                    length = sum(len(chunk) for chunk in chunks)
        except Exception as exc:  # noqa: BLE001
            # #279 S5 F6.1 (spec §8): a snapshot/envelope/dumps failure used to
            # escape to _QuietThreadingHTTPServer.handle_error (stdlib traceback +
            # dropped socket, no 500). Mirror _handle_get_doctor: log + JSON 500.
            self.log_error("api/data failed before commit: %r", exc)
            self._respond_json(500, {"error": "internal error"})
            return

        # ---- commit ------------------------------------------------------
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if gzip_on:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if spool is None:
                for chunk in chunks:
                    self.wfile.write(chunk)
            else:
                while True:
                    chunk = spool.read(_DELIVERY_COPY_BYTES)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as exc:  # noqa: BLE001
            # Headers are committed, so no status code is available. Log and
            # close; NEVER `_respond_json` here — that appends a second HTTP
            # response onto a stream the client is already reading as one.
            self.log_error("api/data failed after commit: %r", exc)
            self.close_connection = True
        finally:
            if spool is not None:
                spool.close()

    def _handle_get_doctor(self) -> None:
        """`GET /api/doctor` — full kernel-serialized doctor report (spec §5.6).

        Lazy companion to the aggregate-only `doctor` block on the SSE
        envelope. Re-runs the gather + checks fresh on every call (cheap;
        no per-tick cache needed — the kernel's identity-slice fingerprint
        carries the dedup story for the SSE channel, not this endpoint).
        Passes `runtime_bind = cctally_host` so `safety.dashboard_bind`
        sees the bind the dashboard is ACTUALLY serving (Codex H4 — CLI
        path stays config-only).

        GET endpoints are read-only and loopback-protected by the
        dashboard's default bind; no CSRF gating here (mirrors
        `/api/data`, `/api/session/:id`, `/api/block/:start_at`).
        """
        # Preparation and commit are separate. Before headers, a failure can
        # still become a JSON 500. After headers, another response would
        # corrupt the stream, so the only valid recovery is log + close.
        try:
            _ld = sys.modules["cctally"]._load_sibling("_lib_doctor")
            # #787 / #861 AD6, AD13, AD28: the route's ceiling is `process`
            # and the gather runs there, in the one shape every caller uses
            # (CLI `doctor`, this route, the owner's precompute): its
            # database-reading legs open diagnostic sessions (recovery
            # suppressed, the diagnostic wait budget) and its other legs
            # (keychain, lock state, filesystem facts) run at `process`. Any
            # owner step then runs at the ceiling, after the gather, as CLI
            # doctor publishes its #1054 scan checkpoint after its gather.
            # This route gathers with ``deep=False`` (the scan never runs
            # here), so today that owner step has nothing to publish.
            state = doctor_gather_state(
                runtime_bind=type(self).cctally_host,
            )
            _doctor_route_owner_phase(state)
            report = _ld.run_checks(state)
            body = encode_dashboard_json_bytes(
                _ld.serialize_json(report), ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            self.log_error("/api/doctor failed before commit: %r", exc)
            self._respond_json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:  # noqa: BLE001
            self.log_error("/api/doctor failed after commit: %r", exc)
            self.close_connection = True

    # ── GET /api/diagnosis (#620 S2, spec §5) ───────────────────────────────
    #
    # The on-demand diagnosis. NOT an envelope key: an envelope key would pay
    # #607's client per-frame cost on every tick for a surface most ticks never
    # display, and would force a deliberate re-take of the byte-identity
    # baseline at bench/baselines/envelope-oracle.json.

    def _send_diagnosis_json(self, status: int, body: dict) -> None:
        encoded = encode_dashboard_json_bytes(body, ensure_ascii=False)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(encoded)

    def _diagnosis_selectors(self, query):
        """Resolve one request's selectors into ``(DiagnosisScope, now,
        reveal, window basis)``.

        Raises `_DiagnosisSelectorError` for anything the caller got wrong and
        `EstablishmentFailure` for anything that could not be established. Both
        are 400 here; only `store_unavailable` and `generation_incoherent` are
        503, because those two say the machine could not answer rather than
        that the request was wrong.
        """
        c = _cctally()
        diagnosis = c._load_sibling("_cctally_diagnosis")
        sources = c._load_sibling("_cctally_diagnosis_sources")
        kernel = c._load_sibling("_lib_diagnosis")

        source = _qs_str(query, "source", "claude") or "claude"
        if source not in ("claude", "codex", "antigravity", "all"):
            raise _DiagnosisSelectorError(
                "invalid_selector",
                f"source must be claude, codex, antigravity or all, not {source!r}")
        account = _qs_str(query, "account", None)
        if account is not None and source == "all":
            # Account keys are provider-scoped, so one selector cannot address
            # both providers. The CLI exits 2 on the same condition.
            raise _DiagnosisSelectorError(
                "invalid_selector",
                "account cannot be combined with source=all "
                "(account keys are provider-scoped)")
        speed = _qs_str(query, "speed", None)
        if speed in ("auto", ""):
            speed = None
        if speed is not None and speed not in ("standard", "fast"):
            raise _DiagnosisSelectorError(
                "invalid_selector",
                f"speed must be auto, standard or fast, not {speed!r}")

        raw_tz = _qs_str(query, "tz", None)
        config = _apply_display_tz_override(
            load_config(), type(self).display_tz_pref_override,
        )
        try:
            tz_name = diagnosis.resolve_tz_name(
                argparse.Namespace(tz=raw_tz), config,
            )
        except ValueError as exc:
            raise _DiagnosisSelectorError("invalid_selector", str(exc)) from exc

        now_utc = _command_as_of()
        window_basis = None
        start_raw = _qs_str(query, "start_at", None)
        end_raw = _qs_str(query, "end_at", None)
        if start_raw or end_raw:
            # The alert-follow path carries INSTANTS, not calendar days: a
            # five-hour block start is not a date, so the window grammar's
            # date-only form cannot reproduce the window a warning fired
            # against. Explicit bounds are how that window reaches the route.
            if not (start_raw and end_raw):
                raise kernel.EstablishmentFailure(
                    kernel.EstablishmentError.RANGE_UNRESOLVED.value,
                    "start_at and end_at must be given together")
            start_at = parse_iso_datetime(start_raw, "start_at")
            end_at = parse_iso_datetime(end_raw, "end_at")
            start_at = (start_at.replace(tzinfo=dt.timezone.utc)
                        if start_at.tzinfo is None
                        else start_at.astimezone(dt.timezone.utc))
            end_at = (end_at.replace(tzinfo=dt.timezone.utc)
                      if end_at.tzinfo is None
                      else end_at.astimezone(dt.timezone.utc))
            label = ""
        else:
            token = _qs_str(query, "window", "this-week") or "this-week"
            diff_kernel = c._load_sibling("_lib_diff_kernel")
            try:
                parsed, window_basis, _leg = diagnosis.resolve_source_window(
                    argparse.Namespace(window=token), source, now_utc, tz_name,
                    config, sources=sources, settled_only=True,
                )
            except diff_kernel.NoAnchorError as exc:
                # A week token this machine holds no anchor for is an
                # unresolved RANGE. It is a `RuntimeError`, so without this it
                # reached the outer handler and was served as 500 — an
                # unexplained internal error for a request the server could
                # perfectly well describe.
                raise kernel.EstablishmentFailure(
                    kernel.EstablishmentError.RANGE_UNRESOLVED.value,
                    str(exc)) from exc
            start_at, end_at, label = (parsed.start_utc, parsed.end_utc,
                                       parsed.label)

        account_key = None
        if source == "antigravity":
            # No fast tier, and no call carries an account: `unattributed`
            # names every one of them, and nothing else names any (U7(d)).
            speed = None
            if account not in (None, "unattributed"):
                raise kernel.EstablishmentFailure(
                    kernel.EstablishmentError.ACCOUNT_UNRESOLVED.value,
                    f"account {account!r} is unknown: Antigravity calls carry "
                    "no account")
            account_key = account
        elif account is not None:
            account_key = self._resolve_diagnosis_account(
                sources, account,
                source if source in ("claude", "codex") else "claude",
            )
        # DiagnosisScope's own __post_init__ raises `range_unresolved` for a
        # naive or inverted window, so an out-of-order pair is rejected by the
        # same rule the CLI applies rather than by a second one here.
        return sources.DiagnosisScope(
            source=source,
            account_key=account_key,
            window_start=start_at,
            window_end=end_at,
            effective_speed=speed,
            display_tz=tz_name,
            label=label,
        ), now_utc, _qs_flag(query, "reveal_projects"), window_basis

    @staticmethod
    def _resolve_diagnosis_account(sources, ref: str, provider: str):
        """Resolve `?account=` over the diagnosis's own read-only open path.

        `resolve_account_filter` reaches stats.db through the ordinary opener,
        which migrates, repairs, imports and replays. This route reads and
        never writes, so it resolves the ref over `mode=ro`, exactly as
        `cmd_explain` does — and a ref that could not be resolved for ANY
        reason, including a machine with no registry at all, is an unresolved
        account rather than an unavailable store.
        """
        import _lib_accounts as accounts
        kernel = _cctally()._load_sibling("_lib_diagnosis")
        try:
            # #787 / #861 spec 5.12: one query session (``mode=ro``, no
            # sidecar, no schema work), never a raw connect.
            try:
                conn = _query_held("stats")
            except sqlite3.Error as exc:
                raise kernel.EstablishmentFailure(
                    kernel.EstablishmentError.STORE_UNAVAILABLE.value,
                    "stats store could not be opened read-only") from exc
        except kernel.EstablishmentFailure as exc:
            raise kernel.EstablishmentFailure(
                kernel.EstablishmentError.ACCOUNT_UNRESOLVED.value,
                f"account {ref!r} is ambiguous or unknown "
                f"(this machine holds no account registry)") from exc
        try:
            return accounts.resolve_account_ref(conn, ref, provider)
        except accounts.AccountRefError as exc:
            raise kernel.EstablishmentFailure(
                kernel.EstablishmentError.ACCOUNT_UNRESOLVED.value,
                f"account {ref!r} is ambiguous or unknown") from exc
        finally:
            conn.close()

    def _handle_get_diagnosis(self) -> None:
        """`GET /api/diagnosis` — the on-demand diagnosis (#620 S2, spec §5).

        Read-only and mutating nothing: the whole read goes through
        `_cctally_diagnosis_sources`, whose only opener is a `mode=ro` connect
        that performs no schema work, no migration, no legacy import and no
        contract repair. It runs on the request thread, outside the snapshot
        build and outside its pinned cache transaction.

        `_require_api_auth` applies automatically, before dispatch. No CSRF
        check: `_check_origin_csrf` is opt-in for the routes that mutate, and
        this one does not.

        Status codes: 200 for any valid coherently-generated report, including
        a healthy one, an empty one and one whose fields are withheld; 400 for
        a malformed selector and for an unresolved range or account; 503 for
        `generation_incoherent`, for `store_unavailable`, and for a report the
        kernel's `unreadable_store_is_terminal` holds over — that last one
        publishes the withheld REPORT as the body, not an empty error, for the
        same reason the CLI still prints it while exiting 3: a person needs to
        read the typed cause. 500 for an unexpected invariant failure, which is
        never converted into a healthy 200.
        """
        import urllib.parse as _urlparse

        c = _cctally()
        kernel = c._load_sibling("_lib_diagnosis")
        diagnosis = c._load_sibling("_cctally_diagnosis")
        sources = c._load_sibling("_cctally_diagnosis_sources")
        query = _urlparse.parse_qs(_urlparse.urlparse(self.path).query)

        # Preparation and commit are separate, as on every other JSON route:
        # before headers a failure can still become a JSON 500; after them the
        # only valid recovery is log + close.
        try:
            try:
                scope, now_utc, reveal, window_basis = (
                    self._diagnosis_selectors(query))
                # Evaluated ONCE, before the plan is resolved, and threaded
                # into plan stage 1. A class denied there is settled: the
                # store it would have needed is never opened, probed or
                # digested, and the identifier this response publishes
                # describes what actually ran rather than what was intended.
                # The predicate itself is untouched (D-E) — this composes it,
                # it does not change it.
                transcripts_visible = self._transcripts_visible_to_request()
                flight_key = _diagnosis_flight_key(
                    scope, transcripts_visible, reveal,
                )
                if window_basis is not None:
                    # Published in the body, so part of what is shared.
                    flight_key += (window_basis,)

                def _project_diagnosis(answer):
                    report = answer.report
                    if answer.unsettled:
                        raise _antigravity_dashboard().not_read_refusal()
                    scopes = {
                        result.source: diagnosis._scope_for(
                            sources, scope, result.source,
                        )
                        for result in report.results
                    }
                    body = diagnosis.diagnosis_to_wire(
                        report,
                        scopes=scopes,
                        reveal_projects=reveal,
                        result_extras=answer.extras,
                        window_basis=window_basis,
                    )
                    status = (
                        503
                        if kernel.unreadable_store_is_terminal(report)
                        else 200
                    )
                    return status, body

                def _prepare_diagnosis():
                    return _project_diagnosis(sources.build_dashboard_diagnosis(
                        scope,
                        measured_at=now_utc,
                        transcripts_visible=transcripts_visible,
                    ))

                def _prepare_bounded_diagnosis(remaining, retirement=None):
                    return _project_diagnosis(
                        sources.build_diagnosis_bounded(
                            scope,
                            measured_at=now_utc,
                            transcripts_visible=transcripts_visible,
                            timeout_seconds=remaining,
                            retirement=retirement,
                        )
                    )

                status, body = _DIAGNOSIS_ADMISSION.run(
                    flight_key,
                    _prepare_diagnosis,
                    peer_gone=lambda: _diagnosis_peer_gone(self.connection),
                    bounded_build=_prepare_bounded_diagnosis,
                )
            except _DiagnosisClientGone:
                return
            except _source_rebuilding_cls() as exc:
                _send_source_rebuilding(self, exc)
                return
            except _DiagnosisOverloaded:
                self._send_diagnosis_json(503, {
                    "error": "diagnosis busy; retry shortly",
                    "code": "diagnosis_overloaded",
                })
                return
            except _DiagnosisTimedOut:
                self._send_diagnosis_json(503, {
                    "error": "diagnosis timed out; retry shortly",
                    "code": "diagnosis_timeout",
                })
                return
            except _DiagnosisSelectorError as exc:
                self._send_diagnosis_json(
                    400, {"error": exc.message, "code": exc.code})
                return
            except ValueError as exc:
                # A malformed instant from `parse_iso_datetime`.
                self._send_diagnosis_json(400, {
                    "error": str(exc),
                    "code": kernel.EstablishmentError.RANGE_UNRESOLVED.value,
                })
                return
            except kernel.EstablishmentFailure as exc:
                # `store_unavailable` reaches this arm only from SELECTOR
                # resolution — the week anchor, which reads stats.db through
                # the ordinary opener. It can never arrive from
                # `build_diagnosis`, which converts every store failure it
                # meets into `_unavailable_provider_result` so the withheld
                # report is published rather than lost; nor from
                # `_resolve_diagnosis_account`, which re-codes an unopenable
                # stats.db as `account_unresolved`. Both conversions are
                # deliberate, so do not read the mapping as dead code.
                status = 503 if exc.code in (
                    kernel.EstablishmentError.STORE_UNAVAILABLE.value,
                    kernel.EstablishmentError.GENERATION_INCOHERENT.value,
                ) else 400
                self._send_diagnosis_json(
                    status, {"error": exc.message, "code": exc.code})
                return

        except Exception as exc:  # noqa: BLE001
            self.log_error("/api/diagnosis failed before commit: %r", exc)
            self._send_diagnosis_json(500, {"error": "internal error"})
            return

        try:
            self._send_diagnosis_json(status, body)
        except Exception as exc:  # noqa: BLE001
            self.log_error("/api/diagnosis failed after commit: %r", exc)
            self.close_connection = True

    def _handle_get_session_detail(self, path: str) -> None:
        """Return TuiSessionDetail JSON for the given session id (spec §3.2).

        Path form: ``/api/session/<url-encoded-session-id>``. The id is
        percent-decoded before lookup so clients that encode ``/`` or
        other reserved chars round-trip correctly. Unknown ids return
        404. ``_tui_build_session_detail`` exceptions become a 500 via
        ``self.log_error`` so the browser sees a clean status line rather
        than a stack trace.

        ``now_utc`` is sourced from the current snapshot's
        ``generated_at`` (mirroring the TUI v2 session-detail cache)
        rather than the wall clock, so fixture runs with
        ``CCTALLY_AS_OF`` pinned far from today stay consistent between
        the panel row list and the modal fetch. Otherwise a session
        visible in the rows could 404 on modal open because the build
        helper's freshness window was anchored to real-now.
        """
        import urllib.parse as _urlparse
        raw = path[len("/api/session/"):]
        session_id = _urlparse.unquote(raw)
        if not session_id:
            self.send_error(404, "session not found")
            return
        try:
            snap = self.snapshot_ref.get()
            detail = sys.modules["cctally"]._tui_build_session_detail(
                session_id,
                now_utc=snap.generated_at,
            )
        except Exception as exc:
            if (isinstance(exc, _cctally_core.StoreUnavailable)
                    and exc.reason != "corrupt"):
                # #787 / #861 spec 5.11: unavailability is retryable, as on
                # `/api/block`; a corrupt store and a build failure stay 500.
                self.log_message("/api/session store not ready: %s",
                                 exc.reason)
                _send_detail_unavailable(self, "session detail")
                return
            self.log_error("/api/session failed: %r", exc)
            self.send_error(500, "session detail failed")
            return
        if detail is None:
            self.send_error(404, "session not found")
            return
        body = encode_dashboard_json_bytes(
            _session_detail_to_envelope(detail), ensure_ascii=False
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _handle_get_source_detail(self, path: str) -> None:
        """Serve one source-qualified provider detail with read-only access."""
        import re
        import urllib.parse as _urlparse

        raw = path[len("/api/source/"):]
        parts = raw.split("/", 2)
        if len(parts) != 3:
            self._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        source, resource, raw_key = parts
        if (
            source not in ("claude", "codex", "antigravity")
            or resource not in ("session", "project", "block")
            or not raw_key
            or re.search(r"%(?![0-9A-Fa-f]{2})", raw_key)
        ):
            self._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        try:
            key = _urlparse.unquote_to_bytes(raw_key).decode("utf-8", "strict")
        except UnicodeDecodeError:
            self._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        if not key or "/" in key:
            self._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        detail_kwargs = {
            "source": source,
            "resource": resource,
            "key": key,
        }
        query = _urlparse.parse_qs(
            _urlparse.urlsplit(self.path).query,
            keep_blank_values=True,
        )
        # #341 Task 4 (spec §4 finding 10): the account qualifier the modal
        # captured at open. When present, the detail lookup verifies row
        # ownership so an account-focused modal never surfaces another account's
        # row. Absent = today's account-agnostic behavior. Validate the shape (a
        # 32-hex account_key or a reserved sentinel) before it reaches the reader.
        raw_account = query.get("account")
        if raw_account is not None:
            if (
                len(raw_account) != 1
                or not re.fullmatch(r"[0-9a-f]{32}|unattributed|\*", raw_account[0])
            ):
                self._respond_json(400, {
                    "code": "source_capability_unavailable",
                    "error": "source capability unavailable",
                })
                return
            detail_kwargs["account"] = raw_account[0]
        if resource == "project":
            raw_weeks = query.get("weeks")
            if raw_weeks is not None:
                if len(raw_weeks) != 1 or raw_weeks[0] not in {"1", "4", "8", "12"}:
                    self._respond_json(400, {
                        "code": "source_capability_unavailable",
                        "error": "source capability unavailable",
                    })
                    return
                detail_kwargs["window_weeks"] = int(raw_weeks[0])
        try:
            if source == "antigravity":
                # Its calls and readings are vendor-wide here: no row belongs
                # to a named account, and the window is the shared range.
                if detail_kwargs.get("account", "*") not in ("*", "unattributed"):
                    raise SourceResourceNotFound(resource)
                detail = self._antigravity_detail(resource, key)
                if detail is None:
                    raise SourceResourceNotFound(resource)
                detail = {"detail_kind": f"antigravity_{resource}", **detail}
            else:
                detail_kwargs["snapshot"] = self.snapshot_ref.get()
                detail = build_source_detail(**detail_kwargs)
        except _source_rebuilding_cls() as exc:
            _send_source_rebuilding(self, exc)
            return
        except SourceResourceNotFound:
            self._respond_json(404, {
                "code": "source_resource_not_found",
                "error": "source resource not found",
            })
            return
        except SourceResourceStale:
            self._respond_json(409, {
                "code": "source_resource_stale",
                "error": "source resource no longer matches its listing",
            })
            return
        except SourceCapabilityUnavailable:
            self._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        except _quota_projection_incomplete_cls():
            # #496 S5b, same reason as the `/api/milestones` branch: this route
            # reaches `_build_codex_block_detail`, whose gate runs before its
            # SQL, and the generic 400 below reported "capability unavailable"
            # for a reconcilable state and named no remedy.
            self._respond_json(503, {
                "code": "quota_projection_incomplete",
                "error": "quota view reconciling",
                "action": "cctally cache-sync",
            })
            return
        except _cctally_core.StoreUnavailable as exc:
            if exc.reason == "corrupt":
                self.log_error("/api/source/%s/%s failed: %r",
                               source, resource, exc)
                self._respond_json(400, {
                    "code": "source_capability_unavailable",
                    "error": "source capability unavailable",
                })
                return
            # #787 / #861 spec 5.11: unavailability is retryable, as on
            # `/api/block`, never "capability unavailable" or "not found". A
            # store its owner resolves is handed to it, as on `/api/project`.
            if _owner_resolved_refusal(exc):
                _cctally_core.notify_owner(
                    exc.store, _cctally_core.Readiness(
                        exc.store, False, exc.reason, frozenset()))
            self.log_message("/api/source/%s/%s store not ready: %s",
                             source, resource, exc.reason)
            _send_detail_unavailable(self, "source detail")
            return
        except Exception as exc:  # noqa: BLE001 — detailed diagnostics stay server-only.
            self.log_error("/api/source/%s/%s failed: %r", source, resource, exc)
            self._respond_json(400, {
                "code": "source_capability_unavailable",
                "error": "source capability unavailable",
            })
            return
        self._respond_json(200, {
            "source": source,
            "resource": resource,
            "data": detail,
        })


    def _antigravity_detail(self, resource: str, key: str) -> "dict | None":
        """One Antigravity row's detail over the published frame's range and
        instant (#1146 §6.10), or None for a key it does not know. Raises
        ``SourceRebuilding`` while no finished read vouches for the store."""
        snapshot = self.snapshot_ref.get()
        config = _apply_display_tz_override(
            load_config(), type(self).display_tz_pref_override)
        display_tz = _resolve_display_tz_obj(config)
        source = _antigravity_dashboard()
        stats_conn = _query_held("stats")
        try:
            with source.read_context(
                    stats_conn=stats_conn, now_utc=snapshot.generated_at,
                    range_start=sys.modules["_cctally_tui"]._tui_common_source_range_start(
                        snapshot.daily_panel, now_utc=snapshot.generated_at,
                        display_tz=display_tz),
                    display_tz_name=getattr(display_tz, "key", None),
                    week_start_idx=_cctally().WEEKDAY_MAP[
                        _cctally_core.get_week_start_name(config)],
                    raw_config=config) as ctx:
                return source.antigravity_detail(ctx, resource, key)
        except KeyError:
            return None
        finally:
            stats_conn.close()

    # ---- conversation viewer (spec §6) — thin delegators to the F4 sibling ----
    # Bodies live in bin/_cctally_dashboard_conversation.py as *_impl(handler, …)
    # free functions (#279 S5 F4); the privacy gates + CSRF asymmetry stay on the
    # class and are reached via the handler parameter. getattr(self, name) route
    # dispatch + method monkeypatching still resolve on the class.
    @staticmethod
    def _conversation_query():
        return _conversation_query_impl()

    def _parse_search_kind(self, q, valid=_CONV_SEARCH_KINDS):
        return _parse_search_kind_impl(self, q, valid)

    def _run_conversation_query(self, kernel_call, log_label, *,
                                cache_free=None, admit=None):
        return _run_conversation_query_impl(self, kernel_call, log_label,
                                            cache_free=cache_free,
                                            admit=admit)

    def _parse_conversation_filters(self, q):
        return _parse_conversation_filters_impl(self, q)

    def _handle_get_conversations(self) -> None:
        return _handle_get_conversations_impl(self)

    def _handle_get_conversations_facets(self) -> None:
        return _handle_get_conversations_facets_impl(self)

    def _handle_get_conversation_detail(self, path: str) -> None:
        return _handle_get_conversation_detail_impl(self, path)

    def _handle_get_conversation_events(self, path: str) -> None:
        return _handle_get_conversation_events_impl(self, path)

    def _handle_get_conversation_search(self) -> None:
        return _handle_get_conversation_search_impl(self)

    def _handle_get_conversation_payload(self, path: str) -> None:
        return _handle_get_conversation_payload_impl(self, path)

    def _handle_get_conversation_outline(self, path: str) -> None:
        return _handle_get_conversation_outline_impl(self, path)

    def _handle_get_conversation_outline_transfer(self, path: str) -> None:
        return _handle_get_conversation_outline_transfer_impl(self, path)

    def _handle_delete_conversation_outline_transfer(self, path: str) -> None:
        return _handle_delete_conversation_outline_transfer_impl(self, path)

    def _handle_get_conversation_prompts(self, path: str) -> None:
        return _handle_get_conversation_prompts_impl(self, path)

    def _handle_get_conversation_export(self, path: str) -> None:
        return _handle_get_conversation_export_impl(self, path)

    def _handle_get_conversation_anon_map(self, path: str) -> None:
        return _handle_get_conversation_anon_map_impl(self, path)

    def _handle_get_conversation_find(self, path: str) -> None:
        return _handle_get_conversation_find_impl(self, path)

    def _handle_get_conversation_media(self, path: str) -> None:
        return _handle_get_conversation_media_impl(self, path)

    def _handle_get_project_detail(self) -> None:
        """Return ProjectDetail JSON for ``GET /api/project/<key>?weeks=N``
        (spec §5.3 / §6.5).

        Opens the stats DB and ATTACHes cache.db so the shared builder
        sees both schemas off one conn (same contract the sync thread
        uses). Loopback bind + Origin parity is the entire auth
        surface — no CSRF needed for GETs.
        """
        try:
            # #787 / #861 spec 5.12: one query session, stats with cache
            # attached read-only as `cache_db` (5.13); its close drops the
            # TEMP views and detaches.
            conn = _query_held("stats", attach=("cache",))
        except Exception as exc:
            if (isinstance(exc, _cctally_core.StoreUnavailable)
                    and exc.reason != "corrupt"):
                # #787 / #861 spec 5.11: unavailability is retryable, as on
                # `/api/session` and `/api/block`; a corrupt store and a
                # genuine failure stay 500. A store its owner resolves
                # (absent, behind, a pending recovery) is handed to it.
                if _owner_resolved_refusal(exc):
                    _cctally_core.notify_owner(
                        exc.store, _cctally_core.Readiness(
                            exc.store, False, exc.reason, frozenset()))
                self.log_message("/api/project store not ready: %s",
                                 exc.reason)
                _send_detail_unavailable(self, "project detail")
                return
            self.log_error("/api/project open_db failed: %r", exc)
            self.send_error(500, "project detail failed")
            return
        try:
            try:
                conn.execute(
                    "CREATE TEMP VIEW IF NOT EXISTS session_entries AS "
                    "SELECT * FROM cache_db.session_entries"
                )
                conn.execute(
                    "CREATE TEMP VIEW IF NOT EXISTS session_files AS "
                    "SELECT * FROM cache_db.session_files"
                )
            except Exception as exc:
                # ATTACH/CREATE failure → fall back to the stats conn
                # alone; the builder will see no session_entries and
                # return None on key match. We still want to 500 here
                # because the dashboard contract is "should have both".
                self.log_error("/api/project ATTACH failed: %r", exc)
                self.send_error(500, "project detail failed")
                return
            _handle_get_project_detail_impl(self, conn=conn)
        finally:
            conn.close()

    def _handle_get_block_detail(self, path: str) -> None:
        """Return BlockDetail JSON for the block whose start_time equals
        the URL-encoded ISO-8601 UTC datetime in the path tail.

        ``?key=<opaque key>`` names the block's row in the published (All
        view) listing, which can be older than the current panel (#1168).

        Bad-datetime → 400. Unknown block → 404. A keyed block that no longer
        matches its row → 409. Builder exceptions → 500.
        ``now`` flows through ``_command_as_of()`` (not
        ``snap.generated_at`` like ``_handle_get_session_detail``) so the
        CCTALLY_AS_OF env override pins this endpoint deterministically
        for fixture-driven tests, independent of any active snapshot tick.
        """
        import urllib.parse as _urlparse
        raw = path[len("/api/block/"):]
        decoded = _urlparse.unquote(raw)
        try:
            start_at = parse_iso_datetime(decoded, "start_at")
        except ValueError:
            body = encode_dashboard_json_bytes({"error": "invalid start_at"})
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if start_at.tzinfo is None:
            start_at = start_at.replace(tzinfo=dt.timezone.utc)
        else:
            start_at = start_at.astimezone(dt.timezone.utc)
        end_at = start_at + BLOCK_DURATION
        key = _urlparse.parse_qs(
            _urlparse.urlsplit(self.path).query).get("key", [None])[0]
        try:
            now_utc = _command_as_of()
            listing = _claude_block_listing(
                _held_snapshot_or_none(self), start_at, key)
            anchors = _claude_block_anchors(listing, start_at, end_at)
            # Entries: only the window we care about. Mirrors the panel's
            # discipline of pre-filtering before grouping (cf.
            # _dashboard_build_blocks_panel) so a cross-week-boundary
            # entry just outside the requested block can't shift a
            # heuristic anchor and turn the requested block into a 404.
            # #787 / #861 AD10: current retained data at request time, read
            # through one query session and never synced (the sync owner
            # ingests). Maintenance or contention keeps the direct-JSONL
            # fallback, so a click during a cache rebuild is still no 404.
            # A store the owner resolves (absent, behind, a pending recovery)
            # is handed to it and answered 503, never "not found".
            try:
                entries_in_window = list(get_entries(
                    start_at, end_at, skip_sync=True,
                ))
            except _cctally_core.StoreUnavailable as exc:
                self.log_message("/api/block store not ready: %s", exc.reason)
                _send_detail_unavailable(self, "block detail")
                return
            entry_membership: dict[int, list[UsageEntry]] = {}
            blocks = _group_entries_into_blocks(
                entries_in_window, mode="auto",
                **anchors,
                now=now_utc,
                _entry_membership=entry_membership,
            )
            target = next(
                (b for b in blocks
                 if (not b.is_gap) and b.start_time == start_at),
                None,
            )
            if target is None and key is not None:
                raise SourceResourceStale()
            if target is None:
                status = 404
                body = encode_dashboard_json_bytes({"error": "block not found"})
            else:
                block_entries = entry_membership[id(target)]
                # Resolve display tz once per request so the block detail's
                # `label` matches the snapshot envelope's blocks panel.
                # Shared resolver -- same warn-once semantics as
                # `_compute_display_block` and `_tui_build_snapshot`. F3:
                # honor the dashboard's `--tz` override (set as a class attr
                # by cmd_dashboard) so the block-detail label speaks the
                # same zone the rest of the envelope speaks.
                _detail_tz = _resolve_display_tz_obj(
                    _apply_display_tz_override(
                        load_config(), type(self).display_tz_pref_override
                    )
                )
                # A journal-stamped closed block is frozen, so its detail
                # is read rather than recomputed from cache contents that
                # may have grown since the close (#399, #751a).
                detail = _build_block_detail(
                    target, block_entries, display_tz=_detail_tz,
                    frozen_facts=_retained_block_facts_or_none(
                        target, raise_refusal=True),
                )
                _require_block_as_listed(detail, listing.retained_row)
                status = 200
                body = encode_dashboard_json_bytes(detail, ensure_ascii=False)
        except SourceResourceStale:
            status = 409
            body = encode_dashboard_json_bytes({
                "code": "block_stale",
                "error": "block no longer matches its listing",
            })
        except Exception as exc:
            if _answer_detail_refusal(self, exc, "/api/block",
                                      "block detail"):
                return
            self.log_error("/api/block failed before commit: %r", exc)
            self.send_error(500, "block detail failed")
            return

        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if status == 200:
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:  # noqa: BLE001
            self.log_error("/api/block failed after commit: %r", exc)
            self.close_connection = True

    def _send_milestones_json(self, status: int, body: dict) -> None:
        payload = encode_dashboard_json_bytes(body, ensure_ascii=False)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(payload)

    def _handle_get_milestones_week(self, path: str) -> None:
        """GET /api/milestones/<source>/week/<key> — one week's/cycle's
        complete milestone-history payload (spec §2, hero-modal history).

        Dedicated route (deliberately NOT the /api/source/ family, whose
        not-found semantics are scoped to the current frozen bundle). Wire is
        snake_case via ``encode_dashboard_json_bytes`` (the dashboard
        convention — NOT the CLI camelCase envelope). Read-only, per-request
        connections, no sync/migration writes from the assembly; the multi-read
        assembly runs inside one transaction per DB. 400 malformed key/source;
        404 ``{code: "unknown_key", reason}`` for keys that don't resolve.

        ``?account=<account_key|unattributed>`` (#416 Codex; #836 Claude)
        focuses the cycle on one account: its own crossings, its own spend.
        ABSENT is the shipped merged response and is byte-identical — the
        client sends the qualifier only under account focus (Codex) or for the
        displayed account (Claude), exactly as `/api/source/` does. The
        vendor-wide ``*`` sentinel is rejected here (unlike `/api/source/`,
        where it labels an alert row): it names no cycle to render.

        Claude (#836 spec 5.6) accepts the qualifier only while Claude is
        decorated (more than one REAL account), checked in the same read
        transaction as the assembly: 400 on an undecorated store, 404
        ``unknown_key`` for an unknown or non-Claude account or a key outside
        that account's scoped index, and never a retry against the merged
        index.
        """
        import re as _re
        import urllib.parse as _urlparse

        tail = path[len("/api/milestones/"):]
        parts = tail.split("/week/", 1)
        if len(parts) != 2 or not parts[1]:
            self._send_milestones_json(400, {"error": "invalid path"})
            return
        source, raw_key = parts[0], parts[1]
        if source not in ("claude", "codex", "antigravity"):
            self._send_milestones_json(400, {"error": "invalid source"})
            return
        key = _urlparse.unquote(raw_key)
        raw_account = _urlparse.parse_qs(
            _urlparse.urlsplit(self.path).query, keep_blank_values=True,
        ).get("account")
        account_key = None
        if raw_account is not None:
            if (
                len(raw_account) != 1
                or not _re.fullmatch(r"[0-9a-f]{32}|unattributed", raw_account[0])
            ):
                self._send_milestones_json(400, {"error": "invalid account"})
                return
            account_key = raw_account[0]
        c = sys.modules["cctally"]
        try:
            if source == "antigravity":
                # One weekly pool's cycle. Its readings carry their own
                # account inside the key, so no other account can own one.
                detail = (self._antigravity_detail("milestones", key)
                          if account_key in (None, "unattributed") else None)
                if detail is None:
                    self._send_milestones_json(404, {
                        "error": "unknown cycle", "code": "unknown_key",
                        "reason": "unknown",
                    })
                    return
                self._send_milestones_json(200, {**detail, "source": source, "key": key})
                return
            if source == "claude":
                # Reset-defined Claude cycles use the same opaque server-issued
                # resource-key contract as Codex; the storage date never rides
                # the route.
                if not _re.fullmatch(r"milestone_cycle:[A-Za-z0-9_-]{43}", key):
                    self._send_milestones_json(400, {"error": "invalid cycle key"})
                    return
                # #787 / #861 (AD21): the gate and the assembly are one read
                # unit, one query session (its own snapshot transaction).
                conn = _query_held("stats")
                rejected = False
                detail = None
                try:
                    if account_key is None:
                        detail = c.build_claude_week_detail(conn, key)
                    else:
                        # #836 spec 5.6. Only a DECORATED store partitions
                        # Claude history by account. On an undecorated one the
                        # qualifier is refused, never ignored: answering it with
                        # the merged week would claim an account scope the
                        # payload does not have, which is the privacy lie the
                        # earlier blanket rejection guarded against. Checked
                        # inside this transaction so the gate and the assembly
                        # read one state.
                        import _cctally_account
                        if not _cctally_account.provider_is_decorated(
                                conn, "claude"):
                            rejected = True
                        elif account_key == "unattributed" or conn.execute(
                                "SELECT 1 FROM accounts WHERE account_key = ? "
                                "AND provider = 'claude'",
                                (account_key,)).fetchone() is not None:
                            detail = c.build_claude_week_detail(
                                conn, key, account_key=account_key,
                                now_utc=_command_as_of())
                finally:
                    conn.close()
                if rejected:
                    self._send_milestones_json(400, {"error": "invalid account"})
                    return
                if detail is None:
                    self._send_milestones_json(404, {
                        "error": "unknown week", "code": "unknown_key",
                        "reason": "unknown",
                    })
                    return
                self._send_milestones_json(200, {**detail, "source": "claude", "key": key})
                return

            # Codex: opaque server-issued cycle key. Resolve across all codex
            # roots (keys are unique per cycle, so a client-supplied index key
            # matches its exact cycle without needing the hero-cycle identity —
            # this also keeps a just-closed former-current cycle fetchable when
            # the live hero cycle is momentarily unavailable, spec §2).
            from _cctally_dashboard_sources import (
                resolve_codex_cycle_detail_identity,
                resolve_dashboard_source_semantics,
            )
            speed = resolve_dashboard_source_semantics(
                load_config(), display_tz_name="UTC",
            ).speed
            now_utc = _command_as_of()
            # Stable read across BOTH DBs for a single response (spec §2):
            # each store is one query session, whose own transaction is the
            # snapshot (#787 / #861 AD21: one read unit), closed in reverse.
            stats_conn = _query_held("stats")
            try:
                cache_conn = open_cache_query_counted(codex_milestones=True)
            except BaseException:
                stats_conn.close()
                raise
            try:
                # The gate acquires no lock, so it is safe INSIDE this
                # transaction — and inside is the only placement that covers a
                # connection opened before the publication (#496 S5b section 4.7).
                from _cctally_quota import assert_projection_readable
                assert_projection_readable(stats_conn)
                roots = tuple(sorted({
                    str(r[0]) for r in stats_conn.execute(
                        "SELECT DISTINCT source_root_key FROM quota_window_blocks "
                        "WHERE source='codex'"
                    )
                }))
                # #373: resolve the SAME live boundary the cycle index was built
                # with. A stub with no `resets_at` makes `_codex_is_current`
                # fall through to `cyc.reset > now_utc`, which marks every
                # future-ending cycle current — so one cycle key described two
                # different cycles depending on which route answered.
                # #416 QA sweep: the live boundary must belong to the SAME
                # account the enumeration below is scoped to, or the focused
                # account's own current cycle is judged against a sibling's
                # reset and never resolves as current.
                # #1108: the live boundary follows the PUBLISHED snapshot's
                # read scope; this request thread never resolves one.
                snapshot_ref = getattr(self, "snapshot_ref", None)
                published = (
                    snapshot_ref.get() if snapshot_ref is not None else None)
                identity = resolve_codex_cycle_detail_identity(
                    cache_conn, source_root_keys=roots, now_utc=now_utc,
                    account_key=account_key, stats_conn=stats_conn,
                    root_scope=getattr(published, "codex_root_scope", None),
                )
                result = c.build_codex_cycle_detail(
                    stats_conn, cache_conn, identity=identity, key=key,
                    speed=speed, now_utc=now_utc, account_key=account_key,
                )
            finally:
                cache_conn.close()
                stats_conn.close()
            if isinstance(result, tuple):
                _none, reason = result
                self._send_milestones_json(404, {
                    "error": "unknown cycle", "code": "unknown_key",
                    "reason": reason,
                })
                return
            if result is None:
                self._send_milestones_json(404, {
                    "error": "unknown cycle", "code": "unknown_key",
                    "reason": "unknown",
                })
                return
            self._send_milestones_json(200, {**result, "source": "codex", "key": key})
        except _source_rebuilding_cls() as exc:
            # #1260: Antigravity's quota while its resets were not looked for.
            _send_source_rebuilding(self, exc)
        except _quota_projection_incomplete_cls():
            # #496 S5b. A refused projection read is a RETRY signal over a
            # valid index, not a server fault, and the generic 500 below both
            # mislabels it and drops the one remedy the user can act on: the
            # message naming `cctally cache-sync` reached the server log only.
            self._send_milestones_json(503, {
                "error": "quota view reconciling",
                "code": "quota_projection_incomplete",
                "action": "cctally cache-sync",
            })
        except Exception as exc:  # noqa: BLE001
            if _answer_detail_refusal(self, exc, "/api/milestones",
                                      "milestones detail"):
                return
            self.log_error("/api/milestones failed: %r", exc)
            self.send_error(500, "milestones detail failed")

    def _serve_api_events(self) -> None:
        import queue as _queue
        gzip_on = _accepts_gzip(self.headers.get("Accept-Encoding"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        # Nginx/proxies: disable buffering so events flow immediately.
        # #583 S3 §6: this STAYS under compression. It addresses an
        # intermediary proxy, not our own buffering, and is orthogonal.
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Vary", "Accept-Encoding")
        if gzip_on:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()

        # #583 S3 §6. ONE stateful compressor per connection. EVERY byte after
        # the headers goes through it — updates AND the keep-alive comment. A
        # raw write of even two bytes corrupts the whole remainder of the
        # stream, and the failure is silent until the next frame.
        #
        # One compressor per CONNECTION rather than one per tick, deliberately:
        # sharing compressed bytes across clients requires each frame to be an
        # independent gzip member, and cross-browser support for incrementally
        # decoding a concatenated multi-member stream under `Content-Encoding`
        # is not established. The saving would be proportional to connected
        # clients minus one — exactly zero at one open tab. Filed as a residual.
        _comp = (zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
                 if gzip_on else None)

        # #862 §1 F3.2: the socket writes and flushes are outside the
        # delivery unit (a slow client never holds the handoff's drain).
        _outside = DELIVERY_GATE.outside

        def _write(data: bytes) -> None:
            with _outside():
                self.wfile.write(data)

        def _flush() -> None:
            with _outside():
                self.wfile.flush()

        def _emit(raw: bytes) -> None:
            if _comp is None:
                _write(raw)
            else:
                # Z_SYNC_FLUSH, not a bare compress(): zlib buffers a small
                # frame entirely, so without the flush the client receives
                # nothing at all until some later write happens to spill it.
                chunk = _comp.compress(raw) + _comp.flush(zlib.Z_SYNC_FLUSH)
                if chunk:
                    _write(chunk)
            _flush()

        def _emit_segments(segments) -> None:
            # #862 §5.11, §1 F3.2: one bounded segment at a time through the
            # same stateful compressor, flushed only at the frame's end, so
            # the decompressed bytes and the SSE framing equal `_emit`'s.
            for index, segment in enumerate(segments):
                if index:
                    delivery_checkpoint()
                if _comp is None:
                    _write(segment)
                else:
                    chunk = _comp.compress(segment)
                    if chunk:
                        _write(chunk)
            if _comp is not None:
                chunk = _comp.flush(zlib.Z_SYNC_FLUSH)
                if chunk:
                    _write(chunk)
            _flush()

        def _emit_streamed(frame: "_StreamedFrame") -> None:
            _emit_segments(frame.segments())

        # Resolve oauth_usage cfg once per SSE connection so the per-tick
        # envelope build stays free of FS reads. A config edit during the
        # connection's lifetime won't take effect until the client
        # reconnects; that's an acceptable trade-off for the hot path.
        try:
            cfg_oauth = _get_oauth_usage_config(load_config())
        except OauthUsageConfigError:
            cfg_oauth = dict(sys.modules["cctally"]._OAUTH_USAGE_DEFAULTS)

        # Conversation viewer (Plan 2, spec §5): resolve the transcript gate
        # ONCE per SSE connection. `_transcripts_visible_to_request()` reads
        # this client's `Host` header + the class-level expose flag — both
        # constant for the connection's lifetime, so no per-tick FS/header
        # reads. The SSE `update` envelope MUST carry `transcriptsEnabled`:
        # the client replaces the whole snapshot on every tick, so without it
        # the steady-state UI loses the gate (the ViewSwitcher disappears
        # ~15s after bootstrap). Mirrors `/api/data`'s per-request injection.
        transcripts_enabled = self._transcripts_visible_to_request()

        # #583 S3 §5. Normalize the privacy input BEFORE it becomes a cache
        # key: an unresolvable value is the RESTRICTIVE one. An ordinary cache
        # MISS for the `true` variant still computes `true` — that is a
        # different situation, and conflating the two either leaks transcript
        # content or breaks the gate.
        visible = bool(transcripts_enabled)
        # Only `visible` and the oauth config can differ between two
        # connections in this process today. The two process constants stay in
        # the key so a later change making either per-connection cannot
        # silently serve one client another client's payload.
        variant = (
            visible,
            _canonical_oauth_key(cfg_oauth),
            type(self).display_tz_pref_override,
            type(self).cctally_host,
        )

        q = self.hub.subscribe()
        try:
            while True:
                _request_cpu_checkpoint()
                try:
                    delivery = q.get(timeout=_SSE_KEEPALIVE_SECONDS)
                except _queue.Empty:
                    # Keep-alive. Comment lines are ignored by EventSource
                    # but stop idle-proxy timeouts. #583 S3 §6: through
                    # `_emit`, never a raw `wfile.write` — under compression a
                    # raw write here corrupts every byte after it.
                    _emit(b": keep-alive\n\n")
                    continue
                # #583 S3 §5: skip to the newest queued delivery. The queue
                # holds four and `publish` discards only one oldest, so a
                # lagging client would otherwise replay a backlog whose clocks
                # were pinned several publish periods ago. The blocking `get`
                # above keeps its own `queue.Empty` keep-alive path.
                delivery = _drain_to_newest(q, delivery)

                def _project(_key, _d=delivery, _v=visible):
                    # #862 §1 F1.1: admission from the published bound, before
                    # any envelope exists.
                    streamed = _delivery_streams(_d)
                    # #862 §1 F3.2 (Q2b): an admitted publication's frame is
                    # its template filled from this delivery's pinned clocks
                    # and the connection's settings.
                    template = (None if streamed
                                else _usable_template(
                                    _d, type(self), _d.pinned_now_utc))
                    if template is not None:
                        return _SegmentedFrame(template.chunks(
                            DeliveryContext(
                                now_utc=_d.pinned_now_utc,
                                monotonic_now=_d.pinned_monotonic,
                                oauth_usage_cfg=cfg_oauth, visible=_v),
                            prefix=b"event: update\ndata: ",
                            suffix=b"\n\n"))
                    env = snapshot_to_envelope(
                        _d.snapshot,
                        now_utc=_d.pinned_now_utc,
                        monotonic_now=_d.pinned_monotonic,
                        oauth_usage_cfg=cfg_oauth,
                        display_tz_pref_override=type(self).display_tz_pref_override,
                        runtime_bind=type(self).cctally_host,
                        # #264 S3: gate the in-envelope session `title` on the
                        # same connection-scoped predicate that drives
                        # transcriptsEnabled.
                        transcripts_visible=_v,
                        **({"lazy_sources": True} if streamed else {}),
                    )
                    # Part of the CACHED variant, not a post-projection
                    # mutation: the payload is shared across every client
                    # holding this delivery, so mutating it here would apply
                    # to all of them.
                    env["transcriptsEnabled"] = _v
                    # #862 §5.11: an envelope over the delivery admission is
                    # streamed per connection, never built whole or cached.
                    if streamed:
                        return _StreamedFrame(env)
                    return _SegmentedFrame(_segmented_body(
                        env, prefix=b"event: update\ndata: ",
                        suffix=b"\n\n"))

                # #862 §1 F3.2 (Q2a): the frame's CPU is a gated unit; its
                # socket writes leave it (`_write`).
                with DELIVERY_GATE.unit():
                    if _delivery_is_shareable(delivery.snapshot):
                        frame = delivery.encoded(variant, _project)
                    else:
                        # #583 S3 §5: this snapshot's projection is NOT a
                        # function of the snapshot plus the key —
                        # `snapshot_to_envelope` reads configuration inline
                        # and runs the real doctor gather per call — so it
                        # must not be cached and shared.
                        frame = _project(variant)
                    if isinstance(frame, _StreamedFrame):
                        _emit_streamed(frame)
                    elif isinstance(frame, _SegmentedFrame):
                        _emit_segments(frame)
                    else:
                        _emit(frame)
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, socket.timeout):
            # #279 S1 F3: a stalled send past the handler timeout raises
            # socket.timeout inside the SSE loop — treat it as a client
            # disconnect (same as the other peer-gone classes), not an error.
            # Client disconnect is normal. No-op.
            pass
        except Exception as exc:  # noqa: BLE001
            # #279 S5 F6.2 (spec §8): a genuine bug mid-stream (envelope build
            # etc.) used to kill the SSE silently via handle_error's stdlib
            # traceback. Headers are already committed — no 500 is possible; the
            # win is routing the operator signal through the _lib_log chokepoint
            # (self.log_error) + a deliberate clean close via the finally below.
            #
            # #583 S3 §6: under compression this path must add NOTHING to the
            # stream. Do not append plaintext, another gzip member, or a
            # trailer to a truncated stream; do not call `Z_FINISH` here,
            # because the stateful compressor may have advanced even though its
            # output was not fully written; and do not skip the frame and carry
            # on, for the same reason. The browser's own EventSource reconnect
            # opens a fresh response with a fresh compressor, which is the
            # correct recovery.
            self.log_error("api/events stream failed: %r", exc)
            self.close_connection = True
        finally:
            self.hub.unsubscribe(q)

    # --- /api/update* (spec §5.6, §5.6.1, §5.7) ----------------------
    # The four endpoints share the module-level singleton
    # ``_UPDATE_WORKER`` which is created in ``cmd_dashboard``. POST
    # routes pass through ``_check_origin_csrf`` (host-header parity);
    # GET routes are read-only and skip CSRF intentionally so polling
    # fallbacks survive odd Origin shapes (e.g. native browser tools).

    def _read_update_post_body(self) -> "dict | None":
        """Read + parse a small JSON body for /api/update* POSTs.

        Empty body is allowed (returns ``{}``). Non-dict / malformed →
        respond 400 and return ``None`` so the caller short-circuits.
        Body is capped at 4 KB — same envelope as /api/settings.
        """
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > 4096:
            self._respond_json(400, {"error": "body too large (<=4 KB)"})
            return None
        if length == 0:
            return {}
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._respond_json(400, {"error": "malformed json"})
            return None
        if not isinstance(payload, dict):
            self._respond_json(400, {"error": "expected JSON object"})
            return None
        return payload

    def _handle_post_update(self) -> None:
        """POST /api/update — kick off an in-process update.

        Body: ``{}``. A legacy ``{"version": "X.Y.Z"}`` from an already-open
        beta dashboard is accepted but treated as an auto-target hint, never
        as an explicit user pin; the worker resolves the selected channel
        afresh. CSRF-gated. Returns
        202 + ``{"run_id": ...}`` on accept; 409 + ``{"run_id_in_progress": ...}``
        when another run is already in progress; 503 + ``{"error": ...}`` while
        the install watcher holds the automatic-restart claim (#868), which
        the unchanged client shows as a failed start.
        """
        if not self._check_origin_csrf():
            return
        payload = self._read_update_post_body()
        if payload is None:
            return
        worker = sys.modules["cctally"]._UPDATE_WORKER
        if worker is None:
            self._respond_json(
                500, {"error": "update worker not initialized"}
            )
            return
        version = payload.get("version") if isinstance(payload, dict) else None
        if version is not None and not isinstance(version, str):
            self._respond_json(
                400, {"error": "version must be a string"}
            )
            return
        # The dashboard has no explicit-version input. Older clients sent the
        # cached beta target here; trusting it as a pin recreates #342 whenever
        # the registry advances while the modal is open.
        try:
            accepted, run_id = worker.start(None)
        except sys.modules["cctally"].AutomaticRestartInProgress as exc:
            self._respond_json(503, {"error": str(exc)})
            return
        if accepted:
            self._respond_json(202, {"run_id": run_id})
        else:
            self._respond_json(409, {"run_id_in_progress": run_id})

    def _handle_post_update_dismiss(self) -> None:
        """POST /api/update/dismiss — record a skip / remind-later.

        Body: ``{"action": "skip"|"remind", "version"?: "X.Y.Z", "days"?: int}``.
        CSRF-gated. Mutates ``update-suppress.json`` via the same
        ``_do_update_skip`` / ``_do_update_remind_later`` helpers the
        CLI uses, so the on-disk shape stays single-source-of-truth.
        Returns 204 on success, 400 on invalid action / shape.
        """
        if not self._check_origin_csrf():
            return
        payload = self._read_update_post_body()
        if payload is None:
            return
        action = payload.get("action")
        # Suppress stdout/stderr from _do_update_skip /
        # _do_update_remind_later so their CLI-style "Skipped …" /
        # "Will remind …" prints don't pollute the dashboard server's
        # log stream. The HTTP response is the user-facing surface.
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            if action == "skip":
                ver = payload.get("version")
                if ver is None or ver == "":
                    rc = _do_update_skip(sys.modules["cctally"].SKIP_USE_STATE_LATEST)
                elif not isinstance(ver, str):
                    self._respond_json(
                        400, {"error": "version must be a string"}
                    )
                    return
                else:
                    rc = _do_update_skip(ver)
            elif action == "remind":
                days_raw = payload.get("days", 7)
                try:
                    days = int(days_raw)
                except (TypeError, ValueError):
                    self._respond_json(
                        400, {"error": "days must be an integer"}
                    )
                    return
                rc = _do_update_remind_later(days)
            else:
                self._respond_json(
                    400,
                    {
                        "error": (
                            "action must be 'skip' or 'remind'"
                        )
                    },
                )
                return
        if rc != 0:
            # Helper printed an explanation to stderr (now swallowed).
            # Map to a generic 400; UI's polling status will show the
            # latest state. Future surface improvement: have the
            # helpers return a structured error so we can echo the
            # specific reason ("no version in cache to skip") here.
            self._respond_json(400, {"error": "dismiss failed"})
            return
        self.send_response(204)
        self.end_headers()

    def _handle_post_pricing_dismiss(self) -> None:
        """POST /api/pricing/dismiss — the user has read the notice that new
        model prices are in use (#1185).

        Body: ``{"revision": "<claudeCodex>/<antigravity>"}``, the one that was
        shown. CSRF-gated. 204, or 409 when that notice is not pending, so an
        old tab cannot dismiss a newer one."""
        if not self._check_origin_csrf():
            return
        payload = self._read_update_post_body()
        if payload is None:
            return
        revision = payload.get("revision")
        if not isinstance(revision, str):
            self._respond_json(400, {"error": "revision must be a string"})
            return
        try:
            dismissed = _cctally()._cctally_pricing_pack.dismiss_notice(revision)
        except OSError:
            self._respond_json(500, {"error": "could not save the dismissal"})
            return
        if not dismissed:
            self._respond_json(409, {"error": "this notice is not shown any more"})
            return
        # Other open tabs drop it now. A build that holds the lock publishes
        # by itself, and the next tick reads the file again.
        cls = type(self)
        if cls.sync_lock.acquire(timeout=0.5):
            try:
                held = dict(cls.snapshot_ref.get().envelope_precompute or {})
                if held.pop("pricing_notice", None) is not None:
                    cls.hub.publish(cls.snapshot_ref.replace_fields(
                        envelope_precompute=held))
            finally:
                cls.sync_lock.release()
        self.send_response(204)
        self.end_headers()

    def _handle_get_update_status(self) -> None:
        """GET /api/update/status — return state + suppress + worker status.

        Polling-fallback friendly so a browser that missed the SSE
        execvp event can detect "no run in progress" and re-render the
        idle modal state. ``state`` and ``suppress`` come from the
        canonical helpers so the on-disk shape is single-source-of-truth.
        """
        try:
            state = _load_update_state()
        except sys.modules["cctally"].UpdateError as e:
            state = {"_error": str(e)[:200]}
        try:
            suppress = _load_update_suppress()
        except sys.modules["cctally"].UpdateError as e:
            suppress = {"_error": str(e)[:200]}
        _w = sys.modules["cctally"]._UPDATE_WORKER
        worker_status = (
            _w.status() if _w is not None
            else {"current_run_id": None}
        )
        # Beta-channel (spec 2026-07-21 §3): carry the configured release
        # channel (from config, not cached state) so the badge/modal keep the
        # `(beta)` marker + exact-version command after an execvp refresh, when
        # the client polls /api/update/status instead of the SSE envelope.
        try:
            _c = _cctally()
            configured_channel = _c.resolve_update_channel(_c.load_config())
        except Exception:
            configured_channel = "stable"
        body = {
            "state": state,
            "suppress": suppress,
            "configured_channel": configured_channel,
            **worker_status,
        }
        self._respond_json(200, body)

    def _handle_get_update_stream(self, path: str) -> None:
        """GET /api/update/stream/<run_id> — SSE event stream.

        Yields events from ``UpdateWorker.stream(run_id)``. Closes on
        the worker's terminal events (``execvp`` / ``error_event`` /
        ``done``). 404 when the worker is uninitialized; the worker's
        own generator returns immediately on unknown run_id, so the
        connection closes cleanly.
        """
        worker = sys.modules["cctally"]._UPDATE_WORKER
        if worker is None:
            self.send_error(404, "update worker not initialized")
            return
        run_id = path.rsplit("/", 1)[-1]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            for ev in worker.stream(run_id):
                ev_type = ev.get("type", "message")
                ev_data = encode_dashboard_json(
                    {k: v for k, v in ev.items() if k != "type"},
                    ensure_ascii=False,
                )
                msg = f"event: {ev_type}\ndata: {ev_data}\n\n"
                self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, socket.timeout):
            # #279 S1 F3: a stalled send past the handler timeout raises
            # socket.timeout inside the SSE loop — treat it as a client
            # disconnect (same as the other peer-gone classes), not an error.
            # Browser disconnected mid-stream. The worker keeps
            # running; subsequent reconnects can poll /api/update/status.
            pass




# === cmd_dashboard (dashboard subcommand entry point) =====================
# Pre-extract location: bin/cctally L21478.

#: How often a dashboard checks a data folder that another disk can hold.
_DATA_DIR_WATCH_S = 5.0
#: How long its ordinary shutdown may take once that folder is gone.
_DATA_DIR_LOSS_EXIT_S = 10.0


class _DataDirLoss:
    """The end of a dashboard whose data folder is gone or was replaced (#1001
    §4.4). The first report prints the reason and wakes the main wait, which
    then shuts down in order. A shutdown that is still blocked on the lost disk
    ends by direct exit."""

    def __init__(self):
        self._lock = threading.Lock()
        self._read_fd, self._write_fd = os.pipe()
        self.reported = False

    def fileno(self) -> int:
        return self._read_fd

    def report(self) -> None:
        with self._lock:
            if self.reported or self._write_fd is None:
                return
            self.reported = True
            os.write(self._write_fd, b"x")
        # First: the text looks at the lost disk, which can block too.
        threading.Thread(target=self._exit_when_blocked, daemon=True,
                         name="dashboard-data-dir-exit").start()
        eprint(_lib_data_dir.lost_text())
        _stop_install_watch()

    @staticmethod
    def _exit_when_blocked() -> None:
        time.sleep(_DATA_DIR_LOSS_EXIT_S)
        with contextlib.suppress(Exception):
            sys.stderr.flush()
        os._exit(3)

    def close(self) -> None:
        global _DATA_DIR_LOSS
        _DATA_DIR_LOSS = None
        with self._lock:
            fds = (self._read_fd, self._write_fd)
            self._read_fd = self._write_fd = None
        for fd in fds:
            if fd is not None:
                os.close(fd)


#: The running dashboard's, set by `cmd_dashboard`.
_DATA_DIR_LOSS: "_DataDirLoss | None" = None


def _data_dir_usable() -> bool:
    """Whether an owner thread may start its next cycle (#1001 §4.4)."""
    if _lib_data_dir.still_admitted():
        return True
    loss = _DATA_DIR_LOSS
    if loss is not None:
        loss.report()
    return False


def _start_data_dir_watch(stop, on_lost) -> "threading.Thread | None":
    """Call ``on_lost`` once the data folder fails two checks in a row (#1001
    §4.4). Only a folder that the default path links to can leave with a disk,
    so an ordinary one starts no thread."""
    state = _cctally_core.data_dir_location(scan=False).state
    if state not in ("link", "recorded"):
        return None

    def watch() -> None:
        failures = 0
        while failures < 2:
            if stop.wait(_DATA_DIR_WATCH_S):
                return
            failures = 0 if _lib_data_dir.still_admitted() else failures + 1
        on_lost()

    thread = threading.Thread(target=watch, daemon=True,
                              name="dashboard-data-dir-watch")
    thread.start()
    return thread


def _dashboard_wait_for_signal(
    signals,
    *,
    on_signal=None,
    timeout=None,
):
    """Block the calling (main) thread until one of ``signals`` is delivered.

    The wait is driven by a self-pipe wakeup fd (``signal.set_wakeup_fd``)
    rather than a ``threading.Event``: CPython's C-level signal trampoline
    writes the signum to the pipe on EVERY delivery, *before* (and
    independent of) the Python-level handler running, so the ``select``
    below unblocks on the very first signal. This eliminates the lost-wakeup
    that races ``threading.Event.wait()`` — a single SIGTERM that arrives as
    the main thread enters the wait is dropped ~0.04-0.07% of the time,
    never waking an Event-based loop, and recovery needs a *second* signal
    (issue #154; surfaced during #153 triage). A timed-poll
    (``while not stop.wait(0.5)``) does NOT fix it: on the miss the flag is
    never set, so it polls forever — the pipe buffer is the fix, not the
    timeout.

    ``on_signal`` (optional) is invoked from the Python-level handler on each
    delivery — a belt-and-suspenders secondary signal for callers that still
    want one; the wakeup does NOT depend on it running. ``timeout`` is
    ``None`` (block forever) in production; tests pass a finite bound so a
    regressed mechanism fails loudly instead of hanging.

    Returns ``True`` if woken by a signal, or by the loss of the data folder
    (`_DataDirLoss`), ``False`` if ``timeout`` elapsed.
    MUST be called from the main thread (``set_wakeup_fd`` / ``signal.signal``
    both require it). Restores the prior signal dispositions and wakeup fd on
    return, so it is safe to call repeatedly and inside a test process.
    """
    import os
    import selectors
    import signal

    prev_handlers = {sig: signal.getsignal(sig) for sig in signals}
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)
    # Arm the wakeup fd BEFORE installing the Python handlers: by the time a
    # handler can fire, the C trampoline already has a pipe to write to, so a
    # signal racing the setup can't slip through a gap and be lost. (A signal
    # before this point still hits the prior disposition — pre-existing, not
    # our shutdown wait.)
    prev_wakeup_fd = signal.set_wakeup_fd(write_fd)

    def _handler(signum, frame):
        if on_signal is not None:
            on_signal()

    sel = selectors.DefaultSelector()
    sel.register(read_fd, selectors.EVENT_READ)
    if _DATA_DIR_LOSS is not None:
        sel.register(_DATA_DIR_LOSS, selectors.EVENT_READ)
    try:
        for sig in signals:
            signal.signal(sig, _handler)
        woke = bool(sel.select(timeout))
        if woke:
            # Drain the wakeup byte(s); the pipe is non-blocking so an empty
            # read raises BlockingIOError rather than blocking.
            try:
                os.read(read_fd, 4096)
            except BlockingIOError:
                pass
        return woke
    finally:
        # Order matters: restore the wakeup fd before closing write_fd so the
        # signal machinery never points at a closed descriptor.
        signal.set_wakeup_fd(prev_wakeup_fd)
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        sel.close()
        os.close(read_fd)
        os.close(write_fd)


def _dashboard_initial_snapshot(args, *, pinned_now, display_tz_pref_override):
    """Build the first paint with one post-query stats heal/reopen at most.

    #1199 §4.3: a first build stats.db refused, before or after the heal,
    binds a loading frame that says so; the sync thread's first tick, or a
    frozen dashboard's settle loop, replaces it."""

    c = _cctally()
    tui = c._cctally_tui
    try:
        try:
            return _dashboard_initial_snapshot_once(
                args,
                pinned_now=pinned_now,
                display_tz_pref_override=display_tz_pref_override,
                stats_heal_attempted=False,
            )
        except c.StatsRebuildDeferred as exc:
            return _dashboard_stats_deferred_snapshot(
                args,
                pinned_now=pinned_now,
                exc=exc,
            )
        except tui._StatsSnapshotCorruption as fault:
            # The once-builder's finally has closed the cheap-seed stats handle.
            #
            # #496 S3 §6: this call is made from INSIDE an `except` handler, so
            # a `BaseException` raised by the heal would escape past the
            # sibling `except` above and fail dashboard startup instead of
            # hydrating it. The shared deferral base is therefore caught AT
            # the heal-call boundary, and the correctly typed degraded frame
            # is built directly.
            try:
                tui._tui_heal_post_query_stats(fault.cause)
            except c.StatsRebuildDeferred as deferred:
                return _dashboard_stats_deferred_snapshot(
                    args,
                    pinned_now=pinned_now,
                    exc=deferred,
                )
            return _dashboard_initial_snapshot_once(
                args,
                pinned_now=pinned_now,
                display_tz_pref_override=display_tz_pref_override,
                stats_heal_attempted=True,
            )
    except tui._TuiStoreRefusalPending as pending:
        return _dashboard_stats_deferred_snapshot(
            args,
            pinned_now=pinned_now,
            exc=pending,
            attribution=next(failure for failure in pending.failures
                             if failure.leg == "stats-read"),
        )


def _dashboard_stats_deferred_snapshot(args, *, pinned_now, exc,
                                       attribution=None):
    """Bind promptly with a typed degraded frame while a rebuild runs detached.

    Serves both deferral classes and keeps them distinct: a wrong EPOCH is a
    readable index, while a deferred corruption heal is an index that could not
    be read, and the attribution must say which (#496 S3 §6). ``attribution``
    is the one of a first build that ended on a refused stats.db read (#1199),
    which is no deferral; ``exc`` then carries that refusal's text.
    """

    import time as _time

    c = _cctally()
    tui = c._cctally_tui
    now_utc = pinned_now or dt.datetime.now(dt.timezone.utc)
    if attribution is None:
        attribution = tui._tui_deferral_attribution(exc)
    errors = [f"{attribution.leg}: {exc}"]
    unread = (tui.PANEL_READ_IDS
              if attribution.deferral_outcome == "failed" else ())
    envelope_precompute = None
    try:
        envelope_precompute = tui._tui_precompute_envelope_config(load_config())
    except Exception as precompute_exc:  # noqa: BLE001 — bind must continue
        errors.append(f"envelope-precompute: {precompute_exc}")
    # The real doctor shallow gather opens stats repeatedly. Once the detached
    # worker owns maintenance-exclusive, doing that before HTTP bind reintroduces
    # the exact multi-second startup stall this path exists to remove. Supply a
    # schema-valid, privacy-safe warning block; the first successful background
    # snapshot replaces it with a real doctor payload. #997 D10: the block still
    # carries the rebuild-worker aggregate, from the worker snapshots alone
    # (lock-free, never opens stats), so the chip names the running or dead
    # rebuild from the first frame.
    doctor_payload = tui._deferred_doctor_placeholder(now_utc)
    doctor_payload["rebuild_worker"] = tui._tui_rebuild_worker_value(now_utc)
    replacements = {
        # #583 S2 §6.1: this frame is degraded by construction — it carries a
        # `stats-open` error and no successful build ran, so it must not stamp
        # a fresh success. There is no earlier success to preserve either.
        "last_sync_at": None,
        "last_sync_error": "; ".join(errors),
        "sync_failures": (attribution,),
        "doctor_payload": doctor_payload,
        "envelope_precompute": envelope_precompute,
        # #932 §4.2: hydrating in BOTH modes. A frozen dashboard's settle loop
        # (`_frozen_deferral_settle_loop`) replaces this frame once recovery
        # permits a build, so it must read as loading, never as "restart the
        # dashboard".
        "hydrating": True,
        # #1179: with no worker admitted, nothing is about to load.
        "panel_read_failures": unread,
        "source_bundle": tui._tui_hydrating_source_bundle(unread),
    }
    return dataclasses.replace(tui._tui_empty_snapshot(now_utc), **replacements)


def _dashboard_initial_snapshot_once(
    args,
    *,
    pinned_now,
    display_tz_pref_override,
    stats_heal_attempted,
):
    """#278 Theme A (A1): build the dashboard's first snapshot as a CHEAP
    partial on a normal launch so the HTTP port binds in ~110ms instead of
    waiting on the ~2.2s full aggregation. #179 already deferred the *ingest*
    half of cold start (the background ``_DashboardSyncThread`` owns
    ``sync_cache``); this defers the *aggregation* half too.

    Normal launch (``not args.no_sync``): populate only the two sub-ms headline
    panels — ``current_week`` + ``forecast`` — plus the real doctor +
    envelope-config precompute, and set ``hydrating=True``; every heavy panel
    stays at its empty default. The background thread's first tick runs the
    full cold build + SSE-publish, and the client hydrates the heavy panels
    from that frame. Built via the INDIVIDUAL builder helpers, NOT
    ``_tui_build_snapshot`` — so it never calls ``store_dispatch_state`` and
    never poisons the idle memo / accelerator caches (§1.1): the dispatch memo
    stays empty, so the first background tick sees ``prior_key=None`` →
    non-idle → a full cold build, and idle-reuse can never serve the partial.
    ``_tui_build_current_week`` / ``_tui_build_forecast_view`` touch no
    process-local cache state with their default args (Codex P3), so the seed
    leaves every accelerator pristine.

    ``--no-sync`` (§1.2): there is no background thread to fill the partial in,
    so the cheap seed would become the PERMANENT state (heavy panels never
    populate). Keep the full pre-bind build (``hydrating=False``) — a ~2s bind
    in niche frozen-data mode is acceptable since nothing hydrates later.

    §1.3: ``snapshot_to_envelope`` runs the REAL doctor inline PER CONNECTION
    when ``doctor_payload is None`` and KeyErrors on an ``envelope_precompute``
    missing ``"config"`` / the update fields, so a None-doctor seed would be
    WRONG (worse: every SSE client's first serialization would re-run doctor).
    The seed therefore runs BOTH precomputes for real (~110ms total). ``getattr``
    so minimal test ``args`` namespaces (no ``host`` / ``no_sync``) still build.
    """
    c = _cctally()
    tui = c._cctally_tui
    if getattr(args, "no_sync", False):
        # Route _tui_build_snapshot through the cctally module (its re-export)
        # so ``monkeypatch.setitem(ns, "_tui_build_snapshot", spy)`` in tests
        # propagates — identical to the pre-change call form.
        # #862 §5.5 amendment 5a: this is the frozen dashboard's only build
        # (no next tick), so an expired cut-handle pin falls back to the
        # cache-only cold initialization instead of keeping an unavailable
        # provider for a tick that never comes.
        with tui._tui_single_build():
            snapshot = tui._tui_build_without_next_tick(
                lambda: c._tui_build_snapshot(
                    now_utc=pinned_now, skip_sync=True,
                    display_tz_pref_override=display_tz_pref_override,
                    precompute_envelope=True,
                    runtime_bind=getattr(args, "host", None),
                ))
        # Frozen mode has no background publisher, so this initial full build
        # is also its only retained snapshot. Submit it explicitly to the same
        # asynchronous owner verifier used by ordinary publisher ticks.
        c._load_sibling(
            "_lib_snapshot_cache").enforce_snapshot_accelerator_bounds(
                data_version="dashboard-no-sync-initial")
        return snapshot

    import time as _time
    now_utc = pinned_now or dt.datetime.now(dt.timezone.utc)
    runtime_bind = getattr(args, "host", None)
    base = tui._tui_empty_snapshot(now_utc)
    errors: list[str] = []
    sync_failures: list[tui.SyncFailureAttribution] = []
    cw = None
    fc = None
    fc_view = None
    conn = None
    try:
        conn = open_db()
    except c._cctally_db.StatsDbBusyError as exc:
        raise tui._tui_stats_read_pending(exc) from exc
    except Exception as exc:  # noqa: BLE001 — retry-open must not block bind
        if (
            not stats_heal_attempted
            or not c._is_sqlite_corruption_error(exc)
        ):
            raise
        errors.append(f"stats-open: {exc}")
        sync_failures.append(
            tui.SyncFailureAttribution(
                leg="stats-open",
                database="stats",
                corruption=True,
            )
        )
    if conn is not None:
        def capture_failure(leg, exc):
            # #1199 §4.3: a writer that took its lock after the open ends the
            # seed as one met by the open does.
            pending = tui._tui_stats_lock_pending(conn, exc)
            if pending is not None:
                raise pending from exc
            tui._tui_capture_sync_failure(
                conn, errors, sync_failures, leg=leg,
                database="stats_or_cache", exc=exc,
                stats_heal_attempted=stats_heal_attempted)

        try:
            reading_errors: list[Exception] = []
            try:
                cw = tui._tui_build_current_week(
                    conn, now_utc, skip_sync=True,
                    reading_errors=reading_errors)
            except Exception as exc:  # noqa: BLE001 — never block the bind
                capture_failure("current-week", exc)
            # #1018 twin review F1: a failed confirming-reading lookup keeps
            # the card and is recorded like its other reads.
            for exc in reading_errors:
                capture_failure("current-week-reading", exc)
            try:
                fc_view = tui._tui_build_forecast_view(
                    conn, now_utc, skip_sync=True
                )
                fc = fc_view.output if fc_view is not None else None
            except Exception as exc:  # noqa: BLE001
                capture_failure("forecast", exc)
        finally:
            conn.close()
    # §1.3: run BOTH precomputes for real so the envelope serializes cleanly
    # without the per-connection inline-doctor fork or the config/update KeyErrors.
    doctor_payload = None
    envelope_precompute = None
    try:
        envelope_precompute = tui._tui_precompute_envelope_config(load_config())
    except Exception as exc:  # noqa: BLE001
        errors.append(f"envelope-precompute: {exc}")
    try:
        doctor_payload = tui._tui_precompute_doctor_payload(now_utc, runtime_bind)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"doctor-precompute: {exc}")
    return dataclasses.replace(
        base,
        current_week=cw,
        forecast=fc,
        forecast_view=fc_view,
        # #583 S2 §6.1: a build that failed does not stamp a success. This is
        # the FIRST build, so a failure retains None rather than becoming
        # freshly successful — there is no earlier success to preserve.
        last_sync_at=(None if errors else _time.monotonic()),
        last_sync_error=("; ".join(errors) if errors else None),
        sync_failures=tuple(sync_failures),
        doctor_payload=doctor_payload,
        envelope_precompute=envelope_precompute,
        hydrating=True,
        source_bundle=tui._tui_hydrating_source_bundle(),
    )


_DASHBOARD_QA_STATES = frozenset({
    "hydrating", "failed", "forensics-degraded",
})


def _dashboard_qa_state_from_env() -> str | None:
    """Resolve the explicit, test-only Cache Report server state.

    The master switch is intentionally separate from the requested state so a
    stray environment variable cannot alter a normal dashboard. These states
    transform a real server snapshot after its production builders run; they
    never replace endpoint payloads in the browser and never affect CLI data.
    """
    requested = os.environ.get("CCTALLY_DASHBOARD_QA_STATE", "").strip()
    if (
        not requested
        or os.environ.get("CCTALLY_DASHBOARD_QA") != "1"
        or not _cctally()._is_dev_checkout()
    ):
        return None
    if requested not in _DASHBOARD_QA_STATES:
        raise ValueError(
            "CCTALLY_DASHBOARD_QA_STATE must be one of: "
            + ", ".join(sorted(_DASHBOARD_QA_STATES))
        )
    return requested


def _dashboard_apply_qa_state(snapshot, state: str | None):
    """Apply one guarded QA state to a real dashboard snapshot."""
    if state is None:
        return snapshot
    if state not in _DASHBOARD_QA_STATES:
        raise ValueError("unsupported dashboard QA state")
    tui = _cctally()._cctally_tui
    if state == "hydrating":
        return dataclasses.replace(
            snapshot,
            hydrating=True,
            cache_report=None,
            source_bundle=tui._tui_hydrating_source_bundle(),
        )
    bundle = getattr(snapshot, "source_bundle", None)
    if bundle is None:
        raise ValueError("dashboard QA state requires a built source bundle")

    physical = {}
    for source in ("claude", "codex"):
        current = bundle.sources[source]
        capabilities = dict(current.capabilities)
        capabilities["forensics"] = tui.CapabilityRecord(
            "unavailable", f"qa-{state}",
        )
        warning = tui.SourceDashboardWarning(
            f"qa_{state.replace('-', '_')}",
            (
                "Cache forensics are degraded for deterministic QA."
                if state == "forensics-degraded"
                else "Cache forensics failed for deterministic QA."
            ),
            "forensics",
        )
        if state == "forensics-degraded":
            physical[source] = dataclasses.replace(
                current,
                availability="partial",
                warnings=tuple(current.warnings) + (warning,),
                capabilities=capabilities,
                data_version=f"{current.data_version}:qa-degraded",
            )
        else:
            physical[source] = dataclasses.replace(
                current,
                availability="unavailable",
                freshness="stale",
                warnings=(warning,),
                capabilities=capabilities,
                data=None,
                last_success_at=None,
                domain_freshness={
                    "hero": "stale", "quota": "stale", "sessions": "stale",
                },
                data_version=f"{current.data_version}:qa-failed",
            )
    physical["antigravity"] = bundle.sources["antigravity"]
    physical["all"] = tui.compose_all_sources(
        physical["claude"], physical["codex"], physical["antigravity"],
    )
    return dataclasses.replace(
        snapshot,
        hydrating=False,
        cache_report=(
            None if state == "failed" else getattr(snapshot, "cache_report", None)
        ),
        source_bundle=dataclasses.replace(bundle, sources=physical),
    )


#: Process-global registrations a `cmd_dashboard` run made, undone when it
#: returns or raises (#787 / #861). `_cctally_core` is never reloaded, so an
#: owner-attention callback left behind by a run that stopped before its
#: shutdown region would outlive it: a later reader meeting a behind store
#: would wake a schema writer through that run's namespace.
_CMD_DASHBOARD_CLEANUPS: list = []


def _undo_dashboard_registrations_on_exit(fn):
    """Run every cleanup `fn` registered in `_CMD_DASHBOARD_CLEANUPS`, newest
    first, however it exits. Each cleanup is idempotent and best-effort."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        mark = len(_CMD_DASHBOARD_CLEANUPS)
        try:
            return fn(*args, **kwargs)
        finally:
            while len(_CMD_DASHBOARD_CLEANUPS) > mark:
                cleanup = _CMD_DASHBOARD_CLEANUPS.pop()
                try:
                    cleanup()
                except Exception:  # noqa: BLE001 — finish every cleanup
                    pass
    return wrapper


@_undo_dashboard_registrations_on_exit
def cmd_dashboard(args: argparse.Namespace) -> int:
    """Launch the live web dashboard."""
    import signal as _signal
    import threading
    import time as _time
    import webbrowser as _wb

    # #268 M6.1: arm the SIGUSR1 all-thread traceback dump so any future spin is
    # self-diagnosing (`kill -USR1 <pid>`) without root py-spy. No-op where
    # SIGUSR1 is unavailable (Windows).
    _register_faulthandler_sigusr1()

    # #1001 §4.4: before any thread that can find the data folder gone.
    global _DATA_DIR_LOSS
    data_dir_loss = _DATA_DIR_LOSS = _DataDirLoss()
    data_dir_watch_stop = threading.Event()
    _CMD_DASHBOARD_CLEANUPS.append(data_dir_loss.close)
    _CMD_DASHBOARD_CLEANUPS.append(data_dir_watch_stop.set)
    _start_data_dir_watch(data_dir_watch_stop, data_dir_loss.report)

    # #496 S5b §4.7: a long-lived server, and the surface on which a gated
    # quota projection is most visible, so it may resume that recovery. One
    # attempt per throttle interval — see
    # `_cctally_journal._PROJECTION_RECONCILE_RETRY_SECONDS`.
    _cctally_core.enable_quota_projection_reconciliation()

    # Spec §5.7: capture the un-mutated argv + PATH-resolved entrypoint
    # at boot. ``_resolve_execvp_target`` derives the in-place restart
    # from them: an npm install execs Python directly on its own
    # ``bin/cctally`` (no added Node process, #868), and a brew install
    # re-enters the symlink into the newly linked keg. Module-level
    # globals live in cctally; we write them via the module-proxy so
    # ``UpdateWorker`` and the install watch (in _cctally_update) read the
    # right values via ``cctally.X`` at call time.
    _c_boot = _cctally()
    _c_boot.ORIGINAL_SYS_ARGV = list(sys.argv)
    _c_boot.ORIGINAL_ENTRYPOINT = shutil.which("cctally")
    _c_boot._UPDATE_WORKER = UpdateWorker()
    # #868: captured before any thread starts; the install watch compares every
    # later poll against what this process booted from.
    _install_boot = capture_install_boot_state()
    _c_boot._cctally_pricing_pack.note_dashboard_start()

    # Load config for the bind-host + expose-transcripts resolution below. (#217
    # S1 / U7b: dropped the dead ``args._resolved_tz = resolve_display_tz(...)``
    # write — nothing in the dashboard ever read it back; the envelope display
    # block it was speculatively staged for was never wired. Each report
    # subcommand resolves + reads its own ``args._resolved_tz`` independently.)
    config = load_config()

    # Resolve bind host: --host flag > config.dashboard.bind > argparse default.
    # `--host` defaults to None (Task 2) so we can distinguish "user explicitly
    # passed --host" from "user did not pass --host".
    if args.host is not None:
        resolved_bind_stored = args.host  # explicit flag — pass through verbatim
    else:
        dashboard_block = config.get("dashboard")
        if not isinstance(dashboard_block, dict):
            dashboard_block = {}
        stored = dashboard_block.get("bind") or "loopback"
        try:
            stored = _validate_dashboard_bind_value(stored)
        except ValueError:
            # Hand-edited junk: warn + fall back to loopback default. Same
            # posture as load_config()'s warn-once-and-fall-back on
            # JSONDecodeError. Loopback is the safe default — opt in to LAN
            # via `dashboard.bind = lan` or `--host 0.0.0.0`.
            eprint("warning: invalid dashboard.bind in config; using 'loopback'")
            stored = "loopback"
        resolved_bind_stored = stored
    args.host = _resolve_dashboard_bind_for_runtime(resolved_bind_stored)
    lan_auth_enabled = bool(
        _config_known_value(config, "dashboard.lan_auth")
    )
    api_token = _dashboard_lan_auth_token(args.host, lan_auth_enabled)

    # F3: capture the canonical tz token from `--tz` (NOT the ZoneInfo
    # — the override needs to flow through `load_config()`-style readers
    # as if it were `config["display"]["tz"]`). When `--tz` is unset, no
    # override applies and persisted config wins. Canonicalized via
    # normalize_display_tz_value so all readers see the same shape.
    raw_flag = getattr(args, "tz", None)
    if raw_flag is not None and str(raw_flag).strip() != "":
        try:
            display_tz_pref_override = normalize_display_tz_value(raw_flag)
        except ValueError:
            # argparse already validates via _argparse_tz, but defend in
            # depth in case a future caller bypasses argparse.
            display_tz_pref_override = None
    else:
        display_tz_pref_override = None

    # Fail fast if static assets are missing — symlinked-from-~/.local/bin
    # installs require the checked-out repo to stay in place.
    if not (STATIC_DIR / "dashboard.html").exists():
        print(
            f"dashboard: static assets not found at {STATIC_DIR}. "
            "Ensure the repo is checked out and symlinks point at it.",
            file=sys.stderr,
        )
        return 1

    # Honor CCTALLY_AS_OF for fixture-driven testing — same hook the TUI,
    # weekly, project, forecast subcommands already respect.
    pinned_now = _command_as_of() if os.environ.get("CCTALLY_AS_OF") else None

    # #179: build the initial snapshot WITHOUT the heavy sync so the HTTP port
    # binds promptly even on a heavy-history instance. The background
    # _DashboardSyncThread (started below, before the bind) owns the first full
    # sync_cache — including any pending conversation-enrichment reingest — and
    # SSE-pushes the populated snapshot on completion.
    # Self-heal removed-worktree orphans BEFORE building the first snapshot so
    # the initial render already excludes stale sessions from a deleted
    # worktree (rather than showing them until the first periodic tick).
    # Gated off under --no-sync (a frozen dashboard mutates nothing).
    # #780: arm the reader's writer wake-up before any route can serve, then
    # advance the schema once. Both run in EVERY mode, including --no-sync.
    _cctally_cache_module = _cctally()._load_sibling("_cctally_cache")
    _prior_schema_wake_hook = _cctally_cache_module.SCHEMA_WAKE_HOOK
    _cctally_cache_module.SCHEMA_WAKE_HOOK = _wake_schema_writer

    def _restore_schema_wake_hook():
        if _cctally_cache_module.SCHEMA_WAKE_HOOK is _wake_schema_writer:
            _cctally_cache_module.SCHEMA_WAKE_HOOK = _prior_schema_wake_hook
    _CMD_DASHBOARD_CLEANUPS.append(_restore_schema_wake_hook)
    # #787 / #861 spec 5.5: owner attention. A query that meets a state an
    # owner resolves notifies; this process's owners act on it. Set before any
    # route can serve; unregistered at shutdown.
    global _SCHEMA_WAKE_RUN_DERIVATIONS, _OWNER_ATTENTION_NO_SYNC
    global _SCHEMA_WAKE_DERIVATIONS_CHILD
    # #1157 spec §3.2: no dashboard thread derives, in either mode; a
    # sync-mode wake admits the derivations-only child instead.
    _SCHEMA_WAKE_RUN_DERIVATIONS = False
    _SCHEMA_WAKE_DERIVATIONS_CHILD = not bool(args.no_sync)
    _OWNER_ATTENTION_NO_SYNC = bool(args.no_sync)
    _OWNER_ATTENTION_EVENT.clear()
    unregister_owner_attention = _cctally_core.register_owner_attention(
        _dashboard_owner_attention)
    _CMD_DASHBOARD_CLEANUPS.append(unregister_owner_attention)
    # #862 §1 F2.4(d): before any startup work can request a Codex
    # maintenance child; a `--no-sync` dashboard syncs nothing and has no
    # sync thread to release it.
    maintenance_release = (None if args.no_sync
                           else _StartupMaintenanceRelease())
    if maintenance_release is not None:
        _CMD_DASHBOARD_CLEANUPS.append(maintenance_release.close)
    # #769 S6 / #802: set the PROCESS-level derivation policy before the first
    # open, so the read-route fallback and the live-tail opener inherit it.
    # A startup-only flag would freeze nothing, because both of those reach the
    # same full opener from a request thread and would consume the marker.
    #
    # #1157 spec §3.2: suppressed in BOTH modes. In sync mode the derivations
    # run only in an authorized bulk child (the conversation pass treats owed
    # derivations as bulk; the schema writer admits a derivations-only child);
    # the startup open follows the policy (``run_derivations=None``).
    _prior_derivations_suppressed = (
        _cctally_cache_module.conversation_derivations_suppressed())
    _cctally_cache_module.set_conversation_derivations_suppressed(True)
    _CMD_DASHBOARD_CLEANUPS.append(
        lambda: _cctally_cache_module.set_conversation_derivations_suppressed(
            _prior_derivations_suppressed))
    _dashboard_startup_schema_migration(run_derivations=None)
    # #868: in EVERY mode, because `--no-sync` disables both sync threads and a
    # long-lived read-only dashboard is still left behind by an install.
    _start_install_watch(_install_boot)
    _heal = _dashboard_self_heal_orphans(skip_sync=bool(args.no_sync))
    if _heal is not None and _heal.pruned_files:
        print(f"dashboard: pruned {_heal.pruned_files} orphaned cache file(s) "
              f"from removed sessions on startup", flush=True)
    if _heal is not None and _heal.prune_refused:
        # #729: on stdout beside the pruned-files line, because the operator
        # reading the startup banner is the one who can act on it. The heal
        # helper has already armed the backfill and dropped the certificate.
        print(f"dashboard: the conversation rollup re-derive was refused for "
              f"{_heal.prune_refused_files} pruned file(s) — "
              f"{pricing_refusal_cause_phrase(_heal.prune_refused_state)}",
              flush=True)

    # #709: background retained-size verifiers own fail-closed completion.
    # Bind both owners to the same publisher lock before the initial build so
    # --no-sync cannot strand an over-cap/error result waiting for a next tick.
    sync_lock = threading.Lock()
    source_memory_module = _cctally()._load_sibling(
        "_cctally_dashboard_sources")
    snapshot_memory_module = _cctally()._load_sibling("_lib_snapshot_cache")
    source_memory_module.set_codex_source_memory_completion_lock(sync_lock)
    snapshot_memory_module.set_snapshot_memory_completion_lock(sync_lock)
    with sync_lock:
        initial = _dashboard_initial_snapshot(
            args, pinned_now=pinned_now,
            display_tz_pref_override=display_tz_pref_override,
        )
    if args.no_sync:
        # No background refresher will run, so surfacing a ticking
        # "synced Ns ago" chip would be misleading. Clear the monotonic
        # stamp so the envelope emits sync_age_s=None and the JS client
        # renders the documented `sync paused` state.
        initial = dataclasses.replace(initial, last_sync_at=None)
    initial = _dashboard_apply_qa_state(initial, _dashboard_qa_state_from_env())

    ref = _SnapshotRef(initial)
    # #787 / #861 revision 34 L1: armed before the seed publishes, so every
    # publication in either mode is observed; the worker waits for the first
    # complete one. #1104: the collector policy covers the sync thread's first
    # build too.
    heap_freeze = _StartupHeapFreeze()
    _CMD_DASHBOARD_CLEANUPS.append(heap_freeze.stop)
    heap_freeze.start()
    hub = SSEHub(on_publish=heap_freeze.observe)
    heap_freeze_thread = threading.Thread(
        target=heap_freeze.run, daemon=True,
        name=_StartupHeapFreeze.THREAD_NAME)
    heap_freeze_thread.start()
    # #583 S2: seed for early subscribers, published from the reference so the
    # very first frame already carries the process's `server_epoch`. A seed
    # published without it would make the client discard its (empty) outstanding
    # set on the next frame's epoch change — harmless, but it would also mean
    # the first frame a client ever sees disagrees with every later one.
    hub.publish(ref.get())

    # sync_lock serializes sync-work between the periodic sync thread and
    # the POST /api/sync handler. Held only around _tui_build_snapshot +
    # ref.set + hub.publish — NOT around the handler's response path.
    # The handler acquires it NON-BLOCKING (#583 S2): a click that lands
    # inside the periodic thread's lock-hold is queued on _SnapshotRef and
    # answered 202, and the sync loop services it under the duty floor. The
    # bounded acquire and its 503 are gone. The one exception is --no-sync,
    # where nothing would drain that queue, so a manual request there waits on
    # a blocking acquire instead. The lock inside _run_sync_now is what
    # actually prevents overlap.
    # Build the two variants up front. The locked variant is exposed on the
    # handler so /api/sync paths that already hold sync_lock (e.g. for
    # multi-step refresh-then-rebuild) can reuse the snapshot-publish body
    # without recursive-acquire (threading.Lock is non-reentrant).
    _run_sync_now_locked = _make_run_sync_now_locked(
        ref=ref, hub=hub, pinned_now=pinned_now,
        display_tz_pref_override=display_tz_pref_override,
        # #268 M4: the dashboard's bound host, threaded into the sync-thread
        # doctor precompute so `safety.dashboard_bind` reflects the running
        # bind and the envelope reads the precomputed doctor block.
        runtime_bind=args.host,
        # #789 spec 5.8: the lease state at each tick (holder or observer).
        discovery_role=_discovery_current_role,
    )
    _run_sync_now = _make_run_sync_now(
        sync_lock=sync_lock, ref=ref, hub=hub, pinned_now=pinned_now,
        display_tz_pref_override=display_tz_pref_override,
        runtime_bind=args.host,
        discovery_role=_discovery_current_role,
    )
    # #862 §1 F3.10 (Q12): the first ingesting tick, the sync thread's or a
    # requested one's, publishes a cache-only build before it refreshes,
    # once per process (one flag for both publishers). `--no-sync` already
    # built its single full snapshot before the bind.
    if not args.no_sync:
        startup_publication = [True]
        _run_sync_now_locked.startup_publication = startup_publication
        periodic_locked = getattr(_run_sync_now, "_locked_owner", None)
        if periodic_locked is not None:
            periodic_locked.startup_publication = startup_publication
    # #1146 S3 §6.2: the one thread that reads Antigravity data, granted one
    # sync by each rebuild of either closure that ingested. `--no-sync`
    # constructs none. Started with the server serving, below.
    antigravity_worker = None
    if not args.no_sync:
        import _cctally_dashboard_antigravity
        antigravity_worker = (
            _cctally_dashboard_antigravity.AntigravityIngestWorker(
                notify=_OWNER_ATTENTION_EVENT.set, usable=_data_dir_usable))
        _run_sync_now_locked.on_ingested = antigravity_worker.mint_grant
        if periodic_locked is not None:
            periodic_locked.on_ingested = antigravity_worker.mint_grant
        _cctally_dashboard_antigravity.set_worker(antigravity_worker)
        _CMD_DASHBOARD_CLEANUPS.append(
            lambda: _cctally_dashboard_antigravity.set_worker(None))

    # Wire the class-level handles for the handler.
    DashboardHTTPHandler.hub = hub
    DashboardHTTPHandler.snapshot_ref = ref
    DashboardHTTPHandler.static_dir = STATIC_DIR
    DashboardHTTPHandler.sync_lock = sync_lock
    DashboardHTTPHandler.no_sync = bool(args.no_sync)
    DashboardHTTPHandler.display_tz_pref_override = display_tz_pref_override
    # Doctor (spec §7.4 / Codex H4): runtime bind, so safety.dashboard_bind
    # in the doctor SSE block + /api/doctor reflects the actual --host
    # the process is serving, not just the config-only view the CLI sees.
    DashboardHTTPHandler.cctally_host = args.host
    DashboardHTTPHandler.cctally_api_token = api_token
    # Conversation viewer (Plan 2, spec §5): the resolved
    # `dashboard.expose_transcripts` opt-in. Read off the already-loaded
    # `config` the same way `dashboard.bind` is resolved above (the
    # `_config_known_value` shim surfaces the boolean default of False for
    # an absent or hand-edited-junk value).
    DashboardHTTPHandler.cctally_expose_transcripts = bool(
        _config_known_value(config, "dashboard.expose_transcripts")
    )
    # #1103: wakes the `--no-sync` settle thread after a requested rebuild.
    # In sync mode nothing waits on it; the next tick is the retry.
    frozen_settle_wanted = threading.Event()

    def _requested(rebuild, **kwargs):
        try:
            return rebuild(skip_sync=args.no_sync, **kwargs)
        finally:
            frozen_settle_wanted.set()

    DashboardHTTPHandler.run_sync_now = staticmethod(
        lambda: _requested(_run_sync_now, separate_walks=False)
    )
    DashboardHTTPHandler.run_sync_now_locked = staticmethod(
        lambda: _requested(_run_sync_now_locked)
    )
    def _main_frontier_stats():
        periodic_owner = getattr(_run_sync_now, "_locked_owner", None)
        frontier = getattr(periodic_owner, "_ingest_frontier", None)
        if frontier is None:
            frontier = getattr(_run_sync_now_locked, "_ingest_frontier", None)
        return None if frontier is None else _frontier_memory_stats(frontier)

    # Static callback preserves the exact closure that owns the frontier. A
    # plain function assigned to the handler class is a descriptor and may be
    # rebound when the debug route reads it from a request instance.
    DashboardHTTPHandler.ingest_frontier_stats = staticmethod(
        _main_frontier_stats)

    # Background rebuilder — reuses the TUI's proven sync thread with a
    # small shim that delegates the sync body to _run_sync_now (so POST
    # /api/sync and the periodic tick share one code path). The base class
    # is resolved via ``c._TuiSyncThread`` at call time (subclassing needs
    # a real class object) since ``_TuiSyncThread`` STAYS in bin/cctally
    # for the upcoming Phase F #23 TUI extraction.
    _c_for_subclass = _cctally()

    class _DashboardSyncThread(_c_for_subclass._TuiSyncThread):
        def _end_wait(self) -> None:
            _OWNER_ATTENTION_EVENT.set()        # called once `stop` is set

        def _run(self) -> None:
            # #787 / #861 spec 5.1: an owner thread establishes `process`.
            try:
                with _cctally_core.establish_authority("process"):
                    self._run_owner()
            finally:
                # #862 §1 F2.4(d): this owner's exit, not the exit cleanup,
                # opens launch admission (`_StartupMaintenanceRelease`).
                if maintenance_release is not None:
                    maintenance_release.owner_exited()

        def _run_owner(self) -> None:
            build_iteration = _make_dashboard_run_iteration(
                sync_lock=sync_lock,
                run_sync_now=_run_sync_now,
                run_sync_now_locked=_run_sync_now_locked,
                skip_sync=self._skip_sync,
                monotonic=_time.monotonic,
            )

            run_iteration = _startup_maintenance_iteration(
                build_iteration, maintenance_release)

            # Work-proportional cooldown (F10): sleep to t0 + max(interval, work)
            # so a slow rebuild cannot peg a full core. #583 S2 adds the
            # request-driven start, floored at t0 + 2*work so a queued refresh
            # cannot drive the duty above the same #313 bound. The dashboard no
            # longer passes the legacy test-and-clear flag: under a floor a poll
            # firing early would clear the request and discard it.
            _dashboard_sync_loop(
                stop=self._stop,
                interval=self._interval,
                run_iteration=run_iteration,
                monotonic=_time.monotonic,
                wait_for_wake=functools.partial(
                    _wait_for_wake, self._stop, _OWNER_ATTENTION_EVENT),
                attention=_OWNER_ATTENTION_EVENT,
                between_ticks=_make_read_model_catch_up_step(
                    sync_lock=sync_lock),
                conversation_duty=_lib_tick_stats.conversation_duty,
                **_make_sync_loop_collaborators(ref=ref, hub=hub),
                **_make_sync_loop_schedule(ref=ref),
            )

    # #901 §5.6: this process's write-telemetry identity, registered before
    # the first build so the in-process doctor reads its own snapshot from the
    # first tick; the bound port replaces the requested one once known.
    write_instance_id = _lib_write_io.new_instance_id()
    _lib_write_io.register_local_instance(
        instance_id=write_instance_id, host=args.host,
        port=_resolve_dashboard_port(args.port))
    # #938: a `--no-sync` dashboard takes no regular samples, so its
    # disk-writes statistic is withheld for the whole run.
    _lib_write_io.set_sync_disabled(bool(args.no_sync))
    _CMD_DASHBOARD_CLEANUPS.append(
        lambda: _lib_write_io.set_sync_disabled(False))
    # #939 D5: hold warm admission through the startup catch-up. Placed before
    # the main sync thread can publish a non-cold snapshot, and only when the
    # conversation loop (which releases it) will run.
    if not args.no_sync:
        _lib_write_io.hold_admission()
        # #862 Task B: arm the owner threads' CPU pacer before they start.
        _lib_cpu_pacer.install(_pacer_safe_region)
        # #1156 spec §5.7: the periodic publisher below retries a failed
        # panel read by itself, so the envelope may tell the Projects panel to
        # wait for it. Set before the thread starts and before the bind, so no
        # periodic or requested publication precedes it; never in `--no-sync`,
        # where nothing retries. Reset at exit for in-process callers.
        _envelope_module = sys.modules["_cctally_dashboard_envelope"]
        _envelope_module.set_panel_retry_scheduled(True)
        _CMD_DASHBOARD_CLEANUPS.append(
            lambda: _envelope_module.set_panel_retry_scheduled(False))
    # #1157 §3.5: this process's high-memory children go through one FIFO
    # admission point from here on, and its bulk coordinator (inert until an
    # operation is routed through it) is the one the shutdown fences reach.
    _install_bulk_coordinator()
    # #1157 spec §3.8 rule 6: a Codex conversation pass in this process
    # leaves the forced retention visit to a bulk child.
    _cctally_core.set_dashboard_process(True)
    _CMD_DASHBOARD_CLEANUPS.append(
        lambda: _cctally_core.set_dashboard_process(False))
    sync_thread = (
        None if args.no_sync
        else _DashboardSyncThread(
            ref, float(args.sync_interval), skip_sync=False, now_utc=pinned_now,
        )
    )
    if sync_thread is not None:
        if maintenance_release is not None:
            maintenance_release.owner_starting()
        try:
            sync_thread.start()
        except BaseException:
            if maintenance_release is not None:
                maintenance_release.owner_exited()
            raise

    # The loop, the pass and this thread's construction are module-level (see
    # `_conversation_sync_loop`): the extraction is what lets the duty bound be
    # proven on a virtual clock instead of asserted.
    conversation_sync_stop = threading.Event()
    conversation_sync_thread = _make_conversation_sync_thread(
        stop=conversation_sync_stop,
        sync_interval=args.sync_interval,
        no_sync=args.no_sync,
    )
    if conversation_sync_thread is not None:
        conversation_sync_thread.start()

    # #787 / #861 AD12: a `--no-sync` dashboard has no sync thread, so an
    # obligation owner thread performs the owner opens its request threads
    # performed before, on owner attention or while an obligation is pending.
    obligation_stop = threading.Event()
    obligation_thread = None
    if args.no_sync:
        doctor_recovery = _DoctorRecovery(
            ref=ref, hub=hub, sync_lock=sync_lock, runtime_bind=args.host)
        obligation_thread = _make_dashboard_obligation_thread(
            stop=obligation_stop, attention=_OWNER_ATTENTION_EVENT,
            interval=float(args.sync_interval),
            doctor_recovery=doctor_recovery)
        obligation_thread.start()

    # Spec §3.5 (codex review fix #5): update-check thread runs even
    # under --no-sync (frozen-data sessions still surface new versions).
    # Dedicated stop event so we can join cleanly on shutdown without
    # relying on the data-sync thread's lifecycle.
    update_check_stop = threading.Event()
    update_check_thread = _DashboardUpdateCheckThread(
        update_check_stop, hub=hub, snapshot_ref=ref, runtime_bind=args.host,
        # #932 §4.2: serialize its republish with every snapshot publisher.
        sync_lock=sync_lock,
        # #789 fix round 1: the sync loop's read-scope owner, whose memoized
        # Codex listing the republish's Doctor census reads (read-only).
        codex_owner=lambda: getattr(
            getattr(_run_sync_now, "_locked_owner", None),
            "_codex_read_scope_owner", None),
    )
    update_check_thread.start()

    # HTTP server on its own thread so the main thread can block on signal.
    # `_QuietThreadingHTTPServer` folds in `daemon_threads = True` and silences
    # client-disconnect tracebacks (spec §5).
    resolved_port = _resolve_dashboard_port(args.port)
    srv = _QuietThreadingHTTPServer((args.host, resolved_port), DashboardHTTPHandler)

    bind_host = args.host
    bind_port = srv.server_address[1]
    is_all_interfaces = bind_host in ("0.0.0.0", "::")
    is_loopback = bind_host in ("127.0.0.1", "localhost", "::1")

    if is_all_interfaces:
        local_url = _dashboard_auth_url(
            _format_url("localhost", bind_port), api_token
        )
        lan_ip = _discover_lan_ip()
        print("dashboard: serving on all interfaces:", flush=True)
        print(f"  - {local_url}      (this machine)", flush=True)
        if lan_ip:
            lan_url = _dashboard_auth_url(
                _format_url(lan_ip, bind_port), api_token
            )
            print(f"  - {lan_url}   (LAN)", flush=True)
        if api_token is not None:
            print(f"dashboard: LAN access token: {api_token}", flush=True)
        elif not lan_auth_enabled:
            print(
                "warning: LAN authentication disabled by "
                "dashboard.lan_auth=false; restart after enabling it",
                flush=True,
            )
        print("Ctrl-C to stop", flush=True)
    elif is_loopback:
        url = _format_url("localhost", bind_port)
        print(f"dashboard: serving {url} — Ctrl-C to stop", flush=True)
    else:
        url = _dashboard_auth_url(_format_url(bind_host, bind_port), api_token)
        print(f"dashboard: serving {url} — Ctrl-C to stop", flush=True)
        if api_token is not None:
            print(f"dashboard: LAN access token: {api_token}", flush=True)
        elif not lan_auth_enabled:
            print(
                "warning: LAN authentication disabled by "
                "dashboard.lan_auth=false; restart after enabling it",
                flush=True,
            )

    http_thread = threading.Thread(target=srv.serve_forever, daemon=True,
                                   name="dashboard-http")
    http_thread.start()
    # The owner-readable descriptor `cctally doctor` discovers this instance
    # through: written once now, removed at clean shutdown. A crash leaves it
    # for the next startup to remove; doctor ignores a dead or reused pid's.
    _lib_write_io.register_local_instance(
        instance_id=write_instance_id, host=bind_host, port=bind_port)
    write_descriptor_written = False
    try:
        _lib_write_io.remove_stale_descriptors(_cctally_core.APP_DIR)
        _lib_write_io.write_instance_descriptor(
            _cctally_core.APP_DIR, instance_id=write_instance_id,
            host=bind_host, port=bind_port)
        write_descriptor_written = True
    except OSError as exc:
        eprint(f"[dashboard] instance descriptor not written ({exc})")

    # Surface any pending migration errors at server startup. Browser is a
    # separate UI surface (out of scope for this fix); this prints once to
    # stdout for the operator who launched the server. We bypass the
    # main()-level banner via the dashboard suppression in
    # _print_migration_error_banner_if_needed and re-render here so the
    # banner appears AFTER the "serving …" line for readability.
    _dashboard_banner_msg = _render_migration_error_banner()
    if _dashboard_banner_msg is not None:
        print(_dashboard_banner_msg, flush=True)

    if not args.no_browser:
        # Mirror the banner: localhost works for all-interfaces and loopback
        # binds, but a specific non-loopback --host (e.g. a LAN or Tailscale
        # IP) means the server isn't listening on localhost — open the bound
        # host instead so the auto-opened URL matches what the banner prints.
        if is_all_interfaces or is_loopback:
            browser_url = _format_url("localhost", bind_port)
        else:
            browser_url = _format_url(bind_host, bind_port)
        browser_url = _dashboard_auth_url(browser_url, api_token)
        try:
            _wb.open(browser_url)
        except Exception as exc:
            # Headless environments (no DISPLAY, missing xdg-open) are not
            # fatal — user can visit the URL manually.
            print(
                f"dashboard: could not open browser ({exc}); "
                f"visit {browser_url} manually",
                file=sys.stderr,
            )

    # #932: a frozen dashboard whose first build DEFERRED (an older-epoch
    # index or a detached heal), or was refused by stats.db (#1199), has no
    # sync thread to replace that frame, and neither has a later rebuild that
    # maintenance refused (#1103), so a settle loop retries the no-ingest
    # build until one can read it. Started after the server objects exist and
    # immediately before the shutdown-managed region below.
    frozen_settle_stop = threading.Event()
    frozen_settle_thread = None
    if args.no_sync:
        frozen_settle_wanted.set()      # look at the startup frame once
        frozen_settle_thread = _make_frozen_deferral_settle_thread(
            stop=frozen_settle_stop, wanted=frozen_settle_wanted,
            interval=float(args.sync_interval),
            ref=ref, hub=hub, sync_lock=sync_lock,
            run_sync_now_locked=_run_sync_now_locked,
        )
        frozen_settle_thread.start()

    # Block the main thread until SIGINT/SIGTERM. The wait is driven by a
    # self-pipe wakeup fd (signal.set_wakeup_fd) rather than a
    # threading.Event, so a single signal unblocks it unconditionally — the
    # C-level signal trampoline writes to the pipe before (and independent
    # of) any Python-level handler running, so the wakeup can't be lost to
    # the Event.wait() entry race (#154). timeout=None → block forever.
    # #789 spec 5.8: the discovery producer runs beside the sync threads,
    # never under --no-sync (no producer, no stream). Started once the
    # server is bound and serving, inside the region whose `finally` stops
    # it, so a dashboard that fails to bind holds no lease and leaks no
    # stream; bind-before-build and the first snapshot are unchanged.
    discovery_stop = threading.Event()
    discovery_thread = _make_discovery_producer_thread(
        stop=discovery_stop, no_sync=args.no_sync)
    try:
        if discovery_thread is not None:
            discovery_thread.start()
        if antigravity_worker is not None:
            antigravity_worker.start()
        _dashboard_wait_for_signal((_signal.SIGINT, _signal.SIGTERM))
    finally:
        # First, so a shutdown can never be followed by an automatic restart.
        _stop_install_watch()
        # #1157 §3.3: end every bulk child (and its process group) and admit
        # no new high-memory child before the owner threads are torn down.
        _bulk_shutdown_fence()
        # #1146 S3 §6.2: kills the worker's reader child before anything
        # else waits; the child holds no lock.
        if antigravity_worker is not None:
            antigravity_worker.stop()
        if write_descriptor_written:
            try:
                _lib_write_io.remove_instance_descriptor(
                    _cctally_core.APP_DIR, write_instance_id)
            except OSError:
                pass
        _lib_write_io.clear_local_instance()
        if sync_thread is not None:
            sync_thread.stop()
        # #932: fence the settle thread through `sync_lock` BEFORE the memory
        # verifiers, their completion locks, the server and the hub retire.
        if frozen_settle_thread is not None:
            _retire_frozen_deferral_settle(
                stop=frozen_settle_stop, wanted=frozen_settle_wanted,
                sync_lock=sync_lock,
                thread=frozen_settle_thread)
        conversation_sync_stop.set()
        _CONVERSATION_WAKE_EVENT.set()          # end its wait now (#1218)
        if conversation_sync_thread is not None:
            conversation_sync_thread.join(timeout=2)
        discovery_stop.set()
        if _DISCOVERY_PRODUCER is not None:
            _DISCOVERY_PRODUCER.wake()      # end its wait now (fix8)
        if discovery_thread is not None:
            # The producer's release flushes, drains and publishes within
            # `RELEASE_BUDGET_S`; the join outlasts it (#789 CR14). A release
            # cut off anyway never publishes past an undrained event.
            import _lib_discovery_producer as _dp_shutdown
            discovery_thread.join(timeout=_dp_shutdown.RELEASE_BUDGET_S + 2)
        unregister_owner_attention()
        obligation_stop.set()
        _OWNER_ATTENTION_EVENT.set()
        if obligation_thread is not None:
            obligation_thread.join(timeout=2)
        # #939 D5: the loop's own `finally` releases the hold; a loop still
        # finishing a pass after the bounded join must not leave it placed.
        _lib_write_io.release_admission("loopExit")
        update_check_stop.set()
        # L1: a worker still waiting (no complete frame yet) exits unfrozen.
        heap_freeze.stop()
        heap_freeze_thread.join(timeout=2)
        memory_shutdown_errors = []
        try:
            shutdown_codex_source_memory_worker()
        except Exception as exc:  # noqa: BLE001 - finish server cleanup first
            memory_shutdown_errors.append(exc)
        try:
            _cctally()._load_sibling(
                "_lib_snapshot_cache").shutdown_snapshot_memory_worker()
        except Exception as exc:  # noqa: BLE001 - finish server cleanup first
            memory_shutdown_errors.append(exc)
        source_memory_module.set_codex_source_memory_completion_lock(None)
        snapshot_memory_module.set_snapshot_memory_completion_lock(None)
        srv.shutdown()
        http_thread.join(timeout=2)
        hub.close()
        if memory_shutdown_errors:
            raise RuntimeError(
                "dashboard memory verifier shutdown failed: "
                + "; ".join(str(exc) for exc in memory_shutdown_errors)
            )
        print("dashboard: stopped", flush=True)
    return 3 if data_dir_loss.reported else 0
