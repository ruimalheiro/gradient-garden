import runpy
import sys
import pytest
import yaml

from pathlib import Path
from unittest.mock import Mock
from config import GlobalConfig, TrainingStage
from datasets_preparation import prepare_dpo_dataset as dpo
from datasets_preparation import prepare_instruct_dataset as sft
from datasets_preparation import prepare_pretraining_dataset as pre
from datasets_preparation import prepare_recipe_data as dispatch
from engine import trainer, workload_estimation
from logger import logger
from recipes.config import MixStrategy, load_recipe


ROOT = Path(__file__).resolve().parents[1]
PREPARE = 'prepare_datasets.py'
TRAIN = 'train.py'
STAGES = [
    ('pretraining', pre, 'HuggingFaceFW/fineweb-edu', 'sample-10BT'),
    ('instruct', sft, 'HuggingFaceH4/ultrachat_200k', 'default'),
    ('dpo', dpo, 'Anthropic/hh-rlhf', 'default'),
]

@pytest.fixture
def cli(monkeypatch, tmp_path):
    # The scripts parse arguments inside their __main__ blocks.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logger, 'set_master', lambda value: None)

    def run(script, *args):
        path = str(ROOT / script)
        monkeypatch.setattr(sys, 'argv', [path, *map(str, args)])
        runpy.run_path(path, run_name='__main__')

    return run

@pytest.mark.parametrize('script', [PREPARE, TRAIN])
def test_recipe_is_required(cli, capsys, monkeypatch, script):
    constructor = Mock()
    monkeypatch.setattr(trainer, 'Trainer', constructor)
    with pytest.raises(SystemExit) as error:
        cli(script)
    assert error.value.code == 2
    assert '--recipe' in capsys.readouterr().err
    constructor.assert_not_called()

@pytest.mark.parametrize('stage, module, dataset_id, subset', STAGES)
@pytest.mark.parametrize('custom', [False, True], ids=['recipe-defaults', 'custom'])
def test_explicit_recipe_mix_reaches_stage(cli, tmp_path, monkeypatch, stage, module, dataset_id, subset, custom):
    # Keep the real recipe loader, stage selection, mix validation and normalization.
    settings = {'shard_size': 4096} if stage == 'pretraining' else {}
    stopping = 'all_exhausted' if custom and stage != 'pretraining' else 'first_exhausted'
    if custom:
        settings.update(validation_ratio=0.2, interleave_stopping_strategy=stopping)
    recipe = {
        'config': {'training': {'stage': stage}, 'paths': {'datasets': {'training_path': str(tmp_path)}}},
        'data': {
            'seed': 123, 'datasets_common_settings': settings,
            'datasets': {dataset_id: {subset: {'weight': 2.0}}},
        },
    }
    path = tmp_path / 'mix.yaml'
    path.write_text(yaml.safe_dump(recipe))
    download, shard = Mock(), Mock()
    monkeypatch.setattr(module, 'download_and_prepare_data', download)
    monkeypatch.setattr(pre, 'shard_and_tokenize', shard)
    cli(PREPARE, '--recipe', path)
    download.assert_called_once()
    args = download.call_args.kwargs
    assert args['config'].training.stage == TrainingStage(stage)
    assert args['seed'] == 123
    assert args['mix_strategy'] == MixStrategy.LEGACY_INTERLEAVE
    assert args['interleave_stopping_strategy'] == stopping
    assert args['probabilities'] == [1.0]
    assert [(d['id'], d['name']) for d in args['valid_datasets']] == [(dataset_id, subset)]
    if stage == 'pretraining':
        shard.assert_called_once()
        args = shard.call_args.kwargs
        assert args['shard_size'] == 4096
    assert args['validation_ratio'] == pytest.approx(0.2 if custom else 0.01)

@pytest.mark.parametrize('stage, module', [(s, m) for s, m, _, _ in STAGES])
@pytest.mark.parametrize('mix', [None, {}], ids=['missing', 'empty'])
def test_no_implicit_mix(tmp_path, monkeypatch, stage, module, mix):
    cfg = GlobalConfig()
    cfg.training.stage = TrainingStage(stage)
    cfg.paths.datasets.training_path = str(tmp_path)
    download = Mock(side_effect=AssertionError('Unexpected dataset download'))
    monkeypatch.setattr(module, 'download_and_prepare_data', download)
    with pytest.raises(ValueError, match='(?i)mix|datasets'):
        getattr(module, f'prepare_{stage}_dataset')(config=cfg, datasets_mix=mix, num_proc=1)
    download.assert_not_called()

def test_eval_only_recipe_skips_training_data(cli, tmp_path, monkeypatch):
    path = tmp_path / 'eval.yaml'
    path.write_text('config: {}\ndata:\n  seed: 42\n  evals:\n    hellaswag:\n      enabled: true\n')
    training, evaluation = Mock(), Mock()
    monkeypatch.setattr(dispatch, 'prepare_pretraining_dataset', training)
    monkeypatch.setattr(dispatch, 'prepare_hellaswag_dataset', evaluation)
    cli(PREPARE, '--recipe', path)
    training.assert_not_called()
    evaluation.assert_called_once()

@pytest.mark.parametrize('stage', ['pretraining', 'instruct', 'dpo'])
def test_estimate_does_not_prepare_data(cli, monkeypatch, stage):
    estimate, prepare = Mock(), Mock()
    monkeypatch.setattr(workload_estimation, 'estimate_workload_tokens_from_config', estimate)
    monkeypatch.setattr(dispatch, 'prepare_recipe_data', prepare)
    path = ROOT / 'recipes' / stage / 'debug.yaml'
    if stage == 'dpo':
        with pytest.raises(SystemExit) as error:
            cli(PREPARE, '--recipe', path, '--estimate-token-target')
        assert error.value.code == 2
        estimate.assert_not_called()
    else:
        try:
            cli(PREPARE, '--recipe', path, '--estimate-token-target')
        except SystemExit as error:
            assert error.code == 0
        estimate.assert_called_once()
        assert estimate.call_args.kwargs['config'].training.stage == TrainingStage(stage)
    prepare.assert_not_called()

def test_train_preserves_runtime_options(cli, monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(trainer, 'Trainer', constructor)
    path = ROOT / 'recipes' / 'instruct' / 'debug.yaml'
    cli(TRAIN, '--recipe', path, '--checkpoint', 'run.pt', '--start-step', '4',
        '--reset-optimizers', '--reset-dataloaders', '--reset-validation-history',
        '--micro-batch-size', '3')
    constructor.assert_called_once()
    kwargs = constructor.call_args.kwargs
    assert kwargs['config'] == load_recipe(path).config
    args = kwargs['args']
    assert args.checkpoint == 'run.pt' and args.start_step == 4 and args.micro_batch_size == 3
    assert args.reset_optimizers and args.reset_dataloaders and args.reset_validation_history
    constructor.return_value.train.assert_called_once_with()

def test_invalid_micro_batch_rejected(cli, monkeypatch):
    constructor = Mock()
    monkeypatch.setattr(trainer, 'Trainer', constructor)
    with pytest.raises(SystemExit) as error:
        cli(TRAIN, '--recipe', ROOT / 'recipes' / 'dpo' / 'debug.yaml', '--micro-batch-size', '0')
    assert error.value.code == 2
    constructor.assert_not_called()
