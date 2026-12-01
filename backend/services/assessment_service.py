"""考核业务逻辑服务"""
import json
import logging
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from sqlalchemy import select, func, or_, and_, exists
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from services.data_scope import (
    is_hr_manager as _is_hr_manager,
    delegate_district_ids as _delegate_district_ids,
)
from models import (
    Assessment,
    AssessmentStatus,
    AssessmentScore,
    ScoreLevel,
    ScoreTier,
    AssessmentScoreParticipant,
    AssessmentAttachment,
    AttachmentType,
    AssessmentSupplementRequest,
    SupplementRequestStatus,
    AssessmentAppeal,
    AssessmentErrorBonus,
    NonAssessmentItem,
    AssessmentOperationLog,
    EmailUrlCache,
    WorkItem,
    WorkItemStatus,
    User,
    RoleLevel,
    Department,
    District,
)

logger = logging.getLogger(__name__)


# ======================================================================
# 邮件链接（待考核列表 / 考核详情批量填充）
# ======================================================================


def build_conversation_url(conversation_id: str) -> str:
    """用会话ID拼阿里邮箱跳转URL（与 work_items.email-url 同规则）"""
    import base64 as b64
    import json as json_mod
    from config import settings
    payload = json_mod.dumps({"id": conversation_id, "type": "session"})
    encoded = b64.b64encode(payload.encode()).decode()
    return f"{settings.ALIMAIL_WEBMAIL_BASE}{encoded}"


async def get_email_url_map(db, user_email, work_item_ids) -> dict:
    """批量获取工作项的邮件链接：
    1) 优先用当前用户自己的 found 缓存（自己邮箱内的会话）
    2) 回退到任意用户的 found 缓存（历史/迁移数据，系统邮箱代查的会话）
    未命中的工作项不出现在返回 map 中（前端显示不可点图标，走详情/单条接口兜底）
    """
    ids = [i for i in set(work_item_ids or []) if i is not None]
    if not ids:
        return {}
    result: dict = {}
    rows = (await db.execute(
        select(EmailUrlCache).where(
            EmailUrlCache.user_email == user_email,
            EmailUrlCache.work_item_id.in_(ids),
            EmailUrlCache.status == "found",
            EmailUrlCache.conversation_id.isnot(None),
        )
    )).scalars().all()
    for r in rows:
        result[r.work_item_id] = build_conversation_url(r.conversation_id)
    missing = [i for i in ids if i not in result]
    if missing:
        rows2 = (await db.execute(
            select(EmailUrlCache).where(
                EmailUrlCache.work_item_id.in_(missing),
                EmailUrlCache.status == "found",
                EmailUrlCache.conversation_id.isnot(None),
            )
        )).scalars().all()
        for r in rows2:
            if r.work_item_id not in result:
                result[r.work_item_id] = build_conversation_url(r.conversation_id)
    return result


# ======================================================================
# 权限范围过滤
# ======================================================================


def _get_effective_role_level(user: User) -> int:
    """计算用户的有效角色等级（主角色 + 附加角色中取最高）"""
    level = user.role_level or 2
    if user.secondary_roles:
        for sr in user.secondary_roles:
            sr_level = sr.get("role_level", 0) or 0
            if sr_level > level:
                level = sr_level
    return level


# 角色等级中文名（用于日志/原因文案）
ROLE_LEVEL_ZH = {
    1: "顾问",
    2: "专员",
    3: "经理",
    4: "区域总监",
    5: "部门总监",
    6: "监察主任",
    7: "集团总监",
    8: "总裁",
    9: "管理员",
}


def resolve_sponsor_role(user: User, role_index: Optional[int]) -> dict:
    """解析发起考核时主办人选择的角色。

    role_index: None / -1 = 主角色；>=0 = secondary_roles 下标。
    返回 {"index", "level", "department_id", "district_id", "is_primary"}。
    越界或非法时抛 ValueError，由路由层转为 400。
    """
    if role_index is None or role_index < 0:
        return {
            "index": None,
            "level": user.role_level or 2,
            "department_id": user.department_id,
            "district_id": user.district_id,
            "is_primary": True,
        }
    secondary = user.secondary_roles or []
    if role_index >= len(secondary):
        raise ValueError("所选角色不存在，请刷新后重试")
    sr = secondary[role_index] or {}
    level = sr.get("role_level") or 0
    if not level:
        raise ValueError("所选角色数据异常，请联系管理员检查副角色配置")
    return {
        "index": role_index,
        "level": level,
        "department_id": sr.get("department_id"),
        "district_id": sr.get("district_id"),
        "is_primary": False,
    }


def _get_department_ids_for_role(user: User, min_level: int = RoleLevel.DEPT_DIRECTOR) -> List[int]:
    """获取用户在指定等级及以上的所有部门ID（主角色 + 附加角色）
    用于部门总监确认、部门维度数据过滤等场景。
    """
    dept_ids: set = set()
    # 主角色
    if user.role_level and user.role_level >= min_level and user.department_id:
        dept_ids.add(user.department_id)
    # 附加角色
    if user.secondary_roles:
        for sr in user.secondary_roles:
            sr_level = sr.get("role_level", 0) or 0
            sr_dept = sr.get("department_id")
            if sr_level >= min_level and sr_dept:
                dept_ids.add(sr_dept)
    return list(dept_ids)


def _get_district_ids_for_role(user: User, min_level: int = RoleLevel.DISTRICT_MANAGER) -> List[int]:
    """获取用户在指定等级及以上的所有区域ID（主角色 + 附加角色）"""
    district_ids: set = set()
    if user.role_level and user.role_level >= min_level and user.district_id:
        district_ids.add(user.district_id)
    if user.secondary_roles:
        for sr in user.secondary_roles:
            sr_level = sr.get("role_level", 0) or 0
            sr_dist = sr.get("district_id")
            if sr_level >= min_level and sr_dist:
                district_ids.add(sr_dist)
    return list(district_ids)


def _has_role_min(user: User, min_level: int) -> bool:
    """检查用户是否有 >= min_level 的角色（主角色或附加角色）"""
    if user.role_level and user.role_level >= min_level:
        return True
    if user.secondary_roles:
        for sr in user.secondary_roles:
            if (sr.get("role_level") or 0) >= min_level:
                return True
    return False


def _has_role_in_range(user: User, min_level: int, max_level: int) -> bool:
    """检查用户是否有落在 [min_level, max_level] 区间的角色（主角色或附加角色）"""
    if user.role_level and min_level <= user.role_level <= max_level:
        return True
    if user.secondary_roles:
        for sr in user.secondary_roles:
            lvl = sr.get("role_level") or 0
            if min_level <= lvl <= max_level:
                return True
    return False


def get_data_scope_filter(user: User, table, prefix: str = ""):
    """根据用户角色返回数据范围过滤条件（含附加角色）

    - admin/regulator+ (>=6): 全部
    - dept_director (5): 主角色+附加角色中所有部门总监对应的部门
    - district_manager (4): 主角色+附加角色中所有区域总监对应的区域
    - staff/manager (<=3): 仅自己主办的
    """
    dept_col = getattr(table, f"{prefix}department_id", None) or getattr(table, "department_id", None)
    district_col = getattr(table, f"{prefix}district_id", None) or getattr(table, "district_id", None)
    sponsor_col = getattr(table, f"{prefix}sponsor_id", None) or getattr(table, "sponsor_id", None)

    level = _get_effective_role_level(user)
    if level >= RoleLevel.REGULATOR:
        return None  # 全部
    elif level >= RoleLevel.DEPT_DIRECTOR:
        # 可能有多个部门（附加角色）
        dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
        if dept_ids:
            return dept_col.in_(dept_ids)
        # 如果没有部门（比如纯区域总监），走区域维度
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if district_ids:
            return district_col.in_(district_ids)
        return sponsor_col == user.id  # 兜底
    elif level >= RoleLevel.DISTRICT_MANAGER:
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if district_ids:
            return district_col.in_(district_ids)
        return sponsor_col == user.id
    else:
        return sponsor_col == user.id


# ======================================================================
# 工具函数：工作项区域归属
# ======================================================================

HONGKONG_DISTRICT_ID = 1  # 香港区默认 ID


def work_item_district_condition(district_ids: List[int]):
    """工作项区域过滤条件（按 work_items.district_id，2026-11-18 起不再走主办人区域）。

    district_id 为空的历史数据按「未分配=香港」处理，与业务口径保持一致。
    """
    conds = [WorkItem.district_id.in_(list(district_ids))]
    if HONGKONG_DISTRICT_ID in district_ids:
        conds.append(WorkItem.district_id.is_(None))
    return or_(*conds)


async def get_work_item_district_id(
    db: AsyncSession,
    work_item: WorkItem,
    sponsor: Optional[User] = None,
    fallback_user: Optional[User] = None,
) -> int:
    """获取工作项的归属区域。

    规则（按优先级）：
    1. 主办人（sponsor）有区域 → 用主办人区域
    2. 主办人无区域（集团总监、监察主任、部门总监等总部角色）→ 默认香港区
    3. 工作项无主办人 → 用 fallback_user（发起考核的部门总监/规管）的区域，
       发起人无区域则默认香港区
    """
    if sponsor is None and work_item.sponsor_id:
        result = await db.execute(select(User).where(User.id == work_item.sponsor_id))
        sponsor = result.scalar_one_or_none()

    if sponsor and sponsor.district_id:
        return sponsor.district_id

    # 无主办人场景：由发起人（部门主管）的区域决定归属
    if sponsor is None and fallback_user is not None and fallback_user.district_id:
        return fallback_user.district_id

    # 主办人无区域 / 无主办人且发起人无区域 → 默认香港区
    return HONGKONG_DISTRICT_ID


# ======================================================================
# 跳过规则
# ======================================================================


async def calculate_skip_rules(
    db: AsyncSession,
    work_item: WorkItem,
    sponsor: Optional[User] = None,
    fallback_user: Optional[User] = None,
    effective_level: Optional[int] = None,
) -> Tuple[bool, bool, bool, str]:
    # effective_level: 发起时主办人选定的角色等级（多角色员工按所选角色算跳层）；
    # 未选择时按主办人主角色，行为与旧版一致
    if sponsor is None:
        result = await db.execute(select(User).where(User.id == work_item.sponsor_id))
        sponsor = result.scalar_one_or_none()

    if not sponsor:
        return False, False, False, "工作项无主办人，不适用跳过规则，走完整评审流程"

    sponsor_level = effective_level if effective_level is not None else (sponsor.role_level or 2)
    sponsor_dept = sponsor.department_id
    work_item_dept = work_item.department_id

    skip_dept = False
    skip_district = False
    skip_regulator = False
    reasons = []

    # 集团总监作为主办人：跳过部门确认 + 区总评分 + 监察评分
    if sponsor_level >= RoleLevel.GROUP_DIRECTOR:
        skip_dept = True
        skip_district = True
        skip_regulator = True
        reasons.append("主办人为集团总监")
        return skip_dept, skip_district, skip_regulator, "；".join(reasons)

    # v0.8 调整：部门总监/监察主任（L5-L6）主办，无条件跳过部门确认和区总评分
    # （不再要求主办人部门 == 工作项部门，跨部门也跳）
    # 监察主任主办不跳监察层（自评风险已由 Adam 确认接受，总裁裁定兜底）
    if sponsor_level >= RoleLevel.DEPT_DIRECTOR:
        skip_dept = True
        skip_district = True
        if sponsor_level >= RoleLevel.REGULATOR:
            reasons.append("主办人为监察主任，跳过部门确认与区总评分")
        else:
            reasons.append("主办人为部门总监，跳过部门确认与区总评分")
        return skip_dept, skip_district, skip_regulator, "；".join(reasons)

    # 工作项由部门总监及以上确认完成 → 跳过部门总监确认环节
    if work_item.completed_by:
        completer_result = await db.execute(
            select(User).where(User.id == work_item.completed_by)
        )
        completer = completer_result.scalar_one_or_none()
        if completer and completer.role_level >= RoleLevel.DEPT_DIRECTOR:
            skip_dept = True
            reasons.append("由部门总监及以上确认完成")

    # 自动跳过：该区域无区总账号时，跳过区总评分层
    if not skip_district:
        district_id = await get_work_item_district_id(db, work_item, sponsor, fallback_user=fallback_user)
        has_dm = await district_has_district_manager(db, district_id)
        if not has_dm:
            skip_district = True
            reasons.append("该区域无区总账号，自动跳过区总评分")

    return skip_dept, skip_district, skip_regulator, "；".join(reasons)


async def district_has_district_manager(db: AsyncSession, district_id: int) -> bool:
    """检查指定区域是否有区总角色（主角色或附加角色中含区总且对应区域匹配）

    用于自动跳过区总评分层：如果该区域没有区总，考核会卡在区总层无人处理。
    """
    if not district_id:
        return False

    # 1. 主角色是区总，且 district_id 匹配
    result = await db.execute(
        select(User).where(
            User.role_level == RoleLevel.DISTRICT_MANAGER,
            User.district_id == district_id,
            User.is_active == True,  # noqa
        )
    )
    if result.scalar_one_or_none():
        return True

    # 2. 附加角色中有区总，且 district_id 匹配
    #    SQLite 用 JSON 过滤，这里先查所有有 secondary_roles 的活跃用户，再内存过滤
    result2 = await db.execute(
        select(User).where(
            User.secondary_roles.isnot(None),
            User.is_active == True,  # noqa
        )
    )
    users_with_secondary = result2.scalars().all()
    for u in users_with_secondary:
        if not u.secondary_roles:
            continue
        for sr in u.secondary_roles:
            sr_level = sr.get("role_level", 0) or 0
            sr_district = sr.get("district_id")
            if sr_level == RoleLevel.DISTRICT_MANAGER and sr_district == district_id:
                return True

    return False


def get_initial_status(skip_dept: bool, skip_district: bool, skip_regulator: bool) -> str:
    """根据跳过规则返回初始状态"""
    if skip_regulator:
        return AssessmentStatus.pending_group_score.value
    if skip_district:
        return AssessmentStatus.pending_regulator_score.value
    if skip_dept:
        return AssessmentStatus.pending_district_score.value
    return AssessmentStatus.pending_dept_confirm.value


def get_current_level_from_status(status: str) -> Optional[str]:
    """从状态获取当前评分层级"""
    if status == AssessmentStatus.pending_district_score.value:
        return ScoreLevel.district.value
    if status == AssessmentStatus.pending_regulator_score.value:
        return ScoreLevel.regulator.value
    if status == AssessmentStatus.pending_group_score.value:
        return ScoreLevel.group.value
    return None


# ======================================================================
# 操作日志
# ======================================================================


async def add_operation_log(
    db: AsyncSession,
    assessment_id: Optional[int],
    work_item_id: int,
    operator_id: int,
    action: str,
    detail: Optional[str] = None,
):
    """添加操作日志"""
    log = AssessmentOperationLog(
        assessment_id=assessment_id,
        work_item_id=work_item_id,
        operator_id=operator_id,
        action=action,
        detail=detail,
    )
    db.add(log)


# ======================================================================
# 待考核项
# ======================================================================


async def get_pending_items(
    db: AsyncSession,
    user: User,
    page: int = 1,
    page_size: int = 20,
    keyword: Optional[str] = None,
    department_id: Optional[int] = None,
    district_id: Optional[int] = None,
    month: Optional[str] = None,
    sponsor_id: Optional[int] = None,
) -> Tuple[int, List[WorkItem]]:
    """获取待考核项清单（已完成、未发起考核、未标记非考核项）"""

    # 基础条件：状态为completed
    query = select(WorkItem).where(WorkItem.status == WorkItemStatus.completed.value)

    # 排除已有考核记录的
    subq_assessed = select(Assessment.work_item_id).where(Assessment.status != AssessmentStatus.cancelled.value)
    query = query.where(WorkItem.id.not_in(subq_assessed))

    # 排除已标记为非考核项的
    subq_non = select(NonAssessmentItem.work_item_id).where(NonAssessmentItem.is_active == True)  # noqa
    query = query.where(WorkItem.id.not_in(subq_non))

    # 权限过滤（2026-11-27 起与工作项统一，逻辑见 services/data_scope.py）
    # 全集团：管理员/总裁、监察主任(L6)、集团总监(L7)
    # 本区域（主办人等级 ≤ 区总）：区总(L4)、人事/商务部经理(L3)
    # 本部门：部门总监(L5) 全部；其他部门经理(L3) 看本部门专员(L2)主办
    # 本人：各部门专员(L2 及以下)
    from services.data_scope import scope_conditions as _scope_conditions
    _scope_conds = _scope_conditions(user, include_assignee=False)
    if _scope_conds is not None:
        query = query.where(or_(*_scope_conds))

    # 筛选
    if keyword:
        query = query.where(WorkItem.title.contains(keyword))
    if sponsor_id:
        query = query.where(WorkItem.sponsor_id == sponsor_id)
    if department_id:
        query = query.where(WorkItem.department_id == department_id)
    if district_id:
        # 按工作项区域筛选（work_items.district_id，未分配计入香港）
        query = query.where(work_item_district_condition([district_id]))
    if month:
        # 按完成月份筛选
        # month格式: YYYY-MM
        from sqlalchemy import text as sa_text
        query = query.where(sa_text(
            "strftime('%Y-%m', completed_at) = :month"
        ).params(month=month))

    # 加载关联
    query = query.options(
        selectinload(WorkItem.department),
        selectinload(WorkItem.district),
        selectinload(WorkItem.sponsor),
    )

    # 总数
    count_query = select(func.count()).select_from(query.subquery())
    count_result = await db.execute(count_query)
    total = count_result.scalar()

    # 分页
    query = query.order_by(WorkItem.completed_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = result.scalars().all()

    return total, items


async def get_pending_months(db: AsyncSession, user: User) -> List[dict]:
    """待考核项的可选完成月份（含当月数量，按数据范围过滤）

    返回 [{"month": "2026-11", "count": 32}, ...]，按月份倒序。
    前端「按月筛选」下拉用。
    """
    from services.data_scope import scope_conditions as _scope_conditions

    month_col = func.strftime('%Y-%m', WorkItem.completed_at)
    query = select(month_col.label("month"), func.count()).where(
        WorkItem.status == WorkItemStatus.completed.value,
        WorkItem.completed_at.isnot(None),
    )
    query = query.where(WorkItem.id.not_in(
        select(Assessment.work_item_id).where(Assessment.status != AssessmentStatus.cancelled.value)
    ))
    query = query.where(WorkItem.id.not_in(
        select(NonAssessmentItem.work_item_id).where(NonAssessmentItem.is_active == True)  # noqa: E712
    ))
    _conds = _scope_conditions(user, include_assignee=False)
    if _conds is not None:
        query = query.where(or_(*_conds))

    query = query.group_by(month_col).order_by(month_col.desc())
    result = await db.execute(query)
    return [{"month": row[0], "count": row[1]} for row in result.all() if row[0]]


# ======================================================================
# 发起考核
# ======================================================================


async def initiate_assessment(
    db: AsyncSession,
    work_item_id: int,
    initiator: User,
    sponsor_role_index: Optional[int] = None,
    work_project: Optional[str] = None,
    work_content: Optional[str] = None,
    fair_time: Optional[str] = None,
    spent_hours: Optional[float] = None,
) -> Assessment:
    """发起考核。

    sponsor_role_index: 主办人本人发起时可选择本次考核使用的角色
    （主角色或副角色，见 resolve_sponsor_role）。选定后：
    - 考核归属部门/区域以所选角色为准
    - 层级跳过规则按所选角色等级计算
    - assessments.initiator_role_level 记录所选角色等级
    代发起（发起人 != 主办人）时不允许选择角色。
    """
    # 检查工作项
    result = await db.execute(
        select(WorkItem)
        .options(selectinload(WorkItem.department), selectinload(WorkItem.district), selectinload(WorkItem.sponsor))
        .where(WorkItem.id == work_item_id)
    )
    work_item = result.scalar_one_or_none()
    if not work_item:
        raise ValueError("工作项不存在")

    if work_item.status != WorkItemStatus.completed.value:
        raise ValueError("只有已完成的工作项才能发起考核")

    # 检查是否已有进行中的考核
    existing_result = await db.execute(
        select(Assessment).where(
            Assessment.work_item_id == work_item_id,
            Assessment.status != AssessmentStatus.cancelled.value,
        )
    )
    if existing_result.scalar_one_or_none():
        raise ValueError("该工作项已有进行中的考核")

    # 检查是否为非考核项
    non_result = await db.execute(
        select(NonAssessmentItem).where(
            NonAssessmentItem.work_item_id == work_item_id,
            NonAssessmentItem.is_active == True,  # noqa
        )
    )
    if non_result.scalar_one_or_none():
        raise ValueError("该工作项已标记为非考核项")

    # 权限检查
    level = _get_effective_role_level(initiator)
    if level < RoleLevel.REGULATOR:
        if level >= RoleLevel.DEPT_DIRECTOR:
            # 部门总监只能发起本部门的（含附加角色中的部门）
            dept_ids = _get_department_ids_for_role(initiator, RoleLevel.DEPT_DIRECTOR)
            if work_item.department_id not in dept_ids:
                raise ValueError("无权限发起其他部门的考核")
        elif level >= RoleLevel.DISTRICT_MANAGER:
            # 区总只能发起本区域的（含附加角色中的区域），工作项区域=sponsor区域
            # 无主办人的工作项由所属部门总监发起，区总不参与
            if not work_item.sponsor_id:
                raise ValueError("该工作项无主办人，需由所属部门总监发起考核")
            wi_district_id = await get_work_item_district_id(db, work_item)
            district_ids = _get_district_ids_for_role(initiator, RoleLevel.DISTRICT_MANAGER)
            if wi_district_id not in district_ids:
                raise ValueError("无权限发起其他区域的考核")
        elif _is_hr_manager(initiator):
            # 人事/商务部经理：可代本区域同事发起（不限主办人等级，2026-11-27）
            if not work_item.sponsor_id:
                raise ValueError("该工作项无主办人，需由所属部门总监发起考核")
            wi_district_id = await get_work_item_district_id(db, work_item)
            if wi_district_id not in _delegate_district_ids(initiator):
                raise ValueError("无权限发起其他区域的考核")
        else:
            # 普通员工只能发起自己主办的
            if work_item.sponsor_id != initiator.id:
                raise ValueError("只能发起自己主办工作项的考核")

    # 获取主办人
    sponsor = work_item.sponsor
    if not sponsor and work_item.sponsor_id:
        sponsor_result = await db.execute(select(User).where(User.id == work_item.sponsor_id))
        sponsor = sponsor_result.scalar_one_or_none()

    # 发起角色选择（2026-11-13）：仅主办人本人发起时可选择本次考核使用的角色
    # 同一员工可能身兼多角色（主角色+副角色）但共用同一邮箱，系统无法从邮件自动判断
    # 其在本次工作中以哪个角色行事，故由发起人在发起时显式指定
    role_dept_override = None
    role_district_override = None
    effective_level = None
    if sponsor_role_index is not None and sponsor_role_index >= 0:
        if not work_item.sponsor_id or work_item.sponsor_id != initiator.id:
            raise ValueError("仅主办人本人发起考核时才能选择角色")
        chosen = resolve_sponsor_role(initiator, sponsor_role_index)
        effective_level = chosen["level"]
        # 归属以所选角色为准（主角色用用户表归属；副角色用其配置的部门/区域，
        # 副角色未配置归属时回退工作项归属）
        if chosen["is_primary"]:
            role_dept_override = initiator.department_id
            role_district_override = initiator.district_id
        else:
            role_dept_override = chosen["department_id"]
            role_district_override = chosen["district_id"]

    # 计算跳过规则（按所选角色等级；未选择时按主办人主角色）
    skip_dept, skip_district, skip_regulator, skip_reason = await calculate_skip_rules(
        db, work_item, sponsor, fallback_user=initiator, effective_level=effective_level
    )
    if effective_level is not None:
        role_label = ROLE_LEVEL_ZH.get(effective_level, f"等级{effective_level}")
        skip_reason = f"按所选发起角色「{role_label}」计算；{skip_reason}" if skip_reason else f"按所选发起角色「{role_label}」计算"

    # 获取区域ID（主办人区域优先；无主办人时用发起人区域，都没有则香港区）
    district_id = await get_work_item_district_id(db, work_item, sponsor, fallback_user=initiator)
    if role_district_override:
        district_id = role_district_override

    # 确定初始状态
    initial_status = get_initial_status(skip_dept, skip_district, skip_regulator)
    current_level = get_current_level_from_status(initial_status)

    # AI 初评固定环节（PRD 6.7）：跳过部门确认时，发起后直接进入 AI 评分
    # 2026-11-05 起由 GWS_AI_SCORING_ENABLED 开关控制（暂停训练中，详见 ai_scoring_service）；
    # 关闭或未配置 Bot 时走原状态机，部门确认完成后再触发
    from services.ai_scoring_service import ai_scoring_enabled
    ai_triggered = False
    if ai_scoring_enabled() and skip_dept:
        initial_status = AssessmentStatus.ai_scoring.value
        current_level = None
        ai_triggered = True

    # 创建考核记录
    # 归属部门：选了发起角色时以所选角色的部门为准（覆盖 AI 判断的工作项部门）；
    # 未选择时维持原逻辑（工作项部门）。副角色未配置部门时回退工作项部门。
    if role_dept_override:
        department_id = role_dept_override
    else:
        department_id = work_item.department_id

    assessment = Assessment(
        work_item_id=work_item.id,
        initiator_id=initiator.id,
        sponsor_id=work_item.sponsor_id,
        department_id=department_id,
        district_id=district_id,
        status=initial_status,
        current_level=current_level,
        initiator_role_level=effective_level,
        skip_dept_confirm=skip_dept,
        skip_district_score=skip_district,
        skip_regulator_score=skip_regulator,
        ai_status="scoring" if ai_triggered else "none",
        # 考核项目口径（2026-12-01）：发起时必填工作项目/工作内容/花费时间
        work_project=(work_project or "").strip() or None,
        work_content=(work_content or "").strip() or None,
        fair_time=(fair_time or "").strip() or None,
        spent_hours=spent_hours,
        initiated_at=datetime.utcnow(),
    )
    db.add(assessment)
    await db.flush()

    # 操作日志
    no_sponsor_note = "；工作项无主办人，由发起人所在部门代管" if not work_item.sponsor_id else ""
    ai_note = "；进入AI评分" if ai_triggered else ""
    role_note = ""
    if effective_level is not None:
        role_label = ROLE_LEVEL_ZH.get(effective_level, f"等级{effective_level}")
        role_note = f"；发起角色：{role_label}"
    project_note = ""
    if assessment.work_project or assessment.work_content:
        project_note = f"；考核项目：{assessment.work_project or '-'}／{assessment.work_content or '-'}"
    if assessment.spent_hours is not None:
        project_note += f"；花费时间：{assessment.spent_hours:g}小时"
    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=work_item.id,
        operator_id=initiator.id,
        action="initiate",
        detail=f"发起考核，初始状态：{initial_status}。跳过规则：{skip_reason or '无'}{no_sponsor_note}{ai_note}{role_note}{project_note}",
    )

    await db.commit()
    await db.refresh(assessment)

    # AI 评分后台任务（commit 后启动，任务内部自带状态校验与兜底）
    if ai_triggered:
        from services.ai_scoring_service import trigger_ai_scoring
        trigger_ai_scoring(assessment.id)

    return assessment


# ======================================================================
# 部门总监确认
# ======================================================================


async def get_dept_confirm_list(
    db: AsyncSession,
    user: User,
    page: int = 1,
    page_size: int = 20,
) -> Tuple[int, List[Assessment]]:
    """获取待部门总监确认的列表（含附加角色中的部门总监身份）"""
    if _get_effective_role_level(user) < RoleLevel.DEPT_DIRECTOR:
        return 0, []

    dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
    if not dept_ids:
        return 0, []

    query = select(Assessment).where(
        Assessment.status == AssessmentStatus.pending_dept_confirm.value,
        Assessment.department_id.in_(dept_ids),
    )

    query = query.options(
        selectinload(Assessment.work_item),
        selectinload(Assessment.sponsor),
        selectinload(Assessment.department),
        selectinload(Assessment.district),
    )

    count_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = count_result.scalar()

    query = query.order_by(Assessment.initiated_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = result.scalars().all()
    return total, items


async def dept_confirm(
    db: AsyncSession,
    assessment_id: int,
    user: User,
) -> Assessment:
    """部门总监确认完成，流转到区总评分"""
    result = await db.execute(
        select(Assessment)
        .options(selectinload(Assessment.work_item))
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核记录不存在")

    if assessment.status != AssessmentStatus.pending_dept_confirm.value:
        raise ValueError("当前状态不允许部门总监确认")

    if _get_effective_role_level(user) < RoleLevel.DEPT_DIRECTOR:
        raise ValueError("无权限：需要部门总监及以上角色")

    # 部门总监只能确认本部门的（含附加角色中的部门）
    dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
    if assessment.department_id not in dept_ids:
        raise ValueError("无权限：只能确认本部门的考核项")

    # 流转到下一层
    # AI 初评固定环节（PRD 6.7）：部门确认完成后先进入 AI 评分，再流转到第一个评分层
    # 2026-11-05 起由 GWS_AI_SCORING_ENABLED 开关控制（暂停训练中，详见 ai_scoring_service）
    from services.ai_scoring_service import ai_scoring_enabled
    if ai_scoring_enabled():
        next_status = AssessmentStatus.ai_scoring.value
        next_level = None
    elif assessment.skip_district_score:
        next_status = AssessmentStatus.pending_regulator_score.value
        next_level = ScoreLevel.regulator.value
    else:
        next_status = AssessmentStatus.pending_district_score.value
        next_level = ScoreLevel.district.value

    assessment.status = next_status
    assessment.current_level = next_level
    if next_status == AssessmentStatus.ai_scoring.value:
        assessment.ai_status = "scoring"
    assessment.updated_at = datetime.utcnow()

    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="dept_confirm",
        detail=f"确认完成，流转到：{next_status}",
    )

    await db.commit()
    await db.refresh(assessment)

    # AI 评分后台任务
    if next_status == AssessmentStatus.ai_scoring.value:
        from services.ai_scoring_service import trigger_ai_scoring
        trigger_ai_scoring(assessment.id)

    return assessment


async def dept_reject(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    reason: Optional[str] = None,
) -> Assessment:
    """部门总监退回（不确认），考核取消，工作项改回进行中"""
    result = await db.execute(
        select(Assessment)
        .options(selectinload(Assessment.work_item))
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核记录不存在")

    if assessment.status != AssessmentStatus.pending_dept_confirm.value:
        raise ValueError("当前状态不允许退回")

    if _get_effective_role_level(user) < RoleLevel.DEPT_DIRECTOR:
        raise ValueError("无权限：需要部门总监及以上角色")

    dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
    if assessment.department_id not in dept_ids:
        raise ValueError("无权限：只能退回本部门的考核项")

    # 取消考核
    assessment.status = AssessmentStatus.cancelled.value
    assessment.current_level = None
    assessment.updated_at = datetime.utcnow()

    # 工作项改回进行中
    if assessment.work_item:
        assessment.work_item.status = WorkItemStatus.pending.value
        assessment.work_item.updated_at = datetime.utcnow()

    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="dept_reject",
        detail=f"退回原因：{reason or '未说明'}，工作项改回进行中",
    )

    await db.commit()
    await db.refresh(assessment)
    return assessment


# ======================================================================
# 评分流程
# ======================================================================


async def get_to_score_list(
    db: AsyncSession,
    user: User,
    page: int = 1,
    page_size: int = 20,
) -> Tuple[int, List[Assessment]]:
    """获取待我评分的列表（含主角色和附加角色的所有可处理层级）

    逻辑：收集用户所有角色对应的可处理层级，用 OR 合并。
    - 区总层（level=4）：只有区总角色能看到，按区域过滤
    - 规管层（level=5,6）：部门总监+监察主任能看到，全部可见
    - 集团层（level>=7）：集团总监及以上能看到，全部可见
    注意：高等级不包含低等级待办，各层级各自独立。
    """
    level = _get_effective_role_level(user)
    if level < RoleLevel.DISTRICT_MANAGER:
        return 0, []

    # 收集所有可见的（状态, 附加过滤条件）组合
    or_conditions = []

    # 1. 区总层：用户是否有区总角色（主角色或附加角色）
    district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
    if district_ids:
        or_conditions.append(
            and_(
                Assessment.status == AssessmentStatus.pending_district_score.value,
                Assessment.district_id.in_(district_ids),
            )
        )

    # 2. 规管层（部门总监+监察主任）：level 在 5~6 之间
    if _has_role_in_range(user, RoleLevel.DEPT_DIRECTOR, RoleLevel.REGULATOR):
        or_conditions.append(
            Assessment.status == AssessmentStatus.pending_regulator_score.value
        )

    # 3. 集团层（集团总监及以上）
    if _has_role_min(user, RoleLevel.GROUP_DIRECTOR):
        or_conditions.append(
            Assessment.status == AssessmentStatus.pending_group_score.value
        )

    if not or_conditions:
        return 0, []

    query = select(Assessment).where(or_(*or_conditions))

    query = query.options(
        selectinload(Assessment.work_item),
        selectinload(Assessment.sponsor),
        selectinload(Assessment.department),
        selectinload(Assessment.district),
    )

    count_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = count_result.scalar()

    query = query.order_by(Assessment.initiated_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    # 自动检查异议期是否过期
    await _auto_expire_appeal_period_batch(db, items)
    await _auto_advance_appeal_progress_batch(db, items)
    await _auto_advance_ai_scoring_batch(db, items)

    return total, items


def _get_group_participant_ids(assessment: Assessment) -> set:
    """获取最终层（集团层）参与人ID集合；无集团层评分时回退到最新层参与人"""
    for s in assessment.scores:
        if s.level == ScoreLevel.group.value:
            return {p.user_id for p in s.participants}
    # 兜底：取最新提交层的参与人
    if assessment.scores:
        latest = sorted(assessment.scores, key=lambda s: s.submitted_at)[-1]
        return {p.user_id for p in latest.participants}
    return set()


def _get_appeal_eligible_user_ids(assessment: Assessment) -> set:
    """可发起异议/确认无异议的人员：主办人 + 最终层参与人"""
    ids = _get_group_participant_ids(assessment)
    if assessment.sponsor_id:
        ids.add(assessment.sponsor_id)
    return ids


def _calc_my_score(assessment: Assessment, user_id: int) -> Optional[float]:
    """当前用户在考核当前生效评分层（最新提交层；完结后即集团层/裁定后分摊）的分摊分。

    注意取层口径：以"考核最新提交的评分层"为准，而不是"该用户出现过的最新层"。
    若最终层参与人中没有该用户，说明其未被分配得分，返回 None。
    """
    if not assessment.scores:
        return None
    latest_layer = max(
        assessment.scores,
        key=lambda s: s.submitted_at or datetime.min,
    )
    for p in latest_layer.participants:
        if p.user_id == user_id:
            return p.score
    return None


def _can_user_appeal(assessment: Assessment, user_id: int) -> bool:
    """当前用户此刻是否可发起异议/确认无异议"""
    if assessment.status != AssessmentStatus.appeal_period.value:
        return False
    if assessment.appeal:
        return False
    return user_id in _get_appeal_eligible_user_ids(assessment)


# 评分分值范围（2026-11-30 起允许手动输入，不再限定 1/2.5/4/5/10 档位）
# 2026-12-01：下限放开到 0 —— 0 分代表「此项不可得分」，仍正常推进后续层级，
# 不打回重考、不取消考核，主办人可在异议期提出异议。
SCORE_MIN = 0.0
SCORE_MAX = 50.0


def validate_score_range(score: float, field: str = "总分") -> Tuple[bool, str]:
    """校验分值是否在允许范围内（0～50，最多两位小数）"""
    if score is None:
        return False, f"{field}不能为空"
    try:
        score = float(score)
    except (TypeError, ValueError):
        return False, f"{field}必须是数字"
    if score < SCORE_MIN or score > SCORE_MAX:
        return False, f"{field}须在 {SCORE_MIN:g}～{SCORE_MAX:g} 之间"
    if abs(round(score, 2) - score) > 1e-9:
        return False, f"{field}最多两位小数"
    return True, ""


def validate_score(total_score: float, participants: list) -> Tuple[bool, str]:
    """校验评分参数：分值范围（0～50，支持手动输入）+ 参与人分配和"""
    ok, msg = validate_score_range(total_score, "总分")
    if not ok:
        return False, msg

    if participants:
        total_allocated = sum(p["score"] if isinstance(p, dict) else p.score for p in participants)
        # 浮点数比较，允许0.01误差
        if abs(total_allocated - total_score) > 0.01:
            return False, f"参与人分配总分({total_allocated})必须等于总分({total_score})"

    return True, ""


# ======================================================================
# 考核指错得分（监察主任/集团总监独立判断加分，两阶段）
# ======================================================================

def _get_prev_level_score(assessment: Assessment, score_level: str) -> Optional[int]:
    """指错参照链：取上一环节分

    - 监察(regulator)的上一环节：区总分；区总被跳过 → AI 建议分
    - 集团总监(group)的上一环节：监察分；监察被跳过 → 区总分；再跳过 → AI 建议分
    - 参照分不可得（AI 未评分/标准未明确）→ None（无法判断"不同"，不预记）
    """
    def _score_of(level: str) -> Optional[int]:
        for s in assessment.scores:
            if s.level == level:
                return s.total_score
        return None

    if score_level == ScoreLevel.regulator.value:
        if assessment.skip_district_score:
            return assessment.ai_score
        return _score_of(ScoreLevel.district.value)
    if score_level == ScoreLevel.group.value:
        if not assessment.skip_regulator_score:
            return _score_of(ScoreLevel.regulator.value)
        if not assessment.skip_district_score:
            return _score_of(ScoreLevel.district.value)
        return assessment.ai_score
    return None


async def _record_error_bonus_on_score(
    db: AsyncSession,
    assessment: Assessment,
    score_level: str,
    scorer_id: int,
    total_score: float,
) -> None:
    """提交评分时预记指错得分：评分 ≠ 上一环节分 → tentative +1

    仅监察(regulator)与集团总监(group)两层参与；同一考核同人同层只记一条。
    """
    if score_level not in (ScoreLevel.regulator.value, ScoreLevel.group.value):
        return
    prev = _get_prev_level_score(assessment, score_level)
    if prev is None or total_score == prev:
        return

    # 查重（防御）
    existing = await db.execute(
        select(AssessmentErrorBonus).where(
            AssessmentErrorBonus.assessment_id == assessment.id,
            AssessmentErrorBonus.user_id == scorer_id,
            AssessmentErrorBonus.level == score_level,
        )
    )
    if existing.scalar_one_or_none():
        return

    month = assessment.initiated_at.strftime("%Y-%m") if assessment.initiated_at else datetime.utcnow().strftime("%Y-%m")
    db.add(AssessmentErrorBonus(
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        user_id=scorer_id,
        level=score_level,
        bonus=1,
        status="tentative",
        prev_level_score=prev,
        own_score=total_score,
        month=month,
    ))


async def _settle_error_bonuses(
    db: AsyncSession,
    assessment: Assessment,
    ruling_score: Optional[float],
) -> None:
    """结算指错得分：评分 == 裁定分 → confirmed（保留）；否则 retracted（扣回）

    调用点：总裁裁定（maintain=维持分/adjust=调整分）、无异议完结（裁定分=集团总监分）。
    """
    if ruling_score is None:
        return
    ruling = int(ruling_score) if float(ruling_score).is_integer() else ruling_score
    result = await db.execute(
        select(AssessmentErrorBonus).where(
            AssessmentErrorBonus.assessment_id == assessment.id,
            AssessmentErrorBonus.status == "tentative",
        )
    )
    for bonus in result.scalars().all():
        bonus.ruling_score = ruling if isinstance(ruling, int) else ruling_score
        if bonus.own_score == ruling:
            bonus.status = "confirmed"
        else:
            bonus.status = "retracted"
            bonus.bonus = 0


async def submit_score(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    score_level: str,
    total_score: float,
    opinion: Optional[str] = None,
    participants: Optional[list] = None,
    attachments: Optional[list] = None,
) -> Assessment:
    """提交评分"""
    participants = participants or []
    attachments = attachments or []

    # 校验总分档位
    valid, msg = validate_score(total_score, participants)
    if not valid:
        raise ValueError(msg)

    # 获取考核记录
    result = await db.execute(
        select(Assessment)
        .options(
            selectinload(Assessment.work_item),
            selectinload(Assessment.scores),
        )
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核记录不存在")

    # 校验状态
    expected_status_map = {
        ScoreLevel.district.value: AssessmentStatus.pending_district_score.value,
        ScoreLevel.regulator.value: AssessmentStatus.pending_regulator_score.value,
        ScoreLevel.group.value: AssessmentStatus.pending_group_score.value,
    }
    expected_status = expected_status_map.get(score_level)
    if assessment.status != expected_status:
        raise ValueError(f"当前状态为{assessment.status}，不能进行{score_level}层评分")

    # 检查该层是否已有评分（幂等性 + 不可修改保证）
    existing_score = None
    for s in assessment.scores:
        if s.level == score_level:
            existing_score = s
            break
    if existing_score:
        raise ValueError("该层评分已提交，不可修改")

    # 权限校验：按评分层级检查对应角色（含附加角色）
    if score_level == ScoreLevel.district.value:
        # 必须有区总角色（主角色或附加角色），且区域匹配
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if not district_ids:
            raise ValueError("无权限：需要区总角色")
        if assessment.district_id not in district_ids:
            raise ValueError("无权限：只能评分本区域的考核项")
    elif score_level == ScoreLevel.regulator.value:
        # 必须有规管层角色（部门总监/监察主任），不能越级
        has_regulator = _has_role_in_range(user, RoleLevel.DEPT_DIRECTOR, RoleLevel.REGULATOR)
        if not has_regulator:
            raise ValueError("无权限：需要规管层角色")
    elif score_level == ScoreLevel.group.value:
        # 必须有集团总监及以上角色
        has_group = _has_role_min(user, RoleLevel.GROUP_DIRECTOR)
        if not has_group:
            raise ValueError("无权限：需要集团总监及以上角色")

    # 创建评分记录
    score = AssessmentScore(
        assessment_id=assessment.id,
        level=score_level,
        scorer_id=user.id,
        total_score=total_score,
        opinion=opinion,
        submitted_at=datetime.utcnow(),
    )
    db.add(score)
    await db.flush()

    # 创建参与人分配
    if participants:
        for p in participants:
            p_dict = p if isinstance(p, dict) else p.model_dump()
            # 获取用户名
            user_result = await db.execute(select(User).where(User.id == p_dict["user_id"]))
            u = user_result.scalar_one_or_none()
            user_name = u.real_name if u and u.real_name else (u.username if u else "")
            participant = AssessmentScoreParticipant(
                score_id=score.id,
                user_id=p_dict["user_id"],
                user_name=user_name,
                score=p_dict["score"],
            )
            db.add(participant)

    # 创建附件
    if attachments:
        for att in attachments:
            att_dict = att if isinstance(att, dict) else att.model_dump()
            attachment = AssessmentAttachment(
                assessment_id=assessment.id,
                type=AttachmentType.scoring.value,
                score_id=score.id,
                uploader_id=user.id,
                file_type=att_dict.get("file_type", "image"),
                file_name=att_dict.get("file_name"),
                file_path=att_dict.get("file_path"),
                content=att_dict.get("content"),
            )
            db.add(attachment)

    # 状态流转
    action_map = {
        ScoreLevel.district.value: "district_score",
        ScoreLevel.regulator.value: "regulator_score",
        ScoreLevel.group.value: "group_score",
    }

    if score_level == ScoreLevel.district.value:
        # 区总 → 监察
        next_status = AssessmentStatus.pending_regulator_score.value
        next_level = ScoreLevel.regulator.value
    elif score_level == ScoreLevel.regulator.value:
        # 监察 → 集团总监
        if assessment.skip_regulator_score:
            # 理论上不会到这里，跳过的话不会有regulator层
            next_status = AssessmentStatus.pending_group_score.value
            next_level = ScoreLevel.group.value
        else:
            next_status = AssessmentStatus.pending_group_score.value
            next_level = ScoreLevel.group.value
    else:  # group
        # 集团总监 → 异议期
        next_status = AssessmentStatus.appeal_period.value
        next_level = None
        # 设置异议截止时间（次日起3个工作日）
        assessment.appeal_deadline = _calculate_appeal_deadline(datetime.utcnow())
        assessment.final_score = total_score

    assessment.status = next_status
    assessment.current_level = next_level
    assessment.updated_at = datetime.utcnow()

    # 指错得分预记：监察/集团总监评分 ≠ 上一环节分 → 暂计 +1
    await _record_error_bonus_on_score(db, assessment, score_level, user.id, total_score)

    # 操作日志
    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action=action_map.get(score_level, "score"),
        detail=f"{score_level}层评分：{total_score}分，流转到：{next_status}",
    )

    await db.commit()
    await db.refresh(assessment)
    return assessment


def _calculate_appeal_deadline(from_date: datetime) -> datetime:
    """计算异议截止时间：从次日起3个工作日"""
    current = from_date + timedelta(days=1)
    current = current.replace(hour=23, minute=59, second=59, microsecond=0)
    workdays_found = 0
    while workdays_found < 3:
        # 简单处理：周一到周五为工作日
        # 后续可接入holidays表
        if current.weekday() < 5:  # 0-4 = 周一到周五
            workdays_found += 1
        if workdays_found < 3:
            current += timedelta(days=1)
    return current


async def _auto_expire_appeal_period(db: AsyncSession, assessment: Assessment) -> None:
    """检查并自动流转：异议期已过且无人异议 → 直接完结（已裁定，维持原评分）"""
    if (
        assessment.status == AssessmentStatus.appeal_period.value
        and assessment.appeal_deadline
        and datetime.utcnow() > assessment.appeal_deadline
    ):
        assessment.status = AssessmentStatus.completed.value
        assessment.completed_at = datetime.utcnow()
        assessment.updated_at = datetime.utcnow()
        # 指错得分结算：无异议完结项裁定分 = 集团总监分（final_score）
        await _settle_error_bonuses(db, assessment, assessment.final_score)
        # 操作日志
        log = AssessmentOperationLog(
            assessment_id=assessment.id,
            work_item_id=assessment.work_item_id,
            operator_id=1,  # 系统操作，记录为 admin
            action="auto_expire_appeal",
            detail="异议期已过，无人提出异议，跳过AI审查与裁定，自动完结（已裁定）",
        )
        db.add(log)


async def _auto_expire_appeal_period_batch(db: AsyncSession, assessments: list) -> None:
    """批量检查并自动流转异议期过期状态"""
    now = datetime.utcnow()
    changed = False
    for a in assessments:
        if (
            a.status == AssessmentStatus.appeal_period.value
            and a.appeal_deadline
            and now > a.appeal_deadline
        ):
            a.status = AssessmentStatus.completed.value
            a.completed_at = now
            a.updated_at = now
            # 指错得分结算：无异议完结项裁定分 = 集团总监分（final_score）
            await _settle_error_bonuses(db, a, a.final_score)
            log = AssessmentOperationLog(
                assessment_id=a.id,
                work_item_id=a.work_item_id,
                operator_id=1,  # 系统操作，记录为 admin
                action="auto_expire_appeal",
                detail="异议期已过，无人提出异议，跳过AI审查与裁定，自动完结（已裁定）",
            )
            db.add(log)
            changed = True
    if changed:
        await db.flush()


_AI_REVIEW_STUCK_MINUTES = 15  # AI审查后台任务丢失判定阈值


async def _auto_advance_appeal_progress(db: AsyncSession, assessment: Assessment) -> None:
    """兜底检查：异议已提交但 AI 审查流程未推进（后台任务丢失/进程重启）时自动流转

    独立查询 appeal，不依赖 relationship 加载，避免异步 lazy load 错误。
    - status=appealed 且 AI 已结束（completed/failed/not_configured）→ 待裁定
    - status=appealed/ai_reviewing 且提交后超过阈值仍未结束 → 待裁定（AI意见各自保留状态）
    """
    if assessment.status not in (
        AssessmentStatus.appealed.value,
        AssessmentStatus.ai_reviewing.value,
    ):
        return

    result = await db.execute(
        select(AssessmentAppeal).where(AssessmentAppeal.assessment_id == assessment.id)
    )
    appeal = result.scalar_one_or_none()
    if not appeal:
        # 无异议记录却停在 appealed/ai_reviewing：异常数据，直接待裁定
        assessment.status = AssessmentStatus.pending_ruling.value
        assessment.updated_at = datetime.utcnow()
        await db.flush()
        return

    ai_done = appeal.ai_status in ("completed", "failed", "not_configured")
    timed_out = (
        appeal.submitted_at
        and (datetime.utcnow() - appeal.submitted_at).total_seconds() > _AI_REVIEW_STUCK_MINUTES * 60
    )
    if ai_done or timed_out:
        prev = assessment.status
        assessment.status = AssessmentStatus.pending_ruling.value
        assessment.updated_at = datetime.utcnow()
        log = AssessmentOperationLog(
            assessment_id=assessment.id,
            work_item_id=assessment.work_item_id,
            operator_id=1,
            action="auto_advance_appeal",
            detail=f"AI审查流程结束（原状态：{prev}），自动流转为待裁定状态",
        )
        db.add(log)
        await db.flush()


async def _auto_advance_appeal_progress_batch(db: AsyncSession, assessments: list) -> None:
    """批量执行 _auto_advance_appeal_progress（仅处理相关状态）"""
    targets = [a for a in assessments if a.status in (
        AssessmentStatus.appealed.value,
        AssessmentStatus.ai_reviewing.value,
    )]
    for a in targets:
        await _auto_advance_appeal_progress(db, a)


_AI_SCORING_STUCK_MINUTES = 10  # AI评分后台任务丢失判定阈值


async def _auto_advance_ai_scoring_batch(db: AsyncSession, assessments: list) -> None:
    """兜底：AI评分中（ai_scoring）超时未推进（后台任务丢失/进程重启）→ 标记 AI未评分 并流转下一层

    主动查询数据库中所有卡住的 ai_scoring（不限于当前列表，防止列表查询不到导致永不流转）。
    """
    try:
        threshold = datetime.utcnow() - timedelta(minutes=_AI_SCORING_STUCK_MINUTES)
        result = await db.execute(
            select(Assessment).where(
                Assessment.status == AssessmentStatus.ai_scoring.value,
                Assessment.updated_at < threshold,
            )
        )
        stuck = list(result.scalars().all())
    except Exception:
        return
    if not stuck:
        return

    from services.ai_scoring_service import advance_status_after_ai
    for a in stuck:
        # 超过阈值仍未离开 ai_scoring：后台任务丢失，放弃等待，标记未评分并流转
        advance_status_after_ai(a)
        if a.ai_status != "completed":
            a.ai_status = "failed"
        a.updated_at = datetime.utcnow()
        db.add(AssessmentOperationLog(
            assessment_id=a.id,
            work_item_id=a.work_item_id,
            operator_id=1,
            action="auto_advance_ai_scoring",
            detail="AI评分后台任务丢失，自动流转到下一评分层（标记AI未评分）",
        ))
    await db.flush()


# ======================================================================
# 补充凭证
# ======================================================================


async def request_supplement(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    note: str,
) -> AssessmentSupplementRequest:
    """要求补充凭证"""
    result = await db.execute(
        select(Assessment).options(selectinload(Assessment.work_item))
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核记录不存在")

    # 检查当前状态是否可以要求补充
    valid_statuses = [
        AssessmentStatus.pending_district_score.value,
        AssessmentStatus.pending_regulator_score.value,
        AssessmentStatus.pending_group_score.value,
    ]
    if assessment.status not in valid_statuses:
        raise ValueError("当前状态不允许要求补充凭证")

    current_level = assessment.current_level

    # 权限：当前层评分人才能要求补充（含附加角色）
    if current_level == ScoreLevel.district.value:
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if not district_ids:
            raise ValueError("无权限：区总层评分只能由区总要求补充")
        if assessment.district_id not in district_ids:
            raise ValueError("无权限：只能要求本区域考核项的补充")
    elif current_level == ScoreLevel.regulator.value:
        if not _has_role_in_range(user, RoleLevel.DEPT_DIRECTOR, RoleLevel.REGULATOR):
            raise ValueError("无权限：规管层评分只能由规管层要求补充")
    elif current_level == ScoreLevel.group.value:
        if not _has_role_min(user, RoleLevel.GROUP_DIRECTOR):
            raise ValueError("无权限：集团层评分只能由集团总监要求补充")

    # 创建补充请求
    req = AssessmentSupplementRequest(
        assessment_id=assessment.id,
        requester_id=user.id,
        request_level=current_level,
        request_note=note,
        status=SupplementRequestStatus.pending.value,
    )
    db.add(req)

    # 状态变为待补充
    prev_status = assessment.status
    assessment.status = AssessmentStatus.pending_supplement.value
    assessment.supplement_by_level = current_level
    assessment.updated_at = datetime.utcnow()

    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="request_supplement",
        detail=f"要求补充凭证（{current_level}层）：{note}，原状态：{prev_status}",
    )

    await db.commit()
    await db.refresh(req)
    return req


async def submit_supplement(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    supplement_request_id: int,
    response: Optional[str] = None,
    attachments: Optional[list] = None,
) -> Assessment:
    """提交补充凭证"""
    attachments = attachments or []

    result = await db.execute(
        select(Assessment).options(selectinload(Assessment.work_item))
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核记录不存在")

    if assessment.status != AssessmentStatus.pending_supplement.value:
        raise ValueError("当前状态不需要补充凭证")

    # 主办人补充；无主办人的考核由部门总监（含附加角色）或规管代补
    level_now = _get_effective_role_level(user)
    can_supplement = assessment.sponsor_id == user.id
    if not can_supplement and assessment.sponsor_id is None and level_now >= RoleLevel.DEPT_DIRECTOR:
        can_supplement = True
    if not can_supplement and level_now < RoleLevel.REGULATOR:
        raise ValueError("无权限：只能由主办人提交补充凭证")

    # 获取补充请求
    req_result = await db.execute(
        select(AssessmentSupplementRequest).where(
            AssessmentSupplementRequest.id == supplement_request_id,
            AssessmentSupplementRequest.assessment_id == assessment_id,
        )
    )
    req = req_result.scalar_one_or_none()
    if not req:
        raise ValueError("补充请求不存在")

    if req.status != SupplementRequestStatus.pending.value:
        raise ValueError("该补充请求已处理")

    # 标记为已补充
    req.status = SupplementRequestStatus.completed.value
    req.submitted_at = datetime.utcnow()
    req.supplier_id = user.id

    # 创建附件
    for att in attachments:
        att_dict = att if isinstance(att, dict) else att.model_dump()
        attachment = AssessmentAttachment(
            assessment_id=assessment.id,
            type=AttachmentType.supplement.value,
            supplement_request_id=req.id,
            uploader_id=user.id,
            file_type=att_dict.get("file_type", "image"),
            file_name=att_dict.get("file_name"),
            file_path=att_dict.get("file_path"),
            content=att_dict.get("content"),
        )
        db.add(attachment)

    # 回到要求补充的那一层继续
    back_level = assessment.supplement_by_level
    status_map = {
        ScoreLevel.district.value: AssessmentStatus.pending_district_score.value,
        ScoreLevel.regulator.value: AssessmentStatus.pending_regulator_score.value,
        ScoreLevel.group.value: AssessmentStatus.pending_group_score.value,
    }
    back_status = status_map.get(back_level, AssessmentStatus.pending_district_score.value)
    assessment.status = back_status
    assessment.current_level = back_level
    assessment.supplement_by_level = None
    assessment.updated_at = datetime.utcnow()

    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="submit_supplement",
        detail=f"提交补充凭证，回到{back_level}层继续评分。补充说明：{response or '无'}",
    )

    await db.commit()
    await db.refresh(assessment)
    return assessment


# ======================================================================
# 考核详情
# ======================================================================


async def get_assessment_detail(
    db: AsyncSession,
    assessment_id: int,
    user: User,
) -> Optional[Assessment]:
    """获取考核详情（含权限校验）"""
    result = await db.execute(
        select(Assessment)
        .options(
            selectinload(Assessment.work_item),
            selectinload(Assessment.initiator),
            selectinload(Assessment.sponsor),
            selectinload(Assessment.department),
            selectinload(Assessment.district),
            selectinload(Assessment.scores).selectinload(AssessmentScore.scorer),
            selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
            selectinload(Assessment.scores).selectinload(AssessmentScore.attachments).selectinload(AssessmentAttachment.uploader),
            selectinload(Assessment.supplement_requests).selectinload(AssessmentSupplementRequest.requester),
            selectinload(Assessment.supplement_requests).selectinload(AssessmentSupplementRequest.supplier),
            selectinload(Assessment.supplement_requests).selectinload(AssessmentSupplementRequest.attachments).selectinload(AssessmentAttachment.uploader),
            selectinload(Assessment.appeal).selectinload(AssessmentAppeal.ai_opinions),
            selectinload(Assessment.appeal).selectinload(AssessmentAppeal.attachments).selectinload(AssessmentAttachment.uploader),
            selectinload(Assessment.appeal).selectinload(AssessmentAppeal.appellant),
            selectinload(Assessment.operation_logs).selectinload(AssessmentOperationLog.operator),
        )
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        return None

    # 自动检查异议期是否过期
    await _auto_expire_appeal_period(db, assessment)
    # 兜底：AI审查流程卡住时自动流转
    await _auto_advance_appeal_progress(db, assessment)

    # 权限校验
    level = _get_effective_role_level(user)
    if level >= RoleLevel.REGULATOR:
        return assessment
    if level >= RoleLevel.DEPT_DIRECTOR:
        dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
        if assessment.department_id in dept_ids:
            return assessment
        # 也可能是区域角色，检查区域
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if assessment.district_id in district_ids:
            return assessment
    elif level >= RoleLevel.DISTRICT_MANAGER:
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if assessment.district_id in district_ids:
            return assessment
    else:
        # 普通员工：只能看自己主办的
        if assessment.sponsor_id == user.id:
            return assessment

    return None  # 无权限


async def get_my_assessments(
    db: AsyncSession,
    user: User,
    page: int = 1,
    page_size: int = 20,
    status: Optional[str] = None,
    month: Optional[str] = None,
    keyword: Optional[str] = None,
) -> Tuple[int, List[Assessment]]:
    """获取我参与的考核列表（我主办的 + 我作为参与人被评分的）"""
    # 我作为任一层参与人的考核ID
    participant_assessment_ids = (
        select(AssessmentScore.assessment_id)
        .join(
            AssessmentScoreParticipant,
            AssessmentScoreParticipant.score_id == AssessmentScore.id,
        )
        .where(AssessmentScoreParticipant.user_id == user.id)
    )
    query = select(Assessment).where(
        or_(
            Assessment.sponsor_id == user.id,
            Assessment.id.in_(participant_assessment_ids),
        )
    )

    if status:
        query = query.where(Assessment.status == status)
    if keyword:
        query = query.where(
            Assessment.work_item.has(WorkItem.title.contains(keyword))
        )
    if month:
        from sqlalchemy import text as sa_text
        query = query.where(sa_text(
            "strftime('%Y-%m', initiated_at) = :month"
        ).params(month=month))

    query = query.options(
        selectinload(Assessment.work_item),
        selectinload(Assessment.sponsor),
        selectinload(Assessment.department),
        selectinload(Assessment.district),
        selectinload(Assessment.appeal),
        selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
    )

    count_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = count_result.scalar()

    query = query.order_by(Assessment.initiated_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    # 自动检查异议期是否过期
    await _auto_expire_appeal_period_batch(db, items)
    await _auto_advance_appeal_progress_batch(db, items)
    await _auto_advance_ai_scoring_batch(db, items)

    return total, items


# ======================================================================
# 非考核项
# ======================================================================


async def mark_non_assessment(
    db: AsyncSession,
    work_item_id: int,
    user: User,
    remark: Optional[str] = None,
) -> NonAssessmentItem:
    """标记为非考核项"""
    # 检查工作项
    wi_result = await db.execute(select(WorkItem).where(WorkItem.id == work_item_id))
    work_item = wi_result.scalar_one_or_none()
    if not work_item:
        raise ValueError("工作项不存在")

    # 权限检查
    level = _get_effective_role_level(user)
    if level < RoleLevel.REGULATOR:
        if level >= RoleLevel.DEPT_DIRECTOR:
            dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
            if work_item.department_id not in dept_ids:
                raise ValueError("无权限：只能标记本部门的工作项")
        elif level >= RoleLevel.DISTRICT_MANAGER:
            # 工作项区域 = sponsor 区域，无区域默认香港；无主办人时用操作人区域兜底
            wi_district_id = await get_work_item_district_id(db, work_item, fallback_user=user)
            district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
            if wi_district_id not in district_ids:
                raise ValueError("无权限：只能标记本区域的工作项")
        else:
            if work_item.sponsor_id != user.id:
                raise ValueError("无权限：只能标记自己主办的工作项")

    # 检查是否有进行中的考核
    assess_result = await db.execute(
        select(Assessment).where(
            Assessment.work_item_id == work_item_id,
            Assessment.status != AssessmentStatus.cancelled.value,
        )
    )
    if assess_result.scalar_one_or_none():
        raise ValueError("该工作项已有进行中的考核，不能标记为非考核项")

    # 检查是否已标记
    existing_result = await db.execute(
        select(NonAssessmentItem).where(NonAssessmentItem.work_item_id == work_item_id)
    )
    existing = existing_result.scalar_one_or_none()
    if existing:
        if existing.is_active:
            raise ValueError("该工作项已标记为非考核项")
        else:
            # 已撤销的，重新激活
            existing.is_active = True
            existing.marked_by = user.id
            existing.remark = remark
            existing.revoked_by = None
            existing.revoked_at = None
            existing.created_at = datetime.utcnow()
            item = existing
    else:
        item = NonAssessmentItem(
            work_item_id=work_item_id,
            marked_by=user.id,
            remark=remark,
            is_active=True,
        )
        db.add(item)

    await add_operation_log(
        db,
        assessment_id=None,
        work_item_id=work_item_id,
        operator_id=user.id,
        action="mark_non_assessment",
        detail=f"标记为非考核项。备注：{remark or '无'}",
    )

    await db.commit()
    await db.refresh(item)
    return item


async def revoke_non_assessment(
    db: AsyncSession,
    work_item_id: int,
    user: User,
) -> NonAssessmentItem:
    """撤销非考核项标记"""
    result = await db.execute(
        select(NonAssessmentItem)
        .options(selectinload(NonAssessmentItem.work_item))
        .where(NonAssessmentItem.work_item_id == work_item_id)
    )
    item = result.scalar_one_or_none()
    if not item or not item.is_active:
        raise ValueError("非考核项标记不存在或已撤销")

    # 部门总监及以上可撤销
    level = _get_effective_role_level(user)
    if level < RoleLevel.DEPT_DIRECTOR:
        raise ValueError("无权限：需要部门总监及以上角色")

    # 部门总监只能撤销本部门的（含附加角色中的部门）
    if level < RoleLevel.REGULATOR and level >= RoleLevel.DEPT_DIRECTOR:
        dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
        if item.work_item and item.work_item.department_id not in dept_ids:
            raise ValueError("无权限：只能撤销本部门的非考核项")

    item.is_active = False
    item.revoked_by = user.id
    item.revoked_at = datetime.utcnow()

    await add_operation_log(
        db,
        assessment_id=None,
        work_item_id=work_item_id,
        operator_id=user.id,
        action="revoke_non_assessment",
        detail="撤销非考核项标记",
    )

    await db.commit()
    await db.refresh(item)
    return item


async def get_non_assessment_list(
    db: AsyncSession,
    user: User,
    page: int = 1,
    page_size: int = 20,
    keyword: Optional[str] = None,
    department_id: Optional[int] = None,
    district_id: Optional[int] = None,
    month: Optional[str] = None,
) -> Tuple[int, List[NonAssessmentItem]]:
    """获取非考核项列表"""
    query = select(NonAssessmentItem).where(NonAssessmentItem.is_active == True)  # noqa

    # 权限过滤（工作项区域以 work_items.district_id 为准，未分配视为香港）
    level = _get_effective_role_level(user)
    if level >= RoleLevel.REGULATOR:
        pass
    elif level >= RoleLevel.DEPT_DIRECTOR:
        dept_ids = _get_department_ids_for_role(user, RoleLevel.DEPT_DIRECTOR)
        if dept_ids:
            query = query.where(
                NonAssessmentItem.work_item.has(WorkItem.department_id.in_(dept_ids))
            )
        else:
            # 纯区域角色：按工作项区域过滤
            district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
            if district_ids:
                query = query.where(
                    NonAssessmentItem.work_item.has(work_item_district_condition(district_ids))
                )
            else:
                query = query.where(
                    NonAssessmentItem.work_item.has(WorkItem.sponsor_id == user.id)
                )
    elif level >= RoleLevel.DISTRICT_MANAGER:
        district_ids = _get_district_ids_for_role(user, RoleLevel.DISTRICT_MANAGER)
        if district_ids:
            query = query.where(
                NonAssessmentItem.work_item.has(work_item_district_condition(district_ids))
            )
        else:
            query = query.where(
                NonAssessmentItem.work_item.has(WorkItem.sponsor_id == user.id)
            )
    else:
        query = query.where(
            NonAssessmentItem.work_item.has(WorkItem.sponsor_id == user.id)
        )

    if keyword:
        query = query.where(
            NonAssessmentItem.work_item.has(WorkItem.title.contains(keyword))
        )
    if department_id:
        query = query.where(
            NonAssessmentItem.work_item.has(WorkItem.department_id == department_id)
        )
    if district_id:
        # 按工作项区域筛选（work_items.district_id，未分配计入香港）
        query = query.where(
            NonAssessmentItem.work_item.has(work_item_district_condition([district_id]))
        )
    if month:
        from sqlalchemy import text as sa_text
        query = query.where(
            sa_text("strftime('%Y-%m', non_assessment_items.created_at) = :month").params(month=month)
        )

    query = query.options(
        selectinload(NonAssessmentItem.work_item),
        selectinload(NonAssessmentItem.marker),
    )

    count_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = count_result.scalar()

    query = query.order_by(NonAssessmentItem.created_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = result.scalars().all()
    return total, items


# ======================================================================
# 异议处理
# ======================================================================

async def confirm_no_objection(
    db: AsyncSession,
    assessment_id: int,
    user: User,
) -> Assessment:
    """确认无异议：主办人/最终层参与人各自确认；全员确认后跳过AI审查与裁定直接完结"""
    result = await db.execute(
        select(Assessment)
        .options(
            selectinload(Assessment.appeal),
            selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
        )
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核项不存在")

    eligible = _get_appeal_eligible_user_ids(assessment)
    if user.id not in eligible:
        raise ValueError("无权限：只有主办人或最终评分层参与人可确认")

    # 先自动检查异议期是否过期
    await _auto_expire_appeal_period(db, assessment)

    # 状态校验：必须在异议期
    if assessment.status != AssessmentStatus.appeal_period.value:
        raise ValueError("当前状态不可确认（考核已完结或已发起异议）")

    if assessment.appeal:
        raise ValueError("已有异议发起，无需确认")

    confirmations = list(assessment.no_objection_confirmations or [])
    if user.id in confirmations:
        raise ValueError("您已确认过无异议")

    confirmations.append(user.id)
    assessment.no_objection_confirmations = confirmations
    assessment.updated_at = datetime.utcnow()

    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="no_objection",
        detail="确认无异议",
    )

    # 全员确认 → 直接完结（已裁定，维持原评分）
    if eligible.issubset(set(confirmations)):
        assessment.status = AssessmentStatus.completed.value
        assessment.completed_at = datetime.utcnow()
        assessment.updated_at = datetime.utcnow()
        # 指错得分结算：无异议完结项裁定分 = 集团总监分（final_score）
        await _settle_error_bonuses(db, assessment, assessment.final_score)
        await add_operation_log(
            db,
            assessment_id=assessment.id,
            work_item_id=assessment.work_item_id,
            operator_id=user.id,
            action="no_objection_complete",
            detail="全员确认无异议，跳过AI审查与裁定，考核完结（已裁定，维持原评分）",
        )

    await db.commit()
    await db.refresh(assessment)
    return assessment


async def submit_appeal(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    reason: str,
    attachments: Optional[List] = None,
) -> AssessmentAppeal:
    """发起异议（主办人或最终层参与人）"""
    result = await db.execute(
        select(Assessment)
        .options(
            selectinload(Assessment.appeal),
            selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
        )
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核项不存在")

    # 权限：主办人或最终层参与人
    eligible = _get_appeal_eligible_user_ids(assessment)
    if user.id not in eligible:
        raise ValueError("无权限：只有主办人或最终评分层参与人才能发起异议")

    # 先自动检查异议期是否过期
    await _auto_expire_appeal_period(db, assessment)

    # 状态校验：必须在异议期
    if assessment.status != AssessmentStatus.appeal_period.value:
        raise ValueError("当前状态不可发起异议")

    # 不能重复发起
    if assessment.appeal:
        raise ValueError("已发起过异议，请勿重复提交")

    # 创建异议记录
    appeal = AssessmentAppeal(
        assessment_id=assessment.id,
        appellant_id=user.id,
        reason=reason,
        ai_status="pending",
    )
    db.add(appeal)
    await db.flush()

    # 异议凭证（2026-12-01）：图片/文字凭证挂到异议记录上，供 AI 审查与裁定参考
    saved_att = 0
    for att in (attachments or []):
        if not att:
            continue
        file_type = (getattr(att, "file_type", None) or "").strip()
        content = (getattr(att, "content", None) or "").strip()
        file_path = (getattr(att, "file_path", None) or "").strip()
        if file_type == "image" and not file_path:
            continue
        if file_type != "image" and not content:
            continue
        db.add(AssessmentAttachment(
            assessment_id=assessment.id,
            type=AttachmentType.appeal.value,
            appeal_id=appeal.id,
            uploader_id=user.id,
            file_type=file_type or "text",
            file_name=(getattr(att, "file_name", None) or None),
            file_path=file_path or None,
            content=content or None,
        ))
        saved_att += 1

    # 更新考核状态
    prev_status = assessment.status
    assessment.status = AssessmentStatus.appealed.value
    assessment.updated_at = datetime.utcnow()

    # 操作日志
    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="appeal",
        detail=f"发起异议：{reason[:50]}，原状态：{prev_status}"
               + (f"，附凭证{saved_att}份" if saved_att else ""),
    )

    await db.commit()
    await db.refresh(appeal)

    # 触发 AI 中立审查（后台任务：无配置模型时直接流转待裁定）
    import asyncio
    from services.appeal_ai_service import run_appeal_ai_review
    asyncio.create_task(run_appeal_ai_review(appeal.id))

    return appeal


async def submit_appeal_comment(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    content: str,
) -> AssessmentAppeal:
    """监察主任/集团总监对异议提交补充意见（作为裁定参考材料）"""
    result = await db.execute(
        select(Assessment)
        .options(selectinload(Assessment.appeal))
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核项不存在")

    level = _get_effective_role_level(user)
    if level < RoleLevel.REGULATOR:
        raise ValueError("无权限：需要监察主任及以上角色")

    appeal = assessment.appeal
    if not appeal:
        raise ValueError("该考核项暂无异议")

    if assessment.status not in (
        AssessmentStatus.appealed.value,
        AssessmentStatus.ai_reviewing.value,
        AssessmentStatus.pending_ruling.value,
    ):
        raise ValueError("当前状态不可提交补充意见")

    if level >= RoleLevel.GROUP_DIRECTOR:
        appeal.group_director_comment = content
        comment_type = "集团总监补充意见"
    else:
        appeal.regulator_comment = content
        comment_type = "监察主任补充意见"

    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="appeal_comment",
        detail=f"{comment_type}：{content[:50]}",
    )

    await db.commit()
    await db.refresh(appeal)
    return appeal


# ======================================================================
# 最终裁定
# ======================================================================


async def get_pending_ruling_list(
    db: AsyncSession,
    user: User,
    page: int = 1,
    page_size: int = 20,
) -> Tuple[int, List[Assessment]]:
    """待裁定列表：集团总监及以上，状态=待裁定"""
    level = _get_effective_role_level(user)
    if level < RoleLevel.GROUP_DIRECTOR:
        return 0, []

    query = select(Assessment).where(
        Assessment.status == AssessmentStatus.pending_ruling.value
    )

    query = query.options(
        selectinload(Assessment.work_item),
        selectinload(Assessment.sponsor),
        selectinload(Assessment.department),
        selectinload(Assessment.district),
        selectinload(Assessment.appeal),
    )

    count_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = count_result.scalar()

    query = query.order_by(Assessment.initiated_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())

    return total, items


async def submit_ruling(
    db: AsyncSession,
    assessment_id: int,
    user: User,
    ruling_action: str,
    adjusted_score: Optional[float],
    comment: str,
) -> Assessment:
    """最终裁定：维持原评分 / 调整分数（集团总监及以上，代录总裁线下裁定结果）"""
    result = await db.execute(
        select(Assessment)
        .options(
            selectinload(Assessment.appeal),
            selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
        )
        .where(Assessment.id == assessment_id)
    )
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise ValueError("考核项不存在")

    level = _get_effective_role_level(user)
    if level < RoleLevel.GROUP_DIRECTOR:
        raise ValueError("无权限：需要集团总监及以上角色")

    if assessment.status != AssessmentStatus.pending_ruling.value:
        raise ValueError("当前状态不可裁定")

    if ruling_action not in ("maintain", "adjust"):
        raise ValueError("裁定操作无效")

    ruling_data = {
        "action": ruling_action,
        "comment": comment,
        "original_score": assessment.final_score,
    }

    if ruling_action == "adjust":
        if adjusted_score is None:
            raise ValueError("调整分数不能为空")
        _ok, _msg = validate_score_range(adjusted_score, "调整分数")
        if not _ok:
            raise ValueError(_msg)
        if not comment or not comment.strip():
            raise ValueError("调整分数时必须填写裁定意见")
        adjusted_score = float(adjusted_score)

        old_final = assessment.final_score or 0
        assessment.final_score = adjusted_score
        ruling_data["adjusted_score"] = adjusted_score

        # 集团总监层评分的参与人分摊按比例缩放，并同步更新该层总分（裁定即最终集团层评分）
        if old_final > 0:
            ratio = adjusted_score / old_final
            for score in assessment.scores:
                if score.level == ScoreLevel.group.value:
                    score.total_score = adjusted_score
                    if score.participants:
                        for p in score.participants:
                            p.score = round(p.score * ratio, 2)

    # 更新异议记录（异议期自动流转的没有 appeal）
    appeal = assessment.appeal
    if appeal:
        appeal.ruling_result = json.dumps(ruling_data, ensure_ascii=False)
        appeal.ruled_by = user.id
        appeal.ruled_at = datetime.utcnow()

    assessment.status = AssessmentStatus.completed.value
    assessment.completed_at = datetime.utcnow()
    assessment.updated_at = datetime.utcnow()

    # 指错得分结算：裁定分 = 维持的原评分 / 调整后的新分
    await _settle_error_bonuses(db, assessment, assessment.final_score)

    action_text = "维持原评分" if ruling_action == "maintain" else f"调整分数为 {adjusted_score}"
    await add_operation_log(
        db,
        assessment_id=assessment.id,
        work_item_id=assessment.work_item_id,
        operator_id=user.id,
        action="ruling",
        detail=f"最终裁定：{action_text}"
        + (f"，意见：{comment[:50]}" if comment else "")
        + "（代录总裁线下裁定结果）",
    )

    await db.commit()
    await db.refresh(assessment)
    return assessment


# ======================================================================
# 管理员：全集团考核管理
# ======================================================================

async def get_all_assessments(
    db: AsyncSession,
    page: int = 1,
    page_size: int = 20,
    month: Optional[str] = None,
    status: Optional[str] = None,
    district_id: Optional[int] = None,
    department_id: Optional[int] = None,
    keyword: Optional[str] = None,
    scorer_id: Optional[int] = None,
) -> Tuple[int, List[Assessment]]:
    """管理员获取全集团考核列表（按月、状态、得分人等筛选）

    scorer_id：筛出该得分人有分摊得分的考核单。
    得分口径与统计一致：集团层参与人分摊；无参与人分配时总分归主办人。
    """
    from sqlalchemy import text as sa_text

    query = select(Assessment)

    if scorer_id:
        # 该人作为集团层参与人有分摊得分的考核
        part_subq = (
            select(AssessmentScore.assessment_id)
            .join(AssessmentScoreParticipant, AssessmentScoreParticipant.score_id == AssessmentScore.id)
            .where(
                AssessmentScore.level == ScoreLevel.group.value,
                AssessmentScoreParticipant.user_id == scorer_id,
            )
        )
        # 无任何集团层参与人分配的考核：总分归主办人
        has_group_parts = exists(
            select(1)
            .select_from(AssessmentScoreParticipant)
            .join(AssessmentScore, AssessmentScore.id == AssessmentScoreParticipant.score_id)
            .where(
                AssessmentScore.assessment_id == Assessment.id,
                AssessmentScore.level == ScoreLevel.group.value,
            )
        )
        query = query.where(or_(
            Assessment.id.in_(part_subq),
            and_(Assessment.sponsor_id == scorer_id, ~has_group_parts),
        ))

    if month:
        query = query.where(sa_text(
            "strftime('%Y-%m', initiated_at) = :month"
        ).params(month=month))
    if status:
        query = query.where(Assessment.status == status)
    if district_id:
        query = query.where(Assessment.district_id == district_id)
    if department_id:
        query = query.where(Assessment.department_id == department_id)
    if keyword:
        query = query.where(
            Assessment.work_item.has(WorkItem.title.contains(keyword))
        )

    query = query.options(
        selectinload(Assessment.work_item),
        selectinload(Assessment.sponsor),
        selectinload(Assessment.department),
        selectinload(Assessment.district),
        selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
    )

    # count
    count_result = await db.execute(select(func.count()).select_from(query.subquery()))
    total = count_result.scalar()

    query = query.order_by(Assessment.initiated_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(query)
    items = list(result.scalars().all())

    # 自动检查异议期过期
    await _auto_expire_appeal_period_batch(db, items)
    await _auto_advance_appeal_progress_batch(db, items)
    await _auto_advance_ai_scoring_batch(db, items)

    return total, items


async def export_assessments_excel(
    db: AsyncSession,
    month: Optional[str] = None,
    status: Optional[str] = None,
    district_id: Optional[int] = None,
    department_id: Optional[int] = None,
    keyword: Optional[str] = None,
) -> bytes:
    """导出全集团考核 Excel"""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    from models import WorkItem, User, Department, District

    # 查出所有数据（不分页）
    total, _ = await get_all_assessments(
        db=db, page=1, page_size=10000,
        month=month, status=status,
        district_id=district_id, department_id=department_id,
        keyword=keyword,
    )
    # 重新查询一次（因为上面的会被分页截断）
    _, items = await get_all_assessments(
        db=db, page=1, page_size=max(total, 1),
        month=month, status=status,
        district_id=district_id, department_id=department_id,
        keyword=keyword,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "考核项目"

    # 表头
    headers = [
        "序号", "工作项编号", "工作项标题", "主办人", "部门", "区域",
        "发起时间", "状态", "区总评分", "规管评分", "集团总监评分", "考核分值", "参与人得分",
    ]
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")

    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")

    # 状态映射
    from models import AssessmentStatus as AS
    status_map = {
        AS.pending_dept_confirm.value: "待部门确认",
        AS.ai_scoring.value: "AI评分中",
        AS.pending_district_score.value: "待区总评分",
        AS.pending_regulator_score.value: "待规管评分",
        AS.pending_group_score.value: "待集团总监评分",
        AS.pending_supplement.value: "待补充凭证",
        AS.appeal_period.value: "异议期",
        AS.appealed.value: "已提异议",
        AS.ai_reviewing.value: "AI审查中",
        AS.pending_ruling.value: "待裁定",
        AS.completed.value: "已裁定",
        AS.cancelled.value: "已终止",
    }

    for idx, a in enumerate(items, 1):
        row = idx + 1
        # 各层级评分
        district_score_val = ""
        regulator_score_val = ""
        group_score_val = ""
        final_score = ""
        participant_score_val = ""
        if a.scores:
            for s in a.scores:
                if s.level == ScoreLevel.district.value:
                    district_score_val = s.total_score
                elif s.level == ScoreLevel.regulator.value:
                    regulator_score_val = s.total_score
                elif s.level == ScoreLevel.group.value:
                    group_score_val = s.total_score
                    # 参与人得分：取集团层分摊（裁定调整时已同步缩放）
                    if s.participants:
                        participant_score_val = "；".join(
                            f"{p.user_name}：{p.score}分" for p in s.participants
                        )
            # 最终分：优先取裁定后的 final_score（调整分数裁定会更新它），无则回退最高层级评分
            if a.final_score is not None:
                final_score = a.final_score
            elif group_score_val != "":
                final_score = group_score_val
            elif regulator_score_val != "":
                final_score = regulator_score_val
            elif district_score_val != "":
                final_score = district_score_val

        ws.cell(row=row, column=1, value=idx)
        ws.cell(row=row, column=2, value=f"WI-{a.work_item_id}" if a.work_item_id else "")
        ws.cell(row=row, column=3, value=a.work_item.title if a.work_item else "")
        ws.cell(row=row, column=4, value=(a.sponsor.real_name or a.sponsor.username) if a.sponsor else "")
        ws.cell(row=row, column=5, value=a.department.name if a.department else "")
        ws.cell(row=row, column=6, value=a.district.name if a.district else "")
        ws.cell(row=row, column=7, value=a.initiated_at.strftime("%Y-%m-%d %H:%M") if a.initiated_at else "")
        ws.cell(row=row, column=8, value=status_map.get(a.status, a.status))
        ws.cell(row=row, column=9, value=district_score_val)
        ws.cell(row=row, column=10, value=regulator_score_val)
        ws.cell(row=row, column=11, value=group_score_val)
        ws.cell(row=row, column=12, value=final_score)
        ws.cell(row=row, column=13, value=participant_score_val)

    # 调整列宽
    col_widths = [6, 14, 35, 12, 14, 12, 18, 14, 10, 10, 12, 10, 30]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()


# ======================================================================
# 按得分人统计
# ======================================================================

async def get_my_error_bonus_summary(
    db: AsyncSession,
    user: User,
    month: Optional[str] = None,
) -> dict:
    """我的考核指错得分（PRD 6.7.2）

    逐条返回该用户作为评分人的 AssessmentErrorBonus 记录（pending/confirmed/reverted），
    total 只计 confirmed。
    """
    from sqlalchemy import text as sa_text

    query = (
        select(AssessmentErrorBonus)
        .options(
            selectinload(AssessmentErrorBonus.assessment).selectinload(Assessment.work_item),
        )
        .where(AssessmentErrorBonus.user_id == user.id)
    )
    if month:
        query = query.where(AssessmentErrorBonus.month == month)
    query = query.order_by(AssessmentErrorBonus.created_at.desc())

    result = await db.execute(query)
    rows = list(result.scalars().all())

    status_names = {"tentative": "暂计", "confirmed": "已证实", "retracted": "已扣回"}
    items = []
    summary = {"tentative": 0, "confirmed": 0, "retracted": 0, "total": 0}
    for b in rows:
        a = b.assessment
        title = a.work_item.title if a and a.work_item else f"WI-{b.assessment_id}"
        items.append({
            "id": b.id,
            "assessment_id": b.assessment_id,
            "work_item_id": a.work_item_id if a else None,
            "title": title,
            "level": b.level,
            "level_name": {"regulator": "监察评分", "group": "集团总监评分"}.get(b.level, b.level),
            "score": b.own_score,
            "prev_score": b.prev_level_score,
            "ruling_score": b.ruling_score,
            "bonus_status": b.status,
            "status_name": status_names.get(b.status, b.status),
            "created_at": b.created_at.isoformat() if b.created_at else None,
            "settled_at": b.updated_at.isoformat() if (b.status in ("confirmed", "retracted") and b.updated_at) else None,
        })
        if b.status in summary:
            summary[b.status] += 1
    summary["total"] = summary["confirmed"]
    return {"summary": summary, "items": items}


async def get_personal_score_summary(
    db: AsyncSession,
    month: Optional[str] = None,
    department_id: Optional[int] = None,
    district_id: Optional[int] = None,
    scorer_id: Optional[int] = None,
) -> List[dict]:
    """按得分人统计：某月已完结考核中每个参与人的最终得分汇总

    口径：
    - 月份按考核发起时间（initiated_at）过滤，与其他列表一致
    - 只统计已完结（completed/已裁定）的考核
    - 得分取集团层参与人分摊（裁定调整时已同步缩放）；无参与人分配时总分归主办人
    """
    from sqlalchemy import text as sa_text

    query = (
        select(Assessment)
        .options(
            selectinload(Assessment.work_item),
            selectinload(Assessment.sponsor),
            selectinload(Assessment.department),
            selectinload(Assessment.district),
            selectinload(Assessment.scores).selectinload(AssessmentScore.participants),
        )
        .where(Assessment.status == AssessmentStatus.completed.value)
    )
    if month:
        query = query.where(sa_text(
            "strftime('%Y-%m', initiated_at) = :month"
        ).params(month=month))
    if department_id:
        query = query.where(Assessment.department_id == department_id)
    if district_id:
        query = query.where(Assessment.district_id == district_id)

    result = await db.execute(query)
    items = list(result.scalars().all())

    # 指错得分（PRD 6.7.2）：error_bonus_sum 仅统计"已证实"
    bonus_map: dict = {}
    a_ids = [a.id for a in items]
    if a_ids:
        bonus_result = await db.execute(
            select(AssessmentErrorBonus).where(
                AssessmentErrorBonus.assessment_id.in_(a_ids),
                AssessmentErrorBonus.status == "confirmed",
            )
        )
        for b in bonus_result.scalars().all():
            bonus_map.setdefault(b.user_id, {})[b.assessment_id] = b

    # 聚合：user_id -> 汇总
    summary: dict = {}
    for a in items:
        group_score = None
        for s in a.scores:
            if s.level == ScoreLevel.group.value:
                group_score = s
                break
        if group_score and group_score.participants:
            entries = [(p.user_id, p.user_name, float(p.score)) for p in group_score.participants]
        else:
            # 无参与人分配：总分归主办人；历史数据可能无主办人，归入「（无主办人）」桶
            if a.sponsor:
                name = a.sponsor.real_name or a.sponsor.username
                uid = a.sponsor_id
            else:
                name = "（无主办人）"
                uid = None
            total = a.final_score if a.final_score is not None else (group_score.total_score if group_score else 0)
            entries = [(uid, name, float(total))]

        title = a.work_item.title if a.work_item else f"WI-{a.work_item_id}"
        for uid, uname, score in entries:
            key = "none" if uid is None else uid
            if key not in summary:
                summary[key] = {
                    "user_id": uid,
                    "user_name": uname,
                    "total_score": 0.0,
                    "item_count": 0,
                    "error_bonus": 0,
                    "items": [],
                }
            summary[key]["total_score"] = round(summary[key]["total_score"] + score, 2)
            summary[key]["item_count"] += 1
            b = bonus_map.get(uid, {}).get(a.id)
            if b:
                summary[key]["error_bonus"] += 1
            summary[key]["items"].append({
                "assessment_id": a.id,
                "work_item_id": a.work_item_id,
                "title": title,
                "score": score,
                "error_bonus": 1 if b else 0,
                "error_bonus_status": b.status if b else None,
                "department_name": a.department.name if a.department else "",
                "district_name": a.district.name if a.district else "",
                "initiated_at": a.initiated_at.isoformat() if a.initiated_at else None,
            })

    # 补充参与人部门/区域（"none" 桶无对应用户，跳过）
    if summary:
        uid_keys = [k for k in summary.keys() if isinstance(k, int)]
        user_result = await db.execute(
            select(User).options(
                selectinload(User.department),
                selectinload(User.district),
            ).where(User.id.in_(uid_keys))
        )
        for u in user_result.scalars().all():
            if u.id in summary:
                summary[u.id]["department_name"] = u.department.name if u.department else ""
                summary[u.id]["district_name"] = u.district.name if u.district else ""

    # 按总分降序
    out = sorted(summary.values(), key=lambda x: -x["total_score"])
    if scorer_id is not None:
        out = [s for s in out if s["user_id"] == scorer_id]
    for s in out:
        s.setdefault("department_name", "")
        s.setdefault("district_name", "")
    return out


async def export_personal_score_excel(
    db: AsyncSession,
    month: Optional[str] = None,
    department_id: Optional[int] = None,
    district_id: Optional[int] = None,
    scorer_id: Optional[int] = None,
) -> bytes:
    """导出按得分人统计 Excel

    结构：
    - Sheet「汇总」：全员汇总（排名/姓名/部门/区域/考核项数/总得分/指错次数）
    - 每个员工一个明细 sheet（sheet 名=姓名，重名自动加序号）：
      序号/工作项标题/所属部门/区域/得分/考核指错/发起时间，底部加汇总行
    月份由路由层强制必填。
    """
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    summary = await get_personal_score_summary(db, month, department_id, district_id, scorer_id)

    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    total_font = Font(bold=True)
    total_fill = PatternFill(start_color="D9E2F3", end_color="D9E2F3", fill_type="solid")
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def _style_header(ws, headers, widths):
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = border
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
        ws.freeze_panes = "A2"

    # ---------- Sheet 1: 汇总 ----------
    ws = wb.active
    ws.title = "汇总"
    headers = ["排名", "姓名", "部门", "区域", "考核项数", "总得分", "考核指错次数"]
    _style_header(ws, headers, [6, 12, 18, 12, 10, 10, 13])
    for idx, s_item in enumerate(summary, 1):
        row = idx + 1
        values = [
            idx,
            s_item["user_name"],
            s_item.get("department_name", ""),
            s_item.get("district_name", ""),
            s_item["item_count"],
            s_item["total_score"],
            s_item.get("error_bonus", 0),
        ]
        for col, v in enumerate(values, 1):
            cell = ws.cell(row=row, column=col, value=v)
            cell.border = border
            if col in (1, 5, 6, 7):
                cell.alignment = Alignment(horizontal="center")
        if s_item.get("total_score", 0) and idx <= 3:
            ws.cell(row=row, column=6).font = Font(bold=True, color="C00000")

    # ---------- 每个员工一个明细 sheet ----------
    used_names = {"汇总"}
    detail_headers = ["序号", "工作项标题", "所属部门", "区域", "得分", "考核指错", "发起时间"]
    detail_widths = [6, 42, 16, 12, 9, 11, 18]

    for s_item in summary:
        name = s_item["user_name"] or f"用户#{s_item['user_id']}"
        # sheet 名唯一 + Excel 合法（<=31字符，去除非法字符）
        safe = str(name)[:31]
        for ch in ":\\/?*[]":
            safe = safe.replace(ch, "_")
        sheet_name = safe
        n = 2
        while sheet_name in used_names:
            suffix = f"({n})"
            sheet_name = f"{safe[:31-len(suffix)]}{suffix}"
            n += 1
        used_names.add(sheet_name)

        ws_d = wb.create_sheet(sheet_name)
        _style_header(ws_d, detail_headers, detail_widths)

        r = 2
        for i, it in enumerate(s_item["items"], 1):
            initiated = it.get("initiated_at")
            initiated_str = ""
            if initiated:
                try:
                    from datetime import datetime as _dt
                    initiated_str = _dt.fromisoformat(initiated).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    initiated_str = str(initiated)
            values = [
                i,
                it["title"],
                it.get("department_name", ""),
                it.get("district_name", ""),
                it["score"],
                it.get("error_bonus", 0) or "",
                initiated_str,
            ]
            for col, v in enumerate(values, 1):
                cell = ws_d.cell(row=r, column=col, value=v)
                cell.border = border
                if col in (1, 5, 6):
                    cell.alignment = Alignment(horizontal="center")
            r += 1

        # 底部汇总行
        total_score = s_item["total_score"]
        item_count = s_item["item_count"]
        bonus_count = s_item.get("error_bonus", 0)
        ws_d.cell(row=r, column=1, value="汇总")
        ws_d.cell(row=r, column=2, value=f"共 {item_count} 项")
        ws_d.cell(row=r, column=5, value=total_score)
        ws_d.cell(row=r, column=6, value=bonus_count if bonus_count else "")
        for col in range(1, len(detail_headers) + 1):
            cell = ws_d.cell(row=r, column=col)
            cell.font = total_font
            cell.fill = total_fill
            cell.border = border
            if col in (1, 5, 6):
                cell.alignment = Alignment(horizontal="center")

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()
