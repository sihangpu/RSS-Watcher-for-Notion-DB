# RSS Watcher for Notion DB

A small Python RSS watcher that reads an RSS feed and upserts feed items into a Notion database with a consistent shape.

The default feed is the IACR ePrint RSS feed:

```text
https://eprint.iacr.org/rss/rss.xml?format=nonstandard
```

## Configuration

Set these environment variables:

| Variable | Required | Description |
| --- | --- | --- |
| `NOTION_TOKEN` | yes | Internal integration token for the Notion API. |
| `NOTION_DATA_SOURCE_ID` | no | Preferred for Notion API `2025-09-03` or newer. Target data source ID that contains the RSS rows. |
| `NOTION_DATA_SOURCE_NAME` | no | Data source name to choose when a database has multiple data sources. |
| `NOTION_DATABASE_ID` | no | Parent Notion database ID. With newer Notion API versions, the watcher resolves this to its data source. If omitted, it searches for a database named by `NOTION_DATABASE_NAME`. |
| `NOTION_DATABASE_NAME` | no | Database title to find through Notion search. Defaults to `RSS Feeds`. |
| `NOTION_REQUEST_RETRIES` | no | Attempts for transient failures on safely repeatable Notion API requests. Defaults to `3`. Page creation is never blindly retried. |
| `NOTION_RETRY_DELAY_SECONDS` | no | Delay between transient Notion API attempts. Defaults to `2`; set to `0` to retry immediately. |
| `RSS_URL` | no | RSS URL to ingest. Defaults to the IACR ePrint feed above. |
| `RSS_SOURCE_NAME` | no | Source label written to Notion. Defaults to `IACR ePrint`. |
| `RSS_LIMIT` | no | Maximum items to process from the feed. Defaults to all items. |
| `RSS_USER_AGENT` | no | User-Agent used for RSS fetches. Defaults to a browser-like Chrome User-Agent to avoid feeds rejecting generic crawler clients. |
| `RSS_FETCH_RETRIES` | no | Number of attempts for transient RSS network failures such as TLS EOFs and read timeouts. Defaults to `3`. |
| `RSS_FETCH_RETRY_DELAY_SECONDS` | no | Delay between transient RSS fetch attempts. Defaults to `5`; set to `0` to retry immediately. |
| `RSS_SEEN_STATE_PATH` | no | Local JSON file used to remember RSS items that have already been parsed. Defaults to `rss_seen_state.json`. |
| `RSS_SEEN_STATE_MAX_ITEMS` | no | Maximum remembered RSS items in the local seen-state file. Defaults to `10000`. |
| `RSS_BOOTSTRAP_SEEN` | no | When `1`, the first run records all currently visible RSS items as already seen and creates nothing. Defaults to `1`. |
| `RSS_LOG_MAX_BYTES` | no | Daemon log rotation size in bytes. Defaults to `1000000`. |
| `RSS_LOG_BACKUP_COUNT` | no | Number of rotated daemon log files to keep. Defaults to `3`. |
| `NOTION_VERSION` | no | Notion API version. Defaults to `2026-03-11`. |

For Notion API `2025-09-03` and newer, Notion separates databases from data sources. If creating/querying rows fails with a database ID, set `NOTION_DATA_SOURCE_ID` to the data source that backs the database, or keep `NOTION_DATABASE_ID` as the parent database ID and let the watcher resolve the data source automatically.

## Expected Notion properties

The watcher can find a Notion target named `RSS Feeds` when no explicit ID is provided. With newer Notion API versions this resolves to a data source; with older versions it resolves to a database. It inspects the target schema and writes only matching properties. It supports common RSS fields such as:

- `Name` / `Title` as the title property
- `URL` / `Link` as the item URL
- `Source`
- `Published` / `Date`
- `Summary` / `Description`
- `GUID`
- `Authors` / `Author`
- `Tags` / `Categories`
- `Status` / `Read`

Freshness is tracked by the local seen-state file. Each normal run first filters out RSS items whose URL/GUID is already in `rss_seen_state.json`; for each remaining fresh item, it runs a filtered Notion query with `page_size=1` to check whether that URL/GUID already exists before creating a page.
If you manually delete a Notion item, the watcher will not re-add it because the RSS item remains recorded in the local seen-state file.

On the first run, the watcher bootstraps `rss_seen_state.json` with all currently visible RSS items and creates nothing. This prevents old feed items, including ones you deleted from Notion, from being imported as if they were new. After that, only RSS items that appear for the first time are eligible to be created.
Set `RSS_BOOTSTRAP_SEEN=0` only if you intentionally want the first run to import missing current feed items.

The seen-state file is a rolling local cache capped by `RSS_SEEN_STATE_MAX_ITEMS`. Keep this value larger than the largest feed window you expect to see; if an old deleted item ages out of the cache and later appears in the RSS feed again, it may be eligible for import again.

List-valued feed fields, such as authors and categories, are written as clean text or native Notion select values instead of Python list formatting like `['value']`.
The RSS item abstract/description is also written into the Notion page body as a paragraph, truncated to Notion's 2000 UTF-16 code-unit limit.
Inline math surrounded with `$...$` in the description is sent to Notion as equation rich text.

## Run

```bash
python3 rss_watcher.py
```

For a one-off run against the default IACR feed and a database named `RSS Feeds`:

```bash
NOTION_TOKEN=secret_... python3 rss_watcher.py
```

If IACR rejects an automated runtime, override the RSS headers instead of relying on a generic crawler identity:

```bash
RSS_USER_AGENT="Mozilla/5.0 ..." NOTION_TOKEN=secret_... python3 rss_watcher.py
```

## Background watcher on macOS

The CLI daemon can run the watcher in the background every hour and install a per-user macOS LaunchAgent. The LaunchAgent starts when you sign in and reuses the Python 3 interpreter that runs `rss_daemon.py` during setup.

Create an ignored local `.env` file:

```bash
python3 rss_daemon.py --init-env
open -e .env
```

Include the script name: `python3 rss_daemon.py --init-env`. Running `python --init-env` passes an unknown option directly to Python and does not invoke the RSS daemon. On macOS, the generated `.env` is restricted to the current user (`0600`) because it contains the Notion token.

If `python rss_daemon.py ...` reports a missing `libssl.1.1.dylib`, that `python` is an outdated pyenv build linked to the removed Homebrew OpenSSL 1.1 library. Use the working Homebrew interpreter explicitly:

```bash
/opt/homebrew/bin/python3 rss_daemon.py --init-env
/opt/homebrew/bin/python3 rss_daemon.py --install-startup
```

Installing the startup service with this interpreter records its full executable path in the LaunchAgent, so it will not use the broken pyenv shim after login.

Fill in at least these values:

```text
NOTION_TOKEN=secret_...
NOTION_DATA_SOURCE_ID=
NOTION_DATABASE_NAME=RSS Feeds
NOTION_REQUEST_RETRIES=3
NOTION_RETRY_DELAY_SECONDS=2
RSS_URL=https://eprint.iacr.org/rss/rss.xml?format=nonstandard
RSS_SOURCE_NAME=IACR ePrint
RSS_INTERVAL_MINUTES=60
RSS_FETCH_RETRIES=3
RSS_FETCH_RETRY_DELAY_SECONDS=5
RSS_SEEN_STATE_PATH=
RSS_SEEN_STATE_MAX_ITEMS=10000
RSS_BOOTSTRAP_SEEN=1
RSS_LOG_MAX_BYTES=1000000
RSS_LOG_BACKUP_COUNT=3
```

Then run:

```bash
python3 rss_daemon.py --once --limit 1
python3 rss_daemon.py --start
python3 rss_daemon.py --install-startup
python3 rss_daemon.py --status
```

Useful management commands:

```bash
python3 rss_daemon.py --stop
python3 rss_daemon.py --uninstall-startup
```

The daemon reads settings from `rss_config.json`, then `.env`, then real environment variables. Later sources override earlier ones.
Token-bearing local files such as `.env`, `.env.*`, and `rss_config.json` are ignored by git.
The seen-state file `rss_seen_state.json` is also ignored by git and should stay on the machine running the daemon.
Logs are written to `rss_watcher.log`, which is also ignored. The daemon rotates logs at `RSS_LOG_MAX_BYTES` and keeps `RSS_LOG_BACKUP_COUNT` old files.
Transient RSS network failures are retried according to `RSS_FETCH_RETRIES`; if all attempts fail, the daemon skips that run, logs a warning, and tries again on the next interval.
Transient failures on safely repeatable Notion reads and queries use `NOTION_REQUEST_RETRIES`. Page creation is not automatically replayed after an ambiguous network failure, which avoids duplicate pages; the daemon logs a warning and checks again on the next interval.

`--install-startup` writes `~/Library/LaunchAgents/com.rss-notion.watcher.plist`, loads it with `launchctl`, and starts the watcher for the current macOS login session. It does not store the Notion token in the plist; settings continue to come from the ignored `.env` file. A pre-login system LaunchDaemon would require administrator privileges and is intentionally not installed.

## Windows startup

The same CLI remains compatible with Windows. To start after the current user signs in, run this from a normal PowerShell:

```powershell
python rss_daemon.py --install-startup
```

The login task uses the current user's Windows SID and interactive token, waits 30 seconds after login, and is allowed to run on battery power. Installation also starts it immediately.

To start before sign-in, open PowerShell **as Administrator** and install the boot task:

```powershell
python rss_daemon.py --install-boot
```

The boot task runs as Windows `SYSTEM`, waits one minute after boot so core services can initialize, and also has a login fallback trigger. Task Scheduler ignores the fallback if the boot instance is already running. The task retries three times after an unexpected process failure and can run on battery power. Installation starts the task immediately as a health check; `python rss_daemon.py --status` should report `running=True` shortly afterward.

`--install-boot` replaces an older task with the same name, so rerun it after upgrading from an earlier version. The `SYSTEM` account must be able to read the project directory and its `.env` file. Avoid an encrypted user-only directory; if necessary, move the project to a machine-readable location such as `C:\RSS` and reinstall the task from there.

Windows management commands are the same:

```powershell
python rss_daemon.py --status
python rss_daemon.py --stop
python rss_daemon.py --uninstall-startup
```
