import pytest
import torch

from datasets import Dataset
from engine.dataloaders.dpo_dataloader import DirectPreferenceOptimizationDataLoader
from engine.dataloaders.instruct_dataloader import InstructDataLoader


@pytest.fixture
def data_root(tmp_path):
    # The first token identifies the example, even after shuffling and padding.
    chosen = [[i, 2] for i in range(10, 34)]
    rejected = [[i, 3] for i in range(10, 34)]
    Dataset.from_dict({
        'input_ids': chosen,
        'labels': [[2, -100]] * len(chosen),
        'chosen_input_ids': chosen,
        'chosen_labels': [[2, -100]] * len(chosen),
        'rejected_input_ids': rejected,
        'rejected_labels': [[3, -100]] * len(rejected),
    }).save_to_disk(str(tmp_path / 'train'))
    return tmp_path

@pytest.mark.parametrize(
    'loader_cls',
    [InstructDataLoader, DirectPreferenceOptimizationDataLoader],
    ids=['instruct', 'dpo'],
)
@pytest.mark.parametrize('rank', [0, 1])
@pytest.mark.parametrize('at_epoch_end', [False, True], ids=['mid-epoch', 'epoch-end'])
def test_resume_yields_the_next_unseen_batch(data_root, loader_cls, rank, at_epoch_end):
    def make_loader():
        return loader_cls(
            batch_size=2,
            sequence_length=8,
            is_master_process=(rank == 0),
            ddp_rank=rank,
            ddp_world_size=2,
            data_root=data_root,
            split='train',
            use_shuffle=True,
            pad_id=0,
            drop_last=True,
            number_of_cpu_processes=1,
            ignore_index=-100,
        )

    uninterrupted = make_loader()

    # Finish epoch 0 so the checkpoint must also preserve the shuffle epoch.
    for _ in range(len(uninterrupted)):
        uninterrupted.next_batch()

    batches_in_epoch = len(uninterrupted) if at_epoch_end else 2
    for _ in range(batches_in_epoch):
        uninterrupted.next_batch()
    state = uninterrupted.state_dict()

    resumed = make_loader()
    resumed.load_state_dict(state)

    for _ in range(2):
        expected = uninterrupted.next_batch()
        actual = resumed.next_batch()
        assert actual[0][:, 0].tolist() == expected[0][:, 0].tolist()
        torch.testing.assert_close(actual, expected)
