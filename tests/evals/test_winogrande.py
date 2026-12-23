from types import SimpleNamespace
from datasets_preparation.evals import prepare_winogrande_dataset as winogrande
from evals.multiple_choice import load_multiple_choice_eval_file


def test_winogrande_scores_the_same_suffix_for_both_options(tmp_path, monkeypatch, tokenizer):
    row = {'sentence': 'The _ is soft.', 'option1': 'blue bag', 'option2': 'wood', 'answer': '1'}
    paths = SimpleNamespace(winogrande_path=tmp_path, data_filename='data.jsonl')
    config = SimpleNamespace(
        paths=SimpleNamespace(evals=paths),
        tokenizer=SimpleNamespace(checkpoint_path=None, huggingface_tokenizer=True, prompt_format=None),
        prompts=SimpleNamespace(system_prompt=''),
        third_party=SimpleNamespace(hf_token=None),
    )

    monkeypatch.setattr(winogrande, 'init_tokenizer', lambda **kwargs: tokenizer)
    monkeypatch.setattr(winogrande, 'load_dataset', lambda *args, **kwargs: [row])
    winogrande.prepare_winogrande_dataset(config=config, num_proc=1)
    example, = load_multiple_choice_eval_file(
        filepath=tmp_path / paths.data_filename,
        ddp=False,
        is_master_process=True,
        pad_token_id=tokenizer.pad_id,
    )

    assert example['label_index'] == 0
    for i, expected in enumerate(['The blue bag is soft.', 'The wood is soft.']):
        tokens = example['tokens'][i]
        scored = tokens[example['mask'][i].bool()]
        assert tokenizer.decode(tokens.tolist(), skip_special_tokens=True) == expected
        assert tokenizer.decode(scored.tolist()) == ' is soft.'

        first_scored = example['mask'][i].nonzero()[0].item()
        context = expected.removesuffix(' is soft.')
        assert tokens[:first_scored].tolist() == tokenizer.encode(context)
