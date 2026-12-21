import sys
import argparse

from logger import logger
from config import TrainingStage
from recipes.config import load_recipe
from datasets_preparation.prepare_recipe_data import prepare_recipe_data
from utils import get_max_number_of_cpu_processes
from engine.workload_estimation import estimate_workload_tokens_from_config
from models.compatibility import validate_model_compatibility


if __name__ == '__main__':
    logger.set_master(True)

    parser = argparse.ArgumentParser(description='Datasets Preparation Script Options')

    parser.add_argument('--recipe', type=str, required=True, help='Path to a recipe YAML file.')
    parser.add_argument('--estimate-token-target', action='store_true', help='Estimates the token count required for the current model configuration')

    args = parser.parse_args()

    recipe = load_recipe(args.recipe)
    cfg = recipe.config

    if args.estimate_token_target:
        if cfg.training.stage == TrainingStage.DPO:
            parser.error('--estimate-token-target is not supported for DPO.')
        estimate_workload_tokens_from_config(config=cfg)
        sys.exit(0)

    # validate tokenizer/model compatibility
    validate_model_compatibility(config=cfg)

    num_proc = get_max_number_of_cpu_processes(cfg)
    logger.info(f'Number of CPU processes: {num_proc}\n')

    prepare_recipe_data(recipe=recipe, num_proc=num_proc)

    logger.info('Data preparation completed.')
