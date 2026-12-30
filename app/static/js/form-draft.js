/* 表单草稿（v17.9.18.8）
 * 目的：长表单可以“保存草稿”后离开，回来继续填；提交仍走原流程。
 * 约束：不新增后端字段/表，不创建半成品业务记录；草稿只存在当前浏览器本机。
 */
(function () {
    'use strict';
    // v17.11.4.8：模块只安装一次（SPA 换页会重新执行脚本，重装会把 FormDraft 整个换掉）
    if (window.FormDraft) { return; }
    var PREFIX = '__bos_form_draft:';
    var SUBMIT_MARK = '__bos_form_submit:';
    var MAX_AGE = 30 * 24 * 60 * 60 * 1000;
    var USER = '';
    /* v17.11.4.8：待落盘草稿的 flush 登记表。整页跳转（保存成功后 redirect、引用触发整页换新）
       之前先 flush，避免“豁免了离页提示”把没来得及存的正文静默丢掉。 */
    var FLUSHERS = [];

    function storageGet(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
    function storageSet(k, v) { try { localStorage.setItem(k, v); return true; } catch (e) { return false; } }
    function storageDel(k) { try { localStorage.removeItem(k); } catch (e) {} }
    function sessionGet(k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } }
    function sessionDel(k) { try { sessionStorage.removeItem(k); } catch (e) {} }

    function formKey(form) {
        var raw = form.getAttribute('data-draft-form') || form.id || form.getAttribute('action') || location.pathname;
        return PREFIX + USER + ':' + raw;
    }
    function draftUrlKey(form) { return formKey(form) + ':url'; }

    function fields(form) {
        return Array.prototype.slice.call(form.elements).filter(function (el) {
            if (!el.name || el.disabled) return false;
            if (el.getAttribute('data-draft-ignore') === '1') return false;
            if (el.type === 'file' || el.type === 'submit' || el.type === 'button' || el.type === 'reset') return false;
            return true;
        });
    }

    function read(form) {
        var data = {};
        fields(form).forEach(function (el) {
            if (el.type === 'checkbox') {
                if (!data[el.name]) data[el.name] = [];
                if (el.checked) data[el.name].push(el.value);
            } else if (el.type === 'radio') {
                if (el.checked) data[el.name] = el.value;
            } else if (el.tagName === 'SELECT' && el.multiple) {
                data[el.name] = Array.prototype.slice.call(el.selectedOptions || []).map(function (o) { return o.value; });
            } else {
                data[el.name] = el.value;
            }
        });
        return data;
    }

    function apply(form, data) {
        fields(form).forEach(function (el) {
            if (!Object.prototype.hasOwnProperty.call(data, el.name)) return;
            var v = data[el.name];
            if (el.type === 'checkbox') {
                el.checked = Array.isArray(v) ? v.indexOf(el.value) >= 0 : !!v;
            } else if (el.type === 'radio') {
                el.checked = String(el.value) === String(v);
            } else if (el.tagName === 'SELECT' && el.multiple) {
                var vals = Array.isArray(v) ? v : [v];
                Array.prototype.slice.call(el.options).forEach(function (o) { o.selected = vals.indexOf(o.value) >= 0; });
            } else if (el.tagName === 'SELECT') {
                var found = false;
                Array.prototype.slice.call(el.options).forEach(function (o) {
                    if (String(o.value) === String(v)) { found = true; }
                });
                if (found) el.value = v;
            } else {
                el.value = v == null ? '' : v;
            }
        });
        // 让全站可搜索下拉等组件同步显示文字；不改变业务值。
        fields(form).forEach(function (el) {
            if (el.tagName === 'SELECT') el.dispatchEvent(new Event('change', {bubbles: true}));
        });
    }

    function valid(draft) {
        return draft && draft.v === 1 && draft.data && (Date.now() - (draft.ts || 0) < MAX_AGE);
    }

    function statusText(ts, extra) {
        var d = new Date(ts || Date.now());
        var hh = ('0' + d.getHours()).slice(-2);
        var mm = ('0' + d.getMinutes()).slice(-2);
        return (extra || '草稿已自动保存') + ' · ' + (d.getMonth() + 1) + '-' + d.getDate() + ' ' + hh + ':' + mm;
    }

    function ensureStyle() {
        if (document.getElementById('formDraftStyle')) return;
        var s = document.createElement('style');
        s.id = 'formDraftStyle';
        s.textContent = [
            '.form-draft-dock{position:fixed;right:18px;bottom:18px;z-index:2400;display:flex;align-items:center;gap:8px;',
            'padding:8px 10px;background:rgba(15,23,42,.94);color:#e2e8f0;border-radius:10px;box-shadow:0 8px 24px rgba(15,23,42,.24);',
            'font:12px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;max-width:calc(100vw - 36px)}',
            '.form-draft-dock .fd-status{white-space:nowrap;color:#93c5fd}',
            '.form-draft-dock button{border:1px solid rgba(255,255,255,.18);background:transparent;color:#e2e8f0;border-radius:6px;padding:5px 9px;font-size:12px;cursor:pointer}',
            '.form-draft-dock button:hover{background:rgba(255,255,255,.1)}',
            '.form-draft-dock button.primary{background:#2563eb;border-color:#2563eb;color:#fff}',
            '.form-draft-banner{margin:0 0 12px;padding:9px 12px;border:1px solid #bfdbfe;background:#eff6ff;color:#1e40af;border-radius:8px;font-size:12.5px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}',
            '.form-draft-banner b{font-weight:600}.form-draft-banner button{border:1px solid #93c5fd;background:#fff;color:#1d4ed8;border-radius:5px;padding:3px 8px;font-size:12px;cursor:pointer}',
            '@media(max-width:640px){.form-draft-dock{left:10px;right:10px;bottom:10px;justify-content:space-between}.form-draft-dock .fd-status{overflow:hidden;text-overflow:ellipsis}}',
            '.form-draft-toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:2500;max-width:calc(100vw - 32px);padding:9px 14px;border-radius:8px;background:#0f172a;color:#fff;font:12.5px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;box-shadow:0 8px 24px rgba(15,23,42,.22);text-align:center}',
            '.form-draft-toast.error{background:#b91c1c}'
        ].join('');
        document.head.appendChild(s);
    }

    function makeDock(form) {
        var dock = document.createElement('div');
        dock.className = 'form-draft-dock';
        dock.innerHTML = '<span class="fd-status">草稿自动保存在本机浏览器</span>' +
            '<button type="button" data-fd-save class="primary">保存草稿</button>' +
            '<button type="button" data-fd-discard>丢弃</button>';
        dock.querySelector('[data-fd-save]').addEventListener('click', function () {
            if (save(form, '草稿已保存')) flash(dock, '已保存');
        });
        dock.querySelector('[data-fd-discard]').addEventListener('click', async function () {
            if (!(await BosDialog.confirm('确定丢弃当前表单的本机草稿？已提交到系统的内容不受影响。'))) return;
            discard(form);
            status(dock, '草稿已丢弃');
            notify('草稿已丢弃；本页继续输入时可重新自动保存');
        });
        document.body.appendChild(dock);
        return dock;
    }

    function notify(msg, isError) {
        ensureStyle();
        var t = document.createElement('div');
        t.className = 'form-draft-toast' + (isError ? ' error' : '');
        t.setAttribute('role', 'status');
        t.textContent = msg;
        document.body.appendChild(t);
        setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 2600);
    }

    function status(dock, msg) {
        if (!dock) return;
        var el = dock.querySelector('.fd-status');
        if (el) el.textContent = msg;
    }
    function flash(dock, msg) {
        if (!dock) { notify(msg); return; }
        status(dock, msg);
        clearTimeout(dock.__fdTimer);
        dock.__fdTimer = setTimeout(function () { status(dock, '草稿自动保存在本机浏览器'); }, 3200);
    }

    function save(form, label) {
        if (!form) return;
        var draft = {v: 1, ts: Date.now(), data: read(form), url: location.href, title: document.title};
        var key = formKey(form);
        var saved = storageSet(key, JSON.stringify(draft));
        if (saved) storageSet(draftUrlKey(form), location.href);
        if (!saved) {
            notify('草稿保存失败：浏览器存储不可用或空间已满，请清理本机存储后重试', true);
            return null;
        }
        form.__fdDiscarded = false;
        form.__fdDirty = true;
        if (form.__fdDock) status(form.__fdDock, statusText(draft.ts, label || '草稿已自动保存'));
        return draft;
    }

    function discard(form) {
        if (!form) return;
        storageDel(formKey(form));
        storageDel(draftUrlKey(form));
        form.__fdDiscarded = true;
        form.__fdDirty = false;
        clearTimeout(form.__fdTimer);
    }

    function addBanner(form, draft, submitted, auto) {
        var banner = document.createElement('div');
        banner.className = 'form-draft-banner';
        var when = statusText(draft.ts, '').replace('草稿已自动保存 · ', '');
        var label = submitted ? '这是上次已提交的草稿' : (auto ? '已恢复草稿' : '检测到本机草稿');
        banner.innerHTML = '<span>' + label + '（' + when + '）。附件不会保存，需要重新选择。</span>' +
            (auto ? '' : '<button type="button" data-fd-restore>恢复草稿</button>') +
            '<button type="button" data-fd-clear>丢弃草稿</button>';
        var restore = banner.querySelector('[data-fd-restore]');
        if (restore) restore.addEventListener('click', function () {
            apply(form, draft.data);
            form.__fdDiscarded = false;
            form.dispatchEvent(new CustomEvent('formdraft:restored', {bubbles: true}));
            banner.remove();
        });
        banner.querySelector('[data-fd-clear]').addEventListener('click', async function () {
            if (!(await BosDialog.confirm('确定丢弃这份草稿？'))) return;
            discard(form);
            notify('草稿已丢弃；本页继续输入时可重新自动保存');
            banner.remove();
        });
        form.parentNode.insertBefore(banner, form);
    }

    function initForm(form) {
        if (!form || form.dataset.draftReady === '1') return;
        form.dataset.draftReady = '1';
        FLUSHERS.push(function () {
            if (!form.isConnected) { return; }   // 已被换页替换掉的旧表单不再落盘
            if (form.__fdTimer) { clearTimeout(form.__fdTimer); form.__fdTimer = 0; }
            if (form.__fdDirty && !form.__fdDiscarded) { try { save(form); } catch (e) {} }
        });
        ensureStyle();
        var key = formKey(form);
        var raw = storageGet(key);
        var draft = null;
        try { draft = raw ? JSON.parse(raw) : null; } catch (e) { draft = null; }
        var submitted = !!(draft && draft.submitted);
        var auto = form.getAttribute('data-draft-auto') !== '0';
        if (valid(draft)) {
            if (auto) {
                // 新表单默认自动恢复；编辑页/已有服务端内容用 data-draft-auto=0，先提示再恢复。
                apply(form, draft.data);
                form.dispatchEvent(new CustomEvent('formdraft:restored', {bubbles: true}));
            }
            addBanner(form, draft, submitted, auto);
        } else if (raw) {
            storageDel(key);
        }
        // 编辑页用 data-draft-auto=0，页面本身已有“保存草稿”按钮；不再叠加右下角浮动条，
        // 否则同一详情页的方案表单和用例表单会出现两条重叠的浮动栏。
        var dock = auto ? makeDock(form) : null;
        form.__fdDock = dock;
        // 按钮可能通过 form 属性关联到表单（方案表单是空 form + 外部输入），
        // 不能只查 form 内部，否则“保存草稿”点了没反应。
        Array.prototype.forEach.call(document.querySelectorAll('[data-draft-save]'), function (btn) {
            var owner = btn.form || btn.closest('form');
            if (owner !== form) return;
            btn.addEventListener('click', function (e) {
                e.preventDefault();
                if (save(form, '草稿已保存')) flash(form.__fdDock, '草稿已保存');
            });
        });
        function onChange() {
            if (form.__fdDiscarded) form.__fdDiscarded = false;
            form.__fdDirty = true;
            clearTimeout(form.__fdTimer);
            form.__fdTimer = setTimeout(function () { save(form); }, 900);
        }
        form.addEventListener('input', onChange);
        form.addEventListener('change', onChange);
        // 方案表单的字段用 form="schemeForm" 关联在 form 外部，input/change 不会冒泡到 form，
        // 必须逐个控件绑定，否则边填边自动存草稿不会生效。
        Array.prototype.forEach.call(form.elements, function (el) {
            if (el.form && el.form !== form) return;
            el.addEventListener('input', onChange);
            el.addEventListener('change', onChange);
        });
        form.addEventListener('submit', function () {
            form.__fdDirty = true;
            // 提交后如果成功跳到别的页面，由页面启动逻辑清掉草稿；失败留在本页则保留。
            var d = read(form);
            var prev = null;
            try { prev = JSON.parse(storageGet(key) || 'null'); } catch (e) {}
            var draft = {v: 1, ts: Date.now(), data: d, url: location.href, title: document.title, submitted: true};
            if (prev && prev.data) {
                // 保留未提交前的时间，便于提示“上次编辑时间”
                draft.firstTs = prev.firstTs || prev.ts || draft.ts;
            }
            storageSet(key, JSON.stringify(draft));
            try { sessionStorage.setItem(SUBMIT_MARK, key + '|' + location.pathname); } catch (e) {}
        });
        function saveOnExit() {
            // 只有用户实际改过才在离开时补存，避免“打开详情页什么也没填”也生成空草稿。
            if (!form.__fdDiscarded && form.__fdDirty) save(form);
        }
        window.addEventListener('pagehide', saveOnExit);
        document.addEventListener('visibilitychange', function () {
            if (document.visibilityState === 'hidden') saveOnExit();
        });
    }

    function clearSubmittedIfNavigated() {
        var mark = sessionGet(SUBMIT_MARK);
        if (!mark) return;
        var parts = mark.split('|');
        var key = parts[0];
        var path = parts.slice(1).join('|');
        if (path && path !== location.pathname) {
            storageDel(key);
            storageDel(key + ':url');
            sessionDel(SUBMIT_MARK);
        }
    }

    /* v17.11.4.8：每次换页都要跑的状态钩子（原本靠“模块被重新执行一遍”间接实现）。
       SPA 换页后由 spa-nav 显式调用，保证提交后的本机草稿仍会被清掉、新表单仍会被接管。 */
    function track() {
        USER = document.body.getAttribute('data-draft-user') || (document.querySelector('.user-name') || {}).textContent || 'anon';
        USER = String(USER).trim().slice(0, 80) || 'anon';
        clearSubmittedIfNavigated();
        document.querySelectorAll('form[data-draft-form]').forEach(initForm);
    }

    /* 整页跳转前把还在 900ms 防抖窗口里的草稿立刻落盘。 */
    function flush() {
        for (var i = 0; i < FLUSHERS.length; i++) {
            try { FLUSHERS[i](); } catch (e) {}
        }
    }

    function boot() { track(); }

    /* 单字段草稿（v17.11.1.0）
       用途：详情页里一个正文框（例如测试方案正文）也需要“停笔自动存本机”，
       不再各页自己写 localStorage + 自己造一套提示文案。
       与整表单草稿共用存储前缀与样式，提示统一为「已存本机 12-28 18:46（未入库）」。 */
    function fieldStamp(ts) {
        var d = new Date(ts || Date.now());
        return (d.getMonth() + 1) + '-' + d.getDate() + ' ' +
            ('0' + d.getHours()).slice(-2) + ':' + ('0' + d.getMinutes()).slice(-2);
    }

    function attachField(el, opts) {
        if (!el) { return null; }
        opts = opts || {};
        ensureStyle();
        var key = PREFIX + USER + ':field:' + (opts.key || (location.pathname + ':' + (el.name || 'field')));
        /* v17.11.4.8：同一个控件 + 同一个 key 只挂一次。
           页面脚本在 SPA 换页后会重新执行，重复 attach 会插出第二条「已存本机」提示，
           并挂上第二个 900ms 自动存草稿定时器（一次输入写两遍本机存储）。 */
        if (el.__fdFieldKey === key && el.__fdFieldHandle) {
            try { el.__fdFieldHandle.reload(); } catch (e) {}
            return el.__fdFieldHandle;
        }
        el.__fdFieldKey = key;
        var banner = null;
        var timer = null;
        function status(kind, text) {
            if (opts.onStatus) { opts.onStatus(kind, text); }
        }
        function dropBanner() {
            if (banner && banner.parentNode) { banner.parentNode.removeChild(banner); }
            banner = null;
            if (el.__hlSync) { try { el.__hlSync(); } catch (e) {} }
        }
        function showBanner(value, ts) {
            dropBanner();
            banner = document.createElement('div');
            banner.className = 'form-draft-banner';
            banner.innerHTML = '<span>已存本机 ' + fieldStamp(ts) + '（未入库）。附件不随草稿保存，需要重新选择。</span>' +
                '<button type="button" data-fd-restore>恢复</button><button type="button" data-fd-clear>丢弃</button>';
            banner.querySelector('[data-fd-restore]').addEventListener('click', function () {
                el.value = value;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                dropBanner();
                status('dirty', '已恢复本机内容，还没入库，点「保存草稿」提交。');
            });
            banner.querySelector('[data-fd-clear]').addEventListener('click', async function () {
                try { localStorage.removeItem(key); } catch (e) {}
                dropBanner();
                status('local', '本机草稿已丢弃，当前页内容不变。');
            });
            /* v17.11.4.3：贴图高亮层的 textarea 被包在 .paste-hl-wrap 里（.paste-hl 绝对定位贴 wrap 顶部）。
               原来插在 textarea 前面，等于插进了 wrap 内部，textarea 被顶下去 50 多像素，
               而半透明的 .paste-hl 还贴在 wrap 顶部，提示条上就出现一层重影。
               统一插到 wrap 外面（字段容器的位置），wrap 内部结构一点都不动。 */
            var anchor = (el.closest && el.closest('.paste-hl-wrap')) || el;
            (anchor.parentNode || el.parentNode).insertBefore(banner, anchor);
            if (el.__hlSync) { try { el.__hlSync(); } catch (e) {} }
        }
        function save(label) {
            var draft = {v: 1, ts: Date.now(), data: {value: el.value}, url: location.href, title: document.title};
            if (!storageSet(key, JSON.stringify(draft))) {
                status('error', '本机存储不可用（浏览器存储满或被禁用），请直接点「保存草稿」入库。');
                return null;
            }
            status('local', (label || '已存本机 ' + fieldStamp() + '（未入库）'));
            return draft;
        }
        el.addEventListener('input', function () {
            status('dirty', '待保存…');
            clearTimeout(timer);
            timer = setTimeout(function () { save(); }, 900);
        });
        function reload() {
            var raw = storageGet(key);
            if (!raw) { dropBanner(); return; }
            var d = null;
            try { d = JSON.parse(raw); } catch (e) { d = null; }
            var value = d && (d.data && d.data.value !== undefined ? d.data.value : d.text);
            if (value && value !== el.value && (Date.now() - (d.ts || 0) < MAX_AGE)) {
                showBanner(value, d.ts);
            } else {
                dropBanner();
            }
        }
        reload();
        FLUSHERS.push(function () {
            if (!el.isConnected) { return; }     // 已被换页替换掉的旧控件不再落盘
            if (timer) { clearTimeout(timer); timer = 0; save(); }
        });
        var handle = {save: save, reload: reload, key: key, discard: function () { try { localStorage.removeItem(key); } catch (e) {} }};
        el.__fdFieldHandle = handle;
        return handle;
    }

    window.FormDraft = {
        attachField: attachField,
        saveNow: function (form) { return save(form, '草稿已保存'); },
        discard: discard,
        key: formKey,
        track: track,
        flush: flush,
        // v17.9.45.1：局部切换后重新扫描新插入的表单，避免第二页起的草稿保护失效。
        // 只对新节点生效（旧表单已被整块替换），不会重复绑定。
        refresh: function () {
            USER = document.body.getAttribute('data-draft-user') || (document.querySelector('.user-name') || {}).textContent || 'anon';
            USER = String(USER).trim().slice(0, 80) || 'anon';
            document.querySelectorAll('form[data-draft-form]').forEach(initForm);
        }
    };

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
    else boot();
})();
