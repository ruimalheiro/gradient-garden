import pytest

from datasets import Dataset
from engine.dataloaders.dpo_dataloader import DirectPreferenceOptimizationDataLoader


IGNORE = -100
EOS = 0
PROMPT = [0, 10, 11, 12, 13, 14]


def _example(chosen, rejected):
    row = {'prompt_input_ids': PROMPT}
    for side, answer in [('chosen', chosen), ('rejected', rejected)]:
        row[f'{side}_input_ids'] = PROMPT + answer + [EOS]
        # The last prompt token predicts the first answer token.
        row[f'{side}_labels'] = [IGNORE] * (len(PROMPT) - 1) + answer + [EOS, IGNORE]
    return row

def _batch(monkeypatch, rows):
    dataset = Dataset.from_list(rows)
    monkeypatch.setattr('datasets.load_from_disk', lambda path: dataset)
    loader = DirectPreferenceOptimizationDataLoader(
        batch_size=len(rows), sequence_length=8, is_master_process=True,
        ddp_rank=0, ddp_world_size=1, data_root='unused', split='train',
        use_shuffle=False, pad_id=EOS, drop_last=False,
        number_of_cpu_processes=1, ignore_index=IGNORE,
    )
    return loader.next_batch()

def _check_side(side, row, prompt, answer):
    inputs, labels, mask = side
    tokens = prompt + answer + [EOS]
    targets = [IGNORE] * (len(prompt) - 1) + answer + [EOS, IGNORE]
    padding = 8 - len(tokens)
    assert inputs[row].tolist() == tokens + [EOS] * padding
    assert labels[row].tolist() == targets + [IGNORE] * padding
    assert mask[row].tolist() == [1] * len(tokens) + [0] * padding

@pytest.mark.parametrize(
    'chosen,rejected,expected_prompt',
    [
        pytest.param([21], [31], PROMPT, id='both-fit-exactly'),
        pytest.param([21], [31, 32, 33], PROMPT[2:], id='only-rejected-too-long'),
        pytest.param([21, 22, 23], [31], PROMPT[2:], id='only-chosen-too-long'),
        pytest.param([21, 22], [31, 32, 33], PROMPT[2:], id='both-too-long'),
        pytest.param([21], [31, 32, 33, 34, 35, 36], PROMPT[-1:], id='one-prompt-token-left'),
    ],
)
def test_dpo_preserves_a_shared_prompt_and_both_complete_answers(
    monkeypatch, chosen, rejected, expected_prompt,
):
    # A shorter pair in the same batch must keep its own full prompt.
    batch = _batch(monkeypatch, [_example(chosen, rejected), _example([41], [51])])
    _check_side(batch[:3], 0, expected_prompt, chosen)
    _check_side(batch[3:], 0, expected_prompt, rejected)
    _check_side(batch[:3], 1, PROMPT, [41])
    _check_side(batch[3:], 1, PROMPT, [51])

@pytest.mark.parametrize('long_side', ['chosen', 'rejected'])
def test_dpo_rejects_a_pair_if_no_prompt_token_can_fit(monkeypatch, long_side):
    # Seven answer tokens plus EOS fill the entire context. The model would
    # lose the position responsible for predicting the first answer token.
    answers = {'chosen': [21], 'rejected': [31]}
    answers[long_side] = [61, 62, 63, 64, 65, 66, 67]
    with pytest.raises(ValueError):
        _batch(monkeypatch, [_example(**answers)])
