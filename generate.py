import argparse
import torch
import gc

from logger import logger
from engine.checkpoints import (
    load_checkpoint_for_inference,
    load_shallow_hf_checkpoint_for_inference
)
from utils import (
    load_json_file,
    set_seed,
    build_output_path_for_run,
    save_json_file
)
from inference.runtime import prepare_runtime_for_inference
from inference.generation import generate_and_decode
from cli.common import (
    validate_file_path,
    validate_input_prompts_list,
    add_generation_args,
    validate_generation_args,
    add_runtime_args,
    validate_runtime_args,
    add_output_args
)


if __name__ == '__main__':
    logger.set_master(True)

    parser = argparse.ArgumentParser(description='Text Generation Script Options')

    parser.add_argument('--checkpoint', type=str, action='append', default=[], help='Checkpoint file path to load. Can be specified multiple times.')
    parser.add_argument('--hf-checkpoint', type=str, action='append', default=[], help='Hugging Face model id or checkpoint path to load. Can be specified multiple times.')

    parser.add_argument('--prompts', type=str, required=True, help='Path to the prompts file.')

    add_generation_args(parser)
    add_runtime_args(parser)
    add_output_args(parser, default_dir='outputs/generations')

    args = parser.parse_args()

    validate_generation_args(args, parser)
    validate_runtime_args(args, parser)

    if not args.checkpoint and not args.hf_checkpoint:
        parser.error('At least one --checkpoint or --hf-checkpoint must be provided.')

    checkpoints = [{'type': 'checkpoint', 'path': checkpoint} for checkpoint in args.checkpoint]
    checkpoints.extend([{'type': 'hf_checkpoint', 'path': checkpoint} for checkpoint in args.hf_checkpoint])

    validate_file_path(args.prompts, parser)
    prompts = validate_input_prompts_list(load_json_file(args.prompts), parser)

    logger.section(f'\nGeneration')
    logger.info(f'Checkpoints:')
    for checkpoint in checkpoints:
        logger.info(f'- {checkpoint}')

    output_path, name, timestamp = build_output_path_for_run(
        run_name='checkpoint_generation',
        output_file_name=args.output_file_name,
        output_dir=args.output_dir,
        extension='json'
    )

    resolved_device = None
    resolved_dtype = None

    checkpoint_results = []

    for checkpoint in checkpoints:
        checkpoint_type = checkpoint['type']
        checkpoint_path = checkpoint['path']

        logger.info(f'\nGenerating: {checkpoint}')

        if checkpoint_type == 'checkpoint':
            validate_file_path(checkpoint_path, parser)
            checkpoint_data = load_checkpoint_for_inference(checkpoint_path)
        elif checkpoint_type == 'hf_checkpoint':
            checkpoint_data = load_shallow_hf_checkpoint_for_inference(checkpoint_path)

        set_seed(args.seed)

        inference_runtime = prepare_runtime_for_inference(
            checkpoint_data=checkpoint_data,
            dtype=args.dtype,
            device=args.device,
            use_torch_compile=args.use_torch_compile
        )

        if resolved_device is None:
            resolved_device = str(inference_runtime.device)
            resolved_dtype = str(inference_runtime.dtype)

        outputs = generate_and_decode(
            prompts=prompts,
            model=inference_runtime.model,
            tokenizer=inference_runtime.tokenizer,
            max_gen_len=args.max_gen_len,
            temperature=args.temperature,
            top_p=args.top_p,
            repetition_penalty=args.repetition_penalty,
            no_repeat_ngram_size=args.no_repeat_ngram_size,
            full_seq=args.full_seq,
            device=inference_runtime.device,
            dtype=inference_runtime.dtype,
            is_instruct=args.instruct,
            use_kv_cache=args.use_kv_cache,
            batch_size=args.batch_size,
            show_progress=True,
            progress_bar_label='Generating...'
        )

        results = []
        for output in outputs:
            results.append({
                'prompt': output['prompt'],
                'prepared_prompt': output['prepared_prompt'],
                'output': output['result_decoded'],
                'metadata': output['metadata']
            })

        checkpoint_results.append({
            'type': checkpoint_type,
            'checkpoint': checkpoint_path,
            'step': getattr(checkpoint_data, 'step', None),
            'prompt_format': inference_runtime.tokenizer.prompt_format,
            'generations': results
        })

        logger.info('Cleanup...')
        del inference_runtime
        del checkpoint_data

        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    data = {
        'name': name,
        'created_at_utc': timestamp.isoformat(),
        'prompts': args.prompts,
        'config': {
            'max_gen_len': args.max_gen_len,
            'temperature': args.temperature,
            'top_p': args.top_p,
            'repetition_penalty': args.repetition_penalty,
            'no_repeat_ngram_size': args.no_repeat_ngram_size,
            'device': args.device,
            'dtype': args.dtype,
            'resolved_device': resolved_device,
            'resolved_dtype': resolved_dtype,
            'seed': args.seed,
            'batch_size': args.batch_size,
            'use_kv_cache': args.use_kv_cache,
            'use_torch_compile': args.use_torch_compile,
            'full_seq': args.full_seq,
            'instruct': args.instruct
        },
        'checkpoints': checkpoint_results
    }

    logger.info({
        'name': name,
        'created_at_utc': timestamp.isoformat(),
        'prompts': args.prompts,
        'num_prompts': len(prompts),
        'output_path': str(output_path),
        'config': data['config'],
        'checkpoints': checkpoint_results
    }, is_json=True)

    save_json_file(output_path, data, indent=2)
    logger.info(f'Generation outputs saved to: {output_path}')
