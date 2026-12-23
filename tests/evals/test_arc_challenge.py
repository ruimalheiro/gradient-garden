import json
import pytest
import torch

from types import SimpleNamespace
from datasets_preparation.evals import prepare_arc_challenge_dataset as arc
from evals.multiple_choice import estimate_best_candidate_index_from_logits, load_multiple_choice_eval_file
from evals.tasks import EvalTask


# ARC-Challenge validation item Mercury_7103565.
ARC_QUESTION = (
    'High-pressure systems stop air from rising into the colder regions of the '
    'atmosphere where water can condense. What will most likely result if a '
    'high-pressure system remains in an area for a long period of time?'
)
ARC_CHOICES = ['fog', 'rain', 'drought', 'tornado']


@pytest.fixture
def prepare_arc(tmp_path, monkeypatch, tokenizer):
    paths = SimpleNamespace(arc_challenge_path=tmp_path, data_filename='data.jsonl')
    config = SimpleNamespace(
        paths=SimpleNamespace(evals=paths),
        third_party=SimpleNamespace(hf_token=None),
    )

    def prepare(answers):
        row = {
            'question': ARC_QUESTION,
            'choices': {'text': answers, 'label': list('ABCD')},
            'answerKey': 'C',
        }
        monkeypatch.setattr(arc, 'load_dataset', lambda *args, **kwargs: [row])
        arc.prepare_arc_challenge_dataset(config=config, num_proc=1)

        path = tmp_path / paths.data_filename
        raw = json.loads(path.read_text(encoding='utf-8'))
        assert 'tokens' not in raw and 'mask' not in raw
        assert all(raw[key] == value for key, value in row.items())

        example, = load_multiple_choice_eval_file(
            filepath=path,
            ddp=False,
            is_master_process=True,
            tokenizer=tokenizer,
            task=EvalTask.ARC_CHALLENGE,
        )
        return example

    return prepare

@pytest.mark.parametrize(
    'answers',
    [ARC_CHOICES, ['dense fog', 'rain', 'a prolonged drought', 'tornado']],
    ids=['single-token', 'mixed-length'],
)
def test_arc_scores_the_whole_answer(tokenizer, prepare_arc, answers):
    example = prepare_arc(answers)
    assert example['valid']
    assert example['label_index'] == 2
    prompt = tokenizer.encode(f'Question: {ARC_QUESTION}\nAnswer:')
    for i, answer in enumerate(answers):
        tokens = example['tokens'][i]
        suffix = tokenizer.encode(' ' + answer)
        padding = len(tokens) - len(prompt) - len(suffix)
        assert tokens[:len(prompt) + len(suffix)].tolist() == prompt + suffix
        assert example['mask'][i].tolist() == [0] * len(prompt) + [1] * len(suffix) + [0] * padding
        scored = tokens[example['mask'][i].bool()]
        expected = f'Question: {ARC_QUESTION}\nAnswer: {answer}'
        assert tokenizer.decode(tokens.tolist(), skip_special_tokens=True) == expected
        assert tokenizer.decode(scored.tolist()) == ' ' + answer

def test_arc_logits_favoring_drought_pick_c(tokenizer, prepare_arc):
    example = prepare_arc(ARC_CHOICES)
    tokens = example['tokens']
    drought_id, = tokenizer.encode(' drought')
    logits = torch.zeros(*tokens.shape, tokenizer.vocab_size)
    # All four candidates get identical predictions. Only C contains this answer token.
    logits[:, :, drought_id] = 10.0
    assert estimate_best_candidate_index_from_logits(tokens, example['mask'], logits) == 2
