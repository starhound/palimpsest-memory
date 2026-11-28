# Set up and connect source accounts

This guide covers the dashboard setup for Google Drive, OneDrive, GitHub, GitLab and local
files. A connected provider account, an attached source and an indexed revision
are separate states. Indexing makes cited source evidence available; it does not
create a memory. Every memory proposal still needs an explicit review.

This is a full-workspace workflow, not a feature of the standalone read-only
OpenSearch authority viewer. Start with an existing engine login; no dashboard
sign-in by itself grants consent at any source provider.

## Open the dashboard and enable source management

Use the HTTPS dashboard configured by the deployment:

```text
https://<dashboard-host>
```

Use a hostname with a trusted certificate. Do not bypass a browser certificate
warning. Google authorization must start from the configured dashboard hostname
so the browser callback returns to the same dashboard origin.

Sign in with the existing engine login, including its configured SSO when
available. Engine login and a provider's Google, Microsoft or GitHub consent are
separate. SSO does not create a provider account or grant it access to your
files.

Source changes require a management session. When SSO admin groups or roles
are configured, sign in with an allowed SSO administrator account; Integrations
uses the verified group/role to enable source management. A viewer can select
**Sign in with SSO to manage sources** directly in Integrations. The management
lease lasts at most 15 minutes; sign in again to renew it. Provider sign-in
remains a separate consent step after engine SSO.

An operator enables this mapping in the private OIDC configuration with explicit
`management_groups` and/or `management_roles` lists, for example:

```json
{"management_groups": ["authentik Admins"]}
```

Group and role names match exactly. Existing `allowed_subjects` restrictions
still apply. Missing, malformed or nonmatching claims remain read-only; no proxy
header or browser-supplied role grants management access. Verified userinfo
membership overrides an older ID-token membership when supplied. Sites without
SSO mappings can retain the separate management-code form in Integrations.

A read-only viewer can inspect sources the engine authorizes but cannot connect
accounts, attach sources or upload files. An access lock is shown separately
from a missing provider setup. Provider status remains available if an unrelated
source graph or proposal read fails.

## Connect cloud documents without registering an app

The default Google Drive and OneDrive connection uses the official rclone CLI's
existing OAuth client. People using Palimpsest do not create an OAuth application,
enter a client ID or provide a client secret for this method. The provider may
identify the consenting application as rclone; engine SSO and that provider
consent are still separate.

The helper must run on the computer with your browser. A CLI running only on a
remote engine cannot receive a callback to your browser's `localhost`. For a
remote dashboard, the pairing flow bridges those two computers:

1. Sign in to the dashboard with a source-management session. Choose Google
   Drive or OneDrive and explicitly start **Connect**.
2. On the computer with your browser, have Python and the official rclone
   executable available. Download the standalone helper from the dashboard and
   run the displayed command from its download folder. It uses only Python's
   standard library; the full engine is not needed on that computer. If you
   already have Palimpsest installed, the equivalent module form is
   `python -m palimpsest.source_connect_cli` and the installed command is
   `palimpsest-source-connect`.
3. Copy the separate one-time pairing code from the dashboard and enter it at
   the helper's hidden prompt. The default command leaves this code out of
   shell history. The pairing lasts at most ten minutes and is bound to the
   dashboard management session that started it.
4. rclone opens the provider's sign-in page in your local browser. Sign in and
   review the displayed read permissions. Google requests `drive.readonly`;
   OneDrive requests `Files.Read offline_access`. No write scope is needed.
5. The helper receives the local callback and sends the grant directly to the
   named HTTPS dashboard. Do not copy provider tokens into chat or a terminal
   command. The dashboard waits for the verified connected-account result.
6. Confirm the provider-reported account identity. If the provider does not
   return a verified display identity, the dashboard says so instead of
   inferring one from a folder or repository name. Compare the provider grant
   with the selected files or folder: selecting a narrower source does not
   narrow the grant itself. Choose whether the indexed source remains private
   or is shared with the named workspace, then explicitly choose
   **Index selected content**. Inspect the indexed revision and citations.
   Derived memory proposals still require individual review before saving.

The dashboard must use a trusted HTTPS certificate. Pairing does not grant the
helper general dashboard access or permission to index content, and signing out
or losing the initiating management lease prevents its redemption. If a helper
expires or fails, start a fresh connection attempt; it cannot replay a completed
grant. Existing accounts and custom provider-client configurations remain usable.

Availability depends on the CLI provider client. rclone documents retirement of
its shared Google Drive client during 2026, so that client can be rejected by
Google; starting a local callback listener alone does not prove consent will
succeed. Palimpsest must report that failure rather than claim an account is
connected. See the current [rclone Drive client guidance](https://rclone.org/drive/#making-your-own-client-id)
and [remote authorization documentation](https://rclone.org/remote_setup/).
Custom clients are an optional operator override, not the default user journey.

## Add local documents

1. Open **Integrations** and choose **Upload documents**.
2. Add up to 12 PDF, DOCX, Markdown, text, HTML, CSV or JSON files. Each decoded
   file may be up to 700,000 bytes. Choosing a file only stages it in the
   browser; requesting extraction preview sends its bytes to the engine.
3. Give every file a distinct source name and choose the shared access setting.
   Sources are private to the current engine identity by default. Workspace
   access applies to each source in the submission and requires a confirmation
   naming the workspace.
4. Use **Preview extraction** and inspect the extracted text for each file.
   Select **Index previewed files** once the intended previews are ready. If
   sharing with the workspace, confirm that scope. Each file becomes its own
   source and can succeed or fail independently; the batch is not atomic. The UI shows
   a separate outcome for each file. Retry a failed row by itself, and inspect
   successful rows without resubmitting them. Returned revisions and indexed
   documents are shown when the engine reports them.
5. Open an indexed document to inspect its exact passages and citations. Search
   source evidence to find a passage, then propose a statement for review.

A registered source with no indexed document is not ready for source search.
A successful upload or refresh is still evidence, not an approved memory.

In source details, **Provider modified** appears only when the provider returned
a usable timestamp for that document. **Last engine check** is the latest
reported refresh attempt; **Last successful index commit** is the last
transaction reported as successful. **Next scheduled check** is shown only for
a source with a reported schedule. Times are shown in the browser's timezone and
include the exact returned timestamp; manual or unknown schedules are not
estimated.

A partial refresh may not return per-document failure targets or stages. When
that happens, the available retry is an explicit refresh of the entire source;
the dashboard does not describe it as a one-file retry or show raw provider
diagnostics.

When local document parsing fails before a source refresh can commit, the
engine may retain a bounded failure receipt with an attempt ID, parsing stage,
fixed reason code, and a safe item path when available. That attempt does not
advance the indexed revision or provider cursor; documents from the previous
successful index remain available. The retry is still a full-source refresh.

Repository refresh receipts distinguish reused chunks, new chunks, and
withdrawn documents. For supported Git comparisons, returned paths and rename
source paths are shown only when the engine produced them; the list is capped
at 50 and reports its total. A source refresh generation identifies the
receipt. Other providers may not report changed paths or per-item eligibility
details.

Some source connectors report bounded, content-free eligibility details for
items they omit, such as an oversized file or an unsupported binary. Those rows
show only the path when it passes the source path policy, a fixed eligibility
stage, and a known reason code. The refresh receipt also reports when more
items were skipped than are shown. A successful document or chunk count does
not include omitted items, and a refresh does not promise that every provider
item was eligible.

## Connect GitHub

1. In **Integrations**, choose **GitHub** and start account authorization.
2. Follow the provider link and complete the browser or device authorization.
   A one-time device code may arrive after authorization begins; wait for the
   dashboard to display it and use the displayed verification URL.
3. Select the authorized account, browse its repositories, choose a repository
   and branch, and review the provider host, repository identity/link, fork and
   upstream when reported, default branch, and current selected-branch revision.
   These facts come from the current opaque selection; they are not inferred
   from the label. The UI sends opaque selection IDs, not a repository path or
   branch string as an indexing command.
4. Select **Index selected content** to attach the selection and request its
   first index refresh. Open the source to inspect the returned revision and
   document citations. If the first refresh fails, use **Refresh** on the
   attached source instead of submitting attach again.

If the repository's default branch or the selected branch revision changes
between review and attach, no source is registered. Browse repositories and
branches again and explicitly select the current scope. Later Git refreshes
update changed inputs in that selected scope; they do not promise a whole-corpus
re-embed.

The consent screen's permissions describe the GitHub authorization, not the
narrower operations the indexer performs afterward. The installed `gh` CLI OAuth
`repo` scope can include write access. Review the permission screen before
approving. A GitHub App configured with repository Contents read access can
provide narrower access where the operator supports it. See the
[GitHub CLI authorization documentation](https://cli.github.com/manual/gh_auth_login)
and [GitHub Apps versus OAuth Apps](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/differences-between-oauth-apps-and-github-apps).

## Connect GitLab

Choose **GitLab**, review its permission warning, then continue with GitLab.
The server starts its isolated `glab` device flow; the dashboard shows the
verification link and one-time code. Complete consent in GitLab and keep the
dashboard open while it polls. Then select a project and branch and review the
indexing scope. You can add or reconnect an account even if one is already
connected.

The official CLI requests `openid`, `profile`, `read_user`, `write_repository`
and `api`. These include write capabilities even though this connector uses
read-only requests. The default device client supports GitLab.com;
self-managed accounts require an explicitly approved server profile.
When the current engine returns repository scope metadata, review the verified
GitLab host, project link, fork/upstream, default branch and selected revision
before indexing. If the selected project or branch changed since review, browse
again and choose an explicit replacement.

## Connect OneDrive

Use the default CLI/browser pairing flow above. After authorization, choose the
account, browse its folders, and select a file or the current folder for indexing.
Review the label and private/workspace access scope before **Index selected
content**. Inspect the revision and citations when indexing completes. If the
initial refresh fails, refresh the attached source instead of attaching it again.

### Optional operator-managed Microsoft client

An operator who already has a Microsoft public-client registration can keep
using the native device-code flow. The advanced setup accepts that application's
client ID and tenant; it does not require a secret or dashboard callback URL.
Enable public-client flows and delegated `Files.Read` for that application.
Users then follow the Microsoft verification link, enter the displayed one-time
code, and return to the dashboard. This override is separate from the default
rclone method and is not required of each user.

## Optional operator-managed Google Drive OAuth

The default CLI/browser method above does not ask users to register an app. An
operator who already has a custom Google client can use the following advanced
override instead. Engine SSO does not provide Google Drive consent.

### Create a Google web OAuth client

1. In [Google Cloud Console](https://console.cloud.google.com/), select or
   create the Google Cloud project that will own this OAuth client.
2. Enable the **Google Drive API** for that project.
3. Configure the OAuth consent screen in **Google Auth Platform**. Set the
   audience for the accounts that will use this dashboard and complete the app
   name and contact fields. If the app is in **Testing**, add each intended
   Google account under **Test users** before trying to connect it.
4. In **Data Access**, declare the read-only Drive permission requested by the
   connector. The consent screen at sign-in is the authoritative list of
   permissions the account is being asked to grant. Do not add Drive write
   permissions for this indexing workflow.
5. Create an OAuth client with application type **Web application**. Add this
   exact authorized redirect URI, including its hostname and path:

   ```text
   https://<dashboard-host>/auth/source/google/callback
   ```

   Replace `<dashboard-host>` with the dashboard's public hostname. Keep the
   path exactly as shown and do not add a trailing slash. Google requires compliant HTTPS redirect URIs for
   web clients. See Google's [web server OAuth flow](https://developers.google.com/identity/protocols/oauth2/web-server)
   and [redirect URI rules](https://developers.google.com/identity/protocols/oauth2/policies).

Google classifies `https://www.googleapis.com/auth/drive.readonly` as a
restricted scope that can view and download all Drive files. If that is the
scope shown by this connector's consent screen, understand that the OAuth grant
is broader than the files you later select in Palimpsest. The app indexes only
attached selections, but selecting a file in the dashboard does not narrow the
provider token itself. Google says applications using restricted scopes may
need OAuth verification, and server-side storage or transmission of restricted
scope data requires a security assessment. Review the current
[Drive scope guidance](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)
and [Google Workspace user-data policy](https://developers.google.com/workspace/workspace-api-user-data-developer-policy)
before enabling the app for other users. Do not replace the requested scope
with `drive.file` unless the connector explicitly supports that narrower
per-file access model.

### Save the client in the dashboard

1. Return to **Integrations → Google Drive → Setup** on the named HTTPS host.
   If you opened the private-IP fallback, open the named dashboard before
   starting Google sign-in.
2. Enter the web client ID and client secret into the setup form. Confirm that
   the displayed redirect URI exactly matches the one registered in Google
   Cloud Console, then save.
3. The client secret is sent over HTTPS to the dashboard's private server-side
   credential vault. It is not stored in browser storage. The form clears it
   after submission; do not copy it into this document, chat, shell history or
   a support ticket.
4. Select **Connect Google Drive account**, choose **Continue with Google**, and
   complete sign-in in the Google tab. The dashboard waits for Google's
   callback; it does not require a device code.
5. Choose the connected account, browse folders and files, select the intended
   file or folder, and review the selected label and access scope. Select
   **Index selected content** to attach it and request the first index refresh.
   Inspect the indexed revision and citations before proposing a memory. If that
   refresh fails, use **Refresh** on the attached source; do not submit attach
   again.

While an external OAuth app is in **Testing**, Google refresh tokens for Drive
scopes expire after seven days. You may need to reconnect during testing. Moving
the app to **In production** changes that testing-mode limit but may require
Google verification; it does not make a revoked or otherwise invalid refresh
token permanent. See Google's current
[refresh-token expiration rules](https://developers.google.com/identity/protocols/oauth2#expiration).

## Understand the connection states

The Integrations view also offers a dismissible first-source checklist. Its
steps use returned account, source-list, document, and revision-bound citation
data; incomplete or truncated results remain **Not reported**. The checklist
can navigate to provider choice, local upload, source selection, document
inspection, or the review inbox, but it never attaches or indexes content,
proposes a memory, or approves one automatically.

| Dashboard state | What it means | Next step |
| --- | --- | --- |
| Setup required / unavailable | The engine has not reported a usable provider authorization path. | Follow the provider setup path shown by the dashboard or ask the operator to configure an approved one. Do not assume the engine's SSO configures a provider. |
| Authorization pending | Provider consent has started but the engine has not reported a connected account. | Complete the provider flow and wait for the dashboard to update. |
| Account connected | The engine has an authorized account; no repository, folder or file is necessarily attached. | Browse and select a scope, review its label and access, then select **Index selected content**. |
| Source attached, no indexed documents | A source selection exists, but source evidence is not yet available for search. | Use **Refresh** on that source to retry indexing. Do not submit its attach action again. |
| Indexed | The backend reports indexed documents or a revision. | Inspect exact citations and search the source. |
| Proposal pending review | Source evidence was proposed as a memory, but it is not yet an approved memory. | Compare the statement with its cited evidence and explicitly approve or reject it in **Review inbox**. |

## Troubleshoot

- **The action is disabled or says setup is required.** Check whether a separate
  management session is active and whether the backend reports the needed
  capability. Do not infer capability from a provider logo or account row.
- **Google reports `redirect_uri_mismatch`.** Use the named HTTPS dashboard and
  copy the exact callback from the setup panel. Use the named HTTPS host and
  `/auth/source/google/callback` exactly, without a port or trailing slash.
- **Google reports `invalid_client` or `access_denied`.** Recheck the client ID
  and secret, consent-screen audience and test-user list. Save the corrected
  configuration in the UI; do not send credentials to support.
- **A Google test connection stops working after several days.** Testing-mode
  Drive refresh tokens expire after seven days. Reauthorize, or complete the
  applicable Google verification and publishing steps for the intended use.
- **A provider is connected but search returns no passages.** Confirm that a
  source was attached and that it has indexed documents. Check the returned
  revision, refresh result, file permissions and any partial/error status.
- **A source result cannot become a memory automatically.** That is expected.
  Propose an exact cited statement and review it explicitly in the inbox.

For engine-side provider profile details and connector behavior, see the
[source workflow overview](sources.md) and the [operation catalog](reference/operations.md).
