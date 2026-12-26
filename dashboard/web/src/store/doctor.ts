// Which Doctor report the header chip shows (#1221).
//
// Two channels feed the chip's slice: the `doctor` block of every update frame
// and the live `/api/doctor` report that the Doctor modal fetches. The frame's
// block is a server memo, reused for up to 30 s and held longer while a build
// is blocked, so a frame that arrives later can describe an earlier check. The
// report's own `generated_at` decides, never the arrival order or the frame's
// stamp.
import type { Envelope } from '../types/envelope';
import type { DoctorAggregate } from './store';

const NO_REPORT_FINGERPRINT = `sha1:${'0'.repeat(40)}`;

/** Marks a report the Doctor modal fetched; `/api/doctor` sends no fingerprint. */
export const FETCHED_REPORT = 'client-reconcile';

// The block a deferred frame carries while the Doctor cannot run: a current
// stamp, but no report behind it. A gather failure shares the fingerprint and
// carries `_error`; it is the server's answer at its stamp, so it is ordered
// like a report.
function isPlaceholder(doctor: DoctorAggregate): boolean {
  return doctor.fingerprint === NO_REPORT_FINGERPRINT && doctor._error === undefined;
}

// The wire mixes whole seconds and microseconds. `Date.parse` drops the
// microseconds, and an unpadded string sorts `:00Z` after `:00.5Z`.
function stampKey(stamp: string): string | null {
  const m = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?Z$/.exec(stamp);
  return m && `${m[1]}.${(m[2] ?? '').padEnd(6, '0')}`;
}

/** Whether stamp `a` is strictly older than `b`; false when either is unreadable. */
function isOlder(a: string, b: string): boolean {
  const ka = stampKey(a);
  const kb = stampKey(b);
  return ka !== null && kb !== null && ka < kb;
}

/**
 * The chip's next slice for a frame's block. `restart` is null for a frame from
 * the process that sent the last one. Two processes' clocks are not comparable,
 * so a restarted server is believed, except against a report the modal fetched:
 * that one can already come from the new process, and then orders as usual while
 * the new clock is not behind.
 */
export function nextDoctorAggregate(
  held: DoctorAggregate | null,
  incoming: DoctorAggregate | undefined,
  restart: { clockBehind: boolean } | null,
): DoctorAggregate | null {
  if (!incoming) return held;
  if (!held || isPlaceholder(held)) return incoming;
  if (restart && (restart.clockBehind || held.fingerprint !== FETCHED_REPORT)) return incoming;
  if (isPlaceholder(incoming)) return held;
  return isOlder(incoming.generated_at, held.generated_at) ? held : incoming;
}

/** Whether a fetched report stamped `generatedAt` should replace the slice. */
export function fetchedReportIsNewer(
  held: DoctorAggregate | null,
  generatedAt: string,
): boolean {
  if (!held || isPlaceholder(held)) return true;
  if (stampKey(held.generated_at) === null || stampKey(generatedAt) === null) return true;
  return isOlder(held.generated_at, generatedAt);
}

/**
 * The stats.db rebuild sentence for the chip. While a rebuild runs, the server
 * republishes its held block with the old stamp and only this sentence
 * refreshed (#997 D10), so it is read from the deferred (`hydrating`) frame
 * itself. Otherwise it belongs to the report the chip shows. Other loading
 * frames carry an old block unrefreshed, so an absent sentence proves nothing.
 */
export function doctorRebuildWorker(
  held: DoctorAggregate | null,
  snapshot: Envelope | null,
): DoctorAggregate['rebuild_worker'] {
  const live = snapshot?.hydrating ? snapshot.doctor?.rebuild_worker : null;
  if (!live || !held || !snapshot) return held?.rebuild_worker;
  return isOlder(snapshot.generated_at ?? '', held.generated_at) ? held.rebuild_worker : live;
}
