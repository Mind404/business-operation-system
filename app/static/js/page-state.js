/* 页面状态小工具（v17.8.30.0）
 * 目的：解决两个长期体验问题
 * 1) 表单提交/筛选刷新后页面回到顶部，看起来“跳一下”
 * 2) 从详情点“返回”时，只回到列表首页，原筛选条件和滚动位置全丢
 *
 * 做法很轻：用 sessionStorage 记住每个路径的滚动位置和上一页 URL。
 * 返回链接只在“上一页路径 == 链接目标路径”时才改写成上一页的完整 URL，
 * 其他情况一律保持服务端给的 href，不改变任何业务跳转。
 */
(function () {
    'use strict';

    var SCROLL_PREFIX = '__bos_scroll:';
    var PREV_KEY = '__bos_prev_url';
    var CURRENT_KEY = '__bos_current_url';
    var SKIP_RESTORE = /(?:^|[?&])(task_highlight|highlight|hl|month|scroll_to|scroll)(?:=|&|$)/.test(location.search);
    var lastKnownY = 0;
    var leaving = false;

    function currentY() {
        return window.scrollY || window.pageYOffset || document.documentElement.scrollTop || 0;
    }

    function scrollKey() {
        return SCROLL_PREFIX + location.pathname;
    }

    function saveState() {
        try {
            var y = Math.round(currentY());
            if (y === 0 && lastKnownY > 0) y = lastKnownY;
            sessionStorage.setItem(scrollKey(), String(y));
            sessionStorage.setItem(CURRENT_KEY, location.href);
        } catch (e) {
            /* 隐私模式 / 存储满时静默失败，不影响页面 */
        }
    }

    function restoreScroll() {
        if (SKIP_RESTORE || location.hash) return;
        var raw = null;
        try { raw = sessionStorage.getItem(scrollKey()); } catch (e) { return; }
        var y = parseInt(raw, 10);
        if (!y || y < 1) return;

        var apply = function () {
            try { window.scrollTo(0, y); } catch (e) { /* ignore */ }
        };
        /* v17.9.39.1：先按瞬时滚动落位，再看是否真的到位。
           旧版固定 120ms / 350ms 各补一次，页面会先在上方画一帧再跳下去，
           长列表上看起来就是“闪一下/跳一下”。只有高度还没撑开时才补一次复位。 */
        apply();
        requestAnimationFrame(apply);
        setTimeout(function () {
            if (Math.abs(currentY() - y) > 4 && (document.documentElement.scrollHeight - window.innerHeight) >= y) {
                apply();
            }
        }, 180);
    }

    /* 记录“从哪一页来”。表单提交到同一 URL 时不覆盖上一页。 */
    try {
        var previousCurrent = sessionStorage.getItem(CURRENT_KEY);
        if (previousCurrent && previousCurrent !== location.href) {
            sessionStorage.setItem(PREV_KEY, previousCurrent);
        }
        sessionStorage.setItem(CURRENT_KEY, location.href);
    } catch (e) { /* ignore */ }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { setTimeout(restoreScroll, 0); });
    } else {
        setTimeout(restoreScroll, 0);
    }

    window.addEventListener('pagehide', function () {
        /* 页面卸载时浏览器可能已把滚动位置归零，0 不覆盖之前有效的位置。 */
        if (currentY() > 0) saveState();
    });
    window.addEventListener('beforeunload', function () {
        if (currentY() > 0) saveState();
    });

    /* 点击/提交是导航前的最后时机，先把当前位置落盘，避免快速点击时丢位置。 */
    document.addEventListener('click', function (e) {
        if (e.target && e.target.closest && e.target.closest('a,button')) {
            leaving = true;
            saveState();
            setTimeout(function () { leaving = false; }, 800);
        }
    }, true);
    document.addEventListener('submit', function () {
        leaving = true;
        saveState();
        setTimeout(function () { leaving = false; }, 800);
    }, true);

    var scrollSaveTimer = 0;
    window.addEventListener('scroll', function () {
        lastKnownY = Math.round(currentY());
        if (leaving) return;
        /* 滚动时不要每一帧都写 sessionStorage，200ms 落一次足够，
           避免长列表滚动时同步存储拖慢主线程。 */
        if (scrollSaveTimer) return;
        scrollSaveTimer = setTimeout(function () {
            scrollSaveTimer = 0;
            saveState();
        }, 200);
    }, { passive: true });

    /* 返回链接：只做“上一页同路径”的窄条件改写，避免误伤普通导航 */
    document.addEventListener('click', function (e) {
        var a = e.target && e.target.closest ? e.target.closest('a') : null;
        if (!a) return;
        if (a.target && a.target !== '_self') return;
        if (a.hasAttribute('data-no-history-back')) return;

        var href = a.getAttribute('href') || '';
        if (!href || href.charAt(0) === '#' || /^javascript:/i.test(href)) return;

        var label = (a.textContent || '').replace(/^[\s\u2190\u2191\u2192\u2193\u00ab\u00bb\u2039\u203a]+/, '');
        if (label.indexOf('返回') !== 0) return;

        var previous = null;
        try { previous = sessionStorage.getItem(PREV_KEY); } catch (err) { return; }
        if (!previous || previous === location.href) return;

        var previousUrl;
        var targetUrl;
        try {
            previousUrl = new URL(previous, location.href);
            targetUrl = new URL(href, location.href);
        } catch (err) {
            return;
        }
        if (previousUrl.origin !== location.origin || targetUrl.origin !== location.origin) return;
        if (previousUrl.pathname !== targetUrl.pathname) return;

        e.preventDefault();
        saveState();
        /* 服务端返回链接可能追加了高亮/月份等提示参数；回退到上一页完整 URL 时不能把它们丢掉，
           否则“返回后高亮刚看的记录”“WBS 返回保留月份”会被这里的窄改写覆盖。 */
        var finalUrl = new URL(previousUrl.href);
        ['hl', 'highlight', 'month'].forEach(function (key) {
            if (targetUrl.searchParams.has(key)) finalUrl.searchParams.set(key, targetUrl.searchParams.get(key));
            else finalUrl.searchParams.delete(key);
        });
        location.href = finalUrl.href;
    }, true);
})();
