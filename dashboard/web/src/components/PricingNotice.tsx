import { useState, useSyncExternalStore } from 'react';
import { getState, subscribeStore } from '../store/store';
import { useIsMobile } from '../hooks/useIsMobile';
import { useSnapshot } from '../hooks/useSnapshot';
import { fmt } from '../lib/fmt';
import {
  clearFocusOrigin,
  recordFocusOrigin,
  restoreFocusAfterDismiss,
} from '../lib/toastFocus';
import { ModalCloseButton } from '../modals/ModalCloseButton';

const DISMISS_URL = '/api/pricing/dismiss';

/** False when the server did not take it. 409 means that this notice is not
 *  pending any more, for example because another tab dismissed it. */
async function dismissOnServer(revision: string): Promise<boolean> {
  try {
    const response = await fetch(DISMISS_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ revision }),
    });
    return response.ok || response.status === 409;
  } catch {
    return false;
  }
}

/** #1185 — says that new model prices are in use, until the user dismisses it.
 *  The server decides whether it is pending; this holds only what was dismissed
 *  here, because an envelope built before the dismissal can still arrive. */
export function PricingNotice() {
  const notice = useSnapshot()?.pricing?.notice;
  const isMobile = useIsMobile();
  const toastLive = useSyncExternalStore(
    subscribeStore, () => getState().toast != null);
  const onboardingLive = useSyncExternalStore(subscribeStore, () => {
    const { prefs } = getState();
    return !(isMobile ? prefs.mobileOnboardingToastSeen : prefs.onboardingToastSeen);
  });
  const [dismissed, setDismissed] = useState<string | null>(null);

  if (!notice || notice.revision === dismissed) return null;

  const { revision, date } = notice;
  const onDismiss = (): void => {
    restoreFocusAfterDismiss();
    setDismissed(revision);
    void dismissOnServer(revision).then((saved) => {
      if (!saved) setDismissed((now) => (now === revision ? null : now));
    });
  };

  return (
    <div
      className="pricing-notice"
      role="status"
      hidden={toastLive || onboardingLive}
      onFocus={(event) => recordFocusOrigin(event.currentTarget, event.relatedTarget)}
      onBlur={clearFocusOrigin}
    >
      <span className="pricing-notice-msg">
        New model prices are in use ({fmt.calDateLong(date) ?? date}). Costs
        shown may have changed.
      </span>
      <ModalCloseButton
        onClose={onDismiss}
        label="Dismiss"
        className="pricing-notice-dismiss"
      />
    </div>
  );
}
