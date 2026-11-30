# PyJira

PyJira is a small Tkinter desktop companion for Jira Cloud.

## Features

- The Home page combines clocks, the stopwatch, and assigned issues. It defaults to the **In Progress** status category.
- In **Settings → Jira → Home filters**, choose Home status categories and filter by project-key prefix, issue type and status. Choices come from loaded assigned issues; saved selections remain available even if no current issues match. Empty project, type or status selections mean all; no selected status categories means no issues. These filters do not affect the Jira page.
- Set a default stopwatch worklog description in **Settings → Jira → Stopwatch worklog**; it can be edited before logging and does not apply to manual worklogs.
- The Jira page shows all issues assigned to the connected user, including all statuses and issue types.
- Filter the Jira page by project-key prefix, issue type and status found in the loaded issues. Select multiple values per filter; filters combine and do not affect Home. A filter with no selections shows all; selections no longer present after a refresh are removed.
- Shows Jira issue-type icons next to their names in both issue lists.
- Shows the Jira user's avatar at the bottom of the navigation bar, falling back to the computer account picture when available; otherwise the icon is hidden. Jira may provide a Gravatar URL, which sends the avatar's identifier to Gravatar without Jira credentials. A Gravatar default image may also be fetched through WordPress's image proxy.
- Click an issue-table header to sort ascending, descending, then return to Jira's original order.
- Displays issue details on selection; right-click an issue and choose **View Details** to open a themed, resizable, scrollable window with the Jira issue-type icon in its title bar. Under **Settings → Jira → Issue fields**, Jira issue types load automatically when connected; select a type and choose its standard and custom fields. Types without their own selection show the standard layout and no custom fields. Changes are staged until the shared **Save** button is used. Import or export the per-type selections as JSON; merge replaces matching type configurations, while replace removes other configurations. Version 2 exports contain type and field IDs and names, not credentials or issue data. Previous global custom-field selections and version 1 imports are not applied to types. Jira type and custom field IDs are site-specific, so imported selections may not match another site. Missing fields are marked unavailable, and a field with no value is marked not set.
- Requires confirmation before posting a comment, changing an issue state, or logging work.
- Provides analog and digital world clocks for Brisbane, Melbourne, Perth, Memphis, and New Zealand, plus a resumable stopwatch.
- Search IANA time zones, with recently used zones shown first. Add clocks with optional nicknames from the Clock page header; each IANA time zone can be added once. Clocks appear as cards that wrap to the window width, with a larger location name, the date, the day and UTC offset relative to your time zone, and a day or night tint. Your own time zone is highlighted. Drag a card to reorder it, or right-click it (or use its ⋯ button) to rename, move or remove it.
- Home shows the first five clocks, plus more when the window is wide enough.
- General settings choose 12- or 24-hour clocks and the initial window size, and show current window and display resolution. The last window position is restored on startup.
- The Save button below Settings saves changes across all tabs together. Leaving Settings without saving discards the draft, including issue-field imports and Always on Top changes made there. Exporting fields exports the current draft. Connect / verify saves Jira connection settings before connecting; Apply window size changes the current window without saving the startup size.
- In **Settings → Theme**, set the system theme polling interval from 0 to 86400 seconds (default 5). Zero disables periodic polling; selecting System mode still detects the theme once.
- Always on top: use View → Always on Top, the Settings → General checkbox, or the shortcut (default Ctrl+Shift+T, changeable in General settings). The choice is remembered between launches. Optionally, the window can become semi-transparent (30–100% opacity) while PyJira is not focused. Some Linux window managers ignore always-on-top or transparency.
- Use Ctrl+1 through Ctrl+4 to open Home, Clock, Jira and Settings, and Ctrl+R to refresh issues. Right-click an issue for actions or use the application menus.
- On the Jira page, right-click an issue and choose **Log Work** to enter a Jira duration (for example `1w 2d 3h 30m`), an editable local start time and an optional description. Jira interprets days and weeks using its own time-tracking settings. Manual worklogs do not change the stopwatch.
- Undo or redo the last stopwatch clear. Undo restores the recorded time paused; already logged time remains marked as logged.
- Worklog notifications can use the system sound, a custom WAV file or no sound, and can show a desktop notification. Desktop notifications are enabled by default.
- Choose from 100 colour palettes and Light, Dark, or System mode in Settings. Apply previews both selections; Save keeps them, and Cancel or leaving the Theme tab restores the saved choices. System follows the OS while keeping the selected palette.
- Supports OAuth 2.0 (3LO) and Jira Cloud API-token authentication.

System mode follows Windows and macOS appearance, or the Linux desktop portal/GNOME settings when available. If detection is unavailable, the app reports the problem; a saved System theme falls back to its Dark variant until detection succeeds.
System appearance is checked in the background at the configured interval rather than using platform-specific event listeners.
The original Omolon and Purple Love palettes are dark; Windy and Mango are light. Each now has a counterpart in the other mode. The 99 non-default palettes are inspired by [uiGradients](https://uigradients.com/); see [third-party notices](./THIRD_PARTY_NOTICES.txt) for attribution.

The app only presents transitions Jira reports for the selected issue. Configure the Jira workflow to allow the relevant destinations; PyJira does not assume a universal “next” state.
Jira requests do not automatically follow HTTP redirects. Wait for an in-progress
request to finish before changing Jira connection settings or submitting a draft.
Home and Jira refresh automatically when connection details are available. Automatic
and manual refreshes each have their own 10-second cooldown; an automatic refresh
is deferred until its cooldown ends if the page remains open.
The Home and Jira footers show the time of the last successful issue-list refresh; the issue details window has its own refresh timestamp, separate from Jira's issue update time.
Select an issue on either page to log stopwatch time from Home. After a successful
worklog, clear the stopwatch before starting again. Log time is available after
the stopwatch reaches one minute; shorter worklogs can be rejected by Jira.

## Run

Python 3.9 or later is required.

### Launch scripts

These create `.venv` and install `requirements.txt` if needed (and again whenever it changes), then start PyJira:

| Platform | Command |
| --- | --- |
| Windows | Double-click `run.bat`, or run `.\run.ps1` |
| macOS | Double-click `run.command`, or run `./run.sh` |
| Linux | `./run.sh` |

On macOS and Linux, make the scripts executable once with `chmod +x run.sh run.command`. Linux may also need Tk installed (for example `sudo apt install python3-tk`).

### Manual setup

Use a virtual environment so dependencies stay isolated from your system Python.

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python main.py
```

macOS and Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python main.py
```

`tzdata` is included because Windows does not normally provide the IANA time-zone database used by the world clocks.

## Configure Jira

Open **Settings → Advanced → Jira connection**, select an authentication style, enter the required values, save, then use **Connect / verify**.

### OAuth 2.0 (3LO)

Create/configure an OAuth 2.0 integration in the Atlassian developer console. Register
`http://localhost:3000` as the callback URL by default. To change it, enter the full
HTTP localhost or 127.0.0.1 URL including its port in **Settings → Advanced → Other**, and
register the exact same URL with Atlassian.
Add these scopes to the app:

```text
read:jira-work read:jira-user write:jira-work offline_access
```

Enter the client ID and client secret. After authorization, select the Jira site to use if more than one is available.
If authorization is waiting for the browser, use **Cancel connection** in Settings.
An HTTP request already in progress must finish before settings can be changed.

### API token

Enter the Atlassian account email, API token, and HTTPS Jira Cloud site URL, for example `https://example.atlassian.net`. Use the site root without a path, query, or non-standard port.

## Local configuration and credentials

PyJira saves non-secret settings in `config.ini` beside `main.py`, replacing the file only after a complete write. The OAuth client secret, access and refresh tokens, and API token are stored in the OS credential store (Windows Credential Manager, macOS Keychain, or Linux Secret Service/KWallet). On first launch, existing plaintext credentials are migrated before being removed from the configuration file. If the credential store is unavailable or migration fails, PyJira will not save settings or connect to Jira; resolve the problem and restart the app.
Configuration values do not expand `%(name)s` references. Existing escaped percent signs remain supported.
Rotating logs are stored beside the application as `pyjira.log` (up to three backups).
Debug logging can be enabled in **Settings → Advanced → Other**. Variable details are omitted
from the file log to avoid recording credentials or response data.

The configuration file and temporary files used to save it are ignored by Git. Back up or remove any older copies that may contain plaintext credentials, and revoke or rotate credentials that may have been exposed. Credentials are tied to the configuration file's location and the OS account. After moving the app or changing OS accounts, either restore the original location/account or clear `credentialref` in `config.ini`, restart, and reconnect to Jira; old credential-store entries can be removed using the OS credential manager. On Linux, an unlocked Secret Service or KWallet backend and its system dependencies must be available.

## References

- [Jira Cloud REST API v3](https://developer.atlassian.com/cloud/jira/platform/rest/v3/)
- [OAuth 2.0 (3LO) apps](https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/)
- [Basic auth for REST APIs](https://developer.atlassian.com/cloud/jira/platform/basic-auth-for-rest-apis/)
