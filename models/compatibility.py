from config import (
    GlobalConfig,
    ModelArchitecture,
    TokenizerPromptFormat
)

# (ARCHITECTURE, MODEL_PATH, TOKENIZER_PATH, PROMPT_CHAT_TEMPLATE)
SUPPORTED_COMBINATIONS = [
    (ModelArchitecture.TENDRIL, None, 'HuggingFaceTB/SmolLM2-360M', TokenizerPromptFormat.GRADIENT_GARDEN),
    (ModelArchitecture.TENDRIL, None, 'HuggingFaceTB/SmolLM2-360M', TokenizerPromptFormat.HF_CHAT_TEMPLATE),
    (ModelArchitecture.TENDRIL_MOE, None, 'HuggingFaceTB/SmolLM2-360M', TokenizerPromptFormat.GRADIENT_GARDEN),
    (ModelArchitecture.TENDRIL_MOE, None, 'HuggingFaceTB/SmolLM2-360M', TokenizerPromptFormat.HF_CHAT_TEMPLATE),
    (ModelArchitecture.HF_WRAPPER, 'HuggingFaceTB/SmolLM2-360M', 'HuggingFaceTB/SmolLM2-360M', TokenizerPromptFormat.GRADIENT_GARDEN),
    (ModelArchitecture.HF_WRAPPER, 'HuggingFaceTB/SmolLM2-360M', 'HuggingFaceTB/SmolLM2-360M', TokenizerPromptFormat.HF_CHAT_TEMPLATE),
    (ModelArchitecture.HF_WRAPPER, 'HuggingFaceTB/SmolLM2-360M-Instruct', 'HuggingFaceTB/SmolLM2-360M-Instruct', TokenizerPromptFormat.GRADIENT_GARDEN),
    (ModelArchitecture.HF_WRAPPER, 'HuggingFaceTB/SmolLM2-360M-Instruct', 'HuggingFaceTB/SmolLM2-360M-Instruct', TokenizerPromptFormat.HF_CHAT_TEMPLATE)
]

def validate_model_compatibility(*, config: GlobalConfig):
    architecture = config.model.architecture
    model_path = config.model.hf_config.model_name if architecture == ModelArchitecture.HF_WRAPPER else None
    tokenizer_path = config.tokenizer.checkpoint_path if config.tokenizer.huggingface_tokenizer else None
    prompt_chat_format = config.tokenizer.prompt_format

    if (architecture, model_path, tokenizer_path, prompt_chat_format) not in SUPPORTED_COMBINATIONS:
        raise ValueError(
            'Invalid (ARCHITECTURE, MODEL_PATH, TOKENIZER_PATH, PROMPT_CHAT_TEMPLATE) configuration. '
            f'Supported {SUPPORTED_COMBINATIONS} '
        )
