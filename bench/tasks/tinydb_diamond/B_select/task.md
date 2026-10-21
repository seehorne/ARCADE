Add a `select` method to `Table` in `tinydb/table.py`.

Signature: `Table.select(self, fields: list[str], cond: Optional[QueryLike] = None) -> list[dict]`

Behavior:
- Returns one dict per document: all documents if `cond` is None, otherwise those matching `cond`.
- Results are ordered by ascending `doc_id`.
- Each result maps every requested field name to its value. Field names are dotted paths into nested
  documents (`'address.city'`), resolved with `tinydb.utils.flatten` (default `.` separator).
- A requested field that is missing from a document is omitted from that document's dict
  (a document missing every field yields `{}`, and is still included).
- The keys of each result dict follow the order of `fields`.

You must use the existing `tinydb.utils.flatten` helper. Do not break any existing tests.
