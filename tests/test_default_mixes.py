import pytest

from unittest.mock import Mock
from config import GlobalConfig, TrainingStage
from datasets_preparation import prepare_pretraining_dataset as pretraining
from datasets_preparation import prepare_instruct_dataset as sft
from datasets_preparation import prepare_dpo_dataset as dpo
from recipes.config import DatasetsCommonSettings, MixStrategy


@pytest.mark.parametrize(
    'stage, module, prepare, dataset_id, name',
    [
        pytest.param(
            TrainingStage.PRETRAINING, pretraining, pretraining.prepare_pretraining_dataset,
            'HuggingFaceFW/fineweb-edu', 'sample-10BT', id='pretraining',
        ),
        pytest.param(
            TrainingStage.INSTRUCT, sft, sft.prepare_instruct_dataset,
            'HuggingFaceH4/ultrachat_200k', 'default', id='sft',
        ),
        pytest.param(
            TrainingStage.DPO, dpo, dpo.prepare_dpo_dataset,
            'Anthropic/hh-rlhf', 'default', id='dpo',
        ),
    ],
)
@pytest.mark.parametrize('custom', [False, True], ids=['built-in', 'custom'])
def test_prepare_dataset_mix(tmp_path, monkeypatch, stage, module, prepare, dataset_id, name, custom):
    config = GlobalConfig()
    config.training.stage = stage
    config.paths.datasets.training_path = str(tmp_path)

    # Exercise the real mix selection and validation without downloading any data.
    download = Mock()
    monkeypatch.setattr(module, 'download_and_prepare_data', download)
    if stage == TrainingStage.PRETRAINING:
        shard = Mock()
        monkeypatch.setattr(pretraining, 'shard_and_tokenize', shard)

    # With no --mix-file, the CLI passes None to the stage's preparation function.
    mix = None
    if custom:
        settings = {
            'mix_strategy': 'legacy_interleave',
            'interleave_stopping_strategy': 'all_exhausted',
            'validation_ratio': 0.2,
        }
        if stage == TrainingStage.PRETRAINING:
            settings['shard_size'] = 4096
        mix = {
            'seed': 123,
            'datasets_common_settings': settings,
            'datasets': {dataset_id: {name: {'weight': 1.0, 'transforms': {}}}},
        }

    prepare(config=config, datasets_mix=mix, num_proc=1)

    download.assert_called_once()
    args = download.call_args.kwargs
    defaults = DatasetsCommonSettings()
    assert args['seed'] == (123 if custom else 42)
    assert args['mix_strategy'] == MixStrategy.LEGACY_INTERLEAVE
    expected_stop = 'all_exhausted' if custom else defaults.interleave_stopping_strategy
    assert args['interleave_stopping_strategy'] == expected_stop
    assert args['probabilities'] == [1.0]
    assert [(ds['id'], ds['name']) for ds in args['valid_datasets']] == [(dataset_id, name)]

    # Pretraining splits documents while writing shards. SFT and DPO split during preparation.
    if stage == TrainingStage.PRETRAINING:
        shard.assert_called_once()
        args = shard.call_args.kwargs
        assert args['shard_size'] == (4096 if custom else 100_000_000)
    assert args['validation_ratio'] == pytest.approx(0.2 if custom else defaults.validation_ratio)
