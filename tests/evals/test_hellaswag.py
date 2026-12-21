from types import SimpleNamespace
from datasets_preparation.evals import prepare_hellaswag_dataset as hellaswag
from evals.multiple_choice import load_multiple_choice_eval_file


def test_hellaswag_keeps_a_space_before_the_ending(tmp_path, monkeypatch, tokenizer):
    context = 'On the roof, he'
    endings = ['is using a tool.', 'sets a tile down.', 'looks up.', 'runs.']
    row = {'ctx': context, 'endings': endings, 'label': '1'}
    paths = SimpleNamespace(hellaswag_path=tmp_path, data_filename='data.jsonl')
    config = SimpleNamespace(
        paths=SimpleNamespace(evals=paths),
        tokenizer=SimpleNamespace(checkpoint_path=None, huggingface_tokenizer=True, prompt_format=None),
        prompts=SimpleNamespace(system_prompt=''),
        third_party=SimpleNamespace(hf_token=None),
    )

    monkeypatch.setattr(hellaswag, 'init_tokenizer', lambda **kwargs: tokenizer)
    monkeypatch.setattr(hellaswag, 'load_dataset', lambda *args, **kwargs: [row])
    hellaswag.prepare_hellaswag_dataset(config=config, num_proc=1)
    example, = load_multiple_choice_eval_file(
        filepath=tmp_path / paths.data_filename,
        ddp=False,
        is_master_process=True,
        pad_token_id=tokenizer.pad_id,
    )

    assert example['label_index'] == 1
    for i, ending in enumerate(endings):
        tokens = example['tokens'][i]
        scored = tokens[example['mask'][i].bool()]
        assert tokenizer.decode(tokens.tolist(), skip_special_tokens=True) == f'{context} {ending}'
        assert tokenizer.decode(scored.tolist()) == ' ' + ending
