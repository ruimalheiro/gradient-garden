import torch.nn as nn

from abc import ABC, abstractmethod
from metrics.model_specific import ModelMetrics
from config import ModelConfig


class BaseModel(nn.Module, ABC):
    def __init__(self, *, config, pad_token_id: int, vocab_size: int, ignore_index: int):
        super().__init__()
        self.config = config
        self.pad_token_id = pad_token_id
        self.vocab_size = vocab_size
        self.ignore_index = ignore_index

    @classmethod
    @abstractmethod
    def validate_config(cls, config: ModelConfig):
        ...

    @classmethod
    def supported_lora_target_modules(cls) -> set[str]:
        return set()

    @abstractmethod
    def get_input_embeddings(self):
        ...

    @abstractmethod
    def get_output_embeddings(self):
        ...

    @abstractmethod
    def get_transformer_blocks(self):
        ...

    @classmethod
    @abstractmethod
    def get_supported_tokenizers(cls, model_name: str | None = None) -> set[str]:
        ...

    def get_total_parameters_count(self) -> int:
        return sum(p.numel() for p in self.parameters())

    def get_trainable_parameters_count(self) -> int:
        return sum(p.numel() for p in self.parameters() if p.requires_grad)

    def get_named_trainable_parameters(self):
        return [(n, p) for n, p in self.named_parameters() if p.requires_grad]

    def enable_metrics(self) -> None:
        pass

    def disable_metrics(self) -> None:
        pass

    def prepare_metrics(self) -> None:
        pass

    def collect_metrics(self) -> ModelMetrics:
        return ModelMetrics()

    @abstractmethod
    def forward(self, *args, **kwargs) -> dict:
        ...
