# Generation and evaluation

[Gradient Garden](../README.md) - [Setup](../README.md#setup) - [Prepare benchmarks](data_preparation.md#prepare-only-benchmarks) - [Recipes and training](training.md)

Run the commands from the repository root with the environment activated. Replace `<run-name>` with the directory name printed by the trainer.

A Gradient Garden checkpoint includes the runtime configuration and data paths. For `evaluate.py`, set `--stage` to the checkpoint's actual training stage. For CPU inference add `--device cpu --dtype fp32`.

## Pretraining checkpoints

Use the last checkpoint from the [debug run](../README.md#quick-start). The prompts file is a JSON list of strings. The first command generates text. The second runs the three multiple-choice benchmarks prepared by the same recipe.

```bash
CHECKPOINT="runs/pretraining/tendril/<run-name>/checkpoints/model_19.pt"

python generate.py --checkpoint "$CHECKPOINT" \
  --prompts examples/prompts/pretraining.example.json --max-gen-len 160 --use-kv-cache

python evaluate.py --checkpoint "$CHECKPOINT" --stage pretraining \
  --hellaswag --winogrande --arc-challenge --batch-size 8
```

Each candidate occupies a batch row. Use a batch size at least as large as the largest number of choices. Add `--validation` to measure validation loss and perplexity. The [checkpoint comparison](../README.md#compare-two-checkpoints) uses five batches to check the workflow. Omit `--validation-steps` to evaluate the full validation split.

## Instruction checkpoints

The [instruct debug recipe](../recipes/instruct/debug.yaml) saves its last checkpoint at step 9. Use the [instruction prompts](../examples/prompts/instruct.example.json) with `--instruct`. The last command starts the interactive chat server.

```bash
CHECKPOINT="runs/instruct/tendril/<run-name>/checkpoints/model_9.pt"

python generate.py --checkpoint "$CHECKPOINT" --instruct \
  --prompts examples/prompts/instruct.example.json

python evaluate.py --checkpoint "$CHECKPOINT" --stage instruct \
  --ifeval-no-external --custom-sft-smoke

python gradio_serve.py --checkpoint "$CHECKPOINT"
```

The evaluation CLI supports validation and multiple-choice tasks for `pretraining` and `instruct`. The two instruction-following evaluations require `instruct`.

## Hugging Face checkpoints

`generate.py`, `evaluate.py` and `gradio_serve.py` also accept `--hf-checkpoint`. When evaluating an external checkpoint, supply a data directory for each selected task. This example uses the [benchmark-only recipe](data_preparation.md#prepare-only-benchmarks) and the same tokenizer that prepared those examples.

```bash
python evaluate.py --hf-checkpoint HuggingFaceTB/SmolLM2-360M \
  --stage pretraining --batch-size 8 \
  --hellaswag --hellaswag-path datasets/evals/hellaswag \
  --arc-challenge --arc-challenge-path datasets/evals/arc_challenge
```

Use `python evaluate.py --help` for the remaining path options.

Direct Hugging Face checkpoints use their native prompt format.
Gradient Garden checkpoints use the prompt format saved during training.

Standalone validation requires a completed dataset preparation with
compatible tokenizer metadata.
