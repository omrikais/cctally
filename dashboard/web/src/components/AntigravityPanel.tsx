import type { ReactNode } from 'react';
import { ExpandButton } from './ExpandButton';
import { PanelGrip } from './PanelGrip';
import { ShareIcon } from './ShareIcon';
import { cardRegionClick } from '../lib/cardRegion';
import { SourceChip } from '../panels/sourcePanel';
import { openShareModal } from '../store/shareSlice';
import { dispatch } from '../store/store';
import type { SharePanelId } from '../share/types';

/** A board card of the Antigravity tab whose content is its own component. The
 *  others share one card between providers (#1146). */
export function AntigravityPanel({ kind, title, icon, accent, share = false, children }: {
  kind: 'forecast' | 'trend' | 'cache-report';
  title: string;
  icon: string;
  accent: string;
  share?: boolean;
  children: ReactNode;
}) {
  const open = () => dispatch({ type: 'OPEN_MODAL', kind });
  const trigger = `${kind}-panel`;
  return (
    <section
      className={`panel ${accent}`}
      id={`panel-${kind}`}
      role="region"
      aria-label={`${title} panel`}
      data-panel-kind={kind}
      data-source="antigravity"
      onClick={cardRegionClick(open)}
    >
      <div className="panel-header">
        <svg className="icon" aria-hidden="true"><use href={`/static/icons.svg#${icon}`} /></svg>
        <h2>{title}</h2>
        <div className="panel-header-actions">
          {share && (
            <ShareIcon
              panel={kind as SharePanelId}
              placement="panel"
              triggerId={trigger}
              onClick={() => dispatch(openShareModal(kind as SharePanelId, trigger))}
            />
          )}
          <ExpandButton label={title} onOpen={open} />
          <PanelGrip />
        </div>
      </div>
      <div className="panel-body ag-panel-body">{children}</div>
    </section>
  );
}

/** Antigravity's section of an All card or modal. */
export function AntigravitySection({ id, title, modal = false, children }: {
  id: string; title: string; modal?: boolean; children: ReactNode;
}) {
  const heading = `${id}-antigravity-heading`;
  return (
    <section
      className={modal
        ? 'source-provider-section provider-composition-section'
        : 'source-provider-section provider-summary-card'}
      data-provider-section="antigravity"
      aria-labelledby={heading}
    >
      <div className={modal ? 'source-provider-head provider-composition-head' : 'source-provider-head'}>
        <h3 className="sr-only" id={heading}>Antigravity {title}</h3>
        <SourceChip source="antigravity" />
        {modal && <strong>Antigravity {title}</strong>}
      </div>
      {children}
    </section>
  );
}
