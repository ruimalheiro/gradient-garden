import numpy as np
import torch
import torch.nn.functional as F

from torch.nn.utils.rnn import pad_sequence
from itertools import islice
from torch.utils.data.distributed import DistributedSampler


class ResumableDistributedSampler(DistributedSampler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.start_index = 0

    def __iter__(self):
        return islice(super().__iter__(), self.start_index, None)

def load_tokens(filename):
    npt = np.load(filename, allow_pickle=False)
    if npt.dtype != np.int64:
        npt = npt.astype(np.int64)
    ptt = torch.from_numpy(npt)
    return ptt

def pad_batch_to_multiple_of(*, sequences, padding_value, multiple, max_length=None):
    padded = pad_sequence(
        sequences,
        batch_first=True,
        padding_value=padding_value
    )

    if multiple is None or multiple <= 1:
        return padded

    seq_len = padded.size(1)
    target_len = ((seq_len + multiple - 1) // multiple) * multiple
    if max_length is not None:
        target_len = min(target_len, max_length)

    remaining = target_len - seq_len
    if remaining <= 0:
        return padded
    return F.pad(padded, (0, remaining), value=padding_value)

def get_num_valid_examples_in_batch(*, num_examples, ddp_rank, ddp_world_size, samples_consumed, batch_size):
    num_real_samples = len(range(ddp_rank, num_examples, ddp_world_size))
    batch_start = samples_consumed - batch_size

    return max(0, min(batch_size, num_real_samples - batch_start))
