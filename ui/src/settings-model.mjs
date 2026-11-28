const KNOWN = Object.freeze({
  embedding_timeout:{label:'Embedding request timeout',description:'How long this process waits for one embedding request.',unit:'seconds'},
  embedding_recovery_timeout:{label:'Embedding recovery timeout',description:'How long this process waits for an embedding recovery attempt.',unit:'seconds'},
});
export function settingDescription(row) {
  const known = KNOWN[row.key];
  return known || {label:String(row.key || 'Unnamed setting').replaceAll('_',' '),description:'Engine-reported runtime setting. Review its reported bounds before changing it.',unit:typeof row.unit === 'string' ? row.unit : 'Units not reported'};
}
export function validateSetting(row, raw) {
  if (typeof raw !== 'string' || raw.trim() === '') return {error:'Enter a value.'};
  if (!/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(raw.trim())) return {error:'Enter a decimal number.'};
  const value = Number(raw);
  if (!Number.isFinite(value)) return {error:'Enter a finite number.'};
  if (row.type === 'integer' && !Number.isInteger(value)) return {error:'Enter a whole number.'};
  if (!['integer','number'].includes(row.type)) return {error:'This setting type cannot be edited here.'};
  if (Number.isFinite(row.minimum) && value < row.minimum) return {error:'Minimum allowed value is ' + row.minimum + '.'};
  if (Number.isFinite(row.maximum) && value > row.maximum) return {error:'Maximum allowed value is ' + row.maximum + '.'};
  return {value,error:null};
}
export function settingDrafts(rows = [], draft = {}) {
  const changes = {}, errors = {};
  for (const row of rows) {
    if (!Object.hasOwn(draft,row.key)) continue;
    if (row.editable !== true) continue;
    const result = validateSetting(row,draft[row.key]);
    if (result.error) errors[row.key] = result.error;
    else if (!Object.is(result.value,row.effective)) changes[row.key] = result.value;
  }
  return {changes,errors,dirty:Object.keys(changes).length > 0 || Object.keys(errors).length > 0};
}
export function safeManagementRoute(value) { return value === '/auth/login' ? value : null; }
export function settingsAccess(data, lost = false) {
  if (lost || data?.dashboard_admin_state === 'expired') return 'expired';
  if (data?.dashboard_admin_active === true || (data?.dashboard_admin_active === undefined && data?.can_update === true)) return 'authorized';
  if (data?.dashboard_admin_provisioned === false) return 'unprovisioned';
  return 'read-only';
}
