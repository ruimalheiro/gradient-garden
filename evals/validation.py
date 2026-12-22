import torch
import math

from inference.runtime import InferenceRuntime
from config import GlobalConfig, TrainingStage
from engine.dataloaders.dataloader import init_data_loaders
from tqdm.auto import tqdm
from datasets_preparation.utils.common import (
    load_data_preparation_state,
    get_tokenizer_metadata,
    validate_prepared_data_compatibility
)
from logger import logger


@torch.inference_mode()
def evaluate_validation_ppl(
    inference_runtime: InferenceRuntime,
    config: GlobalConfig,
    batch_size: int,
    validation_steps: int,
    ignore_index: int
):
    model = inference_runtime.model
    device = inference_runtime.device

    tokenizer_metadata = get_tokenizer_metadata(config=config, tokenizer=inference_runtime.tokenizer)
    state = load_data_preparation_state(config.paths.datasets.training_path)
    validate_prepared_data_compatibility(tokenizer_metadata=tokenizer_metadata, preparation_state=state)

    with logger.disabled():
        _, val_loader = init_data_loaders(
            batch_size=batch_size,
            sequence_length=config.model.max_seq_len,
            is_master_process=True,
            ddp_rank=0,
            ddp_world_size=1,
            data_root=config.paths.datasets.training_path,
            pad_id=inference_runtime.tokenizer.pad_id,
            training_stage=config.training.stage,
            number_of_cpu_processes=config.runtime.number_of_cpu_processes,
            ignore_index=config.tokenizer.ignore_index,
            validation_only=True,
            seed=config.training.seed
        )

    model.eval()

    loss_sum = 0.0
    tokens_sum = 0

    validation_steps = len(val_loader) if validation_steps == -1 else validation_steps

    for step in tqdm(range(validation_steps), 'Running validation'):
        x, y, attention_mask = val_loader.next_batch()

        x = x.to(device, non_blocking=True)
        y = y.to(device, non_blocking=True)
        if attention_mask is not None:
            attention_mask = attention_mask.to(device, non_blocking=True)

        loss = model(x, labels=y, attention_mask=attention_mask)['loss'].item()
        n_valid = ((y != ignore_index).sum().float()).item()
        if n_valid == 0:
            continue

        loss_sum += loss * n_valid
        tokens_sum += n_valid

    if tokens_sum == 0:
        raise RuntimeError('No valid tokens found during validation.')

    val_loss = loss_sum / tokens_sum
    perplexity = math.exp(val_loss)

    return {
        'task': 'validation',
        'eval_path': config.paths.datasets.training_path,
        'mean_cross_entropy_loss': val_loss,
        'perplexity': perplexity,
        'total_cross_entropy_loss': loss_sum,
        'total_valid_tokens': int(tokens_sum),
        'steps': validation_steps,
        'batch_size': batch_size,
        'sequence_length': config.model.max_seq_len,
    }
