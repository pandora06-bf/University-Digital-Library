import sys
from pathlib import Path

# Add back_fast_api to sys.path so fixtures and app can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "back_fast_api"))

pytest_plugins = ["back_fast_api.tests.conftest"]
