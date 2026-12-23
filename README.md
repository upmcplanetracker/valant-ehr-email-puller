Valant Facesheet Email Extractor
================================

A small tool that reads email addresses from Valant EHR Facesheet CSV exports, deduplicates them, and splits them into text files of **80 addresses each**, ready to copy/paste into Gmail's **BCC** field.

* * *

Prerequisites
-------------

*   **Ubuntu** (or any Linux/macOS system with Bash – small adjustments may be needed on macOS)
*   **Python 3** (≥3.10), nothing else to install

* * *

Setup
-----

Clone straight into `~/emailpuller` (the scripts expect that path):

```bash
sudo apt update && sudo apt install -y git python3
git clone https://github.com/upmcplanetracker/valant-ehr-email-puller.git ~/emailpuller
cd ~/emailpuller
git config core.fileMode false   # so chmod doesn't block later updates
chmod +x pull_emails.sh
./pull_emails.sh --help          # should print the usage line
```

**Update later:**

```bash
cd ~/emailpuller && git pull --ff-only && chmod +x pull_emails.sh
```

**Already have a `~/emailpuller` folder without git?** This replaces the scripts with the current ones and leaves your CSVs and `processed/` alone:

```bash
cd ~/emailpuller
git init -b main
git config core.fileMode false
git remote add origin https://github.com/upmcplanetracker/valant-ehr-email-puller.git
git fetch origin
git checkout -f -B main --track origin/main
chmod +x pull_emails.sh
```

Upgrading from a version that used pandas? `~/emailpuller/venv` is no longer used and can be deleted.

* * *

Usage
-----

### 1\. Export the Facesheet CSV from Valant

*   In Valant EHR, go to:  
    **Tools → System Reports → Clinical → Facesheets → Patient → All Patients → Preview**
*   Wait for the report to finish rendering.
*   Click the **Download** arrow in the toolbar and choose **CSV format**.
*   Save the file directly into the folder:  
    `~/emailpuller/`  
    (The file is usually called `Facesheets.csv`, but any `.csv` or `.CSV` filename works.)

### 2\. Run the extractor

Open a terminal and run the shell script:

    cd ~/emailpuller && ./pull_emails.sh

This will:

*   Find all `.csv` / `.CSV` files in `~/emailpuller/`
*   Wait ~2 seconds and skip any CSV that is still changing (a download that hasn't finished)
*   Print which column(s) it used from each file (any header containing `Email`, `E-mail` or `E mail`)
*   Extract and deduplicate all valid-looking email addresses (a cell holding several addresses separated by `;` or `,` is split; malformed entries such as `name@gmail` are listed on screen so you can fix them in Valant)
*   Warn if valid addresses also appear in *other* columns or in misaligned rows (those are not used, but you'll see it)
*   Create numbered BCC files (`bcc_emails1.txt`, `bcc_emails2.txt`, …) in `~/Desktop/emailpuller/`, flushed to disk before any source CSV is touched
*   **Move** the CSV(s) it actually used into `~/emailpuller/processed/` for your records

Any CSV that couldn't be read (including a file with NUL characters, cut off mid-field or mid-row, or ending in an address with no newline after it), was empty, was still being written or was replaced during the run, is a symlink, has no email column, or yielded no valid addresses is **left in place** and flagged with a warning, so nothing disappears without you noticing.

Only one run can happen at a time; a second one exits immediately without touching anything.

You can change the chunk size with `--chunk-size N` (default 80).

#### Optional: delete the original CSV(s)

If you prefer to delete the source files after extraction instead of moving them, use the `--delete-original` flag:

    ./pull_emails.sh --delete-original

⚠️ **Warning:** This permanently removes the CSV files that were used from `~/emailpuller/`. Files that were skipped, or that changed after they were read, are never deleted.

### Archive of previous output

The script **never deletes old BCC files**.  
Before writing new ones, it moves any existing `bcc_emails*.txt` files into a timestamped archive folder inside `~/Desktop/emailpuller/`, like this:

    ~/Desktop/emailpuller/
    ├── bcc_emails1.txt          ← newest run
    ├── archive_2026-06-18_143012_UTC/
    │   ├── bcc_emails1.txt      ← previous run
    │   └── bcc_emails2.txt
    └── archive_2026-06-19_090045_UTC/
        ├── bcc_emails1.txt
        └── ...

This way you always have a history of every extraction you've made, and you can safely run the script as often as you like without losing anything.

*   If a run produces exactly the same files as the ones already there (for example, a re-run after an interruption), nothing is archived or rewritten.
*   If a run was killed while swapping in new files, `DO_NOT_SEND_incomplete.txt` stays next to them. The next run archives the partial set into a folder ending in `_INCOMPLETE`. **Don't mail from either.**
*   If a run was killed after its BCC files were complete but before every CSV was moved/deleted, the next run finishes that first. Those CSVs are not treated as new input.
*   Each run reports how many addresses were added and dropped since the previous set, and warns if more than 10% of the previous addresses are gone.
*   Leftover temporary files from a killed run (`.tmp_*`, `.partial_*`) are cleaned up automatically on the next run.

🧹 **Tip:** Over time the archive folders will pile up. Delete old ones manually when you no longer need them.

### 3\. Use the email files

*   Open the files in `~/Desktop/emailpuller/`
*   Each file contains up to 80 email addresses separated by semicolons (`;`), ready to be pasted into Gmail's BCC field.

* * *

Output Example
--------------

    ~/Desktop/emailpuller/
    ├── bcc_emails1.txt     ← 80 addresses
    ├── bcc_emails2.txt     ← 80 addresses
    └── ...

* * *

Troubleshooting
---------------

| Problem | Solution |
|---|---|
| "python3 (3.10 or newer) not found" | Install it: `sudo apt install python3`. |
| "Python virtual environment not found" | You have an old `pull_emails.sh`. Replace it with the current one. |
| "No CSV files found" | Confirm you saved the Facesheet CSV directly into `~/emailpuller/`, and that the filename ends with `.csv` or `.CSV`. |
| The script runs but no email files appear | The CSV may not contain an email column, or the column name may not contain "email" and the first few rows lack a "@" – check your Valant export. |
| "No valid email addresses found in any CSV" | Check the terminal output for specific file errors. One bad CSV won't stop others from processing, but if *all* files fail, nothing gets extracted. |
| "still downloading? — left in place" | The file changed while the script was looking at it. Wait for the download to finish and run again. |
| "could not read … unexpected end of data" | The CSV is cut off mid-field (incomplete download or copy). Re-download it from Valant. |
| "column 'X' holds N address(es) not in the email column(s)" / "fields beyond the header" | Some addresses are in an unexpected column or a misaligned row; they were **not** included. Check that row in the CSV/Valant. |
| An `archive_…_INCOMPLETE` folder appears | A previous run was interrupted while writing its files. The current files in `~/Desktop/emailpuller/` are complete; ignore or delete the `_INCOMPLETE` folder. |
| Files are not split exactly to 80 addresses | This is normal if the total number of unique emails is not a multiple of 80 – the last file will have fewer than 80. |
| "another pull_emails run is already in progress" | Only one run at a time is allowed. Wait for the other one to finish; if none is running, the lock is released automatically. |
| A CSV stays in `~/emailpuller/` after a run | It was skipped on purpose. The warnings printed during the run say why (unreadable, no email column, or no valid addresses). |
| Encoding errors | The script tries UTF-8 (with BOM), then Windows-1252, then Latin-1, and tolerates rows with missing or extra fields. If you still see issues, try re-exporting the Facesheet from Valant. |
| Python script failed partway (Ctrl-C, killed) | Source CSVs are only moved/deleted after the BCC files are fully written. Just run again: it picks up where the last run stopped. |
| "contains NUL characters" | The file is damaged or incomplete, so rows are missing from it. Download it again from Valant. |
| "N of the M addresses in the previous set are not in the new one" | Expected if the previous run used a different CSV (for example, one was skipped as still downloading and this run used only that one). The previous set is in the newest `archive_…` folder. Otherwise the export may be incomplete. |
| "ends in an address with no newline after it" | The last address may be cut short. Re-download the CSV, or add a final newline if it is complete. |
| "CSV(s) already in that set still can't be moved or deleted" | The BCC files are fine, but the CSVs can't be moved. Fix the cause shown above the message, or move them out of `~/emailpuller/` yourself. |
| "cannot import pandas" | You have an old `processor.py`. Replace it with the current one, which doesn't need pandas. |

* * *

Running `processor.py` directly
-------------------------------

`pull_emails.sh` is a thin wrapper. `processor.py --help` lists the options (`--input`, `--output`, `--processed-dir`, `--delete-original`, `--chunk-size`, `--settle-seconds`). It takes the same single-run lock as the wrapper, on the input, output and processed folders. `--processed-dir` can't be the input folder. Exit codes: `0` success, `1` failure or nothing to do, `75` another run is in progress.

Tests (need `pytest`, e.g. `sudo apt install python3-pytest`): `python3 -m pytest -q tests/`

* * *

License
-------

MIT license. Feel free to use and modify for your own practice. No warranty – use at your own risk.

* * *

Privacy
-------

Remember to follow all applicable rules regarding HIPAA/PHI.

*   The scripts set a `077` umask and keep `~/emailpuller/`, `~/emailpuller/processed/` and `~/Desktop/emailpuller/` (including old archives) readable by your user only. Files the tool didn't create are left alone.
*   `~/emailpuller/processed/` keeps full facesheet exports indefinitely. Use `--delete-original` or prune it regularly if you don't need them.
*   Always paste addresses into **BCC**, never To/CC.

## Hobby project

I'm a hobbyist. This isn't meant for sale, and I never intend to make money from this repository. No thanks needed: I'm not doing this for attention.
