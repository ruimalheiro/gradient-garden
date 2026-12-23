import json
import pytest

from evals.custom_sft_smoke.custom_sft_smoke import load_custom_sft_smoke_eval_file
from evals.ifeval.ifeval import load_ifeval_eval_file


@pytest.mark.parametrize(
    'load, fields',
    [
        (load_ifeval_eval_file, {'key': 42, 'instruction_id_list': ['punctuation:no_comma']}),
        (load_custom_sft_smoke_eval_file, {
            'key': 'short_1', 'category': 'short', 'instruction_id_list': ['non_empty'],
        }),
    ],
    ids=['ifeval', 'custom-sft-smoke'],
)
def test_instruction_eval_loads_raw_jsonl(tmp_path, load, fields):
    row = {**fields, 'prompt': 'Say hello.', 'kwargs': [{}]}
    other = {**row, 'prompt': 'Say goodbye.'}
    path = tmp_path / 'data.jsonl'
    path.write_text('\n' + json.dumps(row) + '\n' + json.dumps(other) + '\n', encoding='utf-8')

    example, = load(filepath=path, ddp=False, is_master_process=True, size=1)

    assert example['valid']
    for key, value in row.items():
        assert example[key] == value
