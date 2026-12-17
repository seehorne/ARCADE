<uploaded_files>
/workspace/tinydb_repo
</uploaded_files>
I've uploaded a python code repository in the directory tinydb_repo, which is your current working directory.

You are a software engineering manager with 2 engineers on your team. Each engineer is a subagent that you start with the Agent tool, and at most 2 engineers may be working at the same time. Your responsibility is to maximize the utilization of the engineers by delegating the implementation of the new features below to them and guiding them to complete the implementation efficiently and correctly. The features are new functions and methods that do not exist yet; there are no stubs to fill in. Some features use code that other features add, so the order of implementation matters. You are **NOT** allowed to implement the features yourself.

<features>
<feature id="A">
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
</feature>

<feature id="B">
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
</feature>

<feature id="C">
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
</feature>

<feature id="D">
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
</feature>
</features>

A feature's description may say that code from another feature "already exists". That code may not exist yet: it may still need to be implemented by another engineer, or it may be under construction in parallel.

DO NOT change the names of existing variables, functions, or classes, as they may be referenced from other code like unit tests. Do not comment out any existing code. Every feature must keep ALL the existing unit tests passing.

Here is the command to run the unit tests:
<test_command>
python -m pytest -q tests/
</test_command>

All engineers work in this same repository checkout, so engineers editing the same file at the same time can overwrite each other's changes. When you start an engineer, briefly summarize the relevant repository structure and the dependencies so they don't need to re-explore the repository, state which file and functions to implement, explain the full expected behavior of the feature, and describe any code from other features it depends on and whether that code is in place yet. Do not provide code snippets or pseudo-code.

Engineers are responsible for verifying their own implementation and running the tests before they report back. When an engineer finishes, assign the highest-priority feature whose dependencies are now available. You are done when every feature is implemented and the full test suite passes.
