/* v17.9.40.0 文本框贴图：textarea[data-paste-img] 里 Ctrl+V 截图/图片 → 先上传再插 [图N]
   v17.10.1.0：
   1) 缩略图结构改为「链接 + 独立的删除按钮」，点 × 不再被外层链接带走打开图片；
   2) × 真正删除：同时去掉隐藏字段里的图片编号和正文里的 [图N]，后面的编号依次前移；
   3) 暴露 __bosPasteRefresh，草稿恢复后可以重绘缩略图；
   4) 正文里的 [图N] 用底层高亮层显示为蓝色（输入法组合期临时让文本框自己显示黑字）。 */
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
    // 字段用 form="xx" 属性挂到空表单上时，ta.form 里没有子节点，改为全文档找同一个 form 目标上的 hidden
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
    ta.parentNode.insertBefore(box, ta.nextSibling);
    return box;
  }

  function stripFor(ta) {
    if (ta.__pasteStrip && ta.__pasteStrip.parentNode) { return ta.__pasteStrip; }
    var strip = document.createElement('div');
    strip.className = 'qt-paste-strip';
    ta.parentNode.insertBefore(strip, ta.nextSibling);
    ta.__pasteStrip = strip;
    return strip;
  }

  function tokens(box) {
    return (box.value || '').split(/[,，\s]+/).filter(Boolean);
  }

  function fireInput(ta) {
    try { ta.dispatchEvent(new Event('input', { bubbles: true })); } catch (e) {}
  }

  function refreshHL(ta) {
    if (ta.__hlRender) { ta.__hlRender(); }
  }

  /* 删除正文里的 [图n]，并把大于 n 的编号前移一位 */
  function removeMarker(ta, n) {
    var v = ta.value || '';
    var out = '', last = 0, m, removed = false, re = /\[图(\d{1,2})\]/g;
    while ((m = re.exec(v)) !== null) {
      out += v.slice(last, m.index);
      var k = parseInt(m[1], 10);
      if (k === n && !removed) {
        removed = true;              // 只删第一个匹配，避免误删同号引用
      } else {
        out += '[图' + (k > n ? k - 1 : k) + ']';
      }
      last = m.index + m[0].length;
    }
    out += v.slice(last);
    if (out !== v) { ta.value = out; fireInput(ta); }
  }

  function paintStrip(ta, box) {
    var strip = stripFor(ta);
    var list = tokens(box);
    strip.innerHTML = '';
    if (!list.length) { strip.style.display = 'none'; return; }
    strip.style.display = 'flex';
    list.forEach(function (t, i) {
      var wrap = document.createElement('span');
      wrap.className = 'qt-paste-thumb-box';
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
      del.title = '删除这张图（同时移除正文里的 [图' + (i + 1) + ']）';
      del.addEventListener('click', function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        list.splice(i, 1);
        box.value = list.join(',');
        removeMarker(ta, i + 1);
        paintStrip(ta, box);
        refreshHL(ta);
        fireInput(ta);
      });
      wrap.appendChild(a);
      wrap.appendChild(del);
      strip.appendChild(wrap);
    });
  }

  function insertAt(ta, text) {
    var s = ta.selectionStart == null ? ta.value.length : ta.selectionStart;
    var e = ta.selectionEnd == null ? s : ta.selectionEnd;
    ta.value = ta.value.slice(0, s) + text + ta.value.slice(e);
    var pos = s + text.length;
    ta.selectionStart = ta.selectionEnd = pos;
    ta.focus();
    fireInput(ta);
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
        refreshHL(ta);
      }).catch(function () { alert('贴图失败：网络异常，请重试'); });
    });
  }

  /* ---------- 蓝色占位：透明字文本框 + 底层高亮层 ---------- */
  function esc(s) {
    return String(s).replace(/[&<>"]/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
    });
  }

  function ensureHL(ta) {
    if (ta.__hl || ta.disabled || ta.readOnly) { return; }
    if (!ta.parentNode) { return; }
    var wrap = document.createElement('div');
    wrap.className = 'paste-hl-wrap';
    ta.parentNode.insertBefore(wrap, ta);
    wrap.appendChild(ta);
    var hl = document.createElement('div');
    hl.className = 'paste-hl';
    hl.setAttribute('aria-hidden', 'true');
    wrap.appendChild(hl);
    ta.classList.add('paste-hl-input');
    ta.__hl = hl;

    function render() {
      var v = ta.value || '';
      if (!v && ta.placeholder) {
        hl.innerHTML = '<span style="color:#98a2b3">' + esc(ta.placeholder) + '</span>';
        hl.scrollTop = 0;
        return;
      }
      var body = esc(v).replace(/\[图(\d{1,2})\]/g, function (m, d) {
        return '<span class="paste-fig-tag">[图' + d + ']</span>';
      });
      if (v.slice(-1) === '\n') { body += '<br>'; }
      hl.innerHTML = body;
      hl.scrollTop = ta.scrollTop;
      hl.scrollLeft = ta.scrollLeft;
    }
    function sync() {
      var cs = window.getComputedStyle(ta);
      hl.style.fontFamily = cs.fontFamily;
      hl.style.fontSize = cs.fontSize;
      hl.style.fontWeight = cs.fontWeight;
      hl.style.fontStyle = cs.fontStyle;
      hl.style.lineHeight = cs.lineHeight;
      hl.style.letterSpacing = cs.letterSpacing;
      hl.style.textIndent = cs.textIndent;
      hl.style.padding = cs.padding;
      hl.style.borderWidth = cs.borderWidth;
      hl.style.width = ta.offsetWidth + 'px';
      hl.style.height = ta.offsetHeight + 'px';
      render();
    }
    ta.__hlRender = render;
    ta.__hlSync = sync;
    ta.addEventListener('input', render);
    ta.addEventListener('scroll', function () {
      hl.scrollTop = ta.scrollTop;
      hl.scrollLeft = ta.scrollLeft;
    });
    ta.addEventListener('compositionstart', function () { ta.classList.add('paste-hl-off'); });
    ta.addEventListener('compositionend', function () {
      ta.classList.remove('paste-hl-off');
      render();
    });
    window.addEventListener('resize', sync);
    if (window.ResizeObserver) {
      try { new ResizeObserver(sync).observe(ta); } catch (e) {}
    }
    sync();
  }

  function enable(ta) {
    if (ta.__pasteOn) { return; }
    ta.__pasteOn = 1;
    var box = hiddenFor(ta);
    if (box && box.value) { paintStrip(ta, box); }
    ensureHL(ta);
    // 退格/选中删除把 [图N] 删掉后，同步把图片收走并重新编号
    var syncTimer = null;
    ta.addEventListener('input', function () {
      if (ta.__compacting) { return; }
      if (ta.classList.contains('paste-hl-off')) { return; }   // 输入法组合期不打断
      if (syncTimer) { clearTimeout(syncTimer); }
      // 只有在「连 [ 或 图N 片段都不剩」时才当成清空，避免手改到一半把图全收走
      syncTimer = setTimeout(function () {
        var v = ta.value || '';
        compactTa(ta, { dropAll: !/\[|图[0-9]/.test(v) });
      }, 380);
    });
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

  /* 草稿恢复后：隐藏字段被填回来了，但缩略图和高亮层不会自己重画 */
  function refreshAll() {
    document.querySelectorAll('textarea[data-paste-img]').forEach(function (ta) {
      var box = hiddenFor(ta);
      if (box) { paintStrip(ta, box); }
      if (!ta.__hl) { ensureHL(ta); }
      refreshHL(ta);
      fireInput(ta);
    });
  }

  /* 保存前归一：正文里的 [图N] 才是唯一真源。
     正文被手工改过（删掉某一段占位符）时，编号列表里会留下没人引用的图，
     重载后就会出现「有缩略图但正文里没有对应编号」的错位。这里按正文出现顺序
     重新编号，并把编号列表收敛成一一对应。 */
  function compactTa(ta, opts) {
    var box = hiddenFor(ta);
    if (!box || ta.__compacting) { return; }
    var list = tokens(box);
    if (!list.length) { return; }
    var v = ta.value || '';
    // 正文里一个 [图N] 都不剩：说明用户用退格/删除把图引完了，图片一并收走
    if (!/\[图\d{1,2}\]/.test(v)) {
      if (!opts || !opts.dropAll) { return; }
      ta.__compacting = 1;
      box.value = '';
      paintStrip(ta, box);
      refreshHL(ta);
      ta.__compacting = 0;
      fireInput(ta);
      return;
    }
    var map = {}, out = [], next = 1, changed = false;
    var body = v.replace(/\[图(\d{1,2})\]/g, function (m, d) {
      var k = parseInt(d, 10);
      if (!map[k]) {
        if (k < 1 || k > list.length) { return m; }
        map[k] = next++;
        out.push(list[k - 1]);
      }
      var rep = '[图' + map[k] + ']';
      if (rep !== m) { changed = true; }
      return rep;
    });
    var sameTokens = out.join(',') === list.join(',');
    if (sameTokens && !changed) { return; }   // 没有变化就不要重建缩略图，避免图片闪一下
    ta.__compacting = 1;
    box.value = out.join(',');
    if (changed) { ta.value = body; }
    paintStrip(ta, box);
    refreshHL(ta);
    ta.__compacting = 0;
    if (changed) { fireInput(ta); }
  }

  function compactForm(form) {
    if (!form) { return; }
    var list = Array.prototype.slice.call(form.querySelectorAll('textarea[data-paste-img]'));
    if (form.id) {
      list = list.concat(Array.prototype.slice.call(
        document.querySelectorAll('textarea[data-paste-img][form="' + form.id + '"]')));
    }
    list.forEach(compactTa);
  }

  // 局部切换后由 spa-nav 触发重扫
  window.__bosPasteScan = scan;
  window.__bosPasteCompact = compactForm;
  window.__bosPasteRefresh = refreshAll;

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
