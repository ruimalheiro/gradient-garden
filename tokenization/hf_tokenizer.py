from tokenization.base import BaseTokenizer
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

        template = SUPPORTED_TRAINING_TEMPLATES.get(self.model.name_or_path)

        if template is None:
            raise ValueError(f'Unsupported native training template for {self.model.name_or_path}. You must add support under "tokenization.prompt_templates"')

        encoded = self.model.apply_chat_template(
            [{'role': 'system', 'content': system_prompt}, *messages],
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

        labels = [
            token if supervise else ignore_index
            for token, supervise in zip(tokens, mask, strict=True)
        ]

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
