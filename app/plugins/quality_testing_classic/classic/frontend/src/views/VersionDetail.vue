<!-- 迭代详情：转测单 → 需求覆盖 → 测试点 → 用例继承 → 执行与报告 -->
<template>
  <div v-loading="loading">
    <div class="back" @click="goBack">← 返回{{ info.campaign_id ? '任务工作台' : '任务列表' }}</div>

    <div class="page-stack">
      <!-- 概要 -->
      <div class="page-card">
        <div class="page-head">
          <div>
            <h3 class="page-title">
              {{ info.version_no || info.name || '加载中…' }}
              <el-tag :type="statusTag.type" size="small">{{ statusTag.text }}</el-tag>
              <el-tag v-if="info.is_release" type="success" size="small" effect="plain">发布版本</el-tag>
            </h3>
            <p class="page-sub">
              所属任务：{{ info.campaign_name || '—' }}　|　迭代目标：{{ info.name || '—' }}　|　创建人：{{ info.creator || '—' }}　|　创建时间: {{ (info.created_at || '').slice(0, 10) || '—' }}
            </p>
            <p class="page-sub">迭代周期：{{ info.start_date || '—' }} ~ {{ info.end_date || '—' }}</p>
            <p v-if="info.archived" class="ro-tip">所属转测任务已归档，本迭代数据只读</p>
          </div>
          <div class="page-actions">
            <el-button @click="goBack">返回</el-button>
            <el-button v-if="info.campaign_id" type="primary" plain @click="$router.push(`/versions/${info.campaign_id}`)">任务工作台</el-button>
            <el-button v-if="writable" type="primary" @click="openEdit">编辑</el-button>
          </div>
        </div>

        <div class="summary">
          <div class="sum-item"><div class="sum-num">{{ info.covered_requirement_count || 0 }}</div><div class="sum-lbl">覆盖需求</div></div>
          <div class="sum-item"><div class="sum-num">{{ info.test_point_count || 0 }}</div><div class="sum-lbl">测试点</div></div>
          <div class="sum-item"><div class="sum-num">{{ info.case_count || 0 }}</div><div class="sum-lbl">继承用例</div></div>
          <div class="sum-item"><div class="sum-num">{{ info.execution_count || 0 }}</div><div class="sum-lbl">已执行</div></div>
          <div class="sum-item"><div class="sum-num">{{ execRate }}%</div><div class="sum-lbl">执行率</div></div>
          <div class="sum-item"><div class="sum-num pass">{{ passRate }}%</div><div class="sum-lbl">通过率</div></div>

        </div>
      </div>

      <!-- 阶段条 -->
      <div class="page-card">
        <el-steps :active="stepActive" align-center finish-status="success">
          <el-step v-for="(s, i) in stageMeta" :key="s.key" :title="s.title" :description="s.short" />
        </el-steps>
      </div>

      <!-- 1 转测单 -->
      <div class="page-card">
        <div class="stage-head">
          <div class="stage-no" :class="{ done: cardDone[0] }">1</div>
          <div class="stage-main">
            <div class="stage-title">转测单 <el-tag size="small" :type="cardDone[0] ? 'success' : 'info'">{{ cardDone[0] ? '已填写' : '待填写' }}</el-tag></div>
            <p class="stage-desc">填写本迭代转测单，仅保存表单，不做状态流转</p>
          </div>
          <div v-if="writable" class="stage-actions">
            <el-button size="small" @click="exportOrder">导出转测单</el-button>
            <el-button size="small" type="primary" :loading="savingOrder" @click="saveOrder">保存转测单</el-button>
          </div>
        </div>

        <el-form :disabled="!writable" label-width="92px" class="order-form">
          <el-row :gutter="12">
            <el-col :span="8"><el-form-item label="软件版本"><el-input v-model="order.software_version" placeholder="如 V2.1.3" /></el-form-item></el-col>
            <el-col :span="8"><el-form-item label="硬件型号"><el-input v-model="order.hw_sn" /></el-form-item></el-col>
            <el-col :span="8"><el-form-item label="获取链接"><el-input v-model="order.download_url" placeholder="http:// 或 https://" /></el-form-item></el-col>
          </el-row>
          <el-row :gutter="12">
            <el-col :span="12"><el-form-item label="产品经理"><el-input v-model="order.product_manager" /></el-form-item></el-col>
            <el-col :span="12"><el-form-item label="测试经理"><el-input v-model="order.test_manager" /></el-form-item></el-col>
          </el-row>
          <el-form-item label="新增设计">
            <el-select v-model="order.new_feature_req_ids" multiple filterable clearable
                       :disabled="!writable" style="width: 100%"
                       placeholder="从需求分析总库选择本版本新增/变更的需求">
              <el-option-group v-for="g in requirementGroups" :key="g.module" :label="g.module">
                <el-option v-for="r in g.options" :key="r.id" :value="r.id"
                           :label="`${r.code} ${r.title}`" />
              </el-option-group>
            </el-select>
            <OrderSectionEditor v-model="orderSections.new_features" :disabled="!writable"
                                placeholder="填写新增设计条目，Enter 新增下一条"
                                class="order-sections" />
          </el-form-item>
          <el-form-item label="回归缺陷">
            <el-select v-model="order.regression_defect_nos" multiple filterable clearable
                       :disabled="!writable" style="width: 100%"
                       placeholder="从缺陷跟踪库选择需回归验证的缺陷">
              <el-option v-for="b in bugOptions" :key="b.no" :value="b.no" :label="b.label" />
            </el-select>
            <OrderSectionEditor v-model="orderSections.regression_defects" :disabled="!writable"
                                placeholder="填写回归缺陷条目，Enter 新增下一条"
                                class="order-sections" />
          </el-form-item>
          <el-form-item label="基线功能">
            <el-select v-model="order.basic_feature_req_ids" multiple filterable clearable
                       :disabled="!writable" style="width: 100%"
                       placeholder="从需求分析总库选择本次需保障的基线功能">
              <el-option-group v-for="g in requirementGroups" :key="g.module" :label="g.module">
                <el-option v-for="r in g.options" :key="r.id" :value="r.id"
                           :label="`${r.code} ${r.title}`" />
              </el-option-group>
            </el-select>
            <OrderSectionEditor v-model="orderSections.basic_features" :disabled="!writable"
                                placeholder="填写基线功能条目，Enter 新增下一条"
                                class="order-sections" />
          </el-form-item>
          <el-form-item label="重点关注">
            <OrderSectionEditor v-model="orderSections.focus_points" :disabled="!writable"
                                placeholder="填写测试重点与风险提示，Enter 新增下一条"
                                class="order-sections" />
          </el-form-item>
        </el-form>
        <p v-if="info.order && info.order.updated_at" class="file-meta">最近保存：{{ info.order.updated_at }}</p>
      </div>

      <!-- 2 需求与测试点 -->
      <div class="page-card">
        <div class="stage-head">
          <div class="stage-no" :class="{ done: cardDone[1] }">2</div>
          <div class="stage-main">
            <div class="stage-title">测试范围 <el-tag size="small" :type="cardDone[1] ? 'success' : 'info'">{{ info.covered_requirement_count || 0 }} 项需求 · {{ info.test_point_count || 0 }} 个测试点</el-tag></div>
            <p class="stage-desc">默认由转测单「新增设计」「基线功能」勾选的需求及「回归缺陷」关联的需求自动带入；如需调整范围，请编辑转测单；覆盖状态自动同步追溯矩阵</p>
          </div>
          <div class="stage-actions">
            <el-button size="small" plain @click="expandAllScope">全部展开</el-button>
            <el-button size="small" plain @click="collapseAllScope">全部收起</el-button>
          </div>
        </div>

        <el-table :data="displayScopeRows" stripe max-height="380" :span-method="scopeSpan">
          <el-table-column prop="code" label="需求编号" width="110" />
          <el-table-column prop="title" label="需求标题" min-width="190" show-overflow-tooltip>
            <template #default="{ row }">
              <el-icon v-if="row.__req_first" class="req-toggle" @click.stop="toggleScopeExpand(row.reqId)">
                <ArrowRight v-if="row.__collapsed" />
                <ArrowDown v-else />
              </el-icon>
              {{ row.title }}
              <span v-if="row.__collapsed && row.__point_count" class="muted">（{{ row.__point_count }} 个测试点）</span>
            </template>
          </el-table-column>
          <el-table-column prop="description" label="需求描述" min-width="170" show-overflow-tooltip>
            <template #default="{ row }">{{ row.description || '—' }}</template>
          </el-table-column>
          <el-table-column prop="acceptance" label="验收标准" min-width="170" show-overflow-tooltip>
            <template #default="{ row }">{{ row.acceptance || '—' }}</template>
          </el-table-column>
          <el-table-column prop="priority" label="优先级" width="80" align="center">
            <template #default="{ row }">
              <el-tag size="small" :type="row.priority === '高' ? 'danger' : row.priority === '低' ? 'info' : 'warning'">{{ row.priority || '—' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="req_type" label="需求类型" width="90" align="center">
            <template #default="{ row }">{{ row.req_type || '—' }}</template>
          </el-table-column>
          <el-table-column prop="source" label="需求类别" width="96" align="center">
            <template #default="{ row }">{{ row.source || '—' }}</template>
          </el-table-column>
          <el-table-column prop="system_type" label="体制类型" width="96" align="center">
            <template #default="{ row }">{{ row.system_type || '—' }}</template>
          </el-table-column>
          <el-table-column prop="module" label="所属模块" width="110" show-overflow-tooltip>
            <template #default="{ row }">{{ row.module || '—' }}</template>
          </el-table-column>
          <el-table-column prop="developer" label="研发人员" width="96" show-overflow-tooltip>
            <template #default="{ row }">{{ row.developer || '—' }}</template>
          </el-table-column>
          <el-table-column prop="point_code" label="测试点编号" width="116" />
          <el-table-column prop="point_title" label="测试点描述" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">{{ row.point_title || '—' }}</template>
          </el-table-column>
          <el-table-column prop="point_cases" label="用例数" width="80" align="center">
            <template #default="{ row }">{{ row.point_cases ?? 0 }}</template>
          </el-table-column>
        </el-table>
        <p v-if="!displayScopeRows.length" class="empty-text">测试范围为空：请在转测单「新增设计」「基线功能」中选择需求、或选择需回归的缺陷</p>
      </div>

      <!-- 3 用例执行 -->
      <div class="page-card">
        <div class="stage-head">
          <div class="stage-no" :class="{ done: cardDone[2] }">3</div>
          <div class="stage-main">
            <div class="stage-title">用例执行
              <el-tag size="small" :type="cardDone[2] ? 'success' : 'info'">{{ info.case_count || 0 }} 条用例 · {{ info.execution_count || 0 }} 条执行记录</el-tag>
            </div>
            <p class="stage-desc">用例由测试范围自动关联，可手动增补用例库中的用例；执行完成后进入下一阶段生成报告</p>
          </div>
          <div v-if="writable" class="stage-actions">
            <el-upload :show-file-list="false" accept=".xml,.junit,.junitxml,.json,.docx,.xlsx,.xls"
                       :auto-upload="false" :on-change="importReportPreview">
              <el-button size="small" plain>导入第三方测试报告</el-button>
            </el-upload>
            <el-button size="small" type="warning" plain :disabled="!bulkSelected.length" @click="openBulkMark">
              批量标记 ({{ bulkSelected.length }})
            </el-button>
            <el-button size="small" type="danger" plain :disabled="!bulkSelected.length" @click="removeCases">
              批量移出 ({{ bulkSelected.length }})
            </el-button>
            <el-button size="small" type="primary" plain @click="openCaseDlg">增补用例</el-button>
          </div>
        </div>

        <div class="toolbar">
          <el-input v-model="caseKeyword" clearable placeholder="用例名称 / 编号" style="width: 170px" />
          <el-select v-model="caseSource" clearable placeholder="需求类别" style="width: 120px"
                     @change="onCaseSourceChange">
            <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
          </el-select>
          <el-select v-model="reqFilter" clearable filterable placeholder="关联需求" style="width: 200px"
                     @change="onReqFilterChange">
            <el-option v-for="r in reqFilterOptions" :key="r.id" :label="r.label" :value="r.id" />
          </el-select>
          <el-select v-model="pointFilter" clearable filterable placeholder="关联测试点" style="width: 200px">
            <el-option v-for="p in pointFilterOptions" :key="p.id" :label="p.label" :value="p.id" />
          </el-select>
          <el-select v-model="casePriority" clearable placeholder="优先级" style="width: 100px">
            <el-option label="高" value="高" />
            <el-option label="中" value="中" />
            <el-option label="低" value="低" />
          </el-select>
          <el-select v-model="caseTypeFilter" clearable placeholder="用例类型" style="width: 120px">
            <el-option v-for="t in caseTypeFilterOptions" :key="t" :label="t" :value="t" />
          </el-select>
          <el-select v-model="caseEnvFilter" clearable placeholder="测试环境" style="width: 120px">
            <el-option v-for="e in caseEnvFilterOptions" :key="e" :label="e" :value="e" />
          </el-select>
          <el-select v-model="execFilter" clearable placeholder="测试结果" style="width: 120px">
            <el-option label="通过" value="pass" />
            <el-option label="未通过" value="fail" />
            <el-option label="阻塞" value="blocked" />
            <el-option label="未执行" value="notrun" />
          </el-select>
          <el-button type="primary" @click="resetCaseFilter">重置</el-button>
          <span class="hint">当前 {{ execCases.length }} 条 / 共 {{ info.case_count || 0 }} 条</span>
        </div>

        <div class="exec-bar">
          <span>用例总数 <b>{{ info.case_count || 0 }}</b></span>
          <span class="pass">通过 <b>{{ info.pass_count || 0 }}</b></span>
          <span class="fail">未通过 <b>{{ info.fail_count || 0 }}</b></span>
          <span class="blocked">阻塞 <b>{{ info.blocked_count || 0 }}</b></span>
          <span>已执行 <b>{{ info.execution_count || 0 }}</b></span>
          <span>执行率 <b>{{ execRate }}%</b></span>
          <span>通过率 <b>{{ passRate }}%</b></span>
        </div>

        <el-table ref="execTable" :data="execCases" stripe max-height="420" @selection-change="onBulkSelection">
          <el-table-column v-if="writable" type="selection" width="42" />
          <el-table-column prop="code" label="用例编号" width="112" />
          <el-table-column prop="title" label="用例标题" min-width="190" show-overflow-tooltip />
          <el-table-column label="关联测试点" min-width="170" show-overflow-tooltip>
            <template #default="{ row }">{{ row.test_point_title || '—' }}</template>
          </el-table-column>
          <el-table-column label="关联需求" min-width="160" show-overflow-tooltip>
            <template #default="{ row }">
              {{ row.requirement_title }}
              <el-tag v-if="row.requirement_id && !row.requirement_covered" size="small" type="warning">需求未覆盖</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="priority" label="优先级" width="80" align="center" />
          <el-table-column prop="case_type" label="用例类型" width="90" align="center" />
          <el-table-column prop="test_env" label="测试环境" width="90" align="center" />
          <el-table-column label="测试结果" width="96" align="center">
            <template #default="{ row }">
              <el-tag v-if="row.execution" size="small" :type="resultTag(row.execution.result).type">{{ resultTag(row.execution.result).text }}</el-tag>
              <span v-else class="muted">未执行</span>
            </template>
          </el-table-column>
          <el-table-column label="执行人" width="100">
            <template #default="{ row }">{{ row.execution?.executor || '—' }}</template>
          </el-table-column>
          <el-table-column label="执行日期" width="110">
            <template #default="{ row }">{{ row.execution?.exec_date || '—' }}</template>
          </el-table-column>
          <el-table-column label="缺陷描述" width="140">
            <template #default="{ row }">
              <a v-if="isUrl(row.execution?.bug_no)" :href="row.execution.bug_no" target="_blank" rel="noopener">{{ row.execution.bug_no }}</a>
              <span v-else-if="row.execution?.bug_no">{{ row.execution.bug_no }}</span>
              <span v-else class="muted">—</span>
            </template>
          </el-table-column>

          <el-table-column label="操作" width="110" fixed="right">
            <template #default="{ row }">
              <el-button v-if="isAdmin" link type="primary" @click="openExec(row)">记录结果</el-button>
              <span v-else class="muted">只读</span>
            </template>
          </el-table-column>
        </el-table>
        <p v-if="!execCases.length" class="empty-text">暂无用例：请先在转测单选择需求，或点击右上角「增补用例」</p>
      </div>

      <!-- 4 测试报告 -->
      <div class="page-card">
        <div class="stage-head">
          <div class="stage-no" :class="{ done: cardDone[3] }">4</div>
          <div class="stage-main">
            <div class="stage-title">测试报告
              <el-tag size="small" :type="cardDone[3] ? 'success' : 'info'">{{ cardDone[3] ? '数据齐备，可生成' : '待执行数据' }}</el-tag>
            </div>
            <p class="stage-desc">填写下方模板变量并保存，生成时按已保存内容一键生成版本测试报告，支持 HTML 与可直接二次编辑的 Word 两种格式；执行统计与明细由系统自动汇总</p>
          </div>
          <div class="stage-actions">
            <el-button size="small" :loading="generating" @click="generateReport">生成报告</el-button>
            <el-button size="small" :loading="reportWordLoading" @click="downloadReportWord">下载 Word</el-button>
            <el-button v-if="writable" size="small" type="primary" :loading="savingReport" @click="saveReportForm">保存</el-button>
          </div>
        </div>

        <el-form :disabled="!writable" label-width="92px" class="order-form">
          <el-row :gutter="12">
            <el-col :span="12"><el-form-item label="报告标题"><el-input v-model="reportForm.report_title" placeholder="留空则按「版本号 版本测试报告」命名" /></el-form-item></el-col>
            <el-col :span="12"><el-form-item label="产品名称"><el-input v-model="reportForm.product_name" /></el-form-item></el-col>
          </el-row>
          <el-row :gutter="12">
            <el-col :span="8"><el-form-item label="编写人"><el-input v-model="reportForm.writer" /></el-form-item></el-col>
            <el-col :span="8"><el-form-item label="审核人"><el-input v-model="reportForm.reviewer" /></el-form-item></el-col>
            <el-col :span="8"><el-form-item label="批准人"><el-input v-model="reportForm.approver" /></el-form-item></el-col>
          </el-row>
          <el-form-item label="测试结论"><el-input v-model="reportForm.conclusion" type="textarea" :rows="2" placeholder="由测试人员依据执行结果与原始记录填写" /></el-form-item>
          <el-form-item label="风险建议"><el-input v-model="reportForm.risks" type="textarea" :rows="2" /></el-form-item>
          <el-form-item label="备注"><el-input v-model="reportForm.remark" type="textarea" :rows="2" /></el-form-item>
        </el-form>

      </div>
    </div>

    <!-- 增补用例 -->
    <el-dialog v-model="caseDlg" title="从用例设计总库增补用例" width="760px">
      <el-input v-model="casePickKw" clearable placeholder="按用例编号 / 用例标题筛选" style="margin-bottom: 10px" />
      <el-table :data="caseCandidates" height="320" @selection-change="onCasePick">
        <el-table-column type="selection" width="44" />
        <el-table-column prop="code" label="用例编号" width="120" />
        <el-table-column prop="title" label="用例标题" min-width="200" show-overflow-tooltip />
        <el-table-column prop="requirement_title" label="关联需求" min-width="160" show-overflow-tooltip />
        <el-table-column prop="priority" label="优先级" width="80" align="center" />
        <el-table-column prop="case_type" label="用例类型" width="86" align="center" />
        <el-table-column prop="test_env" label="测试环境" width="86" align="center" />
      </el-table>
      <p v-if="!caseCandidates.length" class="empty-text">用例库中没有可增补的用例</p>
      <template #footer>
        <span class="hint" style="float: left; line-height: 32px">所选用例的所属需求会纳入测试范围，其下全部用例随之自动关联</span>
        <el-button @click="caseDlg = false">取消</el-button>
        <el-button type="primary" :disabled="!casePick.length" @click="addManualCases">确定增补</el-button>
      </template>
    </el-dialog>

    <!-- 执行结果录入 -->
    <el-dialog v-model="execDlg" title="记录执行结果" width="720px">
      <el-form label-width="120px">
        <el-form-item label="用例">
          <span class="dialog-case">{{ execForm.code }} {{ execForm.title }}</span>
        </el-form-item>
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="执行结果" required>
              <el-select v-model="execForm.result" style="width: 100%">
                <el-option label="PASS" value="pass" />
                <el-option label="FAIL" value="fail" />
                <el-option label="BLOCK" value="blocked" />
                <el-option label="UNEXECUTED" value="notrun" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="缺陷描述">
              <el-input v-model="execForm.bug_no" placeholder="简要描述问题现象（类似于禅道bug标题）" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="原始记录">
          <div class="upload-line">
            <el-upload multiple :show-file-list="false" :auto-upload="false" :on-change="onPickRecords">
              <el-button size="small">选择文件（可多选）</el-button>
            </el-upload>
            <template v-if="execForm.new_files?.length">
              <span class="muted">已选 {{ execForm.new_files.length }} 个新文件待上传：</span>
              <ul class="pending-files">
                <li v-for="(f, i) in execForm.new_files" :key="i">
                  {{ f.name }}
                  <el-icon class="remove-x" @click="execForm.new_files.splice(i,1)"><Close /></el-icon>
                </li>
              </ul>
            </template>
            <div v-if="execForm.attachments?.length" class="existing-files">
              <div class="sub-label">已上传（保存后会自动重命名为「用例名称-结果证明_N.ext」）：</div>
              <div v-for="att in execForm.attachments" :key="att.id" class="file-row">
                <el-link type="primary" :underline="false" @click="downloadAttachment(att)">
                  {{ att.file_name }}
                </el-link>
                <span class="size-tip">({{ formatSize(att.size) }})</span>
                <el-button link type="danger" @click="removeAttachment(att)">移除</el-button>
              </div>
            </div>
            <span v-if="!execForm.new_files?.length && !execForm.attachments?.length" class="muted">未上传</span>
          </div>
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="execForm.remark" type="textarea" :rows="2" placeholder="如已在禅道提单，请帖禅道链接" /></el-form-item>
        <p class="small-tip">执行人「{{ userStore.displayName }}」与执行日期由系统在保存时自动记录；备注中的禅道链接会同步到缺陷库的禅道链接</p>
      </el-form>
      <template #footer>
        <el-button @click="execDlg = false">取消</el-button>
        <el-button type="primary" :loading="savingExec" @click="saveExec">保存</el-button>
      </template>
    </el-dialog>

    <!-- 编辑迭代：所属任务 / 版本号 / 迭代目标 / 迭代周期 -->
    <el-dialog v-model="editDlg" title="编辑迭代" width="640px">
      <el-form label-width="120px">
        <el-form-item label="所属任务" required>
          <el-select v-model="editForm.campaign_id" style="width: 100%">
            <el-option v-for="c in campaignOptions" :key="c.id" :value="c.id" :label="c.name" />
          </el-select>
          <p v-if="editForm.campaign_id !== info.campaign_id" class="small-tip" style="color: var(--el-color-warning)">
            变更所属任务后，原任务的测试范围勾选将清空；已继承用例或已有执行记录的迭代不允许变更
          </p>
        </el-form-item>
        <el-form-item v-if="canEditVersion" label="迭代版本号" required>
          <el-input v-model="editForm.version_no" placeholder="如：V2.1.3（任务内唯一）" />
        </el-form-item>
        <el-form-item label="迭代目标" required>
          <el-input v-model="editForm.name" placeholder="如：遗留问题修复，准备发布" />
        </el-form-item>
        <el-form-item label="迭代周期">
          <div style="display: flex; gap: 8px; width: 100%">
            <el-date-picker v-model="editForm.start_date" type="date" value-format="YYYY-MM-DD" placeholder="开始日期" style="flex: 1" />
            <el-date-picker v-model="editForm.end_date" type="date" value-format="YYYY-MM-DD" placeholder="结束日期" style="flex: 1" />
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editDlg = false">取消</el-button>
        <el-button type="primary" :loading="savingEdit" @click="saveEdit">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量标记执行结果 -->
    <el-dialog v-model="bulkDlg" :title="`批量标记执行结果（${bulkSelected.length} 条）`" width="640px">
      <el-alert type="info" :closable="false" show-icon style="margin-bottom: 12px">
        留空的字段不会更新。勾选用例后可在此批量置为 PASS。
      </el-alert>
      <el-form label-width="120px">
        <el-form-item label="执行结果">
          <el-select v-model="bulkForm.result" placeholder="不变" clearable style="width:100%">
            <el-option label="PASS" value="pass" />
            <el-option label="FAIL" value="fail" />
            <el-option label="BLOCK" value="blocked" />
            <el-option label="UNEXECUTED" value="notrun" />
          </el-select>
        </el-form-item>
        <el-form-item label="执行人">
          <el-input v-model="bulkForm.executor" placeholder="留空表示不改" />
        </el-form-item>
        <el-form-item label="缺陷描述">
          <el-input disabled placeholder="批量标记不支持修改缺陷描述，请在单条用例执行结果中维护" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="bulkForm.remark" type="textarea" :rows="2" placeholder="如已在禅道提单，请帖禅道链接" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="bulkDlg = false">取消</el-button>
        <el-button type="primary" :loading="bulkSaving" @click="doBulkMark">应用</el-button>
      </template>
    </el-dialog>

    <!-- 第三方测试报告导入预览 -->
    <el-dialog v-model="reportDlg" title="从第三方测试报告导入" width="960px" top="4vh">
      <div v-if="reportPreview" style="margin-bottom: 10px">
        <el-tag type="info" style="margin-right:8px">识别格式：{{ reportPreview.format }}</el-tag>
        <el-tag type="success" style="margin-right:8px">匹配：{{ reportPreview.matched }}/{{ reportPreview.total }}</el-tag>
        <el-tag type="warning" style="margin-right:8px">未匹配：{{ reportPreview.unmatched }}</el-tag>
        <el-tag type="success" size="small">PASS {{ reportPreview.auto_pass }}</el-tag>
        <el-tag type="danger" size="small" style="margin-left:6px">FAIL {{ reportPreview.auto_fail }}</el-tag>
        <el-tag type="info" size="small" style="margin-left:6px">阻塞 {{ reportPreview.auto_blocked }}</el-tag>
      </div>
      <el-alert v-if="reportPreview?.unmatched" type="warning" show-icon :closable="false" style="margin-bottom:10px">
        有 {{ reportPreview.unmatched }} 行未能自动匹配到系统用例，请检查是否为用例名写法差异，或改用 Excel 模板手动导入。
      </el-alert>
      <div style="margin-bottom:8px">
        <el-button size="small" @click="toggleApplyAll(true)">全部勾选</el-button>
        <el-button size="small" @click="toggleApplyAll(false)">全部取消</el-button>
      </div>
      <el-table ref="reportTableRef" :data="reportPreview?.rows" stripe max-height="420" size="small"
                @selection-change="(rows)=>{ if(reportPreview) reportPreview.rows.forEach((r,i)=>{ r.apply = rows.some(x=>x.row_index===i) })}">
        <el-table-column type="selection" width="42" :selectable="(row)=>!!row.match_id" />
        <el-table-column prop="title" label="报告中用例名" min-width="200" show-overflow-tooltip />
        <el-table-column prop="result" label="结果" width="80">
          <template #default="{row}">
            <el-tag size="small" :type="row.result==='pass'?'success':(row.result==='fail'?'danger':'info')">
              {{ row.result==='pass'?'PASS':(row.result==='fail'?'FAIL':'阻塞') }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="match_code" label="系统用例" width="100" />
        <el-table-column prop="match_title" label="匹配到的用例" min-width="180" show-overflow-tooltip />
        <el-table-column prop="match_mode" label="匹配方式" width="140" />
      </el-table>
      <template #footer>
        <el-button @click="reportDlg = false">取消</el-button>
        <el-button type="primary" :loading="reportSaving" @click="confirmReportImport">
          确认导入（{{ (reportPreview?.rows||[]).filter(r=>r.apply && r.match_id).length }} 条）
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowRight, ArrowDown, Close } from '@element-plus/icons-vue'
import api from '../api'
import { userStore } from '../stores/user'
import { downloadTemplate, saveBlob } from '../download'
import {
  buildReqFilterOptions, buildPointFilterOptions, buildCaseTypeOptions,
  buildTestEnvOptions, filterExecCases, reconcileFilters, buildBulkMarkPayload,
} from '../utils/execFilters'
import { buildScopeRows, toggleId } from '../utils/expandRows'
import {
  emptySections, parseSections, serializeSections, groupByModule,
} from '../utils/orderSections'
import OrderSectionEditor from '../components/OrderSectionEditor.vue'

const route = useRoute()
const router = useRouter()
const id = route.params.iterId || route.params.id
const loading = ref(false)
const info = ref({})
const requirements = ref([])
const points = ref([])
const cases = ref([])

const caseKeyword = ref('')
const caseSource = ref('')
const reqFilter = ref(null)
const pointFilter = ref(null)
const casePriority = ref('')
const caseTypeFilter = ref('')
const caseEnvFilter = ref('')
// 需求类别固定选项（与需求库一致）
const REQ_SOURCES = ['新增设计', '回归缺陷', '基线功能']
const execFilter = ref('')
const savingOrder = ref(false)

// 批量标记相关
const bulkSelected = ref([])
const bulkDlg = ref(false)
const bulkSaving = ref(false)
const bulkForm = reactive({
  result: '',       // pass / fail / blocked / ''（不改）
  executor: '',     // '' 表示不改
  remark: '',
})
const onBulkSelection = (rows) => { bulkSelected.value = rows }
const execTable = ref(null)

// 导入第三方测试报告
const reportDlg = ref(false)
const reportSaving = ref(false)
const reportPreview = ref(null)   // {format, total, matched, unmatched, auto_pass, auto_fail, rows:[{row_index, title, result, match_id, match_title, apply}]}
const reportTableRef = ref(null)

async function importReportPreview(file) {
  const fd = new FormData()
  fd.append('file', file.raw || file)
  loading.value = true
  try {
    const res = await api.post(`/api/rounds/${id}/import/report`, fd)
    reportPreview.value = res
    reportDlg.value = true
  } catch (e) {
    // detail 由拦截器处理
  } finally { loading.value = false }
}

function toggleApplyAll(val) {
  if (!reportPreview.value) return
  reportPreview.value.rows.forEach(r => {
    if (r.match_id) r.apply = val
  })
}

async function confirmReportImport() {
  const picked = (reportPreview.value.rows || []).filter(r => r.apply && r.match_id)
  if (!picked.length) { ElMessage.warning('没有勾选任何可导入的行'); return }
  reportSaving.value = true
  try {
    const payload = { rows: picked.map(r => ({
      case_id: r.match_id,
      result: r.result,
      note: r.note,
    })) }
    const res = await api.post(`/api/rounds/${id}/import/report/confirm`, payload)
    reportDlg.value = false
    ElMessage.success(`导入完成：新增 ${res.created}，更新 ${res.updated}`)
    info.value = await api.get(`/api/rounds/${id}`)
    await loadCases()
  } finally { reportSaving.value = false }
}

const order = reactive({
  software_version: '', hw_sn: '', download_url: '',
  product_manager: '', test_manager: '',
  new_features: '', new_feature_req_ids: [],
  regression_defects: '', regression_defect_nos: [],
  basic_features: '', basic_feature_req_ids: [], focus_points: '',
})

// 三个内容区块的领域条目（协议栈 / 物理层 / 平台 / 未分领域）
const orderSections = reactive({
  new_features: emptySections(),
  regression_defects: emptySections(),
  basic_features: emptySections(),
  focus_points: emptySections(),
})
const requirementGroups = computed(() => groupByModule(requirements.value))
function syncOrderSections(source) {
  ;['new_features', 'regression_defects', 'basic_features', 'focus_points'].forEach(key => {
    orderSections[key] = parseSections(source?.[key])
  })
}

// 缺陷跟踪库选项（按缺陷编号去重，供回归缺陷多选）
const bugOptions = ref([])

const stageMeta = [
  { key: 'order', title: '转测单', short: '版本 / 软硬件 / 经理人' },
  { key: 'scope', title: '测试范围', short: '新增设计 + 测试点' },
  { key: 'exec', title: '用例执行', short: '继承用例 + 执行结果' },
  { key: 'report', title: '测试报告', short: '变量保存 + 一键生成' },
]

const writable = computed(() => !!info.value.writable)
const isAdmin = computed(() => userStore.role === 'admin')
const canEditVersion = computed(() => !!info.value.can_edit_version)

// 编辑迭代：所属任务 / 版本号 / 迭代目标 / 迭代周期
const editDlg = ref(false)
const savingEdit = ref(false)
const editForm = reactive({ campaign_id: null, version_no: '', name: '', start_date: '', end_date: '' })
const campaignOptions = ref([])

async function openEdit() {
  Object.assign(editForm, {
    campaign_id: info.value.campaign_id,
    version_no: info.value.version_no || '',
    name: info.value.name || '',
    start_date: info.value.start_date || '',
    end_date: info.value.end_date || '',
  })
  if (!campaignOptions.value.length) {
    const list = await api.get('/api/campaigns')
    campaignOptions.value = list.filter(c => c.status !== 'archived')
  }
  editDlg.value = true
}

async function saveEdit() {
  if (canEditVersion.value && !editForm.version_no.trim()) return ElMessage.warning('请填写迭代版本号')
  if (!editForm.name.trim()) return ElMessage.warning('请填写迭代目标')
  if (!editForm.campaign_id) return ElMessage.warning('请选择所属任务')
  savingEdit.value = true
  try {
    const moved = editForm.campaign_id !== info.value.campaign_id
    const payload = { ...editForm }
    if (!canEditVersion.value) delete payload.version_no
    await api.put(`/api/rounds/${id}`, payload)
    editDlg.value = false
    ElMessage.success('已保存')
    if (moved) router.replace(`/versions/${editForm.campaign_id}/iterations/${id}`)
    await load()
  } finally {
    savingEdit.value = false
  }
}
const passRate = computed(() => (info.value.execution_count
  ? (info.value.pass_count / info.value.execution_count * 100).toFixed(1)
  : '0.0'))
// 执行率 = 已执行（有效执行结果，UNEXECUTED 不计入）/ 范围内用例数
const execRate = computed(() => (info.value.case_count
  ? (info.value.execution_count / info.value.case_count * 100).toFixed(1)
  : '0.0'))

const statusTag = computed(() => {
  if (info.value.archived) return { text: '已归档 · 只读', type: 'info' }
  if (info.value.is_release) return { text: '发布版本', type: 'success' }
  if ((info.value.stage || 0) >= 5) return { text: '已完成', type: 'success' }
  return { text: '转测进行中', type: 'warning' }
})

// 后端按 5 个阶段布尔计算，界面呈现 4 张卡片（报告生成以执行数据齐备为可生成状态）
const cardDone = computed(() => {
  const s = info.value.stages || []
  const execDone = !!(info.value.case_count && info.value.execution_count)
  return [!!s[0], !!(s[1] && s[2]), execDone, execDone]
})
const stepActive = computed(() => {
  const i = cardDone.value.findIndex(d => !d)
  return i === -1 ? 4 : i
})

// 需求 × 测试点联表：一行 = 一个测试点，无测试点的需求也占一行
// 展开时展示全部测试点行；收起时每个需求仅保留首行并标注测试点数量
const scopeExpanded = ref(new Set())
function toggleScopeExpand(reqId) {
  scopeExpanded.value = toggleId(scopeExpanded.value, reqId)
}
function expandAllScope() {
  scopeExpanded.value = new Set(
    requirements.value.filter(r => r.in_scope).map(r => r.id))
}
function collapseAllScope() {
  scopeExpanded.value = new Set()
}

const displayScopeRows = computed(() =>
  buildScopeRows(requirements.value, points.value, scopeExpanded.value))

// 需求侧列跨行合并：同一 reqId 仅首行渲染（与需求分析列序同步）
const REQ_SPAN_COLS = new Set([
  'code', 'title', 'description', 'acceptance',
  'priority', 'req_type', 'source', 'module', 'developer',
])
function scopeSpan({ row, column, rowIndex }) {
  if (!REQ_SPAN_COLS.has(column.property || '')) return { rowspan: 1, colspan: 1 }
  const rows = displayScopeRows.value
  if (rowIndex === 0 || rows[rowIndex - 1].reqId !== row.reqId) {
    // 首行：计算 rowspan（同一 reqId 出现多少次）
    let span = 0
    for (let i = rowIndex; i < rows.length && rows[i].reqId === row.reqId; i++) span++
    return { rowspan: span, colspan: 1 }
  }
  return { rowspan: 0, colspan: 0 }
}

// 执行列表当前范围内的用例（筛选联动的基础数据）
const scopeCases = computed(() => cases.value.filter(c => c.selected))

// 关联需求 / 关联测试点下拉：随需求类别、关联需求联动
const reqFilterOptions = computed(() =>
  buildReqFilterOptions(scopeCases.value, caseSource.value))
const pointFilterOptions = computed(() =>
  buildPointFilterOptions(scopeCases.value, caseSource.value, reqFilter.value))

const caseTypeFilterOptions = computed(() => buildCaseTypeOptions(scopeCases.value))
const caseEnvFilterOptions = computed(() => buildTestEnvOptions(scopeCases.value))

// 切换需求类别后，若已选关联需求/测试点不在新选项中则自动清空
function onCaseSourceChange() {
  const next = reconcileFilters(scopeCases.value, {
    source: caseSource.value,
    requirementId: reqFilter.value,
    pointId: pointFilter.value,
  })
  reqFilter.value = next.requirementId
  pointFilter.value = next.pointId
}

function onReqFilterChange() {
  const next = reconcileFilters(scopeCases.value, {
    source: caseSource.value,
    requirementId: reqFilter.value,
    pointId: pointFilter.value,
  })
  pointFilter.value = next.pointId
}

const execCases = computed(() => filterExecCases(cases.value, {
  keyword: caseKeyword.value,
  source: caseSource.value,
  requirementId: reqFilter.value,
  pointId: pointFilter.value,
  priority: casePriority.value,
  caseType: caseTypeFilter.value,
  testEnv: caseEnvFilter.value,
  result: execFilter.value,
}))

function resetCaseFilter() {
  caseKeyword.value = ''
  caseSource.value = ''
  reqFilter.value = null
  pointFilter.value = null
  casePriority.value = ''
  caseTypeFilter.value = ''
  caseEnvFilter.value = ''
  execFilter.value = ''
}

// 报告生成：模板变量（统计与明细由系统汇总，测试结论与风险建议由人工填写，后续接入智能判定）
const generating = ref(false)
const reportForm = reactive({
  report_title: '', product_name: '',
  writer: userStore.displayName || '', reviewer: '', approver: '',
  env_desc: '', conclusion: '', risks: '', remark: '',
})

// 报告生成表单不再包含「测试环境」填写项（env_desc 保留默认值以兼容后端接口）

async function generateReport() {
  generating.value = true
  try {
    const res = await api.post(`/api/rounds/${id}/report/generate`, { ...reportForm },
                                { responseType: 'blob' })
    const blob = res.data
    const title = (reportForm.report_title
                   || `${info.value.version_no || info.value.name || id} 版本测试报告`).trim()
    saveBlob(blob, `${title}.html`)
    ElMessage.success('报告已生成并下载')
  } finally { generating.value = false }
}

// 测试报告：下载 Word 版（与 HTML 报告同源数据，可二次编辑）
const reportWordLoading = ref(false)

async function downloadReportWord() {
  reportWordLoading.value = true
  try {
    const res = await api.post(`/api/rounds/${id}/report/docx`, { ...reportForm },
                                { responseType: 'blob' })
    const title = (reportForm.report_title
                   || `${info.value.version_no || info.value.name || id} 版本测试报告`).trim()
    saveBlob(res.data, `${title}.docx`)
    ElMessage.success('Word 报告已下载')
  } finally { reportWordLoading.value = false }
}

// 测试报告：模板变量草稿保存（参考转测单，仅保存不生成）
const savingReport = ref(false)

async function saveReportForm() {
  savingReport.value = true
  try {
    await api.put(`/api/rounds/${id}/report/form`, { ...reportForm })
    ElMessage.success('测试报告内容已保存')
  } finally { savingReport.value = false }
}

function resultTag(result) {
  return {
    pass: { text: '通过', type: 'success' },
    fail: { text: '未通过', type: 'danger' },
    blocked: { text: '阻塞', type: 'warning' },
    notrun: { text: '未执行', type: 'info' },
  }[result] || { text: '未执行', type: 'info' }
}

function goBack() {
  if (info.value.campaign_id) router.push(`/versions/${info.value.campaign_id}`)
  else router.push('/versions')
}

async function load() {
  loading.value = true
  try {
    info.value = await api.get(`/api/rounds/${id}`)
    requirements.value = info.value.requirements || []
    const rf = info.value.report_form
    if (rf) {
      Object.assign(reportForm, {
        report_title: rf.report_title || '',
        product_name: rf.product_name || '',
        writer: rf.writer || userStore.displayName || '',
        reviewer: rf.reviewer || '',
        approver: rf.approver || '',
        env_desc: rf.env_desc || '',
        conclusion: rf.conclusion || '',
        risks: rf.risks || '',
        remark: rf.remark || '',
      })
    }
    if (!reportForm.report_title) {
      reportForm.report_title = `${info.value.version_no || info.value.name || ''} 版本测试报告`.trim()
    }
    if (info.value.order) {
      Object.assign(order, info.value.order)
      syncOrderSections(info.value.order)
    }
    if (info.value.campaign_id) {
      points.value = await api.get('/api/library/test-points')
      const bugs = await api.get('/api/analytics/bugs', { params: { campaign_id: info.value.campaign_id } })
      const seen = new Set()
      bugOptions.value = bugs
        .filter(b => b.description && !seen.has(b.description) && seen.add(b.description))
        .map(b => ({ no: b.description, label: `${b.defect_no} ${b.description}`.trim() }))
    }
    await loadCases()
  } finally { loading.value = false }
}

async function loadCases() {
  if (!info.value.campaign_id) return
  cases.value = await api.get(`/api/rounds/${id}/cases`)
}

// 批量移出用例：仅移出勾选的用例本身，所属需求保留在测试范围，同需求下未选中的用例不受影响
async function removeCases() {
  const rows = bulkSelected.value
  if (!rows.length) return
  try {
    await ElMessageBox.confirm(
      `确认将选中的 ${rows.length} 条用例移出执行列表？` +
      `仅移出这些用例本身，其所属需求保留在测试范围，同需求下未选中的用例不受影响；` +
      `已有执行记录保留，之后可在用例列表重新勾选恢复`,
      '确认操作', { type: 'warning', confirmButtonText: '移出', cancelButtonText: '取消' })
  } catch { return }
  const res = await api.post(`/api/rounds/${id}/cases/remove`,
    { case_ids: rows.map(x => x.id) })
  ElMessage.success(`已移出 ${res.removed} 条用例`)
  bulkSelected.value = []
  execTable.value?.clearSelection()
  info.value = await api.get(`/api/rounds/${id}`)
  await loadCases()
}

async function saveOrder() {
  savingOrder.value = true
  try {
    order.new_features = serializeSections(orderSections.new_features)
    order.regression_defects = serializeSections(orderSections.regression_defects)
    order.basic_features = serializeSections(orderSections.basic_features)
    order.focus_points = serializeSections(orderSections.focus_points)
    await api.put(`/api/rounds/${id}/order`, order)
    ElMessage.success('转测单已保存')
    info.value = await api.get(`/api/rounds/${id}`)
    requirements.value = info.value.requirements || []
    // 确定测试范围后，自动按需求刷新关联用例
    await loadCases()
  } finally { savingOrder.value = false }
}

// ---------- 用例执行：手动增补 / 移除 ----------
const caseDlg = ref(false)
const casePick = ref([])
const casePickKw = ref('')
const caseCandidates = computed(() => {
  const kw = casePickKw.value.trim().toLowerCase()
  return cases.value.filter(c => !c.in_scope &&
    (!kw || (c.code || '').toLowerCase().includes(kw) || (c.title || '').toLowerCase().includes(kw)))
})

function openCaseDlg() {
  casePick.value = []
  casePickKw.value = ''
  caseDlg.value = true
}

async function addManualCases() {
  if (!casePick.value.length) return
  loading.value = true
  try {
    // 逐条勾选用例：后端会自动把其关联需求纳入测试范围
    for (const row of casePick.value) {
      await api.put(`/api/rounds/${id}/cases/${row.id}`, { selected: true })
    }
    ElMessage.success(`已增补 ${casePick.value.length} 条用例，其关联需求已自动进入测试范围`)
    caseDlg.value = false
    await reloadAll()
  } finally { loading.value = false }
}

function onCasePick(rows) {
  casePick.value = rows
}

async function reloadAll() {
  info.value = await api.get(`/api/rounds/${id}`)
  requirements.value = info.value.requirements || []
  await loadCases()
}

const execDlg = ref(false)
const savingExec = ref(false)
const execForm = reactive({
  case_id: null, code: '', title: '', result: 'pass',
  bug_no: '', remark: '', attachment_name: '',
  attachments: [],   // 后端返回的附件列表（多文件）
  new_files: [],     // 新选择待上传的文件列表
})

function isUrl(v) {
  return /^https?:\/\//i.test((v || '').trim())
}

function openExec(row) {
  Object.assign(execForm, {
    case_id: row.id, code: row.code, title: row.title,
    result: ['pass', 'fail', 'blocked', 'notrun'].includes(row.execution?.result)
      ? row.execution.result : 'pass',
    bug_no: row.execution?.bug_no || '',
    remark: row.execution?.remark || '',
    attachment_name: row.execution?.attachment_name || '',
    attachments: row.execution?.attachments?.length
      ? row.execution.attachments
      : (row.execution?.attachment_name
          ? [{ id: null, file_name: row.execution.attachment_name,
               original_name: row.execution.attachment_name, size: 0 }]
          : []),
    new_files: [],
  })
  execDlg.value = true
}

function onPickRecords(file) {
  if (!execForm.new_files) execForm.new_files = []
  execForm.new_files.push(file.raw)
}

function formatSize(bytes) {
  if (!bytes) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

async function downloadAttachment(att) {
  let res
  if (att.id != null) {
    res = await api.get(`/api/rounds/attachments/${att.id}/download`, { responseType: 'blob' })
  } else {
    res = await api.get(`/api/rounds/${id}/executions/${execForm.case_id}/attachment`, { responseType: 'blob' })
  }
  saveBlob(res.data, att.file_name || '原始记录')
}

async function removeAttachment(att) {
  try {
    await ElMessageBox.confirm('确认移除该附件？', '确认移除', {
      type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消',
    })
  } catch { return }
  if (att.id != null) {
    await api.delete(`/api/rounds/attachments/${att.id}`)
  } else {
    await api.delete(`/api/rounds/${id}/executions/${execForm.case_id}/attachment`)
  }
  ElMessage.success('附件已移除')
  execForm.attachments = execForm.attachments.filter(a => a !== att)
}

async function saveExec() {
  const { case_id, code, title, attachment_name, new_files, attachments, ...body } = execForm
  savingExec.value = true
  try {
    await api.put(`/api/rounds/${id}/executions/${case_id}`, body)
    if (new_files?.length) {
      const fd = new FormData()
      new_files.forEach(f => fd.append('files', f))
      const res = await api.post(`/api/rounds/${id}/executions/${case_id}/attachment`, fd)
      ElMessage.success(`执行结果已保存；新增附件 ${res.total} 个（系统已自动重命名）`)
    } else {
      ElMessage.success('执行结果已保存')
    }
    execDlg.value = false
    info.value = await api.get(`/api/rounds/${id}`)
    await loadCases()
  } finally { savingExec.value = false }
}

async function exportOrder() {
  const res = await api.get(`/api/rounds/${id}/order/export`, { responseType: 'blob' })
  saveBlob(res.data, `转测单_${order.software_version || info.value.version_no || id}.xlsx`)
}

function openBulkMark() {
  Object.assign(bulkForm, { result: '', executor: '', remark: '' })
  bulkDlg.value = true
}

async function doBulkMark() {
  const case_ids = bulkSelected.value.map(x => x.id)
  if (!case_ids.length) return
  bulkSaving.value = true
  try {
    const payload = buildBulkMarkPayload(case_ids, bulkForm)
    const res = await api.post(`/api/rounds/${id}/executions/bulk`, payload)
    bulkDlg.value = false
    bulkSelected.value = []
    ElMessage.success(`批量标记完成：新增 ${res.created}，更新 ${res.updated}，跳过 ${res.skipped}`)
    info.value = await api.get(`/api/rounds/${id}`)
    await loadCases()
  } finally { bulkSaving.value = false }
}

onMounted(load)
</script>

<style scoped>
.back { display: inline-flex; align-items: center; gap: 6px; color: #409eff; font-size: 13px; cursor: pointer; margin-bottom: 12px; }
.back:hover { text-decoration: underline; }
.ro-tip { color: #e6a23c; font-size: 12px; margin-top: 8px; }
.summary { display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; margin-top: 16px; }
.sum-item { background: #f7f8fa; border-radius: 6px; padding: 10px 6px; text-align: center; }
.sum-num { font-size: 18px; font-weight: bold; }
.sum-num.pass { color: #67c23a; }
.sum-lbl { color: #909399; font-size: 12px; margin-top: 4px; }
.stage-head { display: flex; align-items: flex-start; gap: 12px; margin-bottom: 14px; }
.stage-no { width: 24px; height: 24px; border-radius: 50%; background: #f2f3f5; color: #909399;
            display: flex; align-items: center; justify-content: center; font-size: 13px; flex: none; }
.stage-no.done { background: #67c23a; color: #fff; }
.stage-main { flex: 1; }
.stage-title { font-weight: bold; display: flex; align-items: center; gap: 8px; }
.stage-desc { color: #909399; font-size: 12px; margin-top: 4px; }
.stage-actions { display: flex; align-items: center; gap: 8px; flex: none; }
.order-form { margin-top: 4px; }
.order-sections { margin-top: 8px; }
.file-meta { color: #909399; font-size: 12px; margin-top: 8px; }
.muted { color: #909399; }
.req-toggle { cursor: pointer; margin-right: 4px; vertical-align: -2px; color: #909399; }
.req-toggle:hover { color: #409eff; }
.hint { color: #909399; font-size: 12px; }
.empty-text { color: #909399; font-size: 13px; padding: 8px 0; }
.exec-bar { display: flex; align-items: center; gap: 18px; font-size: 13px; margin-bottom: 12px; flex-wrap: wrap; }
.exec-bar .pass b { color: #67c23a; }
.exec-bar .fail b { color: #f56c6c; }
.exec-bar .blocked b { color: #e6a23c; }

.dialog-case { color: #606266; }
.upload-line { display: flex; align-items: center; gap: 10px; font-size: 13px; }
.small-tip { color: #909399; font-size: 12px; margin: 0 0 0 90px; }
</style>
