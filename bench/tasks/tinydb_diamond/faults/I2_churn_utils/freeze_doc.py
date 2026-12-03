def freeze(obj):
    """
    Freeze an object by making it immutable and thus hashable.

    Dicts become ``FrozenDict``, lists and tuples become tuples and sets
    become frozensets; other objects are returned unchanged.
    """
    if isinstance(obj, dict):
        # Transform dicts into ``FrozenDict``s
        return FrozenDict((k, freeze(v)) for k, v in obj.items())
    elif isinstance(obj, list):
        # Transform lists into tuples
        return tuple(freeze(el) for el in obj)
    elif isinstance(obj, tuple):
        # Freeze tuple elements too, so a nested dict/list inside an
        # already-tuple arg (e.g. Query.test's *args) is still hashable
        return tuple(freeze(el) for el in obj)
    elif isinstance(obj, set):
        # Transform sets into ``frozenset``s
        return frozenset(obj)
    else:
        # Don't handle all other objects
        return obj
