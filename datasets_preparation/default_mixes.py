DEFAULT_PRETRAINING_MIX = {
    'seed': 42,
    'datasets_common_settings': {
        'shard_size': 100_000_000,
        'mix_strategy': 'legacy_interleave',
        'interleave_stopping_strategy': 'first_exhausted'
    },
    'datasets': {
        'HuggingFaceFW/fineweb-edu': {
            'sample-10BT': {
                'weight': 1.0,
                'transforms': {}
            }
        }
    }
}

DEFAULT_INSTRUCT_MIX = {
    'seed': 42,
    'datasets_common_settings': {
        'mix_strategy': 'legacy_interleave',
        'interleave_stopping_strategy': 'first_exhausted'
    },
    'datasets': {
        'HuggingFaceH4/ultrachat_200k': {
            'default': {
                'weight': 1.0,
                'transforms': {}
            }
        }
    }
}

DEFAULT_DPO_MIX = {
    'seed': 42,
    'datasets_common_settings': {
        'mix_strategy': 'legacy_interleave',
        'interleave_stopping_strategy': 'first_exhausted'
    },
    'datasets': {
        'Anthropic/hh-rlhf': {
            'default': {
                'weight': 1.0,
                'transforms': {}
            }
        }
    }
}
