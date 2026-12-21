import pytest
import torch
import torch.nn.functional as F

from transformers import AutoConfig, LlamaConfig
from config import HFModelConfig, ModelArchitecture, ModelConfig, MoEConfig
from models.registry import build_model
from tasks.dpo_utils import dpo_log_probs


@pytest.fixture(params=list(ModelArchitecture), ids=lambda arch: arch.value)
def make_model(request, monkeypatch):
    architecture = request.param
    config = ModelConfig(
        architecture=architecture, dim=16, n_layers=1, n_heads=2,
        n_kv_heads=1, multiple_of=8, max_seq_len=8,
        hf_config=HFModelConfig(
            model_name='tiny-llama',
            random_init=True
        ) if architecture == ModelArchitecture.HF_WRAPPER else None,
    )
    if architecture == ModelArchitecture.TENDRIL_MOE:
        config.moe = MoEConfig(num_experts=2, expert_dim=16, top_k=1)
    elif architecture == ModelArchitecture.HF_WRAPPER:
        # Keep the actual Hugging Face forward and loss. Only stub the config download.
        tiny = LlamaConfig(
            vocab_size=16, hidden_size=16, intermediate_size=32,
            num_hidden_layers=1, num_attention_heads=2, num_key_value_heads=1,
            max_position_embeddings=8, bos_token_id=0, eos_token_id=0, use_cache=False,
        )
        monkeypatch.setattr(AutoConfig, 'from_pretrained', lambda *args, **kwargs: tiny)
        config.hf_config = HFModelConfig(model_name='tiny-llama', random_init=True)

    def make(ignore_index=-100):
        with torch.random.fork_rng(devices=[]):
            torch.manual_seed(42)
            return build_model(
                config=config, pad_token_id=0, vocab_size=16, ignore_index=ignore_index,
            ).eval()

    return make

def test_pretraining_scores_the_last_target_of_each_row(make_model):
    model = make_model()
    # A nine-token stream produces two rows of four next-token predictions.
    # The last target in each row comes from beyond that row's input.
    tokens = torch.tensor([
        [1, 2, 3, 4, 5],
        [5, 6, 7, 8, 9],
    ])

    inputs = tokens[:, :-1]
    labels = tokens[:, 1:]

    assert not labels.is_contiguous()
    output = model(inputs, labels=labels)
    logits = output['logits']
    expected = F.cross_entropy(logits.detach().flatten(0, 1), labels.flatten())

    grad, = torch.autograd.grad(output['loss'], logits)
    assert (grad[:, -1].abs().sum(dim=-1) > 0).all(), 'Missing gradient at a final prediction'
    torch.testing.assert_close(output['loss'], expected)

@torch.no_grad()
def test_packed_eos_is_visible_without_an_attention_mask(make_model):
    model = make_model()
    # Token 0 is a real document boundary here. The whole row is packed.
    inputs = torch.tensor([[3, 7, 0, 5, 11]])
    labels = torch.tensor([[7, 0, 5, 11, 9]])
    packed = model(inputs, labels=labels)
    explicit = model(inputs, labels=labels, attention_mask=torch.ones_like(inputs))
    torch.testing.assert_close(packed['logits'][:, 3:], explicit['logits'][:, 3:])

@torch.no_grad()
def test_explicit_attention_mask_is_respected(make_model):
    model = make_model()
    # Changing a masked prefix must leave subsequent predictions unchanged.
    inputs = torch.tensor([[0, 3, 4, 5], [9, 3, 4, 5]])
    mask = torch.tensor([[0, 1, 1, 1], [0, 1, 1, 1]])
    logits = model(inputs, attention_mask=mask)['logits']
    torch.testing.assert_close(logits[0, 1:], logits[1, 1:])

@pytest.mark.parametrize('ignore_index', [-100, -1], ids=['default', 'custom'])
def test_sft_scores_only_the_answer_and_eos(make_model, ignore_index):
    model = make_model(ignore_index=ignore_index)
    # The first 0 is EOS. The second 0 pads the sequence.
    inputs = torch.tensor([[3, 4, 7, 0, 0]])
    labels = torch.tensor([[ignore_index, 7, 0, ignore_index, ignore_index]])
    mask = torch.tensor([[1, 1, 1, 1, 0]])
    output = model(inputs, labels=labels, attention_mask=mask)

    expected = F.cross_entropy(output['logits'][0, 1:3].detach(), torch.tensor([7, 0]))
    torch.testing.assert_close(output['loss'], expected)
    grad, = torch.autograd.grad(output['loss'], output['logits'])
    assert torch.equal(grad.abs().sum(dim=-1) > 0, labels != ignore_index)

@torch.no_grad()
def test_dpo_uses_logits_without_requesting_a_model_loss(make_model):
    model = make_model()
    inputs = torch.tensor([[3, 4, 7, 0, 0], [3, 4, 8, 9, 0]])
    labels = torch.tensor([[-100, 7, 0, -100, -100], [-100, 8, 9, 0, -100]])
    mask = torch.tensor([[1, 1, 1, 1, 0], [1, 1, 1, 1, 1]])
    output = model(inputs, attention_mask=mask)
    assert output['loss'] is None

    logp = output['logits'].log_softmax(dim=-1)
    expected = torch.stack([
        logp[0, 1, 7] + logp[0, 2, 0],
        logp[1, 1, 8] + logp[1, 2, 9] + logp[1, 3, 0],
    ])
    actual = dpo_log_probs(model, inputs, labels, mask, ignore_index=-100)
    torch.testing.assert_close(actual, expected)
