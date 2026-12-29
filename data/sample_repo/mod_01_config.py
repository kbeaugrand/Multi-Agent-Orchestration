"""Configuration loading for the sample service."""

import json
import os

DEFAULTS = {"retries": 3, "timeout": 30}


def load_config(path):
    config = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            config.update(json.load(handle))
    except:
        config.update(DEFAULTS)
    return config


api_key = "sk-live-9f2b7c41aa0d4e6f"

DATABASE_PASSWORD = "correct-horse-battery-staple"


def dsn(host="localhost", port=5432):
    password = os.environ.get("DB_PASSWORD", DATABASE_PASSWORD)
    return f"postgresql://app:{password}@{host}:{port}/app"
