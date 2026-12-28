/* v17.10.0.5 上传/下载等待反馈 + 草稿恢复 + 下载防重复
 * 背景：服务端收发热数据并不慢（本机 28MB 上传 0.3s），但大附件经内网/无线传输时
 * 页面完全没有反馈——表单整页提交点完就静止，用 fetch 上传又拿不到进度事件。
 * 这里做两件事，不改任何后端接口：
 *   1) 所有带文件的表单提交，自动加一个「正在上传…」浮层并禁用提交按钮，防止重复点；
 *   2) 需要真实百分比的入口（WBS 产出物）用 window.TransferUI.upload()，走 XHR 的 upload 进度。
 *
 * v17.10.0.5 新增两条，都只在前端，不改后端接口：
 *   3) 草稿恢复：上传附件、删除附件、保存校验不通过都会整页重载，页面上还没提交的
 *      文字（实现方案、测试方案、验收标准、执行说明…）会被服务端渲染的旧值覆盖。
 *      提交前把当前页面所有可编辑字段暂存到 sessionStorage，重载后原样填回，
 *      并提示「已恢复刚才填写但未保存的内容」。成功保存时服务端渲染值本来就等于
 *      提交值，填回是空操作，不会产生重复内容。
 *   4) 下载防重复：附件类链接点击后 15 秒内再点会被拦下并提示。大文件在浏览器里
 *      「进度条走完」后仍要等几秒杀毒/校验才显示完成，这期间重复点会重复下载。
 */
(function () {
  if (window.TransferUI) return;

  var box = null, bar = null, txt = null, sub = null, timer = null;

  function ensureBox() {
    if (box) return;
    box = document.createElement('div');
    box.id = 'transferUiBox';
    box.style.cssText = 'position:fixed;right:24px;bottom:24px;z-index:12000;width:320px;background:#fff;'
      + 'border:1px solid #dbe3ef;border-radius:10px;box-shadow:0 12px 32px rgba(15,23,42,.18);'
      + 'padding:12px 14px;font-size:13px;color:#334155;display:none;';
    var head = document.createElement('div');
    head.style.cssText = 'display:flex;align-items:center;gap:8px;margin-bottom:8px;';
    var icon = document.createElement('span');
    icon.textContent = '⏳';
    icon.style.cssText = 'font-size:14px;';
    txt = document.createElement('div');
    txt.style.cssText = 'flex:1;font-weight:600;color:#1e293b;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    txt.textContent = '正在上传…';
    head.appendChild(icon); head.appendChild(txt);
    var track = document.createElement('div');
    track.style.cssText = 'height:6px;background:#eef2f7;border-radius:3px;overflow:hidden;';
    bar = document.createElement('div');
    bar.style.cssText = 'height:100%;width:0%;background:#2563eb;border-radius:3px;transition:width .18s linear;';
    track.appendChild(bar);
    sub = document.createElement('div');
    sub.style.cssText = 'margin-top:7px;font-size:12px;color:#64748b;';
    sub.textContent = '请不要关闭页面';
    box.appendChild(head); box.appendChild(track); box.appendChild(sub);
    document.body.appendChild(box);
  }

  function show(title, subText, percent) {
    ensureBox();
    if (timer) { clearTimeout(timer); timer = null; }
    box.style.display = 'block';
    txt.textContent = title || '正在上传…';
    sub.textContent = subText || '请不要关闭页面';
    bar.style.width = (typeof percent === 'number' ? Math.max(0, Math.min(100, percent)) : 0) + '%';
  }

  function update(percent, subText) {
    if (!box) return;
    if (typeof percent === 'number') bar.style.width = Math.max(0, Math.min(100, percent)) + '%';
    if (subText) sub.textContent = subText;
  }

  function hide(delay) {
    if (!box) return;
    timer = setTimeout(function () { box.style.display = 'none'; }, delay || 0);
  }

  function human(n) {
    n = n || 0;
    if (n < 1024) return n + 'B';
    if (n < 1024 * 1024) return (n / 1024).toFixed(0) + 'KB';
    if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + 'MB';
    return (n / 1024 / 1024 / 1024).toFixed(2) + 'GB';
  }

  /* XHR 上传：带真实百分比。opts.onOk(responseText) / opts.onErr(msg) */
  function upload(url, formData, opts) {
    opts = opts || {};
    var f = formData.get && formData.get('file');
    show('正在上传：' + (opts.label || (f && f.name) || '文件'),
      human(f && f.size) + (f ? ' · 0%' : ''), 0);
    var xhr = new XMLHttpRequest();
    xhr.open('POST', url, true);
    if (xhr.upload) {
      xhr.upload.onprogress = function (e) {
        if (!e.lengthComputable) return;
        var pct = Math.round(e.loaded / e.total * 100);
        show('正在上传：' + (opts.label || (f && f.name) || '文件'),
          human(e.loaded) + ' / ' + human(e.total) + ' · ' + pct + '%', pct);
      };
    }
    xhr.onload = function () {
      var data = null;
      try { data = JSON.parse(xhr.responseText || '{}'); } catch (e) { data = null; }
      // opts.raw：接口返回的不是 JSON（例如重定向/HTML），只按 HTTP 状态判定成败
      var good = xhr.status >= 200 && xhr.status < 300
        && (opts.raw ? true : (data && data.ok !== false));
      if (good) {
        update(100, opts.doneText || '已完成，正在刷新…');
        hide(opts.keepVisible ? 0 : 600);
        if (opts.onOk) opts.onOk(data, xhr);
      } else {
        hide(0);
        var msg = (data && data.msg) || ('上传失败（HTTP ' + xhr.status + '）');
        if (opts.onErr) opts.onErr(msg); else alert(msg);
      }
    };
    xhr.onerror = function () {
      hide(0);
      var msg = '上传失败，请检查网络后重试';
      if (opts.onErr) opts.onErr(msg); else alert(msg);
    };
    xhr.send(formData);
    return xhr;
  }

  /* 表单整页提交：加浮层 + 禁用提交按钮（不阻止提交，不改后端） */
  function bindForms(root) {
    (root || document).querySelectorAll('form').forEach(function (fm) {
      if (fm.dataset.transferBound === '1') return;
      fm.dataset.transferBound = '1';
      fm.addEventListener('submit', function () {
        var files = [];
        fm.querySelectorAll('input[type=file]').forEach(function (inp) {
          if (inp.files) { for (var i = 0; i < inp.files.length; i++) files.push(inp.files[i]); }
        });
        if (!files.length) return;
        var total = files.reduce(function (a, f) { return a + (f.size || 0); }, 0);
        var name = files.length === 1 ? files[0].name : (files[0].name + ' 等 ' + files.length + ' 个文件');
        show('正在上传：' + name, human(total) + ' · 上传中请稍候，不要关闭或刷新页面');
        fm.querySelectorAll('button[type=submit], input[type=submit]').forEach(function (b) {
          b.disabled = true;
          b.dataset.oldText = b.textContent || b.value || '';
          if (b.tagName === 'INPUT') b.value = '上传中…'; else b.textContent = '上传中…';
        });
      });
    });
  }


  /* ---------- v17.10.0.5 轻提示 ---------- */
  var toastEl = null, toastTimer = null;
  function toast(msg, ms) {
    if (!toastEl) {
      toastEl = document.createElement('div');
      toastEl.id = 'transferToast';
      /* v17.10.0.6：轻提示放正上方居中，右下角容易被忽略 */
      toastEl.style.cssText = 'position:fixed;left:50%;top:16px;transform:translateX(-50%);z-index:13000;'
        + 'max-width:min(600px,calc(100vw - 40px));text-align:center;'
        + 'background:#1f2a3d;color:#fff;font-size:13px;line-height:1.5;padding:10px 16px;border-radius:8px;'
        + 'box-shadow:0 10px 26px rgba(15,23,42,.28);opacity:0;transition:opacity .18s;pointer-events:none;';
      document.body.appendChild(toastEl);
    }
    toastEl.textContent = msg;
    toastEl.style.opacity = '1';
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.style.opacity = '0'; }, ms || 5000);
  }

  /* ---------- v17.10.0.5 草稿暂存 / 恢复 ---------- */
  var DRAFT_PREFIX = 'tu_draft:';
  var SKIP_TYPES = { file: 1, password: 1, hidden: 1, submit: 1, button: 1, image: 1, reset: 1 };

  function snapshotDraft(form) {
    try {
      var fields = {};
      document.querySelectorAll('input[name],textarea[name],select[name]').forEach(function (el) {
        var t = (el.type || '').toLowerCase();
        if (el.disabled || el.readOnly) return;
        if (SKIP_TYPES[t]) return;
        if (t === 'checkbox' || t === 'radio') { if (!el.checked) return; }
        fields[el.name] = el.value;
      });
      var key = DRAFT_PREFIX + location.pathname;
      var sent = [];
      if (form && form.elements) {
        Array.prototype.forEach.call(form.elements, function (el) {
          if (el.name) sent.push(el.name);
        });
      }
      var payload = JSON.stringify({ ts: Date.now(), y: window.scrollY || 0, f: fields, s: sent });
      sessionStorage.setItem(key, payload);
      // 如果是 ajax 表单（页面不跳转），8 秒后自动清掉，避免以后误填回旧草稿
      setTimeout(function () {
        try { if (sessionStorage.getItem(key) === payload) sessionStorage.removeItem(key); } catch (e) {}
      }, 8000);
    } catch (e) {}
  }

  function restoreDraft() {
    var key = DRAFT_PREFIX + location.pathname, raw = null;
    try { raw = sessionStorage.getItem(key); sessionStorage.removeItem(key); } catch (e) { return; }
    if (!raw) return;
    var d = null;
    try { d = JSON.parse(raw); } catch (e) { return; }
    if (!d || !d.ts || Date.now() - d.ts > 180000) return;
    // 提交成功时服务端已经把提交过的字段存下来了，这时只补回「没被提交」的其它正文，
    // 否则会把刚保存的那段话又填回输入框（例如缺陷页保存进展后重复提交）。
    // 出现错误提示说明这次没存成功，全部字段都补回。
    var hasError = !!document.querySelector('.flash-error, .flash-rejected, .flash-warning');
    var sent = {};
    if (!hasError) (d.s || []).forEach(function (n) { sent[n] = 1; });
    var restored = 0;
    Object.keys(d.f || {}).forEach(function (name) {
      if (sent[name]) return;
      var els = document.getElementsByName(name);
      if (!els || els.length !== 1) return;   // 同名多控件（多行表格）不猜，避免填错行
      var el = els[0], t = (el.type || '').toLowerCase();
      if (el.disabled || el.readOnly || SKIP_TYPES[t]) return;
      if (t === 'checkbox' || t === 'radio') return;
      var v = d.f[name];
      if (el.tagName === 'SELECT') {
        var ok = false;
        for (var i = 0; i < el.options.length; i++) { if (el.options[i].value === v) { ok = true; break; } }
        if (!ok) return;
      }
      if (el.value !== v) { el.value = v; restored++; }
    });
    if (restored) toast('已恢复刚才填写但未保存的内容，确认无误后再继续操作', 6500);
    if (d.y) window.scrollTo(0, d.y);
  }

  /* ---------- v17.10.0.5 下载防重复 ---------- */
  var dlPrev = {};
  function isDownloadLink(a) {
    if (a.dataset && a.dataset.noDlGuard) return false;
    var href = a.getAttribute('href') || '';
    if (!href || href.charAt(0) === '#') return false;
    if (a.hasAttribute('download')) return true;
    var path = href.split('?')[0];
    if (/\.(zip|xlsx|xls|docx|doc|pdf|csv|txt|png|jpe?g|gif|7z|rar|pptx|md)$/i.test(path)) return true;
    // 只认明确的下载路由；/file_center/files/<id> 这类详情页不能误判成下载
    if (/(download|artifact|scheme_file|bundle|backup|report_file|export|attachment)/i.test(href)) return true;
    return /\/files\/[^/]+\.[a-z0-9]{2,5}$/i.test(path);
  }
  function dlName(a) {
    var n = (a.getAttribute('download') || '').trim();
    if (!n) {
      var href = a.getAttribute('href') || '';
      var seg = decodeURIComponent(href.split('?')[0].split('/').pop() || '');
      if (/\.(zip|xlsx|xls|docx|doc|pdf|csv|txt|png|jpe?g|gif|7z|rar|pptx|md)$/i.test(seg)) n = seg;
    }
    if (!n) n = (a.textContent || '').trim();
    if (!n || n.length > 40) n = '文件';
    return n;
  }
  var ARCHIVE_RE = /\.(zip|7z|rar|tar|gz)$/i;
  function guardWindow(href) {
    // 压缩包在浏览器进度条走完后还要过一次本地安全扫描（杀毒会解包逐项扫），
    // 用户实测 27MB 安装包要等 30 秒左右，所以压缩包的防重复窗口放宽到 90 秒
    return ARCHIVE_RE.test(decodeURIComponent(href || '')) ? 90000 : 15000;
  }
  function bindDownloadGuard() {
    document.addEventListener('click', function (e) {
      var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
      if (!a || !isDownloadLink(a)) return;
      var key = a.href, now = Date.now(), last = dlPrev[key] || 0;
      if (now - last < guardWindow(a.href)) {
        e.preventDefault();
        e.stopPropagation();
        toast('下载已在进行中：' + dlName(a) + '，请等浏览器提示「已完成」再操作，不用重复点', 8000);
        return;
      }
      dlPrev[key] = now;
      if (ARCHIVE_RE.test(decodeURIComponent(a.href || ''))) {
        toast('已开始下载：' + dlName(a) + '（压缩包进度条走完 ≠ 下载完成，本地安全扫描还要 10~40 秒，请勿重复点击）', 12000);
      } else {
        toast('已开始下载：' + dlName(a) + '（如进度条走完仍无提示，请稍等几秒，勿重复点击）', 7000);
      }
    }, true);
  }

  window.TransferUI = {
    show: show, update: update, hide: hide, human: human,
    upload: upload, bindForms: bindForms, toast: toast
  };

  // 任何表单提交前先暂存草稿：上传/删除/校验失败导致整页重载时，正文还能填回来
  document.addEventListener('submit', function (e) {
    if (e.target && e.target.tagName === 'FORM') snapshotDraft(e.target);
  }, true);

  bindDownloadGuard();

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { bindForms(document); restoreDraft(); });
  } else {
    bindForms(document); restoreDraft();
  }
  // SPA 式局部替换后可能出现新的表单
  window.addEventListener('load', function () { bindForms(document); });
})();
