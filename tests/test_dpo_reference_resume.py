import pytest
import torch

from types import SimpleNamespace
from datasets import Dataset
from config import DeviceType, GlobalConfig, ModelConfig, TrainingPrecision, TrainingStage
from engine.optim import Optimizers
from engine.trainer import Trainer
from dataclasses import replace


def make_trainer(root, *, stage, checkpoint=None, lora=False):
    config = GlobalConfig()
    config.paths.datasets.training_path = str(root)
    config.runtime.device_type = DeviceType.CPU
    config.runtime.training_precision = TrainingPrecision.FP32
    config.model = ModelConfig(dim=16, n_layers=1, n_heads=2, n_kv_heads=1, multiple_of=8, max_seq_len=8)
    config.training.stage = stage
    config.training.micro_batch_size = 1
    config.training.total_batch_size = 8
    config.lora.enabled = lora
    config.lora.dropout = 0.0
    args = SimpleNamespace(checkpoint=checkpoint, start_step=None, reset_optimizers=False,
                           reset_dataloaders=False, reset_validation_history=False)
    trainer = Trainer(config, args)
    trainer.build_contexts()
    trainer.tokenizer = SimpleNamespace(pad_id=0, eos_id=0, vocab_size=16)
    trainer.build_model()
    trainer.build_data_loaders()
    trainer.resolve_checkpoint()
    trainer.resolve_apply_lora()
    trainer.build_task()
    trainer.move_task_assets_to_device()
    trainer.optimizers = Optimizers(adamw=torch.optim.AdamW(trainer.model.parameters(), lr=0.05))
    trainer.resolve_optimizers_checkpoint()
    trainer.prepare_runtime()
    trainer.wandb = SimpleNamespace(run_id=None)
    return trainer

def update(trainer):
    trainer.model.train()
    trainer.optimizers.adamw.zero_grad()
    output = trainer.task.train_micro_step(trainer.model, trainer.train_loader.next_batch(), trainer.task_assets)
    output.loss.backward()
    trainer.optimizers.adamw.step()
    return output.loss.detach()

@pytest.fixture
def prepared(tmp_path):
    rows = {
        'input_ids': [[2, 3, 4]], 'labels': [[-100, 4, -100]],
        'chosen_input_ids': [[2, 3, 4]], 'chosen_labels': [[-100, 4, -100]],
        'rejected_input_ids': [[2, 3, 5]], 'rejected_labels': [[-100, 5, -100]],
    }
    for split in ('train', 'val'):
        Dataset.from_dict(rows).save_to_disk(str(tmp_path / split))
    return tmp_path

@pytest.mark.parametrize('lora', [False, True], ids=['dense', 'lora'])
def test_resumed_dpo_matches_uninterrupted_next_update(prepared, lora):
    sft = make_trainer(prepared, stage=TrainingStage.INSTRUCT)
    sft.run_save_checkpoint(path=prepared / 'sft', max_number_checkpoints=1, pbar=None)
    original = prepared / 'sft' / 'model_0.pt'
    live = make_trainer(prepared, stage=TrainingStage.DPO, checkpoint=original, lora=lora)
    update(live)
    live.run_save_checkpoint(path=prepared / 'dpo', max_number_checkpoints=1, pbar=None)
    saved = prepared / 'dpo' / 'model_0.pt'
    original.unlink()  # Resume using only the DPO checkpoint.
    resumed = make_trainer(prepared, stage=TrainingStage.DPO, checkpoint=saved, lora=lora)
    reference = resumed.task_assets.reference_model
    assert not reference.training and all(not p.requires_grad for p in reference.parameters())
    batch = live.val_loader.next_batch()
    for trainer in (live, resumed):
        trainer.model.eval()
    before = live.task.validation_step(live.model, batch, live.task_assets)
    after = resumed.task.validation_step(resumed.model, batch, resumed.task_assets)
    assert abs(before.metrics['Margin']) > 1e-5
    assert after.metrics['Margin'] == pytest.approx(before.metrics['Margin'])
    torch.testing.assert_close(update(resumed), update(live), rtol=0, atol=0)
    torch.testing.assert_close(resumed.model.state_dict(), live.model.state_dict(), rtol=0, atol=0)

@pytest.fixture
def dense_dpo_checkpoint(prepared):
    trainer = make_trainer(prepared, stage=TrainingStage.DPO)
    update(trainer)  # Move the policy away from its frozen reference.
    directory = prepared / 'dense_dpo'
    trainer.run_save_checkpoint(path=directory, max_number_checkpoints=1, pbar=None)
    return trainer, directory / 'model_0.pt'

def test_sft_can_start_from_trained_dpo_policy(prepared, dense_dpo_checkpoint):
    dpo, checkpoint = dense_dpo_checkpoint
    sft = make_trainer(prepared, stage=TrainingStage.INSTRUCT, checkpoint=checkpoint)

    torch.testing.assert_close(sft.model.state_dict(), dpo.model.state_dict(), rtol=0, atol=0)
    assert torch.isfinite(update(sft)).item()

def test_enabling_lora_on_dpo_resume_preserves_policy_and_reference(prepared, dense_dpo_checkpoint):
    dense, checkpoint = dense_dpo_checkpoint
    ids = torch.tensor([[2, 3, 4], [2, 3, 5]])

    with torch.no_grad():
        expected_policy = dense.model.eval()(ids)['logits']
        expected_reference = dense.task_assets.reference_model(ids)['logits']
    assert not torch.allclose(expected_policy, expected_reference)

    resumed = make_trainer(prepared, stage=TrainingStage.DPO, checkpoint=checkpoint, lora=True)
    assert any(name.endswith('.B') and p.requires_grad for name, p in resumed.model.named_parameters())

    reference = resumed.task_assets.reference_model
    assert not reference.training
    assert all(not p.requires_grad for p in reference.parameters())

    with torch.no_grad():
        torch.testing.assert_close(resumed.model.eval()(ids)['logits'], expected_policy)
        torch.testing.assert_close(reference(ids)['logits'], expected_reference)

    assert torch.isfinite(update(resumed)).item()
    with torch.no_grad():
        torch.testing.assert_close(reference(ids)['logits'], expected_reference)

def test_nonwriter_skips_reference_cpu_copy(prepared):
    trainer = make_trainer(prepared, stage=TrainingStage.DPO)
    trainer.distributed_ctx = replace(
        trainer.distributed_ctx, is_master_process=False, ddp_rank=1, ddp_world_size=2,
    )
    # A meta tensor has shape but no storage. Trying to copy it to CPU raises.
    trainer.task_assets.reference_model.to('meta')
    directory = prepared / 'nonwriter'

    trainer.run_save_checkpoint(path=directory, max_number_checkpoints=1, pbar=None)
    assert not (directory / 'model_0.pt').exists()

def test_resume_releases_reference_checkpoint_tensors(prepared, dense_dpo_checkpoint):
    dense, checkpoint = dense_dpo_checkpoint
    resumed = make_trainer(prepared, stage=TrainingStage.DPO, checkpoint=checkpoint)

    torch.testing.assert_close(
        resumed.task_assets.reference_model.state_dict(),
        dense.task_assets.reference_model.state_dict(),
        rtol=0,
        atol=0,
    )
    assert not getattr(resumed.checkpoint_data, 'reference_model_state', None), (
        'The reference is restored, but the trainer still holds the checkpoint copy.'
    )
