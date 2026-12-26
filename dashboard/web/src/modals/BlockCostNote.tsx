import { fmt, type FmtCtx } from '../lib/fmt';
import type { BlockCostCoverage } from '../types/envelope';

export const BLOCK_COST_NOTE_ID = 'block-cost-coverage-note';

// #876 — how much of its window a retained block's cost covers. Null when the
// server makes no statement (a computed block, or a basis this client does not
// know), and when the last reading is at the reset, so nothing was left out.
export function blockCostNote(
  { cost_basis, last_observed_at, end_at }: BlockCostCoverage & { end_at: string },
  ctx: FmtCtx,
): string | null {
  if (cost_basis === 'windowEnd') return "Counts usage through the window's end";
  if (cost_basis !== 'lastObservation' || !last_observed_at
    || Date.parse(last_observed_at) >= Date.parse(end_at)) return null;
  return `Counts usage up to the last reading, ${fmt.timeHHmm(last_observed_at, ctx)}`;
}

export function BlockCostNote({ text }: { text: string | null }) {
  if (text == null) return null;
  return <p className="mblock-cost-note" id={BLOCK_COST_NOTE_ID}>{text}</p>;
}
