import copy
import pytest
import torch

from types import SimpleNamespace
from config import GlobalConfig, ModelArchitecture, ModelConfig, MoEConfig, TrainingStage
from engine.trainer import Trainer


@pytest.mark.parametrize(
    ('architecture', 'moe'),
    [
        pytest.param(ModelArchitecture.TENDRIL, None, id='dense'),
        pytest.param(
            ModelArchitecture.TENDRIL_MOE,
            MoEConfig(num_experts=2, expert_dim=16, top_k=1),
            id='moe',
        ),
    ],
)
@pytest.mark.parametrize('tied', [True, False], ids=['tied', 'untied'])
def test_packed_eos_receives_its_input_embedding_gradient(architecture, moe, tied):
    # The recipe trains Tendril with the SmolLM2 tokenizer, whose PAD and EOS IDs are both 0.
    # The 0 in the packed input below is the EOS appended between two documents.
    config = GlobalConfig()
    config.training.stage = TrainingStage.PRETRAINING
    config.model = ModelConfig(
        architecture=architecture, moe=moe,
        dim=16, n_layers=1, n_heads=2, n_kv_heads=1,
        multiple_of=8, max_seq_len=8, tied_embeddings=tied,
    )
    trainer = Trainer.__new__(Trainer)
    trainer.config = config
    trainer.tokenizer = SimpleNamespace(pad_id=0, eos_id=0, bos_id=0, vocab_size=16)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        trainer.build_model()

    model = trainer.model
    reference = copy.deepcopy(model)
    reference.get_input_embeddings().padding_idx = None
    inputs = torch.tensor([[3, 7, 0, 5, 11]])
    labels = torch.tensor([[7, 0, 5, 11, 9]])

    actual = model(inputs, labels=labels)
    expected = reference(inputs, labels=labels)
    torch.testing.assert_close(actual['logits'], expected['logits'])
    actual['loss'].backward()
    expected['loss'].backward()
    torch.testing.assert_close(
        model.get_input_embeddings().weight.grad[0],
        reference.get_input_embeddings().weight.grad[0],
    )
