"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        self._init_db()

    def _init_db(self):
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
            self._migrate(db)

    def _migrate(self, db):
        """老数据补齐：风险评估新增来源/关联合同字段后，历史记录按人工登记兜底。"""
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", ("risk_result",)
        ).fetchone()
        if row is None:
            return
        records = json.loads(row[0])
        changed = False
        for item in records:
            if "来源" not in item:
                item["来源"] = "人工登记"
                changed = True
            if "关联合同" not in item:
                item["关联合同"] = ""
                changed = True
        if changed:
            db.execute(
                "UPDATE modules SET records=? WHERE name=?",
                (json.dumps(records, ensure_ascii=False), "risk_result"),
            )

    def reopen(self, path: str | os.PathLike | None = None) -> None:
        """重新打开数据库文件：传入新路径用于切换库，不传则按当前路径模拟进程重启。"""
        if path is not None:
            self.path = Path(path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, *modules: str):
        """跨模块原子写事务：同一连接、同一 BEGIN IMMEDIATE，全部模块一起提交或一起回滚。"""
        names = tuple(dict.fromkeys(modules))
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = {name: self.read(db, name) for name in names}
            token = self.active.set((db, names, snapshot))
            try:
                yield
                for name in names:
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(snapshot[name], ensure_ascii=False), name),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, names, snapshot = active
            return snapshot[module] if module in names else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
