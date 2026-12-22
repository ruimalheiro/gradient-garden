SMOLLM2_TEMPLATE = """
{%- for message in messages -%}
    {{- '<|im_start|>' + message['role'] + '\n' -}}

    {%- if message['role'] == 'assistant' -%}
        {%- generation -%}
            {{- message['content'] + '<|im_end|>' -}}
        {%- endgeneration -%}
    {%- else -%}
        {{- message['content'] + '<|im_end|>' -}}
    {%- endif -%}

    {{- '\n' -}}
{%- endfor -%}
"""

SUPPORTED_TRAINING_TEMPLATES = {
    'HuggingFaceTB/SmolLM2-360M-Instruct': SMOLLM2_TEMPLATE
}
