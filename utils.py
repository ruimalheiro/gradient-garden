import os
import re
import json
import torch
import random
import numpy as np

from pathlib import Path
from datetime import datetime, timezone
from contextlib import contextmanager, suppress
from tempfile import TemporaryDirectory
from config import GlobalConfig, ModelConfig, ModelArchitecture


def get_max_number_of_cpu_processes(config: GlobalConfig):
    num_processes = max(1, os.cpu_count() // 2)
    if config.runtime.number_of_cpu_processes != 0:
        num_processes = max(1, min(config.runtime.number_of_cpu_processes, os.cpu_count()))
    return num_processes

def clean_name(name):
    return re.sub(r'[^a-zA-Z0-9._-]+', '_', name).strip('_').lower()

def generate_timestamp():
    return datetime.now(timezone.utc)

def generate_name(timestamp=None, name=None) -> tuple[str, datetime]:
    if timestamp is None:
        timestamp = generate_timestamp()
    timestamp_str = timestamp.strftime('%Y%m%d_%H%M%S_UTC')
    if not name:
        return timestamp_str, timestamp
    return f'{timestamp_str}_{clean_name(name)}', timestamp

def build_output_path_for_run(
    *,
    run_name: str,
    output_file_name: str,
    output_dir: str,
    extension: str,
    stage: str = None
) -> tuple[Path, str, object]:
    if output_file_name is not None:
        output_file_name = Path(output_file_name).stem
    generation_name, timestamp = generate_name(
        name=output_file_name if output_file_name is not None else run_name
    )

    output_path = Path(output_dir)

    if stage:
        output_path = output_path / stage

    return (
        output_path / f'{generation_name}.{extension}',
        generation_name,
        timestamp
    )

def write_outputs(output_file_path: Path, data: dict):
    output_file_path.parent.mkdir(parents=True, exist_ok=True)
    output_file_path.write_text(json.dumps(data, indent=2, ensure_ascii=False))

def convert_byte_to_gib(byte_data):
    return round(byte_data / (1024 ** 3), 2)

def load_json_file(file_path):
    file_path = Path(file_path)
    with open(file_path, 'r', encoding='utf-8') as file:
        return json.load(file)

def save_json_file(file_path, data, indent=None):
    file_path = Path(file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with open(file_path, 'w', encoding='utf-8') as file:
        json.dump(data, file, ensure_ascii=False, indent=indent)

def save_jsonl_file(file_path, items):
    with open(file_path, 'w', encoding='utf-8') as file:
        for item in items:
            file.write(json.dumps(item, ensure_ascii=False) + '\n')

def set_seed(seed: int, *, deterministic: bool = False):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)

    if torch.cuda.is_available():
        torch.cuda.manual_seed(seed)
        torch.cuda.manual_seed_all(seed)

    if deterministic:
        torch.backends.cudnn.benchmark = False
        torch.backends.cudnn.deterministic = True
        torch.use_deterministic_algorithms(True, warn_only=True)

def batch_generator(items, batch_size):
    for i in range(0, len(items), batch_size):
        yield items[i:i + batch_size]

def get_architecture_name(config: ModelConfig):
    if config.model.architecture == ModelArchitecture.HF_WRAPPER:
        if config.model.hf_config is None or config.model.hf_config.model_name is None:
            raise ValueError('Cannot use hf_wrapper architecture without model.hf_config.model_name.')
        return config.model.hf_config.model_name.split('/')[-1].lower()
    return config.model.architecture.value

@contextmanager
def atomic_file_writer(final_path):
    final_path = Path(final_path)
    temp_path = None

    try:
        with TemporaryDirectory(
            dir=final_path.parent,
            prefix='.tmp-',
            ignore_cleanup_errors=True,
        ) as temp_dir:
            temp_path = Path(temp_dir) / final_path.name

            with temp_path.open('wb') as file:
                yield file

            temp_path.replace(final_path)
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)
