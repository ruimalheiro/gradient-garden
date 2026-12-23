import json
import pytest
import torch

from types import SimpleNamespace
from unittest.mock import Mock
from config import GlobalConfig, TrainingStage
from engine.core import TrainerState
from engine.trainer import Trainer
from evals.multiple_choice import estimate_best_candidate_index_from_logits, load_multiple_choice_eval_file
from evals.tasks import EvalTask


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


class WordTokenizer:
    """One token per word. Empty or whitespace-only text produces no tokens."""
    pad_id = 0

    def encode(self, text):
        return [1] * len(text.split())


def _write_eval_rows(path, rows):
    with path.open('w', encoding='utf-8') as file:
        for row in rows:
            file.write(json.dumps(row) + '\n')


def test_loader_marks_only_questions_with_a_predictable_target_as_valid(tmp_path):
    path = tmp_path / 'data.jsonl'
    _write_eval_rows(path, [
        {'ctx': 'Prompt', 'endings': ['', '', '', ''], 'label': '1'},
        {'ctx': '', 'endings': ['A', 'B', 'C', 'D'], 'label': '1'},
        {'ctx': 'Prompt', 'endings': ['', 'B', '', ''], 'label': '1'},
    ])
    rows = load_multiple_choice_eval_file(
        filepath=path, ddp=False, is_master_process=True,
        tokenizer=WordTokenizer(), task=EvalTask.HELLASWAG,
    )
    # Position zero has no preceding logit. Only the last row can be scored.
    assert [row['valid'] for row in rows] == [False, False, True]


def test_training_eval_forwards_both_questions_but_counts_only_the_scorable_one(tmp_path):
    config = GlobalConfig()
    config.training.stage = TrainingStage.PRETRAINING
    config.paths.evals.arc_challenge_path = str(tmp_path)
    config.evals.arc_challenge.run_on_first_step = True
    _write_eval_rows(tmp_path / config.paths.evals.data_filename, [
        {'question': 'Empty', 'choices': {'text': ['', ''], 'label': ['A', 'B']}, 'answerKey': 'B'},
        {'question': 'Only B', 'choices': {'text': ['', 'yes'], 'label': ['A', 'B']}, 'answerKey': 'B'},
    ])

    trainer = object.__new__(Trainer)
    trainer.config = config
    trainer.tokenizer = WordTokenizer()
    trainer.trainer_state = TrainerState()
    trainer.distributed_ctx = SimpleNamespace(ddp=False, is_master_process=True)
    trainer.trainer_ctx = SimpleNamespace(
        distributed=trainer.distributed_ctx,
        device=SimpleNamespace(device=torch.device('cpu'), device_type='cpu'),
        precision=SimpleNamespace(autocast_dtype=torch.bfloat16, use_autocast=False),
    )
    trainer.load_arc_challenge_eval_data()
    trainer.model = Mock(side_effect=lambda tokens: {'logits': torch.zeros(*tokens.shape, 2)})
    trainer.log_step_metrics = Mock()

    trainer.run_arc_challenge_eval(pbar=None)

    assert trainer.model.call_count == 2
    trainer.log_step_metrics.assert_called_once()
    metrics = trainer.log_step_metrics.call_args.kwargs['step_metrics']
    assert metrics.accuracy == 1.0
