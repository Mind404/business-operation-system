// 业务高效运转系统 - 前端交互脚本
// v17.9.45.1：站内切页改成内容区局部切换后，DOMContentLoaded 只在第一次进站时触发一次。
// 之后换进来的节点统一由 bosBindPage() 重新绑定，否则第二页起的自动消失提示、
// 数字框下限、data-confirm 表单确认都会失效。函数做成幂等，重复调用不会重复绑定。
function bosBindPage() {
    // 自动隐藏提示消息
    const alerts = document.querySelectorAll('.alert-auto');
    alerts.forEach(function(alert) {
        if (alert.dataset.bosBound === '1') return;
        alert.dataset.bosBound = '1';
        setTimeout(function() {
            alert.style.opacity = '0';
            setTimeout(function() { alert.remove(); }, 300);
        }, 3000);
    });

    // 表格行点击高亮
    const tableRows = document.querySelectorAll('.data-table tbody tr');
    tableRows.forEach(function(row) {
        if (row.dataset.bosRowBound === '1') return;
        row.dataset.bosRowBound = '1';
        row.addEventListener('click', function(e) {
            if (e.target.tagName === 'BUTTON' || e.target.tagName === 'A' || e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT') {
                return;
            }
        });
    });

    // 数字输入框最小值限制
    const numberInputs = document.querySelectorAll('input[type="number"][min]');
    numberInputs.forEach(function(input) {
        if (input.dataset.bosMinBound === '1') return;
        input.dataset.bosMinBound = '1';
        input.addEventListener('blur', function() {
            const min = parseFloat(this.getAttribute('min'));
            if (this.value !== '' && parseFloat(this.value) < min) {
                this.value = min;
            }
        });
    });

    // 表单提交前确认（有data-confirm属性的表单）
    const confirmForms = document.querySelectorAll('form[data-confirm]');
    confirmForms.forEach(function(form) {
        if (form.dataset.bosConfirmBound === '1') return;
        form.dataset.bosConfirmBound = '1';
        form.addEventListener('submit', function(e) {
            if (!confirm(this.getAttribute('data-confirm'))) {
                e.preventDefault();
            }
        });
    });
}

window.bosBindPage = bosBindPage;
document.addEventListener('DOMContentLoaded', bosBindPage);
// 局部切换完成后再绑一次；首次加载时上面那行已经绑过，这里靠幂等标记跳过重复部分。
document.addEventListener('spa:navigated', bosBindPage);
if (document.readyState !== 'loading') bosBindPage();

// 通用工具函数
function formatDate(dateStr) {
    if (!dateStr) return '-';
    return dateStr.substring(0, 10);
}

function formatDateTime(dateStr) {
    if (!dateStr) return '-';
    return dateStr.substring(0, 16);
}

// 页面加载时间统计（调试用）
window.addEventListener('load', function() {
    const perf = performance.getEntriesByType('navigation')[0];
    if (perf && console) {
        console.log('页面加载完成，耗时:', Math.round(perf.loadEventEnd - perf.startTime), 'ms');
    }
});


// ---------------------------------------------------------------------------
// v17.9.30.0：弹窗/抽屉内的输入保护
// 1) 在弹窗、抽屉里按 Enter，不再触发表单隐式提交（避免输入时页面跳走、弹窗消失）。
// 2) 只拦默认提交，不阻止组件自己的 keydown 逻辑，搜索候选仍可正常回车选中。
// ---------------------------------------------------------------------------
(function () {
    var OVERLAY = [
        'dialog[open]',
        '[role="dialog"][aria-modal="true"]',
        '.vp-modal', '.vp-dialog-mask', '.modal', '.modal-mask',
        '.drawer', '.drawer-mask', '.fv-drawer',
        '#newTaskMask', '#noteModal', '#wbsLogDrawer'
    ].join(',');
    var pressTarget = null;
    document.addEventListener('pointerdown', function (e) {
        pressTarget = e.target;
        window.__uiLastPointerDown = e.target;
    }, true);
    // 鼠标从弹窗内部开始拖选文字、在遮罩上松开时，浏览器也会判定为“点了遮罩”。
    // 这里只在按下与抬起都发生在遮罩本身时才允许关闭，避免选字时弹窗被误关。
    document.addEventListener('click', function (e) {
        var t = e.target;
        if (!t || !t.matches || !t.matches(OVERLAY)) return;
        if (pressTarget && pressTarget !== t && t.contains(pressTarget)) {
            e.preventDefault();
            e.stopImmediatePropagation();
            return;
        }
        pressTarget = null;
    }, true);

    document.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter' || e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
        var t = e.target;
        if (!t || t.tagName !== 'INPUT') return;
        var type = (t.getAttribute('type') || 'text').toLowerCase();
        if (['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'range', 'color'].indexOf(type) >= 0) return;
        if (!t.closest || !t.closest(OVERLAY)) return;
        // 中文输入法正在组合时不打断；组合结束后再按 Enter 才拦隐式提交。
        if (e.isComposing || e.keyCode === 229) return;
        e.preventDefault();
    }, true);
})();

// ---------------------------------------------------------------------------
// v17.9.13.0：交互稳定性补丁 + 邮件/审批入口
// 1) 同一页面内筛选/页签切换后保留滚动位置，避免点击后“跳回顶部”。
// 2) 返回列表高亮时，只在该行不在可视区时才滚动，避免当前页“跳一下”。
// 3) 通用弹窗打开时锁住背景滚动，关闭后恢复。
// ---------------------------------------------------------------------------
(function () {
    var KEY = '__ui_scroll_restore_v1';
    function samePath(raw) {
        try {
            var u = new URL(raw, location.href);
            return u.pathname === location.pathname && !u.hash;
        } catch (e) { return false; }
    }
    function remember() {
        try {
            sessionStorage.setItem(KEY, JSON.stringify({p: location.pathname, y: Math.max(0, window.scrollY || 0), t: Date.now()}));
        } catch (e) {}
    }
    document.addEventListener('submit', function (e) {
        var f = e.target;
        if (!f || !f.method || f.method.toLowerCase() !== 'get') return;
        var raw = f.getAttribute('action') || location.pathname + location.search;
        try {
            var u = new URL(raw, location.href);
            // 翻页回第一页属于新页面，不保留滚动；筛选/切换页签保留。
            if (u.pathname === location.pathname && !u.searchParams.has('page')) remember();
        } catch (err) {}
    }, true);
    document.addEventListener('click', function (e) {
        var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!a || a.target === '_blank' || a.target === '_top') return;
        var href = a.getAttribute('href') || '';
        if (!href || href.charAt(0) === '#' || href.indexOf('javascript:') === 0) return;
        try {
            var u = new URL(a.href, location.href);
            if (u.pathname === location.pathname && u.search && u.search !== location.search && !u.searchParams.has('page')) remember();
        } catch (err) {}
    }, true);
    /* v17.9.44.1：滚动还原只由 base.html 末尾那一处负责。
       这里以前在 DOMContentLoaded 和 load 各滚一次，筛选提交后会看到“先到顶再跳回来”，
       两处逻辑还会互相覆盖；现在只保留“记录”，不再滚动。 */
    window.addEventListener('load', function () {
        try { sessionStorage.removeItem(KEY); } catch (e) {}
    });
    window.uiReveal = function (el, margin) {
        if (!el) return;
        margin = margin == null ? 72 : margin;
        var r = el.getBoundingClientRect();
        if (r.top >= margin && r.bottom <= (window.innerHeight - margin)) return;
        el.scrollIntoView({behavior: 'smooth', block: 'center'});
    };
    window.uiLockScroll = function (on) {
        document.body.style.overflow = on ? 'hidden' : '';
    };
    // 原生 <dialog>.showModal() 统一接管背景滚动锁，避免不同插件各自实现时漏掉。
    if (window.HTMLDialogElement && HTMLDialogElement.prototype.showModal) {
        var unlockDialogs = function () {
            if (!document.querySelector('dialog[open]')) window.uiLockScroll(false);
        };
        var originShowModal = HTMLDialogElement.prototype.showModal;
        HTMLDialogElement.prototype.showModal = function () {
            originShowModal.apply(this, arguments);
            window.uiLockScroll(true);
        };
        var bindDialogClose = function (d) {
            if (!d || d.dataset.uiLockBound === '1') return;
            d.dataset.uiLockBound = '1';
            d.addEventListener('close', unlockDialogs);
        };
        document.querySelectorAll('dialog').forEach(bindDialogClose);
        document.addEventListener('click', function (e) {
            var d = e.target;
            if (!d || d.tagName !== 'DIALOG' || !d.open) return;
            // 从弹窗内部开始拖选文字、在遮罩上松开时，不把这次 click 当成“点遮罩”。
            if (window.__uiLastPointerDown && window.__uiLastPointerDown !== d
                && d.contains(window.__uiLastPointerDown)) return;
            var r = d.getBoundingClientRect();
            if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) d.close();
        });
        if (window.MutationObserver) {
            new MutationObserver(function (records) {
                records.forEach(function (r) {
                    r.addedNodes.forEach(function (n) {
                        if (!n.querySelectorAll) return;
                        if (n.tagName === 'DIALOG') bindDialogClose(n);
                        n.querySelectorAll('dialog').forEach(bindDialogClose);
                    });
                });
            }).observe(document.body, {childList: true, subtree: true});
        }
    }
})();
