from config import (
    GlobalConfig,
    ModelArchitecture,
    TokenizerPromptFormat
)
from models.registry import MODEL_REGISTRY


def validate_model_compatibility(*, config: GlobalConfig):
    model_cls = MODEL_REGISTRY.get(config.model.architecture)

    if model_cls is None:
        raise ValueError(f'Unsupported architecture: {config.model.architecture}')

    hf_config = config.model.hf_config
    model_name = hf_config.model_name if hf_config else None

    supported = model_cls.get_supported_tokenizers(model_name)
    tokenizer = config.tokenizer

    if not tokenizer.huggingface_tokenizer or tokenizer.checkpoint_path not in supported:
        raise ValueError(f'Unsupported tokenizer: {tokenizer.checkpoint_path}. Supported tokenizers: {supported}')
