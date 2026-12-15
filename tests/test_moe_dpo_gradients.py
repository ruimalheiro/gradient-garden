import math
import pytest
import torch
import torch.nn.functional as F

from types import SimpleNamespace
from config import GlobalConfig, ModelArchitecture, ModelConfig, MoEConfig, TrainingStage
from models.registry import build_model
from tasks.factory import get_task


@pytest.fixture
def moe_dpo():
    config = GlobalConfig()
    config.training.stage = TrainingStage.DPO
    config.model = ModelConfig(
        architecture=ModelArchitecture.TENDRIL_MOE,
        dim=8, n_layers=1, n_heads=2, n_kv_heads=1,
        multiple_of=8, max_seq_len=8,
        moe=MoEConfig(num_experts=4, expert_dim=8, top_k=2),
    )
    ctx = SimpleNamespace(
        device=SimpleNamespace(device=torch.device('cpu'), device_type='cpu'),
        precision=SimpleNamespace(
            autocast_dtype=torch.float32, use_autocast=False, model_dtype=torch.float32,
        ),
        distributed=SimpleNamespace(ddp_rank=0),
    )
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        model = build_model(
            config=config.model, pad_token_id=0, vocab_size=16,
            ignore_index=config.tokenizer.ignore_index,
        )

    # Keep the sign of the first embedding coordinate through attention.
    # IDs 1-4 select experts 0 and 1. IDs 5-8 select experts 2 and 3.
    with torch.no_grad():
        block = model.layers[0]
        block.attention.wo.weight.zero_()
        model.tok_embeddings.weight[1:5, 0] = 0.05
        model.tok_embeddings.weight[5:9, 0] = -0.05
        router = block.feed_forward.router
        router.weight.zero_()
        router.weight[:, 0] = torch.tensor([0.2, 0.1, -0.1, -0.2])

    task = get_task(TrainingStage.DPO).setup(config, ctx)
    assets = task.build_assets(tokenizer=None, model=model)
    return model, task, assets

def _pair(start, ignore_index):
    def sequence(answer):
        inputs = torch.tensor([[start, start + 1, answer]])
        # Already shifted. Supervise the answer and EOS.
        labels = torch.tensor([[ignore_index, answer, 0]])
        return inputs, labels, torch.ones_like(inputs)

    return (*sequence(start + 2), *sequence(start + 3))

def test_dpo_inactive_experts_receive_zero_gradients_when_routing_changes(moe_dpo):
    model, task, assets = moe_dpo
    experts = model.layers[0].feed_forward.experts

    # Keep the set of parameters in backward stable for DDP as routing changes.
    for start, active in [(1, {0, 1}), (5, {2, 3}), (1, {0, 1})]:
        model.zero_grad(set_to_none=True)
        batch = _pair(start, task.config.tokenizer.ignore_index)
        output = task.train_micro_step(model, batch, assets)
        output.loss_for_backward.backward()

        for i, expert in enumerate(experts):
            for name, param in expert.named_parameters():
                assert param.grad is not None, f'Expert {i}.{name} missing from backward'
                if i not in active:
                    assert torch.count_nonzero(param.grad).item() == 0
            if i in active:
                assert expert.w1.weight.grad.norm().item() > 0

def test_dpo_preserves_preference_loss_and_router_gradient(moe_dpo):
    model, task, assets = moe_dpo
    ignore_index = task.config.tokenizer.ignore_index
    batch = _pair(1, ignore_index)
    router = model.layers[0].feed_forward.router.weight

    def sequence_log_prob(inputs, labels, mask):
        logits = model(inputs, attention_mask=mask)['logits']
        return -F.cross_entropy(
            logits.flatten(0, 1), labels.flatten(), ignore_index=ignore_index, reduction='sum',
        )

    # At initialization the policy and frozen reference are identical.
    # The DPO loss is log(2) and its derivative w.r.t. the policy margin is -beta/2.
    margin = sequence_log_prob(*batch[:3]) - sequence_log_prob(*batch[3:])
    margin_grad, = torch.autograd.grad(margin, router)
    expected_grad = -0.5 * task.config.dpo.beta * margin_grad
    assert expected_grad.norm().item() > 0

    output = task.train_micro_step(model, batch, assets)
    torch.testing.assert_close(output.loss_for_backward, torch.tensor(math.log(2.0)))
    output.loss_for_backward.backward()
    torch.testing.assert_close(router.grad, expected_grad, rtol=1e-5, atol=1e-8)
    assert all(p.grad is None for p in assets.reference_model.parameters())
