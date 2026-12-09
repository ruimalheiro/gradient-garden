import random
import numpy as np
import pytest
import torch

from types import SimpleNamespace
from config import GlobalConfig
from engine.dataloaders.pretraining_dataloader import PretrainingDataLoader
from engine.trainer import Trainer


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
            seed=42,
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

    def shuffle(loader):
        if next(reverse_order):
            loader.shards.reverse()

    monkeypatch.setattr(PretrainingDataLoader, 'sync_shuffle_shards', shuffle)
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
    def shuffle(loader):
        shards = loader.shards
        if len(shards) == 4:
            shards[:] = [shards[1], shards[3], shards[0], shards[2]]

    monkeypatch.setattr(PretrainingDataLoader, 'sync_shuffle_shards', shuffle)
    loader = resume_loader(
        [np.arange(23, 40), np.arange(100, 117), np.arange(200, 217), np.arange(17, 23)],
        old_size=1, new_size=2, batches_before_save=4, rank=rank, use_shuffle=True,
    )
    assert_rank_batch(loader, global_start=17, rank=rank, batch_size=2)

    # Another restart must retain the group built in the saved order.
    resumed_again = PretrainingDataLoader(
        batch_size=2,
        sequence_length=2,
        is_master_process=(rank == 0),
        ddp_rank=rank,
        ddp_world_size=2,
        data_root=loader.data_root, split='train',
        seed=42,
        use_shuffle=True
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

@pytest.fixture
def make_shuffled_loader(tmp_path):
    for split, count in [('train', 5), ('val', 1)]:
        directory = tmp_path / split
        directory.mkdir()
        for shard in range(count):
            np.save(directory / f'data_{shard}.npy', 100 * shard + np.arange(9))

    def make(seed=42, world_size=1):
        config = GlobalConfig()
        config.paths.datasets.training_path = str(tmp_path)
        config.training.seed = seed
        config.training.micro_batch_size = 1
        config.model.max_seq_len = 4
        trainer = Trainer(config, args=SimpleNamespace())
        trainer.distributed_ctx = SimpleNamespace(
            is_master_process=True, ddp_rank=0, ddp_world_size=world_size,
        )
        trainer.tokenizer = SimpleNamespace(pad_id=0)
        trainer.build_data_loaders()
        return trainer.train_loader

    previous_state = random.getstate()
    try:
        random.seed(42)
        yield make
    finally:
        random.setstate(previous_state)

def _read_batches(loader, count):
    batches = []
    for _ in range(count):
        inputs, labels, _ = loader.next_batch()
        batches.append((inputs.tolist(), labels.tolist()))
    return batches

@pytest.mark.parametrize('offset', [3, 0], ids=['mid-epoch', 'exact-boundary'])
@pytest.mark.parametrize('world_size', [1, 2], ids=['single', 'distributed-rank-0'])
def test_resume_replays_future_shuffles(make_shuffled_loader, tmp_path, monkeypatch, offset, world_size):
    if world_size == 2:
        # Simulate only the sender: rank 0 already holds the order it broadcasts.
        monkeypatch.setattr(torch.distributed, 'is_initialized', lambda: True)
        monkeypatch.setattr(torch.distributed, 'broadcast_object_list', lambda objects, src: None)
    original = make_shuffled_loader(world_size=world_size)
    epoch_length = len(original)
    _read_batches(original, epoch_length + offset)
    checkpoint = tmp_path / 'train_loader.pt'
    torch.save(original.state_dict(), checkpoint)

    remaining = epoch_length - offset
    expected_remainder = _read_batches(original, remaining)
    expected_next_epoch = _read_batches(original, epoch_length)

    random.seed(42)  # Same recipe and process seed on restart.
    resumed = make_shuffled_loader(world_size=world_size)
    process_rng_state = random.getstate()
    resumed.load_state_dict(torch.load(checkpoint, weights_only=True))
    assert random.getstate() == process_rng_state
    assert _read_batches(resumed, remaining) == expected_remainder
    assert _read_batches(resumed, epoch_length) == expected_next_epoch

def test_recipe_seed_controls_pretraining_shuffle(make_shuffled_loader):
    def read_epoch(recipe_seed, process_seed):
        random.seed(process_seed)
        loader = make_shuffled_loader(seed=recipe_seed)
        return _read_batches(loader, len(loader))

    expected = read_epoch(recipe_seed=42, process_seed=42)
    assert read_epoch(recipe_seed=42, process_seed=123) == expected
    assert read_epoch(recipe_seed=123, process_seed=42) != expected

def test_legacy_shuffle_checkpoint_replays_current_epoch(make_shuffled_loader):
    original = make_shuffled_loader()
    _read_batches(original, len(original) + 3)
    state = original.state_dict()
    legacy = {key: state[key] for key in ('shards', 'current_shard', 'current_position')}
    remaining = len(original) - 3
    expected = _read_batches(original, remaining)

    resumed = make_shuffled_loader()
    resumed.load_state_dict(legacy)
    assert _read_batches(resumed, remaining) == expected
