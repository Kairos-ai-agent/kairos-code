/*
 * ES-module capability check, written in ES5 so Internet Explorer 11 can run it.
 *
 * Why this exists: the app entry is `<script type="module">`. IE11 (the only
 * browser on a stock Windows Server 2012 R2) does not understand that attribute
 * and skips the script entirely — React never mounts, and the user is left
 * staring at the dark splash with no explanation. This classic script runs in
 * IE11 and replaces the splash text with an actionable message. On any browser
 * that supports modules it does nothing at all.
 *
 * Deliberately NOT inline: the production CSP drops 'unsafe-inline' from
 * script-src, so an inline script would be blocked. Served from /public it is
 * same-origin and allowed by `script-src 'self'`.
 */
(function () {
  'use strict';
  var supportsModule = 'noModule' in document.createElement('script');
  if (supportsModule) { return; }

  var status = document.getElementById('kairos-splash-status');
  if (!status) { return; }
  status.innerHTML =
    '<strong>此浏览器无法运行 Kairos Code</strong><br />' +
    '当前浏览器不支持现代网页（ES Module），请改用 Chrome 或 Edge。<br />' +
    '如果是 Windows Server 2012 R2，请安装 Chrome/Edge 后重新启动程序。';
  status.style.color = '#d97757';
  var track = document.getElementById('kairos-splash-track');
  if (track) { track.style.display = 'none'; }
})();
