export type UserRole = 'admin' | 'president' | 'regulator' | 'district_manager' | 'manager' | 'staff' | 'consultant';
export type RoleType = UserRole;
export type WorkItemStatus = 'pending' | 'completed' | 'overdue' | 'cancelled';
export type WorkItemType = 'task' | 'cosign' | 'report';
export type EmailProcessResult = 'success' | 'ai_failed' | 'retry';

// 9级角色等级
export const ROLE_LEVEL = {
  CONSULTANT: 1,
  STAFF: 2,
  MANAGER: 3,
  DISTRICT_MANAGER: 4,
  DEPT_DIRECTOR: 5,
  REGULATOR: 6,
  GROUP_DIRECTOR: 7,
  PRESIDENT: 8,
  ADMIN: 9,
} as const;

export type RoleLevel = typeof ROLE_LEVEL[keyof typeof ROLE_LEVEL];

// 角色等级标签
export const ROLE_LEVEL_LABELS: Record<number, string> = {
  1: '顾问',
  2: '专员',
  3: '经理',
  4: '区域总监',
  5: '部门总监',
  6: '监察主任',
  7: '集团总监',
  8: '总裁',
  9: '管理员',
};

// 角色等级选项（用于下拉选择）
export const ROLE_LEVEL_OPTIONS = [
  { value: 1, label: '顾问' },
  { value: 2, label: '专员' },
  { value: 3, label: '经理' },
  { value: 4, label: '区域总监' },
  { value: 5, label: '部门总监' },
  { value: 6, label: '监察主任' },
  { value: 7, label: '集团总监' },
  { value: 8, label: '总裁' },
  { value: 9, label: '管理员' },
];

export const ROLE_LABELS: Record<string, string> = {
  admin: '管理员',
  president: '总裁',
  regulator: '监察主任',
  district_manager: '区域总监',
  manager: '经理',
  staff: '专员',
  consultant: '顾问',
  intern: '顾问',
  dept_director: '监察',
  group_director: '监察',
};

/**
 * 根据用户角色等级获取显示名称
 * - >=5 (部门总监及以上)：监察
 * - 4 (区总)：区域总监
 * - 3 (经理)：经理
 * - <=2 (专员及以下)：专员
 */
export function getRoleDisplayLabel(roleLevel?: number, role?: string): string {
  if (roleLevel && roleLevel >= 5) return '监察';
  if (roleLevel === 4) return '区域总监';
  if (roleLevel === 3) return '经理';
  if (roleLevel && roleLevel <= 2) return '专员';
  // 降级：按 role 字符串映射
  if (role) return ROLE_LABELS[role] || '';
  return '';
}

// 向后兼容：旧代码通过 role 字符串获取等级
// 新代码应直接使用 user.role_level 字段
export const ROLE_LEVELS: Record<string, number> = {
  consultant: 1,
  intern: 1,
  staff: 2,
  manager: 3,
  district_manager: 4,
  dept_director: 5,
  regulator: 6,
  group_director: 7,
  president: 8,
  admin: 9,
};

export const STATUS_LABELS: Record<string, string> = {
  pending: '待处理',
  completed: '已完成',
  overdue: '已逾时',
  cancelled: '不再进行',
};

export const STATUS_COLORS: Record<string, string> = {
  pending: 'default',
  completed: 'success',
  overdue: 'error',
  cancelled: 'default',
};

export const TYPE_LABELS: Record<string, string> = {
  task: '任务',
  cosign: '会签',
  report: '汇报',
};

export const TYPE_COLORS: Record<string, string> = {
  task: 'blue',
  cosign: 'purple',
  report: 'cyan',
};

// 副角色（对象数组，与后端 secondary_roles 一致）
export interface SecondaryRole {
  role_level: number;
  department_id?: number | null;
  district_id?: number | null;
}

export interface District {
  id: number;
  name: string;
  sort_order: number;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface Department {
  id: number;
  name: string;
  code: string;
  district_id?: number;
  created_at: string;
  district?: District;
}

export interface User {
  id: number;
  username: string;
  email?: string;
  email_prefix?: string;
  real_name?: string;
  role: UserRole;
  role_level: RoleLevel;
  secondary_roles: SecondaryRole[];
  department_id?: number;
  district_id?: number;
  region?: string;
  is_active: boolean;
  created_at: string;
  department?: Department;
  district?: District;
}

export interface StatusChangeLog {
  id: number;
  work_item_id: number;
  work_item_title?: string;
  old_status?: WorkItemStatus;
  new_status: WorkItemStatus;
  changed_by?: string;
  remark?: string;
  created_at: string;
}

export interface WorkItem {
  id: number;
  title: string;
  content?: string;
  item_type: WorkItemType;
  status: WorkItemStatus;
  department_id?: number;
  district_id?: number;
  assignee_id?: number;
  assignee_email_prefix?: string;
  assignee_names?: string;
  due_date?: string;
  is_confidential: boolean;
  sponsor_id?: number;
  completed_by?: number;
  completed_at?: string;
  email_subject?: string;
  email_from?: string;
  email_date?: string;
  message_id?: string;
  sender_email?: string;
  latest_progress?: string;
  /** 邮件串收到后续回复（汇报类打标，L2 2026-11-23） */
  has_new_reply?: boolean;
  thread_id?: string;
  created_at: string;
  updated_at: string;
  department?: Department;
  district?: District;
  assignee?: User;
  sponsor?: User;
  status_logs?: StatusChangeLog[];
}

export interface EmailConfig {
  id: number;
  email_address: string;
  imap_host: string;
  imap_port: number;
  username: string;
  is_active: boolean;
  last_check_at?: string;
  created_at: string;
}

export interface EmailLog {
  id: number;
  message_id: string;
  subject?: string;
  from_addr?: string;
  received_at: string;
  process_result: EmailProcessResult;
  retry_count: number;
  error_message?: string;
  work_item_id?: number;
  created_at: string;
}

export interface SystemConfig {
  id: number;
  config_key: string;
  config_value?: string;
  updated_at?: string;
}

export interface LoginRequest {
  username: string;
  password: string;
}

export interface LoginResponse {
  access_token: string;
  user: User;
}
// ============ 考核模块（需求v0.3完整版） ============

// 考核状态机
export type AssessmentStatus =
  | 'ai_scoring'
  | 'pending_dept_confirm'       // 待部门总监确认
  | 'pending_district_score'     // 待区总评分
  | 'pending_regulator_score'    // 待监察主任评分
  | 'pending_group_score'        // 待集团总监评分
  | 'pending_supplement'         // 待补充凭证
  | 'appeal_period'              // 异议期
  | 'appealed'                   // 已提异议
  | 'ai_reviewing'               // AI审查中
  | 'pending_ruling'             // 待裁定
  | 'completed'                  // 已完结
  | 'cancelled';                 // 已终止

export const ASSESSMENT_STATUS_LABELS: Record<string, string> = {
  pending_dept_confirm: '待部门总监确认',
  ai_scoring: 'AI评分中',
  pending_district_score: '待区总评分',
  pending_regulator_score: '待监察主任评分',
  pending_group_score: '待集团总监评分',
  pending_supplement: '待补充凭证',
  appeal_period: '异议期',
  appealed: '已提异议',
  ai_reviewing: 'AI审查中',
  pending_ruling: '待裁定',
  completed: '已裁定',
  cancelled: '已终止',
};

export const ASSESSMENT_STATUS_COLORS: Record<string, string> = {
  pending_dept_confirm: 'gold',
  ai_scoring: 'cyan',
  pending_district_score: 'processing',
  pending_regulator_score: 'processing',
  pending_group_score: 'processing',
  pending_supplement: 'warning',
  appeal_period: 'purple',
  appealed: 'magenta',
  ai_reviewing: 'geekblue',
  pending_ruling: 'volcano',
  completed: 'success',
  cancelled: 'default',
};

// 评分层级
export type ScoreLevel = 'district' | 'regulator' | 'group';
export const SCORE_LEVEL_LABELS: Record<string, string> = {
  district: '区总评分',
  regulator: '监察评分',
  group: '集团总监评分',
};

// 操作日志动作类型中文映射
export const OPERATION_ACTION_LABELS: Record<string, string> = {
  initiate: '发起考核',
  dept_confirm: '部门确认',
  dept_reject: '部门退回',
  district_score: '区总评分',
  regulator_score: '监察评分',
  group_score: '集团总监评分',
  request_supplement: '要求补充凭证',
  submit_supplement: '提交补充凭证',
  mark_non_assessment: '标记非考核项',
  revoke_non_assessment: '撤销非考核项',
  appeal: '发起异议',
  appeal_submit: '提交异议',
  appeal_comment: '异议补充意见',
  auto_expire_appeal: '系统自动流转',
  auto_advance_appeal: '系统自动流转',
  no_objection: '确认无异议',
  no_objection_complete: '全员无异议完结',
  ai_review: 'AI审查',
  ai_review_complete: 'AI审查完成',
  ruling: '最终裁定',
  cancel: '终止考核',
};

// 考核项目目录（来源：绩效考核工作「按件、按时」汇总表）
export interface WorkCatalogContent {
  content: string;
  fair_time: string;         // 公允时间原文，如「4小时」/「需根据…判定」
  fair_hours: number | null; // 可解析的小时数；null = 无固定公允时间，需手填
  score: string;             // 可得分数（原样文本）
}

export interface WorkCatalogProject {
  project: string;           // 工作项目，如「1、招聘人选」
  contents: WorkCatalogContent[];
}

export interface WorkCatalogDept {
  dept_name: string;
  department_id: number;
  projects: WorkCatalogProject[];
}

// 总分档位（0 分＝此项不可得分，仍正常推进，不打回/不取消）
export const SCORE_TIERS = [0, 1, 2.5, 4, 5, 10];

// 凭证附件
export interface AssessmentAttachment {
  id?: number;
  file_type: 'image' | 'text';
  file_name?: string | null;
  file_path?: string | null;
  content?: string | null;
  uploader_id?: number;
  uploader_name?: string;
  created_at?: string;
}

// 参与人分配
export interface ScoreParticipant {
  user_id: number;
  user_name?: string;
  score: number;
}

// 评分记录
export interface AssessmentScore {
  id: number;
  assessment_id: number;
  level: ScoreLevel;
  scorer_id: number;
  scorer_name?: string;
  total_score: number;
  opinion?: string | null;
  submitted_at?: string | null;
  participants?: ScoreParticipant[];
  attachments?: AssessmentAttachment[];
}

// 补充凭证请求
export interface SupplementRequest {
  id: number;
  assessment_id: number;
  requester_id: number;
  requester_name?: string;
  by_level?: string;
  note?: string | null;
  status: 'pending' | 'completed';
  response?: string | null;
  created_at?: string | null;
  completed_at?: string | null;
  attachments?: AssessmentAttachment[];
}

// 待考核项（工作项视角）
export interface PendingAssessmentItem {
  work_item_id: number;
  title: string;
  department_id?: number | null;
  department_name?: string | null;
  district_id?: number | null;
  district_name?: string | null;
  sponsor_id?: number | null;
  sponsor_name?: string | null;
  completed_at?: string | null;
  has_email?: boolean;
  email_url?: string | null;
}

// 考核列表项
export interface AssessmentListItem {
  id: number;
  work_item_id: number;
  work_item_title?: string;
  status: AssessmentStatus;
  current_level?: ScoreLevel | null;
  department_name?: string | null;
  district_name?: string | null;
  sponsor_id?: number | null;
  sponsor_name?: string | null;
  initiator_name?: string | null;
  final_score?: number | null;
  appeal_deadline?: string | null;
  initiated_at?: string | null;
  completed_at?: string | null;
  // 无异议确认相关
  my_score?: number | null;            // 我在最新评分层的分摊分
  is_sponsor?: boolean;                // 我是否主办人
  can_appeal?: boolean;                // 我此刻可否发起异议/确认无异议
  no_objection_confirmed?: boolean;    // 我是否已确认无异议
  no_objection_names?: string | null;  // 已确认无异议人员名单
}

// 考核详情
export interface AssessmentDetail {
  id: number;
  work_item_id: number;
  work_item_title?: string;
  work_item_content?: string | null;
  status: AssessmentStatus;
  current_level?: ScoreLevel | null;
  department_id?: number | null;
  department_name?: string | null;
  district_id?: number | null;
  district_name?: string | null;
  sponsor_id?: number | null;
  sponsor_name?: string | null;
  initiator_id?: number | null;
  initiator_name?: string | null;
  skip_dept_confirm?: boolean;
  skip_district_score?: boolean;
  skip_regulator_score?: boolean;
  final_score?: number | null;
  appeal_deadline?: string | null;
  initiated_at?: string | null;
  completed_at?: string | null;
  has_email?: boolean;
  email_url?: string | null;
  // AI 初评（PRD 6.7/11.8）
  ai_score?: number | null;
  ai_reason?: string | null;
  ai_basis?: string | null;
  ai_status?: string | null;    // none/scoring/completed/failed
  ai_scored_at?: string | null;
  // 考核项目口径（2026-12-01）
  work_project?: string | null;
  work_content?: string | null;
  fair_time?: string | null;
  spent_hours?: number | null;
  // 无异议确认相关
  no_objection_confirmations?: number[];  // 已确认无异议的user_id
  no_objection_names?: string[];          // 已确认无异议人员姓名
  can_appeal?: boolean;                   // 我此刻可否发起异议/确认无异议
  current_user_confirmed?: boolean;       // 我是否已确认无异议
  scores?: AssessmentScore[];
  supplement_requests?: SupplementRequest[];
  attachments?: AssessmentAttachment[];
  appeal?: AppealInfo | null;
  operation_logs?: AssessmentOperationLog[];
}

// 考核指错得分（PRD 6.7.2：监察/集团总监独判命中总裁裁定 +1）
export interface ErrorBonusItem {
  id: number;
  assessment_id: number;
  work_item_id?: number | null;
  title: string;
  level: 'regulator' | 'group';
  level_name?: string;
  score: number;
  prev_score?: number | null;
  ruling_score?: number | null;
  bonus_status: 'tentative' | 'confirmed' | 'retracted';
  status_name?: string;
  created_at?: string | null;
  settled_at?: string | null;
}

// AI 审查意见
export interface AiOpinion {
  id: number;
  bot_index: number;
  bot_name?: string | null;
  status: 'pending' | 'processing' | 'completed' | 'failed';
  opinion?: string | null;
  conclusion?: 'maintain' | 'review' | 'undetermined' | null;
  error_message?: string | null;
  created_at?: string | null;
  completed_at?: string | null;
}

// 异议信息
export interface AppealInfo {
  id: number;
  assessment_id: number;
  appellant_id: number;
  appellant_name?: string | null;
  reason: string;
  regulator_comment?: string | null;
  group_director_comment?: string | null;
  ai_status: 'pending' | 'processing' | 'completed' | 'failed' | 'not_configured' | 'hidden';
  submitted_at?: string | null;
  ruling_result?: string | null;
  ruled_at?: string | null;
  ai_opinions?: AiOpinion[];
  attachments?: AssessmentAttachment[];
}

// AI 结论标签
export const AI_CONCLUSION_LABELS: Record<string, string> = {
  maintain: '建议维持原评分',
  review: '建议复核',
  undetermined: '无法判断',
};

// 裁定结果（ruling_result JSON）
export interface RulingResult {
  action: 'maintain' | 'adjust';
  comment?: string | null;
  original_score?: number | null;
  adjusted_score?: number | null;
}

export interface AssessmentOperationLog {
  id: number;
  action: string;
  detail?: string | null;
  operator_name?: string;
  created_at?: string | null;
}

// 非考核项
export interface NonAssessmentItem {
  id: number;
  work_item_id: number;
  work_item_title?: string;
  department_name?: string | null;
  district_name?: string | null;
  sponsor_name?: string | null;
  remark?: string | null;
  marked_by_name?: string;
  marked_at?: string | null;
  revoked?: boolean;
}

// 发起角色选项（主角色 + 副角色，供发起考核弹窗选择）
export interface SponsorRoleOption {
  index: number | null;          // null = 主角色，>=0 = secondary_roles 下标
  label: string;
  level: number;
  department_id?: number | null;
  district_id?: number | null;
}

// 跳过规则信息
export interface SkipRuleInfo {
  skip_dept_confirm: boolean;
  skip_district_score: boolean;
  skip_regulator_score: boolean;
  initial_status: string;
  reason?: string;
}

// 评分提交
export interface ScoreSubmitPayload {
  total_score: number;
  opinion?: string;
  participants?: ScoreParticipant[];
  attachments?: AssessmentAttachment[];
}
