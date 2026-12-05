from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path


class PostgresRow(dict):
    def __init__(self, names: list[str], values: tuple):
        super().__init__(zip(names, values))
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class PostgresCursor:
    def __init__(self, cursor):
        self.cursor = cursor
        self.names = [column.name for column in cursor.description] if cursor.description else []
        self.rowcount = cursor.rowcount

    def fetchone(self):
        row = self.cursor.fetchone()
        return PostgresRow(self.names, row) if row is not None else None

    def fetchall(self):
        return [PostgresRow(self.names, row) for row in self.cursor.fetchall()]


class PostgresConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query: str, parameters=()):
        try:
            cursor = self.connection.execute(query.replace("?", "%s"), parameters)
        except Exception as error:
            import psycopg

            if isinstance(error, psycopg.IntegrityError):
                raise sqlite3.IntegrityError(str(error)) from error
            if isinstance(error, psycopg.Error):
                raise sqlite3.Error(str(error)) from error
            raise
        return PostgresCursor(cursor)

    def executemany(self, query: str, parameters):
        try:
            cursor = self.connection.cursor()
            cursor.executemany(query.replace("?", "%s"), parameters)
        except Exception as error:
            import psycopg

            if isinstance(error, psycopg.IntegrityError):
                raise sqlite3.IntegrityError(str(error)) from error
            if isinstance(error, psycopg.Error):
                raise sqlite3.Error(str(error)) from error
            raise
        return PostgresCursor(cursor)

    def executescript(self, script: str):
        script = script.replace("id INTEGER PRIMARY KEY CHECK", "id BIGINT PRIMARY KEY CHECK")
        script = script.replace("id INTEGER PRIMARY KEY", "id BIGSERIAL PRIMARY KEY")
        script = script.replace(" INTEGER", " BIGINT").replace(" BLOB", " BYTEA")
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()


def postgres_enabled(database_url: str | None) -> bool:
    return bool(database_url)


def schema_name(workspace_id: str) -> str:
    try:
        normalized_id = uuid.UUID(str(workspace_id)).hex
    except ValueError as error:
        raise ValueError("Identifiant d’espace invalide.") from error
    return f"workspace_{normalized_id}"


def _connect_postgres(database_url: str, schema: str) -> PostgresConnection:
    try:
        import psycopg
    except ImportError as error:
        raise RuntimeError("Installe psycopg pour utiliser PostgreSQL.") from error
    connection = psycopg.connect(database_url)
    safe_schema = schema.replace('"', '""')
    connection.execute(f'SET search_path TO "{safe_schema}", public')
    return PostgresConnection(connection)


@contextmanager
def control_connection(control_db_path: Path, database_url: str | None):
    control_db_path.parent.mkdir(parents=True, exist_ok=True)
    if postgres_enabled(database_url):
        connection = _connect_postgres(database_url, "public")
    else:
        connection = sqlite3.connect(control_db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@contextmanager
def workspace_connection(
    workspace_id: str,
    workspaces_dir: Path,
    database_url: str | None,
):
    if postgres_enabled(database_url):
        schema = schema_name(workspace_id)
        with control_connection(workspaces_dir.parent / "control-bootstrap.sqlite3", database_url) as admin:
            admin.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        connection = _connect_postgres(database_url, schema)
    else:
        workspaces_dir.mkdir(parents=True, exist_ok=True)
        workspace_path = workspaces_dir / f"{uuid.UUID(workspace_id).hex}.sqlite3"
        connection = sqlite3.connect(workspace_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
