"""コンテナの入口。環境変数 ROLE で sales-webhook / sales-worker / investor-portal を切り替える（同じイメージを複数のサービスで使う）。"""

import os

_role = os.environ.get("ROLE", "worker")
if _role == "webhook":
    from .app_webhook import app
elif _role == "investor-portal":
    from .app_investor import app
else:
    from .app_worker import app

__all__ = ["app"]
