import pytest

from types import SimpleNamespace
from datasets import Dataset, load_from_disk
from config import GlobalConfig
from datasets_preparation import prepare_dpo_dataset as dpo
from datasets_preparation import prepare_instruct_dataset as sft
from recipes.config import MixStrategy


@pytest.mark.parametrize('stage', [sft, dpo], ids=['sft', 'dpo'])
def test_oversampling_keeps_train_and_validation_disjoint(tmp_path, monkeypatch, tokenizer, stage):
    config = GlobalConfig()
    config.paths.datasets.training_path = str(tmp_path)
    config.model.max_seq_len = 96
    sizes = {'small': 2, 'large': 20}

    def load_source(source, **kwargs):
        rows = []
        for i in range(sizes[source]):
            user = {'role': 'user', 'content': f'{source} example {i}'}
            chosen = [user, {'role': 'assistant', 'content': 'yes'}]
            if stage is sft:
                rows.append({'messages': chosen})
            else:
                rejected = [user, {'role': 'assistant', 'content': 'no'}]
                rows.append({'chosen': chosen, 'rejected': rejected})
        return Dataset.from_list(rows)

    monkeypatch.setattr(stage, 'load_dataset', load_source)
    monkeypatch.setattr(stage, 'tokenizer', tokenizer)
    monkeypatch.setattr(stage.HfApi, 'dataset_info', lambda *a, **kw: SimpleNamespace(sha='fixture'))
    adapter = sft.common_adapter if stage is sft else dpo.adapt_ultrafeedback_binarized
    for source in sizes:
        monkeypatch.setitem(stage.SUPPORTED_HF_DATASETS, source, {'default': {'split': 'train', 'adapter': adapter}})

    stage.download_and_prepare_data(
        config=config, valid_datasets=[{'id': s, 'name': 'default'} for s in sizes],
        seed=42, probabilities=[0.5, 0.5], num_proc=None, train_mix_target_tokens=None,
        validation_ratio=0.25, mix_strategy=MixStrategy.LEGACY_INTERLEAVE,
        interleave_stopping_strategy='all_exhausted',
    )

    key = 'input_ids' if stage is sft else 'chosen_input_ids'
    train = list(map(tuple, load_from_disk(str(tmp_path / 'train'))[key]))
    val = list(map(tuple, load_from_disk(str(tmp_path / 'val'))[key]))
    assert len(val) == len(set(val))
    val = set(val)
    overlap = set(train) & val
    assert not overlap, f'{len(overlap)} original examples occur in both train and validation'
    assert val and len(set(train) | val) == sum(sizes.values())
    assert len(train) > len(set(train)), 'The mix should still oversample training examples'
