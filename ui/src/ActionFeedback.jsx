import React from 'react';

// Live regions are mounted empty before their first announcement. Inline field
// errors use descriptions instead of a second live region.
export default function ActionFeedback({status='',error='',hidden=false}) {
  return <div className='action-feedback' hidden={hidden}>
    <p role='status' aria-live='polite' aria-atomic='true'>{status}</p>
    <div role={error?'alert':undefined} aria-live='assertive' aria-atomic='true' className={error ? 'error' : undefined}>{error}</div>
  </div>;
}
