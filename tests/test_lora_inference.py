import pytest
import torch

from types import SimpleNamespace
from config import DeviceType, GlobalConfig, ModelArchitecture, ModelConfig, MoEConfig, TrainingPrecision, TrainingStage
from engine.checkpoints import load_checkpoint_for_inference
from engine.trainer import Trainer
from inference.runtime import prepare_runtime_for_inference
from models.adapters.lora import CustomLoRA


@pytest.mark.parametrize('architecture', [ModelArchitecture.TENDRIL, ModelArchitecture.TENDRIL_MOE])
@pytest.mark.parametrize('targets', [None, ['wq', 'wv']], ids=['default-targets', 'explicit-targets'])
def test_lora_checkpoint_reproduces_trainer_logits(tmp_path, monkeypatch, architecture, targets):
    for split in ('train', 'val'):
        (tmp_path / split).mkdir()
    config = GlobalConfig()
    config.paths.datasets.training_path = str(tmp_path)
    config.runtime.device_type = DeviceType.CPU
    config.runtime.training_precision = TrainingPrecision.FP32
    config.training.stage = TrainingStage.INSTRUCT
    config.model = ModelConfig(
        architecture=architecture, dim=16, n_layers=1, n_heads=2, n_kv_heads=1,
        multiple_of=8, max_seq_len=8,
        moe=MoEConfig(num_experts=2, expert_dim=16, top_k=1)
        if architecture == ModelArchitecture.TENDRIL_MOE else None,
    )
    config.lora.enabled = True
    config.lora.target_modules = targets
    config.lora.rank = 2
    config.lora.alpha = 4

    tokenizer = SimpleNamespace(pad_id=0, vocab_size=32)
    monkeypatch.setattr('inference.runtime.init_tokenizer', lambda **kwargs: tokenizer)
    trainer = Trainer(config, args=None)
    trainer.build_contexts()
    trainer.tokenizer = tokenizer
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(7)
        trainer.build_model()
        trainer.resolve_apply_lora()
        # A freshly initialized B is zero, so dropping the adapter could go unnoticed.
        with torch.no_grad():
            for module in trainer.model.modules():
                if isinstance(module, CustomLoRA):
                    module.B.normal_(std=0.1)

    trainer.build_optimizer_plan()
    trainer.build_optimizers()
    trainer.train_loader = trainer.val_loader = SimpleNamespace(state_dict=dict)
    trainer.wandb = SimpleNamespace(run_id=None)
    trainer.run_save_checkpoint(path=tmp_path, max_number_checkpoints=1, pbar=None)

    checkpoint = load_checkpoint_for_inference(tmp_path / 'model_0.pt')
    runtime = prepare_runtime_for_inference(
        checkpoint_data=checkpoint, dtype='fp32', device='cpu', use_torch_compile=False,
    )
    expected = {name for name, m in trainer.model.named_modules() if isinstance(m, CustomLoRA)}
    actual = {name for name, m in runtime.model.named_modules() if isinstance(m, CustomLoRA)}
    assert expected and actual == expected
    tokens = torch.tensor([[1, 5, 9, 2]])
    with torch.inference_mode():
        torch.testing.assert_close(runtime.model(tokens)['logits'], trainer.model.eval()(tokens)['logits'])
