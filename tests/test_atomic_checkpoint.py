import pytest
import torch

from pathlib import Path
from types import SimpleNamespace
from config import GlobalConfig
from engine.checkpoints import save_checkpoint
from engine.optim import Optimizers


@pytest.mark.parametrize('step', [1, 2], ids=['replace-existing-step', 'save-new-step'])
def test_failed_checkpoint_write_preserves_last_good_save(tmp_path, monkeypatch, step):
    model = torch.nn.Linear(1, 1, bias=False)
    loader = SimpleNamespace(state_dict=lambda: {})

    def save(step):
        save_checkpoint(
            checkpoint_dir=tmp_path, model=model, config=GlobalConfig(), step=step,
            last_val_loss=1.0, best_val_loss=1.0, optimizers=Optimizers(),
            train_loader=loader, val_loader=loader, extra_metadata={},
            max_number_checkpoints=1, is_master_process=True,
        )

    save(1)
    previous = tmp_path / 'model_1.pt'
    previous_bytes = previous.read_bytes()
    target = tmp_path / f'model_{step}.pt'
    with torch.no_grad():
        model.weight.fill_(2.0)

    def fail_mid_write(payload, destination, *args, **kwargs):
        if hasattr(destination, 'write'):
            destination.write(b'incomplete')
            destination.flush()
        else:
            Path(destination).write_bytes(b'incomplete')
        # Observe the name a reader would open while the writer is still running.
        if target == previous:
            assert previous.read_bytes() == previous_bytes
        else:
            assert not target.exists()
        raise OSError('simulated disk write failure')

    with monkeypatch.context() as patch:
        patch.setattr(torch, 'save', fail_mid_write)
        with pytest.raises(OSError, match='simulated disk write failure'):
            save(step)

    assert set(tmp_path.iterdir()) == {previous}
    assert previous.read_bytes() == previous_bytes

    save(step)
    assert set(tmp_path.iterdir()) == {target}
    saved = torch.load(target, weights_only=True)
    assert saved['step'] == step
    torch.testing.assert_close(saved['model']['weight'], model.weight)
