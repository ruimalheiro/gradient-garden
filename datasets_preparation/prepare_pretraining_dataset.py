import os
import numpy as np
import copy

from pathlib import Path
from functools import partial
from tokenization.tokenizer import init_tokenizer
from huggingface_hub import HfApi
from datasets_preparation.utils.common import (
    make_source_key,
    assert_common_structure_and_extract,
    get_tokenizer_metadata,
    validate_prepared_data_compatibility
)
from datasets_preparation.utils.state import PreparationState
from datasets_preparation.utils.shard_writer import shard_and_tokenize
from datasets_preparation.utils.dataset_wrapper import DatasetSourceWrapper, DatasetWrapper
from recipes.config import MixStrategy
from utils import load_json_file
from logger import logger


os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false') # HF to not use parallelism in tokenizer

#### ADAPTERS
def common_adapter(batch, transforms):
    return {'text': batch['text']}

def structured_wikipedia_adapter(batch, transforms):
    texts = []
    for name, description, abstract in zip(batch['name'], batch['description'], batch['abstract']):
        text = '\n\n'.join([x.strip() for x in [name, description, abstract] if x and x.strip()])
        texts.append(text)
    return {'text': texts}

#### SUPPORTED DATASETS
def hf_dataset(*, split='train', adapter=common_adapter):
    return {
        'split': split,
        'adapter': adapter
    }

SUPPORTED_HF_DATASETS = {
    'HuggingFaceFW/fineweb-edu': {
        'sample-10BT': hf_dataset(),
        'sample-100BT': hf_dataset()
    },
    'HuggingFaceTB/smollm-corpus': {
        'fineweb-edu-dedup': hf_dataset(),
        'cosmopedia-v2': hf_dataset(),
    },
    'Avelina/python-edu-cleaned': {
        'default': hf_dataset(),
    },
    'HuggingFaceFW/dclm_100BT': {
        'default': hf_dataset(),
    },
    'HuggingFaceFW/dclm_100BT-shuffled': {
        'default': hf_dataset(),
    },
    'HuggingFaceTB/finemath': {
        'finemath-4plus': hf_dataset(),
        'finemath-3plus': hf_dataset(),
        'infiwebmath-4plus': hf_dataset(),
        'infiwebmath-3plus': hf_dataset()
    },
    'open-web-math/open-web-math': {
        'default': hf_dataset(),
    },
    'wikimedia/wikipedia': {
        '20231101.en': hf_dataset()
    },
    'wikimedia/structured-wikipedia': {
        'enwiki_namespace_0': hf_dataset(adapter=structured_wikipedia_adapter)
    },
    'common-pile/stackexchange': {
        'default': hf_dataset()
    },
    'common-pile/project_gutenberg_filtered': {
        'default': hf_dataset()
    },
    'karpathy/climbmix-400b-shuffle': {
        'default': hf_dataset()
    },
    'HuggingFaceFW/finewiki': {
        'en': hf_dataset()
    },
}

def download_and_prepare_data(
    *,
    config,
    seed,
    valid_datasets,
    probabilities,
    mix_strategy,
    interleave_stopping_strategy,
    num_proc,
    state: PreparationState
):
    prepared_datasets = []
    for dataset in valid_datasets:
        ds_id = dataset['id']
        name = dataset.get('name', None)

        source_key = make_source_key(ds_id, name)

        dataset_config = SUPPORTED_HF_DATASETS[ds_id][name]
        split = dataset_config['split']
        adapter = dataset_config['adapter']

        target_tokens = dataset.get('target_tokens', None)

        transforms = dataset.get('transforms', {})

        revision = transforms.get('revision', 'main')
        max_datapoints = transforms.get('max_datapoints', None)
        search_parquet = transforms.get('search_parquet', False)

        start_document = int(transforms.get('start_document', 0))
        if start_document < 0:
            raise ValueError(f'start_document must be >= 0 for {ds_id}/{name}')

        resolved_revision = HfApi(token=config.third_party.hf_token).dataset_info(ds_id, revision=revision).sha
        logger.info(f'Using {source_key} at revision {resolved_revision}')

        metadata = {
            'dataset_id': ds_id,
            'name': name,
            'split': split,
            'revision': resolved_revision,
            'start_document': start_document,
            'search_parquet': search_parquet,
            'target_tokens': target_tokens
        }

        if source_key in state.source_metadata:
            if state.source_metadata[source_key] != metadata:
                raise ValueError(f'Source metadata mismatch for {source_key}')
        else:
            state.source_metadata[source_key] = metadata

        ds_source = DatasetSourceWrapper(
            ds_id=ds_id,
            name=name,
            source_key=source_key,
            split=split,
            resolved_revision=resolved_revision,
            start_document=start_document,
            token=config.third_party.hf_token,
            max_datapoints=max_datapoints,
            target_tokens=target_tokens,
            search_parquet=search_parquet,
            num_proc=num_proc,
            state=state
        )

        def normalize(
            batch,
            *,
            adapter=adapter,
            transforms=transforms,
            source_key=source_key
        ):
            batch = adapter(batch, transforms)
            texts = batch['text']

            return {
                'text': texts,
                'source': [source_key] * len(texts)
            }

        ds_source = ds_source.map(
            normalize,
            batched=True,
            batch_size=config.data_preparation.hf_map_batch_size,
            remove_columns=ds_source.column_names
        )

        prepared_datasets.append(ds_source)

    return DatasetWrapper(
        sources=prepared_datasets,
        probabilities=probabilities,
        seed=seed,
        mix_strategy=mix_strategy,
        stopping_strategy=interleave_stopping_strategy,
        documents_seen=state.documents_seen,
        mix_position=state.mix_position
    )

tokenizer = None
def tokenize(tokenizer_kwargs, doc, *, expected_vocab_size):
    global tokenizer
    if tokenizer is None:
        tokenizer = init_tokenizer(**tokenizer_kwargs)
    if tokenizer.vocab_size != expected_vocab_size:
        raise ValueError(f'Expected vocabulary size {expected_vocab_size}, got {tokenizer.vocab_size}.')
    input_ids = tokenizer.encode(doc['text'])
    tokens_np = np.empty(len(input_ids) + 1, dtype=np.uint32)
    tokens_np[:-1] = input_ids
    tokens_np[-1] = tokenizer.eos_id
    return tokens_np

def init_or_load_preparation_state(dataset_path: Path, tokenizer_metadata: dict):
    state_dir = dataset_path / '.prep_state'
    state_dir.mkdir(parents=True, exist_ok=True)

    state_path = state_dir / 'state.json'

    if not state_path.exists():
        return PreparationState(
            path=str(state_path),
            status='preparing',
            tokenizer=tokenizer_metadata,
            documents_seen=0,
            mix_position=0,
            source_metadata={},
            source_states={},
            source_doc_counts={},
            source_token_counts={},
            source_train_token_counts={},
            split_doc_counts={ 'train': 0, 'val': 0 },
            split_token_counts={ 'train': 0, 'val': 0 },
            train_writer_state={},
            train_writer_buffer_file_path=None,
            val_writer_state={},
            val_writer_buffer_file_path=None
        )

    logger.info(f'Loading state from: {state_dir}')
    state_data = load_json_file(state_path)

    validate_prepared_data_compatibility(tokenizer_metadata=tokenizer_metadata, preparation_state=state_data, require_completed=False)

    train_buffer_path = Path(state_data['train_writer_buffer_file_path'])
    val_buffer_path = Path(state_data['val_writer_buffer_file_path'])

    if not all([train_buffer_path.exists(), val_buffer_path.exists()]):
        raise ValueError(f'Preparation state is incomplete/corrupted: {state_dir}')

    return PreparationState(**state_data)

def prepare_pretraining_dataset(
    *,
    config,
    datasets_mix,
    num_proc
):
    datasets_mix = copy.deepcopy(datasets_mix)

    #### VERIFY MIX FILE STRUCTURE
    seed, common_settings, valid_datasets, probabilities = assert_common_structure_and_extract(datasets_mix, SUPPORTED_HF_DATASETS)

    assert 'datasets_common_settings' in datasets_mix

    shard_size = common_settings.get('shard_size')

    if not isinstance(shard_size, int) or shard_size <= 0:
        raise ValueError('Pretraining requires a positive integer in data.datasets_common_settings.shard_size.')

    train_mix_target_tokens = common_settings.get('target_tokens')
    if train_mix_target_tokens is not None:
        train_mix_target_tokens = int(train_mix_target_tokens)

    validation_ratio = float(common_settings.get('validation_ratio', 0.01))
    if not 0.0 < validation_ratio < 1.0:
        raise ValueError('"validation_ratio" must be > 0 and < 1')

    train_path = os.path.join(config.paths.datasets.training_path, 'train')
    val_path = os.path.join(config.paths.datasets.training_path, 'val')
    dataset_path = Path(train_path).parent

    tokenizer_kwargs = {
        'path': config.tokenizer.checkpoint_path,
        'system_prompt': config.prompts.system_prompt,
        'is_huggingface_tokenizer': config.tokenizer.huggingface_tokenizer,
        'hf_token': config.third_party.hf_token if config.tokenizer.huggingface_tokenizer else None,
        'prompt_format': config.tokenizer.prompt_format
    }

    global tokenizer
    tokenizer = None
    tokenizer_metadata = get_tokenizer_metadata(config=config, tokenizer=init_tokenizer(**tokenizer_kwargs))

    state = init_or_load_preparation_state(dataset_path, tokenizer_metadata)

    prepared_dataset = download_and_prepare_data(
        config=config,
        seed=seed,
        valid_datasets=valid_datasets,
        probabilities=probabilities,
        mix_strategy=MixStrategy(common_settings.get('mix_strategy', MixStrategy.LEGACY_INTERLEAVE)),
        interleave_stopping_strategy=common_settings['interleave_stopping_strategy'],
        num_proc=num_proc,
        state=state
    )

    shard_and_tokenize(
        seed=seed,
        dataset=prepared_dataset,
        tokenize_function=partial(
            tokenize,
            expected_vocab_size=tokenizer_metadata['vocab_size']
        ),
        tokenizer_kwargs=tokenizer_kwargs,
        train_path=train_path,
        val_path=val_path,
        shard_file_prefix='data',
        shard_size=shard_size,
        train_mix_target_tokens=train_mix_target_tokens,
        validation_ratio=validation_ratio,
        num_proc=num_proc,
        chunksize=config.data_preparation.mp_pool_chunk_size,
        state=state
    )
