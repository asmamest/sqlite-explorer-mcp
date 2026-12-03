"""Structured error codes shared across MCP tools.

Every tool response carries an `errors: list[{code, message}]` so an
agent can branch on `code` rather than parsing free-form text.
"""
from __future__ import annotations

from enum import Enum


class ErrorCode(str, Enum):
    # Input
    INVALID_INPUT = "InvalidInput"
    EMPTY_QUERY = "EmptyQuery"
    QUERY_TOO_LONG = "QueryTooLong"
    MULTIPLE_STATEMENTS = "MultipleStatements"
    NON_READ_ONLY = "NonReadOnlyStatement"
    # Parameters
    PARAMETER_BINDING = "ParameterBindingError"
    PARAMETER_COUNT_MISMATCH = "ParameterCountMismatch"
    # Execution
    QUERY_TIMEOUT = "QueryTimeout"
    QUERY_CANCELLED = "QueryCancelled"
    ROW_LIMIT_EXCEEDED = "RowLimitExceeded"
    # Schema
    TABLE_NOT_FOUND = "TableNotFound"
    COLUMN_NOT_FOUND = "ColumnNotFound"
    # Security
    PERMISSION_DENIED = "PermissionDenied"
    # SQLite
    SQLITE_ERROR = "SQLiteError"
    # DB
    DATABASE_NOT_FOUND = "DatabaseNotFound"


MAX_QUERY_LENGTH = 10_000