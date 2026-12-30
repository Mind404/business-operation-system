/* v17.9.45.1 —— 站内切页改为「内容区局部切换」
 *
 * 为什么做：40~44 期一直把闪屏当样式问题修，实测下来根因是每次点导航都整页重载——
 *   ① 服务端整页渲染，首字节 0.8~1.5s；② 浏览器拿到 HTML 后先画出新页面的空壳
 *   （顶栏 + 侧栏 + 灰底），正文空着，等解析完再一次性填进去；③ Firefox 不执行
 *   speculationrules 预渲染，44.1 的悬停预渲染对它完全无效。
 *   表现出来就是「点一下先没反应，然后整块内容跳出来」。
 *
 * 做法：点站内链接时后台取页面，只替换 .content-body、页面标题、页面级动作区、
 *   页面级 <style>/<script> 区；侧栏、顶栏、全局搜索框、滚动容器都不重建，
 *   所以不存在空壳一闪、也不会跳回顶部。
 *
 * 兜底：任何异常（非 HTML、会话过期、结构不符、网络失败）立刻回退成整页跳转，
 *   行为与改造前一致，不会把用户卡在原地。
 */
(function () {
    'use strict';
    if (window.__bosSpaNav) return;
    window.__bosSpaNav = true;
    if (!window.fetch || !window.DOMParser || !window.history || !history.pushState) return;

    var MAIN = 'main.main-content';
    var BODY = '.content-body';
    var CACHE_TTL = 10000;
    var cache = new Map();
    var busy = false;
    var bar = null;
    /* 当前这份文档实际显示的是哪个 URL。整页加载时等于 location.href，
       局部切换成功后跟着更新——后退时靠它分辨「要重新取」还是「已经是这一页」。 */
    var appliedUrl = location.href;

    function q(sel, root) { return (root || document).querySelector(sel); }

    /* ---------------------------------------------------------------- 进度条 */
    function ensureBar() {
        if (bar) return bar;
        var style = document.createElement('style');
        style.textContent = '#bosSpaBar{position:fixed;top:0;left:0;height:2px;width:0;' +
            'background:#2563eb;z-index:2147483000;opacity:0;pointer-events:none;' +
            'transition:width .18s ease,opacity .2s ease}' +
            '#bosSpaBar.on{opacity:1}';
        document.head.appendChild(style);
        bar = document.createElement('div');
        bar.id = 'bosSpaBar';
        document.body.appendChild(bar);
        return bar;
    }
    function barStart() {
        var b = ensureBar();
        b.classList.add('on');
        b.style.width = '12%';
        setTimeout(function () { if (busy) b.style.width = '58%'; }, 160);
    }
    function barEnd() {
        if (!bar) return;
        bar.style.width = '100%';
        setTimeout(function () { bar.classList.remove('on'); bar.style.width = '0'; }, 160);
    }

    /* ------------------------------------------------------------ 链接是否接管 */
    function linkTarget(a) {
        var href = a.getAttribute('href');
        if (!href || href.charAt(0) === '#') return null;
        if (/^(javascript:|mailto:|tel:|blob:|data:)/i.test(href)) return null;
        var u;
        try { u = new URL(href, location.href); } catch (e) { return null; }
        if (u.origin !== location.origin) return null;
        var p = u.pathname;
        if (p === '/logout') return null;
        if (p.indexOf('/plugin-shell') === 0) return null;          // iframe 宿主页，整页更稳
        if (u.search.indexOf('embed=1') >= 0) return null;           // 嵌入模式沿用整页
        if (/\.(pdf|zip|xlsx|xls|docx|doc|csv|txt|json|log|png|jpe?g|gif|svg|ico)$/i.test(p)) return null;
        if (u.href === location.href) return null;                   // 点当前页不重载
        return u;
    }

    function usable(a) {
        if (!a || !a.getAttribute) return false;
        if (a.target && a.target !== '_self') return false;
        if (a.hasAttribute('download')) return false;
        if (a.getAttribute('data-spa') === 'off') return false;
        if (a.closest && a.closest('[data-no-spa]')) return false;
        return !!linkTarget(a);
    }

    /* ---------------------------------------------------------------- 取页面 */
    function fetchPage(url) {
        var hit = cache.get(url);
        if (hit && Date.now() - hit.t < CACHE_TTL) {
            cache.delete(url);
            return Promise.resolve(hit.html);
        }
        return fetch(url, {
            credentials: 'same-origin',
            redirect: 'follow',
            headers: { 'X-Requested-With': 'bos-spa' }
        }).then(function (r) {
            var ct = (r.headers.get('content-type') || '').toLowerCase();
            if (!r.ok) throw new Error('status ' + r.status);
            if (ct.indexOf('text/html') < 0) throw new Error('not html');
            if (/\/login(\?|$)/.test(r.url)) throw new Error('login');
            return r.text();
        });
    }

    /* ------------------------------------------------- 执行被换进来的内联脚本
       innerHTML 插入的 <script> 不会执行，必须按原顺序重建。
       同时把脚本里注册的 DOMContentLoaded 回调兜住：文档早就 ready 了，
       不兜的话首页工作台这类「ready 后初始化」的页面切回来会少一块。 */
    function runScripts(root) {
        runScriptNodes([].slice.call(root.querySelectorAll('script')));
    }

    /* v17.11.4.8：只执行“这次真正换进来”的脚本。
       旧实现 syncRegion 末尾是 runScripts(curRoot)，换样式区时 curRoot=document.head、
       换页脚本区时 curRoot=document.body，等于把整个 head 的 7 个全局模块、整个 body
       的页面脚本再执行一遍：一次换页里页面脚本跑两次（正文区一次 + 这里一次），
       全局模块被重装（FormDraft 被重新定义、page-state/app.js 重复挂监听）。 */
    function runScriptsIn(nodes) {
        var list = [];
        nodes.forEach(function (n) {
            if (!n || n.nodeType !== 1) { return; }
            if (n.tagName === 'SCRIPT') { list.push(n); return; }
            if (n.querySelectorAll) {
                [].slice.call(n.querySelectorAll('script')).forEach(function (x) { list.push(x); });
            }
        });
        runScriptNodes(list);
    }

    function runScriptNodes(scripts) {
        if (!scripts.length) return;
        var captured = [];
        var origAdd = document.addEventListener;
        document.addEventListener = function (type, fn, opt) {
            if (type === 'DOMContentLoaded' && typeof fn === 'function') {
                captured.push(fn);
                return;
            }
            return origAdd.call(document, type, fn, opt);
        };
        var i = 0;
        var finished = false;
        function finish() {
            if (finished) return;
            finished = true;
            document.addEventListener = origAdd;
            captured.forEach(function (fn) {
                setTimeout(function () {
                    try { fn.call(document, new Event('DOMContentLoaded')); } catch (e) {}
                }, 0);
            });
        }
        function next() {
            if (i >= scripts.length) { finish(); return; }
            var old = scripts[i++];
            var s = document.createElement('script');
            for (var k = 0; k < old.attributes.length; k++) {
                s.setAttribute(old.attributes[k].name, old.attributes[k].value);
            }
            s.textContent = old.textContent;
            try {
                if (old.src) {
                    s.async = false;
                    s.onload = s.onerror = function () { next(); };
                    old.parentNode.replaceChild(s, old);
                } else {
                    old.parentNode.replaceChild(s, old);
                    next();
                }
            } catch (e) {
                next();
            }
        }
        next();
    }

    /* --------------------------------- 页面级 <style>/<script> 区（模板里带注释标记） */
    function markers(parent, name) {
        var start = null, end = null;
        if (!parent) return { start: null, end: null };
        for (var i = 0; i < parent.childNodes.length; i++) {
            var n = parent.childNodes[i];
            if (n.nodeType !== 8) continue;
            var v = (n.nodeValue || '').trim();
            if (v === name + ':start') start = n;
            else if (v === name + ':end') end = n;
        }
        return { start: start, end: end };
    }

    function collectBetween(start, end) {
        var out = [];
        if (!start || !end) return out;
        var n = start.nextSibling;
        while (n && n !== end) { out.push(n); n = n.nextSibling; }
        return out;
    }

    function syncRegion(name, newDoc, curRoot, newRoot) {
        var cur = markers(curRoot, name);
        if (!cur.start || !cur.end) return;
        var src = markers(newRoot, name);
        var incoming = src.start ? collectBetween(src.start, src.end) : [];
        collectBetween(cur.start, cur.end).forEach(function (n) {
            if (n.parentNode) n.parentNode.removeChild(n);
        });
        var frag = document.createDocumentFragment();
        var added = [];
        incoming.forEach(function (n) {
            var node = document.importNode(n, true);
            added.push(node);
            frag.appendChild(node);
        });
        curRoot.insertBefore(frag, cur.end);
        runScriptsIn(added);
    }

    /* ------------------------------------------------------------ 侧栏选中态 */
    function syncActive(newDoc) {
        var curItems = document.querySelectorAll('.nav-item');
        var newItems = newDoc.querySelectorAll('.nav-item');
        if (!curItems.length || curItems.length !== newItems.length) return;
        for (var i = 0; i < curItems.length; i++) {
            if (newItems[i].classList.contains('active')) curItems[i].classList.add('active');
            else curItems[i].classList.remove('active');
        }
    }

    /* ------------------------------------------------------------ 替换页面主体 */
    function applyDoc(doc) {
        var curMain = q(MAIN);
        var newMain = q(MAIN, doc);
        if (!curMain || !newMain) return false;
        var curBody = q(BODY, curMain);
        var newBody = q(BODY, newMain);
        if (!curBody || !newBody) return false;

        // 0) 先换页面级样式，避免正文按旧字号先画一遍再重排
        syncRegion('bos:page-style', doc, document.head, doc.head);

        // 1) 标题 + 页面级动作按钮（全局搜索框原地不动，避免丢掉它的监听）
        var curH2 = q('.page-header h2', curMain);
        var newH2 = q('.page-header h2', newMain);
        if (curH2 && newH2) curH2.innerHTML = newH2.innerHTML;

        var curAct = q('.page-header .header-actions', curMain);
        var newAct = q('.page-header .header-actions', newMain);
        if (curAct && newAct) {
            curAct.innerHTML = newAct.innerHTML;
            runScripts(curAct);
        }

        // 2) 正文
        curBody.innerHTML = newBody.innerHTML;
        runScripts(curBody);

        // 3) 页面级脚本区（admin_ai 这类用 {% block scripts %} 的页面）
        syncRegion('bos:page-script', doc, document.body, doc.body);

        // 4) 侧栏高亮
        syncActive(doc);

        // 5) 让蹲在 body 上的浮动条跟着页面走
        Array.prototype.forEach.call(
            document.querySelectorAll('body > .form-draft-dock, body > .form-draft-toast'),
            function (n) { n.parentNode.removeChild(n); }
        );

        // 6) 通知其它脚本重新绑定新插入的节点
        try { if (window.bosBindPage) window.bosBindPage(); } catch (e) {}
        /* v17.11.4.8：换页后必须重跑的状态钩子，改为显式调用
           （以前靠全局模块被重新执行一遍间接实现，代价是监听器与定时器成倍增长） */
        try { if (window.FormDraft && window.FormDraft.track) window.FormDraft.track(); } catch (e) {}
        try { if (window.TransferUI && window.TransferUI.bindForms) window.TransferUI.bindForms(curBody); } catch (e) {}
        /* page-state 的 track 挂在 spa:navigated 上（要等 pushState/replaceState 之后 URL 才准） */
        try { if (window.__bosPasteScan) window.__bosPasteScan(); } catch (e) {}
        return true;
    }

    /* v17.9.53.4：把「用一份新文档替换内容区」的能力开放给同页的表单提交（引用/移除用例等）复用，
       这样 POST 之后也能局部换页、原地不动，不必整页重载再被锚点弹回顶部。 */
    window.__bosSpaApply = function (doc) {
        try { return applyDoc(doc); } catch (e) { return false; }
    };

    /* ---------------------------------------------------------------- 主流程 */
    function navigate(url, opts) {
        opts = opts || {};
        if (busy) return;
        busy = true;
        barStart();
        var from = location.href;

        fetchPage(url).then(function (html) {
            var doc = new DOMParser().parseFromString(html, 'text/html');
            if (!applyDoc(doc)) throw new Error('shape');
            if (doc.title) document.title = doc.title;
            if (opts.push !== false) {
                try { history.replaceState({ bos: 1, y: window.scrollY, u: from }, '', from); } catch (e) {}
                history.pushState({ bos: 1, y: 0, u: url }, '', url);
            }
            appliedUrl = location.href;
            var keepScroll = opts.keepScroll;
            if (typeof keepScroll === 'undefined') {
                keepScroll = samePathWithoutPage(url, from);
            }
            if (opts.restoreY) window.scrollTo(0, opts.restoreY);
            else if (!keepScroll) window.scrollTo(0, 0);
            document.dispatchEvent(new CustomEvent('spa:navigated', { detail: { url: url } }));
        }).catch(function () {
            // 兜底：退回整页加载（走统一出口，避免“刚确认离开又被浏览器拦一次”）
            if (window.BosSave && window.BosSave.leave) { window.BosSave.leave(url); }
            else { location.href = url; }
        }).then(function () {
            busy = false;
            barEnd();
        });
    }

    function samePathWithoutPage(next, cur) {
        try {
            var a = new URL(next, location.href);
            var b = new URL(cur, location.href);
            if (a.pathname !== b.pathname) return false;
            if (a.search.indexOf('page=') >= 0) return false;
            return true;                                // 同路径换筛选/页签：保持滚动位置
        } catch (e) { return false; }
    }

    /* ---------------------------------------------------------------- 事件绑定 */
    document.addEventListener('click', function (e) {
        if (e.defaultPrevented || e.button !== 0) return;
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!a || !usable(a)) return;
        var u = linkTarget(a);
        if (!u) return;
        e.preventDefault();
        navigate(u.href);
    }, false);

    window.addEventListener('popstate', function (e) {
        var st = e.state;
        if (!st || !st.bos) return;                    // 不是本站局部切换产生的历史项，交给浏览器
        /* 后退到的是「另一个文档」时，浏览器自己已经把整页加载好了，
           这时再取一次会造成同一页换两遍（看起来又闪一下），只还原滚动即可。 */
        if (st.u && st.u === appliedUrl) {
            if (st.y) window.scrollTo(0, st.y);
            return;
        }
        navigate(location.href, { push: false, restoreY: st.y || 0 });
    });

    /* v17.9.54.2：有表单提交（增删改）之后，之前预取/缓存的页面快照一律作废，
       避免回到同一 URL 时把改动前的内容复原出来。 */
    document.addEventListener('submit', function () { cache.clear(); }, true);

    /* 悬停侧栏时先取页面（Firefox/Safari 也能吃到，不依赖 speculationrules） */
    var hoverTimer = null;
    document.addEventListener('mouseover', function (e) {
        var a = e.target && e.target.closest ? e.target.closest('.nav-menu a.nav-item, a[data-spa-prefetch]') : null;
        if (!a || !usable(a)) return;
        var u = linkTarget(a);
        if (!u) return;
        clearTimeout(hoverTimer);
        hoverTimer = setTimeout(function () {
            if (cache.has(u.href)) return;
            fetchPage(u.href).then(function (html) {
                if (cache.size > 20) cache.clear();
                cache.set(u.href, { html: html, t: Date.now() });
            }).catch(function () {});
        }, 90);
    }, false);

    window.bosSpaNav = { navigate: navigate };
})();
