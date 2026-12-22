import json
import os
import re
import runpy
import sys
import datasets
import numpy as np
import pytest
import torch

from pathlib import Path
from types import SimpleNamespace
from datasets import Dataset, load_from_disk
from huggingface_hub import HfApi
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import WhitespaceSplit
from transformers import AutoTokenizer, LlamaConfig, LlamaForCausalLM, PreTrainedTokenizerFast
from config import TokenizerPromptFormat
from datasets_preparation import prepare_dpo_dataset as dpo
from datasets_preparation import prepare_instruct_dataset as sft
from datasets_preparation import prepare_pretraining_dataset as pre
from datasets_preparation.prepare_recipe_data import prepare_recipe_data
from datasets_preparation.utils import dataset_wrapper
from engine.checkpoints import load_checkpoint_for_inference, load_shallow_hf_checkpoint_for_inference
from engine.trainer import Trainer
from evals.validation import evaluate_validation_ppl
from inference.runtime import prepare_runtime_for_inference
from logger import logger
from models.compatibility import validate_model_compatibility
from models.registry import MODEL_REGISTRY
from recipes.config import RecipeConfig
from tokenization.tokenizer import init_tokenizer


ROOT = Path(__file__).resolve().parents[1]
BASE = 'HuggingFaceTB/SmolLM2-360M'
INSTRUCT = BASE + '-Instruct'
GG = TokenizerPromptFormat.GRADIENT_GARDEN
NATIVE = TokenizerPromptFormat.HUGGING_FACE
DENSE = ('tendril', None, BASE, GG)
MOE = ('tendril_moe', None, BASE, GG)
WRAPPED = ('hf_wrapper', BASE, BASE, GG)
STAGES = ['pretraining', 'instruct', 'dpo']
# Independent expectations. A regression in a model's declaration must not remove its test.
PAIRINGS = [DENSE[:3], MOE[:3], WRAPPED[:3], ('hf_wrapper', INSTRUCT, INSTRUCT)]
ROWS = [(*pair, fmt) for pair in PAIRINGS for fmt in (GG, NATIVE)]
NO_TEMPLATE = [row for row in ROWS if row[3] == NATIVE and row[2] == BASE]
CHAT_ROWS = [row for row in ROWS if row not in NO_TEMPLATE]
INSTRUCT_REVISION = 'a10cc1512eabd3dde888204e902eca88bddb4951'
BAD_TEMPLATE = r'(?i)template|hugging.?face.*(chat|prompt)|(chat|prompt).*hugging.?face'
BAD_CONFIG = r'(?i)model|tokeniz|compatib|template|hf_config|prompt.format|unsupported'
BAD_DATA = r'(?i)tokeniz|encod|compatib|prep.?state|prepar|metadata|vocab|checkpoint.path|prompt.format|incomplete'
QUESTIONS = [f'q{i}' for i in range(12)]
WORDS = ['<eos>', '<start>', '<end>', '<unk>', 'cat', 'dog', 'Guide', 'old', 'yes',
         'System:', 'User:', 'Assistant:', 'system', 'user', 'assistant', *QUESTIONS]

def row_id(row):
    arch, _, path, fmt = row
    family = {BASE: 'base', INSTRUCT: 'instruct'}.get(path, path.replace('/', '-'))
    return '-'.join([arch, family, fmt])

def save_tokenizer(path, *, expanded=False):
    vocab = {word: i for i, word in enumerate(WORDS)}
    backend = Tokenizer(WordLevel(vocab, unk_token='<unk>'))
    backend.pre_tokenizer = WhitespaceSplit()
    # This small vocabulary is only used for raw text, GG, or a missing-template case.
    native = path == INSTRUCT
    eos = '<end>' if native else '<eos>'
    tok = PreTrainedTokenizerFast(
        tokenizer_object=backend, unk_token='<unk>', bos_token='<start>' if native else eos,
        eos_token=eos, pad_token=eos,
    )
    if expanded:
        # Added tokens increase len(tokenizer) without changing the backend's base vocab_size.
        assert tok.add_tokens(['extra_word']) == 1
        assert len(tok) == len(WORDS) + 1
    tok.save_pretrained(path)
    return tok

def message(role, text):
    return {'role': role, 'content': text}

def chat_example(question, stage):
    # The first pair is too long. The next pair fits and must survive trimming.
    prompt = [message('user', 'old ' * 30), message('assistant', 'dog'),
              message('user', 'old'), message('assistant', 'yes'), message('user', question)]
    chosen = prompt + [message('assistant', 'cat')]
    if stage == 'instruct':
        return {'messages': chosen}
    return {'chosen': chosen, 'rejected': prompt + [message('assistant', 'dog')]}

@pytest.fixture(autouse=True)
def local_sources(tmp_path, monkeypatch):
    # HF IDs resolve to local directories even in the pretraining worker.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logger, 'set_master', lambda *_: None)
    monkeypatch.setattr(HfApi, 'dataset_info', lambda *a, **kw: SimpleNamespace(sha='fixed'))
    for name in ('HF_HOME', 'HF_DATASETS_CACHE', 'HF_HUB_CACHE'):
        monkeypatch.setenv(name, str(tmp_path / 'cache' / name))
    docs = Dataset.from_dict({'text': ['cat', 'dog'] * 16}).to_iterable_dataset()
    monkeypatch.setattr(dataset_wrapper, 'load_dataset', lambda *a, **kw: docs)
    for module, stage in [(sft, 'instruct'), (dpo, 'dpo')]:
        rows = Dataset.from_list([chat_example(q, stage) for q in QUESTIONS])
        monkeypatch.setattr(module, 'load_dataset', lambda *a, rows=rows, **kw: rows)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        yield

def recipe(stage, row=DENSE, root='data'):
    arch, model, tokenizer, fmt = row
    source, subset = {
        'pretraining': ('HuggingFaceFW/fineweb-edu', 'sample-10BT'),
        'instruct': ('HuggingFaceH4/ultrachat_200k', 'default'),
        'dpo': ('HuggingFaceH4/ultrafeedback_binarized', 'default'),
    }[stage]
    raw = stage == 'pretraining'
    return RecipeConfig(config={
        'training': {'stage': stage, 'micro_batch_size': 1, 'total_batch_size': 24},
        'runtime': {'device_type': 'cpu', 'training_precision': 'fp32', 'number_of_cpu_processes': 1},
        'model': {'architecture': arch, 'hf_config': {'model_name': model} if model else None,
                  'dim': 16, 'n_layers': 1, 'n_heads': 2, 'n_kv_heads': 1, 'multiple_of': 8,
                  'max_seq_len': 24, 'moe': {'num_experts': 2, 'expert_dim': 16, 'top_k': 1}
                  if arch == 'tendril_moe' else None},
        'tokenizer': {'checkpoint_path': tokenizer, 'prompt_format': fmt},
        'prompts': {'system_prompt': 'Guide'},
        'paths': {'datasets': {'training_path': root}},
    }, data={
        'seed': 42,
        'datasets_common_settings': {'validation_ratio': 0.5, **(
            {'shard_size': 64} if raw else {'mix_strategy': 'token_budget'})},
        'datasets': {source: {subset: {'weight': 1} if raw else {'target_tokens': 24}}},
    })

def prepare(r):
    # Each invocation represents a new CLI process with no cached worker tokenizer.
    with pytest.MonkeyPatch.context() as m:
        for module in (pre, sft, dpo):
            m.setattr(module, 'tokenizer', None, raising=False)
        prepare_recipe_data(r, num_proc=1 if r.config.training.stage == 'pretraining' else None)

def guard_data_reads(monkeypatch):
    def premature_read(path, *args, **kwargs):
        pytest.fail(f'Read {path} before rejecting incompatible preparation state')

    monkeypatch.setattr(datasets, 'load_from_disk', premature_read)
    monkeypatch.setattr(np, 'load', premature_read)

def start(config, checkpoint=None):
    args = SimpleNamespace(checkpoint=checkpoint, reset_dataloaders=False,
                           reset_optimizers=False, reset_validation_history=False)
    trainer = Trainer(config, args)
    trainer.build_contexts()
    trainer.build_components()
    trainer.resolve_checkpoint()
    trainer.build_task()
    return trainer

def save(trainer):
    trainer.optimizers = SimpleNamespace(adamw=None, muon=None)
    trainer.wandb = SimpleNamespace(run_id=None)
    trainer.run_save_checkpoint(path=Path('saved'), max_number_checkpoints=1, pbar=None)
    return Path('saved/model_0.pt')

def runtime(path):
    return prepare_runtime_for_inference(
        checkpoint_data=load_checkpoint_for_inference(path), dtype='fp32',
        device='cpu', use_torch_compile=False,
    )

@pytest.mark.parametrize('row', [DENSE, MOE, WRAPPED, ('hf_wrapper', INSTRUCT, INSTRUCT, GG)], ids=row_id)
def test_validator_uses_model_declaration(row, monkeypatch):
    """A newly declared tokenizer becomes valid without adding a global matrix entry."""
    cfg = recipe('pretraining', row).config
    model_cls = MODEL_REGISTRY[cfg.model.architecture]
    alternative = 'Local/AlternateTokenizer'

    def supported(cls, model_name=None):
        return {alternative} if model_name == row[1] else set()

    monkeypatch.setattr(model_cls, 'get_supported_tokenizers', classmethod(supported))
    cfg.tokenizer.checkpoint_path = alternative
    validate_model_compatibility(config=cfg)
    cfg.tokenizer.checkpoint_path = row[2]
    with pytest.raises(ValueError, match=BAD_CONFIG):
        validate_model_compatibility(config=cfg)

def test_unsupported_tokenizer_backend_is_rejected():
    cfg = recipe('pretraining').config
    cfg.tokenizer.huggingface_tokenizer = False
    with pytest.raises(ValueError, match=BAD_CONFIG):
        validate_model_compatibility(config=cfg)

@pytest.mark.parametrize('stage', STAGES)
@pytest.mark.parametrize('row', [
    ('hf_wrapper', None, BASE, GG),
    ('hf_wrapper', BASE, INSTRUCT, GG),
    ('hf_wrapper', INSTRUCT, BASE, NATIVE),
    ('hf_wrapper', 'Other/SmolLM2-360M', BASE, GG),
    ('hf_wrapper', 'Other/SmolLM2-360M', 'Other/SmolLM2-360M', NATIVE),
    ('tendril', None, 'Other/SmolLM2-360M', GG),
    ('tendril', None, INSTRUCT, NATIVE),
    ('tendril_moe', None, INSTRUCT, GG),
], ids=['no-hf-config', 'wrong-tokenizer', 'wrong-model', 'model-owner', 'unknown-matching-ids',
        'tokenizer-owner', 'dense-unsupported', 'moe-unsupported'])
def test_invalid_combination_rejected(stage, row):
    with pytest.raises(ValueError, match=BAD_CONFIG):
        validate_model_compatibility(config=recipe(stage, row).config)

@pytest.mark.parametrize('stage', STAGES)
@pytest.mark.parametrize('entry', ['prepare', 'dispatch', 'train'])
def test_mismatch_rejected_before_loading_assets(stage, entry, monkeypatch):
    r = recipe(stage, ('hf_wrapper', BASE, INSTRUCT, GG))
    path = Path('recipe.yaml')
    path.write_text(r.model_dump_json(exclude={'config': {'third_party'}}))
    monkeypatch.setattr(HfApi, 'dataset_info', lambda *a, **kw: pytest.fail('Opened a source'))
    with pytest.raises(ValueError, match=BAD_CONFIG):
        if entry == 'train':
            Trainer(r.config, args=None)
        elif entry == 'dispatch':
            prepare(r)
        else:
            monkeypatch.setattr(sys, 'argv', ['prepare_datasets.py', '--recipe', str(path)])
            runpy.run_path(str(ROOT / 'prepare_datasets.py'), run_name='__main__')

@pytest.mark.parametrize('stage', STAGES)
@pytest.mark.parametrize('row', ROWS, ids=row_id)
def test_prompt_format_is_independent_of_stage(stage, row):
    cfg = recipe(stage, row).config
    validate_model_compatibility(config=cfg)
    save_tokenizer(row[2])
    tokenizer = init_tokenizer(path=cfg.tokenizer.checkpoint_path,
                               system_prompt=cfg.prompts.system_prompt,
                               prompt_format=cfg.tokenizer.prompt_format)
    assert tokenizer.prompt_format == row[3]
    assert tokenizer.encode('cat dog') == [WORDS.index('cat'), WORDS.index('dog')]

@pytest.mark.parametrize('stage', ['instruct', 'dpo'])
@pytest.mark.parametrize('row', NO_TEMPLATE, ids=row_id)
def test_chat_contract_preparation_without_hf_template(stage, row):
    # These datasets contain structured messages. Never silently switch to GG.
    r = recipe(stage, row)
    save_tokenizer(row[2])
    validate_model_compatibility(config=r.config)
    with pytest.raises(ValueError, match=BAD_TEMPLATE):
        prepare(r)
    state = Path('data/.prep_state/state.json')
    assert not state.exists() or json.loads(state.read_text())['status'] != 'completed'

@pytest.fixture(scope='module')
def native_tokenizer():
    # Load before the function-scoped fixture changes directories and creates local HF IDs.
    return AutoTokenizer.from_pretrained(INSTRUCT, revision=INSTRUCT_REVISION)

@pytest.fixture(scope='module', params=CHAT_ROWS, ids=row_id)
def chat_case(request):
    row = request.param
    reference = request.getfixturevalue('native_tokenizer') if row[3] == NATIVE else None
    return row, reference

def save_tiny_model(path, tok):
    LlamaForCausalLM(LlamaConfig(
        vocab_size=len(tok), hidden_size=16, intermediate_size=32, num_hidden_layers=1,
        num_attention_heads=2, num_key_value_heads=1, max_position_embeddings=64,
        bos_token_id=tok.bos_token_id, eos_token_id=tok.eos_token_id, pad_token_id=tok.pad_token_id,
    )).save_pretrained(path)

def expected_chat_row(tokenizer, stage, history, prefix):
    """Use the public encoders on the retained turns. Template tests verify their exact IDs."""
    settings = dict(conversation=history[1:], system_prompt=history[0]['content'], ignore_index=-100)
    if stage == 'instruct':
        settings['conversation'] = [*history[1:], message('assistant', 'cat')]
        ids, labels = tokenizer.encode_instruct_chat(**settings)
        assert ids[:len(prefix)] == prefix, 'SFT and generation disagree on the final prompt'
        return {'input_ids': ids, 'labels': labels}

    prompt, chosen, chosen_labels, rejected, rejected_labels = tokenizer.encode_instruct_chat_dpo(
        **settings, chosen='cat', rejected='dog',
    )
    assert prompt == prefix, 'DPO and generation disagree on the final prompt'
    assert chosen[:len(prefix)] == rejected[:len(prefix)] == prefix
    return {
        'prompt_input_ids': prompt,
        'chosen_input_ids': chosen, 'chosen_labels': chosen_labels,
        'rejected_input_ids': rejected, 'rejected_labels': rejected_labels,
    }

@pytest.mark.parametrize('stage', ['instruct', 'dpo'])
def test_chat_contract(stage, chat_case):
    """The recipe must agree with preparation, trainer generation and saved inference."""
    row, reference = chat_case
    _, model, path, fmt = row
    r = recipe(stage, row)
    validate_model_compatibility(config=r.config)
    if reference is None:
        tok = save_tokenizer(path)
    else:
        tok = reference
        tok.save_pretrained(path)
        # The pinned native fixture needs more room for role markers and newlines.
        r.config.model.max_seq_len = r.config.training.total_batch_size = 48

    if model:
        save_tiny_model(model, tok)

    prepare(r)
    trainer = start(r.config)
    restored = runtime(save(trainer)).tokenizer
    direct = init_tokenizer(path=path, system_prompt='Guide', prompt_format=fmt)
    expected = {}
    for q in QUESTIONS:
        history = [message('system', 'Guide'), message('user', 'old'),
                   message('assistant', 'yes'), message('user', q)]
        prefix = direct.encode_chat_prompt(history)
        if reference is not None:
            assert prefix == reference.apply_chat_template(
                history, tokenize=True, add_generation_prompt=True, return_dict=False,
            )
        for source, active in [('trainer generation', trainer.tokenizer), ('checkpoint reload', restored)]:
            assert active.prompt_format == fmt, f'{source} lost the configured format'
            assert active.encode_chat_prompt(history) == prefix, (
                f'{source} used a different prefix for {q} with {fmt.value}'
            )
        expected[q] = expected_chat_row(direct, stage, history, prefix)

    for split in ('train', 'val'):
        for saved_row in load_from_disk(f'data/{split}'):
            key = 'input_ids' if stage == 'instruct' else 'prompt_input_ids'
            decoded = tok.decode(saved_row[key])
            questions = re.findall(r'\bq[0-9]+\b', decoded)
            assert len(questions) == 1, f'Expected one retained question in {decoded!r}'
            q = questions[0]
            assert q in expected, f'Duplicate or unknown question {q}'
            for field, values in expected.pop(q).items():
                assert saved_row[field] == values, f'{stage}/{split} changed {field} for {q}'
    assert not expected, f'Missing prepared questions: {list(expected)}'

    batch = trainer.val_loader.next_batch()
    for ids, labels, mask in zip(batch[::3], batch[1::3], batch[2::3]):
        assert (mask == 0).any()
        assert (labels[mask == 0] == -100).all()
        assert (ids[mask == 0] == tok.pad_token_id).all()
        assert (labels == tok.eos_token_id).any()
        assert (mask[labels == tok.eos_token_id] == 1).all()

@pytest.mark.parametrize('model', [BASE, INSTRUCT])
def test_direct_hf_defaults(model):
    cfg = load_shallow_hf_checkpoint_for_inference(model).config
    assert cfg.model.hf_config.model_name == cfg.tokenizer.checkpoint_path == model
    validate_model_compatibility(config=cfg)
    if model == INSTRUCT:
        assert cfg.tokenizer.prompt_format == NATIVE

def test_direct_hf_allows_unregistered_model():
    model = 'Other/SmolLM2-360M'

    cfg = load_shallow_hf_checkpoint_for_inference(model).config

    assert cfg.model.hf_config.model_name == model
    assert cfg.tokenizer.checkpoint_path == model
    assert cfg.tokenizer.prompt_format == NATIVE

@pytest.mark.parametrize('row', ROWS, ids=row_id)
def test_raw_pretraining_writes_only_text_and_one_eos(row):
    r = recipe('pretraining', row)
    tok = save_tokenizer(row[2])
    validate_model_compatibility(config=r.config)
    prepare(r)
    for split, word in [('train', 'dog'), ('val', 'cat')]:
        actual = np.load(f'data/{split}/data_000000.npy')
        assert actual.tolist() == [WORDS.index(word), tok.eos_token_id] * 16

def test_raw_pretraining_can_reuse_data_when_only_prompt_format_changes():
    save_tokenizer(BASE)
    prepare(recipe('pretraining', DENSE))
    other = recipe('pretraining', (*DENSE[:3], NATIVE))
    prepare(other)
    trainer = start(other.config)
    assert trainer.tokenizer.prompt_format == NATIVE
    assert trainer.train_loader.next_batch()[0].numel() > 0

@pytest.mark.parametrize('stage', STAGES)
def test_same_encoding_can_be_shared_with_moe(stage):
    save_tokenizer(BASE)
    prepare(recipe(stage))
    trainer = start(recipe(stage, MOE).config)
    assert trainer.train_loader.next_batch()[0].numel() > 0

# Preparation state belongs to the data. Model support alone cannot establish how it was encoded.
STATE_PATH = Path('data/.prep_state/state.json')

def assert_tokenizer_state(state, path, size, fmt):
    info = state.get('tokenizer')
    assert isinstance(info, dict), 'Missing tokenizer metadata in .prep_state/state.json'
    assert info.get('checkpoint_path') == path
    assert info.get('vocab_size') == size
    if fmt is not None:
        assert info.get('prompt_format') == fmt.value

@pytest.mark.parametrize('stage', STAGES)
def test_preparation_records_tokenizer(stage):
    tok = save_tokenizer(BASE, expanded=True)
    prepare(recipe(stage))
    state = json.loads(STATE_PATH.read_text())
    assert state['status'] == 'completed'
    assert_tokenizer_state(state, BASE, len(tok), None if stage == 'pretraining' else GG)

@pytest.mark.parametrize('stage', ['instruct', 'dpo'])
def test_native_preparation_records_tokenizer(stage, native_tokenizer):
    native_tokenizer.save_pretrained(INSTRUCT)
    r = recipe(stage, ('hf_wrapper', INSTRUCT, INSTRUCT, NATIVE))
    r.config.model.max_seq_len = r.config.training.total_batch_size = 48
    prepare(r)
    state = json.loads(STATE_PATH.read_text())
    assert state['status'] == 'completed'
    assert_tokenizer_state(state, INSTRUCT, len(native_tokenizer), NATIVE)

def interrupt_pretraining(r, monkeypatch):
    """Stop just after the first durable state write, with resumable buffers on disk."""
    r.config.data_preparation.mp_pool_chunk_size = 2
    replace = os.replace

    def stop_after_first_save(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        if Path(dst).resolve() == STATE_PATH.resolve():
            raise OSError('simulated stop')

    with monkeypatch.context() as m:
        m.setattr(os, 'replace', stop_after_first_save)
        with pytest.raises(OSError, match='simulated stop'):
            prepare(r)
    assert json.loads(STATE_PATH.read_text())['status'] == 'preparing'

def test_pretraining_resume_with_matching_tokenizer(monkeypatch):
    tok = save_tokenizer(BASE, expanded=True)
    r = recipe('pretraining')
    interrupt_pretraining(r, monkeypatch)
    assert_tokenizer_state(json.loads(STATE_PATH.read_text()), BASE, len(tok), None)
    prepare(r)
    state = json.loads(STATE_PATH.read_text())
    assert state['status'] == 'completed'
    assert_tokenizer_state(state, BASE, len(tok), None)

@pytest.mark.parametrize('interrupt', [False, True], ids=['completed', 'partial'])
@pytest.mark.parametrize('change', ['vocab_size', 'checkpoint_path'])
def test_pretraining_rejects_incompatible_tokenizer(monkeypatch, interrupt, change):
    r = recipe('pretraining')
    tok = save_tokenizer(BASE)
    if interrupt:
        interrupt_pretraining(r, monkeypatch)
    else:
        prepare(r)
        prepare(r)  # Matching completed state remains reusable.
    before = STATE_PATH.read_bytes()
    if change == 'vocab_size':
        save_tokenizer(BASE, expanded=True)
    else:
        # Both recipes are supported. Keep the vocabulary identical while changing its path.
        tok.save_pretrained(INSTRUCT)
        r = recipe('pretraining', ('hf_wrapper', INSTRUCT, INSTRUCT, GG))
        validate_model_compatibility(config=r.config)

    guard_data_reads(monkeypatch)
    with pytest.raises(ValueError, match=BAD_DATA):
        prepare(r)
    assert STATE_PATH.read_bytes() == before

@pytest.mark.parametrize('stage', STAGES)
@pytest.mark.parametrize('problem', ['vocab_size', 'checkpoint_path', 'missing', 'partial', 'no_metadata'])
def test_trainer_rejects_incompatible_preparation(stage, problem, monkeypatch):
    save_tokenizer(BASE)
    r = recipe(stage)
    prepare(r)
    start(r.config)  # Positive control before changing exactly one aspect of the data.
    state = json.loads(STATE_PATH.read_text())
    if problem == 'vocab_size':
        save_tokenizer(BASE, expanded=True)
    elif problem == 'checkpoint_path':
        # Only the recorded tokenizer path is wrong. The current recipe remains valid.
        state.setdefault('tokenizer', {})['checkpoint_path'] = INSTRUCT
        STATE_PATH.write_text(json.dumps(state))
    elif problem == 'missing':
        STATE_PATH.unlink()
    elif problem == 'partial':
        STATE_PATH.write_text(json.dumps({**state, 'status': 'preparing'}))
    else:
        state.pop('tokenizer', None)
        STATE_PATH.write_text(json.dumps(state))

    guard_data_reads(monkeypatch)
    with pytest.raises((ValueError, FileNotFoundError), match=BAD_DATA):
        start(r.config)

@pytest.mark.parametrize('stage', ['instruct', 'dpo'])
@pytest.mark.parametrize('original, changed', [(GG, NATIVE), (NATIVE, GG)], ids=['gg-to-hf', 'hf-to-gg'])
def test_chat_reuse_rejects_changed_prompt_format(stage, original, changed, native_tokenizer, monkeypatch):
    """Both formats work with this model. The data was encoded with only one of them."""
    native_tokenizer.save_pretrained(INSTRUCT)
    save_tiny_model(INSTRUCT, native_tokenizer)
    r = recipe(stage, ('hf_wrapper', INSTRUCT, INSTRUCT, original))
    r.config.model.max_seq_len = r.config.training.total_batch_size = 48
    prepare(r)
    start(r.config)
    other = r.config.model_copy(deep=True)
    other.tokenizer.prompt_format = changed
    validate_model_compatibility(config=other)
    guard_data_reads(monkeypatch)
    with pytest.raises(ValueError, match=BAD_DATA):
        start(other)

@pytest.mark.parametrize('stage', ['pretraining', 'instruct'])
def test_standalone_validation_rejects_changed_vocab_size(stage, monkeypatch):
    save_tokenizer(BASE)
    prepare(recipe(stage))
    save_tokenizer(BASE, expanded=True)
    # Only the original dataset is stale. The model and its new dataset agree.
    fresh = recipe(stage, root='fresh')
    prepare(fresh)
    active = runtime(save(start(fresh.config)))
    result = evaluate_validation_ppl(active, active.config, batch_size=1, validation_steps=1, ignore_index=-100)
    assert result['total_valid_tokens'] > 0
    active.config.paths.datasets.training_path = 'data'
    guard_data_reads(monkeypatch)
    with pytest.raises(ValueError, match=BAD_DATA):
        evaluate_validation_ppl(active, active.config, batch_size=1, validation_steps=1, ignore_index=-100)

# Checkpoint loaders can reject incompatible embedding shapes during state dict loading.
BAD_VOCAB = r'(?i)vocab|tokeniz|size mismatch|shape mismatch|incompatible.*size'

@pytest.mark.parametrize('source, target', [
    ('pretraining', 'pretraining'), ('pretraining', 'instruct'),
    ('instruct', 'instruct'), ('instruct', 'dpo'), ('dpo', 'dpo'),
])
def test_checkpoint_requires_compatible_vocabulary_even_on_stage_change(source, target):
    save_tokenizer(BASE)
    r = recipe(source)
    prepare(r)
    original = start(r.config)
    path = save(original)
    target_recipe = recipe(target, root='next')
    prepare(target_recipe)
    resumed = start(target_recipe.config, path)
    torch.testing.assert_close(resumed.model.state_dict(), original.model.state_dict())

    # The new data is internally consistent. Only the saved weights use the old vocabulary size.
    save_tokenizer(BASE, expanded=True)
    fresh = recipe(target, root='fresh')
    prepare(fresh)
    start(fresh.config)
    with pytest.raises((ValueError, RuntimeError), match=BAD_VOCAB):
        start(fresh.config, path)

@pytest.mark.parametrize('stage', STAGES)
def test_saved_inference_rejects_changed_vocab_size(stage):
    save_tokenizer(BASE)
    r = recipe(stage)
    prepare(r)
    path = save(start(r.config))
    assert runtime(path).tokenizer.encode('dog') == [WORDS.index('dog')]
    save_tokenizer(BASE, expanded=True)
    with pytest.raises((ValueError, RuntimeError), match=BAD_VOCAB):
        runtime(path)
