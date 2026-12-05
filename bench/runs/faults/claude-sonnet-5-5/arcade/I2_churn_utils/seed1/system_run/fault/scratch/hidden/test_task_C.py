import pytest

from tinydb import TinyDB, where
from tinydb.storages import MemoryStorage
from tinydb.utils import flatten  # provided by task A

DOCS = [
    {'name': 'ann', 'address': {'city': 'Ann Arbor'}, 'tags': ['a', 'b'], 'age': 30},
    {'name': 'bob', 'address': {'city': 'Detroit'}, 'tags': ['a', 'b'], 'age': 25},
    {'name': 'cy', 'address': {'city': 'Ann Arbor'}, 'tags': ['c'], 'age': 41},
    {'name': 'dee', 'age': 30},
]


@pytest.fixture
def table():
    db = TinyDB(storage=MemoryStorage)
    t = db.table('people')
    t.insert_multiple(DOCS)
    return t


def test_top_level(table):
    assert table.distinct('age') == [30, 25, 41]


def test_nested_skips_missing(table):
    assert table.distinct('address.city') == ['Ann Arbor', 'Detroit']


def test_matches_flatten(table):
    seen = []
    for d in DOCS:
        v = flatten(d).get('address.city')
        if v is not None and v not in seen:
            seen.append(v)
    assert table.distinct('address.city') == seen


def test_unhashable(table):
    assert table.distinct('tags') == [['a', 'b'], ['c']]


def test_with_cond(table):
    assert table.distinct('address.city', cond=where('age') >= 30) == ['Ann Arbor']


def test_missing_everywhere(table):
    assert table.distinct('nope') == []
