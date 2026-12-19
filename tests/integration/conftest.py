import os
from collections.abc import Iterator
from importlib.resources import files
from uuid import uuid4

import psycopg
import pytest


@pytest.fixture
def connection() -> Iterator[psycopg.Connection]:
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL tests")
    with psycopg.connect(url) as connection:
        schema = "test_" + uuid4().hex
        with connection.transaction(force_rollback=True):
            connection.execute(
                psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(schema))
            )
            connection.execute(
                psycopg.sql.SQL("SET LOCAL search_path TO {}").format(
                    psycopg.sql.Identifier(schema)
                )
            )
            connection.execute(files("hl_trader.storage").joinpath("schema.sql").read_text())
            yield connection
