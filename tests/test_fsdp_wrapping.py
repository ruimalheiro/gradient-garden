import pytest
import torch

from unittest.mock import Mock, call
from torch.distributed.fsdp import MixedPrecisionPolicy
from transformers import (
    AutoConfig,
    GPT2Config,
    LlamaConfig
)
from config import (
    DeviceType,
    GlobalConfig,
    HFModelConfig,
    ModelArchitecture,
    ModelConfig,
    MoEConfig,
    TrainingPrecision
)
from engine.distributed import prepare_model_for_fsdp
from engine.trainer import Trainer
from models.registry import build_model


def _make_model(monkeypatch, kind):
    config = ModelConfig(
        dim=16, n_layers=2, n_heads=2, n_kv_heads=1, multiple_of=8, max_seq_len=8,
    )
    if kind in ('llama', 'gpt2'):
        config.architecture = ModelArchitecture.HF_WRAPPER
        config.hf_config = HFModelConfig(model_name=f'tiny-{kind}', random_init=True)
        if kind == 'llama':
            # SmolLM2 uses the Llama decoder layout.
            hf_config = LlamaConfig(
                vocab_size=32, hidden_size=16, intermediate_size=32,
                num_hidden_layers=2, num_attention_heads=2, num_key_value_heads=1,
                max_position_embeddings=8, bos_token_id=0, eos_token_id=0,
            )
        else:
            hf_config = GPT2Config(
                vocab_size=32, n_embd=16, n_layer=2, n_head=2, n_positions=8,
                bos_token_id=0, eos_token_id=0,
            )
        # Use real Hugging Face models without downloading any weights or configs.
        monkeypatch.setattr(AutoConfig, 'from_pretrained', lambda *args, **kwargs: hf_config)
    else:
        config.architecture = ModelArchitecture(kind)
        if config.architecture == ModelArchitecture.TENDRIL_MOE:
            config.moe = MoEConfig(num_experts=2, expert_dim=16, top_k=1)

    with torch.random.fork_rng(devices=[]):
        return build_model(config=config, pad_token_id=0, vocab_size=32, ignore_index=-100)

@pytest.mark.parametrize(
    'kind,block_path',
    [
        ('tendril', 'layers'),
        ('tendril_moe', 'layers'),
        ('llama', 'inner.model.layers'),
        ('gpt2', 'inner.transformer.h'),
    ],
)
def test_fsdp_shards_each_decoder_block_then_the_root(monkeypatch, kind, block_path):
    model = _make_model(monkeypatch, kind)
    blocks = list(model.get_submodule(block_path))
    assert len(blocks) == 2
    policy = MixedPrecisionPolicy(param_dtype=torch.bfloat16, reduce_dtype=torch.float32)
    shard = Mock()
    monkeypatch.setenv('RANK', '0')
    monkeypatch.setattr('engine.distributed.fully_shard', shard)

    result = prepare_model_for_fsdp(model, ddp_local_rank=0, fsdp_precision=policy)

    assert result is model
    assert shard.call_args_list == [
        call(blocks[0], reshard_after_forward=True, mp_policy=policy),
        call(blocks[1], reshard_after_forward=True, mp_policy=policy),
        call(model, reshard_after_forward=False, mp_policy=policy),
    ]
    if kind in ('llama', 'gpt2'):
        # Registering the same ModuleList twice adds a second set of checkpoint keys.
        assert set(model.state_dict()) == {f'inner.{key}' for key in model.inner.state_dict()}

def test_fp32_fsdp_uses_full_precision_for_blocks_and_root(tmp_path, monkeypatch):
    for split in ('train', 'val'):
        (tmp_path / split).mkdir()
    config = GlobalConfig()
    config.paths.datasets.training_path = str(tmp_path)
    config.runtime.device_type = DeviceType.CUDA
    config.runtime.use_fsdp = True
    config.runtime.training_precision = TrainingPrecision.FP32
    trainer = Trainer(config, args=None)
    trainer.build_precision_context()
    model = _make_model(monkeypatch, 'tendril')
    shard = Mock()
    monkeypatch.setenv('RANK', '0')
    monkeypatch.setattr('engine.distributed.fully_shard', shard)

    prepare_model_for_fsdp(model, ddp_local_rank=0, fsdp_precision=trainer.precision_ctx.fsdp_mp)

    assert shard.call_count == len(model.layers) + 1
    for invocation in shard.call_args_list:
        # Omitting mp_policy uses PyTorch's default. Explicit None is invalid.
        policy = invocation.kwargs.get('mp_policy', MixedPrecisionPolicy())
        assert isinstance(policy, MixedPrecisionPolicy)
        assert policy.param_dtype in (None, torch.float32)
        assert policy.reduce_dtype in (None, torch.float32)

@pytest.mark.parametrize('case', ['missing', 'ambiguous'])
def test_hf_fsdp_requires_one_matching_block_list(monkeypatch, case):
    model = _make_model(monkeypatch, 'llama')
    decoder = model.inner.get_decoder()
    if case == 'missing':
        decoder.layers = torch.nn.ModuleList()
    else:
        # A second direct child can have the same length as the decoder stack.
        # Matching the configured depth alone cannot distinguish these lists.
        decoder.extra = torch.nn.ModuleList([torch.nn.Identity() for _ in range(model.n_layers)])

    shard = Mock()
    monkeypatch.setenv('RANK', '0')
    monkeypatch.setattr('engine.distributed.fully_shard', shard)

    with pytest.raises(ValueError):
        prepare_model_for_fsdp(model, ddp_local_rank=0, fsdp_precision=MixedPrecisionPolicy())
    shard.assert_not_called()
