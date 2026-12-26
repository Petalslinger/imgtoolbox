/* ============================================================
   rename.js —— 重命名规则引擎
   纯字符串运算，不涉及像素，因此数百张图也能即时生成预览。

   规则按固定顺序叠加，每一步均可独立关闭：
     1. 查找替换（可选正则、可选区分大小写）
     2. 添加前缀
     3. 追加编号（起始值 / 步长 / 补零位数 / 升序降序 / 位置 / 分隔符）
   ============================================================ */

window.ITB = window.ITB || {};

(function (ITB) {
  'use strict';

  var U = ITB.util;

  function defaultParams() {
    return {
      // 查找替换
      replaceOn: false,
      find: '',
      replaceWith: '',
      useRegex: false,
      caseSensitive: false,

      // 前缀
      prefixOn: false,
      prefix: '',

      // 编号
      numberOn: false,
      startAt: 1,
      stepBy: 1,
      padTo: 3,
      numberOrder: 'asc',        // 'asc' | 'desc'
      numberPos: 'suffix',       // 'prefix' | 'suffix'
      numberSep: '_'
    };
  }

  /**
   * 把一个主名（不含扩展名）按规则变换。
   * @param {string} base      当前主名
   * @param {number} index     该文件在选中集合里的序号（从 0 开始）
   * @param {number} total     选中总数
   * @param {object} p         参数
   */
  function applyRules(base, index, total, p) {
    var name = base;

    /* 1. 查找替换 */
    if (p.replaceOn && p.find !== '') {
      if (p.useRegex) {
        try {
          var flags = 'g' + (p.caseSensitive ? '' : 'i');
          name = name.replace(new RegExp(p.find, flags), p.replaceWith);
        } catch (e) {
          // 正则无效时跳过该步骤，界面另行标红提示
        }
      } else if (p.caseSensitive) {
        name = splitJoin(name, p.find, p.replaceWith);
      } else {
        name = splitJoinInsensitive(name, p.find, p.replaceWith);
      }
    }

    /* 2. 前缀 + 3. 编号 */
    return decorate(name, index, total, p);
  }

  /**
   * ②加前缀 + ③重新编号。④ 的结果也要叠加这两步，所以单独抽出来。
   */
  function decorate(name, index, total, p) {
    if (p.prefixOn && p.prefix) name = p.prefix + name;

    if (p.numberOn) {
      var start = num(p.startAt, 1);
      var step = num(p.stepBy, 1);
      var n;
      if (p.numberOrder === 'desc') {
        n = start + (total - 1 - index) * step;
      } else {
        n = start + index * step;
      }
      var width = Math.max(1, Math.min(12, num(p.padTo, 3)));
      var token = U.pad(n, width);
      var sep = p.numberSep || '';
      name = p.numberPos === 'prefix' ? token + sep + name : name + sep + token;
    }

    return name;
  }

  /* ============================================================
     ④ 自定义重命名 / 文件夹名 / 页码补零

     与 Python 内核 imgtoolbox_core.compute_rename_name 一一对应，
     行为以 docs/SPEC.md 为准，两端结果由 tests/vectors/ 校验。
     ============================================================ */

  var IMAGE_EXTS = ['.jpeg', '.jpg', '.png', '.webp'];

  /** 拆出自定义名字里的 (主名, 后缀)；没写后缀就沿用源文件的 */
  function splitCustomName(value, fallbackSuffix) {
    var text = String(value).trim();
    var lowered = text.toLowerCase();
    for (var i = 0; i < IMAGE_EXTS.length; i++) {
      var ext = IMAGE_EXTS[i];
      if (lowered.length > ext.length &&
          lowered.slice(-ext.length) === ext) {
        return {
          base: text.slice(0, text.length - ext.length),
          suffix: text.slice(-ext.length)
        };
      }
    }
    return { base: text, suffix: fallbackSuffix };
  }

  /** 把末尾 1-2 位页码补到三位；不是页码就原样返回 */
  function padPageNumber(stem, width) {
    var w = width || 3;
    var match = /(\d+)$/.exec(stem);
    if (!match) return stem;
    var digits = match[1];
    var prefix = stem.slice(0, stem.length - digits.length);
    if (!prefix || digits.length > 2) return stem;
    var last = prefix.charAt(prefix.length - 1);
    if ('_-pP '.indexOf(last) < 0) return stem;
    var padded = digits;
    var target = Math.max(digits.length, w);
    while (padded.length < target) padded = '0' + padded;
    return prefix + padded;
  }

  /** 把不能出现在文件名里的字符换掉 */
  function sanitizeComponent(text) {
    var cleaned = String(text).replace(/[<>:"/\\|?*]/g, '_');
    cleaned = cleaned.replace(/[\u0000-\u001f]/g, '_');
    cleaned = cleaned.replace(/^[. ]+|[. ]+$/g, '');
    return cleaned || '图片';
  }

  /** 按自定义名单算新文件名；行数不够时返回 null */
  function customNameFor(stem, suffix, index, total, p) {
    var names = p.customNames || [];
    if (!names.length) return null;
    var entry;
    if (names.length === 1) {
      entry = names[0];
    } else if (index < names.length) {
      entry = names[index];
    } else {
      return null;
    }
    var parts = splitCustomName(entry, suffix);
    return decorate(parts.base, index, total, p) + parts.suffix;
  }

  /**
   * 算出第 index 个文件的新文件名（完整名，含后缀）。
   * 优先级：页码补零 > 文件夹名 > 自定义名单 > ①②③。
   * 与 Python 内核同名函数行为一致。
   */
  function applyName(name, index, total, p, folderName) {
    var parts = U.splitExt(name);
    var stem = parts.base;
    var suffix = parts.ext;

    if (p.pagePadOn) {
      return padPageNumber(stem) + suffix;
    }
    if (p.folderNameOn) {
      var base = sanitizeComponent(folderName || stem);
      return decorate(base, index, total, p) + suffix;
    }
    if (p.customOn) {
      return customNameFor(stem, suffix, index, total, p);
    }
    return applyRules(stem, index, total, p) + suffix;
  }

  /* 字面量替换：以 split/join 实现，替换结果不会被再次匹配，
     因此替换串中包含查找串时不会产生嵌套替换 */
  function splitJoin(name, find, repl) {
    var out = name.split(find);
    return out.join(repl);
  }

  function splitJoinInsensitive(name, find, repl) {
    if (!find) return name;
    var lowerName = name.toLowerCase();
    var lowerFind = find.toLowerCase();
    var out = '';
    var i = 0;

    while (true) {
      var at = lowerName.indexOf(lowerFind, i);
      if (at < 0) { out += name.slice(i); break; }
      out += name.slice(i, at) + repl;
      i = at + find.length;
    }
    return out;
  }

  function num(v, dflt) {
    var n = parseInt(v, 10);
    return isNaN(n) ? dflt : n;
  }

  /**
   * 批量算出 主名 → 新主名 的映射。
   * @param {Array} names 选中文件的主名数组，顺序即编号顺序
   * @returns {string[]}
   */
  function mapNames(names, p) {
    var out = [];
    for (var i = 0; i < names.length; i++) {
      out.push(applyRules(names[i], i, names.length, p));
    }
    return out;
  }

  /**
   * 冲突检测：重命名后是否存在重名。
   * 纯下载模式不会覆盖磁盘文件，但 ZIP 中重名条目会相互覆盖，
   * 因此仍需拦截。
   * @returns {{ok: boolean, dups: string[]}}
   */
  function findDuplicates(finalNames) {
    var seen = Object.create(null);
    var dups = Object.create(null);

    for (var i = 0; i < finalNames.length; i++) {
      var key = String(finalNames[i]).toLowerCase();
      if (seen[key]) dups[finalNames[i]] = true;
      else seen[key] = true;
    }

    return { ok: Object.keys(dups).length === 0, dups: Object.keys(dups) };
  }

  /* ── 步骤卡片用的一行摘要 ───────────────────────────────── */

  function summarize(p) {
    var bits = [];

    if (p.replaceOn && p.find) {
      bits.push('「' + clip(p.find) + '」→「' + clip(p.replaceWith) + '」' + (p.useRegex ? ' 正则' : ''));
    }
    if (p.prefixOn && p.prefix) bits.push('前缀 ' + clip(p.prefix));
    if (p.numberOn) {
      var w = Math.max(1, Math.min(12, num(p.padTo, 3)));
      bits.push('编号 ' + U.pad(num(p.startAt, 1), w) +
        '起 步' + num(p.stepBy, 1) +
        ' 补' + w + '位' +
        (p.numberOrder === 'desc' ? ' 降序' : '') +
        (p.numberPos === 'prefix' ? ' 前置' : ' 后置'));
    }

    if (!bits.length) return '未设置规则（文件名不变）';
    return bits.join(' · ');
  }

  function clip(s) {
    s = String(s);
    return s.length > 14 ? s.slice(0, 13) + '…' : s;
  }

  ITB.rename = {
    defaultParams: defaultParams,
    applyRules: applyRules,
    decorate: decorate,
    applyName: applyName,
    mapNames: mapNames,
    findDuplicates: findDuplicates,
    summarize: summarize,
    splitCustomName: splitCustomName,
    padPageNumber: padPageNumber,
    sanitizeComponent: sanitizeComponent,
    customNameFor: customNameFor
  };

})(window.ITB);
