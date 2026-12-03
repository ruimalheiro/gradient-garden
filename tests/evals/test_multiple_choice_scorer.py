import json
import pytest
import torch

from types import SimpleNamespace
from unittest.mock import Mock
from config import TrainingStage
from engine.core import TrainerState
from engine.trainer import Trainer
from evals.multiple_choice import estimate_best_candidate_index_from_logits, load_multiple_choice_eval_file


def test_scorer_uses_the_logit_before_the_scored_token():
    tokens = torch.tensor([[1, 2, 0], [1, 3, 0]])
    mask = torch.tensor([[0, 1, 0], [0, 1, 0]])
    logits = torch.zeros(2, 3, 4)
    logits[:, 0, 3] = 10.0  # The prompt predicts the second candidate's answer.
    logits[:, 1, 2] = 10.0  # Reading one position too late would choose the first.
    assert estimate_best_candidate_index_from_logits(tokens, mask, logits) == 1

@pytest.mark.parametrize('mask_row', [[0, 0], [1, 0]], ids=['empty', 'first-position-only'])
def test_scorer_rejects_example_with_no_predictable_target(mask_row):
    tokens = torch.tensor([[1, 2], [1, 3]])
    mask = torch.tensor([mask_row, mask_row])
    logits = torch.zeros(2, 2, 4)
    with pytest.raises(ValueError):
        estimate_best_candidate_index_from_logits(tokens, mask, logits)

def _write_eval_rows(path, masks):
    with path.open('w', encoding='utf-8') as file:
        for mask in masks:
            row = {'tokens': [[1, 2], [1, 3]], 'mask': mask, 'label_index': 1}
            file.write(json.dumps(row) + '\n')

def test_loader_marks_only_questions_with_a_predictable_target_as_valid(tmp_path):
    path = tmp_path / 'data.jsonl'
    _write_eval_rows(path, [
        [[0, 0], [0, 0]],  # Neither candidate has a target.
        [[1, 0], [1, 0]],  # Position zero has no preceding logit.
        [[0, 0], [0, 1]],  # The second candidate can still be scored.
    ])
    rows = load_multiple_choice_eval_file(
        filepath=path, ddp=False, is_master_process=True, pad_token_id=0,
    )
    assert [row['valid'] for row in rows] == [False, False, True]

def test_training_eval_forwards_both_questions_but_counts_only_the_scorable_one(tmp_path):
    path = tmp_path / 'data.jsonl'
    _write_eval_rows(path, [
        [[1, 0], [1, 0]],  # Unscorable. The old fallback to A counted this as wrong.
        [[0, 0], [0, 1]],  # Only B can be scored, and B is correct.
    ])
    trainer = object.__new__(Trainer)
    trainer.config = SimpleNamespace(training=SimpleNamespace(stage=TrainingStage.PRETRAINING))
    trainer.trainer_state = TrainerState()
    trainer.trainer_ctx = SimpleNamespace(
        distributed=SimpleNamespace(ddp=False, is_master_process=True),
        device=SimpleNamespace(device=torch.device('cpu'), device_type='cpu'),
        precision=SimpleNamespace(autocast_dtype=torch.bfloat16, use_autocast=False),
    )
    trainer.arc_challenge_data = load_multiple_choice_eval_file(
        filepath=path, ddp=False, is_master_process=True, pad_token_id=0,
    )
    trainer.model = Mock(return_value={'logits': torch.zeros(2, 2, 4)})
    trainer.log_step_metrics = Mock()

    trainer.run_arc_challenge_eval(pbar=None)

    assert trainer.model.call_count == 2
    trainer.log_step_metrics.assert_called_once()
    metrics = trainer.log_step_metrics.call_args.kwargs['step_metrics']
    assert metrics.accuracy == 1.0
