// Doctor aggregate-status chip in the header (spec §6.1).
//
// Reads the `doctor` slice, the newest report from either an update frame
// or the Doctor modal's own fetch (store/doctor.ts, #1221). Renders
// a small OK/WARN/FAIL pill colored by `--accent-green` / `--accent-amber`
// / `--accent-red` to match the existing pill-warn / badge-update palette.
//
// The pill text adapts to the worst severity:
//   ok   → "Doctor"
//   warn → "Doctor · N warn"     (when no failures)
//   fail → "Doctor · N fail"     (suppresses warn count for clarity)
//
// Clicking the chip opens the DoctorModal via OPEN_DOCTOR_MODAL — the
// `d` keymap in main.tsx dispatches the same action. The composite
// guard (no other modal, no input mode) lives on the keymap side
// (spec §6.4 / Codex M5) — clicks always succeed since the chip is
// the modal's primary affordance.
//
// Hidden until the first SSE tick arrives carrying the doctor block
// (matches the UpdateBadge "absent until known" posture; avoids a
// "Doctor · …loading" flash on cold boot).
import { useSyncExternalStore } from 'react';
import { doctorRebuildWorker } from '../store/doctor';
import { dispatch, getState, subscribeStore } from '../store/store';

const SEVERITY_LABEL: Record<'ok' | 'warn' | 'fail', string> = {
  ok: 'OK',
  warn: 'WARN',
  fail: 'FAIL',
};

export function DoctorChip(): JSX.Element | null {
  const doctor = useSyncExternalStore(subscribeStore, () => getState().doctor);
  const rebuildWorker = useSyncExternalStore(
    subscribeStore,
    () => doctorRebuildWorker(getState().doctor, getState().snapshot),
  );
  if (!doctor) return null;

  const { severity, counts, generated_at } = doctor;
  // #293 S4 (§4c): split the label into a "Doctor" WORD + an ALWAYS-present
  // compact status token (OK / warn-count / fail-count — never a bare dot), so
  // the ≤360px topbar can hide the word and keep the color-coded status even in
  // the tight FAIL+basket state. Mirrors the prior single-label precedence
  // (a fail count wins over a warn count).
  let status: string;
  if (counts.fail > 0) {
    status = `${counts.fail} fail`;
  } else if (severity === 'warn' && counts.warn > 0) {
    status = `${counts.warn} warn`;
  } else {
    status = 'OK';
  }
  let aria = `Doctor diagnostic: ${SEVERITY_LABEL[severity]} — ${counts.ok} OK, ${counts.warn} warn, ${counts.fail} fail`;
  let tooltip = `Doctor · ${SEVERITY_LABEL[severity]} (click for report)`;
  try {
    const when = new Date(generated_at).toLocaleTimeString();
    tooltip = `Doctor · ${SEVERITY_LABEL[severity]} · checked ${when} (click for report)`;
  } catch {
    /* fall through to terse tooltip on a bad timestamp */
  }
  // #997 D10: a running, stalled, failed or dead stats.db rebuild worker
  // leads the tooltip and the accessible name with its doctor sentence:
  // `<summary> · Doctor · <SEV> · checked <T> (click for report)`. Only the
  // title/aria-label carry it, so the visible label and layout never change.
  if (rebuildWorker?.summary) {
    tooltip = `${rebuildWorker.summary} · ${tooltip}`;
    aria = tooltip;
  }

  return (
    <button
      type="button"
      className={`doctor-chip doctor-chip--${severity}`}
      title={tooltip}
      aria-label={aria}
      onClick={() => dispatch({ type: 'OPEN_DOCTOR_MODAL' })}
    >
      <span className="doctor-chip-label">Doctor</span>
      <span className="doctor-chip-status">{status}</span>
    </button>
  );
}
