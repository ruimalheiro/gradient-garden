from enum import Enum


class EvalTask(str, Enum):
    HELLASWAG = 'hellaswag'
    WINOGRANDE = 'winogrande'
    ARC_CHALLENGE = 'arc_challenge'
    IFEVAL_NO_EXTERNAL = 'ifeval_no_external'
    CUSTOM_SFT_SMOKE = 'custom_sft_smoke'
