# TripleA

Sample ETL utilities that load flat files into a local **SQL Server** database
named `AAA` using Python + `pyodbc`.

## Contents

| Path | Purpose |
|------|---------|
| [setup_database.sql](setup_database.sql) | Creates the `AAA` database and the `dbo.PaymentData` destination table. |
| [load_ytd.py](load_ytd.py) | Loads the monthly CSVs under `YTD_Files/` into `dbo.PaymentData`. |
| [load_irregular.py](load_irregular.py) | Loads the irregular key/value file under `Irregular_Files/` into one table per block. |
| `YTD_Files/` | Sample monthly folders (`Month01`, `Month02`, …), each with a `MonthXXData.csv` (`Month,Name,Payment`). |
| `Irregular_Files/irregular_data.txt` | Sample irregular file: blank lines announce a new table; first line is the table name; remaining rows are key/value pairs split on the first space. |

## Requirements

- SQL Server (local instance) with Windows authentication
- `ODBC Driver 18 for SQL Server`
- Python 3 with `pyodbc` (`pip install pyodbc`)

## Usage

```sh
# 1. Create the database + table
sqlcmd -S localhost -E -C -i setup_database.sql

# 2. Load the monthly CSVs (truncate -> disable indexes -> load -> rebuild + analyze)
python load_ytd.py

# 3. Load the irregular file (diffs against the archive; only reloads on change)
python load_irregular.py
```

## How the loaders behave

**`load_ytd.py`** — truncates `dbo.PaymentData`, disables its non-clustered
indexes, discovers **every** sub-folder under `YTD_Files/` (new folders are
picked up automatically), imports every `*.csv`, then rebuilds the indexes and
updates statistics.

**`load_irregular.py`** — ensures an `Irregular_Files/archive/` folder exists,
diffs `irregular_data.txt` against the most recent archived copy, and only does
work when the content changed. Each block becomes its own table: created if
missing, otherwise indexes disabled → truncated → reloaded → rebuilt → analyzed.
The processed file is then archived (timestamped) for the next diff.

Both scripts write one timestamped log file per run to `Logs/` (success and
error logging). `Logs/` and `Irregular_Files/archive/` are runtime artifacts and
are git-ignored.
