import pytest

from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from transformers import AutoTokenizer
from config import TokenizerPromptFormat
from tokenization.tokenizer import init_tokenizer


GG = TokenizerPromptFormat.GRADIENT_GARDEN
NATIVE = TokenizerPromptFormat.HUGGING_FACE
IGNORE = -7  # Detect accidental hardcoding of -100.
BASE = 'HuggingFaceTB/SmolLM2-360M'
BAD_TEMPLATE = r'(?i)template|unsupported|unverified|incompatible'


@dataclass(frozen=True)
class NativeTemplate:
    checkpoint: str
    revision: str
    end_token: str
    # Answers whose leading whitespace shares a token with the assistant header.
    ambiguous_answers: tuple[str, ...] = ()

NATIVE_TEMPLATES = (
    NativeTemplate(
        checkpoint='HuggingFaceTB/SmolLM2-360M-Instruct',
        revision='a10cc1512eabd3dde888204e902eca88bddb4951',
        end_token='<|im_end|>',
        ambiguous_answers=('\n\nCat', '  Cat'),
    ),
)

@lru_cache(maxsize=None)
def original(case):
    return AutoTokenizer.from_pretrained(case.checkpoint, revision=case.revision)

@pytest.fixture(params=NATIVE_TEMPLATES, ids=lambda case: case.checkpoint.split('/')[-1])
def template(request):
    return request.param

def modified_reference(case):
    other = deepcopy(original(case))
    other.chat_template = 'Different format\n' + other.chat_template
    return other

@pytest.fixture
def local_tokenizer(tmp_path, monkeypatch):
    """Keep the checkpoint ID visible to the application and isolate the reference."""
    def load(case, *, path=None, prompt_format=NATIVE, change_template=False):
        source = modified_reference(case) if change_template else original(case)
        monkeypatch.chdir(tmp_path)
        path = path or case.checkpoint
        source.save_pretrained(path)
        return init_tokenizer(path=path, system_prompt='Default', prompt_format=prompt_format)

    return load

def message(role, text):
    return {'role': role, 'content': text}

def history():
    # The same content occurs in two roles. Searching for answer text gives the wrong span.
    return [message('system', 'Reply briefly.'), message('user', 'Cat'),
            message('assistant', 'Cat'), message('user', 'Why?')]

def native_ids(case, chat, *, generate=False):
    return original(case).apply_chat_template(
        chat, tokenize=True, add_generation_prompt=generate, return_dict=False,
    )

def native_targets(case, chat, *, final_only=False):
    """Locate each answer using the native generation prefix and its end-of-turn marker."""
    ref = original(case)
    ids = native_ids(case, chat)
    labels = [IGNORE] * len(ids)
    marker = ref.convert_tokens_to_ids(case.end_token)
    assert ref.convert_ids_to_tokens(marker) == case.end_token
    for i, turn in enumerate(chat):
        if turn['role'] != 'assistant' or (final_only and i != len(chat) - 1):
            continue
        prefix = native_ids(case, chat[:i], generate=True)
        start = len(prefix)
        assert ids[:start] == prefix, 'Positive fixture has an ambiguous assistant boundary'
        # These examples never contain a literal end marker in the answer.
        stop = ids.index(marker, start) + 1
        assert ref.decode(ids[start:stop - 1]) == turn['content']
        labels[start - 1:stop - 1] = ids[start:stop]
    return ids, labels

def test_native_inference_matches_original_at_every_turn(template, local_tokenizer):
    active = local_tokenizer(template)
    chat = history()
    for stop in (2, 4):
        assert active.encode_chat_prompt(chat[:stop]) == native_ids(
            template, chat[:stop], generate=True,
        )

@pytest.mark.parametrize('stage', ['sft', 'dpo'])
def test_explicit_gg_uses_gg_even_with_native_template(template, local_tokenizer, stage):
    active = local_tokenizer(template, prompt_format=GG)
    ref = original(template)
    system, user, answer = 'Guide', 'Cat or dog?', 'Cat'
    prompt = [message('system', system), message('user', user)]
    prefix = [ref.bos_token_id]
    for piece in ('System: ', system + '\n', 'User: ', user + '\n', 'Assistant: '):
        prefix.extend(ref.encode(piece, add_special_tokens=False))
    assert active.encode_chat_prompt(prompt) == prefix

    def check_reply(ids, labels, text):
        target = ref.encode(text, add_special_tokens=False) + [ref.eos_token_id]
        assert ids == prefix + target
        assert labels == [IGNORE] * (len(prefix) - 1) + target + [IGNORE]

    if stage == 'sft':
        ids, labels = active.encode_instruct_chat(
            conversation=[prompt[1], message('assistant', answer)],
            system_prompt=system, ignore_index=IGNORE,
        )
        check_reply(ids, labels, answer)
    else:
        prompt_ids, good, good_labels, bad, bad_labels = active.encode_instruct_chat_dpo(
            conversation=[prompt[1]], chosen=answer, rejected='Dog',
            system_prompt=system, ignore_index=IGNORE,
        )
        assert prompt_ids == prefix
        check_reply(good, good_labels, answer)
        check_reply(bad, bad_labels, 'Dog')

@pytest.mark.parametrize('trim', [False, True], ids=['full', 'trim-oldest-pair'])
def test_native_sft_every_turn_matches_original_template(template, local_tokenizer, trim):
    active = local_tokenizer(template)
    chat = [*history(), message('assistant', 'They purr. \U0001f408\n')]
    expected_ids, expected_labels = native_targets(template, chat)
    messages = chat[1:]
    if trim:
        messages = [message('user', 'old ' * 40), message('assistant', 'old'), *messages]
    ids, labels = active.encode_instruct_chat(
        conversation=messages, system_prompt=chat[0]['content'], ignore_index=IGNORE,
        max_seq_len=len(expected_ids) if trim else None, trim_to_context=trim,
    )
    assert ids == expected_ids, 'SFT changed the original template IDs'
    assert labels == expected_labels, 'Supervise each answer and its end marker exactly once'
    for i in (2, 4):
        prefix = active.encode_chat_prompt(chat[:i])
        assert ids[:len(prefix)] == prefix
        assert labels[len(prefix) - 1] == ids[len(prefix)]

def test_native_dpo_shares_prefix_and_scores_only_final_answer(template, local_tokenizer):
    active = local_tokenizer(template)
    chat = history()
    chosen, rejected = 'They purr.', 'They bark.'
    prompt, good, good_labels, bad, bad_labels = active.encode_instruct_chat_dpo(
        conversation=chat[1:], system_prompt=chat[0]['content'],
        chosen=chosen, rejected=rejected, ignore_index=IGNORE,
    )
    assert prompt == native_ids(template, chat, generate=True)
    assert prompt == active.encode_chat_prompt(chat)
    for answer, ids, labels in [(chosen, good, good_labels), (rejected, bad, bad_labels)]:
        assert ids[:len(prompt)] == prompt
        assert (ids, labels) == native_targets(
            template, [*chat, message('assistant', answer)], final_only=True,
        )

def test_missing_template_allows_raw_text_but_rejects_chat(template, tmp_path, monkeypatch):
    ref = original(template)
    raw = deepcopy(ref)
    raw.chat_template = None
    monkeypatch.chdir(tmp_path)
    raw.save_pretrained(BASE)
    active = init_tokenizer(path=BASE, system_prompt='Guide', prompt_format=NATIVE)
    assert active.encode('Cat') == ref.encode('Cat', add_special_tokens=False)
    with pytest.raises(ValueError, match=BAD_TEMPLATE):
        active.encode_chat_prompt([message('user', 'Cat')])

@pytest.mark.parametrize('stage', ['sft', 'dpo'])
@pytest.mark.parametrize('same_id', [False, True], ids=['unregistered', 'changed-at-same-id'])
def test_unverified_template_cannot_silently_train_with_gg(
    template, local_tokenizer, same_id, stage,
):
    path = template.checkpoint if same_id else BASE
    active = local_tokenizer(template, path=path, change_template=True)
    chat = history()
    # The inference template still works. This does not certify its training masks.
    expected = modified_reference(template)
    assert active.encode_chat_prompt(chat) == expected.apply_chat_template(
        chat, tokenize=True, add_generation_prompt=True, return_dict=False,
    )
    with pytest.raises(ValueError, match=BAD_TEMPLATE):
        if stage == 'sft':
            active.encode_instruct_chat(
                conversation=[*chat[1:], message('assistant', 'Cat')], ignore_index=IGNORE,
            )
        else:
            active.encode_instruct_chat_dpo(
                conversation=chat[1:], chosen='Cat', rejected='Dog', ignore_index=IGNORE,
            )

@pytest.mark.parametrize('case, answer', [
    pytest.param(case, answer, id=f'{case.checkpoint.split("/")[-1]}-{answer!r}')
    for case in NATIVE_TEMPLATES for answer in case.ambiguous_answers
])
def test_native_sft_rejects_token_crossing_assistant_header(case, answer, local_tokenizer):
    active = local_tokenizer(case)
    prompt = [message('system', 'Default'), message('user', 'Cat')]
    chat = [*prompt, message('assistant', answer)]
    prefix = native_ids(case, prompt, generate=True)
    assert native_ids(case, chat)[:len(prefix)] != prefix, 'Fixture must cross the header boundary'
    with pytest.raises(ValueError, match=r'(?i)boundar|prefix|align|mask|overlap|span'):
        active.encode_instruct_chat(conversation=chat[1:], ignore_index=IGNORE)
