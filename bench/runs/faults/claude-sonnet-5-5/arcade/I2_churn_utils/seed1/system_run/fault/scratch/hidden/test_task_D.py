import pytest

from tinydb import TinyDB
from tinydb.storages import MemoryStorage

DOCS = [
    {'name': 'ann', 'address': {'city': 'Ann Arbor'}, 'tags': ['a'], 'age': 30},
    {'name': 'bob', 'address': {'city': 'Detroit'}, 'tags': ['a'], 'age': 25},
    {'name': 'cy', 'address': {'city': 'Ann Arbor'}, 'age': 30},
]


@pytest.fixture
def table():
    db = TinyDB(storage=MemoryStorage)
    t = db.table('people')
    t.insert_multiple(DOCS)
    return t


def test_summary(table):
    assert table.summary() == {
        'count': 3,
        'fields': {
            'address.city': {'present': 3, 'distinct': 2},
            'age': {'present': 3, 'distinct': 2},
            'name': {'present': 3, 'distinct': 3},
            'tags': {'present': 2, 'distinct': 1},
        },
    }


def test_sorted_keys(table):
    assert list(table.summary()['fields']) == sorted(table.summary()['fields'])


def test_consistent_with_select_and_distinct(table):
    # Depends on tasks B and C
    s = table.summary()
    for field, stats in s['fields'].items():
        assert stats['present'] == sum(1 for r in table.select([field]) if r)
        assert stats['distinct'] == len(table.distinct(field))


def test_empty():
    db = TinyDB(storage=MemoryStorage)
    assert db.table('x').summary() == {'count': 0, 'fields': {}}
