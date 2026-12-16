import pytest

from datasets_preparation.prepare_dpo_dataset import adapt_anthropic_hh_rlhf


def _adapt(chosen, rejected):
    return adapt_anthropic_hh_rlhf(
        {'chosen': chosen, 'rejected': rejected},
        transforms={},
    )

def test_hh_rlhf_keeps_shared_history_and_only_the_final_replies():
    history = (
        '\n\nHuman: Pick a country.'
        '\n\nAssistant: France.'
        '\n\nHuman: What is its capital?'
    )
    pair = _adapt(
        history + '\n\nAssistant: Paris.',
        history + '\n\nAssistant: London.',
    )

    assert pair == {
        'prompt': [
            {'role': 'user', 'content': 'Pick a country.'},
            {'role': 'assistant', 'content': 'France.'},
            {'role': 'user', 'content': 'What is its capital?'},
        ],
        'chosen': 'Paris.',
        'rejected': 'London.',
    }

@pytest.mark.parametrize(
    'chosen_prompt,rejected_prompt',
    [
        pytest.param(
            '\n\nHuman: What is the capital of France?',
            '\n\nHuman: What is the capital of England?',
            id='different-user-question',
        ),
        pytest.param(
            '\n\nHuman: Pick a country.\n\nAssistant: France.\n\nHuman: What is its capital?',
            '\n\nHuman: Pick a country.\n\nAssistant: England.\n\nHuman: What is its capital?',
            id='same-last-question-different-history',
        ),
    ],
)
def test_hh_rlhf_filters_replies_to_different_prompts(chosen_prompt, rejected_prompt):
    pair = _adapt(
        chosen_prompt + '\n\nAssistant: Paris.',
        rejected_prompt + '\n\nAssistant: London.',
    )

    # An empty prompt lets the existing preparation filter discard the pair.
    assert not pair['prompt']

@pytest.mark.parametrize('missing_side', ['chosen', 'rejected'])
def test_hh_rlhf_filters_missing_assistant_reply_without_crashing(missing_side):
    question = '\n\nHuman: What is the capital of France?'
    doc = {
        'chosen': question + '\n\nAssistant: Paris.',
        'rejected': question + '\n\nAssistant: London.',
    }
    doc[missing_side] = question

    pair = _adapt(**doc)
    assert not pair['prompt']

def test_hh_rlhf_never_reuses_an_earlier_reply_as_the_rejected_answer():
    history = (
        '\n\nHuman: Pick a country.'
        '\n\nAssistant: France.'
        '\n\nHuman: What is its capital?'
    )
    # The rejected transcript stops at the last user question.
    pair = _adapt(history + '\n\nAssistant: Paris.', history)
    assert not pair['prompt']
