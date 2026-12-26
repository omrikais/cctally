"""Unit + integration tests for GET /api/project/<key> (spec §5.3, §6.5).

Covers both `_project_detail_for_window` (pure builder) and the HTTP
route handler that wraps it.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import shutil
import sqlite3
import sys

import pytest

from conftest import load_script  # noqa: E402

_NS = load_script()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "bin"))
import _cctally_dashboard  # noqa: E402

_project_detail_for_window = _cctally_dashboard._project_detail_for_window
_build_projects_envelope = _cctally_dashboard._build_projects_envelope


FIXTURE_DIR = pathlib.Path(__file__).resolve().parent / "fixtures" / "projects"
NOW_UTC = dt.datetime(2026, 5, 19, 12, 0, 0, tzinfo=dt.timezone.utc)


def _open(path: pathlib.Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def _noncontiguous_project_window(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> sqlite3.Connection:
    """A real project store whose four subscription buckets have one gap.

    The entry in the gap is deliberately expensive, while one real session
    crosses the neighbouring bucket boundary.  This reproduces both #634
    population defects without deriving expected values from the builders
    under test.
    """
    fixture = tmp_path / "noncontiguous-project-window.db"
    shutil.copy2(FIXTURE_DIR / "multi-week.db", fixture)
    conn = _open(fixture)
    conn.execute(
        "INSERT INTO session_files(path, size_bytes, mtime_ns, "
        "last_byte_offset, last_ingested_at, session_id, project_path) "
        "VALUES (?, 0, 0, 0, ?, ?, ?)",
        (
            "/jsonl/cctally-dev/cross-week.jsonl",
            "2026-05-19T12:00:00Z",
            "cross-week-session",
            "/repos/cctally-dev",
        ),
    )
    conn.executemany(
        "INSERT INTO session_entries(source_path, line_offset, timestamp_utc, "
        "model, input_tokens, output_tokens, cost_usd_raw, mutation_seq) "
        "VALUES (?, ?, ?, ?, 1, 1, ?, ?)",
        [
            (
                "/jsonl/cctally-dev/cross-week.jsonl",
                1,
                "2026-05-09T12:00:00Z",
                "claude-sonnet-4-5-20250929",
                1.0,
                900_001,
            ),
            (
                "/jsonl/cctally-dev/cross-week.jsonl",
                2,
                "2026-05-11T12:00:00Z",
                "claude-sonnet-4-5-20250929",
                1.0,
                900_002,
            ),
            (
                "/jsonl/cctally-dev/w00.jsonl",
                900_003,
                "2026-05-10T12:00:00Z",
                "claude-sonnet-4-5-20250929",
                999.0,
                900_003,
            ),
        ],
    )
    conn.commit()

    utc = dt.timezone.utc
    bounds = [
        (dt.datetime(2026, 4, 27, tzinfo=utc), dt.datetime(2026, 5, 4, tzinfo=utc)),
        (dt.datetime(2026, 5, 4, tzinfo=utc), dt.datetime(2026, 5, 10, tzinfo=utc)),
        (dt.datetime(2026, 5, 11, tzinfo=utc), dt.datetime(2026, 5, 18, tzinfo=utc)),
        (dt.datetime(2026, 5, 18, tzinfo=utc), dt.datetime(2026, 5, 25, tzinfo=utc)),
    ]
    grid = _cctally_dashboard._ProjectsWeekGrid(bounds)
    monkeypatch.setattr(
        _cctally_dashboard,
        "_projects_week_grid",
        lambda _conn, *, anchor_utc, weeks_back, account_key=None,
        anchor_rows=None: grid,
    )
    _cctally_dashboard.reset_projects_env_state()
    _cctally_dashboard._projects_reset_memo()
    return conn


# --- Unit-level tests of `_project_detail_for_window` ---------------------


def test_detail_for_known_key():
    conn = _open(FIXTURE_DIR / "multi-week.db")
    detail = _project_detail_for_window(
        conn,
        project_key="cctally-dev",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
    )
    assert detail is not None
    assert detail["key"] == "cctally-dev"
    assert detail["window_weeks"] == 4
    # #571 — these are the authoritative half-open bounds the SQL walk uses.
    # Publishing them keeps the client from reimplementing the server's
    # subscription-window arithmetic in TypeScript.
    assert detail["window_start_at"] == "2026-04-27T00:00:00Z"
    assert detail["window_end_at"] == "2026-05-25T00:00:00Z"
    assert isinstance(detail["models"], list)
    assert isinstance(detail["sessions"], list)
    assert len(detail["sessions"]) <= 5  # top-5 cap per spec §5.3


def test_detail_404_on_unknown_key():
    conn = _open(FIXTURE_DIR / "multi-week.db")
    detail = _project_detail_for_window(
        conn,
        project_key="does-not-exist",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
    )
    assert detail is None


def test_detail_models_sorted_desc_by_cost():
    conn = _open(FIXTURE_DIR / "multi-week.db")
    detail = _project_detail_for_window(
        conn,
        project_key="cctally-dev",
        weeks_back=12,
        now_utc=NOW_UTC,
        current_week=None,
    )
    assert detail is not None
    costs = [m["cost_usd"] for m in detail["models"]]
    assert costs == sorted(costs, reverse=True)


def test_detail_window_cost_matches_trend_per_project():
    """R-PROJ4 invariant: endpoint window_cost_usd ==
    sum(trend.projects[k].weekly_cost) over the same window."""
    conn = _open(FIXTURE_DIR / "multi-week.db")
    env = _build_projects_envelope(
        conn, now_utc=NOW_UTC, current_week=None, weeks_back=4,
    )
    # Pick the top-cost project for the assertion (highest signal).
    target = env["trend"]["projects"][0]
    detail = _project_detail_for_window(
        conn,
        project_key=target["key"],
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
    )
    assert detail is not None
    target_sum = sum(target["weekly_cost"])
    assert abs(detail["window_cost_usd"] - target_sum) < 1e-9


def test_detail_uses_the_same_noncontiguous_subscription_buckets_as_the_table(
    tmp_path, monkeypatch,
):
    """A gap inside the bounding span is not part of either population."""
    conn = _noncontiguous_project_window(tmp_path, monkeypatch)
    env = _build_projects_envelope(
        conn, now_utc=NOW_UTC, current_week=None, weeks_back=4,
        use_projects_env_cache=True,
    )
    target = next(
        row for row in env["trend"]["projects"]
        if row["key"] == "cctally-dev"
    )
    detail = _project_detail_for_window(
        conn,
        project_key="cctally-dev",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
        projects_envelope=env,
    )
    assert detail is not None
    assert abs(
        detail["window_cost_usd"] - sum(target["weekly_cost"])
    ) < 1e-9
    assert detail["window_intervals"] == [
        {"start_at": "2026-04-27T00:00:00Z", "end_at": "2026-05-04T00:00:00Z"},
        {"start_at": "2026-05-04T00:00:00Z", "end_at": "2026-05-10T00:00:00Z"},
        {"start_at": "2026-05-11T00:00:00Z", "end_at": "2026-05-18T00:00:00Z"},
        {"start_at": "2026-05-18T00:00:00Z", "end_at": "2026-05-25T00:00:00Z"},
    ]


def test_table_session_total_deduplicates_across_subscription_buckets(
    tmp_path, monkeypatch,
):
    """One session spanning two buckets is one session in the 4w total."""
    conn = _noncontiguous_project_window(tmp_path, monkeypatch)
    env = _build_projects_envelope(
        conn, now_utc=NOW_UTC, current_week=None, weeks_back=4,
        use_projects_env_cache=True,
    )
    target = next(
        row for row in env["trend"]["projects"]
        if row["key"] == "cctally-dev"
    )
    detail = _project_detail_for_window(
        conn,
        project_key="cctally-dev",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
        projects_envelope=env,
    )
    assert detail is not None
    assert target["session_counts_by_window"]["4"] == detail["sessions_total"]
    assert target["session_counts_by_window"]["4"] < sum(
        target["sessions_per_week"]
    )


def test_detail_excludes_an_entry_exactly_at_the_published_end(tmp_path):
    """The published end is exclusive, matching the subscription interval."""
    fixture = tmp_path / "multi-week.db"
    shutil.copy2(FIXTURE_DIR / "multi-week.db", fixture)
    conn = _open(fixture)
    env = _build_projects_envelope(
        conn, now_utc=NOW_UTC, current_week=None, weeks_back=4,
    )
    baseline = _project_detail_for_window(
        conn,
        project_key="cctally-dev",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
        projects_envelope=env,
    )
    assert baseline is not None
    conn.execute(
        "INSERT INTO session_entries "
        "(source_path, line_offset, timestamp_utc, model, input_tokens, "
        " output_tokens, cost_usd_raw, mutation_seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "/jsonl/cctally-dev/w00.jsonl",
            999_999,
            "2026-05-25T00:00:00Z",
            "claude-sonnet-4-5-20250929",
            1,
            1,
            999.0,
            999_999,
        ),
    )

    with_boundary = _project_detail_for_window(
        conn,
        project_key="cctally-dev",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
        projects_envelope=env,
    )
    assert with_boundary is not None
    assert with_boundary["window_cost_usd"] == baseline["window_cost_usd"]


def test_detail_disambiguated_key_round_trips():
    """`foo (repos)` in the edge-cases fixture must resolve back through
    the endpoint (spec §9.2 R-PROJ3 note — disambiguated keys are the
    canonical identity, NOT the bare `display_key`)."""
    conn = _open(FIXTURE_DIR / "edge-cases.db")
    detail = _project_detail_for_window(
        conn,
        project_key="foo (repos)",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
    )
    assert detail is not None
    assert detail["key"] == "foo (repos)"
    # The bucket_path is the canonical equality key — confirm it's the
    # absolute path, not the disambiguated label.
    assert detail["bucket_path"] == "/repos/foo"


def test_detail_window_attributed_pct_sum_consistent():
    """The endpoint's `window_attributed_pct` must equal the sum across
    weeks within the window of `(project_cost / week_total) * week_pct`.

    Stays None when no contributing week has a snapshot.
    """
    conn = _open(FIXTURE_DIR / "edge-cases.db")
    detail = _project_detail_for_window(
        conn,
        project_key="foo (repos)",
        weeks_back=4,
        now_utc=NOW_UTC,
        current_week=None,
    )
    assert detail is not None
    # edge-cases fixture has NO weekly_usage_snapshots row → None.
    assert detail["window_attributed_pct"] is None


# --- HTTP-level tests: invoke `_handle_get_project_detail` ----------------
# Light-weight test double for the BaseHTTPRequestHandler — exercises the
# route handler without spinning up a real server. The handler reads its
# own ``self.path`` to extract the query, so we mock that plus the
# ``send_*`` / ``wfile`` machinery enough to capture the (status,
# headers, body) tuple.


class _FakeHandler:
    """Minimal HTTPHandler stand-in for the project endpoint.

    Only fields/methods touched by `_handle_get_project_detail` are
    implemented. Each instance is single-use.
    """

    def __init__(self, path: str, snapshot, dashboard_mod):
        self.path = path
        self._snapshot = snapshot
        self._dashboard = dashboard_mod
        self.status: int | None = None
        self.headers: list[tuple[str, str]] = []
        self.body: bytes = b""
        # Allow `self.snapshot_ref.get()` to return the fixture snapshot.
        self.snapshot_ref = self  # `.get()` lives on us, see below.

    def get(self):  # snapshot_ref.get()
        return self._snapshot

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, name: str, value: str) -> None:
        self.headers.append((name, value))

    def end_headers(self) -> None:
        pass

    def send_error(self, code: int, message: str | None = None) -> None:
        self.status = code
        if message is not None:
            self.body = message.encode("utf-8")

    @property
    def wfile(self):
        return self  # write goes back to us.

    def write(self, data: bytes) -> None:  # wfile.write
        self.body += data

    def log_error(self, *a, **kw) -> None:  # silenced
        pass

    def log_message(self, *a, **kw) -> None:  # silenced
        pass


def _build_fake_snapshot():
    """Conjure a minimal object that the handler dereferences via
    ``snap.generated_at``. Other attrs are accessed only on success
    paths we don't exercise here."""
    class _Snap:
        generated_at = NOW_UTC
        current_week = None
    return _Snap()


def _open_for_handler(fixture: str) -> sqlite3.Connection:
    return _open(FIXTURE_DIR / fixture)


def _build_handler(path: str):
    snap = _build_fake_snapshot()
    h = _FakeHandler(path, snap, _cctally_dashboard)
    # Stash the conn factory so the handler can open the fixture.
    h._open_conn = lambda: _open_for_handler("multi-week.db")
    return h


def _call_route(path: str, fixture: str = "multi-week.db"):
    """Invoke `_handle_get_project_detail` with a fake handler.

    The production handler uses `c.open_cache_db()` / similar to acquire
    a conn. The simplest test surface: monkeypatch
    `_cctally_dashboard._project_endpoint_open_conn` to return the
    fixture conn.
    """
    snap = _build_fake_snapshot()
    h = _FakeHandler(path, snap, _cctally_dashboard)
    conn = _open(FIXTURE_DIR / fixture)
    try:
        _cctally_dashboard._handle_get_project_detail_impl(h, conn=conn)
    finally:
        conn.close()
    return h


def test_http_endpoint_returns_200_and_json():
    h = _call_route("/api/project/cctally-dev?weeks=4")
    assert h.status == 200, f"status={h.status} body={h.body!r}"
    body = json.loads(h.body)
    assert body["key"] == "cctally-dev"
    assert body["window_weeks"] == 4
    assert "models" in body
    assert "sessions" in body


def test_http_endpoint_400_on_bad_weeks():
    h = _call_route("/api/project/cctally-dev?weeks=99")
    assert h.status == 400, f"status={h.status} body={h.body!r}"
    body = json.loads(h.body)
    assert "error" in body


def test_http_endpoint_400_on_missing_weeks():
    h = _call_route("/api/project/cctally-dev")
    assert h.status == 400


def test_http_endpoint_400_on_non_numeric_weeks():
    h = _call_route("/api/project/cctally-dev?weeks=foo")
    assert h.status == 400


def test_http_endpoint_404_on_unknown_key():
    h = _call_route("/api/project/no-such-project?weeks=4")
    assert h.status == 404, f"status={h.status} body={h.body!r}"


def test_http_endpoint_urldecodes_key():
    """`foo (repos)` arrives URL-encoded as `foo%20(repos)` — must
    round-trip back to the disambiguated label."""
    h = _call_route(
        "/api/project/foo%20%28repos%29?weeks=4",
        fixture="edge-cases.db",
    )
    assert h.status == 200, f"status={h.status} body={h.body!r}"
    body = json.loads(h.body)
    assert body["key"] == "foo (repos)"


@pytest.mark.parametrize("failure, status, notified", [
    ("recovery_pending", 503, True),
    ("maintenance", 503, False),
    ("corrupt", 500, False),
    ("genuine", 500, False),
])
def test_http_endpoint_answers_store_unavailability_like_session_detail(
        monkeypatch, failure, status, notified):
    """#787 / #861 spec 5.11: the project route answered every failure of its
    query session with the generic 500, where `/api/session` and
    `/api/block` answer a store that is not readable now with the typed,
    retryable 503 + ``Retry-After``. Detects a store the owner is resolving
    (or a maintenance hold) reported as a server fault, and an owner-resolved
    refusal the owner is never told about; corruption and genuine failures
    keep today's 500."""
    core = _NS["_cctally_core"]

    def refuse(primary, **kwargs):
        if failure == "genuine":
            raise OSError("disk fell off")
        raise core.StoreUnavailable(f"cache.db {failure}", store="cache",
                                    reason=failure)

    told: list = []
    monkeypatch.setattr(_cctally_dashboard, "_query_held", refuse)
    monkeypatch.setattr(core, "notify_owner",
                        lambda store, readiness: told.append(
                            (store, readiness.reason)))
    h = _FakeHandler("/api/project/cctally-dev?weeks=4",
                     _build_fake_snapshot(), _cctally_dashboard)
    _cctally_dashboard.DashboardHTTPHandler._handle_get_project_detail(h)
    assert h.status == status, (h.status, h.body)
    if status == 503:
        assert json.loads(h.body) == {"error": "project detail unavailable"}
        assert ("Retry-After", "1") in h.headers, h.headers
    assert told == ([("cache", failure)] if notified else []), told
