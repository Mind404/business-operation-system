<!-- 任务级测试资产：需求与测试点 / 用例库 / 追溯矩阵 -->
<template>
  <div class="page-stack" v-loading="loading">
    <div class="page-card">
      <el-tabs v-model="tab" @tab-change="onTabChange">
        <el-tab-pane label="需求分析" name="reqpoints" />
        <el-tab-pane label="用例设计" name="cases" />
        <el-tab-pane label="追溯矩阵" name="trace" />
        <el-tab-pane label="回收站" name="recycle" />
      </el-tabs>
    </div>

    <!-- 需求与测试点（联表，需求列跨行合并） -->
    <div v-if="tab === 'reqpoints'" class="page-card">
      <div class="section-head">
        <div>
          <h4 class="section-title">需求分析</h4>
          <p class="section-desc">{{ scoped ? '仅呈现全部迭代测试范围并集内的需求与测试点' : '需求 × 测试点联表，默认按需求收起；点击箭头或批量展开查看测试点' }}</p>
        </div>
        <div class="page-actions">
          <el-button size="small" @click="collapseAllReqs">收起全部</el-button>
          <el-button size="small" @click="expandAllReqs">展开全部</el-button>
          <el-button size="small" @click="downloadTemplate('req-points')">下载模版</el-button>
          <el-button size="small" @click="exportData('req-points')">导出数据</el-button>
          <el-upload v-if="writable" :show-file-list="false" accept=".xlsx" :auto-upload="false"
                     :on-change="(f) => importFile('req-points', f)">
            <el-button size="small" type="primary" plain>导入需求</el-button>
          </el-upload>
          <el-button v-if="writable" size="small"
                     :disabled="selectedReqIds.length === 0" @click="openBatchOp('req')">批量操作 ({{ selectedReqIds.length }})</el-button>
          <el-button v-if="writable" size="small" type="primary" @click="openReqPoint()">新增</el-button>
        </div>
      </div>

      <div class="toolbar">
        <el-select v-model="reqFilters.source" clearable placeholder="需求类别" style="width: 130px" @change="onReqSourceChange">
          <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
        </el-select>
        <el-select v-model="reqFilters.system_type" clearable placeholder="体制类型" style="width: 130px">
          <el-option v-for="s in REQ_SYSTEM_TYPES" :key="s" :label="s" :value="s" />
        </el-select>
        <el-input v-model="reqFilters.keyword" clearable placeholder="需求标题" style="width: 180px" />
        <el-select v-model="reqFilters.priority" clearable placeholder="优先级" style="width: 110px">
          <el-option v-for="p in reqPriorityOptions" :key="p" :label="p" :value="p" />
        </el-select>
        <el-select v-model="reqFilters.req_type" clearable placeholder="需求类型" style="width: 120px">
          <el-option v-for="t in reqTypeOptions" :key="t" :label="t" :value="t" />
        </el-select>
        <el-select v-model="reqFilters.module" clearable placeholder="所属模块" style="width: 140px">
          <el-option v-for="m in reqModuleOptions" :key="m" :label="m" :value="m" />
        </el-select>
        <el-select v-model="reqFilters.developer" clearable placeholder="研发人员" style="width: 140px">
          <el-option v-for="d in reqDeveloperOptions" :key="d" :label="d" :value="d" />
        </el-select>
        <el-select v-model="reqFilters.tester" clearable placeholder="测试人员" style="width: 140px">
          <el-option v-for="t in reqTesterOptions" :key="t" :label="t" :value="t" />
        </el-select>
        <el-button @click="resetReqFilters">重置</el-button>
        <span class="hint">当前 {{ filteredReqPoints.length }} 行 / 共 {{ reqPoints.length }} 行</span>
      </div>

      <el-table ref="reqTableRef" :data="displayReqPoints" stripe max-height="560" :span-method="reqPointSpan"
                @selection-change="onReqSelect">
        <el-table-column type="selection" width="45" />
        <el-table-column prop="req_id" label="ID" width="70" />
        <el-table-column prop="req_code" label="需求编号" width="112" />
        <el-table-column prop="req_title" label="需求标题" min-width="170" show-overflow-tooltip>
          <template #default="{ row }">
            <el-icon class="req-toggle" @click.stop="toggleReqExpand(row.req_id)">
              <ArrowRight v-if="!reqExpanded.has(row.req_id)" />
              <ArrowDown v-else />
            </el-icon>
            {{ row.req_title }}
            <span v-if="row.__collapsed && row.__point_count" class="muted">（{{ row.__point_count }} 个测试点）</span>
          </template>
        </el-table-column>
        <el-table-column prop="req_description" label="需求描述" min-width="170" show-overflow-tooltip />
        <el-table-column prop="req_acceptance" label="验收标准" min-width="170" show-overflow-tooltip />
        <el-table-column prop="req_priority" label="优先级" width="80" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="row.req_priority === '高' ? 'danger' : row.req_priority === '低' ? 'info' : 'warning'">{{ row.req_priority }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="req_type" label="需求类型" width="90" align="center">
          <template #default="{ row }">{{ row.req_type || '—' }}</template>
        </el-table-column>
        <el-table-column prop="req_source" label="需求类别" width="96" align="center">
          <template #default="{ row }">{{ row.req_source || '—' }}</template>
        </el-table-column>
        <el-table-column prop="system_type" label="体制类型" width="96" align="center">
          <template #default="{ row }">{{ row.system_type || '—' }}</template>
        </el-table-column>
        <el-table-column prop="req_module" label="所属模块" width="110" show-overflow-tooltip />
        <el-table-column prop="developer" label="研发人员" width="96" show-overflow-tooltip />
        <el-table-column prop="tester" label="测试人员" width="96" show-overflow-tooltip />
        <el-table-column v-if="writable" prop="req_ops" label="需求操作" width="90" align="center">
          <template #default="{ row }">
            <el-button link type="primary" @click="openAddPoint(row)">+测试点</el-button>
          </template>
        </el-table-column>
        <el-table-column prop="point_code" label="测试点编号" width="116" />
        <el-table-column prop="point_title" label="测试点描述" min-width="190" show-overflow-tooltip />
        <el-table-column prop="design_method" label="测试方法" width="120" show-overflow-tooltip />
        <el-table-column v-if="writable" label="操作" width="110" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openReqPoint(row, row.__collapsed)">编辑</el-button>
            <el-popconfirm v-if="isAdmin && row.point_id && !row.__collapsed"
                           :title="isLastPointOfReq(row) ? '删除该测试点（移入回收站）？该需求下已无其他测试点，需求将一并删除；关联用例保留为孤用例' : '删除该测试点（移入回收站）？关联用例将保留为孤用例'"
                           width="330" @confirm="delPoint(row)">
              <template #reference><el-button v-if="isAdmin" link type="danger">删除</el-button></template>
            </el-popconfirm>
            <el-popconfirm v-else-if="isAdmin" title="删除该需求及其测试点（移入回收站）？关联用例将保留为孤用例" width="300" @confirm="delRequirement(row)">
              <template #reference><el-button v-if="isAdmin" link type="danger">删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">共 {{ reqTotal }} 条需求 · {{ filteredReqPoints.length }} 行 · 迭代覆盖勾选见追溯矩阵</div>
    </div>

    <!-- 用例设计 -->
    <div v-else-if="tab === 'cases'" class="page-card">
      <div class="section-head">
        <div>
          <h4 class="section-title">用例设计</h4>
          <p class="section-desc">{{ scoped ? '用例跟随需求：仅呈现范围并集内需求的测试点关联的用例' : '任务级用例库，跨迭代复用；迭代只产生继承关系与执行记录' }}</p>
        </div>
        <div class="page-actions">
          <el-button size="small" @click="downloadTemplate('test-cases')">下载模板</el-button>
          <el-button size="small" @click="exportData('test-cases')">导出数据</el-button>
          <el-upload v-if="writable" :show-file-list="false" accept=".xlsx" :auto-upload="false"
                     :on-change="(f) => importFile('test-cases', f)">
            <el-button size="small" type="primary" plain>导入用例</el-button>
          </el-upload>
          <el-button v-if="writable" size="small"
                     :disabled="selectedCaseIds.length === 0" @click="openBatchOp('case')">批量操作 ({{ selectedCaseIds.length }})</el-button>
          <el-button v-if="writable" size="small" type="primary" @click="openCase()">新增用例</el-button>
        </div>
      </div>

      <div class="toolbar">
        <el-button v-if="writable" type="primary" :disabled="selectedCaseIds.length === 0"
                   @click="openSubmitReview">提交评审 ({{ selectedCaseIds.length }})</el-button>
        <el-input v-model="caseFilters.keyword" clearable placeholder="需求 / 测试点 / 用例标题" style="width: 240px" @input="onCaseKeywordInput" />
        <el-select v-model="caseFilters.priority" clearable placeholder="优先级" style="width: 110px" @change="loadCases">
          <el-option v-for="p in ['高', '中', '低']" :key="p" :label="p" :value="p" />
        </el-select>
        <el-select v-model="caseFilters.case_type" clearable placeholder="用例类型" style="width: 140px" @change="loadCases">
          <el-option v-for="t in caseTypeOptions" :key="t" :label="t" :value="t" />
        </el-select>
        <el-select v-model="caseFilters.test_env" clearable placeholder="测试环境" style="width: 130px" @change="loadCases">
          <el-option v-for="e in caseEnvOptions" :key="e" :label="e" :value="e" />
        </el-select>
        <el-select v-model="caseFilters.review_status" clearable placeholder="评审状态" style="width: 130px" @change="loadCases">
          <el-option label="草稿" value="draft" />
          <el-option label="待评审" value="reviewing" />
          <el-option label="通过" value="approved" />
          <el-option label="不通过" value="rejected" />
        </el-select>
        <el-button :type="caseFilters.orphan ? 'danger' : 'default'" plain @click="toggleOrphanCases">
          {{ caseFilters.orphan ? '显示全部用例' : '只看孤用例' }}
        </el-button>
        <el-button @click="resetCaseFilters">重置</el-button>
        <span class="hint">共 {{ cases.length }} 条</span>
      </div>

      <el-table ref="caseTableRef" :data="cases" stripe max-height="560" @selection-change="onCaseSelect">
        <el-table-column type="selection" width="45" />
        <el-table-column prop="code" label="用例编号" width="112" />
        <el-table-column prop="title" label="用例标题" min-width="240" show-overflow-tooltip />
        <el-table-column label="关联测试点" min-width="170" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.test_point_title || '—' }}
          </template>
        </el-table-column>
        <el-table-column label="关联需求" min-width="170" show-overflow-tooltip>
          <template #default="{ row }">
            {{ row.requirement_title || '—' }}
          </template>
        </el-table-column>
        <el-table-column label="优先级" width="80" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="row.priority === '高' ? 'danger' : row.priority === '低' ? 'info' : 'warning'">{{ row.priority }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="case_type" label="用例类型" width="100" />
        <el-table-column prop="test_env" label="测试环境" width="96" />
        <el-table-column label="评审状态" width="100" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="reviewStatusType(row.review_status)">{{ reviewStatusText(row.review_status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="评审人" min-width="180">
          <template #default="{ row }">
            <div v-if="row.reviewers && row.reviewers.length" class="reviewer-chips">
              <span v-for="r in row.reviewers" :key="r.reviewer_id" class="r-chip"
                    :class="r.decision === 'approved' ? 'done-ok' : r.decision === 'rejected' ? 'done-no' : 'wait'">
                {{ r.display_name }}{{ r.decision === 'approved' ? '✓' : r.decision === 'rejected' ? '✗' : '·待' }}
              </span>
            </div>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="评审时间" width="160">
          <template #default="{ row }">{{ row.final_reviewed_at || '—' }}</template>
        </el-table-column>
        <el-table-column prop="precondition" label="前置条件" min-width="150" show-overflow-tooltip />
        <el-table-column prop="steps" label="步骤" min-width="200" show-overflow-tooltip />
        <el-table-column prop="expected" label="预期结果" min-width="180" show-overflow-tooltip />
        <el-table-column v-if="writable" label="操作" width="240" fixed="right">
          <template #default="{ row }">
            <el-button v-if="canReviewCase(row)" link type="success" @click="openReview(row)">评审</el-button>
            <el-button v-if="row.review_status === 'draft' || row.review_status === 'rejected'" link type="primary" @click="openSubmitReviewOne(row)">提交评审</el-button>
            <el-button link type="primary" @click="openReviewHistory(row)">历史</el-button>
            <el-button link type="primary" @click="openCase(row)">编辑</el-button>
            <el-popconfirm v-if="isAdmin" title="删除该用例（移入回收站）？" width="230" @confirm="delCase(row)">
              <template #reference><el-button v-if="isAdmin" link type="danger">删除</el-button></template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">会签规则：指定的所有评审人全部通过 → 「通过」；任意一人不通过 → 「不通过」。</div>
    </div>

    <!-- 回收站 -->
    <div v-else-if="tab === 'recycle'" class="page-card">
      <div class="section-head">
        <div>
          <h4 class="section-title">回收站</h4>
          <p class="section-desc">删除的需求、测试点会先进入回收站，关联用例保留为孤用例；恢复需求会连带恢复其测试点，彻底删除不可恢复</p>
        </div>
        <div class="page-actions">
          <el-radio-group v-model="recycleType" size="small" @change="loadRecycle">
            <el-radio-button value="requirement">需求 ({{ recycleCounts.requirement }})</el-radio-button>
            <el-radio-button value="point">测试点 ({{ recycleCounts.point }})</el-radio-button>
            <el-radio-button value="case">用例 ({{ recycleCounts.case }})</el-radio-button>
          </el-radio-group>
          <el-button size="small" @click="loadRecycle">刷新</el-button>
          <el-button v-if="isAdmin" size="small" type="danger" plain
                     :disabled="!recycleItems.length" @click="emptyRecycle">清空回收站</el-button>
        </div>
      </div>
      <el-table :data="recycleItems" stripe max-height="560">
        <el-table-column prop="code" label="编号" width="124" />
        <el-table-column prop="title" label="标题" min-width="220" show-overflow-tooltip />
        <el-table-column label="所属上级" min-width="220" show-overflow-tooltip>
          <template #default="{ row }">{{ row.parent || '—' }}</template>
        </el-table-column>
        <el-table-column prop="detail" label="包含内容" min-width="150" />
        <el-table-column prop="deleted_at" label="删除时间" width="170" />
        <el-table-column prop="deleted_by" label="删除人" width="110">
          <template #default="{ row }">{{ row.deleted_by || '—' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="170" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="restoreRecycle(row)">恢复</el-button>
            <el-button v-if="isAdmin" link type="danger" @click="purgeRecycle(row)">彻底删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">共 {{ recycleItems.length }} 条 · 彻底删除后不可恢复，建议先导出备份</div>
    </div>

    <!-- 追溯矩阵 -->
    <div v-else class="page-card">
      <div class="section-head">
        <div>
          <h4 class="section-title">追溯矩阵</h4>
          <p class="section-desc">需求 → 测试点 → 用例覆盖链路；需求行的勾选框表示该需求被对应迭代覆盖</p>
        </div>
        <div class="page-actions">
          <el-button size="small" @click="collapseAllTrace">收起全部</el-button>
          <el-button size="small" @click="expandAllTrace">展开全部</el-button>
          <el-button size="small" @click="loadTrace">刷新</el-button>
        </div>
      </div>
      <el-table :data="traceRows" stripe max-height="600" row-key="key">
        <el-table-column label="层级 / 编号" width="210">
          <template #default="{ row }">
            <div :style="{ paddingLeft: row.depth * 18 + 'px' }">
              <el-icon v-if="row.depth === 0" class="trace-toggle" @click="toggleTraceReq(row.reqId)">
                <ArrowRight v-if="traceCollapsed.has(row.reqId)" />
                <ArrowDown v-else />
              </el-icon>
              <el-tag size="small" :type="row.tagType">{{ row.type }}</el-tag>
              <span class="code">{{ row.code }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="title" label="标题" min-width="260" show-overflow-tooltip />
        <el-table-column prop="priority" label="优先级" width="90" align="center" />
        <el-table-column label="研发人员" width="100" align="center">
          <template #default="{ row }">{{ row.depth === 0 ? (row.developer || '—') : '' }}</template>
        </el-table-column>
        <el-table-column label="测试人员" width="100" align="center">
          <template #default="{ row }">{{ row.depth === 0 ? (row.tester || '—') : '' }}</template>
        </el-table-column>
        <el-table-column v-for="it in reqData.iterations" :key="it.id" :label="'覆盖 ' + it.version_no" width="112" align="center">
          <template #default="{ row }">
            <el-checkbox v-if="row.depth === 0" :model-value="!!reqItemOf(row)?.coverage?.[it.id]" disabled />
          </template>
        </el-table-column>
      </el-table>
      <div class="table-foot">按需求层级展开，未出现测试点的需求需补充设计；覆盖状态由版本转测的「测试范围」自动同步，不可手工修改</div>
    </div>

    <!-- 需求与测试点编辑（两段式） -->
    <el-dialog v-model="rpDlg" :title="rpForm.req_id || rpForm.point_id ? '编辑需求与测试点' : '新增需求与测试点'" width="960px">
      <el-form label-width="120px">
        <el-divider content-position="left">需求</el-divider>
        <el-row :gutter="12">
          <el-col :span="12"><el-form-item label="需求编号"><el-input v-model="rpForm.code" placeholder="保存后由系统自动生成" disabled /></el-form-item></el-col>
          <el-col :span="12">
            <el-form-item label="优先级" required>
              <el-select v-model="rpForm.priority" placeholder="请选择优先级" style="width: 100%" :disabled="rpReqReadonly">
                <el-option v-for="p in ['高', '中', '低']" :key="p" :label="p" :value="p" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="需求标题" required><el-input v-model="rpForm.title" :disabled="rpReqReadonly" /></el-form-item>
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="需求类型" required>
              <el-select v-model="rpForm.req_type" clearable placeholder="请选择" :disabled="rpReqReadonly" style="width: 100%">
                <el-option v-for="t in REQ_TYPES" :key="t" :label="t" :value="t" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="需求类别" required>
              <el-select v-model="rpForm.source" clearable placeholder="请选择" :disabled="rpReqReadonly" style="width: 100%">
                <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="体制类型" required>
              <el-select v-model="rpForm.system_type" clearable placeholder="请选择" :disabled="rpReqReadonly" style="width: 100%">
                <el-option v-for="s in REQ_SYSTEM_TYPES" :key="s" :label="s" :value="s" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="所属模块" required>
              <el-select v-model="rpForm.module" clearable placeholder="请选择" :disabled="rpReqReadonly" style="width: 100%">
                <el-option v-for="m in REQ_MODULES" :key="m" :label="m" :value="m" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="12">
          <el-col :span="12"><el-form-item label="研发人员"><el-input v-model="rpForm.developer" placeholder="研发负责人" :disabled="rpReqReadonly" /></el-form-item></el-col>
          <el-col :span="12"><el-form-item label="测试人员"><el-input v-model="rpForm.tester" placeholder="测试负责人" :disabled="rpReqReadonly" /></el-form-item></el-col>
        </el-row>
        <el-form-item label="需求描述"><el-input v-model="rpForm.description" type="textarea" :rows="4" :disabled="rpReqReadonly" /></el-form-item>
        <el-form-item label="验收标准"><el-input v-model="rpForm.acceptance" type="textarea" :rows="4" :disabled="rpReqReadonly" /></el-form-item>
        <el-divider content-position="left">测试点</el-divider>
        <el-row :gutter="12">
          <el-col :span="12"><el-form-item label="测试点编号"><el-input v-model="rpForm.point_code" placeholder="保存后由系统自动生成" disabled /></el-form-item></el-col>
          <el-col :span="12">
            <el-form-item label="测试方法">
              <el-select v-model="rpForm.design_method" clearable placeholder="请选择测试方法" style="width: 100%">
                <el-option v-for="m in DESIGN_METHODS" :key="m" :label="m" :value="m" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="测试点描述"><el-input v-model="rpForm.point_title" type="textarea" :rows="2" placeholder="留空则仅保存需求" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="rpDlg = false">取消</el-button>
        <el-button type="primary" @click="saveReqPoint">保存</el-button>
      </template>
    </el-dialog>

    <!-- 用例编辑 -->
    <el-dialog v-model="caseDlg" :title="caseForm.id ? '编辑用例' : '新增用例'" width="960px">
      <el-form label-width="120px">
        <el-row :gutter="12">
          <el-col :span="12"><el-form-item label="用例编号"><el-input v-model="caseForm.code" readonly placeholder="保存后由系统自动生成" /></el-form-item></el-col>
          <el-col :span="12">
            <el-form-item label="关联需求类别">
              <el-select v-model="caseForm.req_source" clearable placeholder="可不选，选择后筛选需求" style="width: 100%" @change="onCaseSourceChange">
                <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="关联需求">
              <el-select v-model="caseForm.requirement_id" filterable clearable placeholder="可不选" style="width: 100%">
                <el-option v-for="r in caseReqOptions" :key="r.id" :value="r.id" :label="r.title" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="关联测试点">
              <el-select v-model="caseForm.test_point_id" filterable clearable placeholder="可不选" style="width: 100%">
                <el-option v-for="p in casePointOptions" :key="p.id" :value="p.id" :label="p.title" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="用例标题" required><el-input v-model="caseForm.title" /></el-form-item>
        <el-form-item label="第三方用例编号">
          <el-input v-model="caseForm.ref_code" placeholder="可选，填 TC_AS_6_1_1 这类外部编号，便于测试报告自动匹配" />
          <div class="muted-tip" style="font-size:12px;color:#909399">上传第三方测试报告时，系统优先用此字段匹配；匹配不上再退化到用例标题。</div>
        </el-form-item>
        <el-row :gutter="12">
          <el-col :span="8">
            <el-form-item label="优先级" required>
              <el-select v-model="caseForm.priority" placeholder="请选择优先级" style="width: 100%">
                <el-option v-for="p in ['高', '中', '低']" :key="p" :label="p" :value="p" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="用例类型" required>
              <el-select v-model="caseForm.case_type" clearable placeholder="请选择" style="width: 100%">
                <el-option v-for="t in CASE_TYPES" :key="t" :label="t" :value="t" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="8">
            <el-form-item label="测试环境" required>
              <el-select v-model="caseForm.test_env" clearable placeholder="请选择" style="width: 100%">
                <el-option v-for="e in TEST_ENVS" :key="e" :label="e" :value="e" />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="前置条件"><el-input v-model="caseForm.precondition" type="textarea" :rows="3" /></el-form-item>
        <el-form-item label="步骤"><el-input v-model="caseForm.steps" type="textarea" :rows="6" /></el-form-item>
        <el-form-item label="预期结果"><el-input v-model="caseForm.expected" type="textarea" :rows="2" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="caseDlg = false">取消</el-button>
        <el-button type="primary" @click="saveCase">保存</el-button>
      </template>
    </el-dialog>

    <!-- 批量操作：删除 / 复制 / 修改 -->
    <el-dialog v-model="batchDlg"
               :title="batchTarget === 'req' ? `批量操作（已选 ${selectedReqIds.length} 条需求）` : `批量操作（已选 ${selectedCaseIds.length} 条用例）`"
               width="960px">
      <el-radio-group v-model="batchOp" style="margin-bottom: 16px">
        <el-radio-button value="update">批量修改</el-radio-button>
        <el-radio-button v-if="isAdmin" value="copy">批量复制</el-radio-button>
        <el-radio-button v-if="isAdmin" value="delete">批量删除</el-radio-button>
      </el-radio-group>

      <el-alert v-if="batchOp === 'delete'" type="warning" :closable="false" show-icon
                :title="batchTarget === 'req' ? '所选需求及其测试点将移入回收站，关联用例保留为孤用例' : '所选用例将移入回收站，执行记录与评审数据保留以便恢复'" />
      <el-alert v-else-if="batchOp === 'copy'" type="info" :closable="false" show-icon
                :title="batchTarget === 'req' ? '将复制所选需求（含其测试点与用例），副本编号由系统自动生成' : '将复制所选用例，副本编号由系统自动生成，评审状态重置为草稿'" />

      <template v-else>
        <p style="margin: 0 0 12px; font-size: 12px; color: #909399">勾选要修改的字段并填写新值，未勾选的字段保持不变；文本字段勾选后留空表示清空该字段</p>
        <!-- 需求批量修改 -->
        <el-form v-if="batchTarget === 'req'" label-width="130">
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.priority">优先级</el-checkbox></template>
            <el-select v-model="batchValues.priority" :disabled="!batchEnabled.priority" placeholder="请选择优先级" style="width: 100%">
              <el-option v-for="p in ['高', '中', '低']" :key="p" :label="p" :value="p" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.req_type">需求类型</el-checkbox></template>
            <el-select v-model="batchValues.req_type" :disabled="!batchEnabled.req_type" clearable placeholder="请选择" style="width: 100%">
              <el-option v-for="t in REQ_TYPES" :key="t" :label="t" :value="t" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.source">需求类别</el-checkbox></template>
            <el-select v-model="batchValues.source" :disabled="!batchEnabled.source" clearable placeholder="请选择" style="width: 100%">
              <el-option v-for="s in REQ_SOURCES" :key="s" :label="s" :value="s" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.system_type">体制类型</el-checkbox></template>
            <el-select v-model="batchValues.system_type" :disabled="!batchEnabled.system_type" clearable placeholder="请选择" style="width: 100%">
              <el-option v-for="s in REQ_SYSTEM_TYPES" :key="s" :label="s" :value="s" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.module">所属模块</el-checkbox></template>
            <el-select v-model="batchValues.module" :disabled="!batchEnabled.module" clearable placeholder="请选择" style="width: 100%">
              <el-option v-for="m in REQ_MODULES" :key="m" :label="m" :value="m" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.developer">研发人员</el-checkbox></template>
            <el-input v-model="batchValues.developer" :disabled="!batchEnabled.developer" placeholder="研发负责人" />
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.tester">测试人员</el-checkbox></template>
            <el-input v-model="batchValues.tester" :disabled="!batchEnabled.tester" placeholder="测试负责人" />
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.description">需求描述</el-checkbox></template>
            <el-input v-model="batchValues.description" :disabled="!batchEnabled.description" type="textarea" :rows="4" />
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.acceptance">验收标准</el-checkbox></template>
            <el-input v-model="batchValues.acceptance" :disabled="!batchEnabled.acceptance" type="textarea" :rows="4" />
          </el-form-item>
        </el-form>
        <!-- 用例批量修改 -->
        <el-form v-else label-width="130">
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.priority">优先级</el-checkbox></template>
            <el-select v-model="batchValues.priority" :disabled="!batchEnabled.priority" placeholder="请选择优先级" style="width: 100%">
              <el-option v-for="p in ['高', '中', '低']" :key="p" :label="p" :value="p" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.case_type">用例类型</el-checkbox></template>
            <el-select v-model="batchValues.case_type" :disabled="!batchEnabled.case_type" placeholder="请选择" style="width: 100%">
              <el-option v-for="t in CASE_TYPES" :key="t" :label="t" :value="t" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.test_env">测试环境</el-checkbox></template>
            <el-select v-model="batchValues.test_env" :disabled="!batchEnabled.test_env" placeholder="请选择" style="width: 100%">
              <el-option v-for="e in TEST_ENVS" :key="e" :label="e" :value="e" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.requirement_id">关联需求</el-checkbox></template>
            <el-select v-model="batchValues.requirement_id" :disabled="!batchEnabled.requirement_id" filterable clearable placeholder="留空表示解除关联" style="width: 100%">
              <el-option v-for="r in reqData.items" :key="r.id" :value="r.id" :label="r.title" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.test_point_id">关联测试点</el-checkbox></template>
            <el-select v-model="batchValues.test_point_id" :disabled="!batchEnabled.test_point_id" filterable clearable placeholder="留空表示解除关联" style="width: 100%">
              <el-option v-for="p in batchPointOptions" :key="p.id" :value="p.id" :label="p.title" />
            </el-select>
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.ref_code">第三方用例编号</el-checkbox></template>
            <el-input v-model="batchValues.ref_code" :disabled="!batchEnabled.ref_code" placeholder="TC_AS_6_1_1 这类外部编号" />
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.precondition">前置条件</el-checkbox></template>
            <el-input v-model="batchValues.precondition" :disabled="!batchEnabled.precondition" type="textarea" :rows="3" />
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.steps">步骤</el-checkbox></template>
            <el-input v-model="batchValues.steps" :disabled="!batchEnabled.steps" type="textarea" :rows="6" />
          </el-form-item>
          <el-form-item>
            <template #label><el-checkbox v-model="batchEnabled.expected">预期结果</el-checkbox></template>
            <el-input v-model="batchValues.expected" :disabled="!batchEnabled.expected" type="textarea" :rows="2" />
          </el-form-item>
        </el-form>
      </template>

      <template #footer>
        <el-button @click="batchDlg = false">取消</el-button>
        <el-button :type="batchOp === 'delete' ? 'danger' : 'primary'" @click="applyBatchOp">
          {{ batchOp === 'delete' ? '删除' : batchOp === 'copy' ? '复制' : '应用修改' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 提交评审 -->
    <el-dialog v-model="submitReviewDlg" title="提交评审" width="640px">
      <p class="muted" style="margin:0 0 12px">已选 {{ submitReviewTargets.length }} 条用例（草稿/不通过状态），提交后状态变为「待评审」</p>
      <el-form label-width="120px">
        <el-form-item label="评审人员" required>
          <el-select v-model="submitReviewForm.reviewer_ids" multiple collapse-tags collapse-tags-tooltip
                     placeholder="请选择评审人员（可多选）" style="width:100%">
            <el-option v-for="u in selectableUsers" :key="u.id" :label="u.display_name" :value="u.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="提交说明">
          <el-input v-model="submitReviewForm.remark" type="textarea" :rows="2" placeholder="可选" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="submitReviewDlg = false">取消</el-button>
        <el-button type="primary" @click="doSubmitReview">提交</el-button>
      </template>
    </el-dialog>

    <!-- 评审 -->
    <el-dialog v-model="reviewDlg" :title="`评审 · ${currentCase.title || ''}`" width="640px">
      <div class="reviewer-chips" style="margin-bottom:14px">
        <span v-for="r in (currentCase.reviewers || [])" :key="r.reviewer_id" class="r-chip"
              :class="r.decision === 'approved' ? 'done-ok' : r.decision === 'rejected' ? 'done-no' : 'wait'">
          {{ r.display_name }}{{ r.decision === 'approved' ? '✓' : r.decision === 'rejected' ? '✗' : '·待' }}
        </span>
      </div>
      <el-form label-width="120px">
        <el-form-item label="评审结论" required>
          <el-radio-group v-model="reviewForm.action">
            <el-radio value="approve">通过</el-radio>
            <el-radio value="reject">不通过</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="评审意见" required>
          <el-input v-model="reviewForm.remark" type="textarea" :rows="2" placeholder="请填写评审意见，不通过时需说明修改点" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="reviewDlg = false">取消</el-button>
        <el-button type="primary" @click="doReview">提交评审</el-button>
      </template>
    </el-dialog>

    <!-- 评审历史 -->
    <el-dialog v-model="historyDlg" :title="`评审历史 · ${currentCase.title || ''}`" width="600px">
      <div class="reviewer-chips" style="margin-bottom:14px">
        <span v-for="r in (currentCase.reviewers || [])" :key="r.reviewer_id" class="r-chip"
              :class="r.decision === 'approved' ? 'done-ok' : r.decision === 'rejected' ? 'done-no' : 'wait'">
          {{ r.display_name }}{{ r.decision === 'approved' ? '✓' : r.decision === 'rejected' ? '✗' : '·待' }}
        </span>
      </div>
      <div class="review-timeline">
        <div class="tl-item" v-for="log in reviewLogs" :key="log.id">
          <div class="dot" :class="log.action"></div>
          <div class="tl-body">
            <div class="tl-title"><span class="who">{{ log.operator_name }}</span> {{ reviewActionText(log.action) }}</div>
            <div class="tl-meta">{{ log.created_at }}</div>
            <div v-if="log.remark" class="tl-remark">{{ log.remark }}</div>
          </div>
        </div>
      </div>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowDown, ArrowRight } from '@element-plus/icons-vue'
import api from '../api'
import { downloadTemplate, saveBlob } from '../download'
import { filterReqPoints, reqFilterOptions, reqSourceOptions } from '../utils/reqFilters'
import { buildReqPointRows, buildTraceRows, toggleId, uniqueIds } from '../utils/expandRows'
import { userStore } from '../stores/user'

const props = defineProps({
  campaignId: { type: Number, default: 0 },
  writable: { type: Boolean, default: false },
  initialTab: { type: String, default: '' },
  initialCaseKeyword: { type: String, default: '' },
  // 携带用例 ID 时，加载完成后直接打开该用例的编辑框
  initialCaseId: { type: Number, default: 0 },
  // scoped=true 时，需求分析与用例库仅呈现任务下全部迭代测试范围的并集
  scoped: { type: Boolean, default: false },
  // fullLibrary=true 时，读取全库跨 campaign 数据（需求/测试点/用例/追溯）
  fullLibrary: { type: Boolean, default: false },
})

// 旧页签名（requirements / testpoints）统一映射到合并后的 reqpoints
function mapTab(t) {
  if (t === 'requirements' || t === 'testpoints') return 'reqpoints'
  return t || 'reqpoints'
}

const tab = ref(mapTab(props.initialTab))
const loading = ref(false)
const reqData = ref({ iterations: [], items: [] })
const points = ref([])
const reqPoints = ref([])
const cases = ref([])
const trace = ref([])

// 回收站：只列最上层被删对象；彻底删除/清空仅管理员可用
const isAdmin = computed(() => userStore.role === 'admin')
const recycleType = ref('requirement')
const recycleItems = ref([])
const recycleCounts = reactive({ requirement: 0, point: 0, case: 0 })

const reqTotal = computed(() => uniqueIds(filteredReqPoints.value, 'req_id').length)

// 需求分析筛选：全库与任务级统一在前端即时过滤，
// 顺序为 需求类别 → 体制类型 → 需求标题 → 优先级 → 需求类型 → 所属模块 → 研发人员 → 测试人员
const reqFilters = reactive({
  source: '', system_type: '', keyword: '', priority: '', req_type: '', module: '', developer: '', tester: '',
})
// 优先级 / 需求类型 / 所属模块的可选项随需求类别联动
const reqPriorityOptions = computed(() =>
  reqSourceOptions(reqPoints.value, 'req_priority', reqFilters.source))
const reqTypeOptions = computed(() =>
  reqSourceOptions(reqPoints.value, 'req_type', reqFilters.source))
const reqModuleOptions = computed(() =>
  reqSourceOptions(reqPoints.value, 'req_module', reqFilters.source))
const reqDeveloperOptions = computed(() => reqFilterOptions(reqPoints.value, 'developer'))
const reqTesterOptions = computed(() => reqFilterOptions(reqPoints.value, 'tester'))
const filteredReqPoints = computed(() => filterReqPoints(reqPoints.value, reqFilters))

// 需求类别变化后，清空在新类别下已不存在的优先级 / 需求类型 / 所属模块
function onReqSourceChange() {
  const options = {
    priority: reqPriorityOptions.value,
    req_type: reqTypeOptions.value,
    module: reqModuleOptions.value,
  }
  Object.entries(options).forEach(([key, values]) => {
    if (reqFilters[key] && !values.includes(reqFilters[key])) reqFilters[key] = ''
  })
}

// 需求分析展开/收起：默认全部收起，记录已展开的需求 ID
const reqExpanded = ref(new Set())
function toggleReqExpand(reqId) {
  reqExpanded.value = toggleId(reqExpanded.value, reqId)
}
function expandAllReqs() {
  reqExpanded.value = new Set(uniqueIds(filteredReqPoints.value, 'req_id'))
}
function collapseAllReqs() {
  reqExpanded.value = new Set()
}

// 收起时每个需求仅保留首行，并标注测试点数量；展开时展示该需求全部测试点行
const displayReqPoints = computed(() =>
  buildReqPointRows(filteredReqPoints.value, reqExpanded.value))
// 跨行合并按当前展示行重新计算，避免需求行合并错位
const displayReqSpans = computed(() => {
  const spans = {}
  displayReqPoints.value.forEach(r => { spans[r.req_id] = (spans[r.req_id] || 0) + 1 })
  return spans
})
function resetReqFilters() {
  Object.assign(reqFilters, {
    source: '', system_type: '', keyword: '', priority: '', req_type: '', module: '', developer: '', tester: '',
  })
  reqTableRef.value?.clearSelection()
}
watch(filteredReqPoints, () => reqTableRef.value?.clearSelection())

// 联表行对应的需求对象（覆盖勾选等操作需要 id / coverage）
function reqOf(row) {
  return reqData.value.items.find(r => r.id === row.req_id)
}

// 追溯矩阵需求行对应的需求对象
function reqItemOf(row) {
  return reqData.value.items.find(r => r.id === row.reqId)
}

// 需求侧列跨行合并：同一 req_id 仅首行渲染
const REQ_MERGE_COLS = new Set(['req_id', 'req_code', 'req_title', 'req_description', 'req_acceptance', 'req_type', 'req_source', 'system_type', 'req_module', 'developer', 'tester', 'req_priority', 'req_ops'])
function reqPointSpan({ row, column, rowIndex }) {
  // 选择列也随需求跨行合并：一个需求只出现一个勾选框，批量操作以需求为最小单位
  const p = column.type === 'selection' ? 'req_id' : (column.property || '')
  if (!REQ_MERGE_COLS.has(p)) return { rowspan: 1, colspan: 1 }
  const rows = displayReqPoints.value
  const isFirst = rowIndex === 0 || rows[rowIndex - 1].req_id !== row.req_id
  return isFirst ? { rowspan: displayReqSpans.value[row.req_id] || 1, colspan: 1 } : { rowspan: 0, colspan: 0 }
}

// 用例设计筛选顺序：需求/测试点/用例标题 → 优先级 → 用例类型 → 测试环境 → 评审状态
const caseFilters = reactive({
  keyword: '', priority: '', case_type: '', test_env: '', review_status: '', orphan: false,
})
// 用例类型 / 测试环境固定选项（与后端校验集合一致）
const CASE_TYPES = ['手动', '自动化']
const TEST_ENVS = ['内场', '外场']
const caseTypeOptions = computed(() => [...new Set([
  ...CASE_TYPES, ...cases.value.map(c => c.case_type).filter(Boolean),
])])
const caseEnvOptions = computed(() => [...new Set([
  ...TEST_ENVS, ...cases.value.map(c => c.test_env).filter(Boolean),
])])

let caseKeywordTimer = null
function onCaseKeywordInput() {
  clearTimeout(caseKeywordTimer)
  caseKeywordTimer = setTimeout(loadCases, 300)
}

// 追溯矩阵展开/收起：默认全部展开，记录被收起的需求 ID
const traceCollapsed = ref(new Set())
function toggleTraceReq(reqId) {
  traceCollapsed.value = toggleId(traceCollapsed.value, reqId)
}
function collapseAllTrace() {
  traceCollapsed.value = new Set(trace.value.map(r => r.id))
}
function expandAllTrace() {
  traceCollapsed.value = new Set()
}

const traceRows = computed(() => buildTraceRows(trace.value, traceCollapsed.value))

// ---------- 加载 ----------
async function loadRequirements() {
  if (props.fullLibrary) {
    const items = await api.get('/api/library/requirements')
    reqData.value = { iterations: [], items }
  } else if (props.campaignId) {
    reqData.value = await api.get(`/api/campaigns/${props.campaignId}/requirements`)
  }
}
async function loadPoints() {
  if (props.fullLibrary) {
    points.value = await api.get('/api/library/test-points')
  } else if (props.campaignId) {
    points.value = await api.get(`/api/campaigns/${props.campaignId}/test-points`)
  }
}
async function loadReqPoints() {
  if (props.fullLibrary) {
    // 一次加载全库数据，筛选在本地即时完成，保证下拉联动选项完整
    reqPoints.value = await api.get('/api/library/req-points')
  } else if (props.campaignId) {
    const rows = await api.get(`/api/campaigns/${props.campaignId}/req-points`,
      { params: props.scoped ? { scoped: 1 } : {} })
    reqPoints.value = rows
  }
}
async function loadCases() {
  if (props.fullLibrary) {
    const params = {}
    Object.entries(caseFilters).forEach(([k, v]) => { if (v) params[k] = v })
    cases.value = await api.get('/api/library/test-cases', { params })
  } else if (props.campaignId) {
    const params = {}
    Object.entries(caseFilters).forEach(([k, v]) => { if (v) params[k] = v })
    if (props.scoped) params.scoped = 1
    cases.value = await api.get(`/api/campaigns/${props.campaignId}/test-cases`, { params })
  } else return
  if (!autoOpenedCase && (props.initialCaseId || props.initialCaseKeyword)) {
    const hit = props.initialCaseId
      ? cases.value.find(c => c.id === props.initialCaseId)
      : cases.value.find(c => c.code === props.initialCaseKeyword)
    if (hit) { autoOpenedCase = true; openCase(hit) }
  }
}
let autoOpenedCase = false
// 页面已打开时再次从缺陷跟踪点击其他用例，重新定位并打开编辑框
watch(() => props.initialCaseId, (id) => {
  if (!id) return
  autoOpenedCase = false
  const hit = cases.value.find(c => c.id === id)
  if (hit) { autoOpenedCase = true; openCase(hit) }
})
async function loadTrace() {
  if (props.fullLibrary) {
    trace.value = await api.get('/api/library/trace')
  } else if (props.campaignId) {
    trace.value = await api.get(`/api/campaigns/${props.campaignId}/trace`)
  }
}
async function loadRecycle() {
  if (!props.campaignId) return
  const res = await api.get(`/api/campaigns/${props.campaignId}/recycle`,
    { params: { type: recycleType.value } })
  Object.assign(recycleCounts, res.counts || {})
  recycleItems.value = res.items || []
}

async function loadAll() {
  if (!props.campaignId && !props.fullLibrary) return
  loading.value = true
  try {
    await Promise.all([loadRequirements(), loadPoints(), loadReqPoints(), loadCases(), loadTrace(), loadSelectableUsers(), ...(props.campaignId ? [loadRecycle()] : [])])
  } finally { loading.value = false }
}

watch(() => props.campaignId, () => { tab.value = mapTab(props.initialTab); loadAll() }, { immediate: true })
watch(() => props.initialTab, v => { if (v) tab.value = mapTab(v) })

function onTabChange(name) {
  if (name === 'trace') loadTrace()
  if (name === 'cases') loadSelectableUsers()
  if (name === 'recycle') loadRecycle()
}

function resetCaseFilters() {
  Object.assign(caseFilters, {
    keyword: '', priority: '', case_type: '', test_env: '', review_status: '', orphan: false,
  })
  loadCases()
}

// 一键筛选孤用例（关联需求/测试点均已删除或从未关联）
function toggleOrphanCases() {
  caseFilters.orphan = !caseFilters.orphan
  loadCases()
}

// ---------- 需求与测试点（联表） ----------
// 测试方法固定选项（与后端校验集合一致）
const DESIGN_METHODS = ['等价类+边界值', '判定表+因果图', '正交试验法', '场景法', '错误推测', '探索性测试']
// 需求类型 / 所属模块固定选项（与后端校验集合一致）
const REQ_TYPES = ['功能', '性能']
const REQ_SOURCES = ['新增设计', '回归缺陷', '基线功能']
const REQ_SYSTEM_TYPES = ['移动通信', '物联网']
const REQ_MODULES = ['协议栈', '物理层', '平台']
const rpDlg = ref(false)
const rpReqReadonly = ref(false)
const rpForm = reactive({
  req_id: null, code: '', title: '', description: '', priority: '', req_type: '',
  source: '新增设计', system_type: '', module: '', developer: '', tester: '', acceptance: '',
  point_id: null, point_code: '', point_title: '', design_method: '',
})

function fillRpReq(row) {
  Object.assign(rpForm, {
    req_id: row.req_id, code: row.req_code || '', title: row.req_title || '',
    description: row.req_description || '', priority: row.req_priority || '',
    req_type: row.req_type || '', source: row.req_source || '', system_type: row.system_type || '', module: row.req_module || '',
    developer: row.developer || '', tester: row.tester || '', acceptance: row.req_acceptance || '',
  })
}

function openReqPoint(row = null, reqOnly = false) {
  rpReqReadonly.value = false
  if (row) {
    fillRpReq(row)
    // 收起状态下编辑需求不带出首行测试点，避免误改；展开后按行编辑对应测试点
    Object.assign(rpForm, {
      point_id: reqOnly ? null : row.point_id,
      point_code: reqOnly ? '' : (row.point_code || ''),
      point_title: reqOnly ? '' : (row.point_title || ''),
      design_method: reqOnly ? '' : (row.design_method || ''),
    })
  } else {
    Object.assign(rpForm, {
      req_id: null, code: '', title: '', description: '', priority: '', req_type: '',
      source: '新增设计', system_type: '', module: '', developer: '', tester: '', acceptance: '',
      point_id: null, point_code: '', point_title: '', design_method: '',
    })
  }
  rpDlg.value = true
}

// 为已有需求新增测试点：需求段只读预填，测试点段空白
function openAddPoint(row) {
  rpReqReadonly.value = true
  fillRpReq(row)
  Object.assign(rpForm, { point_id: null, point_code: '', point_title: '', design_method: '' })
  rpDlg.value = true
}

async function reloadReqPoints() {
  await Promise.all([loadReqPoints(), loadRequirements(), loadPoints(), loadTrace()])
}

async function saveReqPoint() {
  if (!rpForm.title.trim()) return ElMessage.warning('请填写需求标题')
  if (!rpForm.priority) return ElMessage.warning('请选择需求优先级')
  // 新增需求时：需求类型 / 需求类别 / 体制类型 / 所属模块均为必填（编辑时保留历史数据不受影响）
  if (!rpForm.req_id) {
    if (!rpForm.req_type) return ElMessage.warning('请选择需求类型')
    if (!rpForm.source) return ElMessage.warning('请选择需求类别')
    if (!rpForm.system_type) return ElMessage.warning('请选择体制类型')
    if (!rpForm.module) return ElMessage.warning('请选择所属模块')
  }
  // 需求：有 id 则更新，否则新建（新建后拿返回 id 用于挂测试点；编号由后端自动生成）
  let reqId = rpForm.req_id
  const reqBody = {
    title: rpForm.title, description: rpForm.description,
    priority: rpForm.priority, req_type: rpForm.req_type, source: rpForm.source,
    system_type: rpForm.system_type,
    module: rpForm.module,
    developer: rpForm.developer, tester: rpForm.tester, acceptance: rpForm.acceptance,
  }
  if (reqId) {
    if (!rpReqReadonly.value) await api.put(`/api/campaigns/${props.campaignId}/requirements/${reqId}`, reqBody)
  } else {
    const res = await api.post(`/api/campaigns/${props.campaignId}/requirements`, reqBody)
    reqId = res.id
  }
  // 测试点：有 id 则更新；无 id 且填了描述则新建；描述为空则仅保存需求
  const ptBody = {
    requirement_id: reqId, title: rpForm.point_title,
    design_method: rpForm.design_method,
  }
  if (rpForm.point_id) await api.put(`/api/campaigns/${props.campaignId}/test-points/${rpForm.point_id}`, ptBody)
  else if (rpForm.point_title.trim()) await api.post(`/api/campaigns/${props.campaignId}/test-points`, ptBody)
  ElMessage.success('已保存')
  rpDlg.value = false
  await reloadReqPoints()
}

async function delRequirement(row) {
  await api.delete(`/api/campaigns/${props.campaignId}/requirements/${row.req_id}`)
  ElMessage.success('需求及其测试点已移入回收站，关联用例已保留为孤用例')
  await Promise.all([loadReqPoints(), loadRequirements(), loadPoints(), loadCases(), loadTrace()])
}

// 需求下是否只剩当前测试点（决定删除测试点后需求是否一并删除）
function isLastPointOfReq(row) {
  return reqPoints.value.filter(r => r.req_id === row.req_id && r.point_id).length <= 1
}

async function delPoint(row) {
  const res = await api.delete(`/api/campaigns/${props.campaignId}/test-points/${row.point_id}`)
  const reqDeleted = !!res?.recycled?.requirements
  ElMessage.success(reqDeleted
    ? '测试点已移入回收站；该需求下已无其他测试点，需求一并移入回收站，关联用例保留为孤用例'
    : '测试点已移入回收站，关联用例已保留为孤用例')
  await Promise.all([loadReqPoints(), loadPoints(), loadRequirements(), loadCases(), loadTrace()])
}

// ---------- 需求批量操作（批量的最小单位是需求，勾选行按 req_id 去重） ----------
const reqTableRef = ref(null)
const selectedReqRows = ref([])
function onReqSelect(rows) { selectedReqRows.value = rows }
const selectedReqIds = computed(() => [...new Set(selectedReqRows.value.map(r => r.req_id))])

async function reloadAll() {
  await Promise.all([loadReqPoints(), loadRequirements(), loadPoints(), loadCases(), loadTrace()])
}

// ---------- 批量操作（删除 / 复制 / 修改，需求与用例共用入口） ----------
const batchDlg = ref(false)
const batchTarget = ref('req')   // req / case
const batchOp = ref('update')    // update / copy / delete
const batchEnabled = reactive({})
const batchValues = reactive({})

// 标题类字段（需求标题/测试点标题/用例标题）不允许批量修改，避免多条记录重名
const REQ_BATCH_FIELDS = ['priority', 'req_type', 'source', 'system_type', 'module',
                          'developer', 'tester', 'description', 'acceptance']
const CASE_BATCH_FIELDS = ['ref_code', 'requirement_id', 'test_point_id',
                           'priority', 'case_type', 'test_env',
                           'precondition', 'steps', 'expected']

function openBatchOp(target) {
  batchTarget.value = target
  batchOp.value = 'update'
  for (const k of [...REQ_BATCH_FIELDS, ...CASE_BATCH_FIELDS]) {
    batchEnabled[k] = false
    batchValues[k] = k.endsWith('_id') ? null : ''
  }
  batchDlg.value = true
}

// 用例批量修改时，关联测试点按所选需求过滤
const batchPointOptions = computed(() => {
  if (!batchValues.requirement_id) return points.value
  return points.value.filter(p => p.requirement_id === batchValues.requirement_id)
})
watch(() => batchValues.requirement_id, (rid) => {
  if (!rid || !batchValues.test_point_id) return
  const p = points.value.find(x => x.id === batchValues.test_point_id)
  if (!p || p.requirement_id !== rid) batchValues.test_point_id = null
})

async function applyBatchOp() {
  const isReq = batchTarget.value === 'req'
  const ids = isReq ? selectedReqIds.value : selectedCaseIds.value
  if (!ids.length) return
  const base = `/api/campaigns/${props.campaignId}/${isReq ? 'requirements' : 'test-cases'}`
  if (batchOp.value === 'delete') {
    const res = await api.post(`${base}/batch-delete`, { ids })
    ElMessage.success(isReq ? `已移入回收站 ${res.deleted} 条需求` : `已移入回收站 ${res.deleted} 条用例`)
  } else if (batchOp.value === 'copy') {
    const res = await api.post(`${base}/batch-copy`, { ids })
    ElMessage.success(isReq
      ? `已复制：需求 ${res.requirements} 条、测试点 ${res.points} 个、用例 ${res.cases} 条`
      : `已复制 ${res.created} 条用例`)
  } else {
    const fields = {}
    for (const k of (isReq ? REQ_BATCH_FIELDS : CASE_BATCH_FIELDS)) {
      if (batchEnabled[k]) fields[k] = batchValues[k] ?? (k.endsWith('_id') ? null : '')
    }
    if (!Object.keys(fields).length) return ElMessage.warning('请至少勾选一个要修改的字段')
    const res = await api.post(`${base}/batch-update`, { ids, fields })
    if (res.errors && res.errors.length) {
      ElMessage.warning(`已修改 ${res.updated} 条，${res.errors.length} 条失败：${res.errors[0]}${res.errors.length > 1 ? ' 等' : ''}`)
    } else {
      ElMessage.success(`已批量修改 ${res.updated} 条`)
    }
  }
  batchDlg.value = false
  ;(isReq ? reqTableRef : caseTableRef).value?.clearSelection()
  await reloadAll()
}

// ---------- 用例 ----------
const caseDlg = ref(false)
const caseForm = reactive({ id: null, code: '', title: '', ref_code: '', req_source: '', requirement_id: null, test_point_id: null, priority: '', case_type: '', test_env: '', precondition: '', steps: '', expected: '' })

// 关联需求类别：选中后关联需求下拉自动筛选该分类下的需求
const caseReqOptions = computed(() => {
  if (!caseForm.req_source) return reqData.value.items
  return reqData.value.items.filter(
    r => (r.req_source ?? r.source ?? '') === caseForm.req_source)
})
function onCaseSourceChange() {
  if (!caseForm.requirement_id) return
  const still = caseReqOptions.value.some(r => r.id === caseForm.requirement_id)
  if (!still) {
    caseForm.requirement_id = null
    caseForm.test_point_id = null
  }
}

// 关联需求选中后，关联测试点仅展示该需求下的测试点
const casePointOptions = computed(() => {
  if (!caseForm.requirement_id) return points.value
  return points.value.filter(p => p.requirement_id === caseForm.requirement_id)
})
// 切换需求后，若已选测试点不属于新需求则自动清空
watch(() => caseForm.requirement_id, (rid) => {
  if (!rid || !caseForm.test_point_id) return
  const p = points.value.find(x => x.id === caseForm.test_point_id)
  if (!p || p.requirement_id !== rid) caseForm.test_point_id = null
})

const selectedCaseIds = ref([])
function onCaseSelect(rows) { selectedCaseIds.value = rows.map(r => r.id) }

const selectableUsers = ref([])
async function loadSelectableUsers() {
  try { selectableUsers.value = await api.get('/api/users/selectable') } catch { selectableUsers.value = [] }
}

function reviewStatusType(s) { return { draft: 'info', reviewing: 'warning', approved: 'success', rejected: 'danger' }[s] || 'info' }
function reviewStatusText(s) { return { draft: '草稿', reviewing: '待评审', approved: '通过', rejected: '不通过' }[s] || '草稿' }
function reviewActionText(a) { return { submit: '提交评审', approve: '评审通过', reject: '评审不通过' }[a] || a }

// 当前用户是否是该用例的待评审人
function canReviewCase(row) {
  if (row.review_status !== 'reviewing') return false
  return (row.reviewers || []).some(r => r.reviewer_id === userStore.id && r.decision === 'pending')
}

// 提交评审
const submitReviewDlg = ref(false)
const submitReviewTargets = ref([])
const submitReviewForm = reactive({ reviewer_ids: [], remark: '' })

function openSubmitReview() {
  const targets = cases.value.filter(c => selectedCaseIds.value.includes(c.id) &&
    (c.review_status === 'draft' || c.review_status === 'rejected'))
  if (!targets.length) return ElMessage.warning('所选草稿/不通过状态的用例为空')
  submitReviewTargets.value = targets
  submitReviewForm.reviewer_ids = []
  submitReviewForm.remark = ''
  submitReviewDlg.value = true
}
function openSubmitReviewOne(row) {
  submitReviewTargets.value = [row]
  submitReviewForm.reviewer_ids = []
  submitReviewForm.remark = ''
  submitReviewDlg.value = true
}
async function doSubmitReview() {
  if (!submitReviewForm.reviewer_ids.length) return ElMessage.warning('请至少选择一名评审人')
  await api.post(`/api/campaigns/${props.campaignId}/test-cases/submit-review`, {
    case_ids: submitReviewTargets.value.map(c => c.id),
    reviewer_ids: submitReviewForm.reviewer_ids,
    remark: submitReviewForm.remark,
  })
  ElMessage.success('已提交评审')
  submitReviewDlg.value = false
  selectedCaseIds.value = []
  loadCases()
}

// 评审
const reviewDlg = ref(false)
const currentCase = ref({})
const reviewForm = reactive({ action: 'approve', remark: '' })

function openReview(row) {
  currentCase.value = row
  reviewForm.action = 'approve'
  reviewForm.remark = ''
  reviewDlg.value = true
}
async function doReview() {
  if (!reviewForm.remark.trim()) return ElMessage.warning('请填写评审意见')
  await api.post(`/api/campaigns/${props.campaignId}/test-cases/${currentCase.value.id}/review`, {
    action: reviewForm.action, remark: reviewForm.remark,
  })
  ElMessage.success(reviewForm.action === 'approve' ? '已通过' : '已标记不通过')
  reviewDlg.value = false
  loadCases()
}

// 评审历史
const historyDlg = ref(false)
const reviewLogs = ref([])
async function openReviewHistory(row) {
  currentCase.value = row
  reviewLogs.value = await api.get(`/api/campaigns/${props.campaignId}/test-cases/${row.id}/review-logs`)
  historyDlg.value = true
}

function openCase(row = null) {
  const req = row
    ? reqData.value.items.find(r => r.id === (row.requirement_id ?? null))
    : null
  Object.assign(caseForm, row
    ? { id: row.id, code: row.code, title: row.title, ref_code: row.ref_code || '', req_source: req ? (req.req_source ?? req.source ?? '') : '', requirement_id: row.requirement_id ?? null, test_point_id: row.test_point_id ?? null, priority: row.priority, case_type: row.case_type, test_env: row.test_env || '', precondition: row.precondition, steps: row.steps, expected: row.expected }
    : { id: null, code: '', title: '', ref_code: '', req_source: '', requirement_id: null, test_point_id: null, priority: '', case_type: '', test_env: '', precondition: '', steps: '', expected: '' })
  caseDlg.value = true
}

async function saveCase() {
  if (!caseForm.title.trim()) return ElMessage.warning('请填写用例标题')
  if (!caseForm.priority) return ElMessage.warning('请选择优先级')
  if (!caseForm.case_type) return ElMessage.warning('请选择用例类型')
  if (!caseForm.test_env) return ElMessage.warning('请选择测试环境')
  const { id, req_source: _reqSource, ...body } = caseForm
  if (id) await api.put(`/api/campaigns/${props.campaignId}/test-cases/${id}`, body)
  else await api.post(`/api/campaigns/${props.campaignId}/test-cases`, body)
  ElMessage.success('用例已保存')
  caseDlg.value = false
  await Promise.all([loadCases(), loadPoints(), loadRequirements(), loadTrace()])
}

async function delCase(row) {
  await api.delete(`/api/campaigns/${props.campaignId}/test-cases/${row.id}`)
  ElMessage.success('用例已移入回收站')
  await Promise.all([loadCases(), loadPoints(), loadRequirements(), loadTrace()])
}

// ---------- 回收站 ----------
async function restoreRecycle(row) {
  await api.post(`/api/campaigns/${props.campaignId}/recycle/restore`,
    { type: recycleType.value, ids: [row.id] })
  ElMessage.success('已恢复')
  await loadRecycle()
  await reloadAll()
}

async function purgeRecycle(row) {
  try {
    await ElMessageBox.confirm(
      `将彻底删除「${row.code || row.title}」，删除后不可恢复，是否继续？`,
      '彻底删除', { type: 'warning', confirmButtonText: '彻底删除' })
  } catch { return }
  const res = await api.post(`/api/campaigns/${props.campaignId}/recycle/purge`,
    { type: recycleType.value, ids: [row.id] })
  if (res.blocked && res.blocked.length) {
    ElMessage.warning(
      `「${res.blocked[0].code || res.blocked[0].title}」存在 ${res.blocked[0].executions} 条执行记录，已阻止彻底删除`)
  } else {
    ElMessage.success('已彻底删除')
  }
  await loadRecycle()
}

async function emptyRecycle() {
  try {
    await ElMessageBox.confirm(
      '将彻底清空当前类型的回收站，删除后不可恢复，是否继续？',
      '清空回收站', { type: 'warning', confirmButtonText: '清空' })
  } catch { return }
  const res = await api.post(`/api/campaigns/${props.campaignId}/recycle/empty`,
    { type: recycleType.value })
  if (res.blocked && res.blocked.length) {
    ElMessage.warning(
      `已彻底删除 ${res.purged} 条；${res.blocked.length} 条因存在执行记录被跳过`)
  } else {
    ElMessage.success(`已彻底删除 ${res.purged} 条`)
  }
  await loadRecycle()
}

// ---------- 用例批量操作 ----------
const caseTableRef = ref(null)

// ---------- 导出（数据内容，列序与导入模板一致，可直接回导） ----------
const EXPORT_NAMES = { 'req-points': '需求与测试点.xlsx', 'test-cases': '用例设计.xlsx' }

async function exportData(kind) {
  // 测试资产总库（campaignId=0 或空）走全库导出，不依赖任务
  const url = props.campaignId
    ? `/api/campaigns/${props.campaignId}/${kind}/export`
    : `/api/library/${kind}/export`
  const res = await api.get(url, { responseType: 'blob' })
  saveBlob(res.data, EXPORT_NAMES[kind] || `${kind}.xlsx`)
}

// ---------- 导入 ----------
async function importFile(kind, file) {
  const fd = new FormData()
  fd.append('file', file.raw)
  loading.value = true
  try {
    const res = await api.post(`/api/campaigns/${props.campaignId}/import/${kind}`, fd)
    if (kind === 'req-points') {
      ElMessage.success(`导入完成：需求新增 ${res.req_created}、更新 ${res.req_updated}；测试点新增 ${res.point_created}、更新 ${res.point_updated}；跳过 ${res.skipped}`)
    } else {
      ElMessage.success(`导入完成：新增 ${res.created}，更新 ${res.updated}，跳过 ${res.skipped}`)
    }
    if (res.errors?.length) ElMessage.warning(res.errors.join('；'))
    await Promise.all([loadReqPoints(), loadRequirements(), loadPoints(), loadCases(), loadTrace()])
  } finally { loading.value = false }
}

defineExpose({ reload: loadAll })
</script>

<style scoped>
.code { margin-left: 6px; font-size: 12px; color: #606266; }
.trace-toggle, .req-toggle { cursor: pointer; margin-right: 4px; vertical-align: -2px; color: #909399; }
.trace-toggle:hover, .req-toggle:hover { color: #409eff; }
.hint { color: #909399; font-size: 12px; }
.muted { color: #909399; font-size: 12px; }
.reviewer-chips { display: flex; flex-wrap: wrap; gap: 4px; }
.r-chip { font-size: 12px; padding: 1px 8px; border-radius: 10px; line-height: 20px; border: 1px solid #dcdfe6; color: #606266; }
.r-chip.done-ok { background: #f0f9eb; color: #67c23a; border-color: #c2e7b0; }
.r-chip.done-no { background: #fef0f0; color: #f56c6c; border-color: #fbc4c4; }
.r-chip.wait { background: #f4f4f5; color: #909399; }
.review-timeline { padding-left: 6px; }
.tl-item { display: flex; gap: 10px; padding-bottom: 14px; position: relative; }
.tl-item:not(:last-child)::before { content: ""; position: absolute; left: 7px; top: 18px; bottom: 0; width: 2px; background: #ebeef5; }
.dot { width: 16px; height: 16px; border-radius: 50%; flex: none; margin-top: 2px; border: 2px solid #fff; box-shadow: 0 0 0 1px #dcdfe6; }
.dot.submit { background: #909399; }
.dot.approve { background: #67c23a; }
.dot.reject { background: #f56c6c; }
.tl-body { flex: 1; }
.tl-title { font-size: 13px; }
.tl-title .who { font-weight: 600; }
.tl-meta { color: #909399; font-size: 12px; margin-top: 2px; }
.tl-remark { background: #f7f8fa; border-radius: 4px; padding: 6px 10px; font-size: 13px; color: #606266; margin-top: 6px; }
</style>
