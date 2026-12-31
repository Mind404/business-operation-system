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
      if (fm.hasAttribute('data-ajax-attach')) return;   // 走局部提交，不整页重载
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
  // v17.10.1.0：贴图编号藏在 <字段>__paste 这个隐藏字段里，它必须跟着草稿一起回填，
  // 否则正文里的 [图N] 回来了、图没回来；其它隐藏字段（csrf、id）仍然不动。
  function keepHidden(el) {
    return (el.type || '').toLowerCase() === 'hidden' && /__paste$/.test(el.name || '');
  }
  function draftKey() {
    // 带上查询串：同一需求的「方案」页和「测试方案」页是两个标签，不能互相串草稿
    return DRAFT_PREFIX + location.pathname + (location.search || '');
  }

  function snapshotDraft(form) {
    try {
      var fields = {};
      document.querySelectorAll('input[name],textarea[name],select[name]').forEach(function (el) {
        var t = (el.type || '').toLowerCase();
        if (el.disabled || el.readOnly) return;
        if (SKIP_TYPES[t] && !keepHidden(el)) return;
        if (t === 'checkbox' || t === 'radio') { if (!el.checked) return; }
        fields[el.name] = el.value;
      });
      var key = draftKey();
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
    var key = draftKey(), raw = null;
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
      if (el.disabled || el.readOnly) return;
      if (SKIP_TYPES[t] && !keepHidden(el)) return;
      if (t === 'checkbox' || t === 'radio') return;
      var v = d.f[name];
      if (el.tagName === 'SELECT') {
        var ok = false;
        for (var i = 0; i < el.options.length; i++) { if (el.options[i].value === v) { ok = true; break; } }
        if (!ok) return;
      }
      if (el.value !== v) { el.value = v; restored++; }
    });
    if (restored) {
      // 贴图编号回来了，缩略图条和高亮层要重画一次
      if (window.__bosPasteRefresh) { try { window.__bosPasteRefresh(); } catch (e) {} }
      toast('已恢复刚才填写但未保存的内容，确认无误后再继续操作', 6500);
    }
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

  /* ---------- v17.10.1.0 表单局部提交：方案页/测试方案页不再整页重载 ---------- */
  function markSaved(form) {
    if (!form || !form.elements) return;
    if (window.BosSave) { window.BosSave.markSaved(form, {where: 'server'}); return; }
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el || (el.tagName !== 'TEXTAREA' && el.tagName !== 'INPUT')) return;
      try { el.defaultValue = el.value; el.dataset.savedValue = el.value; } catch (e) {}
    });
  }
  function formButtons(form) {
    var out = Array.prototype.slice.call(form.querySelectorAll('button[type=submit],input[type=submit]'));
    if (form.id) {
      // 只认提交按钮：曾经把 input[form=...] 全算进来，日期框也被写值并 disabled，
      // 结果整份表单的字段（包括贴图编号）全被排除在 FormData 之外。
      out = out.concat(Array.prototype.slice.call(document.querySelectorAll(
        'button[type=submit][form="' + form.id + '"],input[type=submit][form="' + form.id + '"]')));
    }
    return out;
  }
  function setBusy(form, busy) {
    formButtons(form).forEach(function (b) {
      if (!b) return;
      if (busy) {
        if (b.dataset.busyText) return;
        b.dataset.busyText = b.tagName === 'INPUT' ? b.value : b.textContent;
        if (b.tagName === 'INPUT') { b.value = '提交中…'; } else { b.textContent = '提交中…'; }
        b.disabled = true;
      } else {
        if (!b.dataset.busyText) return;
        if (b.tagName === 'INPUT') { b.value = b.dataset.busyText; } else { b.textContent = b.dataset.busyText; }
        delete b.dataset.busyText;
        b.disabled = false;
      }
    });
  }
  function ajaxErrorBox(form, msg, level) {
    var host = (form.closest && (form.closest('.do-sec') || form.closest('.do-card'))) || document.body;
    var box = host.querySelector('.do-ajax-error');
    if (!box) {
      box = document.createElement('div');
      box.className = 'do-ajax-error';
      host.insertBefore(box, host.firstChild);
    }
    box.hidden = false;
    box.className = 'do-ajax-error' + (level === 'warning' ? ' do-ajax-warn' : '');
    box.textContent = msg;
    try { box.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) {}
  }
  function ajaxSubmit(form, submitter) {
    // 注意：不能用 new FormData(form, submitter)——Chrome 这条路径只收 form 的子节点，
    // 而方案页的字段是用 form="schemeForm" 挂到空表单上的，贴图隐藏字段会整块丢掉。
    var fd = new FormData(form);
    if (submitter && submitter.name && !fd.get(submitter.name)) {
      fd.append(submitter.name, submitter.value == null ? '' : submitter.value);
    }
    /* v17.11.3.1：一张表单挂多个按钮时（保存草稿 / 固定测试方案），目标由按钮的
       formaction 决定。只读 form.action 会把「固定」发成「保存」，动作静默做错。 */
    /* 注意：submitter.formAction 在没写 formaction 时返回的是“当前页地址”，不是表单 action，
       必须先看属性本身有没有写。 */
    var _fa = submitter && submitter.getAttribute ? submitter.getAttribute('formaction') : '';
    /* v17.11.4.0：兜底同样只看属性，不看 form.action 属性解析结果，
       避免表单没写 action 时悄悄发到当前页。 */
    var _formAction = form.getAttribute ? (form.getAttribute('action') || '') : '';
    var target = _fa || _formAction || location.href;
    return fetch(target, {
      method: form.getAttribute('method') || 'POST', body: fd,
      credentials: 'same-origin', headers: { 'X-BOS-AJAX': '1' }
    }).then(function (r) { return r.json(); });
  }

  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || form.tagName !== 'FORM') return;
    var isSave = form.hasAttribute('data-ajax-save');
    var isAttach = form.hasAttribute('data-ajax-attach');
    if (!isSave && !isAttach) return;
    if (!window.fetch || !window.FormData) return;   // 老浏览器退回普通提交
    if (isAttach) {
      var fi = form.querySelector('input[type=file]');
      if (fi && (!fi.files || !fi.files.length)) {
        e.preventDefault();
        toast('请先选择要上传的文件', 4500);
        return;
      }
    }
    e.preventDefault();
    // 提交前把正文里的 [图N] 与图片编号做一次归一，避免正文删过之后编号错位
    if (window.__bosPasteCompact) { try { window.__bosPasteCompact(form); } catch (err) {} }
    var submitter = e.submitter || null;
    /* v17.11.3.1：带 data-confirm 的保存表单，确认只在这一条路径里问一次；
       用户确认后用同一个 submitter 重放提交，formaction 才不会丢。 */
    if (form.getAttribute('data-confirm') && !form.__bosGuardOK && !isAttach) {
        e.preventDefault();
        var _msg = form.getAttribute('data-confirm');
        var _okText = form.getAttribute('data-confirm-ok') || '确定';
        var _ask = (window.BosDialog && BosDialog.confirm)
            ? BosDialog.confirm(_msg, { okText: _okText })
            : Promise.resolve(window.confirm(_msg));
        _ask.then(function (ok) {
            if (!ok) { return; }
            form.__bosGuardOK = true;
            if (form.requestSubmit) { form.requestSubmit(submitter || undefined); } else { form.submit(); }
        });
        return;
    }
    form.__bosGuardOK = false;
    setBusy(form, true);
    if (window.BosSave) window.BosSave.markSaving(form);
    if (isAttach) toast('正在处理附件，请稍候…', 4000);
    ajaxSubmit(form, submitter).then(function (j) {
      if (j && j.html) {
        var host = form.closest('[data-attach-field]');
        if (!host && document.querySelector('#tpFiles')) host = document.querySelector('#tpFiles');
        if (host) {
          host.outerHTML = j.html;
          if (window.TransferUI && TransferUI.bindForms) TransferUI.bindForms(document);
          if (window.__bosPasteScan) { try { window.__bosPasteScan(); } catch (err) {} }
        }
      }
      setBusy(form, false);
      // v17.11.0.1：局部保存成功后，把「当前值」变成新的「初始值」。
      // 否则离页守卫仍拿 el.value 与 el.defaultValue 比，刚保存完也说「还有没保存的内容」。
      if (j && j.ok && isSave) markSaved(form);
      toast((j && j.msg) || '已完成', (j && j.level === 'error') ? 7000 : 4200);
      if (j && j.ok && j.redirect && isSave) {
        setTimeout(function () {
          /* v17.11.3.1：目标只是同一页换个锚点时，location.href 不会真的重新加载，
             页面会停在旧状态（固定成功后还显示「固定测试方案」按钮）。
             v17.11.4.3：状态类动作（固定/锁定/流转）之后一律整页取新文档，
             URL 上加一次性参数：绕开浏览器前进后退缓存与局部换页缓存，
             并且用 replace 不新增历史项，防止按后退又回到动作前的旧画面。 */
          var go = String(j.redirect);
          try {
            var t = new URL(go, location.href);
            go = t.pathname + t.search + (t.search ? '&' : '?') + '_ts=' + Date.now() + t.hash;
          } catch (err) {}
          /* v17.11.4.8：走统一出口（先 flush 本机草稿、再豁免这一次离页提示），
             否则数据已入库、页面照样弹「是否离开网站」。 */
          if (window.BosSave && window.BosSave.leave) { window.BosSave.leave(go, {replace: true}); }
          else { location.replace(go); }
        }, 300);
        return;
      }
      if (j && !j.ok) {
        if (window.BosSave) window.BosSave.markError(form, j.msg || '操作未成功');
        if (!j.html) ajaxErrorBox(form, j.msg || '操作未成功', j.level);
      }
    }).catch(function () {
      setBusy(form, false);
      if (window.BosSave) window.BosSave.markError(form, '网络异常');
      toast('网络异常：这次没有提交，内容都还在页面上，请稍后重试', 7000);
    });
  }, true);

  /* ---------- v17.11.8.3 表单外的局部上传/删除 ---------- */
  // 新建任务页的「被测文件」区块整块在创建任务表单内部，HTML 不允许表单嵌套
  // （嵌套的 form 头会被浏览器丢掉，按钮就变成外层创建表单的提交键：先弹必填校验、
  // 校验通过就直接建任务）。所以那一块改成普通按钮，由这里统一做局部 POST，
  // 行为与 data-ajax-attach 表单一致：回包里的 html 直接替换 [data-attach-field] 整块。
  document.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest ? e.target.closest('[data-attach-post-btn]') : null;
    if (!btn) return;
    var wrap = btn.closest('[data-attach-post]');
    if (!wrap) return;
    e.preventDefault();
    e.stopPropagation();
    if (btn.disabled) return;
    var url = wrap.getAttribute('data-action') || '';
    if (!url) return;
    var fi = wrap.querySelector('input[type=file]');
    if (fi && (!fi.files || !fi.files.length)) { toast('请先选择要上传的文件', 4500); return; }
    var isUpload = !!fi;
    var host = wrap.closest('[data-attach-field]');
    btn.disabled = true;
    if (isUpload) show('正在上传…', '请不要关闭页面');
    /* FormData 只认 <form>，这里手工装配：文件按 input 的 name 追加，其余隐藏字段一起带上 */
    var fd = new FormData();
    Array.prototype.forEach.call(wrap.querySelectorAll('input[type=file]'), function (el) {
      var nm = el.getAttribute('name') || 'files';
      for (var i = 0; i < (el.files ? el.files.length : 0); i += 1) { fd.append(nm, el.files[i]); }
    });
    Array.prototype.forEach.call(wrap.querySelectorAll('input:not([type=file])'), function (el) {
      var nm = el.getAttribute('name');
      if (nm) { fd.append(nm, el.value == null ? '' : el.value); }
    });
    fetch(url, {
      method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-BOS-AJAX': '1' }
    }).then(function (r) { return r.json(); }).then(function (j) {
      if (j && j.html) {
        if (host) { host.outerHTML = j.html; bindForms(document); }
      }
      toast((j && j.msg) || '已完成', (j && j.level === 'error') ? 7000 : 4200);
    }).catch(function () {
      toast('网络异常：这次没有提交，请稍后重试', 7000);
    }).then(function () {
      if (isUpload) hide();
      btn.disabled = false;
    });
  });

  window.TransferUI = {
    show: show, update: update, hide: hide, human: human,
    upload: upload, bindForms: bindForms, toast: toast
  };

  // 任何表单提交前先暂存草稿：上传/删除/校验失败导致整页重载时，正文还能填回来
  document.addEventListener('submit', function (e) {
    if (e.target && e.target.tagName === 'FORM') {
      if (window.__bosPasteCompact) { try { window.__bosPasteCompact(e.target); } catch (err) {} }
      snapshotDraft(e.target);
    }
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
