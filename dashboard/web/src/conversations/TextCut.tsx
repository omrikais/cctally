import type { ConversationBlock } from '../types/conversation';

// #1272 — a message is shown whole up to the server's ceiling of one answer.
// This stands at the end of a longer one. The export has no ceiling.
export function TextCut({ block }: { block: ConversationBlock | undefined }) {
  if ((block?.kind !== 'text' && block?.kind !== 'codex_lifecycle') || !block.truncated) return null;
  return (
    <p className="conv-text-cut" role="note">
      {block.full_length == null
        ? 'Cut here: the message goes on.'
        : `Cut here: the message has ${block.full_length.toLocaleString('en-US')} characters.`}
      {' The export has all of it.'}
    </p>
  );
}
