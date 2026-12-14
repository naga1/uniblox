"""MongoDB access. All persistence uses raw pymongo; there is no ORM."""
import threading

from django.conf import settings
from pymongo import ASCENDING, MongoClient, ReadPreference
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

_client = None
_lock = threading.Lock()


def get_client() -> MongoClient:
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                if not settings.MONGODB_URI:
                    raise RuntimeError("MONGODB_URI is not set (see .env.example)")
                # MongoClient is thread-safe and pools connections; one per process.
                _client = MongoClient(settings.MONGODB_URI, tz_aware=True)
    return _client


def get_db():
    return get_client()[settings.MONGODB_DB]


def run_in_transaction(callback):
    """Run callback(session, db) in a multi-document ACID transaction.

    - snapshot read concern: every read in the callback sees one consistent point in time;
    - majority write concern: a commit acknowledged to us survives primary failover;
    - with_transaction() retries the whole callback on TransientTransactionError
      (e.g. a WriteConflict with a concurrent transaction) and retries the commit on
      UnknownTransactionCommitResult. Any other exception aborts and propagates, so a
      domain error raised in the callback rolls back every write made so far.
    """
    client = get_client()
    db = get_db()
    with client.start_session() as session:
        return session.with_transaction(
            lambda s: callback(s, db),
            read_concern=ReadConcern("snapshot"),
            write_concern=WriteConcern("majority"),
            read_preference=ReadPreference.PRIMARY,
        )


def ensure_indexes(db=None):
    db = db if db is not None else get_db()
    # Backstop for "a cart is checked out at most once": at most one order per cart.
    db.orders.create_index([("cart_id", ASCENDING)], unique=True)
    # Backstop for "one coupon per milestone".
    db.coupons.create_index([("milestone", ASCENDING)], unique=True)
    # Collections must exist before use inside a transaction on older servers.
    existing = set(db.list_collection_names())
    for name in ("products", "carts", "orders", "coupons"):
        if name not in existing:
            db.create_collection(name)
