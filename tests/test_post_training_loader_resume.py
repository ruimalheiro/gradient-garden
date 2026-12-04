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

@pytest.fixture(
    params=[InstructDataLoader, DirectPreferenceOptimizationDataLoader],
    ids=['instruct', 'dpo'],
)
def make_resume_loader(data_root, request):
    def make(rank=0, *, batch_size=2, drop_last=True):
        return request.param(
            batch_size=batch_size,
            sequence_length=8,
            is_master_process=(rank == 0),
            ddp_rank=rank,
            ddp_world_size=2,
            data_root=data_root,
            split='train',
            use_shuffle=True,
            pad_id=0,
            drop_last=drop_last,
            number_of_cpu_processes=1,
            ignore_index=-100,
        )

    return make

def _next_example_ids(loader):
    # In your data_root fixture, the first token identifies each example.
    return loader.next_batch()[0][:, 0].tolist()

@pytest.mark.parametrize('rank', [0, 1])
@pytest.mark.parametrize(
    ('old_size', 'new_size', 'batches_before_save'),
    [(2, 4, 1), (2, 4, 2), (4, 2, 2), (2, 4, 4)],
    ids=['grow-unaligned', 'grow-aligned', 'shrink', 'grow-late-in-epoch'],
)
def test_resize_resumes_at_next_example(
    make_resume_loader, rank, old_size, new_size, batches_before_save,
):
    original = make_resume_loader(rank, batch_size=old_size)
    original.reset()  # Exercise a nonzero shuffle epoch.
    for _ in range(batches_before_save):
        original.next_batch()
    state = original.state_dict()

    # The uninterrupted loader tells us which examples should come next.
    expected = []
    while len(expected) < new_size:
        expected.extend(_next_example_ids(original))

    resumed = make_resume_loader(rank, batch_size=new_size)
    resumed.load_state_dict(state)
    assert _next_example_ids(resumed) == expected[:new_size]

def test_checkpoint_after_unaligned_resize(make_resume_loader):
    original = make_resume_loader(batch_size=2)
    original.next_batch()  # Two examples consumed.

    resized = make_resume_loader(batch_size=4)
    resized.load_state_dict(original.state_dict())
    expected_four = _next_example_ids(original) + _next_example_ids(original)
    assert _next_example_ids(resized) == expected_four  # Six consumed in total.

    # Save again. The second checkpoint must remember all six examples.
    resumed = make_resume_loader(batch_size=2)
    resumed.load_state_dict(resized.state_dict())
    assert _next_example_ids(resumed) == _next_example_ids(original)

@pytest.mark.parametrize('drop_last', [False, True], ids=['keep-tail', 'drop-tail'])
def test_resize_with_partial_batch_left_in_epoch(make_resume_loader, drop_last):
    original = make_resume_loader(batch_size=2, drop_last=drop_last)
    for _ in range(5):
        original.next_batch()
    state = original.state_dict()  # Ten of twelve examples on this rank consumed.

    if drop_last:
        original.reset()
        expected = _next_example_ids(original) + _next_example_ids(original)
    else:
        expected = _next_example_ids(original)  # The two remaining examples.

    resumed = make_resume_loader(batch_size=4, drop_last=drop_last)
    resumed.load_state_dict(state)
    assert _next_example_ids(resumed) == expected

def test_legacy_checkpoint_restarts_at_beginning_of_saved_epoch(make_resume_loader):
    expected = make_resume_loader()
    expected.reset()  # Start epoch 1.

    resumed = make_resume_loader()
    resumed.load_state_dict({'epoch': 1})

    torch.testing.assert_close(resumed.next_batch(), expected.next_batch())
