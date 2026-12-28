/* v17.10.0.3 上传/下载等待反馈
 * 背景：服务端收发热数据并不慢（本机 28MB 上传 0.3s），但大附件经内网/无线传输时
 * 页面完全没有反馈——表单整页提交点完就静止，用 fetch 上传又拿不到进度事件。
 * 这里做两件事，不改任何后端接口：
 *   1) 所有带文件的表单提交，自动加一个「正在上传…」浮层并禁用提交按钮，防止重复点；
 *   2) 需要真实百分比的入口（WBS 产出物）用 window.TransferUI.upload()，走 XHR 的 upload 进度。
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

  window.TransferUI = {
    show: show, update: update, hide: hide, human: human,
    upload: upload, bindForms: bindForms
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { bindForms(document); });
  } else {
    bindForms(document);
  }
  // SPA 式局部替换后可能出现新的表单
  window.addEventListener('load', function () { bindForms(document); });
})();
