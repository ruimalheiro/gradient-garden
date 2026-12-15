import math
import pytest
import torch
import torch.distributed as dist
import torch.nn.functional as F

from types import SimpleNamespace
from unittest.mock import patch
from datasets import Dataset
from config import GlobalConfig, TrainingStage
from engine.core import TrainerState
from engine.dataloaders.dataloader import init_data_loaders
from engine.trainer import Trainer
from tasks.factory import get_task


def _examples():
    # The first token identifies the row. The seven easy rows have one
    # target each. The last two, harder rows have two targets each.
    rows = []
    for row_id in range(1, 10):
        length = 1 if row_id <= 7 else 2
        chosen = [10] * length
        rejected = [11] * length
        rows.append({
            'input_ids': [row_id] + chosen,
            'labels': chosen + [-100],
            'chosen_input_ids': [row_id] + chosen,
            'chosen_labels': chosen + [-100],
            'rejected_input_ids': [row_id] + rejected,
            'rejected_labels': rejected + [-100],
        })
    return Dataset.from_list(rows)

class _ToyModel(torch.nn.Module):
    def __init__(self, *, reference=False):
        super().__init__()
        self.reference = reference
        self.calls = 0

    def forward(self, input_ids, labels=None, attention_mask=None):
        self.calls += 1
        # Only tokens 10 and 11 compete. The frozen reference is indifferent.
        logits = torch.full((*input_ids.shape, 12), -100.0)
        logits[:, :, 11] = 0.0
        logits[:, :, 10] = 0.0 if self.reference else torch.where(input_ids[:, :1] <= 7, 2.0, -2.0)
        loss = None
        if labels is not None:
            loss = F.cross_entropy(logits.transpose(1, 2), labels, ignore_index=-100)
        return {'logits': logits, 'loss': loss}

def _make_trainer(stage, rank, world_size, batch_size):
    trainer = Trainer.__new__(Trainer)
    trainer.config = GlobalConfig()
    trainer.config.training.stage = stage
    trainer.config.training.micro_batch_size = batch_size
    trainer.config.model.max_seq_len = 8
    trainer.config.validation.validation_steps = -1
    trainer.config.dpo.beta = 1.0
    trainer.trainer_state = TrainerState(best_val_loss=0.7)
    trainer.trainer_ctx = SimpleNamespace(
        distributed=SimpleNamespace(
            ddp=world_size > 1, ddp_world_size=world_size, ddp_rank=rank,
            is_master_process=rank == 0, use_fsdp=False,
        ),
        device=SimpleNamespace(device=torch.device('cpu'), device_type='cpu'),
        precision=SimpleNamespace(use_autocast=False, autocast_dtype=torch.float32),
    )
    trainer.distributed_ctx = trainer.trainer_ctx.distributed
    _, trainer.val_loader = init_data_loaders(
        batch_size=batch_size, sequence_length=trainer.config.model.max_seq_len, is_master_process=rank == 0,
        ddp_rank=rank, ddp_world_size=world_size, data_root='unused',
        training_stage=stage, number_of_cpu_processes=1, ignore_index=-100,
        pad_id=0, validation_only=True,
    )
    trainer.model = _ToyModel()
    trainer.task = get_task(stage).setup(trainer.config, trainer.trainer_ctx)
    trainer.task_assets = SimpleNamespace(reference_model=_ToyModel(reference=True))
    trainer.prepare_model_specific_metrics = lambda: None
    trainer.collect_model_specific_metrics = lambda: {}
    trainer.enable_model_specific_metrics = lambda: None
    trainer.disable_model_specific_metrics = lambda: None
    return trainer

def _validate(stage, world_size, batch_size):
    # Run ranks sequentially on CPU. Each SUM adds to the corresponding
    # reduction from earlier ranks. Only the last rank sees all contributions.
    totals = []
    calls = []
    for rank in range(world_size):
        trainer = _make_trainer(stage, rank, world_size, batch_size)
        metrics = {}
        trainer.log_step_metrics = lambda **kwargs: metrics.update(kwargs['aggregated_metrics'])
        index = 0

        def all_reduce(tensor, op=dist.ReduceOp.SUM):
            nonlocal index
            assert op == dist.ReduceOp.SUM
            if rank == 0:
                totals.append(torch.zeros_like(tensor))
            totals[index].add_(tensor)
            tensor.copy_(totals[index])
            index += 1

        with patch.object(dist, 'all_reduce', all_reduce):
            save_best = trainer.run_validation(pbar=None)
        calls.append((trainer.model.calls, trainer.task_assets.reference_model.calls, index))

    assert len(set(calls)) == 1, f'Unequal forward or reduction counts across ranks: {calls}'
    return trainer.trainer_state.last_val_loss, metrics, save_best

@pytest.mark.parametrize('stage', [TrainingStage.INSTRUCT, TrainingStage.DPO], ids=['sft', 'dpo'])
@pytest.mark.parametrize(
    'world_size,batch_size',
    [
        pytest.param(1, 2, id='single-rank'),
        pytest.param(3, 2, id='even-split-partial-batch'),
        pytest.param(8, 2, id='mixed-real-and-padding'),
        pytest.param(8, 1, id='padding-only-last-batch'),
        pytest.param(12, 2, id='more-ranks-than-examples'),
    ],
)
def test_full_validation_counts_each_example_once(monkeypatch, stage, world_size, batch_size):
    dataset = _examples()
    monkeypatch.setattr('datasets.load_from_disk', lambda path: dataset)
    loss, metrics, save_best = _validate(stage, world_size, batch_size)

    # Derive the expected loss directly from the nine original examples.
    easy = math.log1p(math.exp(-2))
    if stage == TrainingStage.INSTRUCT:
        # SFT averages over 7 easy and 4 hard supervised tokens.
        expected = (7 * easy + 4 * math.log1p(math.exp(2))) / 11
        assert metrics['Val CE Loss'] == pytest.approx(expected, abs=1e-6)
    else:
        # DPO averages over 9 pairs. Two tokens at -2 give a hard pair a margin of -4.
        expected = (7 * easy + 2 * math.log1p(math.exp(4))) / 9
        assert metrics['Accuracy'] == pytest.approx(7 / 9, abs=1e-6)

    assert loss == pytest.approx(expected, abs=1e-6)
    # Duplicating the first seven examples would falsely beat the previous best.
    assert not save_best
