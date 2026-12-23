# Data preparation

[Gradient Garden](../README.md) - [Setup](../README.md#setup) - [Recipes and training](training.md) - [Generation and evaluation](evaluation.md)

Run the commands from the repository root with the environment activated. For a training run, choose [weighted sampling](#weighted-sampling) or [per-source token budgets](#per-source-token-budgets). You can also [resume pretraining preparation](#resume-pretraining-preparation) or [prepare only benchmarks](#prepare-only-benchmarks).

`config.paths.datasets.training_path` selects the output directory. Use a fresh directory when changing the dataset or encoding. Pretraining recipes need a positive `data.datasets_common_settings.shard_size`, measured in tokens.

## Weighted sampling

Use weights when you want to control how often each source is selected. The default strategy normalizes the weights. With weights of 7 and 3, FineWeb-Edu is selected with probability 0.7. Longer documents can give a source a larger share of tokens than its selection probability suggests.

The weighted sampling and [token budget](#per-source-token-budgets) examples are alternatives. Replace the entire `data` section of a copy of the [pretraining debug recipe](../recipes/pretraining/debug.yaml) with one of them. Give each mix its own training directory. These examples keep the benchmarks that the debug recipe schedules.

```yaml
data:
  seed: 42
  datasets_common_settings:
    shard_size: 1000000
    target_tokens: 10000000
    validation_ratio: 0.01
  datasets:
    HuggingFaceFW/fineweb-edu:
      sample-10BT:
        weight: 7
    HuggingFaceTB/finemath:
      finemath-4plus:
        weight: 3
  evals:
    hellaswag: {enabled: true}
    winogrande: {enabled: true}
    arc_challenge: {enabled: true}
```

The common `target_tokens` is optional. For pretraining it caps the training stream. The validation writer has a separate target derived from `validation_ratio`. The writers can trim the last document to fit their targets. For pretraining, leave `interleave_stopping_strategy` at its default of `first_exhausted`.

## Per-source token budgets

Use `mix_strategy: token_budget` when the contribution in tokens matters. Set a target for each source and omit weights and the common token target.

```yaml
data:
  seed: 42
  datasets_common_settings:
    shard_size: 1000000
    mix_strategy: token_budget
    validation_ratio: 0.01
  datasets:
    HuggingFaceFW/fineweb-edu:
      sample-10BT:
        target_tokens: 7000000
    HuggingFaceTB/finemath:
      finemath-4plus:
        target_tokens: 3000000
  evals:
    hellaswag: {enabled: true}
    winogrande: {enabled: true}
    arc_challenge: {enabled: true}
```

| Stage | What counts towards the budget |
| --- | --- |
| Pretraining | Tokens written to the training split, including the end-of-sequence token |
| SFT | Supervised tokens with labels different from `ignore_index` |
| DPO | Supervised tokens in both chosen and rejected responses |

Pretraining visits sources in round-robin order. Once a source reaches its training target, later turns for that source advance the schedule without reading another document. Validation tokens do not consume the training budget. The final document can take a source over its target. If a source runs out early, preparation reports the shortfall.

SFT and DPO select whole examples before splitting them. They increase the selection target to allow for the validation split, then assign examples deterministically. Final training counts can vary. For all stages, choose a `validation_ratio` strictly between 0 and 1.

## Prepared dataset compatibility

Dataset preparation stores tokenizer information in `.prep_state/state.json`.

- Pretraining stores the tokenizer checkpoint path and vocabulary size.
- SFT and DPO also store the prompt format.

Compatibility is checked when resuming pretraining preparation,
starting training and running standalone validation.

Datasets prepared without tokenizer metadata must be regenerated.

SFT and DPO discard and log examples where a token overlaps the
boundary between the prompt and the assistant response.

## Resume pretraining preparation

Rerun the original preparation command with the same recipe, data paths and working directory. For the unmodified debug recipe, run the following command.

```bash
RECIPE=recipes/pretraining/debug.yaml
python prepare_datasets.py --recipe "$RECIPE"
```

Keep the output directory intact, including `.prep_state/state.json` and its buffer files. The [shard writer](../datasets_preparation/utils/shard_writer.py) restores the shard buffers, token counts and position in the mixture. Each source resumes at its own committed position. Completed sources keep their place in the schedule. A completed preparation skips shard writing on a subsequent run.

Selected transient connection failures trigger automatic retries with backoff. If a retry reports a source metadata mismatch, compare the recipe and the saved state before continuing.

## Revisions and starting offsets

For long runs, pin each source with `transforms.revision`. Without a pin, preparation resolves the current `main` revision. It stores the resolved commit in the source metadata and checks it again on resume.

To start a new mixture partway through an existing source, set a nonnegative `transforms.start_document` on that source and select a fresh training directory. This is a physical document offset. For example, an initial offset of 1,000,000 and 25,000 committed documents give a resume position of 1,025,000. Leave the initial offset unchanged on resume.

The following excerpt goes under a pretraining dataset subset, alongside its weight or token target. It uses the revision from the [ClimbMix recipe](../recipes/pretraining/tendril/480m_climbmix_pretraining_200b.yaml).

```yaml
transforms:
  revision: 915333b4f8b8684f39aeaafea600fea6f43fb703
  start_document: 1000000
  search_parquet: true
```

For supported Parquet-backed sources, `search_parquet` uses row metadata to locate the requested document. The [source loader](../datasets_preparation/utils/dataset_wrapper.py) saves a cursor and checks that its next document matches the expected position on resume. This option is available only for pretraining.

## Prepare only benchmarks

`data.evals` selects the files to prepare. `config.evals` controls when the trainer runs them. To prepare benchmarks independently, omit `data.datasets`. Save this complete recipe as `eval.local.yaml` in the repository root.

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

```bash
python prepare_datasets.py --recipe eval.local.yaml
```

The default outputs for this example are `datasets/evals/hellaswag/data.jsonl` and `datasets/evals/arc_challenge/data.jsonl`. To use different directories, set `config.paths.evals.hellaswag_path` and `config.paths.evals.arc_challenge_path`.

HellaSwag, WinoGrande and ARC-Challenge currently store token IDs. Use the checkpoint's tokenizer for preparation and separate evaluation directories for different tokenizers. Preparation reuses existing files.
