# Shared workspace, settings, and System acceptance

This is source and disposable-fixture evidence for issues #585–609. It is not a
production deployment receipt, a live provider consent result, or a human
screen-reader/user-study result. Browser reflow is exercised at 320, 360, 390,
768, and 1280 CSS pixels; the existing insights fixture additionally checks 1440.
The narrow CSS widths cover reflow at the effective widths used by browser zoom;
no manual browser-zoom result is asserted here.

| Issue | Implemented behavior and executable evidence |
| --- | --- |
| #585 | First authenticated Tab stop skips to one main landmark; modal guard, stable target, forced-colors focus, mobile and logout checks in `test-workspace-skip-link-browser.cjs`. |
| #586 | Deliberate navigation focuses its heading once; refresh preserves editing focus. `test-shell-settings-browser.cjs` checks both. |
| #587 | More supports Escape/focus return, outside dismissal without activating the underlying button, selected-section dismissal, and expanded state. Shell browser regression. |
| #588 | 651–900px layouts use a bounded modal navigation drawer with focus trap and deferred focus return after removing inert state. Tablet regression. |
| #589 | Platform-label mapping, modal hint suppression and independently operable Quick find. Model/browser tests. Activation is reconciled with #590 as explained below. |
| #590 | Button/shortcut open the same named dialog; count, filtering, arrow-key default selection, Escape/opener return and destination focus. Navigation-only results expose no new write capability. |
| #591 | Named scope group contains namespace/workspace; disclosure wraps, copy writes only that pair and announces success. Desktop/mobile reflow and clipboard assertion. |
| #592 | Visible toolbar Account menu exposes reported identity, refresh and sign-out on desktop/mobile; Escape returns focus. Missing identity is not fabricated. |
| #593 | Last successful absolute timestamp/timezone plus age; failed/pending reads retain it. Missing/unqualified timestamps have explicit fallback states. Model and browser tests. |
| #594 | Shared persistent polite/assertive regions. Mutation-observer browser checks capture refresh/apply/capability start and terminal messages; inline validation uses field descriptions. Background capability failure has no assertive action error. |
| #595 | Shared semantic color/spacing/type/radius/control tokens. Static shared-color check and a rendered token-change propagation test cover controls in separate surfaces. |
| #596 | Automated AA text-token contrast and 3:1 control/focus contrast checks; forced-colors keyboard focus and selected-page underline/border. Status includes text. |
| #597 | Shell, settings and System overflow assertions at narrow/mobile/tablet/desktop widths; long commit/scope fixture in `test-workspace-overview-browser.cjs`. Chart tables retain labeled internal scroll regions. |
| #598 | Mobile primary/More/account/refresh/sign-out controls have at least 44×44px hit areas; geometry and keyboard checks. |
| #599 | Normal-motion feedback retained; reduced-motion hover/pressed geometry remains stationary with color/brightness and visible keyboard focus. `test-browser.cjs`. |
| #600 | Allowlisted section-only hash routes, Back/Forward/reload and safe SSO-return route storage. No record/query/source/token serialization or replay. Route model and browser tests. |
| #601 | Human labels, units, bounds, effective/restart state and operator-key disclosure; unknown future key remains editable only when reported supported. Model and rendered settings fixtures. |
| #602 | Stay/retain/discard navigation guard, in-memory drafts, no automatic submit, and readback-confirmed clearing. Browser fixture. |
| #603 | Validated changed-only summary and per-field reset; unchanged values excluded from the request and no-op apply disabled. Exact request assertion. |
| #604 | Finite decimal/type/integer/bounds validation with per-field errors and descriptions; correcting one leaves another invalid field intact; invalid requests never sent. Model/browser tests. |
| #605 | Backend-reported read-only/authorized/expired/unprovisioned state, safe configured SSO login or separate local-code unlock, explicit reload without write replay. Real authenticated HTTP tests and browser expiry fixture. |
| #606 | Configured, currently active and session-authorized groups assign each capability once; missing remains Not reported and explicit unknown remains unknown. System browser fixtures retain grouping on mobile. |
| #607 | Independent status/account requests, per-section receipt times, scoped retry and stale retention on separate 503s. Browser failure injections. |
| #608 | Strict diagnostic field/value allowlist; exact frozen JSON preview, cancel without download, timestamped filename and byte-identical downloaded payload. Secret-injection model fixture and browser download comparison. |
| #609 | Help in desktop navigation/mobile More/sign-in, four distinct glossary definitions, safe next steps and maintained documentation destinations. Model/browser checks. |

The older #589 criterion says shortcut activation opens Search directly, while
#590 explicitly requests that both shortcut and button open a command palette.
The implementation follows #590: Search is the first/default result, and Enter
opens it and focuses the real query field. #589's platform/mode/independent-button
requirements remain covered. This is a deliberate navigation reconciliation,
not a claim that the shortcut simultaneously has two incompatible actions.

`test-session-denial-browser.cjs` additionally holds inspector and System reads
across a global 403, checks that late payloads cannot repopulate withdrawn data,
keeps a visible refusal explanation, distinguishes 503 stale retention from
authorization refusal, and checks request counts for absent retry loops. Its
explicit own-401 case observes the actual provider-account response, withdraws
the open preview/download/provider data, returns to login, and checks that the
one explicit request caused no automatic capability retry or download.

Commands from the repository root:

```bash
npm --prefix ui run build
npm --prefix ui run test:shell-settings
node ui/test-browser.cjs
node ui/test-workspace-overview-browser.cjs
node ui/test-workspace-skip-link-browser.cjs
PALIMPSEST_TEST_PYTHON=/path/to/python node ui/test-settings.cjs
python -m unittest tests.test_admin_settings tests.test_admin_settings_inventory tests.test_admin_settings_adversarial tests.test_local_ui_oidc tests.test_local_ui_dashboard tests.test_local_ui
python -m mkdocs build --strict
python scripts/check_docs.py
```

Optional `PALIMPSEST_UI_EVIDENCE_DIR=/absolute/output` records synthetic settings
screenshots at each tested viewport. These images do not replace the previously
approved lifecycle scene baselines. Live release/deployment evidence is separate.
