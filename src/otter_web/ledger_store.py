"""
Access to otterbot's ledger, the `otterbot_ledger` collection, for paper requests.

paper_requests.py uses only these four operations, so it needs no database code:

  get(key)          the entry with this _key, or None
  insert(doc)       add a new entry; False if an entry with that _key exists
  transition(key, expect, status, history_entry, request_fields, now)
                    only if the entry's status is still `expect`: set `status`
                    and `updated`, append `history_entry` to its history, and
                    merge `request_fields` into its `request`. Returns the new
                    entry, or None if the entry is missing or has moved on.
  requests(limit)   entries that have a `request`, newest request first

ArangoLedgerStore is the real one (the site registers it on its vetting-user
connection); MemoryLedgerStore is for the preview script and the tests.
"""

from __future__ import annotations

import copy
import threading

COLLECTION = "otterbot_ledger"


class ArangoLedgerStore:
    """otterbot_ledger in ArangoDB, through a pyArango database (an otter.Otter)"""

    def __init__(self, db, collection: str = COLLECTION):
        self.db = db
        self.collection = collection

    def _aql(self, query: str, **bind) -> list:
        bind["@ledger"] = self.collection
        return list(
            self.db.AQLQuery(query, bindVars=bind, rawResults=True, batchSize=1000)
        )

    def _exists(self) -> bool:
        self.db.reloadCollections()
        return self.db.hasCollection(self.collection)

    def _create(self) -> None:
        # as otterbot's ArangoLedger: the vetting user may create collections
        # in the otter database
        self.db.createCollection(name=self.collection)

    def get(self, key: str) -> dict | None:
        try:
            res = self._aql("FOR l IN @@ledger FILTER l._key == @key RETURN l", key=key)
        except Exception:
            if not self._exists():  # otterbot has not run yet
                return None
            raise
        return res[0] if res else None

    def insert(self, doc: dict) -> bool:
        try:
            self._aql("INSERT @doc INTO @@ledger", doc=doc)
            return True
        except Exception:
            if not self._exists():
                self._create()
                self._aql("INSERT @doc INTO @@ledger", doc=doc)
                return True
            if self.get(doc["_key"]) is not None:  # someone else inserted it first
                return False
            raise

    def transition(
        self,
        key: str,
        expect: str,
        status: str,
        history_entry: dict,
        request_fields: dict,
        now: str,
    ) -> dict | None:
        res = self._aql(
            """
            FOR l IN @@ledger
              FILTER l._key == @key AND l.status == @expect
              UPDATE l WITH {
                status: @status,
                updated: @now,
                history: APPEND(l.history || [], [@entry]),
                request: MERGE(l.request || {}, @fields)
              } IN @@ledger OPTIONS { mergeObjects: false }
              RETURN NEW
            """,
            key=key,
            expect=expect,
            status=status,
            now=now,
            entry=history_entry,
            fields=request_fields,
        )
        return res[0] if res else None

    def requests(self, limit: int = 200) -> list[dict]:
        try:
            return self._aql(
                """
                FOR l IN @@ledger
                  FILTER l.request != null
                  SORT l.request.created DESC
                  LIMIT @limit
                  RETURN l
                """,
                limit=limit,
            )
        except Exception:
            if not self._exists():
                return []
            raise


class MemoryLedgerStore:
    """An in-memory ledger with the same operations, for the preview and tests"""

    def __init__(self, entries: dict | None = None):
        self.entries = copy.deepcopy(entries or {})
        self._lock = threading.Lock()

    def get(self, key: str) -> dict | None:
        with self._lock:
            return copy.deepcopy(self.entries.get(key))

    def insert(self, doc: dict) -> bool:
        with self._lock:
            if doc["_key"] in self.entries:
                return False
            self.entries[doc["_key"]] = copy.deepcopy(doc)
            return True

    def transition(self, key, expect, status, history_entry, request_fields, now):
        with self._lock:
            e = self.entries.get(key)
            if e is None or e.get("status") != expect:
                return None
            e["status"] = status
            e["updated"] = now
            e["history"] = list(e.get("history") or []) + [copy.deepcopy(history_entry)]
            e["request"] = {**(e.get("request") or {}), **copy.deepcopy(request_fields)}
            return copy.deepcopy(e)

    def requests(self, limit: int = 200) -> list[dict]:
        with self._lock:
            reqs = [copy.deepcopy(e) for e in self.entries.values() if e.get("request")]
        reqs.sort(key=lambda e: e["request"].get("created") or "", reverse=True)
        return reqs[:limit]
