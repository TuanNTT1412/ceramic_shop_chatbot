"""PostgreSQL event ownership and retry state transitions."""

from uuid import uuid4


EVENTS = {
    "product": ("PRODUCT", ["PRODUCT_CHANGED", "PRODUCT_REMOVED"]),
    "policy": ("STORE_POLICY", ["STORE_POLICY_PUBLISHED", "STORE_POLICY_WITHDRAWN"]),
}
SCOPE = '"aggregateType" = %s AND "eventType" = ANY(%s::public."OutboxEventType"[])'
DUE = """((status = 'PENDING' AND "nextAttemptAt" <= clock_timestamp())
       OR (status = 'PROCESSING' AND "leaseUntil" <= clock_timestamp()))"""
OWNED = """id = %s AND status = 'PROCESSING' AND "lockToken" = %s
           AND "leaseUntil" > clock_timestamp()"""


def claim(conn, config, scope="product"):
    aggregate, types = EVENTS[scope]
    token = str(uuid4())
    with conn.transaction():
        exhausted = conn.execute(f"""
            WITH dead AS (
                SELECT id FROM public."OutboxEvent" WHERE {SCOPE} AND {DUE} AND attempts >= %s
                ORDER BY "aggregateVersion" LIMIT %s FOR UPDATE SKIP LOCKED
            )
            UPDATE public."OutboxEvent" e
               SET status = 'DEAD', "leaseUntil" = NULL, "lockToken" = NULL,
                   "lastError" = COALESCE("lastError", 'Worker lease expired at attempt limit')
              FROM dead WHERE e.id = dead.id
        """, (aggregate, types, config.max_attempts, config.batch_size)).rowcount
        rows = conn.execute(f"""
            WITH ready AS (
                SELECT id FROM public."OutboxEvent"
                WHERE {SCOPE} AND {DUE} AND attempts < %s
                ORDER BY "aggregateVersion" LIMIT %s FOR UPDATE SKIP LOCKED
            )
            UPDATE public."OutboxEvent" e
               SET status = 'PROCESSING', attempts = attempts + 1, "lockToken" = %s,
                   "leaseUntil" = clock_timestamp() + make_interval(secs => %s)
              FROM ready WHERE e.id = ready.id
            RETURNING e.id, e."aggregateId", e."aggregateVersion", e."eventType", e.payload, e.attempts, e."lockToken"
        """, (aggregate, types, config.max_attempts, config.batch_size, token, config.lease_seconds)).fetchall()
    return sorted(rows, key=lambda row: row["aggregateVersion"]), exhausted


def identity(event):
    return event["id"], event["lockToken"]


def renew(conn, event, duration):
    return conn.execute(f"""
        UPDATE public."OutboxEvent" SET "leaseUntil" = clock_timestamp() + make_interval(secs => %s)
        WHERE {OWNED}
    """, (duration, *identity(event))).rowcount == 1


def owned(conn, event):
    return conn.execute(f'SELECT 1 FROM public."OutboxEvent" WHERE {OWNED}', identity(event)).fetchone() is not None


def acknowledge(conn, event):
    return conn.execute(f"""
        UPDATE public."OutboxEvent"
        SET status = 'PROCESSED', "processedAt" = clock_timestamp(), "leaseUntil" = NULL,
            "lockToken" = NULL, "lastError" = NULL
        WHERE {OWNED}
    """, identity(event)).rowcount == 1


def retry(conn, event, config, reason):
    attempts = event["attempts"]
    delay = min(config.retry_max_seconds, config.retry_seconds * 2 ** min(attempts - 1, 30))
    status = "DEAD" if attempts >= config.max_attempts else "PENDING"
    result = conn.execute(f"""
        UPDATE public."OutboxEvent" SET status = %s::public."OutboxStatus",
            "leaseUntil" = NULL, "lockToken" = NULL, "lastError" = %s,
            "nextAttemptAt" = clock_timestamp() + make_interval(secs => %s)
        WHERE {OWNED}
    """, (status, reason, delay, *identity(event)))
    return status.lower() if result.rowcount else "lost_lease"


def release(conn, event):
    conn.execute(f"""
        UPDATE public."OutboxEvent" SET status = 'PENDING', attempts = attempts - 1,
            "leaseUntil" = NULL, "lockToken" = NULL, "nextAttemptAt" = clock_timestamp()
        WHERE {OWNED}
    """, identity(event))
