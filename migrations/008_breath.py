"""008 — channel_settings.breath: the per-room dial for the breath after speech.

Adds one nullable BOOLEAN column. NULL means "not set here" and resolves to
off; nothing is turned on by this migration. The body reads a database
without the column as every room off, so this may run before or after the
code that knows the dial is deployed.

Idempotent — safe to re-run. Requires an explicit --env and reads
DEV_DATABASE_URL / PROD_DATABASE_URL, never ambient DATABASE_URL.
"""

import argparse
import asyncio
import logging
import os
import sys

import asyncpg

logging.basicConfig(level=logging.INFO)


def resolve() -> tuple[str, str]:
    """Return (requested_env, database_url); require an explicit --env."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--env",
        required=True,
        choices=["dev", "prod"],
        help="which database this migration targets",
    )
    arguments = parser.parse_args()
    variable = "PROD_DATABASE_URL" if arguments.env == "prod" else "DEV_DATABASE_URL"
    database_url = os.getenv(variable, "")
    if not database_url:
        sys.exit(f"{variable} is not set — source the {arguments.env} secrets first")
    if "localhost:5432" in database_url:
        database_url += (
            "?sslmode=disable" if "?" not in database_url else "&sslmode=disable"
        )
    return arguments.env, database_url


async def migrate() -> None:
    requested_env, database_url = resolve()
    logging.info(f"Requested environment: {requested_env}")
    conn = await asyncpg.connect(database_url)
    try:
        who = await conn.fetchval("SELECT current_user")
        where = await conn.fetchval("SELECT current_database()")
        logging.info(f"Target: {who} @ {where}")
        stamped = await conn.fetchval("SELECT environment FROM meta WHERE id = 1")
        if stamped != requested_env:
            sys.exit(
                f"this database is stamped {stamped!r}, not {requested_env!r} — "
                "refusing: wrong database for this --env"
            )
        had = await conn.fetchval(
            """
            SELECT COUNT(*) FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'channel_settings' AND column_name = 'breath'
            """
        )
        if had:
            logging.info("channel_settings.breath already exists — nothing to migrate")
        else:
            await conn.execute(
                "ALTER TABLE channel_settings ADD COLUMN IF NOT EXISTS breath BOOLEAN"
            )
            logging.info("✅ added channel_settings.breath (BOOLEAN, NULL = off)")
        rooms = await conn.fetchval("SELECT COUNT(*) FROM channel_settings")
        on = await conn.fetchval(
            "SELECT COUNT(*) FROM channel_settings WHERE breath IS TRUE"
        )
        logging.info(f"{rooms} rows in channel_settings; the breath is on in {on}")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(migrate())
