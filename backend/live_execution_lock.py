
import hashlib
import os
from contextlib import contextmanager

import psycopg
from fastapi import HTTPException


@contextmanager
def live_execution_lock(user_id):
    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        raise HTTPException(
            status_code=503,
            detail="Live execution lock is not configured"
        )

    key = int.from_bytes(
        hashlib.sha256(
            f"aigentflow:live:{user_id}".encode()
        ).digest()[:8],
        byteorder="big",
        signed=True
    )

    try:
        conn = psycopg.connect(
            database_url,
            autocommit=True,
            connect_timeout=10
        )
    except psycopg.Error:
        raise HTTPException(
            status_code=503,
            detail="Unable to establish live execution lock"
        )

    try:
        acquired = conn.execute(
            "SELECT pg_try_advisory_lock(%s::bigint)",
            (key,)
        ).fetchone()[0]

        if not acquired:
            raise HTTPException(
                status_code=409,
                detail="Another live execution is already running"
            )

        try:
            yield
        finally:
            conn.execute(
                "SELECT pg_advisory_unlock(%s::bigint)",
                (key,)
            )

    finally:
        conn.close()
