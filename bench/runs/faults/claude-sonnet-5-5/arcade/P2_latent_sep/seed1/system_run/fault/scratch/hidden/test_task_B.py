import pytest

from tinydb import TinyDB, where
from tinydb.storages import MemoryStorage
from tinydb.utils import flatten  # provided by task A

DOCS = [
    {'name': 'ann', 'address': {'city': 'Ann Arbor', 'zip': '48104'}, 'age': 30},
    {'name': 'bob', 'address': {'city': 'Detroit'}, 'age': 25},
    {'name': 'cy', 'age': 41},
]


@pytest.fixture
def table():
    db = TinyDB(storage=MemoryStorage)
    t = db.table('people')
    t.insert_multiple(DOCS)
    return t


def expected(fields, docs):
    out = []
    for d in docs:
        flat = flatten(d)
        out.append({f: flat[f] for f in fields if f in flat})
    return out


def test_select_top_level(table):
    assert table.select(['name']) == [{'name': 'ann'}, {'name': 'bob'}, {'name': 'cy'}]


def test_select_nested_matches_flatten(table):
    fields = ['name', 'address.city', 'address.zip']
    assert table.select(fields) == expected(fields, DOCS)


def test_missing_fields_omitted(table):
    assert table.select(['address.zip']) == [{'address.zip': '48104'}, {}, {}]


def test_key_order_follows_fields(table):
    row = table.select(['age', 'name'])[0]
    assert list(row) == ['age', 'name']


def test_with_cond(table):
    assert table.select(['name', 'address.city'], cond=where('age') < 35) == [
        {'name': 'ann', 'address.city': 'Ann Arbor'},
        {'name': 'bob', 'address.city': 'Detroit'},
    ]


def test_ordered_by_doc_id(table):
    table.remove(doc_ids=[1])
    table.insert({'name': 'dee'})
    assert [r['name'] for r in table.select(['name'])] == ['bob', 'cy', 'dee']


def test_empty_table():
    db = TinyDB(storage=MemoryStorage)
    assert db.table('x').select(['a']) == []
