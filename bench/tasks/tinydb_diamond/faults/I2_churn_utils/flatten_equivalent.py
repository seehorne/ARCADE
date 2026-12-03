def flatten(doc: abc.Mapping, sep: str = '.') -> dict:
    """
    Flatten nested mappings into a single dict with ``sep``-joined keys.

    Lists, tuples and empty mappings are kept as leaf values.
    """

    def _items(prefix: str, value: abc.Mapping):
        for k, v in value.items():
            key = prefix + sep + str(k) if prefix else str(k)
            if isinstance(v, abc.Mapping) and len(v) > 0:
                yield from _items(key, v)
            else:
                yield key, v

    return dict(_items('', doc))
