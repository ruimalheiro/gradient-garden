# Gradient Garden

Gradient Garden is an open PyTorch codebase for machine learning research. It brings data preparation, model design, training and evaluation together so you can trace an experiment from its inputs to its results.

The goal is to let researchers vary one part of an experiment while holding the others fixed. You might compare two architectures on the same task, change the training objective, or investigate what a frozen model has learned.

[Currently supported](#currently-supported) - [Research direction](#research-direction) - [Setup](#setup) - [Contributing](#contributing)

## Currently supported

| Problem area | Training tasks | Models |
| --- | --- | --- |
| [Language modeling](#language-modeling) | Pretraining, supervised fine-tuning (SFT) and direct preference optimization (DPO) | [Tendril](models/implementations/tendril.py), [TendrilMoE](models/implementations/tendril_moe.py) and the [Hugging Face wrapper](models/implementations/hf_wrapper.py) |

## Research direction

We want contributors to be able to build models, tasks and experiments independently. The proposed design separates four decisions.

| Part | Question | Examples |
| --- | --- | --- |
| Architecture | How does the model process its inputs? | A convolutional network or a transformer |
| Data | What does the model observe? | Images, action sequences or text |
| Task | What objective does the model optimize? | Classification, next-state prediction or next-token prediction |
| Experiment | What question are we testing? | Does a model use the supplied actions to predict motion? |

Each task would specify how to prepare data, build loaders and measure batch size. The shared engine would handle gradient accumulation, distributed execution, precision and checkpointing. A frozen experiment could load a checkpoint and return metrics without constructing a trainer or optimizer.

<details>
<summary>Proposed experiment - Image classification and world modeling on an 8 x 8 grid</summary>

A single pixel moves up, down, left or right. The same trajectories could support three experiments.

1. **Image classification.** Train a model to identify the pixel's current position from one frame.
2. **World modeling.** Give the model a frame and an action. Train it to predict the next position.
3. **Frozen rollouts.** Freeze the world model. Start from a held-out frame, then use each predicted position to construct the next input. Measure position accuracy after 1, 4 and 8 steps.

Does the model actually use the actions? Replay each rollout with actions from a different trajectory, keeping the starting frame and target positions fixed. Compare both runs with a baseline that always predicts the starting position.

</details>

## Setup

Run these commands from the repository root with Python 3.11 or newer.

```bash
python -m venv env
source env/bin/activate
python -m pip install -r requirements.txt
```

Set `HF_TOKEN`, `HF_HOME` and `WANDB_API_KEY` in your environment or a local `.env` file as needed. Some recipes enable Weights & Biases.

Pass the same YAML recipe to `prepare_datasets.py` and `train.py` with `--recipe`. The [recipe schema](recipes/config.py) defines the `data` section. [GlobalConfig](config.py) defines the `config` section, including the model, training stage, optimizer and runtime settings.

## Language modeling

[Quick start](#quick-start) - [Recipes](#recipes) - [Prepare data](#prepare-data) - [Train and resume](#train-and-resume) - [Generate and evaluate](#generate-and-evaluate)

### Quick start

The [pretraining debug recipe](recipes/pretraining/debug.yaml) trains Tendril for 20 steps on a CUDA GPU with BF16 support. It uses up to 10,000 FineWeb-Edu documents and prepares HellaSwag, WinoGrande and ARC-Challenge.

```bash
RECIPE=recipes/pretraining/debug.yaml
python prepare_datasets.py --recipe "$RECIPE"
python train.py --recipe "$RECIPE"
```

For CPU debugging, make a `*.local.yaml` copy of the recipe. Under `config.runtime`, set `device_type: cpu`, `training_precision: fp32` and `use_fsdp: false`. Point `RECIPE` at your copy before running the commands. Git ignores local recipes.

#### Compare two checkpoints

How did validation loss change between the first and last updates? Set `RUN` to your run directory under `runs/pretraining/tendril/`. The debug recipe saves both checkpoints, numbering steps from zero.

```bash
python evaluate.py --stage pretraining --validation --validation-steps 5 \
  --checkpoint "$RUN/checkpoints/model_0.pt" \
  --checkpoint "$RUN/checkpoints/model_19.pt"
```

Compare `mean_cross_entropy_loss` and `perplexity` in the JSON file under `outputs/evals/pretraining/`. Five batches are enough to check the workflow. Omit `--validation-steps` to evaluate the full validation split. For CPU evaluation, add `--device cpu --dtype fp32`.

### Recipes

The recipe selects the training stage through `config.training.stage`. Its values are `pretraining`, `instruct` for SFT and `dpo`.

| Stage | Debug | Tendril 480M | SmolLM2 360M |
| --- | --- | --- | --- |
| Pretraining | [FineWeb-Edu](recipes/pretraining/debug.yaml) | [ClimbMix, 200B tokens](recipes/pretraining/tendril/480m_climbmix_pretraining_200b.yaml) | - |
| SFT | [UltraChat](recipes/instruct/debug.yaml) | [Smol-SmolTalk](recipes/instruct/tendril/480m_smoltalk_assistant_only_gg_template.yaml) | [Smol-SmolTalk](recipes/instruct/smollm2-360m/smoltalk_assistant_only_gg_template.yaml) |
| DPO | [HH-RLHF](recipes/dpo/debug.yaml) | [UltraFeedback](recipes/dpo/tendril/tendril_480m_ultrafeedback_binarized_dpo_gg_template.yaml) | [UltraFeedback](recipes/dpo/smollm2-360m/ultrafeedback_binarized_dpo_gg_template.yaml) |

For Tendril 480M, pass the pretrained checkpoint to SFT with `--checkpoint`. Both DPO baselines expect the corresponding Smol-SmolTalk SFT checkpoint.

### Prepare data

`config.paths.datasets.training_path` selects the output directory. Use a fresh directory when changing the dataset or encoding. Pretraining recipes need `data.datasets_common_settings.shard_size`.

| Sampling strategy | How sources contribute |
| --- | --- |
| Weighted sampling (default) | Set a `weight` for each source. Document lengths affect the final token shares. A global `target_tokens` is optional. |
| Per-source token budgets | Set `data.datasets_common_settings.mix_strategy` to `token_budget`. Give each source its own `target_tokens` and omit weights and the global target. The last example can take a source over budget. |

Pretraining budgets count training tokens. SFT and DPO budgets count supervised tokens, including both responses in each DPO pair. SFT and DPO split whole examples after selection, so the final training count can vary.

For a rough pretraining or SFT token estimate, run `python prepare_datasets.py --recipe "$RECIPE" --estimate-token-target`. This builds the model for parameter counting and skips dataset preparation.

#### Resume pretraining preparation

Rerun the preparation command with the same recipe and output directory. The shard writer restores per-source progress, the logical mix position and buffered tokens from `.prep_state/`. Transient connection failures are retried automatically.

For long runs, pin each source with `transforms.revision`. The [ClimbMix recipe](recipes/pretraining/tendril/480m_climbmix_pretraining_200b.yaml) shows a pinned revision and Parquet search. To continue a source in a *new* mixture, set its `transforms.start_document` to the desired physical offset. A resumed run adds the number of committed documents to that offset.

#### Prepare only benchmarks

`data.evals` selects the files to prepare. `config.evals` controls when the trainer runs them. For example, save this as `eval.local.yaml` and run `python prepare_datasets.py --recipe eval.local.yaml`.

```yaml
config:
  training:
    stage: pretraining
  tokenizer:
    checkpoint_path: HuggingFaceTB/SmolLM2-360M
data:
  seed: 42
  evals:
    hellaswag:
      enabled: true
    arc_challenge:
      enabled: true
```

HellaSwag, WinoGrande and ARC-Challenge currently store token IDs. Use the checkpoint's tokenizer for preparation and separate evaluation directories for different tokenizers. Preparation reuses existing files.

### Train and resume

To resume an interrupted run, set `CHECKPOINT` to a file under `runs/<stage>/<architecture>/<run>/checkpoints/` and `RECIPE` to the original recipe.

```bash
python train.py --recipe "$RECIPE" --checkpoint "$CHECKPOINT"
```

Use `--micro-batch-size` to adjust memory use. The total batch size in tokens must be divisible by `micro_batch_size x max_seq_len x world_size`.

For a run split across jobs, enable `config.checkpointing.save_checkpoints` and set `config.training.max_steps_per_run`. See `python train.py --help` for start-step and reset options.

On one node, the following command uses four GPUs with DDP. For FSDP2, set `config.runtime.use_fsdp` to `true`.

```bash
torchrun --standalone --nproc-per-node=4 train.py --recipe "$RECIPE"
```

For multiple nodes, run the following on each node. Use a unique zero-based `NODE_RANK` per node and the same rendezvous address, port and node count across the job.

```bash
torchrun --nnodes="$NNODES" --nproc-per-node="$GPUS_PER_NODE" \
  --node-rank="$NODE_RANK" --master-addr="$MASTER_ADDR" --master-port="$MASTER_PORT" \
  train.py --recipe "$RECIPE"
```

### Generate and evaluate

Each Gradient Garden checkpoint includes the runtime configuration. Set `CHECKPOINT` to a pretraining checkpoint to try the [sample prompts](examples/prompts/pretraining.example.json) and the three multiple-choice benchmarks.

```bash
python generate.py --checkpoint "$CHECKPOINT" \
  --prompts examples/prompts/pretraining.example.json --max-gen-len 160 --use-kv-cache

python evaluate.py --checkpoint "$CHECKPOINT" --stage pretraining \
  --hellaswag --winogrande --arc-challenge --batch-size 8
```

For multiple-choice tasks, each candidate occupies a batch row. Use a batch size at least as large as the largest number of choices. Add `--validation` to measure validation loss and perplexity.

For an instruct checkpoint, set `CHECKPOINT` to its path and use the [instruction prompts](examples/prompts/instruct.example.json).

```bash
python generate.py --checkpoint "$CHECKPOINT" --instruct \
  --prompts examples/prompts/instruct.example.json

python evaluate.py --checkpoint "$CHECKPOINT" --stage instruct \
  --ifeval-no-external --custom-sft-smoke

python gradio_serve.py --checkpoint "$CHECKPOINT"
```

`generate.py`, `evaluate.py` and `gradio_serve.py` also accept `--hf-checkpoint` for direct Hugging Face loading. When evaluating an external checkpoint, supply a data path for each selected task. Use `python evaluate.py --help` for the path options.

## Contributing

Issues and focused pull requests are welcome. For a new research direction, describe the question, the smallest experiment that could answer it and the baseline you would compare against.

| To work on | Start here |
| --- | --- |
| Model architectures and adapters | [Model interface](models/base.py), [registry](models/registry.py) and [LoRA](models/adapters/lora.py) |
| Data preparation and mixing | [Recipe dispatch](datasets_preparation/prepare_recipe_data.py) and [preparation utilities](datasets_preparation/utils/) |
| Training objectives | [Task interface](tasks/base.py), [task selection](tasks/factory.py) and [DPO](tasks/dpo.py) |
| Training and optimization | [Trainer](engine/trainer.py), [optimizers](engine/optim.py) and [schedulers](engine/lr_schedulers.py) |
| Tokenization and generation | [Tokenizer](tokenization/tokenizer.py), [inference runtime](inference/runtime.py) and [generation](generate.py) |
| Checkpoint comparisons | [Evaluation](evaluate.py), [benchmarks](evals/) and [validation](evals/validation.py) |

**How a task reports its loss.** For each microbatch, the task returns a summed objective in `loss_for_backward` and the count it represents in `n_valid`. The trainer normalizes gradients across microbatches and workers. [Causal training](tasks/causal.py) counts supervised tokens, while DPO counts preference pairs. A classifier could count images, and a world model could count valid transitions.

Include tests for behavior changes. Run `python -m pytest -q` from the repository root. Some tests fetch tokenizer files on first use. [CI](.github/workflows/tests.yml) runs the suite on pull requests.

## License and citation

Gradient Garden is licensed under [Apache 2.0](LICENSE). Third-party datasets, tokenizers and model weights have their own licenses and access terms.

```bibtex
@software{rui2024gradientgarden,
  author = {Rui Malheiro},
  title = {Gradient Garden},
  year = {2024},
  url = {https://github.com/ruimalheiro/gradient-garden}
}
```
