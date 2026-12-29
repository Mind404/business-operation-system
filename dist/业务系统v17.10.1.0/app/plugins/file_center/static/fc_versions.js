(function () {
  var drawer = document.getElementById('fvTraceDrawer');
  var mask = document.getElementById('fvTraceMask');
  var body = document.getElementById('fvTraceBody');
  var title = document.getElementById('fvTraceTitle');
  var closeBtn = document.getElementById('fvTraceClose');
  if (!drawer || !mask || !body) return;

  var lastFocus = null;

  function openDrawer(url, label) {
    lastFocus = document.activeElement;
    title.textContent = label || '版本履历';
    body.innerHTML = '<div class="fv-loading">正在加载履历…</div>';
    mask.hidden = false;
    drawer.classList.add('open');
    drawer.setAttribute('aria-hidden', 'false');
    document.body.classList.add('fv-drawer-open');
    requestAnimationFrame(function () { mask.classList.add('open'); });
    closeBtn.focus();

    fetch(url, {
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest' }
    }).then(function (resp) {
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      return resp.text();
    }).then(function (html) {
      body.innerHTML = html;
      body.scrollTop = 0;
    }).catch(function (err) {
      body.innerHTML = '<div class="fc-err">履历加载失败：' + String(err.message || err) + '。可关闭抽屉后重试，或打开完整页查看。</div>';
    });
  }

  function closeDrawer() {
    drawer.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
    mask.classList.remove('open');
    document.body.classList.remove('fv-drawer-open');
    window.setTimeout(function () { mask.hidden = true; }, 180);
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  document.querySelectorAll('[data-trace-url]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      openDrawer(btn.getAttribute('data-trace-url'), btn.getAttribute('data-trace-title'));
    });
  });

  closeBtn.addEventListener('click', closeDrawer);
  mask.addEventListener('click', closeDrawer);
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && drawer.classList.contains('open')) closeDrawer();
  });
})();
