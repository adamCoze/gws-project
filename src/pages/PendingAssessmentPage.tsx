import React, { useEffect, useState } from 'react';
import { Table, Button, Input, Space, Tag, Modal, Typography, message, Tooltip, Select, Spin, AutoComplete, InputNumber } from 'antd';
import { PlayCircleOutlined, StopOutlined, MailOutlined, ReloadOutlined, EditOutlined } from '@ant-design/icons';
import WorkItemEditModal from '../components/WorkItemEditModal';
import type { WorkItem } from '../types';
import { workItemApi, userApi } from '../services/api';
import type { ColumnsType } from 'antd/es/table';
import type { PendingAssessmentItem, SkipRuleInfo, SponsorRoleOption, WorkCatalogDept } from '../types';
import { ASSESSMENT_STATUS_LABELS, ROLE_LEVEL_LABELS } from '../types';
import { assessmentApi, departmentApi, districtApi } from '../services/api';
import { useAuth } from '../components/AuthProvider';
import { useIsMobile } from '../hooks/useIsMobile';
import MobileCardList from '../components/MobileCardList';

const { Text, Paragraph } = Typography;
const { TextArea } = Input;

/**
 * 待考核项目：已完成工作项中尚未发起考核、未标记非考核的清单
 * 操作：发起考核（展示跳过规则提示）、标记为非考核项
 */
const PendingAssessmentPage: React.FC = () => {
  const [items, setItems] = useState<PendingAssessmentItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [keyword, setKeyword] = useState('');
  const [loading, setLoading] = useState(false);
  const [sponsorFilter, setSponsorFilter] = useState<number | undefined>(undefined);
  const [districtFilter, setDistrictFilter] = useState<number | undefined>(undefined);
  const [monthFilter, setMonthFilter] = useState<string | undefined>(undefined);
  const [months, setMonths] = useState<{ month: string; count: number }[]>([]);
  const [districts, setDistricts] = useState<{ id: number; name: string }[]>([]);
  const isMobile = useIsMobile();
  const [users, setUsers] = useState<{ id: number; real_name: string; username: string }[]>([]);
  const [editTarget, setEditTarget] = useState<WorkItem | null>(null);

  // 发起考核确认弹窗
  const [initiateTarget, setInitiateTarget] = useState<PendingAssessmentItem | null>(null);
  const [skipRule, setSkipRule] = useState<SkipRuleInfo | null>(null);
  const [initiating, setInitiating] = useState(false);
  // 发起角色选择（仅主办人本人发起且有副角色时出现）
  const { user } = useAuth();
  const [roleOptions, setRoleOptions] = useState<SponsorRoleOption[]>([]);
  const [selectedRoleIndex, setSelectedRoleIndex] = useState<number | null>(null);
  // 考核项目口径（2026-12-01）：工作项目 → 工作内容 → 公允时间 → 花费时间
  const [catalog, setCatalog] = useState<WorkCatalogDept[]>([]);
  const [projProject, setProjProject] = useState<string>('');
  const [projContent, setProjContent] = useState<string>('');
  const [projFairTime, setProjFairTime] = useState<string>('');
  const [projSpentHours, setProjSpentHours] = useState<number | null>(null);
  const [roleRuleLoading, setRoleRuleLoading] = useState(false);
  const [nameMaps, setNameMaps] = useState<{ dept: Record<number, string>; dist: Record<number, string> }>({ dept: {}, dist: {} });

  useEffect(() => {
    (async () => {
      try {
        const [depts, dists] = await Promise.all([
          departmentApi.list().catch(() => []),
          districtApi.list().catch(() => []),
        ]);
        setNameMaps({
          dept: Object.fromEntries((depts as any[]).map((d) => [d.id, d.name])),
          dist: Object.fromEntries((dists as any[]).map((d) => [d.id, d.name])),
        });
      } catch {
        // 名称映射失败不阻塞，选项退化为仅显示角色名
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * 角色标签：部门角色显示部门名，区域角色（区总）显示区域名。
   * 注意 deptMap / distMap 的 id 会重号（dept 2=财审/投资部，dist 2=上海），
   * 不能按「先查部门再查区域」兜底，否则区总会显示成部门名。
   */
  const buildRoleOptions = (deptMap: Record<number, string>, distMap: Record<number, string>): SponsorRoleOption[] => {
    if (!user) return [];
    const locLabel = (level?: number | null, deptId?: number | null, distId?: number | null) => {
      if (level === 4) return distId != null ? distMap[distId] || '' : '';
      if (deptId != null && deptMap[deptId]) return deptMap[deptId];
      if (distId != null && distMap[distId]) return distMap[distId];
      return '';
    };
    const primaryLabel = [ROLE_LEVEL_LABELS[user.role_level] || `等级${user.role_level}`, locLabel(user.role_level, user.department_id, user.district_id)].filter(Boolean).join(' · ');
    const options: SponsorRoleOption[] = [{ index: null, label: `${primaryLabel}（主角色）`, level: user.role_level, department_id: user.department_id, district_id: user.district_id }];
    (user.secondary_roles || []).forEach((sr, i) => {
      const label = [ROLE_LEVEL_LABELS[sr.role_level] || `等级${sr.role_level}`, locLabel(sr.role_level, sr.department_id, sr.district_id)].filter(Boolean).join(' · ');
      options.push({ index: i, label, level: sr.role_level, department_id: sr.department_id, district_id: sr.district_id });
    });
    return options;
  };

  // 标记非考核弹窗
  const [markTarget, setMarkTarget] = useState<PendingAssessmentItem | null>(null);
  const [markRemark, setMarkRemark] = useState('');
  const [marking, setMarking] = useState(false);

  const loadMonths = async () => {
    try {
      const res = await assessmentApi.pendingMonths();
      setMonths(res.months || []);
    } catch {
      // 月份列表加载失败不阻塞列表
    }
  };

  const fetchData = async (
    p = page,
    ps = pageSize,
    kw = keyword,
    sp: number | undefined = sponsorFilter,
    dt: number | undefined = districtFilter,
    mt: string | undefined = monthFilter,
  ) => {
    if (sp !== undefined) setSponsorFilter(sp);
    setLoading(true);
    try {
      const res = await assessmentApi.pendingItems({ page: p, page_size: ps, keyword: kw || undefined, sponsor_id: sp, district_id: dt, month: mt || undefined });
      setItems(res.items);
      setTotal(res.total);
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '加载失败');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchData(1, pageSize, keyword);
    setPage(1);
    userApi.listBrief().then((u) => setUsers(u)).catch(() => { /* 忽略 */ });
    loadMonths();
    districtApi.list().then((d) => setDistricts(d as unknown as { id: number; name: string }[])).catch(() => { /* 忽略 */ });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleTitleClick = async (record: PendingAssessmentItem) => {
    try {
      const wi = await workItemApi.get(record.work_item_id) as unknown as WorkItem;
      setEditTarget(wi);
    } catch {
      message.error('获取工作项详情失败');
    }
  };

  // 当前工作项所属部门的考核项目目录（无匹配时回退全部）
  const catalogDept = (() => {
    if (catalog.length === 0) return null;
    const deptId = initiateTarget?.department_id ?? user?.department_id ?? null;
    return catalog.find((d) => d.department_id === deptId) || catalog[0];
  })();
  const projectOptions = (catalogDept?.projects || []).map((p) => ({ value: p.project, label: p.project }));
  const currentProject = catalogDept?.projects.find((p) => p.project === projProject) || null;
  const contentOptions = (currentProject?.contents || []).map((c) => ({ value: c.content, label: c.content }));

  const handleInitiateClick = async (item: PendingAssessmentItem) => {
    setInitiateTarget(item);
    setSkipRule(null);
    // 重置考核项目选择
    setProjProject('');
    setProjContent('');
    setProjFairTime('');
    setProjSpentHours(null);
    if (catalog.length === 0) {
      assessmentApi.workCatalog()
        .then((res) => setCatalog(res.departments || []))
        .catch(() => { /* 目录加载失败时仍可手动填写 */ });
    }
    // 仅主办人本人发起且配置了副角色时，提供发起角色选择
    const selfInitiate = user && item.sponsor_id === user.id;
    const options = selfInitiate ? buildRoleOptions(nameMaps.dept, nameMaps.dist) : [];
    const selectable = options.length > 1;
    setRoleOptions(selectable ? options : []);
    setSelectedRoleIndex(null);
    try {
      const rule = await assessmentApi.checkSkipRule(item.work_item_id);
      setSkipRule(rule);
    } catch {
      // 跳过规则查询失败不阻塞，后端发起时仍会校验
    }
  };

  // 切换发起角色：按所选角色重新预览跳过规则
  const handleRoleChange = async (index: number | null) => {
    if (!initiateTarget) return;
    setSelectedRoleIndex(index);
    setRoleRuleLoading(true);
    try {
      const rule = await assessmentApi.checkSkipRule(initiateTarget.work_item_id, index);
      setSkipRule(rule);
    } catch {
      // 查询失败不阻塞，后端发起时仍会校验
    } finally {
      setRoleRuleLoading(false);
    }
  };

  // 选工作项目 → 清空工作内容/公允时间/花费时间
  const handleProjectChange = (v: string) => {
    setProjProject(v);
    setProjContent('');
    setProjFairTime('');
    setProjSpentHours(null);
  };

  // 选工作内容 → 带出公允时间作为默认花费时间（无公允时间则留空必填）
  const handleContentChange = (v: string) => {
    setProjContent(v);
    const hit = currentProject?.contents.find((c) => c.content === v);
    if (hit) {
      setProjFairTime(hit.fair_time || '');
      setProjSpentHours(hit.fair_hours ?? null);
    } else {
      setProjFairTime('');
      setProjSpentHours(null);
    }
  };

  const handleInitiateConfirm = async () => {
    if (!initiateTarget) return;
    if (!projProject.trim()) {
      message.warning('请先选择这项工作所属的考核项目');
      return;
    }
    if (!projContent.trim()) {
      message.warning('请选择或填写工作内容');
      return;
    }
    if (projSpentHours === null || projSpentHours === undefined || projSpentHours < 0) {
      message.warning('请填写花费时间（小时）');
      return;
    }
    setInitiating(true);
    try {
      const res = await assessmentApi.initiate(initiateTarget.work_item_id, selectedRoleIndex, {
        work_project: projProject.trim(),
        work_content: projContent.trim(),
        fair_time: projFairTime || undefined,
        spent_hours: projSpentHours,
      });
      message.success(res.message || `已发起考核，当前状态：${res.status_text}`);
      setInitiateTarget(null);
      fetchData();
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '发起考核失败');
    } finally {
      setInitiating(false);
    }
  };

  const handleMarkConfirm = async () => {
    if (!markTarget) return;
    setMarking(true);
    try {
      await assessmentApi.markNonAssessment(markTarget.work_item_id, markRemark.trim() || undefined);
      message.success('已标记为非考核项');
      setMarkTarget(null);
      setMarkRemark('');
      fetchData();
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '标记失败');
    } finally {
      setMarking(false);
    }
  };

  const columns: ColumnsType<PendingAssessmentItem> = [
    {
      title: '工作项',
      dataIndex: 'title',
      key: 'title',
      render: (title: string, record) => (
        <Space>
          <Text strong style={{ cursor: 'pointer' }} onClick={() => handleTitleClick(record)}>{title}</Text>
          <Tooltip title="编辑工作项">
            <EditOutlined style={{ color: '#1677ff', cursor: 'pointer' }} onClick={() => handleTitleClick(record)} />
          </Tooltip>
          {record.has_email && (
            <Tooltip title={record.email_url ? '打开关联邮件' : '暂无邮件链接'}>
              {record.email_url ? (
                <a href={record.email_url} target="_blank" rel="noreferrer"><MailOutlined /></a>
              ) : (
                <MailOutlined style={{ color: '#d9d9d9', cursor: 'not-allowed' }} />
              )}
            </Tooltip>
          )}
        </Space>
      ),
    },
    { title: '部门', dataIndex: 'department_name', key: 'department_name', width: 140, render: (v) => v || '-' },
    { title: '区域', dataIndex: 'district_name', key: 'district_name', width: 120, render: (v) => v || '-' },
    {
      title: '主办人', dataIndex: 'sponsor_name', key: 'sponsor_name', width: 130,
      render: (v) => v || <Tag color="orange">无主办人</Tag>,
    },
    {
      title: '完成时间',
      dataIndex: 'completed_at',
      key: 'completed_at',
      width: 170,
      render: (v) => (v ? new Date(v).toLocaleString('zh-CN', { hour12: false }) : '-'),
    },
    {
      title: '操作',
      key: 'actions',
      width: 200,
      render: (_, record) => (
        <Space>
          <Button
            type="primary"
            size="small"
            icon={<PlayCircleOutlined />}
            onClick={() => handleInitiateClick(record)}
          >
            发起考核
          </Button>
          <Button size="small" icon={<StopOutlined />} onClick={() => { setMarkTarget(record); setMarkRemark(''); }}>
            标记非考核
          </Button>
        </Space>
      ),
    },
  ];

  return (
    <div>
      <Space direction={isMobile ? 'vertical' : 'horizontal'} style={{ marginBottom: 16, width: '100%', justifyContent: 'space-between' }}>
        <Space direction={isMobile ? 'vertical' : 'horizontal'} style={isMobile ? { width: '100%' } : undefined}>
          <Input.Search
            placeholder="搜索工作项标题"
            allowClear
            style={{ width: isMobile ? '100%' : 280 }}
            onSearch={(kw) => { setKeyword(kw); setPage(1); fetchData(1, pageSize, kw, sponsorFilter, districtFilter, monthFilter); }}
          />
          <Select
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="按主办人筛选"
            style={{ width: isMobile ? '100%' : 180 }}
            value={sponsorFilter}
            onChange={(v) => { setSponsorFilter(v); setPage(1); fetchData(1, pageSize, keyword, v, districtFilter, monthFilter); }}
            options={users.map((u) => ({ value: u.id, label: u.real_name || u.username }))}
          />
          <Select
            allowClear
            placeholder="按区域筛选"
            style={{ width: isMobile ? '100%' : 130 }}
            value={districtFilter}
            onChange={(v) => { setDistrictFilter(v); setPage(1); fetchData(1, pageSize, keyword, sponsorFilter, v, monthFilter); }}
            options={districts.map((d) => ({ value: d.id, label: d.name }))}
          />
          <Select
            allowClear
            placeholder="按完成月份筛选"
            style={{ width: isMobile ? '100%' : 170 }}
            value={monthFilter}
            onChange={(v) => { setMonthFilter(v); setPage(1); fetchData(1, pageSize, keyword, sponsorFilter, districtFilter, v); }}
            options={months.map((m) => ({ value: m.month, label: `${m.month}（${m.count}）` }))}
          />
          <Button style={isMobile ? { width: '100%' } : undefined} icon={<ReloadOutlined />} onClick={() => fetchData()}>刷新</Button>
        </Space>
        {!isMobile && <Text type="secondary">已完成且待处理的工作项，可发起考核或标记为非考核项</Text>}
      </Space>

      {isMobile ? (
        <MobileCardList
          items={items}
          rowKey={(r) => r.work_item_id}
          loading={loading}
          emptyText="暂无待考核工作项"
          serverSide
          total={total}
          page={page}
          pageSize={pageSize}
          onPageChange={(p, ps) => { setPage(p); setPageSize(ps); fetchData(p, ps); }}
          renderCard={(r: PendingAssessmentItem) => (
            <>
              <div className="m-card-title">{r.title || `工作项 #${r.work_item_id}`}</div>
              <div className="m-card-meta">
                <span>{r.department_name || '-'} · {r.district_name || '-'}</span>
                <span>主办人：{r.sponsor_name || '无主办人'}</span>
                {r.completed_at && <span>完成：{new Date(r.completed_at).toLocaleString('zh-CN', { hour12: false })}</span>}
              </div>
              <div className="m-card-actions">
                <Button type="primary" size="small" icon={<PlayCircleOutlined />} onClick={() => handleInitiateClick(r)}>发起考核</Button>
                <Button size="small" icon={<StopOutlined />} onClick={() => { setMarkTarget(r); setMarkRemark(''); }}>标记非考核</Button>
              </div>
            </>
          )}
        />
      ) : (
        <Table
          rowKey="work_item_id"
          columns={columns}
          dataSource={items}
          loading={loading}
          pagination={{
            current: page,
            pageSize,
            total,
            showSizeChanger: true,
            showTotal: (t) => `共 ${t} 条`,
            onChange: (p, ps) => { setPage(p); setPageSize(ps); fetchData(p, ps); },
          }}
        />
      )}

      {/* 发起考核确认弹窗（含跳过规则提示） */}
      <Modal
        title="发起考核"
        open={!!initiateTarget}
        onCancel={() => setInitiateTarget(null)}
        onOk={handleInitiateConfirm}
        confirmLoading={initiating}
        okText="确认发起"
        cancelText="取消"
        destroyOnClose
      >
        <Paragraph>
          确认为工作项 <Text strong>{initiateTarget?.title}</Text> 发起考核？
        </Paragraph>

        <div style={{ marginBottom: 12, padding: 12, background: '#fafafa', borderRadius: 6 }}>
          <Paragraph style={{ marginBottom: 8 }}>
            <Text strong>考核项目</Text>
            <Text type="secondary" style={{ fontSize: 12, marginLeft: 6 }}>
              按《绩效考核工作「按件、按时」汇总表》填写，选定后自动带出公允时间
            </Text>
          </Paragraph>
          <div style={{ marginBottom: 8 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>工作项目</Text>
            <Select
              style={{ width: '100%', marginTop: 4 }}
              placeholder="请选择工作项目"
              showSearch
              optionFilterProp="label"
              value={projProject || undefined}
              onChange={handleProjectChange}
              options={projectOptions}
            />
          </div>
          <div style={{ marginBottom: 8 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>工作内容（可从默认选项中选择，也可自行填写）</Text>
            <AutoComplete
              style={{ width: '100%', marginTop: 4 }}
              placeholder={projProject ? '请选择或输入工作内容' : '请先选择工作项目'}
              value={projContent}
              onChange={handleContentChange}
              options={contentOptions}
              filterOption={(input, option) => (option?.value as string || '').includes(input)}
              disabled={!projProject}
            />
          </div>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              花费时间（小时）
              {projFairTime ? `｜公允时间：${projFairTime}，已作为默认值，可修改` : '｜该工作内容无固定公允时间，请手动填写'}
            </Text>
            <div style={{ marginTop: 4 }}>
              <InputNumber
                style={{ width: 160 }}
                min={0}
                step={0.5}
                precision={1}
                placeholder="请输入花费时间"
                value={projSpentHours ?? undefined}
                onChange={(v) => setProjSpentHours(v === null ? null : Number(v))}
              />
              <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>小时</Text>
            </div>
          </div>
        </div>
        {roleOptions.length > 0 && (
          <div style={{ marginBottom: 12 }}>
            <Paragraph style={{ marginBottom: 4 }}>
              发起角色：<Text type="secondary" style={{ fontSize: 12 }}>你有多重角色，请选择以哪个角色发起，考核将按所选角色的流程推进</Text>
            </Paragraph>
            <Select
              style={{ width: '100%' }}
              value={selectedRoleIndex === null ? 'primary' : String(selectedRoleIndex)}
              onChange={(v) => handleRoleChange(v === 'primary' ? null : Number(v))}
              options={roleOptions.map((o) => ({ value: o.index === null ? 'primary' : String(o.index), label: o.label }))}
            />
          </div>
        )}
        <Spin size="small" spinning={roleRuleLoading}>
        {skipRule && (
          <div style={{ background: '#f6f6f6', padding: 12, borderRadius: 6 }}>
            <Paragraph style={{ marginBottom: 4 }}>
              发起后初始状态：<Tag color="blue">{ASSESSMENT_STATUS_LABELS[skipRule.initial_status] || skipRule.initial_status}</Tag>
            </Paragraph>
            {(skipRule.skip_dept_confirm || skipRule.skip_district_score || skipRule.skip_regulator_score) && (
              <Paragraph type="secondary" style={{ marginBottom: 0, fontSize: 12 }}>
                按跳过规则：
                {skipRule.skip_dept_confirm && ' 跳过部门总监确认；'}
                {skipRule.skip_district_score && ' 跳过区总评分；'}
                {skipRule.skip_regulator_score && ' 跳过监察主任评分；'}
                {skipRule.reason && `（${skipRule.reason}）`}
              </Paragraph>
            )}
          </div>
        )}
        </Spin>
      </Modal>

      {/* 标记非考核弹窗 */}
      <Modal
        title="标记为非考核项"
        open={!!markTarget}
        onCancel={() => setMarkTarget(null)}
        onOk={handleMarkConfirm}
        confirmLoading={marking}
        okText="确认标记"
        cancelText="取消"
        destroyOnClose
      >
        <Paragraph>
          将工作项 <Text strong>{markTarget?.title}</Text> 标记为非考核项？标记后可在「非考核项」页面撤销。
        </Paragraph>
        <TextArea
          rows={3}
          value={markRemark}
          onChange={(e) => setMarkRemark(e.target.value)}
          placeholder="备注（可选）"
          maxLength={500}
        />
      </Modal>
          <WorkItemEditModal
        open={!!editTarget}
        item={editTarget}
        onCancel={() => setEditTarget(null)}
        onSaved={() => { setEditTarget(null); fetchData(); }}
      />
</div>
  );
};

export default PendingAssessmentPage;
