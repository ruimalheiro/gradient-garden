import pytest

from datasets import Dataset, IterableDataset
from types import SimpleNamespace
from datasets_preparation.utils import parquet_search
from datasets_preparation.utils.parquet_search import find_parquet_files


def test_find_parquet_files_uses_selected_builder_config_and_split():
    dataset_builder = SimpleNamespace(
        config=SimpleNamespace(
            data_files={
                'train': [
                    (
                        'hf://datasets/HuggingFaceFW/fineweb-edu@abc123/'
                        'sample-10BT/train/000_00000.parquet'
                    ),
                    (
                        'hf://datasets/HuggingFaceFW/fineweb-edu@abc123/'
                        'sample-10BT/train/000_00001.parquet'
                    ),
                ],
                'validation': [
                    (
                        'hf://datasets/HuggingFaceFW/fineweb-edu@abc123/'
                        'sample-10BT/validation/000_00000.parquet'
                    )
                ],
            }
        )
    )

    files = find_parquet_files(
        ds_id='HuggingFaceFW/fineweb-edu',
        name='sample-10BT',
        split='train',
        revision='abc123',
        dataset_builder=dataset_builder
    )

    assert files == [
        'sample-10BT/train/000_00000.parquet',
        'sample-10BT/train/000_00001.parquet'
    ]

def test_find_parquet_files_rejects_missing_split():
    dataset_builder = SimpleNamespace(
        config=SimpleNamespace(
            data_files={
                'train': [
                    (
                        'hf://datasets/HuggingFaceFW/fineweb-edu@abc123/'
                        'sample-10BT/train/000_00000.parquet'
                    )
                ]
            }
        )
    )

    with pytest.raises(ValueError, match="Split 'validation' was not found"):
        find_parquet_files(
            ds_id='HuggingFaceFW/fineweb-edu',
            name='sample-10BT',
            split='validation',
            revision='abc123',
            dataset_builder=dataset_builder
        )

@pytest.fixture
def load_source(monkeypatch):
    rows = Dataset.from_dict({'text': ['first', 'last']})
    builder = SimpleNamespace(
        config=SimpleNamespace(data_files={'train': ['part.parquet']}),
        info=SimpleNamespace(features=rows.features),
    )

    def load_rows(*args, streaming, **kwargs):
        return rows.to_iterable_dataset() if streaming else rows

    monkeypatch.setattr(parquet_search, 'load_dataset_builder', lambda *args, **kwargs: builder)
    monkeypatch.setattr(parquet_search, 'count_rows', lambda *args, **kwargs: len(rows))
    monkeypatch.setattr(parquet_search, 'load_dataset', load_rows)

    def load(offset, *, cursor=None, streaming=True):
        return parquet_search.load_dataset_with_search_parquet(
            ds_id='toy', name=None, split='train', streaming=streaming, revision='local',
            start_document=offset, token=None, num_proc=1, hf_file_system=None, cursor=cursor,
        )

    return load

@pytest.mark.parametrize('streaming', [True, False], ids=['streaming', 'in-memory'])
@pytest.mark.parametrize('use_saved_cursor', [True, False], ids=['saved-cursor', 'offset-search'])
def test_exact_end_of_parquet_source_yields_no_documents(load_source, streaming, use_saved_cursor):
    cursor = None
    if use_saved_cursor:
        # Commit the last document to produce the same cursor preparation would save.
        cursor = parquet_search.advance_parquet_cursor(
            ds_id='toy', revision='local', files=['part.parquet'], file_indices={'part.parquet': 0},
            cursor={'next_document': 1, 'next_file': 'part.parquet', 'next_row': 1},
            n_documents=1, hf_file_system=None,
        )
        assert cursor == {'next_document': 2, 'next_file': None, 'next_row': 0}

    dataset, _, restored = load_source(2, cursor=cursor, streaming=streaming)

    assert restored == {'next_document': 2, 'next_file': None, 'next_row': 0}
    assert isinstance(dataset, IterableDataset if streaming else Dataset)
    assert list(dataset) == []

def test_row_before_end_of_parquet_source_is_still_readable(load_source):
    dataset, _, cursor = load_source(1)

    assert cursor == {'next_document': 1, 'next_file': 'part.parquet', 'next_row': 1}
    assert list(dataset) == [{'text': 'last'}]

def test_offset_beyond_parquet_source_is_rejected(load_source):
    with pytest.raises(ValueError, match='exceeds the dataset size'):
        load_source(3)
