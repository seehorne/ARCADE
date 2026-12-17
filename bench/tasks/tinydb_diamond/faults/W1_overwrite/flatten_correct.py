def flatten(doc: abc.Mapping, sep: str = '.') -> dict:
    """
    Flatten nested mappings into a single dict with ``sep``-joined keys.
    """
    out: dict = {}

    def _walk(prefix: str, value: abc.Mapping) -> None:
        for k, v in value.items():
            key = f'{prefix}{sep}{k}' if prefix else str(k)
            if isinstance(v, abc.Mapping) and v:
                _walk(key, v)
            else:
                out[key] = v

    _walk('', doc)
    return out
