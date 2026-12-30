import json


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def get_timeout(cfg):
    return float(cfg["timeout"])
