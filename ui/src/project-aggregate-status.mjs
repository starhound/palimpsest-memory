export function displayAggregate(value, status) {
  if (status?.status === 'incomplete' || value === null || value === undefined) {
    return 'Unavailable';
  }
  return String(value);
}

export function aggregateStatusMessage(section, status) {
  if (status?.status !== 'incomplete') return '';
  const reason = status.reason === 'deadline' ? 'time budget reached' : 'SQL work budget reached';
  return `${section} unavailable because the ${reason}.`;
}
