import numpy as np
import pytest
import torch

from copy import deepcopy
from types import SimpleNamespace
from config import DeviceType, GlobalConfig, ModelConfig, TrainingPrecision
from engine.optim import Optimizers
from engine.trainer import Trainer
from recipes.config import load_recipe


def _make_trainer(tmp_path, monkeypatch, precision, checkpoint=None, config=None):
    for split in ('train', 'val'):
        directory = tmp_path / split
        if not directory.exists():
            directory.mkdir()
            np.save(directory / 'data_0.npy', np.arange(32, dtype=np.uint16) % 16)
    if config is None:
        config = GlobalConfig()
    config.paths.datasets.training_path = str(tmp_path)
    config.runtime.device_type = DeviceType.CPU
    config.runtime.training_precision = precision
    config.model = ModelConfig(
        dim=16, n_layers=1, n_heads=2, n_kv_heads=1, multiple_of=8, max_seq_len=4,
    )
    config.training.micro_batch_size = 1
    config.training.total_batch_size = 4
    args = SimpleNamespace(
        checkpoint=checkpoint, start_step=None, reset_optimizers=False,
        reset_dataloaders=False, reset_validation_history=False,
    )
    trainer = Trainer(config, args=args)
    trainer.build_contexts()
    if precision == TrainingPrecision.FP16:
        # Make the first clean step safe. The test injects overflow on the second.
        scaler = trainer.precision_ctx.scaler
        scaler.load_state_dict({**scaler.state_dict(), 'scale': 8.0})
    trainer.tokenizer = SimpleNamespace(pad_id=0, eos_id=0, vocab_size=16)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        trainer.build_model()
    trainer.build_data_loaders()
    trainer.build_task()
    trainer.optimizers = Optimizers(adamw=torch.optim.AdamW(trainer.model.parameters()))
    trainer.wandb = SimpleNamespace(run_id=None)
    trainer.resolve_checkpoint()
    trainer.resolve_optimizers_checkpoint()
    trainer.prepare_runtime()
    monkeypatch.setattr(trainer, 'log_step_metrics', lambda **kwargs: None)
    return trainer

def _run_with_bad_gradient(trainer, value):
    def corrupt_one_gradient(grad):
        grad = grad.clone()
        grad[1, 0] = value
        return grad

    with trainer.model.get_input_embeddings().weight.register_hook(corrupt_one_gradient):
        trainer.run_train(pbar=None)

@pytest.mark.parametrize(
    ('precision', 'bad_gradient'),
    [
        pytest.param(TrainingPrecision.BF16, float('nan'), id='bf16-nan'),
        pytest.param(TrainingPrecision.BF16, float('inf'), id='bf16-inf'),
        pytest.param(TrainingPrecision.FP16, float('inf'), id='fp16-scaler-overflow'),
    ],
)
def test_bad_gradient_skips_one_update_and_training_continues(tmp_path, monkeypatch, precision, bad_gradient):
    trainer = _make_trainer(tmp_path, monkeypatch, precision)
    optimizer = trainer.optimizers.adamw
    weight = trainer.model.get_input_embeddings().weight

    # Start with a successful update, so there are real AdamW moments to protect.
    trainer.run_train(pbar=None)
    assert optimizer.state[weight]['step'].item() == 1
    weights_before = deepcopy(trainer.model.state_dict())
    moments_before = deepcopy(optimizer.state_dict()['state'])
    trainer.trainer_state.current_step += 1

    scaler = trainer.precision_ctx.scaler
    if scaler is not None:
        scale_before = scaler.get_scale()
    _run_with_bad_gradient(trainer, bad_gradient)
    assert not trainer.trainer_state.should_stop
    if scaler is not None:
        assert scaler.get_scale() < scale_before

    torch.testing.assert_close(trainer.model.state_dict(), weights_before, rtol=0, atol=0)
    torch.testing.assert_close(optimizer.state_dict()['state'], moments_before, rtol=0, atol=0)

    trainer.trainer_state.current_step += 1
    weight_before_recovery = weight.detach().clone()
    trainer.run_train(pbar=None)
    assert optimizer.state[weight]['step'].item() == 2
    assert torch.isfinite(weight).all()
    assert not torch.equal(weight, weight_before_recovery)

@pytest.mark.parametrize('resume', [False, True], ids=['uninterrupted', 'after-resume'])
def test_three_consecutive_bad_bf16_updates_request_clean_stop(tmp_path, monkeypatch, resume):
    trainer = _make_trainer(tmp_path, monkeypatch, TrainingPrecision.BF16)
    assert trainer.config.training.stop_after_consecutive_nonfinite_updates == 3
    # Each pair is the injected gradient (None for a healthy batch) and the expected streak.
    attempts = [
        (float('nan'), 1),
        (float('inf'), 2),
        (None, 0),
        (float('nan'), 1),
        (float('inf'), 2),
    ]
    for step, (bad_gradient, expected_streak) in enumerate(attempts):
        trainer.trainer_state.current_step = step
        if bad_gradient is None:
            trainer.run_train(pbar=None)
        else:
            _run_with_bad_gradient(trainer, bad_gradient)
        assert trainer.trainer_state.consecutive_nonfinite_updates == expected_streak
        assert not trainer.trainer_state.should_stop
    weight = trainer.model.get_input_embeddings().weight
    assert trainer.optimizers.adamw.state[weight]['step'].item() == 1
    if resume:
        trainer.run_save_checkpoint(path=tmp_path, max_number_checkpoints=1, pbar=None)
        trainer = _make_trainer(
            tmp_path, monkeypatch, TrainingPrecision.BF16, checkpoint=tmp_path / 'model_4.pt',
        )
    else:
        trainer.trainer_state.current_step += 1

    assert trainer.trainer_state.consecutive_nonfinite_updates == 2
    weights_before = deepcopy(trainer.model.state_dict())
    moments_before = deepcopy(trainer.optimizers.adamw.state_dict()['state'])
    _run_with_bad_gradient(trainer, float('inf'))
    assert trainer.trainer_state.consecutive_nonfinite_updates == 3
    assert trainer.trainer_state.should_stop
    torch.testing.assert_close(trainer.model.state_dict(), weights_before, rtol=0, atol=0)
    torch.testing.assert_close(trainer.optimizers.adamw.state_dict()['state'], moments_before, rtol=0, atol=0)

def test_recipe_can_stop_on_first_bad_update(tmp_path, monkeypatch):
    path = tmp_path / 'preflight.yaml'
    path.write_text('config:\n  training:\n    stop_after_consecutive_nonfinite_updates: 1\n')
    trainer = _make_trainer(tmp_path, monkeypatch, TrainingPrecision.BF16, config=load_recipe(path).config)
    _run_with_bad_gradient(trainer, float('inf'))
    assert trainer.trainer_state.should_stop
    assert not trainer.optimizers.adamw.state
