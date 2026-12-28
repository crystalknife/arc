# Self-hosting

One command runs a production ARC on your own machine: the web app and the API on one address, with HTTPS for a domain
name, and a database that nothing outside can reach. There is nothing to pay ARC for. A domain and a paid AI model, if you
choose them, cost what their sellers charge.

Everything goes through `deploy/arc.sh`. Run `bash deploy/arc.sh help` for the list of commands.

## What you need

- A machine with 4 GB of memory, about 10 GB of free disk, and [Docker](https://docs.docker.com/get-docker/) 25 or newer
  with Compose. Linux, macOS, or Windows with Docker Desktop and Git Bash.
- A copy of this repository: `git clone https://github.com/crystalknife/arc.git && cd arc`
- A Google account to create the sign-in client (below).
- A model provider: [Cloudflare Workers AI](https://developers.cloudflare.com/workers-ai/) (free daily allowance; you need
  the account id and an API token with Workers AI permission), or [OpenRouter](https://openrouter.ai/) with an
  [OpenAI](https://platform.openai.com/) key for document search.
- For others to reach ARC: a domain name whose DNS points at the machine, with ports 80 and 443 open. Certificates are
  requested and renewed by themselves. To only try ARC, use `localhost`.

## Create the Google sign-in client

ARC signs people in with Google and stores no passwords. Your address is `https://your.domain`, or `http://localhost`.

1. Open the [Google Cloud console](https://console.cloud.google.com/) and create a project.
2. Go to **Google Auth Platform**. Under **Branding**, set the app name and your support email.
3. Under **Audience**, choose **Internal** if everyone is in your Google Workspace. Otherwise choose **External**, and
   either add each person as a test user or publish the app.
4. Under **Clients**, create a client of type **Web application**.
5. Under **Authorized redirect URIs**, add your address followed by `/api/auth/callback`, for example
   `https://arc.example.com/api/auth/callback`.
6. Keep the **client ID** and **client secret** for the next step.

## Set up

```bash
bash deploy/arc.sh setup
```

It asks for the domain, the email of the first administrator, the Google client and the model provider, then builds and
starts ARC. The first build takes several minutes. It generates every other secret itself.

To skip the questions, pass the settings as options and the secrets as environment variables. Secrets are not options, so
they do not show up in the list of running programs:

```bash
export GOOGLE_CLIENT_SECRET=... CLOUDFLARE_AI_TOKEN=...
bash deploy/arc.sh setup --domain arc.example.com --admin-email you@example.com \
    --google-client-id ....apps.googleusercontent.com --provider workers_ai --cloudflare-account-id ...
```

For `--provider openrouter`, give `--llm-model` and set `OPENROUTER_API_KEY` and `OPENAI_API_KEY`. If port 80 is taken
on a machine where you only try ARC, add `--http-port 8080`.

The settings are written to `deploy/.env`, readable by you only. **Keep a copy of that file somewhere safe.** Backups do
not contain it, and without its `CONNECTOR_ENCRYPTION_KEY` stored connector credentials cannot be read again.

To change a setting later, edit `deploy/.env` and run `bash deploy/arc.sh update`.

## Sign in

Open your address and sign in with Google as the administrator you named. This person runs the installation: they create
users and companies, and get no access to a company's content unless they are added to it.

On `http://localhost`, use Chrome, Edge or Firefox. Safari does not keep the sign-in cookie without HTTPS.

## Add a company

```bash
bash deploy/arc.sh company add "Acme Technologies" admin@acme.com
```

This creates the company with that person as its administrator. They sign in with Google. Running it again says that the
company exists and changes nothing.

To add more people, the installation administrator creates the user under **Platform > Users**. The company's
administrator then adds that user ID on the **People** screen.

To remove a company and everything it holds:

```bash
bash deploy/arc.sh company remove acme-technologies
```

It shows how many rows will go, asks you to type the company id again (or pass `--yes`), takes a backup and removes that
company only. Accounts that belong to no other company are removed too. This also deletes the company's audit records; to
stop a customer but keep them, suspend the company in the web app instead.

## Connect other systems

Administrators connect GitHub, Slack, Linear and HubSpot with a token from the provider, without any setup. To offer
**Connect** for HubSpot, Salesforce, Google Drive and Gmail, create an app at the provider, add its id and secret to
`deploy/.env` and run `bash deploy/arc.sh update`. [Connectors](capabilities/CONNECTORS.md#connecting) lists the settings and
what to allow. The address to register there is `CONNECTOR_REDIRECT_URI` in the same file.

## Backups

```bash
bash deploy/arc.sh backup
```

The backup is written to `deploy/backups`, read back to check it, and the newest 7 are kept. Set `ARC_BACKUP_KEEP` in
`deploy/.env` to keep more. Updates and company removals take their own backups, rotated separately.

Run it every night with cron (`crontab -e`):

```cron
0 2 * * * cd /path/to/arc && bash deploy/arc.sh backup >>"$HOME/arc-backup.log" 2>&1
```

On Windows, create a daily task in Task Scheduler that runs `"C:\Program Files\Git\bin\bash.exe"` with the arguments
`-c "cd /c/path/to/arc && bash deploy/arc.sh backup"`.

> [!IMPORTANT]
> Backups are **not encrypted** and hold all company data. A backup on the same disk also does not survive that disk.
> Copy them to another place, encrypted, for example with `gpg --symmetric FILE` (and `gpg --decrypt` to read it again).

## Restore

```bash
bash deploy/arc.sh restore deploy/backups/arc-20260101-020000.dump
```

The backup is loaded into a new database first. Only when that worked are the two swapped, so a damaged file changes
nothing. The data from before stays in a database named `arc_previous` until the next restore.

### On a new machine

1. Install Docker and clone the repository.
2. Copy your saved `.env` to `deploy/.env`. Point the domain at the new machine.
3. `bash deploy/arc.sh setup`
4. `bash deploy/arc.sh restore /path/to/the/backup.dump`

Restore with the same or a newer version of ARC than the one that wrote the backup.

## Update

```bash
git pull
bash deploy/arc.sh update
```

This builds the new version while the old one keeps running, stops ARC, takes a backup and starts the new version. If it
is not healthy in time, the database is restored from that backup, the old version is started again and the command fails.
ARC is unavailable for a minute or so during an update.

Released versions can be downloaded in place of building: check out the tag and run
`bash deploy/arc.sh update --version 1.2.3` (also an option of `setup`). The images are for x86-64; on ARM, build.

An update that needs more than ten minutes to start, for example to rebuild a very large search index, counts as failed.
Set `ARC_HEALTH_TIMEOUT` (seconds) before running it to wait longer.

To undo an update that started fine but behaves badly:

```bash
bash deploy/arc.sh rollback
```

It returns to the version **and the data** from just before the last update, so whatever was added since leaves the app
(it stays in `arc_previous`). Only the last update can be undone.

## When it does not start

```bash
bash deploy/arc.sh status
docker logs --tail 100 arc-selfhost-arc-1    # ARC
docker logs --tail 100 arc-selfhost-web-1    # web server and certificates
```

| What you see | What to do |
|---|---|
| `Docker is not running` | Start Docker. On Linux, add your user to the `docker` group or use `sudo`. |
| `Port 80 is already in use` | Stop the other web server, or on localhost use `--http-port`. |
| The browser warns about the certificate, or cannot connect | The domain must point at this machine and ports 80 and 443 must be open to the internet. The web log names the reason. |
| `redirect_uri_mismatch` from Google | The redirect URI in the Google client must equal `GOOGLE_REDIRECT_URI` in `deploy/.env`. |
| Sign-in returns to the login page with "access denied" | That email has no account. Add the company or user first. |
| `Refusing to start outside APP_ENV=development` | A setting in `deploy/.env` is a development value. The message names it. |
| `password authentication failed` | `deploy/.env` was regenerated while the old database volume still exists. Put the old file back. |
| `Another arc.sh command is running` | Wait for it. If a command was killed, remove `deploy/.lock`. |
| ARC is down after you interrupted a command | `bash deploy/arc.sh setup` starts it again with the version and settings it had. |

If an update fails and going back fails too, the message names the backup. Run `bash deploy/arc.sh restore` with it.

To remove ARC **and all its data**:

```bash
docker compose -p arc-selfhost down
docker volume rm arc-selfhost_db arc-selfhost_caddy-data arc-selfhost_caddy-config
```

## Testing this yourself

`bash deploy/test.sh` sets up a throwaway ARC beside yours, on port 18080, and checks setup, companies, backup, restore,
both kinds of failed update and rollback. It removes everything it created.
