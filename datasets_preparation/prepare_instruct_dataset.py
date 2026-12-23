import os
import numpy as np
import re
import random
import copy
import time
import math
import json

from pathlib import Path
from functools import partial
from huggingface_hub import HfApi
from tokenization.base import AssistantBoundaryError
from tokenization.tokenizer import init_tokenizer
from datasets import (
    load_dataset,
    interleave_datasets
)
from datasets_preparation.utils.common import (
    stable_hash,
    assert_common_structure_and_extract,
    make_source_key,
    token_budget_dataset_mix,
    select_to_token_target,
    compute_stats,
    determine_split,
    SplitType,
    get_tokenizer_metadata
)
from utils import save_json_file
from datasets_preparation.synthetic.instruct.generator import build_instruct_dataset
from recipes.config import MixStrategy
from logger import logger


#### ADAPTERS
def common_adapter(doc, transforms, seed):
    messages = doc['messages']
    conversation = []
    for message in messages:
        conversation.append({'role': message['role'], 'content': message['content']})
    return conversation

def adapt_lmsys_chat_1m(doc, transforms, seed):
    messages = doc['conversation']
    replace = False
    name_mapping = None

    if transforms.get('placeholders') and transforms['placeholders'].get('replace', False):
        # The replacements in the config file are a suggestion of more neutral names.
        replace = True
        assert 'random_options' in transforms['placeholders']
        assert len(transforms['placeholders']['random_options']) > 0, 'List of replacements("random_options") cannot be empty'
        replacements = transforms['placeholders']['random_options']

        full_conversation = ' '.join(message['content'] for message in messages)
        name_ids = sorted(set(re.compile(r'\bNAME_(\d+)\b').findall(full_conversation)))

        # Local random generator because of the multi processing
        local_rng = random.Random(seed ^ stable_hash(full_conversation))

        # Selected names. + 1 here because when len(name_ids) < len(replacements)
        name_pool = (replacements * ((len(name_ids) // len(replacements)) + 1))[:len(name_ids)]

        local_rng.shuffle(name_pool)

        # mapping 1 (NAME_1) -> Sam
        name_mapping = {f'NAME_{name_id}': name for name_id, name in zip(name_ids, name_pool)}

    conversation = []
    for message in messages:
        content = message['content']
        if replace:
            for name_id, name in name_mapping.items():
                content = content.replace(name_id, name)
        conversation.append({'role': message['role'], 'content': content})
    return conversation

def adapt_grammarly_coedit(doc, transforms, seed):
    src = doc['src']
    tgt = doc['tgt']
    conversation = [
        {'role': 'user', 'content': src},
        {'role': 'assistant', 'content': tgt}
    ]
    return conversation

#### SUPPORTED DATASETS
def hf_dataset(*, split='train', adapter=common_adapter):
    return {
        'split': split,
        'adapter': adapter
    }

SUPPORTED_HF_DATASETS = {
    'HuggingFaceH4/ultrachat_200k': {
        'default': hf_dataset(split='train_sft')
    },
    'lmsys/lmsys-chat-1m': {
        'default': hf_dataset(adapter=adapt_lmsys_chat_1m)
    },
    'allenai/tulu-3-sft-personas-instruction-following': {
        'default': hf_dataset()
    },
    'grammarly/coedit': {
        'default': hf_dataset(adapter=adapt_grammarly_coedit)
    },
    'HuggingFaceH4/no_robots': {
        'default': hf_dataset()
    },
    'HuggingFaceTB/smol-smoltalk': {
        'default': hf_dataset()
    }
}

def synthetic_dataset(*, count, generator, split='train', adapter=common_adapter):
    return {
        'split': split,
        'adapter': adapter,
        'synthetic': True,
        'synthetic_generator': generator,
        'synthetic_count': count
    }

SUPPORTED_LOCAL_DATASETS = {
    'synthetic_instruct': {
        'default': synthetic_dataset(count=20000, generator=build_instruct_dataset)
    }
}

def extract_leading_system_prompt(conversation):
    system_parts = []
    remaining = []
    seen_non_system = False

    for message in conversation:
        role = message['role']
        content = message['content'].strip()

        if role == 'system':
            if seen_non_system:
                return '', []
            if content:
                system_parts.append(content)
            continue

        seen_non_system = True
        remaining.append(message)

    system_prompt = '\n\n'.join(system_parts)

    return system_prompt or '', remaining

def ensure_only_user_assistant(conversation):
    allowed_roles = {'user', 'assistant'}

    if not conversation:
        return []

    for message in conversation:
        if message['role'] not in allowed_roles:
            return []

    return conversation

def ensure_user_first(conversation):
    if not conversation:
        return []
    if conversation[0]['role'] != 'user':
        return []
    return conversation

def trim_to_last_assistant(conversation):
    for i in range(len(conversation) - 1, -1, -1):
        if (
            conversation[i]['role'] == 'assistant' and
            conversation[i]['content'].strip()
        ):
            return conversation[:i + 1]
    return []

def ensure_alternating_user_assistant(conversation):
    if not conversation:
        return []

    for idx, message in enumerate(conversation):
        expected_role = 'user' if idx % 2 == 0 else 'assistant'
        if message['role'] != expected_role:
            return []

    return conversation

def ensure_nonempty_content(conversation):
    for message in conversation:
        content = message.get('content')

        if not isinstance(content, str):
            return []

        if not content.strip():
            return []

    return conversation

tokenizer = None

def tokenize(tokenizer_kwargs, ignore_index, max_seq_len, doc, *, expected_vocab_size):
    global tokenizer
    if tokenizer is None:
        tokenizer = init_tokenizer(**tokenizer_kwargs)

    if tokenizer.vocab_size != expected_vocab_size:
        raise ValueError(f'Expected vocabulary size {expected_vocab_size}, got {tokenizer.vocab_size}.')

    source_system_prompt = doc.get('system_prompt', '').strip() or None

    invalid_boundary = False

    try:
        tokens, labels = tokenizer.encode_instruct_chat(
            conversation=doc['conversation'],
            ignore_index=ignore_index,
            system_prompt=source_system_prompt,
            max_seq_len=max_seq_len,
            trim_to_context=True
        )
    except AssistantBoundaryError:
        tokens, labels = [], []
        invalid_boundary = True

    total_tokens = len(tokens)
    supervised_tokens = sum(label != ignore_index for label in labels)

    return {
        'input_ids': np.array(tokens, dtype=np.uint32),
        'labels': np.array(labels, dtype=np.int32),
        'total_tokens': total_tokens,
        'supervised_tokens': supervised_tokens,
        'invalid_boundary': invalid_boundary
    }

def get_dataset_metadata(config, dataset):
    ds_id = dataset['id']
    name = dataset.get('name', None)
    transforms = dataset.get('transforms', {})

    if ds_id in SUPPORTED_HF_DATASETS:
        return ds_id, name, transforms, SUPPORTED_HF_DATASETS[ds_id][name]
    elif ds_id in SUPPORTED_LOCAL_DATASETS:
        dataset_config = SUPPORTED_LOCAL_DATASETS[ds_id][name]
        ds_id = str(Path(config.paths.dataset_sources.local_path) / ds_id)
        return ds_id, name, transforms, dataset_config
    else:
        raise ValueError(f'Invalid dataset id: {ds_id}')

def download_and_prepare_data(
    *,
    config,
    seed,
    valid_datasets,
    probabilities,
    num_proc,
    train_mix_target_tokens,
    validation_ratio,
    mix_strategy,
    interleave_stopping_strategy
):
    tokenizer_kwargs = {
        'path': config.tokenizer.checkpoint_path,
        'system_prompt': config.prompts.system_prompt,
        'is_huggingface_tokenizer': config.tokenizer.huggingface_tokenizer,
        'hf_token': config.third_party.hf_token if config.tokenizer.huggingface_tokenizer else None,
        'prompt_format': config.tokenizer.prompt_format
    }

    global tokenizer
    tokenizer = init_tokenizer(**tokenizer_kwargs)
    tokenizer_metadata = get_tokenizer_metadata(config=config, tokenizer=tokenizer)

    prepared_datasets = []
    source_target_tokens = []
    source_metadata = {}
    for dataset in valid_datasets:
        ds_id, name, transforms, dataset_config = get_dataset_metadata(config, dataset)

        is_synthetic = dataset_config.get('synthetic', False)

        if is_synthetic:
            dataset_config['synthetic_generator'](
                config=config,
                ds_id=ds_id,
                seed=seed,
                count=dataset_config['synthetic_count'],
                transforms=transforms
            )

        split = dataset_config['split']
        adapter = dataset_config['adapter']

        target_tokens = dataset.get('target_tokens', None)
        if target_tokens:
            source_target_tokens.append(target_tokens)

        max_datapoints = transforms.get('max_datapoints', None)
        revision = transforms.get('revision', 'main')

        hf_name = None if name == 'default' else name
        source_key = make_source_key(ds_id, name)

        resolved_revision = None
        if not is_synthetic:
            resolved_revision = HfApi(token=config.third_party.hf_token).dataset_info(ds_id, revision=revision).sha
            logger.info(f'Using {source_key} at revision {resolved_revision}')

        source_metadata[source_key] = {
            'dataset_id': ds_id,
            'name': name,
            'split': split,
            'revision': resolved_revision,
            'target_tokens': target_tokens
        }

        ds = load_dataset(
            ds_id,
            name=hf_name,
            split=split,
            num_proc=num_proc,
            token=config.third_party.hf_token,
            revision=resolved_revision
        )

        if max_datapoints is not None:
            max_datapoints = int(max_datapoints)
            ds = ds.select(range(max_datapoints))

        def normalize(doc):
            conversation = adapter(doc, transforms, seed)

            source_system_prompt, conversation = extract_leading_system_prompt(conversation)

            conversation = ensure_only_user_assistant(conversation)
            conversation = ensure_user_first(conversation)
            conversation = trim_to_last_assistant(conversation)
            conversation = ensure_alternating_user_assistant(conversation)
            conversation = ensure_nonempty_content(conversation)

            return {
                'system_prompt': source_system_prompt,
                'conversation': conversation,
                'source': source_key
            }

        ds = ds.map(normalize, num_proc=num_proc)
        ds = ds.filter(lambda x: len(x['conversation']) > 0, num_proc=num_proc)

        columns_to_remove = [c for c in ds.column_names if c not in ['source']]
        tokenized_ds = ds.map(
            partial(
                tokenize,
                tokenizer_kwargs,
                config.tokenizer.ignore_index,
                config.model.max_seq_len,
                expected_vocab_size=tokenizer_metadata['vocab_size']
            ),
            num_proc=num_proc,
            remove_columns=columns_to_remove
        )

        if len(tokenized_ds):
            dropped = sum(tokenized_ds['invalid_boundary'])

            if dropped:
                logger.warning(f'{source_key} discarded {dropped:,}/{len(tokenized_ds):,} examples due to assistant boundary overlaps.')

            tokenized_ds = tokenized_ds.remove_columns('invalid_boundary')

        def is_valid_tokenized_ds(example):
            input_ids = example['input_ids']
            labels = example['labels']

            return (
                len(input_ids) > 0 and
                len(input_ids) == len(labels) and
                len(input_ids) <= config.model.max_seq_len and
                any(label != config.tokenizer.ignore_index for label in labels)
            )

        tokenized_ds = tokenized_ds.filter(
            is_valid_tokenized_ds,
            num_proc=num_proc,
        )

        prepared_datasets.append(tokenized_ds)

    logger.info(f'Using data mix strategy: {mix_strategy.value}')
    if mix_strategy == MixStrategy.LEGACY_INTERLEAVE:
        logger.info(f'Preparing HF Interleaving iterator... This operation can take a few minutes... Using stopping strategy: {interleave_stopping_strategy}')
        prepared_dataset = interleave_datasets(
            prepared_datasets,
            probabilities=probabilities,
            seed=seed,
            stopping_strategy=interleave_stopping_strategy
        )
        time.sleep(2) # Workaround for occasional streaming/interleave iterator shutdown issue.

        if train_mix_target_tokens is not None:
            adjusted_train_mix_target_tokens = math.ceil(train_mix_target_tokens / (1 - validation_ratio))
            logger.info(f'Adjusted token budget from {train_mix_target_tokens:,} to {adjusted_train_mix_target_tokens:,} to account for validation_ratio={validation_ratio}')

            logger.info(f'Selecting data up to the configured token target...')
            prepared_dataset = select_to_token_target(prepared_dataset, adjusted_train_mix_target_tokens)

    elif mix_strategy == MixStrategy.TOKEN_BUDGET:
        adjusted_source_target_tokens = [math.ceil(target_tokens / (1 - validation_ratio)) for target_tokens in source_target_tokens]

        logger.info(f'Adjusted token budget from {source_target_tokens} to {adjusted_source_target_tokens} to account for validation_ratio={validation_ratio}')

        logger.info(f'Mixing data based in token budget... This operation can take a few minutes...')
        prepared_dataset = token_budget_dataset_mix(
            datasets=prepared_datasets,
            source_target_tokens=adjusted_source_target_tokens,
            seed=seed
        )
    else:
        raise ValueError(f'Invalid mix strategy: {mix_strategy}')

    logger.info(f'Applying {validation_ratio} train/val split...\n')
    train_indices = []
    val_indices = []
    seen_val = set()
    for i, example in enumerate(prepared_dataset):
        content = json.dumps(example['input_ids'], separators=(',', ':'))
        split = determine_split(content, seed, validation_ratio)
        if split == SplitType.TRAIN:
            train_indices.append(i)
        elif split == SplitType.VAL:
            key = tuple(example['input_ids'])
            if key not in seen_val:
                seen_val.add(key)
                val_indices.append(i)
        else:
            raise ValueError('Invalid SplitType')

    if not train_indices or not val_indices:
        raise ValueError('Failed to produce a non empty training and validation split. Please increase the dataset size or adjust the validation ratio.')

    train_ds = prepared_dataset.select(train_indices)
    train_ds_stats = compute_stats(train_ds)
    train_ds = train_ds.remove_columns(['total_tokens', 'supervised_tokens'])

    val_ds = prepared_dataset.select(val_indices)
    val_ds_stats = compute_stats(val_ds)
    val_ds = val_ds.remove_columns(['total_tokens', 'supervised_tokens'])

    logger.section('Train mixture')
    logger.info(train_ds_stats, is_json=True)

    logger.section('Validation mixture')
    logger.info(val_ds_stats, is_json=True)

    state_path = os.path.join(
        config.paths.datasets.training_path,
        '.prep_state',
        'state.json'
    )

    save_json_file(state_path, {'status': 'preparing'}, indent=2)

    train_ds.save_to_disk(os.path.join(config.paths.datasets.training_path, 'train'))
    val_ds.save_to_disk(os.path.join(config.paths.datasets.training_path, 'val'))

    state = {
        'status': 'completed',
        'train': train_ds_stats,
        'validation': val_ds_stats,
        'source_metadata': source_metadata,
        'tokenizer': tokenizer_metadata
    }

    save_json_file(state_path, state, indent=2)

def prepare_instruct_dataset(
    *,
    config,
    datasets_mix,
    num_proc
):
    datasets_mix = copy.deepcopy(datasets_mix)

    #### VERIFY MIX FILE STRUCTURE
    seed, common_settings, valid_datasets, probabilities = assert_common_structure_and_extract(
        datasets_mix,
        SUPPORTED_HF_DATASETS | SUPPORTED_LOCAL_DATASETS
    )

    if common_settings.get('shard_size') is not None:
        logger.warning('datasets_common_settings.shard_size is only used for pretraining data preparation.')

    train_mix_target_tokens = common_settings.get('target_tokens')
    if train_mix_target_tokens is not None:
        train_mix_target_tokens = int(train_mix_target_tokens)

    validation_ratio = float(common_settings.get('validation_ratio', 0.01))
    if not 0.0 < validation_ratio < 1.0:
        raise ValueError('"validation_ratio" must be > 0 and < 1')

    if any(dataset.get('transforms', {}).get('search_parquet', False) for dataset in valid_datasets):
        raise ValueError('The "search_parquet" transform is currently supported only for pretraining datasets.')

    download_and_prepare_data(
        config=config,
        seed=seed,
        valid_datasets=valid_datasets,
        probabilities=probabilities,
        num_proc=num_proc,
        train_mix_target_tokens=train_mix_target_tokens,
        validation_ratio=validation_ratio,
        mix_strategy=MixStrategy(common_settings.get('mix_strategy', MixStrategy.LEGACY_INTERLEAVE)),
        interleave_stopping_strategy=common_settings['interleave_stopping_strategy']
    )
