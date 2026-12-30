// ProjectsPanel — ONE ranked leaderboard of the top projects, with inline
// provider attribution under All (#312 §7.3: All "presents provider
// attribution within the shared ranking language; it does not render a second
// unframed projects table"). Click a row to drill into that project; click the
// panel chrome to open the modal un-targeted. See spec §5.2 (envelope shape)
// and §4.1 (cross-nav routing).
//
// The ranking's PERIOD differs by selection, and the header says which:
//   - Claude → the current subscription week, and it still says "this week".
//   - All    → one shared absolute range, folded identically for both
//              providers and published at `sources.all.data.aggregates.range`
//              (#556 S2 §3.2). Before that range existed, this panel printed
//              "(N this week)" over a ranking whose Claude leg covered a week
//              and whose Codex leg covered roughly thirty days.
//
// The PERCENTAGE also differs by selection and is named in one legend, on
// every tab (§4.2): a share of the week's quota under Claude, a share of the
// ranked cost otherwise.
//
// States, in precedence order:
//   - hydrating                → loading skeleton (#278 §1.4).
//   - projects envelope null, or a withheld aggregate, during a cache repair
//     (`sync_failure.kind` is `maintenance_active`) → the same loading
//     skeleton, no text: the repair forbids reading cache.db, the one store
//     the leg reads, and it finishes by itself (#787 / #861 revision 35,
//     round 10). The same holds while the server will retry a failed read
//     by itself (`projects_retry_pending`), on the Claude tab and on an All
//     ranking the Claude read withheld; never on the Codex tab (#1156 §5.7).
//   - projects envelope null   → "Projects data unavailable" panel-empty.
//   - a withheld aggregate     → its own copy, naming what is missing (§3.7).
//   - rows array empty         → "No project activity ..." panel-empty.
//
// null percentage renders as em-dash (—): the total is zero, so the share is
// undefined; mirrors the kernel's null emission.
import { useSyncExternalStore, type CSSProperties, type MouseEvent } from 'react';
import { useScopedSnapshot } from '../hooks/useScopedSnapshot';
import { dispatch, getState, subscribeStore } from '../store/store';
import { PanelGrip } from '../components/PanelGrip';
import { PanelReadFailure } from '../components/PanelReadFailure';
import { PanelSkeleton } from '../components/PanelSkeleton';
import { ShareIcon } from '../components/ShareIcon';
import { ExpandButton } from '../components/ExpandButton';
import { openShareModal } from '../store/shareSlice';
import { cardRegionClick } from '../lib/cardRegion';
import { CostFigure } from '../components/AntigravityFigures';
import { emptyCopy } from '../lib/antigravity';
import { fmt } from '../lib/fmt';
import {
  panelReadState,
  presentationProjects,
  presentationProviders,
  type ProjectPresentationRow,
} from '../lib/dashboardPresentation';
import { formatSpan } from '../lib/projectWindow';
import { withheldMessage } from '../lib/withheldCopy';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { warningForDomain } from '../lib/sourceGating';
import { compositionText } from '../lib/allComposition';
import type { SourceName } from '../lib/providers';
import { providerIsDecorated } from '../store/accountFocus';
import { PROJECTS_MERGED_ACCOUNTS_NOTE } from '../lib/projectsColumns';
import { DegradedChip } from './sourcePanel';
import { ProjectLabel } from '../components/ProjectLabel';

const TOP_N = 5;

// Some of the row's calls are not in its cost.
const isPartial = (row: ProjectPresentationRow) =>
  row.cost == null || (row.antigravity?.unpriced_calls ?? 0) > 0;

// #846 M2. The one new dashboard string, carried as the client's own copy.
// The server keeps the whole warning-code vocabulary; this panel keys on the
// TYPED physical-source state instead, because a warning code says which
// domain complained and the carrier says what the build established.
const CODEX_METADATA_RETRY_NOTE =
  'Project metadata could not be read for this build; it will retry on the next refresh.';

// #294 S5 — source-aware wrapper. Claude = legacy leaderboard (unchanged);
// Codex = native qualified-attribution table; All = provider sections
// (identical labels across providers stay distinct rows — different keys).
export function ProjectsPanel() {
  const env = useScopedSnapshot();
  const activeSource = useSyncExternalStore(subscribeStore, () => getState().activeSource);
  const projected = presentationProjects(env, activeSource);
  const rows = projected.state === 'available' ? projected.rows : [];
  const isUnavailable = projected.state === 'unavailable';
  // #846 §4.8 — NEVER on the warning code. Emptiness of the Codex rows is a
  // server invariant (§4.6 rule 1) and is tested on the server, so it is not
  // part of this selector: the panel discloses the state, it does not infer it.
  const codexMetadataTransient =
    env?.sources?.codex?.metadata_health?.state === 'transient_read_failure';
  const disclosesCodexMetadata =
    codexMetadataTransient && (activeSource === 'codex' || activeSource === 'all');
  // §3.7 — a withheld aggregate is its OWN state, distinct from both "no
  // activity" and "restart the dashboard". Rendering it as either would report
  // a range problem as emptiness or as a broken instance.
  const withheld = projected.state === 'withheld' ? projected : null;
  const display = useDisplayTz();
  const range = projected.state === 'available' ? projected.range : null;
  // §4.4 — the resolved dates, or null when no range was published. A null
  // span falls back to a period-free phrase rather than naming one nothing
  // established.
  const rangeSpan = formatSpan(
    range == null ? null : { startAt: range.start_at, endAt: range.end_at },
    { tz: display.resolvedTz, offsetLabel: display.offsetLabel },
    // The published `end_at` is already `now_utc` and legitimately TRAILS the
    // clock on an idle tick (§3.6), so the clamp is a no-op here in practice.
    // It is passed anyway so every span-stating surface goes through the same
    // rule and none can drift into naming a future day.
    { clampEndTo: env?.generated_at },
  );
  // §4.2 — one legend for the percentage slot, on EVERY tab. The
  // recomputation was never All-specific: the Codex tab already showed a
  // share of cost in the slot the Claude tab uses for a share of quota.
  const metricName = activeSource === 'claude' ? 'share of quota'
    : rows.some(isPartial) ? 'share of known cost' : 'share of cost';
  // #278 §1.4: during the cheap first-paint seed the projects envelope is
  // still null / empty; show a loading skeleton instead of the "restart the
  // dashboard" / "no activity" copy, which would wrongly imply a broken instance.
  const hydrating = presentationProviders(env, activeSource).hydrating;
  const projectWarning = warningForDomain(
    presentationProviders(env, activeSource).warnings,
    'projects',
  );
  // #278 Theme A (ui-qa P3): mirror CacheReportPanel's header — while hydrating
  // with no data yet, the sub-label reads "(loading)" instead of the misleading
  // final-state "(unavailable)" (which re-implies a broken instance) or
  // "(0 this week)". Flips off automatically once the panel hydrates.
  // #787 / #861 revision 35: a dashboard started during a cache repair has no
  // Projects envelope until the repair ends, and the published sync status
  // already names the repair (the header chip renders it). The panel waits on
  // it like a first paint rather than telling the user to restart a dashboard
  // that will fill in by itself. A withheld aggregate waits the same way
  // (round 10): on a dashboard started during a repair the All aggregate is
  // withheld because the Claude projects envelope is absent, and its copy
  // ("...does not publish the combined ranking. Reload...") named the wrong
  // cause and an action that cannot help until the repair ends. Empty rows
  // keep their own copy, and outside a repair a withheld aggregate keeps its.
  // #1156 §5.7: a failed Projects read that the server's periodic publisher
  // will retry by itself (`projects_retry_pending`) waits the same way, where
  // the miss is the Claude read's: the Claude tab, and an All ranking withheld
  // for the Claude fold or missing its Claude rows. The Codex tab reads no
  // Claude input, and `--no-sync` never sends the flag, so both keep their copy.
  const retryCoversView = activeSource === 'claude'
    || (activeSource === 'all' && (
      withheld?.code === 'claude_fold_failed'
      || presentationProviders(env, activeSource).claude?.projects.aggregate?.rows == null
    ));
  const awaitingRecovery = (isUnavailable || withheld != null) && (
    env?.sync_failure?.kind === 'maintenance_active'
    || (env?.projects_retry_pending === true && retryCoversView)
  );
  // #1179 — a read the server reports as failed is retried or repeated by Sync
  // now, so neither a restart nor an endless skeleton is the right answer.
  const failedRead = isUnavailable
    ? panelReadState(env, activeSource, 'projects').find((read) => read.status === 'failed')
    : undefined;
  const showLoadingSub = (hydrating && rows.length === 0 && failedRead == null)
    || awaitingRecovery;

  // ShareIcon + PanelGrip render in BOTH the populated and the
  // unavailable-envelope branches per spec §2.6 ("ShareIcon still
  // visible"). The header parity also restores the folder icon and
  // row-count sub-span across both branches; only the panel-body
  // content varies.
  const header = (
    <div className="panel-header" style={{ justifyContent: 'space-between' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
        {/* `panel-title-main` keeps the icon on the heading's first line. It
            is `display: contents` except in the desktop Projects header, where
            it is a nowrap title row, so when the title group wraps only the
            degraded chip moves to the next line, never the heading away from
            its icon (#1111). That row is one inline formatting context, so a
            wrapped count sub starts flush under the icon, and the header
            actions move to their own row only when the title cannot fit
            beside them (#1113). */}
        <span className="panel-title-main">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#folder" />
          </svg>
          {/* The h2 carries the COUNT and nothing else under a shared range.
              Measured at 390px, with the range and the composition inside it:
              clientWidth 174px against scrollWidth 385px, under the mobile
              `white-space: nowrap` / `text-overflow: ellipsis` rule — so it
              rendered "Projects (41 projects…" and cut away the resolved range,
              which is the entire point of this change. The range and the
              composition moved to `.panel-range-note` below, a full-width
              line that wraps. Neither was shortened; the h2 was. Weekly,
              Monthly, Blocks and Daily now use the SAME class for the same
              reason, which is why it is named for panels and not for this
              panel. */}
          {/* `is-status` (#787 / #861 rounds 9 and 9b): every non-count sub,
              "(loading)", "(withheld)" and "(unavailable)", wraps like a count
              above 640px. The "partial" chip renders beside any of them, and at
              1440 the one-line heading read "Projects (…"; "(unavailable)" was
              cut even without the chip. */}
          <h2 className={showLoadingSub || projected.state !== 'available' ? 'is-status' : 'has-count'}>
            Projects{' '}
            <span className="sub">
              {showLoadingSub
                ? '(loading)'
                : withheld
                  ? '(withheld)'
                  : isUnavailable
                    ? '(unavailable)'
                    : activeSource === 'claude'
                      ? `(${rows.length} this week)`
                      : `(${rows.length} ${rows.length === 1 ? 'project' : 'projects'})`}
            </span>
          </h2>
        </span>
        {projectWarning && <DegradedChip gate={{ mode: 'degraded', warning: projectWarning, noSuccessYet: false }} />}
      </div>
      <div className="panel-header-actions">
        <ShareIcon
          panel="projects"
          placement="panel"
          triggerId="projects-panel"
          onClick={() =>
            dispatch(openShareModal('projects', 'projects-panel'))
          }
        />
        <ExpandButton
          label="Projects"
          onOpen={() => dispatch({ type: 'OPEN_MODAL', kind: 'projects' })}
        />
        <PanelGrip />
      </div>
    </div>
  );

  if (isUnavailable || withheld) {
    return (
      <section
        className="panel accent-magenta"
        id="panel-projects"
        data-panel-kind="projects"
        data-source={activeSource}
        role="region"
        aria-label="Projects panel"
      >
        {header}
        <div className="panel-body projects-body">
          {/* HYDRATING IS TESTED FIRST, and the order is the whole point. The
              store's initial snapshot is null while `activeSource` is
              persisted, so a user whose last selection was All renders once
              before the bootstrap response arrives — and
              `presentationProjects(null, 'all')` synthesizes `rows_absent` for
              that null envelope. Testing `withheld` first therefore opened a
              cold load with "This page is talking to a server that does not
              publish the combined ranking", naming a server-version problem
              that does not exist and prescribing an action. #278 §1.4 added
              this branch precisely so a first paint shows a skeleton rather
              than copy implying a broken instance. */}
          {(hydrating && failedRead == null) || awaitingRecovery ? (
            <PanelSkeleton />
          ) : withheld ? (
            <div className="panel-empty panel-withheld" data-withheld-code={withheld.code}>
              {withheldMessage(withheld, 'ranking')}
            </div>
          ) : failedRead ? (
            <PanelReadFailure
              source={failedRead.source} noun="projects"
              retrying={failedRead.retrying} hasRows={false}
            />
          ) : (
            <div className="panel-empty">
              {emptyCopy(env, activeSource, 'Projects data unavailable — restart the dashboard.')}
            </div>
          )}
        </div>
      </section>
    );
  }

  const top = rows.slice(0, TOP_N);
  const tail = rows.slice(TOP_N);
  const tailCost = tail.some((r) => r.cost != null)
    ? tail.reduce((s, r) => s + (r.cost ?? 0), 0) : null;
  // tailPctRaw treats null attributed_pct as 0 — fine for "+N more"
  // rollup semantics where the sum represents the visible share of
  // attributed_pct (null rows by definition contribute no attribution).
  const tailPctRaw = tail.reduce<number>((s, r) => s + (r.pct ?? 0), 0);
  // div-by-zero guard: when the top row's cost is 0 the bar widths
  // collapse to 0% (visually empty); never divide by 0 directly.
  const leaderCost = top[0]?.cost || 1;

  // The header's sub-line: the resolved range, and — under All only — the
  // composition. `by provider` describes nothing on a single-provider tab, so
  // the Codex tab states its range alone; the Claude tab states neither,
  // because its ranking is the subscription week its h2 already names.
  const noteParts = [
    rangeSpan,
    activeSource === 'all' ? 'by provider' : null,
    activeSource === 'all' ? compositionText(env).missing : null,
  ].filter((part): part is string => part != null);
  const rangeNote = activeSource === 'claude' || noteParts.length === 0
    ? null
    : <div className="panel-range-note">{noteParts.join(' · ')}</div>;

  // #620 S1 D1 — where this panel remains a single merged fold across a
  // provider's accounts, it says so. The dashboard publishes `account_scopes`
  // for Codex only, so a Claude install with more than one real account has no
  // way to narrow this ranking at all, and the rule was true, enforced in the
  // server arithmetic, and stated nowhere a reader could see it. The gate is
  // the R8 decoration signal: below two real accounts nothing is merged, and
  // the sentence would describe a fold that is not happening.
  //
  // The SELECTION gates it too. The sentence names a Claude fold, and the
  // Codex tab ranks Codex projects — so on that tab it would describe a
  // population the figures beneath it are not computed over. Under All the
  // ranking does fold every Claude account into one row set, so it stays.
  const mergedNote = (activeSource === 'claude' || activeSource === 'all') && providerIsDecorated(env, 'claude')
    ? (
      <div className="panel-range-note projects-merged-note">
        {PROJECTS_MERGED_ACCOUNTS_NOTE}
      </div>
    )
    : null;

  const onPanelClick = () => {
    dispatch({ type: 'OPEN_MODAL', kind: 'projects' });
  };

  const openRow = (source: SourceName, key: string) => {
    if (source === 'claude' && activeSource === 'claude') {
      dispatch({ type: 'OPEN_MODAL', kind: 'projects', projectKey: key });
    } else {
      dispatch({ type: 'OPEN_SOURCE_DETAIL', source, resource: 'project', key });
    }
  };
  const onRowClick = (source: SourceName, key: string) => (e: MouseEvent) => {
    e.stopPropagation();
    openRow(source, key);
  };

  // §4.5 — the accessible name carries the cost and the NAMED percentage. The
  // comment on the cost bar used to assert the row already named them; it did
  // not, and the bar is the only other thing in the row that could have.
  const rowAccessibleName = (r: (typeof rows)[number]): string => {
    const figures = `${r.cost == null ? 'no known cost'
      : `${isPartial(r) ? 'at least ' : ''}${fmt.usd2(r.cost)}`}, ${
      r.pct == null ? `no ${metricName}` : `${fmt.pct0(r.pct)} ${metricName}`
    }`;
    return activeSource === 'claude'
      ? `Open Projects modal for ${r.key}: ${figures}`
      : `Open ${r.source} project details: ${r.label}: ${figures}`;
  };

  return (
    <section
      className="panel accent-magenta"
      id="panel-projects"
      data-panel-kind="projects"
      data-source={activeSource}
      role="region"
      aria-label="Projects panel"
      onClick={cardRegionClick(onPanelClick)}
    >
      {header}
      {rangeNote}
      {mergedNote}
      <div className="panel-body projects-body">
        {rows.length === 0 ? (
          hydrating ? (
            <PanelSkeleton />
          ) : (
            <div className="panel-empty" data-codex-metadata-transient={
              disclosesCodexMetadata ? 'true' : undefined
            }>
              {/* On the Codex tab the transient state REPLACES the generic
                  empty sentence; on All it becomes the empty-body sentence
                  only when no provider has rows, which is this branch. The
                  Claude tab never reaches it. */}
              {disclosesCodexMetadata
                ? CODEX_METADATA_RETRY_NOTE
                : activeSource === 'claude'
                  ? 'No project activity yet this week.'
                  : emptyCopy(env, activeSource, rangeSpan == null
                    ? 'No project activity in this window.'
                    : `No project activity in ${rangeSpan}.`)}
            </div>
          )
        ) : (
          <>
            {/* All tab, with Claude rows still ranked: the state renders as an
                inline panel-body notice BESIDE them rather than replacing the
                ranking, because the Claude half of the ranking is intact. */}
            {disclosesCodexMetadata ? (
              <div
                className="panel-range-note projects-metadata-note"
                data-codex-metadata-transient="true"
              >
                {CODEX_METADATA_RETRY_NOTE}
              </div>
            ) : null}
            <div className="projects-legend" data-card-region-ignore>% = {metricName}</div>
            {top.map((r) => {
              const widthPct = ((r.cost ?? 0) / leaderCost) * 100;
              const barStyle = { '--w': `${widthPct}%` } as CSSProperties;
              const body = (
                <>
                  {/* #923 S2 — base, suffix and (under All) source prefix as
                      spans, so the base truncates and the suffix that tells
                      same-name projects apart never does. Same text as before. */}
                  <span className="name">
                    <ProjectLabel label={r.label} source={activeSource === 'all' ? r.source : undefined} />
                  </span>
                  {/* A5 — decorative cost-relative bar, deliberately hidden.
                      The row's accessible name carries the project, the cost
                      and the NAMED percentage (built above), so the bar
                      conveys nothing new — and its width is cost-vs-leader,
                      NOT the project's usage %, so a progressbar valuenow
                      would mislead. */}
                  <div className="lb-bar" style={barStyle} aria-hidden="true" />
                  <span className="cost"><CostFigure cost={r.cost} antigravity={r.antigravity} /></span>
                  <span className="pct">
                    <span className="pct-value">
                      {r.pct == null ? '—' : fmt.pct0(r.pct)}
                    </span>
                    {/* The metric name reached only the DRILLABLE rows, via
                        their `aria-label`. A non-drillable row has no label
                        (deliberately — it is not a control), so its percentage
                        was announced as a bare number with no unit, and a null
                        one as a bare em-dash. The legend names the metric once
                        for sighted readers; this names it per row for everyone
                        else, in the same words `rowAccessibleName` uses. */}
                    <span className="sr-only">
                      {r.pct == null ? ` no ${metricName}` : ` ${metricName}`}
                    </span>
                  </span>
                </>
              );
              // §3.8a — a row the drill-down route cannot resolve stays in the
              // ranking at its real cost and loses only the interaction. No
              // click handler, no keyboard handler, no `role="button"` and no
              // pointer cursor, so assistive technology is not told there is a
              // control here and nobody is offered a modal that 404s.
              if (!r.drillable) {
                return (
                  <div
                    key={r.key}
                    className="projects-row is-static"
                    data-project-key={r.key}
                    data-drillable="false"
                    data-card-region-ignore
                    title={`${r.label} — no detail view is available for this project in this range`}
                  >
                    {body}
                    {/* WHY there is no detail, as text rather than only as a
                        `title`. A title is not a touch disclosure (recorded in
                        this repository already) and a screen reader does not
                        read one on a non-focusable element, so the reason
                        reached nobody who could not hover. This element is a
                        real second grid line, so it is visible on touch and
                        announced in the row. */}
                    <span className="projects-row-nodrill" data-nodrill-reason>
                      no detail view for this range
                    </span>
                  </div>
                );
              }
              return (
                <div
                  key={r.key}
                  className="projects-row"
                  data-project-key={r.key}
                  data-drillable="true"
                  role="button"
                  tabIndex={0}
                  aria-label={rowAccessibleName(r)}
                  onClick={onRowClick(r.source, r.key)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      // Re-dispatch directly; the e cast in the upstream
                      // plan is unnecessary now that we accept React's
                      // KeyboardEvent here.
                      e.stopPropagation();
                      openRow(r.source, r.key);
                    }
                  }}
                  title={r.label}
                >
                  {body}
                </div>
              );
            })}
            {tail.length > 0 && (
              <div
                className="projects-row tail"
                aria-label={`${tail.length} more projects`}
                data-card-region-ignore
              >
                <span className="name muted">+{tail.length} more</span>
                <div
                  className="lb-bar muted"
                  style={{ '--w': `${((tailCost ?? 0) / leaderCost) * 100}%` } as CSSProperties}
                  aria-hidden="true"
                />
                <span className="cost muted">
                  {tailCost != null && tail.some(isPartial) ? '≥' : ''}{fmt.usd2(tailCost)}
                </span>
                <span className="pct muted">
                  {tailPctRaw === 0 ? '—' : fmt.pct0(tailPctRaw)}
                </span>
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}
