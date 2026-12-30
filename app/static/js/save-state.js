/* 全站保存状态（v17.11.1.0）
 *
 * 背景：以前“算不算已保存”由每个页面各写一套：行内自动保存改自己的 dataset.dirty，
 * 方案页写 defaultValue，长表单草稿又存本机 localStorage，离页守卫再自己拿
 * “当前值 vs 页面初始值”猜一遍。结果就是自动保存成功了仍然弹“还有内容没保存”，
 * 而真正漏存的下拉、勾选又完全不拦。
 *
 * 现在只留一套：
 *   · 任何保存（入库或存本机）成功 → BosSave.markSaved(root, {where})
 *   · 输入变化 → BosSave.markDirty(el)
 *   · 请求发出 → markSaving，失败 → markError
 *   · 离页守卫只读这里的字段基线与单元状态，不再自己猜
 */
(function () {
    'use strict';
    if (window.BosSave) { return; }

    var SKIP_TYPES = {hidden: 1, submit: 1, button: 1, reset: 1, file: 1, search: 1, color: 1, range: 1};
    var FIELD_LABELS = {
        dev_plan: '实现方案', change_scope: '变更范围', self_test_points: '开发自测点',
        qa_test_points: '测试要点', acceptance: '验收标准', note: '备注',
        test_plan_note: '测试方案正文', close_reason: '结项说明', description: '描述',
        remark: '备注', title: '标题', name: '名称', reproduce_steps: '复现步骤',
        expected_result: '期望结果', actual_result: '实际结果', transfer_reason: '转派原因'
    };
    var UNIT_STATE = 'saveState';   // dirty | saving | saved | error
    var leaveTimer = 0;

    function unitOf(root) {
        if (!root || !root.closest) { return null; }
        return root.closest('[data-save-unit]') || root.closest('form') || null;
    }

    function setState(unit, state) {
        if (!unit || !unit.dataset) { return; }
        if (state === 'dirty' && unit.dataset[UNIT_STATE] === 'saving') { return; }
        unit.dataset[UNIT_STATE] = state;
    }

    function isGuardable(el) {
        if (!el || !el.tagName) { return false; }
        if (el.disabled || el.readOnly) { return false; }
        if (el.dataset && el.dataset.dirtyIgnore === '1') { return false; }
        if (el.closest && el.closest('[data-dirty-ignore="1"]')) { return false; }
        var tag = el.tagName.toUpperCase();
        if (tag === 'SELECT' || tag === 'INPUT') {
            var t = (el.type || 'text').toLowerCase();
            if (SKIP_TYPES[t]) { return false; }
        }
        // 下拉/勾选/单选只在“会提交的单元”里算：筛选表单是 GET，改了就走，不该被拦。
        if (tag === 'SELECT' || (tag === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio'))) {
            if (!el.closest('[data-save-unit]')) {
                var form = el.closest('form');
                if (!form || (form.getAttribute('method') || 'get').toLowerCase() !== 'post') { return false; }
            }
        }
        if (tag !== 'SELECT' && tag !== 'INPUT' && tag !== 'TEXTAREA' && !el.isContentEditable) { return false; }
        return true;
    }

    function baselineOf(el) {
        if (el.isContentEditable) {
            return el.dataset.savedValue !== undefined ? el.dataset.savedValue
                : (el.dataset.initialText !== undefined ? el.dataset.initialText : '');
        }
        if (el.type === 'checkbox' || el.type === 'radio') {
            return el.dataset.savedChecked !== undefined ? el.dataset.savedChecked === '1' : !!el.defaultChecked;
        }
        if (el.tagName.toUpperCase() === 'SELECT') {
            if (el.dataset.savedValue !== undefined) { return el.dataset.savedValue; }
            // select 没有 defaultValue：以“初始被 selected 的选项”为基线
            var opt = null;
            for (var i = 0; i < el.options.length; i++) {
                if (el.options[i].defaultSelected) { opt = el.options[i]; break; }
            }
            if (!opt && el.options.length) { opt = el.options[0]; }
            return opt ? opt.value : '';
        }
        return el.dataset.savedValue !== undefined ? el.dataset.savedValue : el.defaultValue;
    }

    function valueOf(el) {
        if (el.isContentEditable) { return (el.innerText || '').replace(/\s+$/, ''); }
        if (el.type === 'checkbox' || el.type === 'radio') { return !!el.checked; }
        return el.value;
    }

    function isDirty(el) {
        if (!isGuardable(el)) { return false; }
        // 只认“用户真的动过”的字段：页面加载后由脚本预填的下拉、隐藏页签里的默认值
        // 不算未保存内容，否则一进页面就报“还有 3 处没保存”。
        var unit = unitOf(el);
        var touched = el.dataset.touched === '1' || (unit && unit.dataset && /dirty|saving|error/.test(unit.dataset.saveState || ''));
        if (!touched) { return false; }
        var now = valueOf(el), base = baselineOf(el);
        if (el.type === 'checkbox' || el.type === 'radio' || el.isContentEditable) {
            return String(now) !== String(base);
        }
        if (el.tagName.toUpperCase() === 'SELECT') {
            return String(now) !== String(base) && (String(now).trim() !== '' || String(base).trim() !== '');
        }
        // 文本：空值不算“写了没保存”，避免只点了一下、清空搜索框也弹窗
        if (!String(now).trim()) { return false; }
        return String(now) !== String(base);
    }

    /* v17.11.4.8：枚举口径修正。
       以前一律 root.querySelectorAll，遇到两类入参就数不到字段：
       ① 空 <form> + form="xxx" 外挂在表单外的字段（需求工单的方案表单就是这种，
          form.elements 有 10 个，querySelectorAll 只有 0 个）→ 保存成功也清不掉基线；
       ② 单个控件入参（WBS 的 markSaved(sel)/markSaved(el)）→ 同样 0 个。
       现在按入参类型分别枚举，语义仍是“这个范围内的可守卫字段”。 */
    function allFields(root) {
        var out = [];
        if (!root) { root = document; }
        // ① 单个控件
        if (root.tagName && (root.tagName === 'INPUT' || root.tagName === 'TEXTAREA' ||
                root.tagName === 'SELECT' || root.isContentEditable)) {
            if (isGuardable(root)) { out.push(root); }
            return out;
        }
        // ② 表单：必须用 form.elements，才能带上 form="xxx" 关联在表单外的控件
        if (root.tagName === 'FORM' && root.elements) {
            Array.prototype.forEach.call(root.elements, function (el) {
                if (el.name || el.isContentEditable) { if (isGuardable(el)) { out.push(el); } }
            });
            return out;
        }
        var scope = root.querySelectorAll ? root : document;
        scope.querySelectorAll('input, textarea, select, [contenteditable="true"]').forEach(function (el) {
            if (isGuardable(el)) { out.push(el); }
        });
        return out;
    }

    function labelOf(el) {
        var key = String(el.name || '').replace(/\[.*$/, '');
        if (FIELD_LABELS[key]) { return FIELD_LABELS[key]; }
        var lab = el.closest('label');
        if (!lab) {
            var prev = el.previousElementSibling;
            while (prev && !lab) {
                if (prev.tagName === 'LABEL') { lab = prev; }
                prev = prev.previousElementSibling;
            }
        }
        if (!lab) {
            var box = el.closest('.dc-sec, .form-row, .field, .do-field, .qt-field');
            lab = box && box.querySelector('label, .dc-lbl, .do-label');
        }
        var t = (lab ? lab.textContent : '') || el.getAttribute('aria-label') ||
                el.getAttribute('placeholder') || el.name || '';
        return String(t).replace(/\s+/g, ' ').trim().slice(0, 18);
    }

    function hhmm(ts) {
        var d = ts ? new Date(ts) : new Date();
        return ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
    }

    var TEXT = {
        dirty: function () { return '待保存…'; },
        saving: function () { return '保存中…'; },
        saved: function (o) {
            o = o || {};
            var tail = o.label ? ' · ' + o.label : '';
            return '已保存 ' + (o.time || hhmm()) + tail;
        },
        local: function (o) {
            o = o || {};
            return '已存本机 ' + (o.time || hhmm()) + '（未入库）';
        },
        error: function (o) {
            o = o || {};
            return (o.msg || '保存失败') + '，点此重试';
        }
    };

    function markSaved(root, opts) {
        if (!root) { return; }
        opts = opts || {};
        var fields = allFields(root);
        fields.forEach(function (el) {
            delete el.dataset.touched;
            if (el.isContentEditable) {
                el.dataset.savedValue = el.innerText || '';
            } else if (el.type === 'checkbox' || el.type === 'radio') {
                el.dataset.savedChecked = el.checked ? '1' : '0';
            } else {
                el.dataset.savedValue = el.value;
            }
        });
        var unit = unitOf(root);
        setState(unit, 'saved');
        if (unit) {
            unit.dataset.savedWhere = opts.where || 'server';
            unit.dataset.savedAt = opts.time || hhmm();
        }
        // 兼容老调用：有些地方仍用 window.dsMarkSaved 包一层
        return fields.length;
    }

    function markDirty(target) {
        if (!target) { return; }
        var el = target;
        var unit = unitOf(el);
        setState(unit, 'dirty');
        if (unit) { delete unit.dataset.savedWhere; }
    }

    function markSaving(root) {
        var unit = unitOf(root || document.body);
        if (unit) { unit.dataset.saveState = 'saving'; }
    }

    function markError(root, msg) {
        var unit = unitOf(root || document.body);
        if (unit) {
            unit.dataset.saveState = 'error';
            unit.dataset.saveError = String(msg || '');
        }
    }

    function dirtyFields() {
        var out = [];
        allFields(document).forEach(function (el) {
            if (isDirty(el)) { out.push(el); }
        });
        return out;
    }

    function unitsIn(state) {
        var out = [];
        document.querySelectorAll('[data-save-unit], form').forEach(function (u) {
            if (u.dataset && u.dataset[UNIT_STATE] === state) { out.push(u); }
        });
        return out;
    }

    function tipOf(lost) {
        var failed = unitsIn('error').length;
        var names = lost.slice(0, 3).map(labelOf).filter(Boolean);
        var head = '这一页还有 ' + lost.length + ' 处没保存';
        if (names.length) {
            head += '（' + names.join('、') + (lost.length > names.length ? ' 等' : '') + '）';
        }
        if (failed) { head += '，其中 ' + failed + ' 处保存失败'; }
        return head + '，离开就没了。\n\n确定离开吗？点“取消”留在这里。';
    }

    function whenIdle(limit) {
        var deadline = Date.now() + (limit || 400);
        return new Promise(function (resolve) {
            (function tick() {
                if (!unitsIn('saving').length || Date.now() >= deadline) { resolve(); return; }
                setTimeout(tick, 40);
            })();
        });
    }

    function install() {
        if (window.__bosSaveInstalled) { return; }
        window.__bosSaveInstalled = true;

        // 记录 contenteditable 初始内容，作为“页面打开时的基线”
        document.querySelectorAll('[contenteditable="true"]').forEach(function (el) {
            if (el.dataset.initialText === undefined) { el.dataset.initialText = el.innerText || ''; }
        });

        // 站内跳转（切 tab、点链接、面包屑、左侧导航）前判一次
        document.addEventListener('click', function (e) {
            if (e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey) { return; }
            var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
            if (!a) { return; }
            if (a.__bosBypassOnce) { a.__bosBypassOnce = false; return; }
            if (a.target && a.target !== '_self') { return; }
            if (a.hasAttribute('download') || a.dataset.dirtyGuard === 'off') { return; }
            var href = a.getAttribute('href') || '';
            if (!href || href.charAt(0) === '#' || href.indexOf('javascript:') === 0 ||
                href.indexOf('mailto:') === 0 || href.indexOf('tel:') === 0) { return; }
            var abs;
            try { abs = new URL(a.href, location.href); } catch (err) { return; }
            if (abs.origin !== location.origin) { return; }
            if (abs.pathname === location.pathname && abs.search === location.search) { return; }

            // 正在保存：先等它落地（最多 400ms），再按结果决定
            if (unitsIn('saving').length) {
                e.preventDefault();
                e.stopPropagation();
                whenIdle(400).then(function () {
                    var still = dirtyFields();
                    if (!still.length) { a.__bosBypassOnce = true; a.click(); return; }
                    BosDialog.confirm(tipOf(still)).then(function (ok) {
                        if (!ok) { return; }
                        a.__bosBypassOnce = true;
                        a.click();
                    });
                });
                return;
            }

            var lost = dirtyFields();
            if (!lost.length) { return; }
            /* v17.11.4.8：必须先同步拦住默认行为，再弹确认。
               以前在 async 函数里 await 完之后才 preventDefault，事件早冒泡到 spa-nav 的点击处理，
               页面在用户点「取消」之前就已经换走了 —— 取消也回不来，看起来像“守卫失效”。
               现在：同步拦截 → 确认 → 确认后才重新触发该链接（__bosBypassOnce 让守卫放行）。 */
            e.preventDefault();
            e.stopPropagation();
            BosDialog.confirm(tipOf(lost)).then(function (ok) {
                if (!ok) { return; }
                a.__bosBypassOnce = true;
                a.click();
            });
        }, true);

        // 关闭标签、刷新、前进后退：浏览器原生提示（正在保存的交给请求自己写完，不打断）
        window.addEventListener('beforeunload', function (e) {
            if (window.__formLeaving) { return; }
            if (unitsIn('saving').length) { return; }
            if (!dirtyFields().length) { return; }
            e.preventDefault();
            e.returnValue = '这一页还有填了没保存的内容，确定离开吗？';
            return e.returnValue;
        });

        // 本页表单整页提交（保存草稿 / 固定 / 结项）：不提示，那是主动保存
        document.addEventListener('submit', function (e) {
            if (e.defaultPrevented) { return; }
            window.__formLeaving = true;
            setTimeout(function () { window.__formLeaving = false; }, 5000);
        }, false);

        // 输入即标脏：让单元状态和字段变化保持同步，供提示与巡检使用
        ['input', 'change'].forEach(function (type) {
            document.addEventListener(type, function (e) {
                var el = e.target;
                if (!el || !isGuardable(el)) { return; }
                el.dataset.touched = '1';
                markDirty(el);
            }, true);
        });
    }

    /* v17.11.4.8：程序化整页跳转的统一出口。
       背景：save-state 里“主动保存不提示”只挂在原生 submit（bubble）上，而 AJAX 保存成功后的
       location.replace、引用/移除用例触发整页换新、自定义确认后跳转都是脚本发起的导航，
       一条都走不到那个豁免 → 明明存好了仍然弹“是否离开网站”。
       这里做两件事：① 先 flush 待落盘的本机草稿（避免豁免后静默丢正文）；
       ② 置一次性豁免（5 秒窗内有效，超时自动失效）。 */
    function leave(href, opts) {
        opts = opts || {};
        if (!href) { return false; }
        try { if (window.FormDraft && window.FormDraft.flush) { window.FormDraft.flush(); } } catch (e) {}
        window.__formLeaving = true;
        clearTimeout(leaveTimer);
        leaveTimer = setTimeout(function () { window.__formLeaving = false; }, opts.ms || 5000);
        try {
            if (opts.replace) { location.replace(href); } else { location.href = href; }
        } catch (e) { return false; }
        return true;
    }

    window.BosSave = {
        install: install,
        text: TEXT,
        markDirty: markDirty,
        markSaving: markSaving,
        markSaved: markSaved,
        markError: markError,
        leave: leave,
        dirtyFields: dirtyFields,
        dirtyCount: function () { return dirtyFields().length; },
        unitsIn: unitsIn,
        whenIdle: whenIdle,
        labelOf: labelOf,
        isDirty: isDirty
    };
    window.dsMarkSaved = function (root) { return markSaved(root, {where: 'server'}); };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', install);
    } else {
        install();
    }
})();
