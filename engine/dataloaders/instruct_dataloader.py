import os
import torch
import datasets
import torch.distributed as dist

from torch.utils.data import DataLoader
from engine.dataloaders.common import (
    pad_batch_to_multiple_of,
    ResumableDistributedSampler,
    get_num_valid_examples_in_batch
)
from logger import logger


class InstructDataLoader:
    def __init__(
        self,
        batch_size,
        sequence_length,
        is_master_process,
        ddp_rank,
        ddp_world_size,
        data_root,
        split,
        use_shuffle,
        pad_id,
        drop_last,
        number_of_cpu_processes,
        ignore_index
    ):
        self.B = batch_size
        self.S = sequence_length
        self.is_master_process = is_master_process
        self.ddp_rank = ddp_rank
        self.ddp_world_size = ddp_world_size
        self.total_tokens = None
        self.number_of_cpu_processes = number_of_cpu_processes
        self.ignore_index = ignore_index
        self.samples_consumed = 0

        dataset = datasets.load_from_disk(os.path.join(data_root, split))
        logger.info(f'found {len(dataset)} examples for {split}')

        self.is_master_process = is_master_process

        assert isinstance(dataset, datasets.Dataset)

        self.sampler = ResumableDistributedSampler(
            dataset,
            num_replicas=ddp_world_size,
            rank=ddp_rank,
            shuffle=use_shuffle,
            drop_last=drop_last
        )

        def collate(examples):
            ids = []
            labels = []
            original_lengths = []

            for i, e in enumerate(examples):
                input_ids = torch.tensor(e['input_ids'], dtype=torch.long)
                target_labels = torch.tensor(e['labels'], dtype=torch.long)

                if input_ids.numel() == 0:
                    raise ValueError(f'Empty input_ids in collate example {i}: {e}')
                if target_labels.numel() == 0:
                    raise ValueError(f'Empty labels in collate example {i}: {e}')
                if input_ids.numel() != target_labels.numel():
                    raise ValueError(
                        f'input_ids/labels length do not match in collate example {i}: '
                        f'{input_ids.numel()} vs {target_labels.numel()}'
                    )
                if (target_labels != self.ignore_index).sum().item() == 0:
                    raise ValueError(f'No labels before truncation in collate example {i}: {e}')
                if input_ids.numel() > sequence_length:
                    input_ids = input_ids[-sequence_length:]
                    target_labels = target_labels[-sequence_length:]
                if (input_ids != int(pad_id)).sum().item() == 0:
                    raise ValueError(f'Input ids after truncation are all pad tokens in collate example {i}: {e}')
                if (target_labels != self.ignore_index).sum().item() == 0:
                    raise ValueError(f'No labels after truncation in collate example {i}: {e}')

                ids.append(input_ids)
                labels.append(target_labels)
                original_lengths.append(len(input_ids))

            ids = pad_batch_to_multiple_of(
                sequences=ids,
                padding_value=int(pad_id),
                multiple=8,
                max_length=sequence_length,
            )
            labels = pad_batch_to_multiple_of(
                sequences=labels,
                padding_value=self.ignore_index,
                multiple=8,
                max_length=sequence_length,
            )

            # Create attention mask: 1 for real tokens, 0 for padding
            attention_mask = torch.zeros((len(ids), len(ids[0])), dtype=torch.long)
            for i, length in enumerate(original_lengths):
                attention_mask[i, :length] = 1

            return ids, labels, attention_mask

        self._dataloader = DataLoader(
            dataset,
            batch_size=batch_size,
            sampler=self.sampler,
            collate_fn=collate,
            drop_last=drop_last,
            pin_memory=True
        )
        self._iterator = iter(self._dataloader)

    def next_batch(self):
        try:
            batch = next(self._iterator)
        except StopIteration:
            self.reset()
            batch = next(self._iterator)
        self.samples_consumed += batch[0].size(0)
        return batch

    def next_validation_batch(self):
        batch = self.next_batch()
        num_valid_rows = get_num_valid_examples_in_batch(
            num_examples=self.num_examples(),
            ddp_rank=self.ddp_rank,
            ddp_world_size=self.ddp_world_size,
            samples_consumed=self.samples_consumed,
            batch_size=batch[0].size(0)
        )
        if num_valid_rows == 0:
            return batch, False
        if num_valid_rows < batch[0].size(0):
            batch = tuple(tensor[:num_valid_rows] for tensor in batch)
        return batch, True

    def reset(self):
        self.samples_consumed = 0
        if hasattr(self.sampler, 'set_epoch'):
            update_epoch = 0
            if hasattr(self.sampler, 'epoch'):
                update_epoch = self.sampler.epoch + 1
            self.sampler.set_epoch(update_epoch)
        self.sampler.start_index = 0
        self._iterator = iter(self._dataloader)

    def __len__(self):
        return len(self._dataloader)

    def num_examples(self):
        return len(self._dataloader.dataset)

    def calculate_max_tokens(self):
        if self.total_tokens:
            return self.total_tokens

        def _calculate():
            return sum(self._dataloader.dataset.map(
                lambda ex: {'len': len(ex['input_ids'])},
                num_proc=self.number_of_cpu_processes,
                remove_columns=[],
                desc='Calculating number of tokens'
            )['len'])

        if self.ddp_world_size <= 1 or not dist.is_available() or not dist.is_initialized():
            return _calculate()

        total_tokens = None
        object_list_to_sync = [total_tokens]
        if self.is_master_process:
            object_list_to_sync[0] = _calculate()
        dist.broadcast_object_list(object_list_to_sync, src=0)
        total_tokens = int(object_list_to_sync[0])
        self.total_tokens = total_tokens
        return total_tokens

    def state_dict(self):
        return {
            'epoch': getattr(self.sampler, 'epoch', 0),
            'samples_consumed': self.samples_consumed
        }

    def load_state_dict(self, state):
        if 'epoch' not in state:
            logger.warning('"epoch" not present, starting fresh dataloader (most likely transition from pretraining to SFT).')
            return
        self.sampler.set_epoch(state['epoch'])
        self.samples_consumed = state.get('samples_consumed', 0)
        self.sampler.start_index = self.samples_consumed
        self._iterator = iter(self._dataloader)
