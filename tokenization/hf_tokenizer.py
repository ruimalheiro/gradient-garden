from tokenization.base import BaseTokenizer, AssistantBoundaryError
from tokenization.prompt_templates import SUPPORTED_TRAINING_TEMPLATES
from transformers import AutoTokenizer
from config import TokenizerPromptFormat


class HFTokenizer(BaseTokenizer):
    def __init__(self, path: str, system_prompt: str, hf_token: str, prompt_format: TokenizerPromptFormat):
        self.model = AutoTokenizer.from_pretrained(path, token=hf_token)
        self.model.model_max_length = int(1e30)
        self.system_prompt = system_prompt

        if self.model.pad_token_id is None:
            self.model.pad_token = self.model.eos_token

        self.pad_id = self.model.pad_token_id
        self.pad_token = self.model.pad_token

        self.vocab_size = len(self.model)

        self.bos_id = self.model.bos_token_id
        self.bos_token = self.model.bos_token
        self.eos_id = self.model.eos_token_id
        self.eos_token = self.model.eos_token

        self.stop_tokens = {self.eos_id}

        self.prompt_format = prompt_format

    def encode(self, text, add_special_tokens=False):
        return self.model.encode(text, add_special_tokens=add_special_tokens)

    def decode(self, tokens, skip_special_tokens=False):
        return self.model.decode(tokens, skip_special_tokens=skip_special_tokens)

    def _encode_messages(self, messages, system_prompt, ignore_index):
        if self.prompt_format == TokenizerPromptFormat.GRADIENT_GARDEN:
            return super()._encode_messages(messages, system_prompt, ignore_index)

        conversation = [{'role': 'system', 'content': system_prompt}, *messages]

        template = SUPPORTED_TRAINING_TEMPLATES.get(self.model.name_or_path)

        if template is None:
            raise ValueError(f'Unsupported native training template for {self.model.name_or_path}. You must add support under "tokenization.prompt_templates"')

        encoded = self.model.apply_chat_template(
            conversation,
            chat_template=template,
            tokenize=True,
            add_generation_prompt=False,
            return_assistant_tokens_mask=True,
            return_dict=True
        )

        tokens = encoded['input_ids']
        mask = encoded['assistant_masks']

        if not any(mask):
            raise ValueError('No assistant tokens were identified.')

        self._validate_assistant_boundaries(conversation, tokens, mask)

        labels = [token if supervise else ignore_index for token, supervise in zip(tokens, mask, strict=True)]

        return tokens, labels[1:] + [ignore_index]

    def encode_instruct_messages_inference(self, messages):
        if self.prompt_format == TokenizerPromptFormat.HUGGING_FACE:
            return self.model.apply_chat_template(
                messages,
                tokenize=True,
                add_generation_prompt=True,
                return_dict=False,
            )

        return super().encode_instruct_messages_inference(messages)

    def _validate_assistant_boundaries(self, chat, tokens, mask):
        # This check can be expensive but ensures correctness.
        turns = [i for i, msg in enumerate(chat) if msg['role'] == 'assistant']

        # Every change from 0 to 1 is the start of a new turn basically
        starts = [i for i, flag in enumerate(mask) if flag and (i == 0 or not mask[i - 1])]
        if len(turns) != len(starts):
            raise ValueError('Expected one mask span per assistant turn.')

        for turn, start in zip(turns, starts, strict=True):
            prefix = self.encode_instruct_messages_inference(chat[:turn])

            if tokens[:start] == prefix:
                continue

            prompt = self.decode(prefix)
            left = self.decode(tokens[:start])
            right = self.decode(tokens[:start + 1])

            if right.startswith(prompt) and len(left) < len(prompt) < len(right):
                raise AssistantBoundaryError('Token crosses assistant boundary.')

            raise ValueError('Training template and inference prefix disagree.')
