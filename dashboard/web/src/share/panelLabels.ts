// Canonical display labels for the share-capable panels, and the one
// derivation of the "Share <label> report" title. The share modal titles
// itself from these (it only knows the panel id from `state.shareModal.panel`),
// and every `ShareIcon` names itself through `shareReportTitle`, so a share
// button's accessible name and the dialog it opens come from one place. The
// same labels feed the share artifact label, the basket's `label_hint` and the
// preset rows. These strings are user-facing.
import type { ShareFormat, SharePanelId } from './types';

export const SHARE_PANEL_LABELS: Record<SharePanelId, string> = {
  'current-week': 'Current week',
  trend: 'Trend',
  weekly: 'Weekly',
  daily: 'Daily',
  monthly: 'Monthly',
  blocks: '5-hour blocks',
  forecast: 'Forecast',
  sessions: 'Sessions',
  projects: 'Projects',
};

export function sharePanelLabel(panel: SharePanelId): string {
  return SHARE_PANEL_LABELS[panel];
}

// The title of a panel's share report: the share dialog's heading and the
// accessible name of every share button that opens it.
export function shareReportTitle(panel: SharePanelId): string {
  return `Share ${sharePanelLabel(panel)} report`;
}

// File-extension mapping for the Download anchor (spec §6.5 "filename
// cctally-<panel>-<utcdate>.<ext>"). MD → .md, HTML → .html, SVG → .svg.
// Matches what bin/_lib_share.py emits.
export function shareFormatExt(format: ShareFormat): string {
  switch (format) {
    case 'md':
      return 'md';
    case 'html':
      return 'html';
    case 'svg':
      return 'svg';
  }
}
