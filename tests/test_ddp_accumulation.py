import pytest
import torch
import torch.distributed as dist
import torch.multiprocessing as mp

from datetime import timedelta
from types import SimpleNamespace
from torch.distributed.algorithms.ddp_comm_hooks.default_hooks import allreduce_hook
from torch.nn.parallel import DistributedDataParallel as DDP
from engine.core import TrainerState
from engine.trainer import Trainer
from tasks.base import TaskStepOutput


def _train_micro_step(model, sample, assets):
    loss = model(sample.reshape(1, 1)).sum()
    return TaskStepOutput(loss=loss, loss_for_backward=loss,
                          n_valid=torch.tensor(1), tokens_processed=1)

def _make_trainer(model, start_step, accum_steps, *, ddp, world_size, use_fsdp=False):
    trainer = object.__new__(Trainer)
    trainer.model = model
    trainer.trainer_state = TrainerState(start_step=start_step, current_step=start_step)
    trainer.trainer_ctx = SimpleNamespace(
        distributed=SimpleNamespace(ddp=ddp, ddp_world_size=world_size,
                                    ddp_local_rank=0, use_fsdp=use_fsdp),
        device=SimpleNamespace(device=torch.device('cpu'), device_type='cpu'),
        precision=SimpleNamespace(scaler=None), grad_accum_steps=accum_steps,
    )
    trainer.task = SimpleNamespace(train_micro_step=_train_micro_step)
    trainer.task_assets = None
    # With SGD and lr=1, the expected weight is the previous weight minus the gradient.
    trainer.optimizers = SimpleNamespace(adamw=torch.optim.SGD(model.parameters(), lr=1), muon=None)
    trainer.update_optimizers_lr = lambda: None
    trainer.log_step_metrics = lambda **kwargs: None
    return trainer

def _check_rank(rank, rendezvous, start_step, accum_steps, compile_model):
    torch.set_num_threads(1)
    dist.init_process_group('gloo', init_method=rendezvous, rank=rank, world_size=2,
                            timeout=timedelta(minutes=2))
    try:
        layer = torch.nn.Linear(1, 1, bias=False)
        with torch.no_grad():
            layer.weight.fill_(1.0)
        model = DDP(layer, static_graph=True, gradient_as_bucket_view=True)
        if compile_model:
            model.compile()
        trainer = _make_trainer(model, start_step, accum_steps, ddp=True, world_size=2)

        microstep = 0
        syncs = []

        def record_reduction(state, bucket):
            syncs.append(microstep)
            return allreduce_hook(state, bucket)

        model.register_comm_hook(dist.group.WORLD, record_reduction)

        samples = torch.tensor([[0.25, 0.0, 0.5], [0.75, 0.25, -1.0]])[:, :accum_steps]
        expected_weight = 1.0
        for offset in range(2):
            microstep = 0
            syncs.clear()
            batch = samples if offset == 0 else -samples
            trainer.trainer_state.current_step = start_step + offset
            local_samples = iter(batch[rank])

            def next_batch():
                nonlocal microstep
                microstep += 1
                return next(local_samples)

            trainer.train_loader = SimpleNamespace(next_batch=next_batch)
            trainer.run_train(pbar=None)

            # For loss w*x the global mean gradient is mean(x), below the clip threshold.
            expected_weight -= batch.mean().item()
            actual_weight = layer.weight.item()
            assert actual_weight == pytest.approx(expected_weight, abs=1e-6), (
                f'rank {rank}, step {start_step + offset}: weight {actual_weight}, expected {expected_weight}'
            )
            # This one-parameter model has exactly one gradient bucket.
            expected_syncs = [1, accum_steps] if offset == 0 and accum_steps > 1 else [accum_steps]
            assert syncs == expected_syncs, (
                f'rank {rank}, step {start_step + offset}: synced on {syncs}, expected {expected_syncs}'
            )
    finally:
        dist.destroy_process_group()

@pytest.mark.skipif(not dist.is_available() or not dist.is_gloo_available(), reason='requires Gloo')
@pytest.mark.parametrize(
    'start_step,accum_steps,compile_model',
    [(0, 3, False), (17, 3, False), (17, 1, False), (0, 3, True)],
    ids=['fresh', 'resumed', 'one-microstep', 'compiled'],
)
def test_ddp_accumulation(tmp_path, monkeypatch, start_step, accum_steps, compile_model):
    monkeypatch.setenv('CUDA_VISIBLE_DEVICES', '')
    rendezvous = (tmp_path / 'rendezvous').as_uri()
    mp.spawn(_check_rank, args=(rendezvous, start_step, accum_steps, compile_model), nprocs=2)

@pytest.mark.parametrize('ddp,use_fsdp', [(False, False), (True, True)], ids=['single', 'fsdp-guard'])
def test_other_modes_skip_ddp_no_sync(monkeypatch, ddp, use_fsdp):
    # A plain module deliberately has no DDP no_sync method. World-size-one sums are identities.
    monkeypatch.setattr(torch.cuda, 'is_available', lambda: False)
    monkeypatch.setattr(dist, 'all_reduce', lambda tensor, op: None)
    layer = torch.nn.Linear(1, 1, bias=False)
    trainer = _make_trainer(layer, 0, 2, ddp=ddp, world_size=1, use_fsdp=use_fsdp)
    trainer.trainer_state.current_step = 1
    trainer.train_loader = SimpleNamespace(next_batch=iter(torch.tensor([0.25, 0.5])).__next__)
    expected_weight = layer.weight.item() - 0.375
    trainer.run_train(pbar=None)
    assert layer.weight.item() == pytest.approx(expected_weight, abs=1e-6)
