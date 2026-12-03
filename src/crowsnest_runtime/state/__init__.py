"""Durable runtime state: the task store and its implementations (ADR-38)."""

from .sqlite import SchemaTooNew, SQLiteTaskStore
from .store import (
    BudgetExtension,
    Capacity,
    CapacityClass,
    DuplicateTask,
    InvalidTransition,
    Lease,
    StoreError,
    TaskNotFound,
    TaskRecord,
    TaskStore,
)

__all__ = [
    "BudgetExtension",
    "Capacity",
    "CapacityClass",
    "DuplicateTask",
    "InvalidTransition",
    "Lease",
    "SQLiteTaskStore",
    "SchemaTooNew",
    "StoreError",
    "TaskNotFound",
    "TaskRecord",
    "TaskStore",
]
