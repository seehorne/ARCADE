Add a `flatten` utility function to `tinydb/utils.py`.

Signature: `flatten(doc: Mapping, sep: str = '.') -> dict`

Behavior:
- Nested mappings are recursively flattened; the keys along the path are joined with `sep`.
  `flatten({'a': {'b': 1}, 'c': 2}) == {'a.b': 1, 'c': 2}`
- Non-mapping values (including lists and tuples) are kept as-is and are not descended into.
  `flatten({'a': [1, {'b': 2}]}) == {'a': [1, {'b': 2}]}`
- An empty nested mapping is kept as a leaf value: `flatten({'a': {}}) == {'a': {}}`.
- Non-string keys are converted with `str()`: `flatten({1: {2: 'x'}}) == {'1.2': 'x'}`.
- Key order follows the input's iteration order (depth-first).
- The input must not be modified.

Add `'flatten'` to `__all__` in `tinydb/utils.py`. Do not break any existing tests.
