/* v127101: ES2023/Intl polyfill for old browsers (must run before Univer engine)
 *
 * Univer 引擎在模块顶层直接执行 new Intl.Segmenter(...)（univer-engine-render chunk），
 * 旧内核（Chrome<87 / 旧版 Edge / 国产双核浏览器 IE 模式）没有该 API，
 * 会在引擎加载阶段抛出 "Intl.Segmenter is not a constructor"，表格整页白屏。
 * 这里在引擎加载前补齐：Intl.Segmenter / String.replaceAll / structuredClone。
 */
(function() {
  if (!Array.prototype.toSorted) {
    Array.prototype.toSorted = function(compareFn) {
      return this.slice().sort(compareFn);
    };
  }
  if (!Array.prototype.findLast) {
    Array.prototype.findLast = function(predicate) {
      for (var i = this.length - 1; i >= 0; i--) {
        if (predicate(this[i], i, this)) return this[i];
      }
      return undefined;
    };
  }
  if (!Array.prototype.findLastIndex) {
    Array.prototype.findLastIndex = function(predicate) {
      for (var i = this.length - 1; i >= 0; i--) {
        if (predicate(this[i], i, this)) return i;
      }
      return -1;
    };
  }
  if (!Array.prototype.at) {
    Array.prototype.at = function(n) {
      n = Math.trunc(n) || 0;
      if (n < 0) n += this.length;
      if (n < 0 || n >= this.length) return undefined;
      return this[n];
    };
  }
  if (!Object.hasOwn) {
    Object.hasOwn = function(obj, prop) {
      return Object.prototype.hasOwnProperty.call(obj, prop);
    };
  }
  /* Chrome 85+；引擎多处调用且无保护 */
  if (!String.prototype.replaceAll) {
    String.prototype.replaceAll = function(search, replacement) {
      var s = String(this);
      if (search instanceof RegExp) {
        if (!search.global) throw new TypeError('replaceAll must be called with a global RegExp');
        return s.replace(search, replacement);
      }
      return s.split(String(search)).join(String(replacement));
    };
  }
  /* Chrome 98+；Univer 仅做能力检测（Document layout Worker），补一个可用实现即可 */
  if (typeof window.structuredClone !== 'function') {
    window.structuredClone = function(value) {
      try {
        return JSON.parse(JSON.stringify(value));
      } catch (e) {
        return value;
      }
    };
  }

  /* ---- Intl.Segmenter polyfill：grapheme / word / sentence ----
   * 只覆盖 Univer 用到的语义：segment() 返回数组（可 Array.from / for...of），
   * 元素含 {segment, index, input, isWordLike}，index 为 UTF-16 偏移（与原生一致）。
   * 中文按字切分（Univer 中文换行、查找定位均按字，可接受）。 */
  if (typeof Intl === 'object' && typeof Intl.Segmenter !== 'function') {
    var _isWordChar = function(ch) {
      var c = ch.charCodeAt(0);
      if (c < 128) return (c >= 48 && c <= 57) || (c >= 65 && c <= 90) || (c >= 97 && c <= 122) || c === 95;
      return (c >= 0x00C0 && c <= 0x024F) || (c >= 0x0370 && c <= 0x03FF) ||
             (c >= 0x0400 && c <= 0x04FF) || (c >= 0x3040 && c <= 0x30FF) ||
             (c >= 0x3400 && c <= 0x4DBF) || (c >= 0x4E00 && c <= 0x9FFF) ||
             (c >= 0xAC00 && c <= 0xD7AF) || (c >= 0xF900 && c <= 0xFAFF);
    };
    var Segmenter = function(locales, options) {
      this._granularity = (options && options.granularity) || 'grapheme';
    };
    Segmenter.prototype.segment = function(input) {
      var str = (input === null || input === undefined) ? '' : String(input);
      var g = this._granularity;
      var out = [];
      var i, len, ch, start, buf;
      if (g === 'word') {
        i = 0; len = str.length;
        while (i < len) {
          start = i;
          if (_isWordChar(str.charAt(i))) {
            while (i < len && _isWordChar(str.charAt(i))) i++;
            out.push({segment: str.substring(start, i), index: start, input: str, isWordLike: true});
          } else {
            while (i < len && !_isWordChar(str.charAt(i))) i++;
            out.push({segment: str.substring(start, i), index: start, input: str, isWordLike: false});
          }
        }
      } else if (g === 'sentence') {
        i = 0; start = 0;
        while (i < str.length) {
          i++;
          if (/[。！？!?.\n]/.test(str.charAt(i - 1))) {
            out.push({segment: str.substring(start, i), index: start, input: str, isWordLike: false});
            start = i;
          }
        }
        if (start < str.length) out.push({segment: str.substring(start), index: start, input: str, isWordLike: false});
      } else {
        /* grapheme：按码点切分（Array.from 正确处理代理对） */
        var chars = [], cp = 0;
        try { chars = Array.from(str); } catch (e) { chars = str.split(''); }
        for (var k = 0; k < chars.length; k++) {
          out.push({segment: chars[k], index: cp, input: str, isWordLike: false});
          cp += chars[k].length;
        }
      }
      return out;
    };
    Segmenter.prototype.resolvedOptions = function() {
      return { locale: 'en', granularity: this._granularity };
    };
    Segmenter.supportedLocalesOf = function() { return []; };
    Intl.Segmenter = Segmenter;
  }

  /* 诊断：旧浏览器加载时报出补了哪些 API，便于现场排查 */
  try {
    console.log('[polyfill] v127101 Segmenter=%s replaceAll=%s structuredClone=%s',
      typeof Intl.Segmenter, typeof String.prototype.replaceAll, typeof window.structuredClone);
  } catch (e) {}
})();

/* v12660 static probe: check if EDR purges normal <script> loaded JS */
window.__staticProbeOK = 'YES' + '_' + new Date().getTime();
