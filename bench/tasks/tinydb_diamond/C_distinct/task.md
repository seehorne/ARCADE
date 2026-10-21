Add a `distinct` method to `Table` in `tinydb/table.py`.

Signature: `Table.distinct(self, field: str, cond: Optional[QueryLike] = None) -> list`

Behavior:
- Returns the unique values of `field` across documents (all documents if `cond` is None,
  otherwise those matching `cond`), in order of first occurrence when documents are visited
  in ascending `doc_id` order.
- `field` is a dotted path into nested documents (`'address.city'`), resolved with
  `tinydb.utils.flatten` (default `.` separator).
- Documents missing the field are skipped.
- Unhashable values (lists, dicts) must be supported; two values are the same if they are equal
  (`[1, 2]` and `[1, 2]` count once). Hint: `tinydb.utils.freeze` may help.

You must use the existing `tinydb.utils.flatten` helper. Do not break any existing tests.
