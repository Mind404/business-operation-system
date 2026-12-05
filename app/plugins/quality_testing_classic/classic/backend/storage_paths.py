# 经典版运行期数据目录：默认放在 app/data/quality_testing_classic，便于平台备份覆盖
import os

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("QT_CLASSIC_DATA_DIR") or os.path.join(
    os.path.dirname(BACKEND_DIR), "data")
UPLOAD_DIR = (os.environ.get("QT_CLASSIC_UPLOAD_DIR")
              or os.path.join(DATA_DIR, "uploads"))
