import type { ProviderReadState } from '../lib/dashboardPresentation';
import { PROVIDER_LABEL } from '../lib/providers';
import type { SourceName } from '../types/envelope';

// #1179 — the one sentence for a panel read that failed, in the panel's own
// empty box. `source: null` is for the rate changes, which are one read for
// both providers. `role="status"` announces the change once.
export function PanelReadFailure({
  source,
  noun,
  retrying,
  hasRows,
  className = 'panel-empty',
  sentence,
}: {
  source: SourceName | null;
  noun: string;
  retrying: boolean;
  // Rows are on screen, so the read that failed was a refresh.
  hasRows: boolean;
  // The host's own empty box, where it is not the panel's.
  className?: string;
  // The surface's own statement of the failure, where it names more than the
  // provider (an account): the remedy follows it, so one failure is one line.
  sentence?: string | null;
}) {
  const subject = source == null
    ? noun
    : `${PROVIDER_LABEL[source]} ${noun}`;
  return (
    <div className={className} role="status" data-read-failure={source ?? ''}>
      {`${sentence ?? `Couldn't ${hasRows ? 'refresh' : 'read'} ${subject}.`} ${
        retrying ? 'Retrying automatically.' : 'Press Sync now (r) to try again.'}`}
    </div>
  );
}

// One line per failed provider, for a list that shows both providers' rows.
export function PanelReadFailures({
  reads,
  noun,
  rows,
}: {
  reads: readonly ProviderReadState[];
  noun: string;
  rows: readonly { source?: string }[];
}) {
  const failed = reads.filter((read) => read.status === 'failed');
  if (failed.length === 0) return null;
  const lines = failed.map((read) => (
    <PanelReadFailure
      key={read.source}
      source={read.source}
      noun={noun}
      retrying={read.retrying}
      hasRows={rows.some((row) => row.source === read.source)}
      className="panel-read-line"
    />
  ));
  // One empty box around every line: two padded boxes do not fit a phone's
  // compact Blocks card, and centering would push the first out of reach.
  const box = <div className="panel-empty">{lines}</div>;
  // A `.panel-empty` directly in a panel body centers the whole body, which
  // would put the first rows of a scrolling list out of reach. The wrapper
  // keeps the list top-aligned.
  return rows.length === 0 ? box : <div>{box}</div>;
}
