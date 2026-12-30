"""One bounded Codex quota load per source build (#566 §5.1 item 3).

The spec expected four per-account loads here and attributed 6.99s to them.
Reading the profile's callers showed otherwise: the dashboard's bounded
population is already loaded ONCE, in `build_codex_source_state`, and
`_codex_account_scopes_wire` partitions that tuple in memory by
`observation.identity.account_key`. The 6.99s belonged to `doctor`'s separate
unbounded load, which `latest_per_identity` removes.

What remains here is therefore a regression guard rather than a change: the
count must not grow with the account count, the children must keep reading the
shared tuple rather than re-querying, and the partition must stay strictly by
account so one account can never observe another's windows. A model-pool
window must also stay out of account weekly quota, which is
`_lib_codex_pools`' call and not this partition's.

The remaining per-account loads are the per-BLOCK five-hour correlation loads
in `_quota_read_model`. They are a different population — no row cap, no
`active_at`, and a range anchored on the block's nominal start rather than 35
days — so they are deliberately not folded into the bounded load. Measured
cost on the maintainer's store: about 0.2s profiled across the whole build.
"""
from __future__ import annotations

import sys


from test_codex_account_read_model import _ACCT_A, _ACCT_B, _build, _decorate, codex_env  # noqa: E402

def _counted_loader(monkeypatch, source_module):
    """Wrap the module's loader, recording each call's bounds."""
    real = source_module.load_codex_quota_observations
    calls: list[dict] = []

    def counting(**kwargs):
        calls.append(dict(kwargs))
        return real(**kwargs)

    monkeypatch.setattr(
        source_module, "load_codex_quota_observations", counting)
    return calls


def _bounded(calls):
    limit = sys.modules[
        "_cctally_dashboard_sources"].DASHBOARD_QUOTA_OBSERVATION_LIMIT
    return [call for call in calls if call.get("max_rows") == limit]


def test_one_bounded_load_per_build_whatever_the_account_count(
    codex_env, monkeypatch,  # noqa: F811
):
    _ns, cache, stats, source_module, _root = codex_env

    calls = _counted_loader(monkeypatch, source_module)
    _build(source_module, cache, stats, version="undecorated")
    assert len(_bounded(calls)) == 1

    _decorate(stats)
    calls.clear()
    _build(source_module, cache, stats, version="decorated")
    # Two real accounts, so the children exist. The bounded load must still
    # happen once: a per-account bounded load would make this 3.
    assert len(_bounded(calls)) == 1


def test_a_child_never_sees_another_accounts_observations(
    codex_env, monkeypatch,  # noqa: F811
):
    """The partition is strictly by `identity.account_key`.

    Asserted on the observations each scope's `_quota_read_model` actually
    receives, rather than on a rendered subtree, because the rendered subtrees
    a child emits depend on which windows resolved to blocks — a shape that can
    be empty and would make the claim vacuous.
    """
    _ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)
    seen: list[tuple] = []
    real_read_model = source_module._quota_read_model

    def recording(context, observations, **kwargs):
        seen.append((kwargs.get("account_key"), tuple(observations)))
        return real_read_model(context, observations, **kwargs)

    monkeypatch.setattr(source_module, "_quota_read_model", recording)
    _build(source_module, cache, stats, version="isolation")

    scoped = [(key, rows) for key, rows in seen if key is not None]
    assert {key for key, _ in scoped} >= {_ACCT_A, _ACCT_B}
    for key, rows in scoped:
        assert {row.identity.account_key for row in rows} <= {key}
    # Non-vacuity: the two REAL accounts must each have received their own
    # windows. A residual scope such as `unattributed` legitimately owns
    # none, so the emptiness claim is made only where evidence exists.
    for key in (_ACCT_A, _ACCT_B):
        rows = [row for scope, batch in scoped if scope == key
                for row in batch]
        assert rows, f"scope {key} received no observations"
        assert {row.identity.account_key for row in rows} == {key}
