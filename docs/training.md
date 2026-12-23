# Recipes and training

[Gradient Garden](../README.md) - [Setup](../README.md#setup) - [Data preparation](data_preparation.md) - [Distributed training](distributed_training.md)

Run the commands from the repository root with the environment activated. The [quick start](../README.md#quick-start) shows how to prepare data and train a model with a single recipe.

## Configure a run

Start with a [recipe for your stage](../README.md#recipes). Check that `config.training.stage` is set to `pretraining`, `instruct` or `dpo`. Save local changes in a `*.local.yaml` file.

| Section | What belongs here |
| --- | --- |
| [`config`](../config.py) | Model, tokenizer, paths, training stage, precision, batch sizes, optimizers, evaluation schedules and checkpoints |
| [`data`](../recipes/config.py) | Preparation seed, data sources, mixing strategy, split settings and benchmarks to prepare |

Pass the same recipe to both commands. `prepare_datasets.py` uses both sections. `train.py` reads `config` and loads prepared data from the configured paths.

The preparation seed is `data.seed`. The training seed is `config.training.seed`. Set both explicitly when comparing runs. The debug recipes use 42 for both.

## Model and tokenizer compatibility

Each model architecture defines its supported tokenizers. Compatibility
is validated during dataset preparation and training.

| Architecture | Model | Supported tokenizer |
| --- | --- | --- |
| Tendril | - | HuggingFaceTB/SmolLM2-360M |
| TendrilMoE | - | HuggingFaceTB/SmolLM2-360M |
| HF wrapper | HuggingFaceTB/SmolLM2-360M | HuggingFaceTB/SmolLM2-360M |
| HF wrapper | HuggingFaceTB/SmolLM2-360M-Instruct | HuggingFaceTB/SmolLM2-360M-Instruct |

The `config.tokenizer.prompt_format` setting supports two strategies.

- `gradient_garden` (default) uses the Gradient Garden prompt format.
- `hugging_face` uses the tokenizer's native prompt format.

Pretraining is independent of the prompt format.

SFT and DPO require explicit support for native training templates.
Currently, only `HuggingFaceTB/SmolLM2-360M-Instruct` supports native
formatting for these stages.

See [supported training templates](../tokenization/prompt_templates.py).

## Estimate a token target

For pretraining or SFT, the estimator builds the model to count parameters and exits before preparing data. DPO has no token estimate.

```bash
RECIPE=recipes/pretraining/debug.yaml
python prepare_datasets.py --recipe "$RECIPE" --estimate-token-target
```

## Resume training

By default, checkpoints live under `runs/<stage>/<architecture>/<run-name>/checkpoints/`. Use the original recipe and the checkpoint from which you want to continue. This single-GPU example resumes the debug run from its first saved update. Replace `<run-name>` with the directory name printed by the trainer.

```bash
RECIPE=recipes/pretraining/debug.yaml
CHECKPOINT="runs/pretraining/tendril/<run-name>/checkpoints/model_0.pt"
python train.py --recipe "$RECIPE" --checkpoint "$CHECKPOINT"
```

For a run split across jobs, enable `config.checkpointing.save_checkpoints` and set `config.training.max_steps_per_run`. For example, a run with 20 total steps and a limit of 5 steps per invocation can finish in four jobs. Pass the last saved checkpoint to each subsequent job.

| Option | Effect |
| --- | --- |
| `--micro-batch-size N` | Override the per-device microbatch size for this invocation. |
| `--start-step N` | Override the starting step. The usual resume point is the saved step plus one. |
| `--reset-optimizers` | Start with fresh optimizer state. |
| `--reset-dataloaders` | Discard the saved data loader positions. |
| `--reset-validation-history` | Reset the last and best validation losses. |

## Change training stages

When changing training stages, prepare the new stage's data first. Use the new recipe and the previous stage's checkpoint. The [trainer](../engine/trainer.py) starts the new stage at step zero by default and resets the optimizer, data loaders and validation history.

Once you have a checkpoint, you can [generate samples or run evaluations](evaluation.md).
