"""
Load Irregular_Files/irregular_data.txt into per-table key/value tables in the
AAA database on the local SQL Server.

Run flow each execution:
  1. Ensure an 'archive' folder exists inside Irregular_Files (create if missing).
  2. Find the most recent file already in the archive.
  3. Diff irregular_data.txt against that most-recent archive file.
       - No archive yet, or content differs  -> there is work to do.
       - Identical                            -> nothing changed, exit early.
  4. Parse irregular_data.txt:
       - The start of the file, or any blank line, announces a new table.
       - The first non-blank line of a table block is the TABLE NAME.
       - Following rows are key/value pairs; the FIRST space splits key | value.
  5. Import each block into its own table:
       - Table missing  -> create it (+ index on the key).
       - Table exists   -> disable indexes, truncate, import, rebuild, analyze.
  6. On success, copy irregular_data.txt into the archive (timestamped) so the
     next run has something to diff against.

Requires: pyodbc and "ODBC Driver 18 for SQL Server".
"""

import filecmp
import logging
import os
import re
import shutil
import sys
from datetime import datetime

import pyodbc

# Module-level logger; handlers are attached later by setup_logging().
log = logging.getLogger("load_irregular")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SERVER = r"localhost"          # default local SQL Server instance
DATABASE = "AAA"
DRIVER = "ODBC Driver 18 for SQL Server"
SCHEMA = "dbo"                 # schema that owns the per-block tables

# All paths are resolved relative to this script so the working directory of the
# caller does not matter.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IRREGULAR_DIR = os.path.join(BASE_DIR, "Irregular_Files")
DATA_FILE = os.path.join(IRREGULAR_DIR, "irregular_data.txt")  # the input file
ARCHIVE_DIR = os.path.join(IRREGULAR_DIR, "archive")           # past copies, for diffing
LOG_DIR = os.path.join(BASE_DIR, "Logs")


def setup_logging():
    """Configure logging for this run: one timestamped file plus the console.

    Returns the created log file's path. Called from the __main__ guard rather
    than at import time so importing the module creates no stray log files.
    """
    if not os.path.isdir(LOG_DIR):
        os.makedirs(LOG_DIR)
    # Second-resolution timestamp -> a unique log file name per run.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(LOG_DIR, f"load_irregular_{stamp}.log")
    # File handler persists the run; stream handler mirrors it to stdout.
    handlers = [logging.FileHandler(log_path, encoding="utf-8"),
                logging.StreamHandler(sys.stdout)]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=handlers,
    )
    return log_path

# ODBC connection string. Trusted_Connection uses the caller's Windows login (no
# stored password); Encrypt + TrustServerCertificate satisfy Driver 18's
# encrypt-by-default against a local instance with a self-signed certificate.
CONN_STR = (
    f"DRIVER={{{DRIVER}}};"
    f"SERVER={SERVER};"
    f"DATABASE={DATABASE};"
    "Trusted_Connection=yes;"
    "Encrypt=yes;"
    "TrustServerCertificate=yes;"
)


# ---------------------------------------------------------------------------
# Archive / diff helpers
# ---------------------------------------------------------------------------
def ensure_archive_dir():
    """Create the archive sub-folder on first run; otherwise just note it exists."""
    if not os.path.isdir(ARCHIVE_DIR):
        os.makedirs(ARCHIVE_DIR)
        log.info(f"Created archive folder: {ARCHIVE_DIR}")
    else:
        log.info(f"Archive folder present: {ARCHIVE_DIR}")


def most_recent_archive_file():
    """Return the path of the newest file in the archive, or None if empty.

    "Newest" is by file modification time, which matches the order in which runs
    archive their copies. None means nothing has been archived yet (first run).
    """
    files = [
        entry.path
        for entry in os.scandir(ARCHIVE_DIR)
        if entry.is_file()
    ]
    if not files:
        return None
    return max(files, key=os.path.getmtime)


def has_differences(latest_archive):
    """Return True if the input file differs from the most recent archived copy.

    With no prior archive we return True so the very first run always loads.
    """
    if latest_archive is None:
        log.info("No previous archive file -> treating as changed (first load).")
        return True
    # shallow=False forces a byte-for-byte content comparison; the default
    # (shallow=True) would only compare os.stat signatures and could miss edits.
    identical = filecmp.cmp(DATA_FILE, latest_archive, shallow=False)
    if identical:
        log.info(f"No differences vs {os.path.basename(latest_archive)}.")
    else:
        log.info(f"Differences found vs {os.path.basename(latest_archive)}.")
    return not identical


def archive_current_file():
    """Copy the input file into the archive under a timestamped name.

    Done only after a successful load so the archive always reflects what was
    actually imported; the copy becomes the baseline the next run diffs against.
    copy2 preserves the modification time, which most_recent_archive_file() uses.
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = os.path.join(ARCHIVE_DIR, f"irregular_data_{stamp}.txt")
    shutil.copy2(DATA_FILE, dest)
    log.info(f"Archived current file -> {os.path.basename(dest)}")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def parse_file():
    """Parse the irregular file into an ordered list of (table_name, rows).

    Each rows element is a list of (key, value) tuples. The grammar is:
      * the start of the file, or any blank line, announces the next table;
      * the first non-blank line after that is the table name;
      * every following non-blank line is a key/value pair split on its FIRST
        space (so a value may itself contain spaces, e.g. "L LAND ROVER").
    Order is preserved so tables and rows load in the order they appear.
    """
    tables = []
    current = None      # the (name, rows) tuple we are currently filling
    expect_name = True  # at the start of the file the next line names a table

    with open(DATA_FILE, encoding="utf-8-sig") as fh:
        for raw in fh:
            # Strip the trailing newline (and a CR on Windows line endings).
            line = raw.rstrip("\n").rstrip("\r")
            if line.strip() == "":
                expect_name = True  # a blank line announces the next table
                continue
            if expect_name:
                # First line of a new block: it is the table name. Start a fresh
                # (name, rows) pair and stop expecting a name until the next blank.
                current = (line.strip(), [])
                tables.append(current)
                expect_name = False
            else:
                stripped = line.strip()
                # Split on the first space only: left = key, right = value.
                if " " in stripped:
                    key, value = stripped.split(" ", 1)
                else:
                    # A lone token is treated as a key with an empty value.
                    key, value = stripped, ""
                current[1].append((key.strip(), value.strip()))
    return tables


def safe_table_name(name):
    """Sanitise a raw table label from the file into a safe SQL identifier.

    Table names come from an untrusted text file, so non-alphanumeric characters
    are replaced with underscores, an empty result falls back to "TABLE", and a
    leading digit is prefixed (identifiers may not start with a number).
    """
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name.strip())
    if not cleaned:
        cleaned = "TABLE"
    if cleaned[0].isdigit():
        cleaned = "T_" + cleaned
    return cleaned


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def table_exists(cur, table):
    """Return True if dbo.<table> already exists as a user table.

    OBJECT_ID(..., 'U') returns the object id for a user table or NULL if there
    is no such table, which lets us branch between create and refresh.
    """
    cur.execute(
        "SELECT OBJECT_ID(?, 'U')", f"{SCHEMA}.{table}"
    )
    return cur.fetchone()[0] is not None


def create_table(cur, table):
    """Create a fresh key/value table plus a non-clustered index on the key."""
    log.info(f"  creating table [{SCHEMA}].[{table}]")
    cur.execute(
        f"""
        CREATE TABLE [{SCHEMA}].[{table}] (
            [RowId]      INT IDENTITY(1,1) NOT NULL,
            [Key]        NVARCHAR(200) NOT NULL,
            [Value]      NVARCHAR(400) NULL,
            [LoadedAtUtc] DATETIME2(3) NOT NULL
                CONSTRAINT [DF_{table}_LoadedAtUtc] DEFAULT (SYSUTCDATETIME()),
            CONSTRAINT [PK_{table}] PRIMARY KEY CLUSTERED ([RowId])
        );
        """
    )
    cur.execute(
        f"CREATE NONCLUSTERED INDEX [IX_{table}_Key] "
        f"ON [{SCHEMA}].[{table}]([Key]);"
    )


def nonclustered_indexes(cur, table):
    """Return the names of enabled non-clustered indexes on the given table.

    Same approach as the YTD loader: read sys.indexes rather than hard-coding
    names, and exclude the clustered primary key and already-disabled indexes.
    """
    cur.execute(
        """
        SELECT i.name
        FROM sys.indexes i
        WHERE i.object_id = OBJECT_ID(?)
          AND i.type_desc = 'NONCLUSTERED'
          AND i.is_disabled = 0
          AND i.name IS NOT NULL
        """,
        f"{SCHEMA}.{table}",
    )
    return [r[0] for r in cur.fetchall()]


def load_table(cur, table, rows):
    """Create or fully refresh one table with its key/value rows.

    New table  -> create it (create_table also adds the key index).
    Existing   -> disable its indexes, truncate, then reload (a full replace,
                  not an append). Afterwards the indexes are rebuilt (which also
                  re-enables them) and statistics refreshed for the optimizer.
    """
    if not table_exists(cur, table):
        create_table(cur, table)
    else:
        # Disable indexes before the bulk insert so they aren't maintained
        # row-by-row, then truncate the existing contents for a clean reload.
        idx = nonclustered_indexes(cur, table)
        log.info(f"  table [{table}] exists -> disabling {len(idx)} index(es), truncating")
        for name in idx:
            cur.execute(f"ALTER INDEX [{name}] ON [{SCHEMA}].[{table}] DISABLE;")
        cur.execute(f"TRUNCATE TABLE [{SCHEMA}].[{table}];")

    if rows:
        # fast_executemany batches the parameter rows into few round-trips.
        cur.fast_executemany = True
        cur.executemany(
            f"INSERT INTO [{SCHEMA}].[{table}] ([Key], [Value]) VALUES (?, ?)",
            rows,
        )
    log.info(f"  imported {len(rows)} row(s) into [{table}]")

    # REBUILD re-enables any indexes disabled above (a freshly created table has
    # none disabled, so this is a harmless no-op there). UPDATE STATISTICS with
    # FULLSCAN gives the optimizer accurate stats over the new data (ANALYZE).
    cur.execute(f"ALTER INDEX ALL ON [{SCHEMA}].[{table}] REBUILD;")
    cur.execute(f"UPDATE STATISTICS [{SCHEMA}].[{table}] WITH FULLSCAN;")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    """Run the change-driven load. Returns 0 on success (or no-op), 1 if no file.

    Flow: guard the input exists -> ensure archive -> diff vs latest archive ->
    if changed, parse and load every block in one transaction -> archive the file.
    """
    if not os.path.isfile(DATA_FILE):
        log.info(f"Data file not found: {DATA_FILE}")
        return 1

    ensure_archive_dir()
    latest = most_recent_archive_file()

    # Skip all work when the file is byte-identical to the last archived copy.
    if not has_differences(latest):
        log.info("Nothing to do.")
        return 0

    tables = parse_file()
    log.info(f"Parsed {len(tables)} table block(s): "
          f"{', '.join(t[0] for t in tables)}")

    # autocommit=False: every block is loaded inside one transaction so a failure
    # part-way through rolls back all of them rather than leaving a partial load.
    conn = pyodbc.connect(CONN_STR, autocommit=False)
    try:
        cur = conn.cursor()
        for raw_name, rows in tables:
            table = safe_table_name(raw_name)
            log.info(f"Table block '{raw_name}' -> [{SCHEMA}].[{table}]")
            load_table(cur, table, rows)
        conn.commit()
    except Exception:
        conn.rollback()  # undo every block, then let __main__ log + exit non-zero
        raise
    finally:
        conn.close()

    # Archive only reached on success, so the baseline always matches the DB.
    archive_current_file()
    log.info("Done.")
    return 0


if __name__ == "__main__":
    # Entry point: configure logging first so even early failures are recorded,
    # then run main() and turn its result (or any exception) into an exit code.
    log_path = setup_logging()
    log.info(f"=== load_irregular run started; logging to {log_path} ===")
    try:
        rc = main()
    except Exception:
        # log.exception writes the full traceback to both the file and console.
        log.exception("RUN FAILED with an unhandled error")
        log.info("=== load_irregular run finished: ERROR ===")
        sys.exit(1)
    else:
        status = "SUCCESS" if rc == 0 else f"NON-ZERO EXIT ({rc})"
        log.info(f"=== load_irregular run finished: {status} ===")
        sys.exit(rc)
