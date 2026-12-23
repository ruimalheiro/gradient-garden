import json
import pytest
import torch

from tokenizers import Tokenizer, decoders
from tokenizers.models import BPE
from transformers import PreTrainedTokenizerFast
from config import GlobalConfig
from datasets_preparation.evals import prepare_hellaswag_dataset as hellaswag
from evals import evaluation
from evals.multiple_choice import estimate_best_candidate_index_from_logits
from inference.runtime import InferenceRuntime
from tokenization.tokenizer import init_tokenizer


CONTEXT = 'On the roof, he'
ENDINGS = ['is using a tool.', 'sets a tile down.', 'looks up.', 'runs.']
ANSWER = 1

def local_tokenizer(path, merges):
    # One character per token except for the two specified merges.
    chars = sorted(set(CONTEXT + ' '.join(ENDINGS)))
    pieces = ['<pad>', *chars] + [left + right for left, right in merges]
    backend = Tokenizer(BPE(vocab={s: i for i, s in enumerate(pieces)}, merges=merges))
    backend.decoder = decoders.Fuse()
    tok = PreTrainedTokenizerFast(tokenizer_object=backend, pad_token='<pad>')
    tok.save_pretrained(path)
    return init_tokenizer(path=str(path), system_prompt='')

def prepare(tmp_path, monkeypatch, tokenizer):
    config = GlobalConfig()
    config.paths.evals.hellaswag_path = str(tmp_path)
    config.tokenizer.checkpoint_path = tokenizer.model.name_or_path
    row = {'ctx': CONTEXT, 'endings': list(ENDINGS), 'label': str(ANSWER)}
    monkeypatch.setattr(hellaswag, 'load_dataset', lambda *args, **kwargs: [row])
    hellaswag.prepare_hellaswag_dataset(config=config, num_proc=1)
    return config

def check_evaluation(config, tokenizer, monkeypatch):
    class Model(torch.nn.Module):
        def forward(self, tokens):
            # Give only the correct candidate perfect next-token predictions.
            logits = torch.zeros(*tokens.shape, tokenizer.vocab_size)
            logits[ANSWER, :-1].scatter_(1, tokens[ANSWER, 1:, None], 10.0)
            return {'logits': logits}

    observed = []

    def record_and_score(tokens, mask, logits):
        observed.append((tokens, mask))
        return estimate_best_candidate_index_from_logits(tokens, mask, logits)

    runtime = InferenceRuntime(
        config=config, model=Model(), tokenizer=tokenizer, dtype=torch.float32, device='cpu',
    )
    with monkeypatch.context() as m:
        m.setattr(evaluation, 'estimate_best_candidate_index_from_logits', record_and_score)
        result = evaluation.evaluate_hellaswag(runtime, config, batch_size=4, num_examples=-1)

    (tokens, mask), = observed
    prefix = tokenizer.encode(CONTEXT)
    assert tokens.shape == mask.shape and tokens.size(0) == len(ENDINGS)
    for i, ending in enumerate(ENDINGS):
        suffix = tokenizer.encode(' ' + ending)
        ids = prefix + suffix
        assert tokens[i, :len(ids)].tolist() == ids, 'Candidate IDs must use the evaluation tokenizer'
        padding = tokens.size(1) - len(ids)
        assert mask[i].tolist() == [0] * len(prefix) + [1] * len(suffix) + [0] * padding
        scored = tokens[i][mask[i].bool()]
        assert tokenizer.decode(tokens[i].tolist(), skip_special_tokens=True) == f'{CONTEXT} {ending}'
        assert tokenizer.decode(scored.tolist()) == ' ' + ending
    assert (result['correct'], result['total'], result['skipped']) == (1, 1, 0)

@pytest.fixture
def prepared(tmp_path, monkeypatch):
    first = local_tokenizer(tmp_path / 'first', [('r', 'u'), ('u', 'p')])
    config = prepare(tmp_path, monkeypatch, first)
    return config, first, tmp_path / config.paths.evals.data_filename

def test_hellaswag_stores_text_without_token_ids_or_masks(prepared):
    _, _, path = prepared
    row = json.loads(path.read_text(encoding='utf-8'))
    assert 'tokens' not in row and 'mask' not in row, 'HellaSwag must be tokenized at evaluation time'
    assert CONTEXT in row.values() and ENDINGS in row.values()

def test_hellaswag_reuses_one_file_with_two_tokenizers(prepared, tmp_path, monkeypatch):
    config, first, path = prepared
    second = local_tokenizer(tmp_path / 'second', [('h', 'e'), (' ', 's')])
    assert first.vocab_size == second.vocab_size
    assert len(first.encode(CONTEXT)) != len(second.encode(CONTEXT))
    original = path.read_bytes()
    for tokenizer in (first, second):
        check_evaluation(config, tokenizer, monkeypatch)
        assert path.read_bytes() == original

def test_hellaswag_keeps_a_space_before_the_ending(tmp_path, monkeypatch, tokenizer):
    # Keep the existing SmolLM2 regression alongside the offline cases.
    config = prepare(tmp_path, monkeypatch, tokenizer)
    check_evaluation(config, tokenizer, monkeypatch)
