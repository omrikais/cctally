import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { dispatch, getState, subscribeStore } from '../store/store';
import { openShareModal } from '../store/shareSlice';
import { useDisplayTz } from '../hooks/useDisplayTz';
import { Modal } from './Modal';
import { BlockTimeline, RETAINED_FACTS_NOTE_ID } from './BlockTimeline';
import { BLOCK_COST_NOTE_ID, BlockCostNote, blockCostNote } from './BlockCostNote';
import { ShareIcon } from '../components/ShareIcon';
import { ZoneTag } from '../components/ZoneTag';
import { fmt, roundIsoToTenMinutes, type FmtCtx } from '../lib/fmt';
import { ModelCostBars } from './ModelCostBars';
import type { BlockDetail } from '../types/envelope';

// SSE-driven live updates: same lifecycle as SessionModal.tsx — refetch
// /api/block/:start_at on each new snapshot.generated_at, with stale-
// while-revalidate semantics, 404-grace, bound-id stability, and the
// `data == null` interrupt-and-retry guard. See SessionModal for the
// canonical comments — this file repeats only the load-bearing ones.
//
// #1168: the block can also stop matching the listing it was opened from
// (409). What was loaded then stays, without the parts that look live, under
// a note that says so, until a later answer replaces it.
const STALE_BLOCK = "This block's details no longer match the listing. Check the updated Blocks panel.";

function useGeneratedAt(): string {
  return useSyncExternalStore(
    subscribeStore,
    () => getState().snapshot?.generated_at ?? '',
  );
}

function fmtElapsed(detail: BlockDetail, nowIso: string): string {
  const startMs = Date.parse(detail.start_at);
  const endRef = detail.is_active
    ? (Date.parse(nowIso) || Date.now())
    : (detail.actual_end_at
       ? Date.parse(detail.actual_end_at)
       : Date.parse(detail.end_at));
  const minutes = Math.max(0, Math.floor((endRef - startMs) / 60000));
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return `${h}h ${String(m).padStart(2, '0')}m`;
}

function fmtWindow(start: string, end: string, ctx: FmtCtx): string {
  // F1: was `toISOString().slice(11,16) + ' UTC'` — replaced with the
  // tz-aware `fmt.timeHHmm`, which appends the suffix from
  // ctx.offsetLabel. Both ends carry the suffix so the rendered text
  // remains readable when copied without surrounding context.
  // Both ends round to the nearest 10-min boundary (reset-jitter
  // normalization) so the window matches the panel/title; the raw
  // `start_at` still drives the block lookup elsewhere (issue #76).
  return `${fmt.timeHHmm(roundIsoToTenMinutes(start), ctx)} → ${fmt.timeHHmm(roundIsoToTenMinutes(end), ctx)}`;
}

export function BlockModal() {
  const startAt = useSyncExternalStore(subscribeStore,
                                        () => getState().openBlockStartAt);
  const blockKey = useSyncExternalStore(subscribeStore,
                                         () => getState().openBlockKey);
  // The start and the listing's key together identify the block.
  const url = startAt
    ? `/api/block/${encodeURIComponent(startAt)}${
      blockKey ? `?key=${encodeURIComponent(blockKey)}` : ''}`
    : null;
  const generatedAt = useGeneratedAt();
  const display = useDisplayTz();
  const ctx: FmtCtx = { tz: display.resolvedTz, offsetLabel: display.offsetLabel };
  const [data, setData] = useState<BlockDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  // The snapshot instant of the last successful answer.
  const [loadedAt, setLoadedAt] = useState('');
  const lastResolvedIdRef = useRef<string | null>(null);
  const consecutive404Ref = useRef(false);
  const resolvedIdRef = useRef<string | null>(null);

  useEffect(() => {
    resolvedIdRef.current = url;
    consecutive404Ref.current = false;
  }, [url]);

  useEffect(() => {
    const id = resolvedIdRef.current;
    if (!id) {
      setLoading(false);
      setError('No block bound.');
      setData(null);
      lastResolvedIdRef.current = null;
      return;
    }
    // Same data == null clause as SessionModal — see the canonical comment
    // there for why this is load-bearing.
    const isInitialFetch = lastResolvedIdRef.current !== id || data == null;
    lastResolvedIdRef.current = id;
    if (isInitialFetch) {
      setLoading(true);
      setError(null);
      setStale(false);
      setData(null);
    }
    const ctl = new AbortController();
    fetch(id, { signal: ctl.signal })
      .then(async (r) => {
        if (r.status === 404) {
          if (isInitialFetch || consecutive404Ref.current) {
            setLoading(false);
            setError('Block not found (the cache may have rolled forward).');
            setData(null);
          }
          consecutive404Ref.current = true;
          return;
        }
        if (r.status === 409) {
          consecutive404Ref.current = false;
          if (isInitialFetch) {
            setLoading(false);
            setError(STALE_BLOCK);
          } else {
            setStale(true);
          }
          return;
        }
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const json = (await r.json()) as BlockDetail;
        consecutive404Ref.current = false;
        setData(json);
        setLoadedAt(generatedAt);
        setStale(false);
        setError(null);
        setLoading(false);
      })
      .catch((err) => {
        if ((err as DOMException).name === 'AbortError') return;
        consecutive404Ref.current = false;
        if (isInitialFetch) {
          setError('Failed to load: ' + (err as Error).message);
          setLoading(false);
        }
      });
    return () => ctl.abort();
  }, [url, generatedAt]);

  const title = data ? (
    <>
      {data.anchor === 'heuristic' ? '~ ' : ''}Block · {data.label}{' '}
      <ZoneTag tz={ctx.tz} />
    </>
  ) : 'Block';

  return (
    <Modal
      title={title}
      accentClass="accent-blue"
      cardClassName="block-modal-card"
      headerExtras={
        <ShareIcon
          panel="blocks"
          placement="modal"
          triggerId="block-modal"
          onClick={() => dispatch(openShareModal('blocks', 'block-modal'))}
        />
      }
    >
      <section className="modal-block">
        {loading ? (
          <div className="modal-loading">Loading block detail…</div>
        ) : null}
        {error ? <div className="modal-error">{error}</div> : null}
        {!loading && !error && data
          ? (
            <BlockContent
              detail={data}
              stale={stale}
              generatedAt={stale ? loadedAt : generatedAt}
              ctx={ctx}
            />
          )
          : null}
      </section>
    </Modal>
  );
}

function BlockContent({
  detail, stale, generatedAt, ctx,
}: {
  detail: BlockDetail; stale: boolean; generatedAt: string; ctx: FmtCtx;
}) {
  const live = detail.is_active && !stale;
  // The note describes the retained headline/token facts, independently of
  // whether the block is currently active. Active retained blocks can expose
  // computed projection detail beside those frozen figures, so the note is
  // deliberately not attached to the whole hero or modal.
  const retainedFactsNoteId = detail.facts_source === 'retained'
    ? RETAINED_FACTS_NOTE_ID
    : undefined;
  const costNote = blockCostNote(detail, ctx);

  return (
    <div className="modal-content">
      {stale ? (
        <p className="mblock-stale-note" role="status">{STALE_BLOCK}</p>
      ) : null}
      <div className="m-chipstrip">
        {live ? (
          <span className="m-pill accent-green">● Active</span>
        ) : null}
        {detail.anchor === 'heuristic' ? (
          <span className="m-pill accent-amber">~ heuristic anchor</span>
        ) : null}
        <span className="m-pill accent-blue">
          {fmtWindow(detail.start_at, detail.end_at, ctx)}
        </span>
        <ZoneTag tz={ctx.tz} />
        <span className="m-pill">
          {detail.entries_count.toLocaleString('en-US')}{' '}
          {detail.entries_count === 1 ? 'entry' : 'entries'}
        </span>
      </div>

      <div className={'m-hero ' + (live ? 'cols-4' : 'cols-3')}>
        <div
          className="m-kv kv-cost"
          role="group"
          aria-label={`Total cost: ${fmt.usd2(detail.cost_usd)}`}
          aria-describedby={costNote == null
            ? retainedFactsNoteId
            : `${BLOCK_COST_NOTE_ID} ${RETAINED_FACTS_NOTE_ID}`}
        >
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#dollar" />
          </svg>
          <div>
            <div className="v">{fmt.usd2(detail.cost_usd)}</div>
            <div className="lbl">Total cost</div>
          </div>
        </div>
        <div className="m-kv kv-dur">
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#clock" />
          </svg>
          <div>
            <div className="v">{fmtElapsed(detail, generatedAt)}</div>
            <div className="lbl">Elapsed</div>
          </div>
        </div>
        <div
          className="m-kv"
          role="group"
          aria-label={`Total tokens: ${detail.total_tokens.toLocaleString('en-US')}`}
          aria-describedby={retainedFactsNoteId}
        >
          <svg className="icon" aria-hidden="true">
            <use href="/static/icons.svg#hash" />
          </svg>
          <div>
            <div className="v">{detail.total_tokens.toLocaleString('en-US')}</div>
            <div className="lbl">Total tokens</div>
          </div>
        </div>
        {live ? (
          <div className="m-kv kv-proj">
            <svg className="icon" aria-hidden="true">
              <use href="/static/icons.svg#crystal-ball" />
            </svg>
            <div>
              <div className="v">
                {detail.projection
                  ? fmt.usd2(detail.projection.total_cost_usd)
                  : '—'}
              </div>
              <div className="lbl">
                Projected
                {detail.projection
                  ? ` · ${detail.projection.remaining_minutes} min left`
                  : ''}
              </div>
            </div>
          </div>
        ) : null}
      </div>

      <BlockCostNote text={costNote} />

      <BlockTimeline
        detail={stale ? { ...detail, is_active: false, projection: null } : detail}
      />

      <h3 className="m-sec sec-tok">
        <svg className="icon" aria-hidden="true">
          <use href="/static/icons.svg#hash" />
        </svg>
        Tokens
      </h3>
      <div className="msess-tok-grid mblock-tok-grid">
        <div
          className="msess-tok-tile"
          role="group"
          aria-label={`Input: ${detail.input_tokens.toLocaleString('en-US')}`}
          aria-describedby={retainedFactsNoteId}
        >
          <div className="lbl">Input</div>
          <div className="n">{detail.input_tokens.toLocaleString('en-US')}</div>
        </div>
        <div
          className="msess-tok-tile"
          role="group"
          aria-label={`Output: ${detail.output_tokens.toLocaleString('en-US')}`}
          aria-describedby={retainedFactsNoteId}
        >
          <div className="lbl">Output</div>
          <div className="n">{detail.output_tokens.toLocaleString('en-US')}</div>
        </div>
        <div
          className="msess-tok-tile"
          role="group"
          aria-label={`Cache create: ${detail.cache_creation_tokens.toLocaleString('en-US')}`}
          aria-describedby={retainedFactsNoteId}
        >
          <div className="lbl">Cache create</div>
          <div className="n">{detail.cache_creation_tokens.toLocaleString('en-US')}</div>
        </div>
        <div
          className="msess-tok-tile"
          role="group"
          aria-label={`Cache read: ${detail.cache_read_tokens.toLocaleString('en-US')}`}
          aria-describedby={retainedFactsNoteId}
        >
          <div className="lbl">Cache read</div>
          <div className="n">{detail.cache_read_tokens.toLocaleString('en-US')}</div>
        </div>
        {detail.cache_hit_pct != null ? (
          <div
            className="msess-tok-tile cache-hit"
            role="group"
            aria-label={`Cache hit %: ${detail.cache_hit_pct.toFixed(1)}%`}
            aria-describedby={retainedFactsNoteId}
          >
            <div className="lbl">Cache hit %</div>
            <div className="n">{detail.cache_hit_pct.toFixed(1)}%</div>
            <div className="bar">
              <div className="fill"
                   style={{ width: Math.min(100, Math.max(0, detail.cache_hit_pct)) + '%' }} />
            </div>
          </div>
        ) : null}
      </div>

      {detail.models.length > 0 ? (
        <>
          <h3 className="m-sec sec-costm">
            <svg className="icon" aria-hidden="true">
              <use href="/static/icons.svg#pie-chart" />
            </svg>
            Cost by model
          </h3>
          {/* #260 — shared ModelCostBars (History / Session / Projects parity),
              replacing the bespoke segmented bar + legend. `detail.models` is
              already a cost-descending ModelCostRow[] carrying the friendly
              `display`, so it maps straight through. */}
          <ModelCostBars
            rows={detail.models.map((m) => ({
              model: m.model,
              cost_usd: m.cost_usd,
              label: m.display,
            }))}
          />
        </>
      ) : null}

      {live && detail.burn_rate && detail.projection ? (
        <>
          <h3 className="m-sec sec-burn">
            <svg className="icon" aria-hidden="true">
              <use href="/static/icons.svg#crystal-ball" />
            </svg>
            Burn rate &amp; projection
          </h3>
          <div className="mblock-burn">
            <div className="row">
              <span className="k">Burn rate</span>
              <span className="v amber">{fmt.usd2(detail.burn_rate.cost_per_hour)}</span>
              <span className="dim">/ hr</span>
              <span className="sep">·</span>
              <span className="v cyan">
                {Math.round(detail.burn_rate.tokens_per_minute).toLocaleString('en-US')}
              </span>
              <span className="dim">tok / min</span>
            </div>
            <div className="row">
              <span className="k">Projection</span>
              <span className="v amber">{fmt.usd2(detail.projection.total_cost_usd)}</span>
              <span className="dim">total</span>
              <span className="sep">·</span>
              <span className="v cyan">
                {detail.projection.total_tokens.toLocaleString('en-US')}
              </span>
              <span className="dim">tok</span>
              <span className="sep">·</span>
              <span className="v">{detail.projection.remaining_minutes} min</span>
              <span className="dim">remaining</span>
            </div>
          </div>
        </>
      ) : null}
    </div>
  );
}
