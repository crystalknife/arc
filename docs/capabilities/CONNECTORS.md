# Connectors

A connector reads one place in another system, such as a Slack channel or a Drive folder, and keeps its records up to date
in the Company Brain. Administrators manage them under **Company Brain > Sources**.

HubSpot, Salesforce, Google Drive and Gmail are built from the providers' documentation and tested against recorded
responses. **They have not been run against live accounts yet.**

## What each one brings in

| Connector | Target | Brought in | Left out |
|---|---|---|---|
| GitHub | `owner/repository` | Issues | Pull requests, comments |
| Slack | The name of a channel the ARC app was invited to | Messages | Files, replies inside threads |
| Linear | A team key, such as `ENG` | Issues | Comments |
| HubSpot | `tickets`, `deals`, `companies` or `notes` | The main fields of each record | Custom fields, attachments |
| Salesforce | `Case`, `Account`, `Opportunity` or `Knowledge` | The main fields; cases with their comments | Custom fields, attachments |
| Google Drive | The id of a folder or a shared drive (the last part of its address) | Google Docs, Sheets (first sheet only) and Slides as text; PDF, Word, plain text and Markdown files; subfolders | Other file types, shortcuts, files over 10 MB, files you may not download, files Drive marks as abusive |
| Gmail | The name of a label you created, in one mailbox | One document per conversation, from the messages that carry the label | Attachments, drafts, spam, trash, system labels such as the inbox |

> [!IMPORTANT]
> Everyone in your company can find what a connector brings in. Permissions per document are planned, so connect only
> places that everyone may read.

Personal data is masked before a record is stored, as with every document.

Gmail does not give a new reply the label of its conversation by itself. A Gmail filter that applies the label to
matching mail keeps replies coming in.

A change to the folders inside a Drive target (added, renamed into or out of it, trashed) reads the whole target again.

## How a sync works

- It runs every 15 minutes, every hour, once a day or only when asked, and right after a connector is added.
- ARC keeps its place in the source and reads only what changed since. Once a week it reads everything again.
- What was deleted at the source is removed from ARC too: with the next sync if the provider reports deletions, and with the
  weekly full read for Slack, GitHub and issues moved to another Linear team.
- When a provider limits requests, ARC waits as long as the provider asks and then continues where it was.
- One record that cannot be stored does not stop the others. It is counted on the screen and tried again.
- When the provider withdraws the access, the schedule stops and the screen asks for a new connection. The documents stay.
- Deleting a connector also deletes the documents only it brought in, unless you choose to keep them.

## Reading and acting are separate

A connection for reading can never write. The tools that act (`post_channel_message`, `create_ticket`) need their own
connection, an approval by a second person, and a connector for the same place
([agent tools](AGENT_TOOLS.md#connectors-now-have-a-write-side)).

## Connecting

GitHub, Slack, Linear and HubSpot accept a pasted token. HubSpot, Salesforce and Google also offer **Connect**, which
signs in at the provider. For that, whoever runs ARC creates an app at the provider once and sets its id and secret;
without them, Salesforce and Google are not offered. Tokens are stored encrypted and are never shown again.

Register this address with every app. It is the value of `CONNECTOR_REDIRECT_URI`: your address followed by
`/api/auth/connectors/callback`.

| Provider | Create | Allow | Settings |
|---|---|---|---|
| HubSpot | A public app | `oauth`, `crm.objects.tickets.read`, `crm.objects.tickets.write`, `crm.objects.deals.read`, `crm.objects.companies.read`, `crm.objects.contacts.read` | `HUBSPOT_CLIENT_ID`, `HUBSPOT_CLIENT_SECRET` |
| Salesforce | An External Client App with PKCE | `api`, `refresh_token` | `SALESFORCE_CLIENT_ID`, `SALESFORCE_CLIENT_SECRET` |
| Google | See below | `drive.readonly`, `gmail.readonly` | `GOOGLE_CONNECTOR_CLIENT_ID`, `GOOGLE_CONNECTOR_CLIENT_SECRET` |

Salesforce has no permission that only reads. Connect with a user whose profile may only read.

### The Google app

1. In Google Cloud, create a project used only for these connectors, apart from the one for sign-in.
2. Enable the Google Drive API and the Gmail API.
3. Configure the consent screen with the scopes `drive.readonly` and `gmail.readonly`.
4. Create an OAuth client of type "Web application" with the address in `CONNECTOR_REDIRECT_URI`.
5. Set `GOOGLE_CONNECTOR_CLIENT_ID` and `GOOGLE_CONNECTOR_CLIENT_SECRET`.

### Google's review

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
