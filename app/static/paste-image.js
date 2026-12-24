/* v17.9.40.0 文本框贴图：textarea[data-paste-img] 里 Ctrl+V 截图/图片 → 先上传再插 [图N] */
(function () {
  var MAX = 5 * 1024 * 1024;
  var MAXN = 5;
  var TYPES = { 'image/png': 1, 'image/jpeg': 1, 'image/gif': 1, 'image/webp': 1 };

  function hiddenFor(ta) {
    var name = (ta.getAttribute('name') || '') + '__paste';
    if (!name || name === '__paste') { return null; }
    var form = ta.form || document;
    var box = form.querySelector('input[type="hidden"][name="' + name + '"]');
    if (box) { return box; }
    // v17.9.53.2：字段用 form="xx" 属性挂到空表单上时，ta.form 里没有子节点，上面的查找必然落空；
    // 改为全文档找同一个 form 目标上的 hidden，避免新建一个不参与提交的 hidden 导致贴图 token 丢失。
    var fa = ta.getAttribute('form');
    var all = document.querySelectorAll('input[type="hidden"][name="' + name + '"]');
    for (var i = 0; i < all.length; i++) {
      if (fa ? all[i].getAttribute('form') === fa : all[i].form === ta.form) { return all[i]; }
    }
    box = document.createElement('input');
    box.type = 'hidden';
    box.name = name;
    box.value = '';
    if (fa) { box.setAttribute('form', fa); }
    // 放在 textarea 后面，保证随表单一起提交；不在 form 里时放到最近 form
    ta.parentNode.insertBefore(box, ta.nextSibling);
    return box;
  }

  function stripFor(ta) {
    if (ta.__pasteStrip) { return ta.__pasteStrip; }
    var strip = document.createElement('div');
    strip.className = 'qt-paste-strip';
    ta.parentNode.insertBefore(strip, ta.nextSibling);
    ta.__pasteStrip = strip;
    return strip;
  }

  function tokens(box) {
    return (box.value || '').split(/[,，\s]+/).filter(Boolean);
  }

  function paintStrip(ta, box) {
    var strip = stripFor(ta);
    var list = tokens(box);
    strip.innerHTML = '';
    if (!list.length) { strip.style.display = 'none'; return; }
    strip.style.display = 'flex';
    list.forEach(function (t, i) {
      var a = document.createElement('a');
      a.className = 'qt-paste-thumb';
      a.href = '/paste-image/' + t;
      a.target = '_blank';
      a.rel = 'noopener';
      a.innerHTML = '<img src="/paste-image/' + t + '" alt="图' + (i + 1) + '"><b>图' + (i + 1) + '</b>';
      var del = document.createElement('button');
      del.type = 'button';
      del.className = 'qt-paste-del';
      del.textContent = '×';
      del.title = '只取消引用，不删正文里的 [图' + (i + 1) + ']';
      del.addEventListener('click', function () {
        list.splice(i, 1);
        box.value = list.join(',');
        paintStrip(ta, box);
      });
      a.appendChild(del);
      strip.appendChild(a);
    });
  }

  function insertAt(ta, text) {
    var s = ta.selectionStart == null ? ta.value.length : ta.selectionStart;
    var e = ta.selectionEnd == null ? s : ta.selectionEnd;
    ta.value = ta.value.slice(0, s) + text + ta.value.slice(e);
    var pos = s + text.length;
    ta.selectionStart = ta.selectionEnd = pos;
    ta.focus();
  }

  function upload(file) {
    var fd = new FormData();
    fd.append('file', file, file.name || 'paste.png');
    return fetch('/api/paste-image', { method: 'POST', body: fd, credentials: 'same-origin' })
      .then(function (r) { return r.json().then(function (j) { j.__status = r.status; return j; }); });
  }

  function handleFiles(ta, files) {
    var box = hiddenFor(ta);
    if (!box) { return; }
    var imgs = Array.prototype.filter.call(files, function (f) { return TYPES[(f.type || '').toLowerCase()]; });
    if (!imgs.length) { return; }
    var have = tokens(box);
    if (have.length + imgs.length > MAXN) {
      alert('一个文本框最多贴 ' + MAXN + ' 张图，先删掉一些再贴。');
      imgs = imgs.slice(0, Math.max(0, MAXN - have.length));
    }
    imgs.forEach(function (f) {
      if (f.size > MAX) { alert('「' + (f.name || '图片') + '」超过 5MB，请压缩后再贴。'); return; }
      upload(f).then(function (j) {
        if (!j.ok) { alert('贴图失败：' + (j.msg || '网络异常，请重试')); return; }
        have.push(j.token);
        box.value = have.join(',');
        insertAt(ta, '[图' + have.length + ']');
        paintStrip(ta, box);
      }).catch(function () { alert('贴图失败：网络异常，请重试'); });
    });
  }

  function enable(ta) {
    if (ta.__pasteOn) { return; }
    ta.__pasteOn = 1;
    var box = hiddenFor(ta);
    if (box && box.value) { paintStrip(ta, box); }
    ta.addEventListener('paste', function (ev) {
      var dt = ev.clipboardData || window.clipboardData;
      if (!dt || !dt.files || !dt.files.length) { return; }
      var any = Array.prototype.some.call(dt.files, function (f) { return TYPES[(f.type || '').toLowerCase()]; });
      if (!any) { return; }
      ev.preventDefault();
      handleFiles(ta, dt.files);
    });
  }

  function scan() {
    document.querySelectorAll('textarea[data-paste-img]').forEach(enable);
  }
  // v17.9.45.1：局部切换后由 spa-nav 触发重扫
  window.__bosPasteScan = scan;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', scan);
  } else {
    scan();
  }
  // 详情/弹窗是异步插入的，新增节点也要启用
  if (window.MutationObserver && document.body) {
    var t = null;
    new MutationObserver(function () {
      clearTimeout(t);
      t = setTimeout(scan, 120);
    }).observe(document.body, { childList: true, subtree: true });
  }
})();
