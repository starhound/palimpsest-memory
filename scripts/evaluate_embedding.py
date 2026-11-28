"""Run the offline Milestone D embedding comparison."""
import json
from palimpsest.embedding_experiment import run_embedding_experiment
if __name__ == "__main__":
    print(json.dumps(run_embedding_experiment(), indent=2, sort_keys=True))
