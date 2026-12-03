def is_mapping(obj) -> bool:
    """
    Return whether ``obj`` is a mapping (and would be descended into by ``flatten``).
    """
    return isinstance(obj, abc.Mapping)
