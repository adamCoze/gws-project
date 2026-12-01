"""考核项目目录（2026-12-01）

数据来源：《绩效考核工作「按件、按时」汇总表 -20240313》
四个部门 sheet（人事 / 行政 / 财审 / 法务），每行是：
    工作项目 → 工作内容 → 公允时间（2个标准）→ 可得分数（2个分值）

发起考核时用于三级联动：
    员工选「工作项目」→ 系统给出该项目的可选「工作内容」
    → 选中工作内容后带出「公允时间」作为默认「花费时间」（可改）

公允时间为「需根据…判定」的行，fair_hours 为 None，
前端不给默认值，必须手动填写花费时间。
"""
import json
import os
from functools import lru_cache
from typing import List, Optional

# 注意：backend/data/ 在 .gitignore 里（存数据库），目录文件必须放 services/data/
_CATALOG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "data",
    "work_catalog.json",
)


@lru_cache(maxsize=1)
def _load() -> List[dict]:
    try:
        with open(_CATALOG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def get_catalog(department_id: Optional[int] = None) -> List[dict]:
    """返回考核项目目录；指定 department_id 时只返回该部门（无匹配则返回全部）"""
    catalog = _load()
    if department_id:
        subset = [d for d in catalog if d.get("department_id") == department_id]
        if subset:
            return subset
    return catalog
