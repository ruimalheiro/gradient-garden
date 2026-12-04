import numpy as np
import pytest
import torch

from engine.dataloaders.pretraining_dataloader import PretrainingDataLoader


@pytest.fixture
def resume_loader(tmp_path):
    train = tmp_path / 'train'
    train.mkdir()

    def make(batch_size, rank, use_shuffle):
        return PretrainingDataLoader(
            batch_size=batch_size,
            sequence_length=2,
            is_master_process=(rank == 0),
            ddp_rank=rank,
            ddp_world_size=2,
            data_root=tmp_path,
            split='train',
            use_shuffle=use_shuffle,
        )

    def resume(shards, *, old_size, new_size, batches_before_save, rank, use_shuffle=False):
        for index, tokens in enumerate(shards):
            np.save(train / f'data_{index}.npy', tokens)

        # The trainer saves rank 0's state and restores it on every rank.
        original = make(old_size, 0, use_shuffle)
        for _ in range(batches_before_save):
            original.next_batch()

        restored = make(new_size, rank, use_shuffle)
        restored.load_state_dict(original.state_dict())
        return restored

    return resume

def assert_rank_batch(loader, *, global_start, rank, batch_size):
    # The synthetic token IDs are consecutive, so each label is its input + 1.
    local_tokens = batch_size * 2
    start = global_start + rank * local_tokens
    expected = torch.arange(start, start + local_tokens).reshape(batch_size, 2)
    inputs, labels, _ = loader.next_batch()
    torch.testing.assert_close(inputs, expected)
    torch.testing.assert_close(labels, expected + 1)

@pytest.mark.parametrize('rank', [0, 1])
@pytest.mark.parametrize(
    ('first_shard_len', 'old_size', 'new_size', 'batches_before_save', 'expected_start'),
    [
        pytest.param(13, 1, 2, 2, 100, id='grow-roll-to-next-shard'),
        pytest.param(17, 1, 2, 2, 8, id='grow-exact-fit'),
        pytest.param(17, 2, 1, 1, 8, id='shrink-keep-position'),
        pytest.param(13, 1, 1, 2, 8, id='same-size-keep-position'),
    ],
)
def test_resume_at_shard_boundary(
    resume_loader, rank, first_shard_len, old_size, new_size, batches_before_save, expected_start,
):
    loader = resume_loader(
        [np.arange(first_shard_len), np.arange(100, 125)],
        old_size=old_size, new_size=new_size, batches_before_save=batches_before_save, rank=rank,
    )
    assert_rank_batch(loader, global_start=expected_start, rank=rank, batch_size=new_size)

@pytest.mark.parametrize('rank', [0, 1])
@pytest.mark.parametrize(
    ('batches_before_save', 'expected_starts'),
    [
        pytest.param(1, (4, 12, 0), id='checkpoint-in-first-file'),
        pytest.param(4, (0, 8), id='checkpoint-at-start-of-final-file'),
    ],
)
def test_resume_when_larger_batches_group_the_final_shard(
    resume_loader, rank, batches_before_save, expected_starts,
):
    # The 6-token final shard fits an old global batch (5 tokens including
    # its label). The new size needs 9, so the loader groups the two files.
    loader = resume_loader(
        [np.arange(17), np.arange(17, 23)],
        old_size=1, new_size=2, batches_before_save=batches_before_save, rank=rank,
    )

    # From position 4, the next two batches fit the combined shard. From
    # the start of the final file (position 17), only 6 tokens remain.
    for global_start in expected_starts:
        assert_rank_batch(loader, global_start=global_start, rank=rank, batch_size=2)

@pytest.mark.parametrize('rank', [0, 1])
def test_resume_preserves_checkpoint_shard_order(resume_loader, monkeypatch, rank):
    # Put data_1 first for the original run and data_0 first on restart.
    # This makes a mistaken use of the new random order observable.
    reverse_order = iter([True, False])

    def shuffle(shards):
        if next(reverse_order):
            shards.reverse()

    monkeypatch.setattr('engine.dataloaders.pretraining_dataloader.random.shuffle', shuffle)
    loader = resume_loader(
        [np.arange(25), np.arange(100, 125)],
        old_size=1, new_size=2, batches_before_save=1, rank=rank, use_shuffle=True,
    )
    assert_rank_batch(loader, global_start=104, rank=rank, batch_size=2)

@pytest.mark.parametrize('rank', [0, 1])
def test_regroup_in_saved_shuffle_order(resume_loader, monkeypatch, rank):
    # The original order is B, D, A, C. The new constructor groups C and D.
    # At the checkpoint B is finished. D is too short for the new batch
    # and its next file in the saved order is A.
    def shuffle(shards):
        if len(shards) == 4:
            shards[:] = [shards[1], shards[3], shards[0], shards[2]]

    monkeypatch.setattr('engine.dataloaders.pretraining_dataloader.random.shuffle', shuffle)
    loader = resume_loader(
        [np.arange(23, 40), np.arange(100, 117), np.arange(200, 217), np.arange(17, 23)],
        old_size=1, new_size=2, batches_before_save=4, rank=rank, use_shuffle=True,
    )
    assert_rank_batch(loader, global_start=17, rank=rank, batch_size=2)

    # Another restart must retain the group built in the saved order.
    resumed_again = PretrainingDataLoader(
        batch_size=2, sequence_length=2, is_master_process=(rank == 0),
        ddp_rank=rank, ddp_world_size=2, data_root=loader.data_root, split='train',
        use_shuffle=True,
    )
    resumed_again.load_state_dict(loader.state_dict())
    for start in (25, 200):
        assert_rank_batch(loader, global_start=start, rank=rank, batch_size=2)
        assert_rank_batch(resumed_again, global_start=start, rank=rank, batch_size=2)

@pytest.mark.parametrize('rank', [0, 1])
def test_shrink_splits_previously_grouped_files(resume_loader, rank):
    # The old group has 25 tokens. Offset 16 fits the old 9-token read
    # exactly. In the new split layout only one token remains in file 0.
    loader = resume_loader(
        [np.arange(17), np.arange(17, 25)],
        old_size=2, new_size=1, batches_before_save=2, rank=rank,
    )
    assert_rank_batch(loader, global_start=17, rank=rank, batch_size=1)
