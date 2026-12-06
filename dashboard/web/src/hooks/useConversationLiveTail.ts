import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { useSnapshot } from './useSnapshot';
import { getState, selectLiveTailEnabled, subscribeStore } from '../store/store';
import { conversationEntityUrl } from '../lib/conversationTransport';
import { conversationRefKey, normalizeConversationRef, type ConversationRefInput } from '../types/conversation';

// EventSource.CLOSED: the browser gave up on the stream for good (a refusal
// before SSE headers) and will not reconnect on its own.
const EVENT_SOURCE_CLOSED = 2;

// #278 Theme B — the single per-conversation live-tail signal, lifted out of
// useConversation so BOTH the reader (detail) and the outline can gate on it.
// `live` reflects real server liveness (set on the server's `ready` event, not
// mere socket-open), so passive/degraded streams leave `live` false and callers
// fall back to the memo-backed global tick (Codex F4). `growthNonce` bumps on
// `ready` (first-connect/reconnect catch-up) and every `tail` (genuine growth).
// #1154 — it also bumps on every `baselined`, the frame the server sends after
// its connect ingest: a message that ingest committed emits no `tail`, so the
// read after `baselined` is every connection's catch-up boundary (native
// reconnects included). And an account-scoped or qualified stream refuses an
// absent conversation before headers, which closes the native EventSource for
// good: each subscription (one effect run, keyed on identity and settings) may
// replace a source that CLOSED before `ready` exactly once, when the caller
// reports the viewer `present` (in either order). A CONNECTING source is left to
// the browser's own reconnect, and a replacement is never replaced.
export function useConversationLiveTail(
  rawRef: ConversationRefInput | null,
  opts?: { present?: boolean },
) {
  const conversationRef = rawRef ? normalizeConversationRef(rawRef) : null;
  const identityKey = conversationRef ? conversationRefKey(conversationRef) : null;
  const present = opts?.present ?? false;
  // `present` flows through a ref and its own effect, so a presence change
  // never recreates the source.
  const presentRef = useRef(present);
  presentRef.current = present;
  const tryReplaceRef = useRef<(() => void) | null>(null);
  const [growthNonce, setGrowthNonce] = useState(0);
  const [live, setLive] = useState(false);
  const env = useSnapshot();
  const transcriptsEnabled = env?.transcriptsEnabled ?? false;
  const liveTailEnabled = useSyncExternalStore(
    subscribeStore, () => selectLiveTailEnabled(getState()));
  useEffect(() => {
    setLive(false);
    tryReplaceRef.current = null;
    if (!conversationRef || !transcriptsEnabled || !liveTailEnabled) return;
    if (typeof EventSource === 'undefined') return;
    const url = conversationEntityUrl(conversationRef, 'events');
    let receivedReady = false;
    let replaced = false;
    let disposed = false;
    let current: EventSource;
    const bump = () => setGrowthNonce((n) => n + 1);
    const tryReplace = () => {
      if (disposed || replaced || receivedReady) return;
      if (current.readyState !== EVENT_SOURCE_CLOSED || !presentRef.current) return;
      replaced = true;
      current.close();
      open();
    };
    const open = () => {
      const es = new EventSource(url);
      current = es;
      es.addEventListener('ready', () => {
        if (es !== current) return;
        receivedReady = true;
        setLive(true);
        bump();
      });
      es.addEventListener('baselined', () => { if (es === current) bump(); });
      es.addEventListener('tail', () => { if (es === current) bump(); });
      es.addEventListener('error', () => {
        if (es !== current) return;
        setLive(false);
        tryReplace();
      });
    };
    open();
    tryReplaceRef.current = tryReplace;
    return () => {
      disposed = true;
      tryReplaceRef.current = null;
      current.close();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [identityKey, transcriptsEnabled, liveTailEnabled]);
  // Declared after the subscription effect, so a commit that starts a new
  // subscription evaluates it against the current presence.
  useEffect(() => {
    if (present) tryReplaceRef.current?.();
  }, [present]);
  return { growthNonce, live };
}
