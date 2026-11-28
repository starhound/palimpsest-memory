// Public guide source lives in the starred repository's Markdown tree. Link to the
// exact files on the default branch instead of a not-yet-published Pages site so the
// anchors resolve as soon as the repository is public.
const DOCUMENTATION_ROOT = 'https://github.com/starhound/palimpsest-memory/blob/main/docs/site/';

const HELP_TOPICS = Object.freeze({
  'admin-access': Object.freeze({
    title: 'Separate administration capability',
    task: 'Settings access',
    status: 'Settings remain readable when the separate management capability is unavailable.',
    sectionId: 'help-settings-administration',
    sectionTitle: 'Settings and administration',
    explanation: 'A normal viewer sign-in does not grant management access. Reload the reported capability state or use the configured management sign-in. A refused or expired capability never replays a settings write.',
    steps: [
      { step: 'Check capability', explanation: 'Settings access depends on the capability status returned by the engine.', action: { type: 'return', label: 'Return to Settings' } },
      { step: 'Review management option', explanation: 'A configured management sign-in is separate from viewer access.', action: { type: 'guide', label: 'Open public guide' } },
      { step: 'Keep writes explicit', explanation: 'A refused or expired capability never replays a settings write.', action: { type: 'return', label: 'Return to Settings' } },
    ],
    documentPath: 'local-ui.md#optional-administration-and-effective-settings',
    fallbackPath: 'local-ui.md#review-settings-drafts-before-applying',
    returnAction: 'Return to Settings',
  }),
  'settings-version-conflict': Object.freeze({
    title: 'Resolve a settings version conflict',
    task: 'Runtime settings review',
    status: 'The settings version changed after the values were read.',
    sectionId: 'help-settings-conflicts',
    sectionTitle: 'Review settings drafts',
    explanation: 'Reload the effective values and compare them with your local draft. Confirm the reported bounds before applying. The help panel does not change or submit the draft.',
    steps: [
      { step: 'Compare values', explanation: 'Original, current and draft remain separate.', action: { type: 'return', label: 'Return to conflict review' } },
      { step: 'Review new bounds', explanation: 'Validate drafts against current constraints.', action: { type: 'guide', label: 'Open related guide' } },
      { step: 'Apply explicitly', explanation: 'Changes are never retried automatically.', action: { type: 'return', label: 'Return to Settings' } },
    ],
    documentPath: 'local-ui.md#review-settings-drafts-before-applying',
    fallbackPath: 'local-ui.md#optional-administration-and-effective-settings',
    returnAction: 'Return to Settings review',
  }),
  'project-unavailable': Object.freeze({
    title: 'Project evidence is unavailable',
    task: 'Project workspace',
    status: 'No operator-bound project alias was returned for this viewer scope.',
    sectionId: 'help-project-availability',
    sectionTitle: 'Project evidence and aliases',
    explanation: 'The viewer can inspect only aliases provided by its server configuration. If none are available, an operator must configure a repository alias and make the indexed project available in the current credential scope.',
    steps: [
      { step: 'Confirm scope', explanation: 'Project aliases are limited to those returned for the current viewer scope.', action: { type: 'return', label: 'Return to Projects' } },
      { step: 'Ask an operator', explanation: 'An operator can configure an allowed project alias for this workspace.', action: { type: 'guide', label: 'Open public guide' } },
      { step: 'Review source accounts', explanation: 'Integrations can show connected accounts; they do not create a project alias.', action: { type: 'return', label: 'Return to Projects' } },
    ],
    documentPath: 'local-ui.md#read-only-project-evidence',
    fallbackPath: 'local-ui.md#find-your-way-around',
    returnAction: 'Return to Projects',
  }),
});
const SAFE_FALLBACK_TOPIC = Object.freeze({
  title: 'Workspace help',
  task: 'Current workspace',
  status: 'The specific help topic is unavailable in this viewer version.',
  sectionId: 'help-find-your-way-around',
  sectionTitle: 'Find your way around',
  explanation: 'Use the shipped workspace guide to locate a supported section. Help does not submit data or change your current task.',
  steps: [
    { step: 'Return to the current screen', explanation: 'Close this panel to resume the task you were viewing.', action: { type: 'return', label: 'Return to workspace' } },
    { step: 'Open shipped guidance', explanation: 'Workspace help lists the guidance available in this version.', action: { type: 'guide', label: 'Open public guide' } },
    { step: 'Ask an operator', explanation: 'An operator can review unavailable capabilities or destinations.', action: { type: 'return', label: 'Return to workspace' } },
  ],
  documentPath: 'local-ui.md#find-your-way-around',
  fallbackPath: 'local-ui.md',
  returnAction: 'Return to workspace',
});

const KNOWN_DOCUMENT_PATHS = new Set(Object.values(HELP_TOPICS).flatMap(topic => [topic.documentPath, topic.fallbackPath]));

export function contextHelpKeys() {
  return Object.keys(HELP_TOPICS);
}

export function contextHelpTopic(key) {
  return Object.hasOwn(HELP_TOPICS, key) ? HELP_TOPICS[key] : null;
}

export function resolveContextHelp(key, availableDocumentPaths = KNOWN_DOCUMENT_PATHS) {
  if (key === null || key === undefined || key === '') return null;
  const topic = contextHelpTopic(key) || SAFE_FALLBACK_TOPIC;
  const documentPath = availableDocumentPaths.has(topic.documentPath)
    ? topic.documentPath
    : availableDocumentPaths.has(topic.fallbackPath) ? topic.fallbackPath : 'local-ui.md';
  const publicGuide = DOCUMENTATION_ROOT + documentPath;
  return Object.freeze({ ...topic, publicGuide, usedFallback: !contextHelpTopic(key) || documentPath !== topic.documentPath });
}
