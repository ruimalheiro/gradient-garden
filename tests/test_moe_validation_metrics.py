import pytest
import torch

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from config import GlobalConfig, ModelArchitecture, ModelConfig, MoEConfig, TrainingStage
from engine.core import TrainerState
from engine.trainer import Trainer
from inference.kv_cache import KVCache
from models.registry import build_model
from tasks.factory import get_task


@pytest.fixture
def moe_model():
    config = ModelConfig(
        architecture=ModelArchitecture.TENDRIL_MOE,
        dim=16, n_layers=2, n_heads=2, n_kv_heads=1,
        multiple_of=8, max_seq_len=8,
        moe=MoEConfig(num_experts=4, expert_dim=16, top_k=2),
    )
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        return build_model(
            config=config, pad_token_id=0, vocab_size=16, ignore_index=-100,
        ).eval()

def _check_stats(actual, expected, num_tokens):
    assert len(actual) == len(expected) == 2
    for layer, reference in zip(actual, expected):
        assert layer.acc_tokens.item() == num_tokens
        torch.testing.assert_close(layer.acc_top1_counts, reference.acc_top1_counts)
        torch.testing.assert_close(layer.acc_topk_counts, reference.acc_topk_counts)
        torch.testing.assert_close(layer.acc_p_sum, reference.acc_p_sum)

@torch.no_grad()
def test_packed_pretraining_counts_every_token_including_eos(moe_model):
    inputs = torch.tensor([[3, 7, 0, 5, 11]])
    labels = torch.tensor([[7, 0, 5, 11, 9]])
    moe_model.prepare_metrics()
    moe_model(inputs, labels=labels)
    stats = moe_model.collect_metrics().moe
    assert len(stats) == 2
    for layer in stats:
        assert layer.acc_tokens.item() == 5
        assert layer.acc_top1_counts.sum().item() == 5
        assert layer.acc_topk_counts.sum().item() == 10
        assert layer.acc_p_sum.sum().item() == pytest.approx(5.0)

@pytest.mark.parametrize('with_labels', [True, False], ids=['sft', 'dpo'])
@torch.no_grad()
def test_routing_stats_match_unpadded_sequences(moe_model, with_labels):
    # ID 0 can be BOS, EOS or padding. Only the attention mask distinguishes them.
    inputs = torch.tensor([[0, 3, 7, 0, 0], [0, 4, 8, 9, 0]])
    mask = torch.tensor([[1, 1, 1, 1, 0], [1, 1, 1, 1, 1]])
    labels = torch.tensor([[-100, 7, 0, -100, -100], [-100, 8, 9, 0, -100]]) if with_labels else None

    # Count every real input, including prompt tokens ignored by the SFT loss.
    moe_model.prepare_metrics()
    moe_model(inputs[:1, :4])
    moe_model(inputs[1:])
    # collect_metrics returns live buffers. Snapshot them before the next reset.
    expected = deepcopy(moe_model.collect_metrics().moe)

    moe_model.prepare_metrics()
    moe_model(inputs, attention_mask=mask, labels=labels)
    _check_stats(moe_model.collect_metrics().moe, expected, num_tokens=9)

@torch.no_grad()
def test_collecting_stats_preserves_logits_and_losses(moe_model):
    inputs = torch.tensor([[0, 3, 7, 0, 0]])
    mask = torch.tensor([[1, 1, 1, 1, 0]])
    labels = torch.tensor([[-100, 7, 0, -100, -100]])
    expected = moe_model(inputs, attention_mask=mask, labels=labels)
    moe_model.prepare_metrics()
    actual = moe_model(inputs, attention_mask=mask, labels=labels)
    for key in ('logits', 'loss', 'aux_loss'):
        torch.testing.assert_close(actual[key], expected[key])

@pytest.mark.parametrize('stage', [TrainingStage.INSTRUCT, TrainingStage.DPO], ids=['sft', 'dpo'])
def test_duplicate_batch_runs_forward_without_changing_routing_stats(moe_model, stage, monkeypatch):
    # Simulate one rank crossing an epoch boundary. All sequences are unpadded.
    def sequence(prompt, answer):
        inputs = torch.tensor([[0, prompt, answer, 0]])
        labels = torch.tensor([[-100, answer, 0, -100]])
        return inputs, labels, torch.ones_like(inputs)

    def batch(prompt):
        chosen = sequence(prompt, 7)
        return chosen + sequence(prompt, 8) if stage == TrainingStage.DPO else chosen

    trainer = Trainer.__new__(Trainer)
    trainer.config = GlobalConfig()
    trainer.config.model = moe_model.config
    trainer.config.training.stage = stage
    trainer.model = moe_model
    trainer.distributed_ctx = SimpleNamespace(
        ddp=True, ddp_rank=1, ddp_world_size=2, is_master_process=False, use_fsdp=False,
    )
    trainer.trainer_ctx = SimpleNamespace(
        distributed=trainer.distributed_ctx,
        device=SimpleNamespace(device=torch.device('cpu'), device_type='cpu'),
        precision=SimpleNamespace(autocast_dtype=torch.float32, use_autocast=False),
    )
    trainer.task = get_task(stage).setup(trainer.config, trainer.trainer_ctx)
    trainer.task_assets = SimpleNamespace(reference_model=deepcopy(moe_model))
    monkeypatch.setattr(torch.distributed, 'all_reduce', lambda tensor, op: None)
    # Inspect the per-layer counters before they are reduced to summary metrics.
    trainer.collect_model_specific_metrics = moe_model.collect_metrics
    trainer.log_step_metrics = Mock()

    def validate(batches):
        trainer.trainer_state = TrainerState()
        trainer.config.validation.validation_steps = len(batches)
        trainer.val_loader = SimpleNamespace(next_validation_batch=iter(batches).__next__)
        calls = []
        with moe_model.register_forward_hook(lambda *args: calls.append(1)):
            trainer.run_validation(pbar=None)
        stats = trainer.log_step_metrics.call_args.kwargs['model_specific_metrics'].moe
        return deepcopy(stats), len(calls)

    first, duplicate, last = batch(3), batch(4), batch(5)
    expected, _ = validate([(first, True), (last, True)])
    actual, forwards = validate([(first, True), (duplicate, False), (last, True)])
    # DPO runs the policy on both chosen and rejected sequences.
    per_batch = 2 if stage == TrainingStage.DPO else 1
    assert forwards == 3 * per_batch
    _check_stats(actual, expected, num_tokens=8 * per_batch)

@torch.no_grad()
def test_fully_masked_batch_preserves_routing_stats(moe_model):
    inputs = torch.tensor([[3, 7]])
    padding = torch.zeros_like(inputs)

    moe_model.prepare_metrics()
    moe_model(inputs)
    expected = deepcopy(moe_model.collect_metrics().moe)

    # A batch with no valid tokens must leave all previously collected stats intact.
    moe_model.prepare_metrics()
    moe_model(inputs)
    moe_model(padding, attention_mask=torch.zeros_like(padding))
    actual = moe_model.collect_metrics().moe

    for layer in actual:
        assert torch.isfinite(layer.acc_p_sum).all()
    _check_stats(actual, expected, num_tokens=2)

@torch.no_grad()
def test_cached_decoding_counts_only_new_valid_tokens(moe_model):
    # Both prompts have two tokens. Only the first sequence continues.
    inputs = torch.tensor([[3, 7, 9], [4, 8, 0]])
    mask = torch.tensor([[1, 1, 1], [1, 1, 0]])

    moe_model.prepare_metrics()
    moe_model(inputs[:1])
    moe_model(inputs[1:, :2])
    expected = deepcopy(moe_model.collect_metrics().moe)

    config = moe_model.config
    cache = KVCache(
        num_layers=config.n_layers,
        batch_size=inputs.size(0),
        max_seq_len=inputs.size(1),
        n_kv_heads=config.n_kv_heads or config.n_heads,
        head_dim=config.dim // config.n_heads,
        device=inputs.device,
        dtype=moe_model.tok_embeddings.weight.dtype,
    )

    moe_model.prepare_metrics()
    moe_model(inputs[:, :2], attention_mask=mask[:, :2], kv_cache=cache)
    # Attention sees the entire prefix. The router processes only the new column.
    moe_model(inputs[:, 2:], attention_mask=mask, start_position=2, kv_cache=cache)
    _check_stats(moe_model.collect_metrics().moe, expected, num_tokens=5)
