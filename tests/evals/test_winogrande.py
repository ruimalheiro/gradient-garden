import json
from types import SimpleNamespace
from datasets_preparation.evals import prepare_winogrande_dataset as winogrande
from evals.multiple_choice import load_multiple_choice_eval_file
from evals.tasks import EvalTask


def test_winogrande_scores_the_same_suffix_for_both_options(tmp_path, monkeypatch, tokenizer):
    row = {'sentence': 'The _ is soft.', 'option1': 'blue bag', 'option2': 'wood', 'answer': '1'}
    paths = SimpleNamespace(winogrande_path=tmp_path, data_filename='data.jsonl')
    config = SimpleNamespace(
        paths=SimpleNamespace(evals=paths),
        third_party=SimpleNamespace(hf_token=None),
    )

    monkeypatch.setattr(winogrande, 'load_dataset', lambda *args, **kwargs: [row])
    winogrande.prepare_winogrande_dataset(config=config, num_proc=1)

    path = tmp_path / paths.data_filename
    raw = json.loads(path.read_text(encoding='utf-8'))
    assert 'tokens' not in raw and 'mask' not in raw
    assert all(raw[key] == value for key, value in row.items())

    example, = load_multiple_choice_eval_file(
        filepath=path,
        ddp=False,
        is_master_process=True,
        tokenizer=tokenizer,
        task=EvalTask.WINOGRANDE,
    )

    assert example['valid']
    assert example['label_index'] == 0
    for i, expected in enumerate(['The blue bag is soft.', 'The wood is soft.']):
        tokens = example['tokens'][i]
        scored = tokens[example['mask'][i].bool()]
        assert tokenizer.decode(tokens.tolist(), skip_special_tokens=True) == expected
        assert tokenizer.decode(scored.tolist()) == ' is soft.'

        prefix = tokenizer.encode(expected.removesuffix(' is soft.'))
        suffix = tokenizer.encode(' is soft.')
        padding = len(tokens) - len(prefix) - len(suffix)
        assert tokens[:len(prefix) + len(suffix)].tolist() == prefix + suffix
        assert example['mask'][i].tolist() == [0] * len(prefix) + [1] * len(suffix) + [0] * padding
