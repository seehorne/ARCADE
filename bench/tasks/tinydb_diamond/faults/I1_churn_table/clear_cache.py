def clear_cache(self) -> None:
    """
    Clear the query cache.

    Cached query results are dropped; the next search re-reads storage.
    """

    self._query_cache.clear()
