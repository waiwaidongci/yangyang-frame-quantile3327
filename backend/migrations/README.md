# 数据库初始化

`bootstrap.py` 按 SQLAlchemy 模型初始化 v1 表结构。后端启动时执行，worker 在后端健康后启动。已有数据卷缺少后加字段（运行的 `completed_at`、`invalidated_at`、`invalidated_scene`、`enforce_minimums`、`scenes` 及审计的 `subject`）时，启动会按 `LEGACY_COLUMNS` 补列；`scene_withdrawals` 由建表补齐。演示台账与账号使用自然键补齐，后续更新数据时通过导入建立独立快照。
