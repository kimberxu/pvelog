"""让 `pytest controller/tests/` 在项目根目录执行时也能导入 controller 下的包。"""
import sys
from pathlib import Path

CONTROLLER_DIR = str(Path(__file__).resolve().parents[1])
if CONTROLLER_DIR not in sys.path:
    sys.path.insert(0, CONTROLLER_DIR)
