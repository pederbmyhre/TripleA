"""
Load YTD CSV files into the AAA.dbo.PaymentData table on the local SQL Server.

Run pattern each execution:
  1. Truncate the destination table.
  2. Disable the table's non-clustered indexes (faster bulk load).
  3. Discover every sub-folder under YTD_Files and every *.csv inside it,
     then import each row. New folders dropped in before a run are picked up
     automatically -- nothing here is hard-coded to Month01/02/03.
  4. Rebuild (re-enable) the indexes and update statistics so the optimizer
     has fresh data -- the SQL Server equivalent of ANALYZE.

Requires: pyodbc  (pip install pyodbc) and the "ODBC Driver 18 for SQL Server".
"""

import csv
import logging
import os
import sys
from datetime import datetime

import pyodbc

# Module-level logger. Handlers are attached later in setup_logging(); until
# then any log calls simply go nowhere, which keeps imports side-effect free.
log = logging.getLogger("load_ytd")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SERVER = r"localhost"          # default local instance
DATABASE = "AAA"
DRIVER = "ODBC Driver 18 for SQL Server"
SCHEMA = "dbo"                 # owning schema of the destination table
TABLE = "PaymentData"          # destination table that receives every CSV row

# Resolve paths relative to this script so it runs the same regardless of the
# caller's current working directory. YTD_Files and Logs sit next to the script.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
YTD_ROOT = os.path.join(BASE_DIR, "YTD_Files")
LOG_DIR = os.path.join(BASE_DIR, "Logs")


def setup_logging():
    """Configure logging for this run: one timestamped file plus the console.

    Returns the path of the log file that was created so the caller can echo it.
    Called once from the __main__ guard, not at import time, so that importing
    this module (e.g. for testing) does not create stray log files.
    """
    if not os.path.isdir(LOG_DIR):
        os.makedirs(LOG_DIR)
    # A second-resolution timestamp gives each run its own distinct log file.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(LOG_DIR, f"load_ytd_{stamp}.log")
    # FileHandler persists the run; StreamHandler mirrors the same lines to stdout.
    handlers = [logging.FileHandler(log_path, encoding="utf-8"),
                logging.StreamHandler(sys.stdout)]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=handlers,
    )
    return log_path

# Columns we expect in each CSV (case-insensitive match on the header).
CSV_COLUMNS = ["Month", "Name", "Payment"]

# ODBC connection string. Trusted_Connection uses the caller's Windows login, so
# no password is stored here. Encrypt + TrustServerCertificate satisfy Driver 18's
# encrypt-by-default behaviour against a local instance with a self-signed cert.
CONN_STR = (
    f"DRIVER={{{DRIVER}}};"
    f"SERVER={SERVER};"
    f"DATABASE={DATABASE};"
    "Trusted_Connection=yes;"   # Windows authentication
    "Encrypt=yes;"
    "TrustServerCertificate=yes;"
)


def get_connection():
    """Open a pyodbc connection with autocommit off.

    autocommit=False means nothing is persisted until we explicitly commit(),
    so a failure mid-load can be rolled back as one unit.
    """
    conn = pyodbc.connect(CONN_STR, autocommit=False)
    return conn


def list_nonclustered_indexes(cur):
    """Return the names of currently-enabled non-clustered indexes on the table.

    We query sys.indexes rather than hard-coding index names so the script keeps
    working if indexes are added or renamed later. We skip the clustered primary
    key (type_desc <> 'NONCLUSTERED') because disabling it would make the table
    unusable, and skip already-disabled ones (is_disabled = 0).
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
        f"{SCHEMA}.{TABLE}",
    )
    return [row[0] for row in cur.fetchall()]


def disable_indexes(cur, indexes):
    """Disable each given non-clustered index so the bulk insert runs faster.

    Disabled indexes are not maintained during the load; they are rebuilt
    afterwards in rebuild_and_analyze().
    """
    for name in indexes:
        log.info(f"  - disabling index {name}")
        cur.execute(f"ALTER INDEX [{name}] ON [{SCHEMA}].[{TABLE}] DISABLE;")


def truncate_table(cur):
    """Empty the destination table. This is a full reload, not an append."""
    log.info(f"Truncating [{SCHEMA}].[{TABLE}] ...")
    cur.execute(f"TRUNCATE TABLE [{SCHEMA}].[{TABLE}];")


def discover_folders(root):
    """Return every immediate sub-folder of YTD_Files, sorted by name.

    Folders are discovered at run time rather than listed in config, so dropping
    a new month folder in before a run is picked up automatically. Sorting keeps
    the load order deterministic (Month01, Month02, ...).
    """
    if not os.path.isdir(root):
        raise FileNotFoundError(f"YTD_Files folder not found: {root}")
    return sorted(
        entry.path
        for entry in os.scandir(root)
        if entry.is_dir()
    )


def read_csv_rows(csv_path, folder_name):
    """Yield one (Month, Name, Payment, SourceFolder, SourceFile) tuple per row.

    The tuple order matches the INSERT parameter order in load_data(). The folder
    and file names are carried along as lineage columns so each loaded row can be
    traced back to where it came from.
    """
    file_name = os.path.basename(csv_path)
    # utf-8-sig transparently strips a UTF-8 BOM if Excel added one to the file.
    with open(csv_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        # Build a lookup from lower-cased header -> the header as it actually
        # appears, so the expected columns match regardless of header casing.
        header_map = {h.lower().strip(): h for h in (reader.fieldnames or [])}
        missing = [c for c in CSV_COLUMNS if c.lower() not in header_map]
        if missing:
            # A malformed file is skipped (and logged) rather than aborting the
            # whole run, so one bad file does not block the other months.
            log.info(f"    ! skipping {file_name}: missing columns {missing}")
            return
        for row in reader:
            month = row[header_map["month"]].strip()
            name = row[header_map["name"]].strip()
            payment_raw = row[header_map["payment"]].strip()
            if not month and not name and not payment_raw:
                continue  # skip fully blank lines
            # Payment is cast to float here so a non-numeric value fails fast
            # (raising) instead of being silently inserted as text.
            yield (month, name, float(payment_raw), folder_name, file_name)


def load_data(cur):
    """Loop over every folder and CSV, inserting all rows. Returns the row count.

    Uses a parameterised INSERT with fast_executemany so pyodbc batches the rows
    into few round-trips instead of one network call per row.
    """
    insert_sql = (
        f"INSERT INTO [{SCHEMA}].[{TABLE}] "
        f"([Month], [Name], [Payment], SourceFolder, SourceFile) "
        f"VALUES (?, ?, ?, ?, ?)"
    )
    # fast_executemany turns the executemany() below into a bulk parameter array.
    cur.fast_executemany = True

    total = 0
    folders = discover_folders(YTD_ROOT)
    log.info(f"Discovered {len(folders)} folder(s) under {YTD_ROOT}")
    for folder in folders:
        folder_name = os.path.basename(folder)
        # Only *.csv files are loaded; any other file in the folder is ignored.
        csv_files = sorted(
            os.path.join(folder, f)
            for f in os.listdir(folder)
            if f.lower().endswith(".csv")
        )
        log.info(f"Folder {folder_name}: {len(csv_files)} csv file(s)")
        for csv_path in csv_files:
            # Materialise the generator to a list so we know whether it is empty
            # (executemany on an empty list is a no-op we'd rather skip and log).
            rows = list(read_csv_rows(csv_path, folder_name))
            if rows:
                cur.executemany(insert_sql, rows)
                total += len(rows)
                log.info(f"    + {os.path.basename(csv_path)}: {len(rows)} row(s)")
    return total


def rebuild_and_analyze(cur, indexes):
    """Re-enable/rebuild indexes and refresh statistics (ANALYZE equivalent)."""
    if indexes:
        log.info("Rebuilding indexes ...")
        # REBUILD re-enables previously disabled indexes.
        cur.execute(f"ALTER INDEX ALL ON [{SCHEMA}].[{TABLE}] REBUILD;")
    log.info("Updating statistics (FULLSCAN) ...")
    cur.execute(f"UPDATE STATISTICS [{SCHEMA}].[{TABLE}] WITH FULLSCAN;")


def main():
    """Run the full load: prepare -> import -> rebuild. Returns 0 on success.

    The work is split into three committed stages so the table is never left
    half-indexed: (1) truncate + disable indexes, (2) load the data, (3) rebuild
    indexes + refresh stats. Any exception rolls back the uncommitted stage.
    """
    conn = get_connection()
    try:
        cur = conn.cursor()

        # Stage 1: find the indexes we'll disable, empty the table, disable them.
        indexes = list_nonclustered_indexes(cur)
        log.info(f"Non-clustered indexes found: {indexes or 'none'}")

        truncate_table(cur)
        if indexes:
            disable_indexes(cur, indexes)
        conn.commit()

        # Stage 2: bulk-load every CSV row.
        total = load_data(cur)
        conn.commit()

        # Stage 3: rebuild the indexes we disabled and update statistics.
        rebuild_and_analyze(cur, indexes)
        conn.commit()

        # Sanity check: report the post-load row count straight from the table.
        cur.execute(f"SELECT COUNT(*) FROM [{SCHEMA}].[{TABLE}];")
        count = cur.fetchone()[0]
        log.info(f"Done. Inserted {total} row(s); table now holds {count} row(s).")
        return 0
    except Exception:
        # Undo whatever the current (uncommitted) stage did, then re-raise so the
        # __main__ guard can log it as an error and exit non-zero.
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    # Entry point: set up logging first so even early failures are captured,
    # then run main() and translate its outcome into a process exit code.
    log_path = setup_logging()
    log.info(f"=== load_ytd run started; logging to {log_path} ===")
    try:
        rc = main()
    except Exception:
        # log.exception records the full traceback to both the file and console.
        log.exception("RUN FAILED with an unhandled error")
        log.info("=== load_ytd run finished: ERROR ===")
        sys.exit(1)
    else:
        status = "SUCCESS" if rc == 0 else f"NON-ZERO EXIT ({rc})"
        log.info(f"=== load_ytd run finished: {status} ===")
        sys.exit(rc)
