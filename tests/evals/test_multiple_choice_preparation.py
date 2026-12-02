import pytest
import torch

from types import SimpleNamespace
from datasets_preparation.evals.prepare_arc_challenge_dataset import prepare_arc_challenge_dataset
from datasets_preparation.evals.prepare_hellaswag_dataset import prepare_hellaswag_dataset
from datasets_preparation.evals.prepare_winogrande_dataset import prepare_winogrande_dataset
from evals.multiple_choice import estimate_best_candidate_index_from_logits, load_multiple_choice_eval_file


# ARC-Challenge validation item Mercury_7103565.
ARC_QUESTION = (
    'High-pressure systems stop air from rising into the colder regions of the '
    'atmosphere where water can condense. What will most likely result if a '
    'high-pressure system remains in an area for a long period of time?'
)
ARC_CHOICES = ['fog', 'rain', 'drought', 'tornado']


@pytest.fixture
def prepare_one(tmp_path, monkeypatch, tokenizer):
    paths = SimpleNamespace(
        arc_challenge_path=tmp_path,
        hellaswag_path=tmp_path,
        winogrande_path=tmp_path,
        data_filename='data.jsonl',
    )
    config = SimpleNamespace(
        paths=SimpleNamespace(evals=paths),
        tokenizer=SimpleNamespace(checkpoint_path=None, huggingface_tokenizer=True),
        prompts=SimpleNamespace(system_prompt=''),
        third_party=SimpleNamespace(hf_token=None),
    )

    def prepare(prepare_dataset, raw_example):
        # Only the dataset source and tokenizer construction are replaced.
        module = prepare_dataset.__module__
        monkeypatch.setattr(f'{module}.init_tokenizer', lambda **kwargs: tokenizer)
        monkeypatch.setattr(f'{module}.load_dataset', lambda *args, **kwargs: [raw_example])
        prepare_dataset(config=config, num_proc=1)
        example, = load_multiple_choice_eval_file(
            filepath=tmp_path / paths.data_filename,
            ddp=False,
            is_master_process=True,
            pad_token_id=tokenizer.pad_id,
        )
        return example

    return prepare

def _assert_candidate(tokenizer, example, index, context, continuation):
    tokens = example['tokens'][index]
    selected = tokens[example['mask'][index].bool()]
    assert tokenizer.decode(tokens.tolist(), skip_special_tokens=True) == context + continuation
    # Keep special tokens here so accidentally scoring padding also fails.
    assert tokenizer.decode(selected.tolist()) == continuation

def _arc_row(answers):
    return {
        'question': ARC_QUESTION,
        'choices': {'text': answers, 'label': list('ABCD')},
        'answerKey': 'C',
    }

@pytest.mark.parametrize(
    'answers',
    [ARC_CHOICES, ['dense fog', 'rain', 'a prolonged drought', 'tornado']],
    ids=['single-token', 'mixed-length'],
)
def test_arc_scores_the_whole_answer(tokenizer, prepare_one, answers):
    example = prepare_one(prepare_arc_challenge_dataset, _arc_row(answers))
    assert example['label_index'] == 2
    for i, answer in enumerate(answers):
        _assert_candidate(tokenizer, example, i, f'Question: {ARC_QUESTION}\nAnswer:', ' ' + answer)

def test_arc_logits_favoring_drought_pick_c(tokenizer, prepare_one):
    example = prepare_one(prepare_arc_challenge_dataset, _arc_row(ARC_CHOICES))
    tokens = example['tokens']
    drought_id, = tokenizer.encode(' drought')
    logits = torch.zeros(*tokens.shape, tokenizer.vocab_size)
    # All four candidates get identical predictions. Only C contains this answer token.
    logits[:, :, drought_id] = 10.0
    assert estimate_best_candidate_index_from_logits(tokens, example['mask'], logits) == 2

def test_hellaswag_keeps_a_space_before_the_ending(tokenizer, prepare_one):
    context = 'On the roof, he'
    endings = ['is using a tool.', 'sets a tile down.', 'looks up.', 'runs.']
    example = prepare_one(prepare_hellaswag_dataset, {'ctx': context, 'endings': endings, 'label': '1'})
    assert example['label_index'] == 1
    for i, ending in enumerate(endings):
        _assert_candidate(tokenizer, example, i, context, ' ' + ending)

def test_winogrande_scores_the_same_suffix_for_both_options(tokenizer, prepare_one):
    row = {'sentence': 'The _ is soft.', 'option1': 'blue bag', 'option2': 'wood', 'answer': '1'}
    example = prepare_one(prepare_winogrande_dataset, row)
    assert example['label_index'] == 0
    _assert_candidate(tokenizer, example, 0, 'The blue bag', ' is soft.')
    _assert_candidate(tokenizer, example, 1, 'The wood', ' is soft.')

def test_scorer_uses_the_logit_before_the_scored_token():
    tokens = torch.tensor([[1, 2, 0], [1, 3, 0]])
    mask = torch.tensor([[0, 1, 0], [0, 1, 0]])
    logits = torch.zeros(2, 3, 4)
    logits[:, 0, 3] = 10.0  # The prompt predicts the second candidate's answer.
    logits[:, 1, 2] = 10.0  # Reading one position too late would choose the first.
    assert estimate_best_candidate_index_from_logits(tokens, mask, logits) == 1

@pytest.mark.parametrize('mask_row', [[0, 0], [1, 0]], ids=['empty', 'first-position-only'])
def test_scorer_rejects_example_with_no_predictable_target(mask_row):
    tokens = torch.tensor([[1, 2], [1, 3]])
    mask = torch.tensor([mask_row, mask_row])
    logits = torch.zeros(2, 2, 4)
    with pytest.raises(ValueError):
        estimate_best_candidate_index_from_logits(tokens, mask, logits)
