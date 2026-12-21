import argparse

from engine.trainer import Trainer
from recipes.config import load_recipe


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Train Script Options')

    parser.add_argument('--recipe', type=str, required=True, help='Path to a recipe YAML file.')
    parser.add_argument('--checkpoint', type=str, default=None, help='Checkpoint file path to load.')
    parser.add_argument('--reset-optimizers', action='store_true', help='Reset the optimizers state when loading a checkpoint.')
    parser.add_argument('--reset-dataloaders', action='store_true', help='Reset the dataloaders state when loading a checkpoint.')
    parser.add_argument('--reset-validation-history', action='store_true', help='Reset the validation loss history when loading a checkpoint to continue on the same training stage.')
    parser.add_argument('--start-step', type=int, default=None, help='Starting step number for training.')
    parser.add_argument('--micro-batch-size', type=int, default=None, help='Overrides the micro-batch-size set in config.training.micro_batch_size')

    args = parser.parse_args()

    if args.micro_batch_size is not None and args.micro_batch_size <= 0:
        parser.error('--micro-batch-size must be >= 1')

    cfg = load_recipe(args.recipe).config

    trainer = Trainer(
        config=cfg,
        args=args
    )
    trainer.train()
