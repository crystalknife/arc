# Google Drive and Gmail

Both connectors only read. Neither has been run against a live Google account yet.

## What they bring in

| Connector | Target | Brought in | Left out |
|---|---|---|---|
| Google Drive | The id of a folder or a shared drive (the last part of its address) | Google Docs, Sheets (first sheet only) and Slides as text; PDF, Word, plain text and Markdown files; subfolders | Other file types, shortcuts, files over 10 MB, files you may not download, files Drive marks as abusive |
| Gmail | The name of a label you created, in one mailbox | One document per conversation, from the messages that carry the label | Attachments, drafts, spam, trash, system labels such as the inbox |

Everyone in your company can find what these connectors bring in.

Gmail does not give a new reply the label of its conversation by itself. A Gmail filter that applies the label to
matching mail keeps replies coming in.

A change to the folders inside a Drive target (added, renamed into or out of it, trashed) reads the whole target again.

## Setting up the Google app

1. In Google Cloud, create a project used only for these connectors, apart from the one for sign-in.
2. Enable the Google Drive API and the Gmail API.
3. Configure the consent screen with the scopes `drive.readonly` and `gmail.readonly`.
4. Create an OAuth client of type "Web application" with the address in `CONNECTOR_REDIRECT_URI`.
5. Set `GOOGLE_CONNECTOR_CLIENT_ID` and `GOOGLE_CONNECTOR_CLIENT_SECRET`.

## Google's review of these scopes

Google classes `drive.readonly` and `gmail.readonly` as **restricted**. An app that other organisations connect to
needs Google's verification, and because ARC stores what it reads on a server, a security assessment by an assessor
Google approves, repeated at least every 12 months. The assessment can cost money.

No verification is needed when:

- the app is **Internal**: the project belongs to your Google Workspace organisation and only its people use it, or
- the app stays in **Testing**: only the test users you list can connect, and for an external app the access ends
  after 7 days, so they have to connect again every week.

Sources: [restricted scope verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification),
[Gmail scopes](https://developers.google.com/workspace/gmail/api/auth/scopes),
[Drive scopes](https://developers.google.com/workspace/drive/api/guides/api-specific-auth),
[refresh token expiry](https://developers.google.com/identity/protocols/oauth2#expiration).
