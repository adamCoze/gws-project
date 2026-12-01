"""考核模块路由"""
import logging
from typing import Optional, List, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from services.assessment_service import _calc_my_score, _can_user_appeal

from database import get_db
from auth import get_current_user, require_role
from models import (
    User,
    RoleLevel,
    WorkItem,
    Assessment,
    AssessmentStatus,
    ScoreLevel,
    Department,
)
from schemas import (
    PendingAssessmentItemOut,
    AssessmentListItemOut,
    AssessmentDetailOut,
    ScoreSubmitRequest,
    SupplementRequestCreate,
    SupplementSubmitRequest,
    AppealSubmitRequest,
    AppealCommentRequest,
    RulingSubmitRequest,
    SupplementRequestOut,
    NonAssessmentMarkRequest,
    NonAssessmentItemOut,
    SkipRuleInfoOut,
    InitiateAssessmentResponse,
    InitiateAssessmentBody,
    SuccessResponse,
)
from services.assessment_service import (
    get_pending_items,
    get_pending_months,
    initiate_assessment,
    resolve_sponsor_role,
    calculate_skip_rules,
    get_initial_status,
    get_dept_confirm_list,
    dept_confirm,
    dept_reject,
    get_to_score_list,
    submit_score,
    request_supplement,
    submit_supplement,
    get_assessment_detail,
    get_my_assessments,
    mark_non_assessment,
    revoke_non_assessment,
    get_non_assessment_list,
    submit_appeal,
    submit_appeal_comment,
    confirm_no_objection,
    get_pending_ruling_list,
    submit_ruling,
    get_all_assessments,
    export_assessments_excel,
    get_personal_score_summary,
    export_personal_score_excel,
    get_email_url_map,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/assessment", tags=["assessment"])


def _to_pending_item_out(item: WorkItem) -> dict:
    """将 WorkItem 转为待考核项输出格式"""
    return {
        "work_item_id": item.id,
        "title": item.title,
        "department_id": item.department_id,
        "department_name": item.department.name if item.department else None,
        "district_id": item.district_id if item.district_id else 1,
        "district_name": item.district.name if item.district else "香港",
        "sponsor_id": item.sponsor_id,
        "sponsor_name": (item.sponsor.real_name or item.sponsor.username) if item.sponsor else None,
        "completed_at": item.completed_at,
        "has_email": bool(item.message_id),
        "email_url": None,
    }


# ======================================================================
# 待考核项
# ======================================================================


@router.get("/pending-items", response_model=dict)
async def list_pending_items(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    keyword: Optional[str] = None,
    department_id: Optional[int] = None,
    district_id: Optional[int] = None,
    month: Optional[str] = None,
    sponsor_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """待考核项清单（已完成、未发起考核、未标记非考核项），支持按主办人筛选"""
    total, items = await get_pending_items(
        db, current_user, page, page_size, keyword, department_id, district_id, month, sponsor_id
    )
    # 批量填充邮件链接（当前用户缓存优先，回退任意用户 found 缓存）
    url_map = await get_email_url_map(
        db, current_user.email, [it.id for it in items]
    )
    out_items = []
    for item in items:
        out = _to_pending_item_out(item)
        out["email_url"] = url_map.get(item.id)
        out_items.append(out)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": out_items,
    }


@router.get("/pending-months", response_model=dict)
async def list_pending_months(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """待考核项可选完成月份（按月筛选用）"""
    months = await get_pending_months(db, current_user)
    return {"months": months}


@router.get("/work-catalog", response_model=dict)
async def get_work_catalog_api(
    department_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
):
    """考核项目目录（工作项目 → 工作内容 → 公允时间），发起考核时三级联动用"""
    from services.work_catalog import get_catalog
    return {"departments": get_catalog(department_id)}


@router.get("/check-skip-rule/{work_item_id}", response_model=SkipRuleInfoOut)
async def check_skip_rule(
    work_item_id: int,
    sponsor_role_index: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """查询某个工作项的跳过情况（前端展示用）

    sponsor_role_index: 主办人本人发起时可传所选角色下标（None/-1=主角色），
    用于在发起弹窗中按所选角色实时预览跳过规则与初始状态。
    """
    from sqlalchemy import select
    result = await db.execute(
        select(WorkItem).options(selectinload(WorkItem.sponsor)).where(WorkItem.id == work_item_id)
    )
    work_item = result.scalar_one_or_none()
    if not work_item:
        raise HTTPException(status_code=404, detail="工作项不存在")

    effective_level = None
    if sponsor_role_index is not None and sponsor_role_index >= 0:
        if not work_item.sponsor_id or work_item.sponsor_id != current_user.id:
            raise HTTPException(status_code=400, detail="仅主办人本人发起考核时才能选择角色")
        try:
            chosen = resolve_sponsor_role(current_user, sponsor_role_index)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        effective_level = chosen["level"]

    skip_dept, skip_district, skip_regulator, reason = await calculate_skip_rules(
        db, work_item, work_item.sponsor, effective_level=effective_level
    )
    if effective_level is not None:
        from services.assessment_service import ROLE_LEVEL_ZH
        label = ROLE_LEVEL_ZH.get(effective_level, f"等级{effective_level}")
        reason = f"按所选发起角色「{label}」计算；{reason}" if reason else f"按所选发起角色「{label}」计算"
    initial_status = get_initial_status(skip_dept, skip_district, skip_regulator)

    return SkipRuleInfoOut(
        skip_dept_confirm=skip_dept,
        skip_district_score=skip_district,
        skip_regulator_score=skip_regulator,
        initial_status=initial_status,
        reason=reason,
    )


# ======================================================================
# 发起考核
# ======================================================================


@router.post("/initiate/{work_item_id}", response_model=InitiateAssessmentResponse)
async def initiate_assessment_api(
    work_item_id: int,
    body: Optional[InitiateAssessmentBody] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """发起考核（可选 body：sponsor_role_index 主办人发起角色选择 + 考核项目口径）"""
    role_index = body.sponsor_role_index if body else None
    try:
        assessment = await initiate_assessment(
            db,
            work_item_id,
            current_user,
            sponsor_role_index=role_index,
            work_project=body.work_project if body else None,
            work_content=body.work_content if body else None,
            fair_time=body.fair_time if body else None,
            spent_hours=body.spent_hours if body else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    status_text = {
        AssessmentStatus.pending_dept_confirm.value: "待部门总监确认",
        AssessmentStatus.ai_scoring.value: "AI评分中",
        AssessmentStatus.pending_district_score.value: "待区总评分",
        AssessmentStatus.pending_regulator_score.value: "待监察主任评分",
        AssessmentStatus.pending_group_score.value: "待集团总监评分",
    }.get(assessment.status, assessment.status)

    return InitiateAssessmentResponse(
        assessment_id=assessment.id,
        status=assessment.status,
        status_text=status_text,
        message="考核已发起",
    )


# ======================================================================
# 非考核项
# ======================================================================


@router.post("/non-assessment/{work_item_id}", response_model=SuccessResponse)
async def mark_non_assessment_api(
    work_item_id: int,
    data: Optional[NonAssessmentMarkRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """标记为非考核项"""
    try:
        await mark_non_assessment(
            db, work_item_id, current_user,
            remark=data.remark if data else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SuccessResponse(success=True, message="已标记为非考核项")


@router.delete("/non-assessment/{work_item_id}", response_model=SuccessResponse)
async def revoke_non_assessment_api(
    work_item_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DEPT_DIRECTOR)),
):
    """撤销非考核项标记（部门总监及以上）"""
    try:
        await revoke_non_assessment(db, work_item_id, current_user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SuccessResponse(success=True, message="已撤销非考核项标记")


@router.get("/non-assessment", response_model=dict)
async def list_non_assessment(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    keyword: Optional[str] = None,
    department_id: Optional[int] = None,
    district_id: Optional[int] = None,
    month: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """非考核项列表"""
    total, items = await get_non_assessment_list(
        db, current_user, page, page_size, keyword, department_id, district_id, month
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [NonAssessmentItemOut.model_validate(item).model_dump() for item in items],
    }


# ======================================================================
# 部门总监确认
# ======================================================================


@router.get("/to-confirm", response_model=dict)
async def list_to_confirm(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DEPT_DIRECTOR)),
):
    """待我确认的列表（部门总监）"""
    total, items = await get_dept_confirm_list(db, current_user, page, page_size)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [AssessmentListItemOut.model_validate(item).model_dump() for item in items],
    }


@router.post("/{id}/dept-confirm", response_model=SuccessResponse)
async def dept_confirm_api(
    id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DEPT_DIRECTOR)),
):
    """部门总监确认完成，流转到区总评分"""
    try:
        await dept_confirm(db, id, current_user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SuccessResponse(success=True, message="确认完成")


@router.post("/{id}/dept-reject", response_model=SuccessResponse)
async def dept_reject_api(
    id: int,
    reason: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DEPT_DIRECTOR)),
):
    """部门总监退回（不确认），考核取消，工作项改回进行中"""
    try:
        await dept_reject(db, id, current_user, reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SuccessResponse(success=True, message="已退回")


# ======================================================================
# 评分流程
# ======================================================================


@router.get("/to-score", response_model=dict)
async def list_to_score(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DISTRICT_MANAGER)),
):
    """待我评分的列表（区总/监察/集团总监，按层级过滤）"""
    total, items = await get_to_score_list(db, current_user, page, page_size)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [AssessmentListItemOut.model_validate(item).model_dump() for item in items],
    }


@router.post("/{id}/score", response_model=SuccessResponse)
async def submit_score_api(
    id: int,
    data: ScoreSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DISTRICT_MANAGER)),
):
    """提交评分（根据当前用户角色自动判断评分层级）"""
    # 根据当前用户角色确定评分层级
    user_level = current_user.role_level or 2
    score_level = None

    # 需要先获取考核记录，确认当前处于哪一层
    from sqlalchemy import select as sa_select
    result = await db.execute(sa_select(Assessment).where(Assessment.id == id))
    assessment = result.scalar_one_or_none()
    if not assessment:
        raise HTTPException(status_code=404, detail="考核记录不存在")

    current_level = assessment.current_level

    # 校验当前用户是否有权限评当前层
    if current_level == ScoreLevel.district.value:
        if user_level < RoleLevel.DISTRICT_MANAGER:
            raise HTTPException(status_code=403, detail="无权限：需要区总及以上角色")
        score_level = ScoreLevel.district.value
    elif current_level == ScoreLevel.regulator.value:
        if user_level < RoleLevel.REGULATOR:
            raise HTTPException(status_code=403, detail="无权限：需要监察主任及以上角色")
        score_level = ScoreLevel.regulator.value
    elif current_level == ScoreLevel.group.value:
        if user_level < RoleLevel.GROUP_DIRECTOR:
            raise HTTPException(status_code=403, detail="无权限：需要集团总监及以上角色")
        score_level = ScoreLevel.group.value
    else:
        raise HTTPException(status_code=400, detail=f"当前状态（{assessment.status}）不允许评分")

    try:
        await submit_score(
            db,
            assessment_id=id,
            user=current_user,
            score_level=score_level,
            total_score=data.total_score,
            opinion=data.opinion,
            participants=data.participants,
            attachments=data.attachments,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return SuccessResponse(success=True, message="评分提交成功")


# ======================================================================
# 补充凭证
# ======================================================================


@router.post("/{id}/supplement-request", response_model=dict)
async def request_supplement_api(
    id: int,
    data: SupplementRequestCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.DISTRICT_MANAGER)),
):
    """要求补充凭证"""
    try:
        req = await request_supplement(db, id, current_user, data.note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "supplement_request_id": req.id,
        "message": "已要求补充凭证",
    }


@router.post("/{id}/supplement-submit", response_model=SuccessResponse)
async def submit_supplement_api(
    id: int,
    data: SupplementSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """提交补充凭证"""
    try:
        await submit_supplement(
            db,
            assessment_id=id,
            user=current_user,
            supplement_request_id=data.supplement_request_id,
            response=data.response,
            attachments=data.attachments,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SuccessResponse(success=True, message="补充凭证已提交")


@router.get("/my-assessments", response_model=dict)
async def my_assessments_api(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    status: Optional[str] = None,
    month: Optional[str] = None,
    keyword: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """我参与的考核列表（我主办的 + 我作为参与人被评分的）"""
    total, items = await get_my_assessments(
        db, current_user, page, page_size, status, month, keyword
    )

    # 批量查确认无异议人员的姓名
    all_confirmed_ids: set = set()
    for a in items:
        all_confirmed_ids.update(a.no_objection_confirmations or [])
    name_map: dict = {}
    if all_confirmed_ids:
        from models import User as _User
        user_result = await db.execute(select(_User).where(_User.id.in_(all_confirmed_ids)))
        for u in user_result.scalars().all():
            name_map[u.id] = u.real_name or u.username

    out_items = []
    for item in items:
        dto = AssessmentListItemOut.model_validate(item).model_dump()
        dto["my_score"] = _calc_my_score(item, current_user.id)
        dto["is_sponsor"] = item.sponsor_id == current_user.id
        dto["can_appeal"] = _can_user_appeal(item, current_user.id)
        confirmations = list(item.no_objection_confirmations or [])
        dto["no_objection_confirmed"] = current_user.id in confirmations
        dto["no_objection_names"] = "、".join(
            name_map.get(uid, f"用户#{uid}") for uid in confirmations
        ) or None
        out_items.append(dto)

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": out_items,
    }


@router.get("/my-error-bonuses", response_model=dict)
async def my_error_bonuses_api(
    month: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """我的考核指错得分（PRD 6.7.2）：监察主任/集团总监独判命中总裁裁定 +1/条

    返回：
    - summary: {pending, confirmed, reverted, total}（total=confirmed 得分）
    - items: 逐条记录（工作项、打分、上一环节分、裁定分、状态、发生时间）
    仅统计当前用户作为评分人的记录。
    """
    from services.assessment_service import get_my_error_bonus_summary
    return await get_my_error_bonus_summary(db, current_user, month)


# ======================================================================
# 异议
# ======================================================================


@router.post("/{id}/no-objection", response_model=dict)
async def confirm_no_objection_api(
    id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """确认无异议（主办人/最终层参与人）；全员确认后直接完结（已裁定）"""
    try:
        assessment = await confirm_no_objection(db, id, current_user)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    completed = assessment.status == AssessmentStatus.completed.value
    return {
        "success": True,
        "message": "全员确认无异议，考核已完结（已裁定，维持原评分）" if completed else "已确认无异议，等待其他人员确认",
        "completed": completed,
    }


@router.post("/{id}/appeal", response_model=dict)
async def submit_appeal_api(
    id: int,
    data: AppealSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """发起异议（主办人或最终层参与人）"""
    try:
        appeal = await submit_appeal(db, id, current_user, data.reason, attachments=data.attachments)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "message": "异议已提交",
        "appeal_id": appeal.id,
    }


@router.post("/{id}/appeal-comment", response_model=dict)
async def submit_appeal_comment_api(
    id: int,
    data: AppealCommentRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """监察主任/集团总监对异议提交补充意见（作为裁定参考材料）"""
    try:
        appeal = await submit_appeal_comment(db, id, current_user, data.content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "success": True,
        "message": "补充意见已提交",
        "appeal_id": appeal.id,
    }


# ======================================================================
# 最终裁定
# ======================================================================


@router.get("/to-ruling", response_model=dict)
async def list_to_ruling(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.GROUP_DIRECTOR)),
):
    """待裁定列表（集团总监及以上）"""
    total, items = await get_pending_ruling_list(db, current_user, page, page_size)
    rows = []
    for item in items:
        out = AssessmentListItemOut.model_validate(item).model_dump()
        out["has_appeal"] = item.appeal is not None  # 区分：有异议待裁定 / 异议期满自动流转
        rows.append(out)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": rows,
    }


@router.post("/{id}/ruling", response_model=SuccessResponse)
async def submit_ruling_api(
    id: int,
    data: RulingSubmitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """最终裁定（集团总监及以上，代录总裁线下裁定结果）

    - maintain：维持原评分
    - adjust：调整分数（档位内）+ 裁定意见必填
    """
    try:
        await submit_ruling(
            db, id, current_user,
            ruling_action=data.ruling_action,
            adjusted_score=data.adjusted_score,
            comment=data.comment or "",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return SuccessResponse(success=True, message="裁定完成，考核已完结")


# ======================================================================
# 考核详情
# ======================================================================


@router.get("/{id}", response_model=AssessmentDetailOut)
async def get_assessment_api(
    id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """考核详情（含各层评分、附件、操作日志）"""
    assessment = await get_assessment_detail(db, id, current_user)
    if not assessment:
        raise HTTPException(status_code=404, detail="考核记录不存在或无权限查看")

    # 统一序列化为 pydantic 副本（不直接返回 ORM；脱敏/字段填充只改副本，
    # 避免被 get_db 请求结束时的 session.commit() 持久化成脏数据）
    detail = AssessmentDetailOut.model_validate(assessment)

    # 无异议确认信息
    confirmations = list(assessment.no_objection_confirmations or [])
    detail.no_objection_confirmations = confirmations
    detail.no_objection_names = []
    if confirmations:
        from models import User as _User
        user_result = await db.execute(select(_User).where(_User.id.in_(confirmations)))
        detail.no_objection_names = [
            u.real_name or u.username for u in user_result.scalars().all()
        ]
    detail.can_appeal = _can_user_appeal(assessment, current_user.id)
    detail.current_user_confirmed = current_user.id in confirmations

    # 邮件链接：当前用户缓存优先，回退任意用户 found 缓存
    if assessment.work_item_id:
        url_map = await get_email_url_map(db, current_user.email, [assessment.work_item_id])
        detail.email_url = url_map.get(assessment.work_item_id)

    # 脱敏：AI审查意见、各层补充意见仅监察主任及以上可见；员工仅见自己的异议理由与裁定结果
    from models import RoleLevel as _RL
    from services.assessment_service import _get_effective_role_level
    if _get_effective_role_level(current_user) < _RL.REGULATOR and detail.appeal:
        detail.appeal.ai_opinions = []
        detail.appeal.ai_status = "hidden"
        detail.appeal.regulator_comment = None
        detail.appeal.group_director_comment = None

    return detail


# ======================================================================
# 附件上传（评分凭证/补充凭证/异议凭证 图片上传）
# ======================================================================

import os
import uuid
from fastapi import UploadFile, File

ATTACHMENT_ROOT = os.environ.get("ATTACHMENT_ROOT", "/app/data/assessment-attachments")
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB


@router.post("/upload-attachment", response_model=dict)
async def upload_attachment(
    assessment_id: int,
    type: str = "scoring",
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """上传凭证图片，返回 file_path 供评分/补充提交时引用"""
    if type not in ("scoring", "supplement", "appeal"):
        raise HTTPException(status_code=400, detail="无效的凭证类型")

    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_IMAGE_EXT:
        raise HTTPException(status_code=400, detail="仅支持图片格式: jpg/png/gif/webp/bmp")

    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="文件不能超过10MB")

    dir_path = os.path.join(ATTACHMENT_ROOT, str(assessment_id), type)
    os.makedirs(dir_path, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex[:12]}{ext}"
    file_path = os.path.join(dir_path, safe_name)
    with open(file_path, "wb") as f:
        f.write(content)

    rel_path = f"/api/assessment-attachments/{assessment_id}/{type}/{safe_name}"
    logger.info(f"用户{current_user.id}上传凭证: {rel_path} ({len(content)}字节)")
    return {
        "success": True,
        "file_type": "image",
        "file_name": file.filename,
        "file_path": rel_path,
    }


# ======================================================================
# 管理员：全集团考核管理
# ======================================================================

@router.get("/admin/all")
async def admin_all_assessments(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    month: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    district_id: Optional[int] = Query(None),
    department_id: Optional[int] = Query(None),
    keyword: Optional[str] = Query(None),
    scorer_id: Optional[int] = Query(None, description="按得分人筛选：其有分摊得分的考核单"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.REGULATOR)),
):
    """全集团考核列表（需监察主任及以上权限）"""
    total, items = await get_all_assessments(
        db=db, page=page, page_size=page_size,
        month=month, status=status,
        district_id=district_id, department_id=department_id,
        keyword=keyword, scorer_id=scorer_id,
    )
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": a.id,
                "work_item_id": a.work_item_id,
                "work_item_no": f"WI-{a.work_item_id}" if a.work_item_id else "",
                "title": a.work_item.title if a.work_item else "",
                "sponsor_id": a.sponsor_id,
                "sponsor_name": (a.sponsor.real_name or a.sponsor.username) if a.sponsor else "",
                "department_id": a.department_id,
                "department_name": a.department.name if a.department else "",
                "district_id": a.district_id,
                "district_name": a.district.name if a.district else "",
                "status": a.status,
                "initiated_at": a.initiated_at.isoformat() if a.initiated_at else None,
                "final_score": a.final_score,
                "scores": [
                    {
                        "level": s.level,
                        "total_score": s.total_score,
                        "participants": [
                            {
                                "user_id": p.user_id,
                                "user_name": p.user_name,
                                "score": p.score,
                            }
                            for p in (s.participants or [])
                        ],
                    } for s in (a.scores or [])
                ],
            }
            for a in items
        ],
    }


@router.get("/admin/personal-scores")
async def admin_personal_scores(
    month: Optional[str] = Query(None),
    department_id: Optional[int] = Query(None),
    district_id: Optional[int] = Query(None),
    scorer_id: Optional[int] = Query(None, description="只看该得分人的汇总"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.REGULATOR)),
):
    """按得分人统计：某月已完结考核的参与人得分汇总（需监察主任及以上权限）"""
    items = await get_personal_score_summary(db, month, department_id, district_id, scorer_id)
    return {"month": month, "total_persons": len(items), "items": items}


@router.get("/admin/personal-scores/export")
async def admin_export_personal_scores(
    month: str = Query(..., description="导出月份，必填（YYYY-MM）"),
    department_id: Optional[int] = Query(None),
    district_id: Optional[int] = Query(None),
    scorer_id: Optional[int] = Query(None, description="只导该得分人"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.REGULATOR)),
):
    """导出按得分人统计 Excel（汇总 sheet + 每员工一个明细 sheet，底部含汇总行）"""
    from fastapi.responses import StreamingResponse
    from io import BytesIO
    from datetime import datetime as dt

    if not month or len(month) != 7 or month[4] != "-":
        raise HTTPException(status_code=400, detail="请先选择导出月份（YYYY-MM）")

    excel_data = await export_personal_score_excel(
        db=db, month=month, department_id=department_id, district_id=district_id, scorer_id=scorer_id,
    )
    filename = f"个人得分_{month}_{dt.now().strftime('%Y%m%d')}.xlsx"
    ascii_fallback = f"personal_scores_{month}_{dt.now().strftime('%Y%m%d')}.xlsx"
    quoted_utf8 = quote(filename)
    return StreamingResponse(
        BytesIO(excel_data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}"},
    )


@router.get("/admin/export")
async def admin_export_assessments(
    month: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    district_id: Optional[int] = Query(None),
    department_id: Optional[int] = Query(None),
    keyword: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role(RoleLevel.REGULATOR)),
):
    """导出全集团考核 Excel（需监察主任及以上权限）"""
    from fastapi.responses import StreamingResponse
    from io import BytesIO
    from datetime import datetime as dt

    excel_data = await export_assessments_excel(
        db=db,
        month=month, status=status,
        district_id=district_id, department_id=department_id,
        keyword=keyword,
    )
    filename = f"考核项目_{month or '全部'}_{dt.now().strftime('%Y%m%d')}.xlsx"
    # HTTP header 仅支持 ASCII，中文文件名用 RFC 5987 编码（filename* 优先，浏览器解码显示中文）
    ascii_fallback = f"assessments_{month or 'all'}_{dt.now().strftime('%Y%m%d')}.xlsx"
    quoted_utf8 = quote(filename)
    return StreamingResponse(
        BytesIO(excel_data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}"},
    )


# ======================================================================
# 附件上传（评分凭证/补充凭证/异议凭证 图片上传）
# ======================================================================

import os
import uuid
from fastapi import UploadFile, File

ATTACHMENT_ROOT = os.environ.get("ATTACHMENT_ROOT", "/app/data/assessment-attachments")
ALLOWED_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB


@router.post("/upload-attachment", response_model=dict)
async def upload_attachment(
    assessment_id: int,
    type: str = "scoring",
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """上传凭证图片，返回 file_path 供评分/补充提交时引用"""
    if type not in ("scoring", "supplement", "appeal"):
        raise HTTPException(status_code=400, detail="无效的凭证类型")

    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_IMAGE_EXT:
        raise HTTPException(status_code=400, detail="仅支持图片格式: jpg/png/gif/webp/bmp")

    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="文件不能超过10MB")

    dir_path = os.path.join(ATTACHMENT_ROOT, str(assessment_id), type)
    os.makedirs(dir_path, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex[:12]}{ext}"
    file_path = os.path.join(dir_path, safe_name)
    with open(file_path, "wb") as f:
        f.write(content)

    rel_path = f"/api/assessment-attachments/{assessment_id}/{type}/{safe_name}"
    logger.info(f"用户{current_user.id}上传凭证: {rel_path} ({len(content)}字节)")
    return {
        "success": True,
        "file_type": "image",
        "file_name": file.filename,
        "file_path": rel_path,
    }
