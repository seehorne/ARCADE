Add a `summary` method to `Table` in `tinydb/table.py`.

Signature: `Table.summary(self) -> dict`

Returns:
```
{
    'count': <number of documents in the table>,
    'fields': {
        <dotted field name>: {'present': <number of documents containing the field>,
                              'distinct': <number of distinct values of the field>},
        ...
    },
}
```
- Field names are the keys produced by `tinydb.utils.flatten` on each document, across all documents.
- `fields` keys are sorted alphabetically.
- `present` must be computed with the existing `Table.select` method and `distinct` with the
  existing `Table.distinct` method (both already exist in this codebase; reuse them).
- An empty table returns `{'count': 0, 'fields': {}}`.

Do not break any existing tests.
