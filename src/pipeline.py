"""
FieldOps Intelligence pipeline: raw CSVs -> cleaning -> SQLite database.

Run from the project root, after generating the raw data::

    python -m src.data_generation.generate_data   # 1. synthetic raw CSVs (data/raw)
    python -m src.pipeline                        # 2. clean them and rebuild the database

Step 2:

1. cleans the raw CSVs (``src/processing/clean_data.py``) and writes the
   cleaned CSVs plus the change and exclusion logs to ``data/processed``;
2. deletes and recreates the database;
3. imports the cleaned CSVs in **strict** mode: a single row the database
   refuses stops the import and nothing is committed. Cleaning is meant to
   leave nothing for the database to refuse, so a rejection is a bug; the
   command then writes the refused rows, with reasons, to import_rejects.csv.

The raw files are never modified, so the pipeline can be rerun at any time.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

from src.database import db
from src.processing import clean_data as cd
from src.validation import quality_checks as qc


def run_pipeline(
    raw_dir: str | Path = cd.DEFAULT_RAW_DIR,
    processed_dir: str | Path = cd.DEFAULT_OUTPUT_DIR,
    db_path: str | Path = db.DEFAULT_DB_PATH,
    as_of: pd.Timestamp | None = None,
) -> tuple[cd.CleaningResult, db.ImportResult]:
    """Clean the raw CSVs, save the cleaned files, and rebuild the database from them.

    Returns the cleaning result and the import result. Raises
    ``db.ImportValidationError`` if the database refuses any cleaned row
    (the database is then left empty, with nothing committed).
    """
    result = cd.clean_datasets(qc.load_raw_data(raw_dir), as_of=as_of)
    cd.save_cleaned(result, Path(processed_dir))

    db_path = Path(db_path)
    db.initialise_database(db_path, overwrite=True)
    # A rejects file from an older raw import would now be misleading.
    stale_rejects = db_path.parent / db.DEFAULT_REJECTS_PATH.name
    stale_rejects.unlink(missing_ok=True)

    imported = db.import_csv_files(db_path, processed_dir)  # strict by default
    return result, imported


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point. Returns the process exit code."""
    parser = argparse.ArgumentParser(description="Clean the raw CSVs and rebuild the FieldOps database.")
    parser.add_argument("--raw-dir", type=Path, default=cd.DEFAULT_RAW_DIR, help="raw CSV folder (default data/raw)")
    parser.add_argument("--processed-dir", type=Path, default=cd.DEFAULT_OUTPUT_DIR,
                        help="where cleaned files go (default data/processed)")
    parser.add_argument("--db", type=Path, default=db.DEFAULT_DB_PATH,
                        help="database file (default data/database/fieldops.db)")
    args = parser.parse_args(argv)

    try:
        result, imported = run_pipeline(args.raw_dir, args.processed_dir, args.db)
    except FileNotFoundError as exc:
        print(f"Error: {exc}\nGenerate the raw data first: python -m src.data_generation.generate_data",
              file=sys.stderr)
        return 1
    except db.ImportValidationError as exc:
        # Should never happen: cleaning is meant to leave nothing for the database to refuse.
        rejects = args.db.parent / db.DEFAULT_REJECTS_PATH.name
        exc.result.rejected_frame().to_csv(rejects, index=False)
        print(f"Error: {exc}\nThe refused rows and their reasons are in {rejects}. "
              "This means cleaning missed a rule; please report it.", file=sys.stderr)
        return 1
    except db.DatabaseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print("Cleaning")
    print(f"  {'dataset':<12} {'raw rows':>9} {'kept':>7} {'fixed':>6} {'excluded':>9}")
    for name, s in result.summary()["datasets"].items():
        print(f"  {name:<12} {s['rows_in']:>9,} {s['rows_out']:>7,} {s['rows_changed']:>6,} {s['rows_excluded']:>9,}")
    print(f"  Logs written to {args.processed_dir}\n")
    print("Database")
    print("  " + imported.summary().replace("\n", "\n  "))
    print(f"  Database ready at {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
