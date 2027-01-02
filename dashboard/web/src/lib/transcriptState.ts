import type { TranscriptStateFields } from '../types/conversation';

// What the viewer says about originals that cannot be read. The causes are the
// words of an export and of the command line (`_GAP_CAUSES` in
// bin/_lib_conversation_export.py), so one file is described in one way.
const GAP_CAUSES: Record<string, string> = {
  changed: 'a transcript file was replaced and has to be read again',
  missing_pending: 'a transcript file is missing',
  unavailable: 'a transcript file cannot be read right now',
  deleted: 'a transcript file was deleted',
  out_of_scope: 'a transcript file is outside the configured folders',
};
const GAP_REASONS: Record<string, string> = {
  unread: 'a transcript file is not read to its end yet',
  unreadable: 'a transcript file could not be read to its end',
};

export function gapCause(state: TranscriptStateFields): string {
  if (state.source_state_reason === 'decoder-unavailable') {
    return 'a compressed transcript file needs Python 3.14+ or `pip install backports.zstd`';
  }
  return GAP_CAUSES[state.source_state ?? '']
    ?? GAP_REASONS[state.source_state_reason ?? '']
    ?? 'a transcript file cannot be read';
}

/** The word on a list row: nothing of it can be read, or not all of it. */
export function gapLabel(state: TranscriptStateFields): 'unavailable' | 'incomplete' | null {
  if (state.source_state && state.source_state !== 'present') return 'unavailable';
  return state.incomplete ? 'incomplete' : null;
}

/** The sentence above an open conversation, or null while all is well. */
export function gapNotice(state: TranscriptStateFields, hasText: boolean): string | null {
  if (gapLabel(state) === null) return null;
  if (!hasText) return `The text of this conversation cannot be read: ${gapCause(state)}.`;
  const count = state.incomplete ?? 1;
  const files = count === 1 ? '1 source file' : `${count} source files`;
  return `Incomplete transcript: ${files} could not be read in full (${gapCause(state)}).`;
}

/** The state fields of a wire object, and no key for a field it does not have. */
export function pickTranscriptState(from: TranscriptStateFields): TranscriptStateFields {
  return {
    ...(from.source_state !== undefined ? { source_state: from.source_state } : {}),
    ...(from.source_state_reason !== undefined ? { source_state_reason: from.source_state_reason } : {}),
    ...(from.incomplete !== undefined ? { incomplete: from.incomplete } : {}),
  };
}

/** The share read so far in whole percent. It never says 100 while work is left. */
export function indexingPercent(share: number): number {
  return Math.max(0, Math.min(99, Math.floor(share * 100 + 1e-9)));
}

/** The note above a list while a provider's transcripts are read. */
export function indexingNote(provider: string, share: number | null | undefined): string | null {
  if (share == null) return null;
  return `${indexingPercent(share)}% of the ${provider} transcripts are read so far. `
    + 'Older conversations may be missing.';
}

/** The `indexing` field of any answer: the share done, or null without one. */
export function indexingShare(body: unknown): number | null {
  const share = (body as { indexing?: unknown } | null)?.indexing;
  return typeof share === 'number' ? share : null;
}
