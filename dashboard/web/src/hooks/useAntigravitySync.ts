import { useEffect, useState, useSyncExternalStore } from 'react';
import { fmt } from '../lib/fmt';
import type { AntigravitySyncOutcome } from '../lib/syncActivity';
import { getState, subscribeStore } from '../store/store';
import { useConnectionStatus } from './useConnectionStatus';
import { useDisplayTz } from './useDisplayTz';
import { useSnapshot } from './useSnapshot';

export interface AntigravitySyncView {
  /** This tab's own check has not ended. False while disconnected: no frame can
   *  end it then, and a reconnect settles or discards it. */
  waiting: boolean;
  /** What the last check came to, for a few seconds. */
  result: AntigravitySyncOutcome | null;
  /** "Last quota reading Apr 24 12:55 UTC" or "No quota reading yet". */
  lastReading: string;
}

export function useAntigravitySync(): AntigravitySyncView {
  const env = useSnapshot();
  const { disconnected } = useConnectionStatus();
  const pending = useSyncExternalStore(subscribeStore, () => getState().antigravitySync);
  const result = useSyncExternalStore(subscribeStore, () => getState().antigravitySyncResult);
  const display = useDisplayTz();
  const [, wake] = useState(0);
  const untilMs = result?.untilMs ?? 0;
  useEffect(() => {
    const delay = untilMs - Date.now();
    if (delay <= 0) return;
    const id = window.setTimeout(() => wake((n) => n + 1), delay);
    return () => window.clearTimeout(id);
  }, [untilMs]);
  const readAt = env?.sources?.antigravity?.data?.quota.last_reading_at;
  return {
    waiting: pending != null && !disconnected,
    result: result != null && !disconnected && Date.now() < untilMs ? result.status : null,
    lastReading: readAt == null
      ? 'No quota reading yet'
      : `Last quota reading ${fmt.datetimeShort(readAt, {
        tz: display.resolvedTz, offsetLabel: display.offsetLabel,
      })}`,
  };
}
