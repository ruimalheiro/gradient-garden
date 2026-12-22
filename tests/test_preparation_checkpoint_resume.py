import os
import numpy as np
import pytest

from datasets import Dataset
from pathlib import Path
from datasets_preparation.prepare_pretraining_dataset import init_or_load_preparation_state
from datasets_preparation.utils import dataset_wrapper
from datasets_preparation.utils.dataset_wrapper import DatasetSourceWrapper, DatasetWrapper
from datasets_preparation.utils.shard_writer import shard_and_tokenize
from recipes.config import MixStrategy


def _tokenize(_kwargs, doc):
    return np.asarray(doc['tokens'], dtype=np.uint32)

@pytest.fixture
def prepare(monkeypatch):
    # With seed 42 the even documents go to validation and the odd ones to train.
    # Each split gets one token at checkpoint 1 and three more at checkpoint 2.
    tokens = [[10], [20], [11, 12, 13], [21, 22, 23], [14], [24]]
    docs = [
        {'source': 'toy', 'text': f'doc-{i}', 'tokens': row}
        for i, row in enumerate(tokens)
    ]
    local_dataset = Dataset.from_list(docs).to_iterable_dataset()
    monkeypatch.setattr(dataset_wrapper, 'load_dataset', lambda *a, **kw: local_dataset)

    def run(root, shard_size):
        state = init_or_load_preparation_state(root, tokenizer_metadata={})
        source = DatasetSourceWrapper(
            ds_id='toy', name='default', source_key='toy', split='train',
            resolved_revision='local', start_document=0, token=None, state=state,
        )
        dataset = DatasetWrapper(
            sources=[source], probabilities=[1.0], seed=42,
            mix_strategy=MixStrategy.LEGACY_INTERLEAVE, stopping_strategy='first_exhausted',
            documents_seen=state.documents_seen, mix_position=state.mix_position,
        )
        shard_and_tokenize(
            seed=42, dataset=dataset, tokenize_function=_tokenize, tokenizer_kwargs={},
            train_path=root / 'train', val_path=root / 'val', shard_file_prefix='data',
            shard_size=shard_size, train_mix_target_tokens=None, validation_ratio=0.5,
            num_proc=1, chunksize=2, state=state,
        )

    return run

@pytest.mark.parametrize(
    'shard_size, after_publish',
    [
        pytest.param(8, False, id='before-publish-buffer-length-changed'),
        pytest.param(3, False, id='before-publish-same-length-different-tokens'),
        pytest.param(3, True, id='after-publish'),
    ],
)
def test_interrupted_preparation_resumes_to_identical_shards(
    tmp_path, monkeypatch, prepare, shard_size, after_publish,
):
    reference = tmp_path / 'uninterrupted'
    resumed = tmp_path / 'resumed'
    prepare(reference, shard_size)

    # Interrupt only the second publication of state.json. Buffer filenames can change.
    state_path = Path(init_or_load_preparation_state(resumed, tokenizer_metadata={}).path)
    real_replace = os.replace

    def interrupt_second_save(src, dst, *args, **kwargs):
        if Path(dst) == state_path and state_path.exists():
            if after_publish:
                real_replace(src, dst, *args, **kwargs)
            raise OSError('simulated interruption publishing preparation state')
        return real_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', interrupt_second_save)
        with pytest.raises(OSError, match='simulated interruption'):
            prepare(resumed, shard_size)

    restored = init_or_load_preparation_state(resumed, tokenizer_metadata={})
    assert restored.documents_seen == (4 if after_publish else 2)
    prepare(resumed, shard_size)

    for split in ('train', 'val'):
        expected = sorted((reference / split).glob('data_*.npy'))
        actual = sorted((resumed / split).glob('data_*.npy'))
        assert expected
        assert [p.name for p in actual] == [p.name for p in expected]
        for actual_path, expected_path in zip(actual, expected):
            np.testing.assert_array_equal(np.load(actual_path), np.load(expected_path))

def test_successful_saves_keep_only_current_buffers(tmp_path, prepare):
    prepare(tmp_path, shard_size=8)
    state = init_or_load_preparation_state(tmp_path, tokenizer_metadata={})

    assert set(Path(state.path).parent.glob('*.npy')) == {
        Path(state.train_writer_buffer_file_path),
        Path(state.val_writer_buffer_file_path),
    }
