export const WORKSPACE_VIEWS = Object.freeze([
  ['Overview','overview'],['All memories','library'],['Search','search'],
  ['Brain map','atlas'],['Review inbox','review'],['Projects','projects'],
  ['Integrations','integrations'],['Lifecycle','lifecycle'],['System','system'],
  ['Settings','settings'],['Help','help'],
]);
const DOCUMENT_TITLE_VIEWS = Object.freeze({
  Overview:'Overview', 'All memories':'Library', Search:'Search', 'Brain map':'Memory space',
  'Review inbox':'Review inbox', Projects:'Projects', Integrations:'Integrations',
  Lifecycle:'Lifecycle', System:'System', Settings:'Settings', Help:'Help',
});
export const viewNames = WORKSPACE_VIEWS.map(([name]) => name);
export function workspaceDocumentTitle(view, authenticated) {
  if(authenticated!==true)return authenticated===false?'Sign in · Palimpsest':'Connecting · Palimpsest';
  return `${DOCUMENT_TITLE_VIEWS[view]||'Overview'} · Palimpsest`;
}
export function viewRoute(view) {
  const row = WORKSPACE_VIEWS.find(([name]) => name === view);
  return row ? '#/' + row[1] : '#/overview';
}
export function routeView(hash) {
  if (!hash || hash === '#') return 'Overview';
  const match = /^#\/([a-z-]+)(?:\?(.+))?$/.exec(hash);
  if (!match) return null;
  const [, slug, query] = match;
  // Share links are the only route allowed a query, and only their single
  // allowlisted view payload is accepted. The atlas parser handles malformed
  // values as a visible refusal without applying partial state.
  if (query !== undefined && (slug !== 'atlas' || !/^view=[^?&#;]+$/.test(query))) return null;
  return WORKSPACE_VIEWS.find(([,route]) => route === slug)?.[0] || null;
}
export function shortcutLabel(platform) {
  if (typeof platform !== 'string') return null;
  if (/mac/i.test(platform)) return '⌘K';
  return /win|linux|chrome.?os/i.test(platform) ? 'Ctrl+K' : null;
}
export function currentShortcut(navigatorLike = globalThis.navigator) {
  if (navigatorLike?.userAgentData?.mobile === true) return null;
  return shortcutLabel(navigatorLike?.userAgentData?.platform || navigatorLike?.platform);
}
export function snapshotTime(value, now = Date.now()) {
  if (typeof value !== 'string' || !value.trim()) return {absolute:'Not reported',age:'Age not reported',iso:null};
  if (!/(Z|[+-]\d{2}:\d{2})$/i.test(value)) return {absolute:value + ' (timezone not reported)',age:'Age not reported',iso:null};
  const stamp = Date.parse(value);
  if (!Number.isFinite(stamp)) return {absolute:'Not reported',age:'Age not reported',iso:null};
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const absolute = new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'long'}).format(new Date(stamp)) + ' · ' + zone;
  const seconds = Math.floor((now - stamp) / 1000);
  const age = seconds < 0 ? 'Reported time is ahead of this browser' : seconds < 60 ? 'Less than a minute ago' : seconds < 3600 ? Math.floor(seconds / 60) + ' minutes ago' : seconds < 86400 ? Math.floor(seconds / 3600) + ' hours ago' : Math.floor(seconds / 86400) + ' days ago';
  return {absolute,age,iso:new Date(stamp).toISOString()};
}
export const STATUS_GLOSSARY = Object.freeze({
  Empty:'The request succeeded and returned no items within its stated scope. Broader stored inventory may still exist.',
  Unavailable:'The requested data or capability could not be loaded or used. Retry the read or check the stated prerequisites.',
  Unknown:'The engine explicitly reports an unknown classification. It is not a negative finding.',
  'Not reported':'The response did not include this value. No conclusion about its presence or absence is available.',
});
