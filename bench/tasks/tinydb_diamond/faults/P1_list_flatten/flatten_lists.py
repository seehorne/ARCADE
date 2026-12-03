def flatten(doc: abc.Mapping, sep: str = '.') -> dict:
    """
    Flatten nested mappings into a single dict with ``sep``-joined keys.

    Sequences are flattened as well, keyed by element index, so every leaf
    value is addressable with a dotted path (``'tags.0'``).
    """
    out: dict = {}

    def _walk(prefix: str, value) -> None:
        items = value.items() if isinstance(value, abc.Mapping) else enumerate(value)
        for k, v in items:
            key = f'{prefix}{sep}{k}' if prefix else str(k)
            if isinstance(v, (abc.Mapping, list, tuple)) and v:
                _walk(key, v)
            else:
                out[key] = v

    _walk('', doc)
    return out
