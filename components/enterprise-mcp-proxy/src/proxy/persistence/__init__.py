"""PostgreSQL-backed state and event storage for proxy governance."""

from proxy.persistence.records import (
    Attention,
    AttentionReason,
    AttentionWindow,
    IntegrationBackoff,
    OperationState,
    SourceCaseKey,
    StoredOperation,
    Unfinished,
)
from proxy.persistence.schema import (
    AuditNotAppendOnly,
    StateDatabaseNotReady,
    migrate,
    require_append_only_audit,
    require_current,
)
from proxy.persistence.store import (
    NOTIFICATION_SWEEP_LOCK,
    AdvisoryLock,
    ProxyStore,
    database_engine,
)
from proxy.persistence.transaction import StoreTransaction

__all__ = [
    "NOTIFICATION_SWEEP_LOCK",
    "AdvisoryLock",
    "Attention",
    "AttentionReason",
    "AttentionWindow",
    "AuditNotAppendOnly",
    "IntegrationBackoff",
    "OperationState",
    "ProxyStore",
    "SourceCaseKey",
    "StateDatabaseNotReady",
    "StoreTransaction",
    "StoredOperation",
    "Unfinished",
    "database_engine",
    "migrate",
    "require_append_only_audit",
    "require_current",
]
