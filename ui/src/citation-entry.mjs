import {parseCitationFragment} from './knowledge-reader.mjs';

// Resource links are one-shot read intents, never persisted workspace routes.
// The fragment is replaced before any sign-in navigation; only its validated
// engine identities live in the current React session.
export function citationEntry(fragment) {
  if (typeof fragment !== 'string' || !fragment.startsWith('#/integrations/citation')) return null;
  const target = fragment.length <= 1024 ? parseCitationFragment(fragment) : null;
  return {intent: target || {unavailable: true}};
}
