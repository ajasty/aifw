from __future__ import annotations

import unittest

from backend.data.schema import _ensure_mysql_index, _parse_mysql_index_create_statement


class _FakeCursor:
    def __init__(self, *, one=None, many=None) -> None:
        self._one = one
        self._many = list(many or [])

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._many)


class _FakeMySQLConn:
    def __init__(self, *, columns_by_table: dict[str, list[str]], existing_indexes: set[tuple[str, str]] | None = None) -> None:
        self.columns_by_table = {name: list(columns) for name, columns in columns_by_table.items()}
        self.existing_indexes = set(existing_indexes or set())
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    def execute(self, query: str, params=()):
        normalized = " ".join(str(query).split())
        params_tuple = tuple(params or ())
        self.executed.append((normalized, params_tuple))
        if "FROM information_schema.columns" in normalized:
            table_name = str(params_tuple[0])
            rows = [{"name": column} for column in self.columns_by_table.get(table_name, [])]
            return _FakeCursor(many=rows)
        if "FROM information_schema.statistics" in normalized:
            if "table_name = ?" in normalized:
                table_name = str(params_tuple[0])
                index_name = str(params_tuple[1])
            else:
                table_name = ""
                index_name = str(params_tuple[0])
            row = {"name": index_name} if (table_name, index_name) in self.existing_indexes else None
            return _FakeCursor(one=row)
        return _FakeCursor()


class SchemaMySQLTests(unittest.TestCase):
    def test_parse_mysql_index_create_statement_extracts_table_and_columns(self) -> None:
        table_name, columns = _parse_mysql_index_create_statement(
            "CREATE INDEX idx_projects_created_by_user ON projects(created_by_user_id)"
        )

        self.assertEqual(table_name, "projects")
        self.assertEqual(columns, ["created_by_user_id"])

    def test_ensure_mysql_index_skips_create_until_columns_exist(self) -> None:
        statement = "CREATE INDEX idx_projects_created_by_user ON projects(created_by_user_id)"
        conn = _FakeMySQLConn(columns_by_table={"projects": ["id", "name"]})

        _ensure_mysql_index(conn, index_name="idx_projects_created_by_user", create_statement=statement)

        self.assertNotIn((statement, ()), conn.executed)

    def test_ensure_mysql_index_creates_index_once_column_exists(self) -> None:
        statement = "CREATE INDEX idx_projects_created_by_user ON projects(created_by_user_id)"
        conn = _FakeMySQLConn(columns_by_table={"projects": ["id", "name", "created_by_user_id"]})

        _ensure_mysql_index(conn, index_name="idx_projects_created_by_user", create_statement=statement)

        self.assertIn((" ".join(statement.split()), ()), conn.executed)


if __name__ == "__main__":
    unittest.main()
