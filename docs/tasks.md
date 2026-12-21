# Training tasks

[Gradient Garden](../README.md) - [Contributing](../README.md#contributing) - [Research direction](../README.md#research-direction)

The [task factory](../tasks/factory.py) selects a task from `config.training.stage`. [Pretraining](../tasks/pretraining.py) and [instruction tuning](../tasks/instruct.py) share the causal objective. DPO uses a preference objective.

The [task interface](../tasks/base.py) defines `train_micro_step` and `validation_step`. Both return a `TaskStepOutput`. The trainer uses the result to combine microbatches and report metrics.

## How a task reports its loss

Choose the unit that should have equal weight in an update. [Causal training](../tasks/causal.py) counts supervised tokens. [DPO](../tasks/dpo.py) counts preference pairs, even though its [data preparation budget](data_preparation.md#per-source-token-budgets) counts supervised tokens.

For each training microbatch, return the mean objective in `loss`, the summed objective in `loss_for_backward` and its denominator in `n_valid`. The [trainer](../engine/trainer.py) normalizes gradients across microbatches and workers.

Suppose two microbatches contain 10 and 90 supervised tokens. If their mean losses are 2 and 4, the loss across the full batch is `(10 x 2 + 90 x 4) / 100 = 3.8`. Averaging the two means gives 3 because it weights the smaller microbatch too heavily.

To test a new objective, disable dropout and compare gradients from a full batch with gradients accumulated from the same examples split into microbatches with unequal valid counts.

## Proposed grid experiment

<details>
<summary>Proposed experiment - Image classification and world modeling on an 8 x 8 grid</summary>

A single pixel moves up, down, left or right. The same trajectories could support three experiments.

1. **Image classification.** Train a model to identify the pixel's current position from one frame.
2. **World modeling.** Give the model a frame and an action. Train it to predict the next position.
3. **Frozen rollouts.** Freeze the world model. Start from a held-out frame, then use each predicted position to construct the next input. Measure position accuracy after 1, 4 and 8 steps.

Does the model actually use the actions? Replay each rollout with actions from a different trajectory, keeping the starting frame and target positions fixed. Compare both runs with a baseline that always predicts the starting position.

</details>
