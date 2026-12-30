/* BosDialog —— 全站统一的确认/提示/轻提示（v17.11.2.0）
 *
 * 背景：此前同一件事有三套做法——浏览器原生 confirm（52 个文件 166 处）、
 * 原生 alert（13 个文件 83 处）、以及各页自写的弹窗样式。用户看到的按钮文案、
 * 键盘行为、失败提示位置都不一样。
 *
 * 这里只提供一个入口，三层能力：
 *   1) 声明式：<a data-confirm="..."> / <form data-confirm="..."> / [data-alert]
 *      —— 由本文件统一拦截，页面不用写 JS；
 *   2) 脚本式：BosDialog.confirm(msg) / alert(msg) 返回 Promise；
 *      旧代码把 confirm 写在 if 里，用 await 即可；
 *   3) 过渡式：BosDialog.guard(this, msg) —— 给历史 onsubmit/onclick 用的同步壳，
 *      内部拦截默认行为，确认后再放行，调用点不用改结构。
 *
 * 约束：不依赖任何框架，不改变页面已有 DOM 结构；Esc=取消、Enter=确认；
 * 同一时刻只有一个对话框，连点不会叠出多个。
 */
(function () {
    'use strict';
    if (window.BosDialog) { return; }

    var mask = null, box = null, msgEl = null, okBtn = null, cancelBtn = null, titleEl = null;
    var current = null;          // 当前打开的回调集合
    var lastFocus = null;

    function build() {
        if (mask) { return; }
        mask = document.createElement('div');
        mask.className = 'bos-dlg-mask';
        mask.setAttribute('aria-hidden', 'true');
        mask.innerHTML =
            '<div class="bos-dlg" role="dialog" aria-modal="true" tabindex="-1">' +
            '<div class="bos-dlg-hd"><span class="bos-dlg-title"></span>' +
            '<button type="button" class="bos-dlg-x" aria-label="关闭">×</button></div>' +
            '<div class="bos-dlg-bd"></div>' +
            '<div class="bos-dlg-ft">' +
            '<button type="button" class="bos-btn bos-dlg-cancel">取消</button>' +
            '<button type="button" class="bos-btn bos-btn-primary bos-dlg-ok">确定</button>' +
            '</div></div>';
        document.body.appendChild(mask);
        box = mask.querySelector('.bos-dlg');
        titleEl = mask.querySelector('.bos-dlg-title');
        msgEl = mask.querySelector('.bos-dlg-bd');
        okBtn = mask.querySelector('.bos-dlg-ok');
        cancelBtn = mask.querySelector('.bos-dlg-cancel');

        okBtn.addEventListener('click', function () { settle(true); });
        cancelBtn.addEventListener('click', function () { settle(false); });
        mask.querySelector('.bos-dlg-x').addEventListener('click', function () { settle(false); });
        mask.addEventListener('click', function (e) {
            if (e.target === mask && !current.sticky) { settle(false); }
        });
        document.addEventListener('keydown', function (e) {
            if (!current) { return; }
            if (e.key === 'Escape') { e.stopPropagation(); settle(false); }
            else if (e.key === 'Enter' && !e.isComposing) {
                var tag = (e.target && e.target.tagName) || '';
                if (tag === 'TEXTAREA') { return; }
                e.preventDefault(); settle(true);
            }
        }, true);
    }

    function settle(ok) {
        if (!current) { return; }
        var cb = current;
        current = null;
        mask.classList.remove('is-open');
        mask.setAttribute('aria-hidden', 'true');
        document.documentElement.classList.remove('bos-dlg-lock');
        if (lastFocus && lastFocus.focus) { try { lastFocus.focus(); } catch (e) {} }
        if (cb.done) { cb.done(ok); }
    }

    function open(opts) {
        build();
        if (current) { settle(false); }
        var o = opts || {};
        titleEl.textContent = o.title || (o.alertOnly ? '提示' : '请确认');
        msgEl.innerHTML = '';
        var p = document.createElement('div');
        p.className = 'bos-dlg-msg';
        p.innerHTML = String(o.message == null ? '' : o.message).replace(/\n/g, '<br>');
        msgEl.appendChild(p);
        okBtn.textContent = o.okText || '确定';
        cancelBtn.textContent = o.cancelText || '取消';
        cancelBtn.style.display = o.alertOnly ? 'none' : '';
        current = { done: o.done, sticky: !!o.sticky };
        lastFocus = document.activeElement;
        mask.classList.add('is-open');
        mask.setAttribute('aria-hidden', 'false');
        document.documentElement.classList.add('bos-dlg-lock');
        setTimeout(function () { (o.alertOnly ? okBtn : cancelBtn).focus(); }, 0);
    }

    var BosDialog = {
        confirm: function (message, opts) {
            var o = opts || {};
            return new Promise(function (resolve) {
                open({
                    title: o.title || '请确认', message: message,
                    okText: o.okText, cancelText: o.cancelText, sticky: o.sticky,
                    done: function (ok) {
                        if (o.onResult) { o.onResult(ok); }
                        resolve(ok);
                    }
                });
            });
        },
        alert: function (message, opts) {
            var o = opts || {};
            return new Promise(function (resolve) {
                open({
                    title: o.title || '提示', message: message, alertOnly: true,
                    okText: o.okText || '知道了', done: function () { resolve(true); }
                });
            });
        },
        /* 轻提示：不打断操作，3 秒自动消失；失败类停 6 秒 */
        toast: function (message, type) {
            var wrap = document.getElementById('bosToastWrap');
            if (!wrap) {
                wrap = document.createElement('div');
                wrap.id = 'bosToastWrap';
                wrap.className = 'bos-toast-wrap';
                document.body.appendChild(wrap);
            }
            var t = document.createElement('div');
            t.className = 'bos-toast bos-toast-' + (type || 'info');
            t.textContent = message;
            wrap.appendChild(t);
            setTimeout(function () { t.classList.add('is-out'); }, 40);
            setTimeout(function () {
                t.classList.remove('is-out');
                setTimeout(function () { if (t.parentNode) { t.parentNode.removeChild(t); } }, 200);
            }, type === 'error' ? 6000 : 3000);
        },

        /* 历史 onclick="return confirm(...)" 的替换入口：
           表单 → 拦截 submit，确认后 submit()；链接/按钮 → 确认后按原行为放行。 */
        guard: function (el, message, opts) {
            if (!el) { return true; }
            var tag = (el.tagName || '').toUpperCase();
            var bypass = el.__bosGuardOK;
            if (bypass) { el.__bosGuardOK = false; return true; }
            if (tag === 'FORM') {
                /* v17.11.3.1：记住是哪个按钮触发的提交。表单里可能有多个 formaction
                   （例如「保存草稿」和「固定测试方案」共用一张表单），requestSubmit()
                   不带 submitter 会退回表单默认 action，导致点“固定”实际执行了“保存”。 */
                var sub = window.__bosSubmitter && window.__bosSubmitter.form === el
                    ? window.__bosSubmitter : null;
                BosDialog.confirm(message, opts).then(function (ok) {
                    if (!ok) { return; }
                    el.__bosGuardOK = true;
                    try {
                        if (sub && el.requestSubmit) { el.requestSubmit(sub); }
                        else if (el.requestSubmit) { el.requestSubmit(); }
                        else if (el.submit) { el.submit(); }
                    } finally {
                        window.__bosSubmitter = null;
                    }
                });
                return false;
            }
            BosDialog.confirm(message, opts).then(function (ok) {
                if (!ok) { return; }
                el.__bosGuardOK = true;
                if (tag === 'A') {
                    if (el.target && el.target !== '_self') { window.open(el.href, el.target); return; }
                    var href = el.getAttribute('href');
                    if (!href || href === '#') { return; }
                    if (window.bosNavigate) { window.bosNavigate(href); }
                    else if (window.BosSave && window.BosSave.leave) { window.BosSave.leave(href); }
                    else { location.href = href; }
                } else {
                    el.click();
                }
            });
            return false;
        },

        /* 声明式拦截：data-confirm / data-alert */
        install: function () {
            if (window.__bosDialogInstalled) { return; }
            document.addEventListener('submit', function (e) {
                window.__bosSubmitter = e.submitter || null;
            }, true);
            window.__bosDialogInstalled = true;

            document.addEventListener('click', function (e) {
                var t = e.target;
                if (!t || !t.closest) { return; }
                var al = t.closest('[data-alert]');
                if (al && !al.__bosAlertOK) {
                    e.preventDefault();
                    e.stopPropagation();
                    BosDialog.alert(al.getAttribute('data-alert')).then(function () {
                        al.__bosAlertOK = true;
                        al.click();
                        setTimeout(function () { al.__bosAlertOK = false; }, 0);
                    });
                    return;
                }
                var el = t.closest('[data-confirm]');
                if (!el || el.tagName === 'FORM' || el.__bosGuardOK) { return; }
                e.preventDefault();
                e.stopPropagation();
                var msg = el.getAttribute('data-confirm');
                BosDialog.confirm(msg, { okText: el.getAttribute('data-confirm-ok') || '确定' }).then(function (ok) {
                    if (!ok) { return; }
                    el.__bosGuardOK = true;
                    el.click();
                    setTimeout(function () { el.__bosGuardOK = false; }, 0);
                });
            }, true);

            document.addEventListener('submit', function (e) {
                var f = e.target;
                if (!f || !f.getAttribute || !f.getAttribute('data-confirm') || f.__bosGuardOK) { return; }
                /* v17.11.3.1：这些表单的提交由 TransferUI 接管（要确认的它自己会问一下），
                   这里再拦一次会形成两次提交，且重放时丢 submitter，把 formaction 丢掉。 */
                if (f.hasAttribute('data-ajax-save') || f.hasAttribute('data-ajax-attach')) { return; }
                e.preventDefault();
                e.stopPropagation();
                var msg = f.getAttribute('data-confirm');
                var sub = e.submitter || null;
                BosDialog.confirm(msg).then(function (ok) {
                    if (!ok) { return; }
                    f.__bosGuardOK = true;
                    if (f.requestSubmit) { f.requestSubmit(sub || undefined); } else { f.submit(); }
                });
            }, true);
        }
    };

    window.BosDialog = BosDialog;
    BosDialog.install();
})();
