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
    // v17.11.4.8：只安装一次。SPA 换页会重新执行脚本，重复安装会把
    // scroll/pagehide/beforeunload/click 监听成倍叠加（实测切 10 次后 click 监听 80 个）。
    if (window.BosPageState) { return; }

    var SCROLL_PREFIX = '__bos_scroll:';
    var PREV_KEY = '__bos_prev_url';
    var CURRENT_KEY = '__bos_current_url';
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

    /* 记录“从哪一页来”。表单提交到同一 URL 时不覆盖上一页。
       v17.11.4.8：抽成 track(url)，SPA 换页后由 spa-nav 的 spa:navigated 事件再调一次，
       这样「返回」链接改写依赖的上一页地址仍然准确，而监听器只注册一套。 */
    function track(url) {
        try {
            var now = String(url || location.href);
            var previousCurrent = sessionStorage.getItem(CURRENT_KEY);
            if (previousCurrent && previousCurrent !== now) {
                sessionStorage.setItem(PREV_KEY, previousCurrent);
            }
            sessionStorage.setItem(CURRENT_KEY, now);
        } catch (e) { /* ignore */ }
    }

    /* 记录“从哪一页来”。表单提交到同一 URL 时不覆盖上一页。 */
    track();
    document.addEventListener('spa:navigated', function (e) {
        track(e && e.detail ? e.detail.url : '');
    });

    /* v17.9.44.0：滚动恢复统一收到 base.html 的同步脚本里（首屏绘制前落位）。
       这里只负责保存位置和「返回」链接改写，避免两套逻辑各自滚一次造成跳动。 */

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
        try { sessionStorage.setItem('__bos_restore_next', finalUrl.href); } catch (err) {}
        /* 点「返回」= 用户主动离开，未保存的正文仍要由离页守卫拦（这里不做豁免）。 */
        location.href = finalUrl.href;
    }, true);

    window.BosPageState = { track: track, saveState: saveState };
})();
