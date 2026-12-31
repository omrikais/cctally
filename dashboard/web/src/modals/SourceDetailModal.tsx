import { useCallback, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { dispatch, getState, subscribeStore } from '../store/store';
import { useSourceDetail } from '../hooks/useSourceDetail';
import { useSnapshot } from '../hooks/useSnapshot';
import { resolveViewAccountFocus } from '../store/accountFocus';
import { fmt } from '../lib/fmt';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { formatSpan } from '../lib/projectWindow';
import { modelChipClass, modelChipStyle } from '../lib/model';
import { BlockCostNote, blockCostNote } from './BlockCostNote';
import { ModelCostBars } from './ModelCostBars';
import { ProjectDetailContent } from './ProjectsDrillPanel';
import { SessionDetailContent } from './SessionModal';
import { ShareIcon } from '../components/ShareIcon';
import type { SharePanelId } from '../share/types';
import { Modal } from './Modal';
import { providerAccentClass } from '../lib/providerAccent';
import { ProjectLabel } from '../components/ProjectLabel';
import {
  CostFigure, FigureNotes, ModelsTable, TokenTiles,
} from '../components/AntigravityFigures';
import { MilestoneTable, windowName } from '../components/AntigravityQuota';
import { LOCAL_HISTORY, NOT_ATTRIBUTED, POOL_LABEL } from '../lib/antigravity';
import type {
  AntigravityBlockDetailBody,
  AntigravityProjectDetailBody,
  AntigravitySessionDetailBody,
  ClaudeBlockDetailBody,
  ClaudeProjectDetailBody,
  ClaudeSessionDetailBody,
  CodexBlockDetailBody,
  CodexModelBreakdown,
  CodexProjectDetailBody,
  CodexSessionDetailBody,
  CodexTokenTotals,
  SourceDetailBody,
  SessionDetail,
} from '../types/envelope';

// #294 S5 §5.6 — the qualified source-detail modal for Codex/All source rows.
// Fetches `/api/source/<source>/<resource>/<key>` via useSourceDetail, unwraps
// the `{source, resource, data}` envelope, and dispatches on `detail_kind`. The
// Codex session detail exposes NO conversation-reader affordance (deferred to
// S6-S8). The two stable error envelopes render as friendly non-fatal messages.

export function SourceDetailModal() {
  const open = useSyncExternalStore(subscribeStore, () => getState().openSourceDetail);
  const selection = useSyncExternalStore(
    subscribeStore,
    () => getState().openSourceDetailSelection ?? getState().activeSource,
  );
  const projectWindowWeeks = useSyncExternalStore(
    subscribeStore,
    () => getState().prefs.projectsWindowWeeks,
  );
  // #341 Task 4 — the account qualifier for an account-scoped detail. `block`
  // (quota) is the account-scoped detail resource; sessions/projects stay
  // account-agnostic (Decision R4), so they never send the qualifier. The
  // server verifies row ownership when it is present (spec §4 finding 10).
  const env = useSnapshot();
  const detailSource = open?.source ?? 'codex';
  // #556 S5 §5.4 — resolved through the one shared resolver against the
  // SELECTION the detail was opened from, so a block opened under All while a
  // Codex account is focused there carries that account's qualifier, exactly as
  // it does on the Codex tab.
  const focusState = useSyncExternalStore(
    subscribeStore,
    () => getState().accountFocus,
  );
  // #769 S9 QA P2 — the OPENING ROW's own account outranks the focus control.
  // Two Codex accounts that observed one physical quota window publish two
  // separately labelled rows under ONE opaque key, so with focus on "All
  // accounts" both rows sent the identical unqualified URL and the server
  // resolved both to the first published row: the row labelled with one
  // account opened the other account's block. The row's `account_key` is the
  // only qualifier that distinguishes them, and the wire publishes it exactly
  // where two rows can collide (decoration is active only above one real
  // account).
  //
  // The focus fallback stays for an opener that names no row account. It is
  // unreachable from the blocks panel, which always supplies the row's value,
  // and it cannot disagree with a decorated row: a `null` row account means
  // the wire published none, which is the undecorated case, where the focus
  // resolver also returns null. Neither branch ever synthesises the
  // `unattributed` sentinel — that would be a claim the wire did not make.
  const detailAccount = open?.resource === 'block'
    ? open.accountKey ?? resolveViewAccountFocus(env, selection, detailSource, focusState)
    : null;
  const detail = useSourceDetail<SourceDetailBody>(
    open?.source ?? 'codex',
    open?.resource ?? 'session',
    open?.key ?? null,
    {
      windowWeeks: open?.resource === 'project' ? projectWindowWeeks : undefined,
      account: detailAccount,
    },
  );
  const close = useCallback(() => dispatch({ type: 'CLOSE_SOURCE_DETAIL' }), []);
  if (open == null) return null;

  let body: React.ReactNode;
  if (detail.loading && detail.data == null) {
    body = <p className="sd-loading">Loading…</p>;
  } else if (detail.error) {
    body = (
      <p className="sd-error" data-testid="source-detail-error">
        {detail.error.kind === 'not-found'
          ? 'This item is no longer available.'
          : detail.error.kind === 'capability'
            ? 'This detail is unavailable for this source.'
            : detail.error.kind === 'ingest'
              ? detail.error.code === 'source_ingest_failed'
                ? 'Source ingest failed. This detail returns after the next successful sync.'
                : 'Source ingest is in progress. This detail returns when it finishes.'
              : "Couldn't load this detail — try again."}
      </p>
    );
  } else if (detail.data) {
    body = <SourceDetailBodyView data={detail.data} />;
  }

  const panel = open.resource === 'session' ? 'sessions' : `${open.resource}s` as SharePanelId;
  const title = open.resource === 'session'
    ? 'Session detail'
    : open.resource === 'project' ? 'Project detail' : 'Block detail';
  return (
    <Modal
      key={`${open.source}:${open.resource}:${open.key}`}
      title={title}
      accentClass={open.resource === 'block' ? 'accent-cyan' : 'accent-orange'}
      onClose={close}
      focusLayer="source-detail"
      rootId="source-detail-root"
      titleId="source-detail-title"
      bodyId="source-detail-body"
      rootTestId="source-detail-modal"
      cardClassName="source-detail-card"
      dataSource={open.source}
      headerExtras={(
        <ShareIcon
          panel={panel}
          placement="modal"
          triggerId="source-detail-share"
          onClick={() => dispatch({
            type: 'OPEN_SHARE',
            panel,
            triggerId: 'source-detail-share',
            source: selection,
          })}
        />
      )}
    >
      {body}
    </Modal>
  );
}

function SourceDetailBodyView({ data }: { data: SourceDetailBody }) {
  switch (data.detail_kind) {
    case 'claude_session':
      return <ClaudeSessionDetailView d={data} />;
    case 'claude_project':
      return <ClaudeProjectDetailView d={data} />;
    case 'claude_block':
      return <ClaudeBlockDetailView d={data} />;
    case 'codex_session':
      return <CodexSessionDetailView d={data} />;
    case 'codex_project':
      return <CodexProjectDetailView d={data} />;
    case 'codex_block':
      return <CodexBlockDetailView d={data} />;
    case 'antigravity_session':
      return <AntigravitySessionDetailView d={data} />;
    case 'antigravity_project':
      return <AntigravityProjectDetailView d={data} />;
    case 'antigravity_block':
      return <AntigravityBlockDetailView d={data} />;
  }
}

function ClaudeSessionDetailView({ d }: { d: ClaudeSessionDetailBody }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const detail: SessionDetail = {
    session_id: null,
    started_utc: d.started_utc,
    last_activity_utc: d.last_activity_utc,
    duration_min: d.duration_min,
    cost_total_usd: d.cost_total_usd,
    project_label: d.project_label,
    project_path: null,
    input_tokens: d.input_tokens,
    output_tokens: d.output_tokens,
    cache_creation_tokens: d.cache_creation_tokens,
    cache_read_tokens: d.cache_read_tokens,
    cache_hit_pct: d.cache_hit_pct,
    models: d.models,
    cost_per_model: d.cost_per_model,
    source_paths: [],
  };
  return (
    <SessionDetailContent
      detail={detail}
      ctx={ctx}
      identityLabel={d.label}
      projectAction={d.project_key && d.project_label ? {
        label: d.project_label,
        onOpen: () => dispatch({
          type: 'OPEN_SOURCE_DETAIL',
          source: 'claude',
          resource: 'project',
          key: d.project_key!,
        }),
      } : undefined}
      privacyNote={d.privacy_note}
      showCacheRebuilds={false}
      testId="claude-session-detail"
    />
  );
}

function ClaudeProjectDetailView({ d }: { d: ClaudeProjectDetailBody }) {
  return (
    <div className="sd-claude-project" data-testid="claude-project-detail">
      <ProjectDetailContent
        data={d}
        testId="qualified-project-drill"
        sessionTestIdPrefix="qualified-project-session"
        showInSessionsTestId="qualified-project-show-in-sessions"
        onOpenSession={(key) => dispatch({
          type: 'OPEN_SOURCE_DETAIL',
          source: 'claude',
          resource: 'session',
          key,
        })}
        onShowInSessions={() => {
          dispatch({ type: 'SET_FILTER', text: d.label });
          dispatch({ type: 'CLOSE_SOURCE_DETAIL' });
        }}
      />
    </div>
  );
}

function ClaudeBlockDetailView({ d }: { d: ClaudeBlockDetailBody }) {
  const { resolvedTz, offsetLabel } = useDisplayTz();
  return (
    <div className="sd-claude-block">
      <p>{fmt.usd2(d.cost_usd)} · {fmt.tokens(d.total_tokens)} tokens · {d.is_active ? 'active' : 'complete'}</p>
      <BlockCostNote text={blockCostNote(d, { tz: resolvedTz, offsetLabel })} />
    </div>
  );
}

function BoundedCollection<T>({
  items,
  initial,
  noun,
  empty,
  rowTestId,
  itemKey,
  renderItem,
}: {
  items: readonly T[];
  initial: number;
  noun: string;
  empty: string;
  rowTestId: string;
  itemKey: (item: T, index: number) => string;
  renderItem: (item: T, index: number) => React.ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const toggleRef = useRef<HTMLButtonElement>(null);
  // #1075 — an expanded list grows in `.modal-body`'s flow, so collapsing it
  // removes rows above the toggle. Without help the body keeps its scrollTop
  // and the toggle jumps out of view (measured: y 760 -> 91 at 390 px with a
  // later list expanded). Keep the toggle's offset in the body when the
  // scroll range allows it, then make sure it is fully visible in the body's
  // scrollport. Only this one scroller moves: native scrollIntoView would also
  // scroll the overflow:hidden `.modal-card` (see SettingsOverlay's
  // jumpToSection).
  const collapseAnchor = useRef<{ scroller: HTMLElement; offset: number } | null>(null);
  useLayoutEffect(() => {
    const anchor = collapseAnchor.current;
    collapseAnchor.current = null;
    const toggle = toggleRef.current;
    if (expanded || !anchor || !toggle) return;
    const { scroller } = anchor;
    const offset = toggle.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    scroller.scrollTop += offset - anchor.offset;
    // The scrollport, not the border box: a border or a horizontal
    // scrollbar would otherwise count as visible space.
    const top = scroller.getBoundingClientRect().top + scroller.clientTop;
    const bottom = top + scroller.clientHeight;
    const rect = toggle.getBoundingClientRect();
    if (rect.top < top) scroller.scrollTop -= top - rect.top;
    else if (rect.bottom > bottom) scroller.scrollTop += rect.bottom - bottom;
  }, [expanded]);
  if (items.length === 0) return <p className="sd-empty-note">{empty}</p>;
  const visible = expanded ? items : items.slice(0, initial);
  const hidden = items.length - Math.min(items.length, initial);
  const onToggle = () => {
    const button = toggleRef.current;
    const scroller = button?.closest<HTMLElement>('.modal-body');
    if (expanded && button && scroller) {
      collapseAnchor.current = {
        scroller,
        offset: button.getBoundingClientRect().top - scroller.getBoundingClientRect().top,
      };
    }
    setExpanded((value) => !value);
  };
  return (
    <div className={`sd-bounded-collection${expanded ? ' is-expanded' : ''}`}>
      <ul className="sd-collection-list">
        {visible.map((item, index) => (
          <li key={itemKey(item, index)} data-testid={rowTestId}>
            {renderItem(item, index)}
          </li>
        ))}
      </ul>
      {hidden > 0 ? (
        <button
          ref={toggleRef}
          type="button"
          className="sd-collection-toggle"
          aria-expanded={expanded}
          aria-label={expanded ? `Show first ${initial} ${noun}` : `Show all ${items.length} ${noun}`}
          onClick={onToggle}
        >
          {expanded ? 'Show less' : `+${hidden} more`}
        </button>
      ) : null}
    </div>
  );
}

// #1146 — Antigravity's details. A figure some call lacks is a lower bound, one
// no call has is a dash, and the notes under the models say which calls.
function AntigravityChip() {
  return <span className={`m-pill ${providerAccentClass('antigravity')}`}>Antigravity</span>;
}

function openAntigravity(resource: 'session' | 'project', key: string) {
  dispatch({ type: 'OPEN_SOURCE_DETAIL', source: 'antigravity', resource, key });
}

function AntigravityCostTile({ d }: { d: AntigravitySessionDetailBody | AntigravityProjectDetailBody }) {
  return (
    <div className="m-kv kv-cost">
      <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#dollar" /></svg>
      <div>
        <div className="v"><CostFigure cost={d.cost_usd} antigravity={d} /></div>
        <div className="lbl">{d.unpriced_calls > 0 && d.cost_usd != null ? 'Partial cost' : 'Total cost'}</div>
      </div>
    </div>
  );
}

function AntigravityUsage({ d, note }: {
  d: AntigravitySessionDetailBody | AntigravityProjectDetailBody; note: string;
}) {
  return (
    <>
      <h3 className="m-sec sec-tok"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#hash" /></svg>Tokens</h3>
      <div className="ag-tiles"><TokenTiles row={d} /></div>
      <h3 className="m-sec sec-costm"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#pie-chart" /></svg>Models</h3>
      <ModelsTable models={d.models} />
      <FigureNotes row={d} notes={[note]} />
    </>
  );
}

function AntigravitySessionDetailView({ d }: { d: AntigravitySessionDetailBody }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  return (
    <div className="sd-antigravity-session modal-content" data-testid="antigravity-session-detail">
      <div className="m-chipstrip">
        <span className="msess-badge sd-project-label">{d.calls} {d.calls === 1 ? 'call' : 'calls'}</span>
        <AntigravityChip />
      </div>
      <div className="m-hero cols-3">
        <AntigravityCostTile d={d} />
        <div className="m-kv kv-dur"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#clock" /></svg><div><div className="v">{d.duration_min == null ? '—' : `${Math.round(d.duration_min)} min`}</div><div className="lbl">Duration</div></div></div>
        <div className="m-kv kv-proj"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#folder" /></svg><div><div className="v" title={d.project ?? ''}>{d.project ?? '—'}</div><div className="lbl">Project</div></div></div>
      </div>
      <div className="msess-ts">
        <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>
        <div><span className="k">started</span><span className="v">{fmt.datetimeShort(d.started_at, ctx)}</span></div>
        <div><span className="k">last activity</span><span className="v">{fmt.datetimeShort(d.last_activity, ctx)}</span></div>
      </div>
      <AntigravityUsage d={d} note={LOCAL_HISTORY} />
      {(d.project_key != null || d.parent_key != null || d.child_keys.length > 0) && (
        <div className="ag-links">
          {d.project_key != null && d.project != null && (
            <button type="button" className="sd-collection-toggle" onClick={() => openAntigravity('project', d.project_key!)}>
              Open project {d.project}
            </button>
          )}
          {d.parent_key != null && (
            <button type="button" className="sd-collection-toggle" onClick={() => openAntigravity('session', d.parent_key!)}>
              Open the session that started this one
            </button>
          )}
          {d.child_keys.map((key, index) => (
            <button type="button" className="sd-collection-toggle" key={key} onClick={() => openAntigravity('session', key)}>
              Open sub-session {index + 1}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function AntigravityProjectDetailView({ d }: { d: AntigravityProjectDetailBody }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  return (
    <div className="sd-antigravity-project modal-content" data-testid="antigravity-project-detail">
      <div className="m-chipstrip">
        <span className="msess-badge sd-project-label" title={d.label}><ProjectLabel label={d.label} /></span>
        <AntigravityChip />
      </div>
      <div className="m-hero cols-3">
        <AntigravityCostTile d={d} />
        <div className="m-kv kv-dur"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#clock" /></svg><div><div className="v">{d.session_count}</div><div className="lbl">Sessions</div></div></div>
        <div className="m-kv kv-proj"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#activity" /></svg><div><div className="v">{d.calls.toLocaleString('en-US')}</div><div className="lbl">Calls</div></div></div>
      </div>
      <div className="msess-ts sd-project-ts">
        <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>
        <div><span className="k">first seen</span><span className="v">{fmt.datetimeShort(d.first_seen, ctx)}</span></div>
        <div><span className="k">last activity</span><span className="v">{fmt.datetimeShort(d.last_seen, ctx)}</span></div>
      </div>
      <AntigravityUsage d={d} note={LOCAL_HISTORY} />
      <h3 className="m-sec sec-src"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#clock" /></svg>Sessions</h3>
      <BoundedCollection
        items={d.sessions}
        initial={6}
        noun="sessions"
        empty="No retained sessions are available."
        rowTestId="antigravity-project-session-row"
        itemKey={(session) => session.key}
        renderItem={(session) => (
          <>
            <button type="button" className="sd-collection-primary ag-row-link" onClick={() => openAntigravity('session', session.key)}>
              {fmt.datetimeShort(session.last_activity, ctx)}
            </button>
            <span><CostFigure cost={session.cost_usd} antigravity={session} /> · {session.calls} {session.calls === 1 ? 'call' : 'calls'}</span>
          </>
        )}
      />
      <h3 className="m-sec sec-tbl"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>By day</h3>
      <BoundedCollection
        items={[...d.daily].reverse()}
        initial={6}
        noun="days"
        empty="No day has a call."
        rowTestId="antigravity-project-day-row"
        itemKey={(day) => day.label}
        renderItem={(day) => (
          <>
            <span className="sd-collection-primary">{fmt.calDate(day.label)}</span>
            <span><CostFigure cost={day.cost_usd} antigravity={day} /> · {day.calls} {day.calls === 1 ? 'call' : 'calls'}</span>
          </>
        )}
      />
    </div>
  );
}

function AntigravityBlockDetailView({ d }: { d: AntigravityBlockDetailBody }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const latest = d.milestones[d.milestones.length - 1];
  return (
    <div className="sd-antigravity-block modal-content" data-testid="antigravity-block-detail">
      <div className="m-chipstrip">
        <span className="msess-badge sd-project-label">{POOL_LABEL[d.pool_id]} · {windowName(d.window_minutes)}</span>
        <AntigravityChip />
        {d.account_label != null && <span className="alert-account-chip" title={d.account_label}>{d.account_label}</span>}
      </div>
      <div className="msess-ts sd-block-ts">
        <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>
        <div><span className="k">window</span><span className="v">{fmt.datetimeShort(d.cycle.nominal_start_at, ctx)} → {fmt.datetimeShort(d.cycle.ends_at, ctx)}</span></div>
        <div><span className="k">resets</span><span className="v">{fmt.datetimeShort(d.cycle.reset_at, ctx)}</span></div>
      </div>
      <p className="ag-note">Cost: {NOT_ATTRIBUTED.toLowerCase()}.</p>
      {d.crossed_seven_day_reset && (
        <p className="ag-note">⚡ The pool&apos;s weekly quota started again during this window.</p>
      )}
      <h3 className="m-sec sec-prog"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#activity" /></svg>Percent milestones</h3>
      {latest == null && d.credits == null
        ? <p className="sd-empty-note">No percent milestones in this window yet.</p>
        : <MilestoneTable name={`${POOL_LABEL[d.pool_id]} · ${windowName(d.window_minutes)}`} rows={d.milestones} credits={d.credits} ctx={ctx} />}
    </div>
  );
}

function CodexTokenGrid({ totals }: { totals: CodexTokenTotals }) {
  const cacheHit = totals.input_tokens > 0
    ? totals.cached_input_tokens / totals.input_tokens * 100
    : null;
  // #443 S2 — this grid is Codex-only, so it takes the Codex vocabulary:
  // OpenAI reuses cached input, it does not serve a Claude cache hit.
  // `cacheHit` is null when there is no input to take a ratio of, and a
  // null must render as unmeasured — the previous `?? 0` printed a
  // confident 0.0% with a zero-width bar for a percentage nobody computed.
  const tokenTiles: Array<[string, number | null, boolean]> = [
    ['Input', totals.input_tokens, false],
    ['Output', totals.output_tokens, false],
    ['Cached input', totals.cached_input_tokens, false],
    ['Reasoning', totals.reasoning_output_tokens, false],
    ['Reuse %', cacheHit, true],
  ];
  return (
    <div className="msess-tok-grid">
      {tokenTiles.map(([label, value, percent]) => (
        <div key={label} className={`msess-tok-tile${percent ? ' cache-hit' : ''}`}>
          <div className="lbl">{label}</div>
          <div className="n">
            {value === null ? '—'
              : percent ? `${value.toFixed(1)}%` : value.toLocaleString('en-US')}
          </div>
          {percent && value !== null ? <div className="bar"><div className="fill" style={{ width: `${Math.max(0, Math.min(100, value))}%` }} /></div> : null}
        </div>
      ))}
    </div>
  );
}

function CodexModelCollection({
  rows,
  rowTestId,
  initial = 6,
}: {
  rows: readonly CodexModelBreakdown[];
  rowTestId: string;
  initial?: number;
}) {
  const named = rows.filter((row) => row.modelName?.trim());
  return (
    <BoundedCollection
      items={named}
      initial={initial}
      noun="models"
      empty="No model breakdown is available."
      rowTestId={rowTestId}
      itemKey={(row, index) => `${row.modelName}:${index}`}
      renderItem={(row) => (
        <>
          <span className="sd-collection-primary">
            <span
              className={`sw ${modelChipClass(row.modelName!)}`}
              style={modelChipStyle(row.modelName!)}
              aria-hidden="true"
            />
            {row.modelName}
          </span>
          <span>{fmt.usd2(row.cost ?? null)}</span>
        </>
      )}
    />
  );
}

function CodexSessionDetailView({ d }: { d: CodexSessionDetailBody }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const cacheHit = d.input_tokens > 0
    ? d.cached_input_tokens / d.input_tokens * 100
    : null;
  const label = d.label?.trim() || 'Untitled session';
  const modelRows = d.model_breakdowns.flatMap((model) => {
    const name = model.modelName?.trim();
    return name ? [{ model: name, cost_usd: model.cost ?? 0, label: name.replace(/^gpt-/i, '') }] : [];
  });
  const singleModel = modelRows.length === 1;
  return (
    <div className="sd-codex-session modal-content" data-testid="codex-session-detail">
      {d.metadata_availability === 'partial' ? <p className="sd-note">{d.metadata_reason}</p> : null}
      <div className="m-chipstrip sd-session-chipstrip">
        <span className="msess-badge sd-prompt-clamp" aria-label="Session prompt" title={label}>{label}</span>
        <span className={`m-pill ${providerAccentClass('codex')}`}>Codex</span>
      </div>
      {label.length > 96 ? (
        <details className="sd-prompt-disclosure">
          <summary>Show full prompt</summary>
          <div className="sd-prompt-full" tabIndex={0}>{label}</div>
        </details>
      ) : null}

      <div className="m-hero cols-3">
        <div className="m-kv kv-cost"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#dollar" /></svg><div><div className="v">{fmt.usd2(d.cost_usd)}</div><div className="lbl">Total cost</div></div></div>
        <div className="m-kv kv-dur"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#clock" /></svg><div><div className="v">{d.duration_min == null ? '—' : `${d.duration_min} min`}</div><div className="lbl">Duration</div></div></div>
        <div className="m-kv kv-proj"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#folder" /></svg><div><div className="v" title={d.project || ''} aria-label="Project">{d.project || '—'}</div><div className="lbl">Project</div></div></div>
      </div>

      <div className="msess-ts">
        <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>
        <div><span className="k">started</span><span className="v">{fmt.datetimeShort(d.started_at ?? null, ctx)}</span></div>
        <div><span className="k">last activity</span><span className="v">{fmt.datetimeShort(d.last_activity, ctx)}</span></div>
      </div>

      <h3 className="m-sec sec-tok"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#hash" /></svg>Tokens</h3>
      <CodexTokenGrid totals={d} />

      <h3 className="m-sec sec-rebuild"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#refresh-cw" /></svg>Cache reuse</h3>
      <div className="msess-rebuild-saved">
        {cacheHit == null ? 'No input tokens recorded' : `${cacheHit.toFixed(1)}% of input reused from cache ✓`}
      </div>

      {singleModel ? (
        <div className="msess-model-caption">
          <span
            className={`sw ${modelChipClass(modelRows[0].model)}`}
            style={modelChipStyle(modelRows[0].model)}
            aria-hidden="true"
          />
          <span className="k">Model</span><span className="name">{modelRows[0].model}</span>
          <span className="dot" aria-hidden="true">·</span><span className="v">{fmt.usd2(modelRows[0].cost_usd)}</span>
        </div>
      ) : modelRows.length > 0 ? (
        <>
          <h3 className="m-sec sec-costm"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#pie-chart" /></svg>Cost by model</h3>
          <div className="sd-model-cost-bars"><ModelCostBars rows={modelRows} /></div>
        </>
      ) : null}
      <div className="sd-total-tokens">Total tokens <strong>{fmt.tokens(d.total_tokens)}</strong></div>
    </div>
  );
}

function CodexProjectDetailView({ d }: { d: CodexProjectDetailBody }) {
  const display = useDisplayTz();
  const env = useSnapshot();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  // #556 S2 QA P1-3 — the drill states the window its totals cover.
  //
  // This detail is served by `_codex_detail_inputs`, which opens its read at
  // `now - 365 days` and closes it at `now + 1µs`. That is a much wider window
  // than the shared thirty-day range the ranked row beside it was priced over,
  // so the two figures for one project differ by a large margin — and the
  // modal named no window at all, leaving each number to imply the other was
  // wrong. Naming the window is the whole fix: the requirement is truthful
  // labelling, not matching the ranking.
  //
  // It goes through `formatSpan`, the same helper the Claude drill's
  // `8w · Jun 22 – Aug 16` uses, which also fixes the pre-existing range
  // defect on this surface. The bounds are a full year apart and
  // `fmt.datetimeShort` carries no year, so both ends printed as "Aug 14
  // 00:55" — a zero-width span directly below a FIRST SEEN of Apr 28.
  const reportedWindow = formatSpan(
    { startAt: d.range_start, endAt: d.range_end },
    ctx,
    { clampEndTo: env?.generated_at },
  );
  const models: CodexModelBreakdown[] = d.models.map((model) => ({
    modelName: model.model,
    cost: model.cost_usd,
    inputTokens: model.input_tokens,
    cachedInputTokens: model.cached_input_tokens,
    outputTokens: model.output_tokens,
    reasoningOutputTokens: model.reasoning_output_tokens,
    totalTokens: model.total_tokens,
  }));
  return (
    <div className="sd-codex-project modal-content" data-testid="codex-project-detail">
      {d.metadata_availability === 'partial' ? <p className="sd-note">{d.metadata_reason}</p> : null}
      <div className="m-chipstrip">
        <span className="msess-badge sd-project-label" title={d.label || 'Codex project'}><ProjectLabel label={d.label || 'Codex project'} /></span>
        <span className={`m-pill ${providerAccentClass('codex')}`}>Codex</span>
      </div>
      {reportedWindow && (
        <p className="sd-window-note" data-testid="codex-project-window">
          Totals cover {reportedWindow} — the retained Codex window this detail
          reads, which is wider than the shared range a ranked row is priced
          over.
        </p>
      )}
      <div className="m-hero cols-3">
        <div className="m-kv kv-cost"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#dollar" /></svg><div><div className="v">{fmt.usd2(d.cost_usd)}</div><div className="lbl">Total cost</div></div></div>
        <div className="m-kv kv-dur"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#clock" /></svg><div><div className="v">{d.session_count}</div><div className="lbl">Sessions</div></div></div>
        <div className="m-kv kv-proj"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#hash" /></svg><div><div className="v">{fmt.tokens(d.total_tokens)}</div><div className="lbl">Total tokens</div></div></div>
      </div>
      <div className="msess-ts sd-project-ts">
        <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>
        <div><span className="k">first seen</span><span className="v">{fmt.datetimeShort(d.first_seen, ctx)}</span></div>
        <div><span className="k">last activity</span><span className="v">{fmt.datetimeShort(d.last_seen, ctx)}</span></div>
        <div data-testid="codex-project-range"><span className="k">range</span><span className="v">{reportedWindow ?? '—'}</span></div>
      </div>
      <h3 className="m-sec sec-tok"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#hash" /></svg>Native token totals</h3>
      <CodexTokenGrid totals={d} />
      <h3 className="m-sec sec-costm"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#pie-chart" /></svg>Models</h3>
      <CodexModelCollection rows={models} rowTestId="codex-project-model-row" />
      <h3 className="m-sec sec-src"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#clock" /></svg>Recent sessions</h3>
      <BoundedCollection
        items={d.sessions}
        initial={6}
        noun="sessions"
        empty="No retained sessions are available."
        rowTestId="codex-project-session-row"
        itemKey={(session, index) => `${session.label}:${session.last_activity}:${index}`}
        renderItem={(session) => (
          <>
            <span className="sd-collection-primary sd-session-summary">
              <span>{session.label}</span>
              <span className="sd-collection-meta">{fmt.datetimeShort(session.last_activity, ctx)}</span>
            </span>
            <span>{fmt.usd2(session.cost_usd)} · {fmt.tokens(session.total_tokens)}</span>
          </>
        )}
      />
    </div>
  );
}

function CodexBlockDetailView({ d }: { d: CodexBlockDetailBody }) {
  const display = useDisplayTz();
  const ctx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  // #769 S9 QA P1 — the partial block payload omits `forecast`,
  // `observations`, `milestones` and `freshness`, and the view read the
  // forecast unguarded: on a generation whose Codex project metadata is
  // incomplete, `fmt.pct1(d.forecast.projected_percent)` threw
  // `TypeError: Cannot read properties of undefined`, no `role="dialog"`
  // mounted, and the error boundary told the user the build had changed under
  // the tab — which is false, because nothing updated and the build is
  // coherent. Guard all four, not only the one that crashed.
  const models = d.model_breakdowns ?? [];
  const observations = d.observations ?? [];
  const milestones = d.milestones ?? [];
  const freshness = d.freshness ?? 'unavailable';
  const forecast = d.forecast ?? null;
  // #1074 — set only when the whole window is one model's separate limit.
  const pool = d.model_scoped ? d.model_pool ?? null : null;
  const modelPools = d.model_pools ?? [];
  return (
    <div className="sd-codex-block modal-content" data-testid="codex-block-detail">
      {/* The same disclosure the project sibling renders on the same
          generation, so a partial block is a stated limitation above real
          figures rather than a blank panel or an error card. */}
      {d.metadata_availability === 'partial' ? <p className="sd-note">{d.metadata_reason}</p> : null}
      <div className="m-chipstrip">
        <span className="msess-badge sd-project-label" title={d.label}>{d.label}</span>
        <span className={`m-pill ${providerAccentClass('codex')}`}>Codex</span>
        <span className={`m-pill ${d.is_active ? 'accent-green' : 'm-unavailable'}`}>{d.is_active ? 'Active' : 'Complete'}</span>
        <span className="m-pill accent-cyan">{freshness}</span>
      </div>
      {pool != null ? (
        <p className="sd-note" data-testid="codex-block-pool-note">
          This window is the {pool} limit only, not account usage. The cost covers the Codex activity counted in this window.
        </p>
      ) : null}
      <div className="m-hero cols-3">
        <div className="m-kv kv-dur"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#activity" /></svg><div><div className="v">{fmt.pct0(d.current_percent)}</div><div className="lbl">{pool != null ? `${pool} usage` : 'Current usage'}</div></div></div>
        <div className="m-kv kv-cost"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#dollar" /></svg><div><div className="v">{fmt.usd2(d.cost_usd ?? null)}</div><div className="lbl">Retained cost</div></div></div>
        <div className="m-kv kv-proj"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#trending-up" /></svg><div><div className="v">{fmt.pct1(forecast?.projected_percent ?? null)}</div><div className="lbl">Projected at reset</div><div className="sub">{forecast?.status ?? 'unavailable'}</div></div></div>
      </div>
      <div className="msess-ts sd-block-ts">
        <svg className="icon" aria-hidden="true"><use href="/static/icons.svg#calendar" /></svg>
        <div><span className="k">window</span><span className="v">{fmt.datetimeShort(d.start_at ?? null, ctx)} → {fmt.datetimeShort(d.end_at ?? d.resets_at, ctx)}</span></div>
        <div><span className="k">resets</span><span className="v">{fmt.datetimeShort(d.resets_at, ctx)}</span></div>
      </div>
      {modelPools.length > 0 ? (
        <>
          <h3 className="m-sec sec-5h"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#layers" /></svg>Model-specific limits</h3>
          <p className="sd-progression-summary">Separate limits over the same window. They are not part of the usage above.</p>
          <BoundedCollection
            items={modelPools}
            initial={8}
            noun="model-specific limits"
            empty="No model-specific limits."
            rowTestId="codex-block-model-limit-row"
            itemKey={(limit) => limit.model_pool}
            renderItem={(limit) => (
              <>
                <span className="sd-collection-primary">{limit.model_pool}</span>
                <span>{fmt.pct0(limit.current_percent)}</span>
              </>
            )}
          />
        </>
      ) : null}
      <h3 className="m-sec sec-costm"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#pie-chart" /></svg>Models</h3>
      <CodexModelCollection rows={models} rowTestId="codex-block-model-row" />
      <h3 className="m-sec sec-prog"><svg className="icon" aria-hidden="true"><use href="/static/icons.svg#activity" /></svg>Quota progression</h3>
      <p className="sd-progression-summary">{observations.length} observations · {milestones.length} milestones</p>
      <h4 className="sd-subsection-title">Observations</h4>
      <BoundedCollection
        items={observations}
        initial={8}
        noun="observations"
        empty="No retained quota observations are available."
        rowTestId="codex-block-observation-row"
        itemKey={(observation, index) => `${observation.captured_at}:${index}`}
        renderItem={(observation) => (
          <>
            <span className="sd-collection-primary sd-observation-time">{fmt.datetimeShort(observation.captured_at, ctx)}</span>
            <span className="sd-observation-value">{fmt.pct1(observation.used_percent)}</span>
            <span className="sd-observation-track" aria-hidden="true"><span style={{ width: `${Math.max(0, Math.min(100, observation.used_percent))}%` }} /></span>
          </>
        )}
      />
      <h4 className="sd-subsection-title">Milestones</h4>
      <BoundedCollection
        items={milestones}
        initial={8}
        noun="milestones"
        empty="No quota milestones were crossed in this window."
        rowTestId="codex-block-milestone-row"
        itemKey={(milestone, index) => `${milestone.percent}:${milestone.captured_at}:${index}`}
        renderItem={(milestone) => (
          <>
            <span className="sd-collection-primary">Crossed {fmt.pct0(milestone.percent)}</span>
            <span>{fmt.datetimeShort(milestone.captured_at, ctx)}</span>
          </>
        )}
      />
    </div>
  );
}
