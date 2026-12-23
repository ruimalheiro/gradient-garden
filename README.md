# Gradient Garden

Gradient Garden is an open source project for machine learning research. It brings together model design, data preparation, training and evaluation in a single codebase.

The goal is to help researchers design and implement new models, test ideas through controlled experiments and understand how and why models learn. You might explore a new architecture, investigate the effects of a different training objective or study the representations learned by a model.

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

See the [proposed grid experiment](docs/tasks.md#proposed-grid-experiment) for an example of how image classification, world modeling and frozen rollouts could share a dataset.

## Setup

Run these commands from the repository root with Python 3.11 or newer.

```bash
python -m venv env
source env/bin/activate
python -m pip install -r requirements.txt
```

Set `HF_TOKEN`, `HF_HOME` and `WANDB_API_KEY` in your environment or a local `.env` file as needed. Some recipes enable Weights & Biases.

Pass the same YAML recipe to `prepare_datasets.py` and `train.py` with `--recipe`. The [training guide](docs/training.md) explains how each command uses the recipe.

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

How did validation loss change between the first and last updates? Replace `<run-name>` with the directory name printed by the trainer. The debug recipe saves both checkpoints, numbering steps from zero.

```bash
RUN="runs/pretraining/tendril/<run-name>"
python evaluate.py --stage pretraining --validation --validation-steps 5 \
  --checkpoint "$RUN/checkpoints/model_0.pt" \
  --checkpoint "$RUN/checkpoints/model_19.pt"
```

Compare `mean_cross_entropy_loss` and `perplexity` in the JSON file under `outputs/evals/pretraining/`. For CPU evaluation, add `--device cpu --dtype fp32`.

### Recipes

The recipe selects the training stage through `config.training.stage`. Its values are `pretraining`, `instruct` for SFT and `dpo`.

| Stage | Debug | Tendril 480M | SmolLM2 360M |
| --- | --- | --- | --- |
| Pretraining | [FineWeb-Edu](recipes/pretraining/debug.yaml) | [ClimbMix, 200B tokens](recipes/pretraining/tendril/480m_climbmix_pretraining_200b.yaml) | - |
| SFT | [UltraChat](recipes/instruct/debug.yaml) | [Smol-SmolTalk](recipes/instruct/tendril/480m_smoltalk_assistant_only_gg_template.yaml) | [Smol-SmolTalk](recipes/instruct/smollm2-360m/smoltalk_assistant_only_gg_template.yaml) |
| DPO | [HH-RLHF](recipes/dpo/debug.yaml) | [UltraFeedback](recipes/dpo/tendril/tendril_480m_ultrafeedback_binarized_dpo_gg_template.yaml) | [UltraFeedback](recipes/dpo/smollm2-360m/ultrafeedback_binarized_dpo_gg_template.yaml) |

For Tendril 480M, pass the pretrained checkpoint to SFT with `--checkpoint`. Both DPO baselines expect the corresponding Smol-SmolTalk SFT checkpoint.

See [model and tokenizer compatibility](docs/training.md#model-and-tokenizer-compatibility)
for supported tokenizers and prompt formats.

### Prepare data

Use source weights to control how often each dataset is sampled, or set a token budget per source. Use a fresh output directory when changing the dataset or encoding.

See [data preparation](docs/data_preparation.md) for recipe examples, validation splits, resuming preparation and benchmark-only runs.

### Train and resume

To [resume training](docs/training.md#resume-training), pass the original recipe and a saved checkpoint. To train on four GPUs on one node with DDP, run the following after preparing the data.

```bash
torchrun --standalone --nproc-per-node=4 train.py --recipe recipes/pretraining/debug.yaml
```

For multiple nodes, use [static rendezvous](docs/distributed_training.md#static-rendezvous) or [c10d rendezvous](docs/distributed_training.md#c10d-rendezvous). The [distributed training guide](docs/distributed_training.md) covers FSDP2, batch sizing and network configuration.

### Generate and evaluate

Use a pretraining checkpoint with the [sample prompts](examples/prompts/pretraining.example.json). Replace `<run-name>` with your run directory name.

```bash
CHECKPOINT="runs/pretraining/tendril/<run-name>/checkpoints/model_19.pt"
python generate.py --checkpoint "$CHECKPOINT" \
  --prompts examples/prompts/pretraining.example.json --max-gen-len 160 --use-kv-cache
```

See [generation and evaluation](docs/evaluation.md) for benchmark commands, instruction prompts, interactive chat and Hugging Face checkpoints.

## Contributing

Issues and focused pull requests are welcome. For a new research direction, describe the question, the smallest experiment that could answer it and the baseline you would compare against.

| To work on | Start here |
| --- | --- |
| Model architectures and adapters | [Model interface](models/base.py), [registry](models/registry.py) and [LoRA](models/adapters/lora.py) |
| Data preparation and mixing | [Recipe dispatch](datasets_preparation/prepare_recipe_data.py) and [preparation utilities](datasets_preparation/utils/) |
| [Training objectives](docs/tasks.md) | [Task interface](tasks/base.py), [task selection](tasks/factory.py) and [DPO](tasks/dpo.py) |
| Training and optimization | [Trainer](engine/trainer.py), [optimizers](engine/optim.py) and [schedulers](engine/lr_schedulers.py) |
| Tokenization and generation | [Tokenizer](tokenization/tokenizer.py), [inference runtime](inference/runtime.py) and [generation](generate.py) |
| Checkpoint comparisons | [Evaluation](evaluate.py), [benchmarks](evals/) and [validation](evals/validation.py) |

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
