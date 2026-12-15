import pytest
import torch
import torch.nn.functional as F

from torch import nn
from models.adapters.lora import CustomLoRA


@pytest.fixture
def base_layer():
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        layer = nn.Linear(3, 2)
        with torch.no_grad():
            layer.weight.copy_(torch.tensor([[1., 0., 0.], [0., 1., 0.]]))
            layer.bias.copy_(torch.tensor([0.5, -0.5]))
        yield layer

def test_fresh_adapter_preserves_base_output_in_training(base_layer):
    layer = CustomLoRA(base_layer, rank=2, alpha=3, dropout=0.05).train()
    x = torch.tensor([[1., 2., 3.], [4., 5., 6.]])

    # B starts at zero, so no dropout mask should affect the initial output.
    assert torch.count_nonzero(layer.B).item() == 0
    output = layer(x)
    torch.testing.assert_close(output, base_layer(x))

    # A zero initial update must still let B learn on the first backward pass.
    output.sum().backward()
    assert layer.B.grad is not None
    assert layer.B.grad.norm().item() > 0
    assert layer.weight.grad is None
    assert layer.bias.grad is None

def test_full_adapter_dropout_preserves_base_output_and_input_gradient(base_layer):
    layer = CustomLoRA(base_layer, rank=2, alpha=3, dropout=1.0).train()
    with torch.no_grad():
        layer.A.fill_(1.0)
        layer.B.fill_(1.0)
    x = torch.tensor([[1., 2., 3.]], requires_grad=True)

    # At p=1 the whole adapter contribution vanishes. The base still passes
    # gradients to earlier trainable layers even though its weights are frozen.
    output = layer(x)
    expected = base_layer(x)
    torch.testing.assert_close(output, expected)
    actual_grad, = torch.autograd.grad(output.sum(), x)
    expected_grad, = torch.autograd.grad(expected.sum(), x)
    torch.testing.assert_close(actual_grad, expected_grad)

@pytest.mark.parametrize(
    'training,dropout',
    [(True, 0.5), (True, 0.0), (False, 0.5)],
    ids=['train-with-dropout', 'train-no-dropout', 'eval'],
)
def test_dropout_only_affects_the_low_rank_update(base_layer, training, dropout):
    layer = CustomLoRA(base_layer, rank=2, alpha=3, dropout=dropout)
    layer.train(training)
    with torch.no_grad():
        layer.A.copy_(torch.tensor([[1., 0., 2.], [0., 1., -1.]]))
        layer.B.copy_(torch.tensor([[2., 1.], [1., -1.]]))
    x = torch.arange(1, 13, dtype=torch.float32).reshape(2, 2, 3)

    # Replay the same dropout mask for the expected and actual computations.
    with torch.random.fork_rng(devices=[]):
        dropped = F.dropout(x, p=dropout, training=training)
    expected = base_layer(x) + (3 / 2) * F.linear(dropped, layer.B @ layer.A)
    torch.testing.assert_close(layer(x), expected)
