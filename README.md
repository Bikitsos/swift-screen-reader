# Swift Screen Reader

A Windows tool for a point of sale: when called, it takes a **screenshot of a preselected screen area** (for example the POS subtotal), **reads the amount with OCR** and **takes the card payment** for it on a full-screen payment screen, then presses a POS button of your choice to continue. It stays resident in the system tray, so it reacts in a fraction of a second to a keyboard shortcut, the command line, another program or a local HTTP call.

The card terminal is a JCC in-store terminal through JCC Cloud ECR, or a built-in simulator for trying the app without one.

Built with [PySide6](https://doc.qt.io/qtforpython/) and managed with [uv](https://docs.astral.sh/uv/).

## Features

- Drag-select the capture area once over a dimmed screen; it is remembered in physical pixels and works with multiple monitors and mixed scaling (100%, 150%, 200%...)
- Resident tray service, started with Windows by the installer, that answers capture calls immediately
- Global keyboard shortcuts that work anywhere, also while the app is hidden in the tray (default **Ctrl+Shift+F9** capture, **Ctrl+Shift+F10** select area, **Ctrl+Shift+F11** pick the POS button; configurable)
- Other ways to call it:
  - `SwiftScreenReaderCli.exe`: console tool that prints the saved file path (Qt-free, starts fast)
  - `SwiftScreenReader.exe --capture`: same, for launchers and shortcuts that want a windowed exe
  - `http://127.0.0.1:8765/capture` (JSON with the path) or `/capture.png` (the image itself, nothing saved)
- With no arguments the command line uses all the app's settings, starting the app in the tray if it isn't running
- PNG output to a folder of your choice, with a file name pattern (`{timestamp}`, `{date}`, `{time}`) or a fixed name such as `latest.png` that is overwritten on each capture
- Files are written atomically, so a program watching the folder never reads a half-written image
- Optional copy to the clipboard and tray notification after each capture
- Reads the amount after a label (default `Subtotal`) with the OCR engine built into Windows: no extra software, about 30 ms
- Full-screen payment screen: "Processing payment..." then "Transaction successful", which closes by itself and presses a POS button you picked (Ctrl+Shift+F11); failures stay until the operator taps. Other captures are refused meanwhile, so nothing is charged twice
- A `.json` file next to each screenshot with the text read, the amount and the payment result
- Detailed activity log (`logs\activity.log`, one file per day, kept 90 days) of every capture, OCR result, payment step and setting change
- "Show area" briefly outlines the current capture area on screen
- In-app updates from GitHub Releases

## Requirements

- Windows 10 or 11
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Python 3.10+ (uv can install it for you)

## Installation

```powershell
git clone <repo-url> swift-screen-reader
cd swift-screen-reader
uv sync
```

## Usage

### Tray app (the service)

```powershell
uv run screen-reader-gui              # open the window and the tray icon
uv run screen-reader-gui --minimized  # start hidden in the tray (what Windows startup uses)
uv run screen-reader-gui --select     # start by selecting the capture area
```

- **First run:** on the **Home** page click **Select area...**, drag over the amount on the POS screen (include the `Subtotal` label), release. Esc or right-click cancels. The dashed outline shows the previous area. Then use **Payment → Test: read the amount now** to check that the amount is read correctly.
- **Window:** a sidebar with **Home** (status, Capture now, last transaction, tips), **Transactions** (history), **Capture** (area and screenshot folder), **Payment** (OCR and card terminal), **Shortcuts**, **Service** (HTTP endpoint, administrator, password, clean-up) and **Activity log**. Changes are saved immediately.
- **Tray icon:** blue means the service is running. Click it to open the window; right-click for Capture now, Select area..., Show area, Open screenshots folder, About and Quit.
- Closing the window keeps the service running in the tray. Only one copy runs per user; starting it again just opens the running window.
- You can also type the area (X, Y, width, height in physical pixels) on the **Capture** page.

Settings are saved to `%APPDATA%\Swift Screen Reader\settings.json`.

### Settings password

Staff can use the **Home** and **Transactions** pages freely. Everything that changes the setup asks for the **settings password** first: the Capture, Payment, Shortcuts, Service and Activity log pages, selecting the capture area and picking the POS button (from the window, the tray, the shortcuts or the command line), Quit, Restart as administrator, installing an update and deleting history. The default password was given by the owner; it is not written anywhere in the app or this repository, only a salted PBKDF2 hash of it.

- Once entered, the settings stay unlocked for 10 minutes of use, until **Service → Lock now**, or until the window is closed.
- After 5 wrong passwords, no further tries are accepted for 60 seconds.
- **Service → Change password...** sets a new one (stored as a hash in the settings file); **Use default password** goes back to the default.
- Unlocks, wrong passwords and password changes are logged; the password itself never is.
- `SwiftScreenReaderCli.exe quit` (and the installer) can still close the app without the password, so scripts and updates keep working.

### Keyboard shortcuts

| Shortcut (default) | Action |
| --- | --- |
| **Ctrl+Shift+F9** | Capture the area now (asks you to select one first if none is set) |
| **Ctrl+Shift+F10** | Select a new capture area |
| **Ctrl+Shift+F11** | Pick the POS button to press after a successful payment |

They are system-wide: they work in any program while the app runs, even hidden in the tray. To change one, click its box in the window and press the new keys; the **×** turns it off and **Default** restores it. A shortcut needs Ctrl, Alt or Win plus a letter, digit, F-key or navigation key; F1-F24, Print and Pause also work on their own. If another program already uses a combination, the window shows it in red and you can pick a different one. The tray menu lists the active shortcuts.

### Payment flow

Every capture made through the running app (shortcut, **Capture now**, the command line or HTTP `/capture`) runs a transaction:

1. The screenshot is saved.
2. All monitors are covered with a dark screen: **Reading amount...**, then **Processing payment...** with the amount and a spinner. Mouse clicks and keys are swallowed.
3. The amount is read with Windows OCR: the number after the label (default `Subtotal`) on the same line, the next one, or just before it. `12.50`, `1,234.56`, `1.234,56`, `€ 12,50` are all understood. Because Windows OCR sometimes drops a number or reads `00` as the letters `O O`, the screenshot is read in up to five prepared versions (original, dark text on light, with a border, larger), letters that look like digits are fixed inside numbers (`7.OO` → `7.00`), and truncated reads (`45.`) are ignored. An amount is used only when two reads agree or a single clear read is contradicted by none; otherwise nothing is charged. This usually takes 10-30 ms. The log and the `.json` list each read when more than two were needed.
4. The amount is sent to the card terminal: a **JCC in-store terminal** through JCC Cloud ECR (see below), or the built-in simulator that approves every payment after a short delay (default 2 s).
5. The result is shown:
   - **Transaction successful** (green) with the amount. After 2 seconds it closes by itself and the app **presses the POS button you picked** (see below), so the operator doesn't have to touch anything.
   - **Transaction declined / failed** (red) with the reason from the terminal (declined, cancelled on the terminal, card removed, no connection, ...)
   - **Partially paid** (orange): the card only covered part of the amount; collect the rest another way
   - **Payment status unknown** (orange): no clear answer came back (network problem or the terminal never answered). Check the terminal before charging again; **Home → Check payment again** asks JCC later
   - **Nothing to pay** (orange) when the amount is 0.00; nothing is charged
   - **Could not read the amount** (orange) with the text that was read; nothing is charged

   Every result except success stays on screen until the operator **taps anywhere** (or presses a key), because someone has to see it.

Until the transaction is finished (the success screen has closed and the button was pressed, or another result was tapped away), new captures are refused (the shortcut is ignored, the command line gets an error, HTTP returns 409), so a double press never charges twice. The payment screen is hidden from screen capture (Windows 10 2004 or later). It is not a Windows lock: no password is needed, and system keys such as the Windows key and Ctrl+Alt+Del still work.

On the **Payment** page you can change the label, test the OCR on the current screen, choose the terminal and currency, set the simulated processing time, or turn the payment (or the OCR) off. With payment off, the amount is only read and recorded, without the payment screen. A command-line capture with `--direct` only saves the screenshot.

### JCC in-store terminals (Cloud ECR)

Payments go to a JCC card terminal through JCC's cloud: the app sends the amount to JCC, JCC shows it on the terminal, the customer pays there, and the result comes back. Set it up on **Payment → Terminal: JCC in-store terminal (Cloud ECR)**:

| Setting | |
| --- | --- |
| JCC address | Empty = JCC's test environment (`https://devapihub.test-jcc.com.cy/ecrMS`). JCC gives the production address |
| App Id / App secret | From JCC. The secret is stored **encrypted for the Windows user** (DPAPI) and is never shown, logged or written to the `.json` files. Removing it asks for confirmation |
| Terminal Id | The terminal's 12-digit id. **Load terminals** lists the active terminals of this App Id |
| Terminal language | English or Greek on the terminal |
| The card terminal prints its receipt | Otherwise the receipt text is only returned and saved in the `.json` |
| Test mode | Test environment only: JCC answers **always approve**, **always decline**, or **random** (80% approved, 20% declined, chosen per payment; the log shows which) by itself without using the terminal, to try the screens |

**Test connection** checks JCC's service, the login (App Id and secret) and that the Terminal Id is one of the account's active terminals.

HTTPS certificates are verified through Windows itself, like a browser does (so a POS that is missing JCC's root certificate downloads it, and company or antivirus certificates are trusted), with Mozilla's root list as a fallback. If no check succeeds, the error asks to check the PC's date and time and Windows root certificate updates.

JCC only lists terminals that are online. If **Load terminals** says there is no active terminal (JCC answers "Active terminals were not found"), the App Id and secret are correct but no terminal of this App Id is connected: turn it on, check its network and that it is in Cloud ECR mode, or ask JCC to activate it for the App Id. A payment sent to an offline terminal shows **Card terminal offline** (nothing is charged).

How a payment runs: the app sends the payment with a unique 12-digit reference (`systemId`, from the date and time) and waits up to 30 s for the terminal; if the customer takes longer it keeps asking JCC every 1.5 s, for up to about 3 minutes. Requests are signed with HMAC-SHA256 as JCC requires. JCC's response codes are mapped to approved (`00`, `01`, `70`, `71`), partially paid (`04`), declined (card problems such as declined, cancelled, card removed, expired, timeouts), failed (terminal, connection or setup problems) or unknown (anything that doesn't prove the outcome, including unrecognised codes). Each failure screen tells the operator what to do in plain English (for example *Card declined: ask the customer for another card or another way to pay. Nothing was charged.*) and shows `Code xx · Ref <reference>` in small text for support; the Home page shows the same. The full table of all 51 codes is in [docs/jcc-cloud-ecr-notes.md](docs/jcc-cloud-ecr-notes.md). The log and the `.json` record the JCC transaction id, `systemId`, response code, auth code, receipt and batch numbers, RRN, card type, the last 4 digits of the card and the receipt text; sensitive card data (track 2, PIN data, encrypted card number, expiry date, cardholder name) is dropped as soon as it arrives. If the amount the terminal reports differs from the one sent, a warning is logged.

API details, the signing recipe and the response codes: [docs/jcc-cloud-ecr-notes.md](docs/jcc-cloud-ecr-notes.md).

### Pressing a POS button after a successful payment

To continue on the POS automatically (for example its **Done** or **Card paid** button):

1. Press **Ctrl+Shift+F11** anywhere (or **Payment → Pick button...**, or **Pick POS button...** in the tray menu). The screen dims slightly and shows *Tap the POS button to press after a successful payment*.
2. Tap (or click) the button once. Its position is saved and briefly marked with a red target. Esc or right-click cancels.

After each approved payment the success screen closes after the time set in **After a successful payment** (default 2 s, 1-30 s), then the app presses that point with a simulated **touch** (or, if you choose, a **mouse click**; the mouse pointer is put back afterwards). **Show** marks the saved position, **Test tap** presses it now. Turn off *Close the success screen automatically* to go back to tapping it away by hand, or *Then press this POS button* to close it without pressing anything. Taps are only made after a success, never after a failure.

#### When the POS program runs as administrator

Windows does not let a normal program send taps or clicks to a program that runs as administrator. If your POS does, Swift Screen Reader must run as administrator too, otherwise the log shows *"... runs as administrator, so Windows blocks simulated taps"* and the button is not pressed. The app warns about this as soon as you pick a button in such a program, and on the **Home** page after a failed tap.

1. **Service → Restart as administrator** (or the button on **Home**). Windows asks for permission once. The window title then ends in *(Administrator)*.
2. Tick **Service → Start with Windows as administrator**. This creates a Task Scheduler task named *Swift Screen Reader* that starts the app as administrator at logon, without a permission prompt, and removes the normal startup entry. Updates restart the app through the same task. Untick it to go back to a normal start.

The POS can keep calling `SwiftScreenReaderCli.exe` as before; the command line also reaches the app when it runs as administrator. Uninstalling removes the task.

### Transactions page

**Transactions** (no password needed) lists every capture with its result, newest first: time, amount, tip, result (coloured), JCC response code, auth code, reference, source and what the operator was shown. **Show** filters by result (approved, declined or failed, partial or unknown, not charged) and the search box finds an amount, code, reference or auth code. The line above the list counts the shown transactions and adds up the approved amounts and the tips. Selecting a transaction shows all its details below: the operator message, the tip and the total charged, the amounts the terminal reported, JCC transaction id, receipt and batch numbers, RRN, card type and last 4 digits, the POS button tap, any re-checks, what the OCR read and the terminal's receipt text. **Open screenshot** (or a double-click) and **Open details (.json)** open the files; for a JCC payment whose status is unknown, **Check payment again** asks JCC and updates the record. The list is read from the `.json` records in the screenshots folder (up to the newest 5,000) and refreshes after each transaction.

**Tips:** the app never sends a tip. The customer adds it on the JCC terminal (JCC has many terminal types) and JCC reports the tip itself in `modifiedAmount` or `netAmount` (in cents) in the answer; as a fallback, a `finalAmount` above the amount sent is taken as a total including the tip. The tip and the total charged are recorded (`payment.tip` and `payment.charged` in the `.json`) and shown on the success screen ("EUR 7.00 + tip EUR 1.50 = EUR 8.50"), on Home and on the Transactions page. The POS sale itself is not changed: the tip is extra on the card.

**Tips on Home and cash-out:** the **Tips** box on Home shows the tips of approved card payments that were not cashed out yet (total, number of payments, last cash-out). **Cash out tips...** (no password needed) asks twice: first "Cash out EUR X in tips from N card payment(s)?", then a second warning where **Cancel** is the default and only **Yes, cash out EUR X** goes ahead. The total then goes back to 0. Every cash-out is logged and kept in `tips-cashouts.json` in the screenshots folder (time, amount per currency, which transactions), which clean-up never deletes. Tips are tracked per transaction, so a tip found later by **Check payment again** is still counted. Deleting history removes the records of tips that were not cashed out yet, so cash out before deleting.

### Clean-up

**Service → History and clean-up** (password) shows how much disk space the screenshots, transaction records and logs use, and:

- **Delete history** older than N days (default 30), or **Delete all history...** (asks for confirmation).
- **Only delete screenshots, keep the transaction records**: frees the space taken by the images while keeping the Transactions list.
- **Delete old logs** older than N days. The current `activity.log` is always kept; old daily logs are also removed by themselves after 90 days.
- **Every day, automatically delete history and logs older than** N days (default 90; off by default). It runs a minute after the app starts and then every 24 hours, never during a transaction.

Only files this app made are deleted: transaction records (`.json` files with the app's fields), the screenshots that belong to them or match the file name pattern, and left-over temporary files. Other files in the same folder are never touched. Every clean-up is logged with the number of files and the space freed.

### Transaction records

Next to each screenshot a `.json` file with the same name records the transaction:

```json
{
  "id": "screenshot_20261125_130241_274",
  "status": "approved",
  "message": "Transaction successful",
  "source": "shortcut",
  "image": "C:\\...\\screenshot_20261125_130241_274.png",
  "area": "200,200,400,80",
  "started": "2026-11-25T13:02:41.276",
  "finished": "2026-11-25T13:02:43.450",
  "dismissed": "2026-11-25T13:02:45.643",
  "closed_by": "auto",
  "auto_tap": {"point": "860,680", "method": "touch", "error": null},
  "ocr": {"label": "Subtotal", "lines": ["Subtotal", "12.50"], "amount_text": "12.50", "ms": 28},
  "amount": "12.50",
  "currency": "EUR",
  "payment": {"requested": true, "terminal": "Simulated terminal (always approves)", "auth_code": "809778",
              "terminal_reference": "SIM-screenshot_20261125_130241_274", "ms": 2000}
}
```

`status` is one of `approved`, `declined`, `error`, `partial` (only part was paid), `unknown` (no clear answer; can be re-checked), `zero` (nothing to pay), `no_amount` (OCR found no amount) or `read` (payment turned off). With a JCC terminal, `payment` also holds `response_code`, `system_id`, `details` (receipt, batch, RRN, card type, last 4 digits, receipt text, ...) and any `rechecks`.

### Activity log

Everything the app does is written to `logs\activity.log` next to the exe (or `%LOCALAPPDATA%\Swift Screen Reader\logs` if that folder isn't writable), with millisecond timestamps: start-up, shortcut presses, captures with their source and area, the OCR text and amount, payment requests and results with auth codes, when the operator closed the result screen, refused captures, area selections and every setting change. A new file is started each day and 90 days are kept. The **Activity log** page shows it live and opens the file or folder.

```
13:02:41.276 INFO Screenshot saved (source: cli, area: 200,200,400,80): C:\...\screenshot_20261125_130241_274.png
13:02:41.449 INFO TX screenshot_20261125_130241_274: OCR read 'Subtotal | 12.50' in 129 ms
13:02:41.449 INFO TX screenshot_20261125_130241_274: payment request EUR 12.50 sent to Simulated terminal (always approves)
13:02:41.460 WARNING Capture from cli refused: a transaction is in progress
13:02:43.450 INFO TX screenshot_20261125_130241_274: payment APPROVED in 2000 ms (auth code 809778, ...): Transaction successful
13:02:45.643 INFO TX screenshot_20261125_130241_274: result screen closed by the operator after 2.2 s
```

### Taking a screenshot

```powershell
SwiftScreenReaderCli.exe                          # capture with all the app's settings, print the file path
SwiftScreenReaderCli.exe -o C:\out\shot.png       # save to a specific file
SwiftScreenReaderCli.exe --area 0,0,800,600       # capture another area this time
SwiftScreenReaderCli.exe --json                   # {"ok": true, "path": "..."}
SwiftScreenReaderCli.exe --direct                 # screenshot only: no app, no amount reading or payment
SwiftScreenReaderCli.exe select                   # choose the area (starts the app if needed)
SwiftScreenReaderCli.exe show                     # open the window
SwiftScreenReaderCli.exe status                   # is the service running?
SwiftScreenReaderCli.exe quit                     # stop the service
```

With no arguments the command line uses everything set in the app: the capture area, screenshot folder and file name, amount reading and the payment screen. It hands the capture to the running app; if the app isn't running, it starts it hidden in the tray first (a few seconds the first time) and then captures. Only if the app can't start does it fall back to saving the screenshot alone. `--area` and `-o` override the area or the file for that one capture. The command returns as soon as the screenshot is saved; the payment continues on screen.

From source, use `uv run screen-reader` instead of `SwiftScreenReaderCli.exe`.

Exit codes: `0` success, `1` capture failed (for example no area selected yet, or a transaction is still on screen), `2` invalid arguments, `3` the service is not running (`status` and `quit` only).

`SwiftScreenReader.exe --capture [-o FILE] [--area X,Y,W,H]` does the same as `capture` but has no console window, so check its exit code or use a fixed output file.

**Calling it from the POS or another program:** use `SwiftScreenReader.exe --capture`. A console program such as `SwiftScreenReaderCli.exe` gets a console window when a windowed program starts it, and that window can cover the capture area at the moment of the screenshot (the amount is then not read). `SwiftScreenReaderCli.exe` hides such a window itself and waits a quarter of a second before capturing, but `--capture` never opens one.

### HTTP endpoint

Enabled by default on `127.0.0.1:8765` (change the port or turn it off in the window). It only listens on the local machine.

| Request | Response |
| --- | --- |
| `GET /status` | `{"ok": true, "version": ..., "area": "x,y,w,h", "folder": ...}` |
| `GET /capture` | saves a screenshot, returns `{"ok": true, "path": ...}` |
| `GET /capture.png` | returns the PNG directly, without saving a file |

`/capture` and `/capture.png` accept `?area=X,Y,W,H` to override the saved area once.

```powershell
curl http://127.0.0.1:8765/capture
curl -o shot.png http://127.0.0.1:8765/capture.png
```

## Why a tray app and not a Windows service

Real Windows services run in session 0, which has no access to the user's desktop, so they cannot take screenshots. Instead the app runs as a resident per-user background process: the installer starts it with Windows, minimized to the tray, and calls are handed to it over a named pipe (`\\.\pipe\SwiftScreenReader-<user>`) or HTTP. Python and Qt are already loaded, so the capture itself takes only a few milliseconds.

## Building a Windows exe

```powershell
.\build.bat            # build with the current version
.\build.bat patch      # 0.1.0 -> 0.1.1, then build
.\build.bat minor      # 0.1.0 -> 0.2.0, then build
.\build.bat major      # 0.1.0 -> 1.0.0, then build
.\build.bat 2.3.4      # set an exact version, then build
```

`build.bat` installs the build dependencies, closes any running copy of the app, and builds the app folder `dist\SwiftScreenReader\` with:

- `SwiftScreenReader.exe`: the tray app (no console window); accepts `--minimized`, `--select` and `--capture`
- `SwiftScreenReaderCli.exe`: the console command line tool
- an `_internal` folder they share

It also builds a portable zip of that folder, `dist\SwiftScreenReader-X.Y.Z-portable.zip`. Python does not need to be installed on the target machine.

The app is built as a folder rather than a single exe on purpose. A single-file exe unpacks Python into `%TEMP%\_MEI...` every time it starts, which is slow, and antivirus scanners or temp cleaners can break it (*"Failed to load Python DLL"*).

If [Inno Setup 6](https://jrsoftware.org/isinfo.php) is installed (`winget install JRSoftware.InnoSetup`), it also builds an installer, `dist\SwiftScreenReader-Setup-<version>.exe`, from [installer.iss](installer.iss). The installer:

- installs for all users (admin) or only the current user (you choose in the setup dialog)
- adds Start Menu shortcuts (the app, *Select area*, *Capture*), plus an optional desktop shortcut
- starts the service with Windows, minimized to the tray (on by default)
- registers an uninstaller under **Settings → Apps** and in the Start Menu

Uninstalling closes the app and removes its files, shortcuts, startup entry and saved settings. Screenshots, transaction records and logs are kept.

To build only the exes by hand:

```powershell
uv run --group build pyinstaller --noconfirm --clean screen-reader.spec
```

### Versioning

The version is defined in one place: `__version__` in [src/swift_screen_reader/__init__.py](src/swift_screen_reader/__init__.py). The package metadata, the exe file properties, the installer file name, the window title, the **About** screen and `--version` all read it from there. Show or change it without building:

```powershell
uv run python scripts/bump_version.py          # show the current version
uv run python scripts/bump_version.py patch    # bump it
```

Each exe build also records its build date and git commit, shown in **Help → About**.

### Publishing a GitHub release

```powershell
.\release.bat patch    # or minor, major, or an exact X.Y.Z
```

`release.bat` checks that you are on `main` with no uncommitted changes, bumps the version, commits, creates the tag `vX.Y.Z` and pushes both. Pushing the tag starts the [Release workflow](.github/workflows/release.yml), which runs on a Windows runner and:

1. checks that the tag matches `__version__`
2. builds the exes and the installer with `build.bat`
3. publishes a GitHub release with auto-generated release notes, with `SwiftScreenReader-Setup-X.Y.Z.exe` and `SwiftScreenReader-X.Y.Z-portable.zip` attached

To test the pipeline without publishing, run the workflow by hand: `gh workflow run release.yml`.

### Updates

The installed app checks GitHub Releases at startup (can be turned off) and from **Help → Check for updates...**. It downloads the installer, verifies its size and SHA-256, runs it silently and restarts.

## Security

The named pipe is per user; other (non-administrator) users cannot send it commands. The HTTP endpoint listens on `127.0.0.1` only, but any program on the machine (including other users' sessions) can request a screenshot of the area through it; turn it off if that matters. Requests from web browsers (with an `Origin` or `Sec-Fetch-Site` header, or a foreign `Host`) are refused, so web pages cannot trigger captures. Over HTTP, screenshots are always saved to the configured folder; only the pipe accepts a custom output path.

## Project layout

```
src/swift_screen_reader/
  capture.py   Win32 GDI screen capture and PNG encoding (no Qt)
  config.py    settings (JSON in %APPDATA%), capture area, file names
  ipc.py       named pipe client (no Qt)
  cli.py       command line (SwiftScreenReaderCli.exe)
  launcher.py  SwiftScreenReader.exe entry: --capture, or the tray app
  service.py   resident service: named pipe server and HTTP endpoint
  hotkeys.py   system-wide keyboard shortcuts (RegisterHotKey)
  overlay.py   full-screen payment screens (processing, result)
  ocr.py       Windows OCR and finding the amount after the label
  payment.py   card terminal interface, the simulator and the JCC terminal
  jcc.py       JCC Cloud ECR client: HMAC signing, payment, polling, response codes
  secrets_store.py  DPAPI encryption of the JCC App secret
  tap.py       simulated touch / mouse click on the POS button
  elevation.py administrator detection, restart as administrator, start-at-logon task
  admin.py     settings password (PBKDF2 hash, wrong-password lockout)
  history.py   transaction history (the .json records) and clean-up of old files
  transaction.py  capture -> OCR -> payment run, logging and .json records
  selector.py  area selection overlay and area highlight
  gui.py       tray app and window
  updater.py   update check, download and install from GitHub Releases
scripts/
  bump_version.py  show or bump the version
```
