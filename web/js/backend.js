/* ============================================================
   backend.js —— 与本地 Python 服务对接

   当页面由 imgtoolbox_server.py 托管时，api/health 可用，图片处理
   改由 Python 内核完成：上传 → 服务端出计划 → 执行 → 下载结果。

   好处是拿到纯前端做不到的能力：
     - ④ 重命名规则（自定义名单 / 文件夹名 / 页码补零 / 连续编号）
     - EXIF / ICC / DPI 透传，JPEG 原样直通入 PDF，PNG/WebP 无损写入
     - 与桌面版共用同一套规则语义

   返回结构与纯前端路径完全一致（kind / blob / bytes / entries /
   pages / errors），因此 exporter 只需加一个分支，界面逻辑不动。

   页面直接双击 index.html 打开时是 file:// 协议，探测必然失败，
   自动退回原来的纯前端实现，不需要任何配置。
   ============================================================ */

window.ITB = window.ITB || {};

(function (ITB) {
  'use strict';

  var state = { available: false, info: null, base: '' };

  /* 上传阶段占进度条的 30%，其余留给服务端处理 */
  var UPLOAD_SHARE = 0.3;

  /**
   * 接口地址。浏览器里用相对路径（页面与服务同源）；
   * Node 等无 location 的环境可显式 setBase('http://127.0.0.1:8788')。
   */
  function apiUrl(path) {
    if (!state.base) return path;
    return state.base.replace(/\/+$/, '') + '/' + path;
  }

  function jsonPost(path, body) {
    return fetch(apiUrl(path), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(readJson);
  }

  function readJson(res) {
    return res.json().catch(function () { return {}; }).then(function (body) {
      if (!res.ok) throw new Error(body.error || ('请求失败：' + res.status));
      return body;
    });
  }

  /** 探测本地服务是否可用 */
  function detect() {
    if (location.protocol === 'file:') return Promise.resolve(null);
    return fetch(apiUrl('api/health')).then(function (res) {
      return res.ok ? res.json() : null;
    }).then(function (info) {
      state.available = !!info;
      state.info = info;
      return info;
    }).catch(function () {
      state.available = false;
      state.info = null;
      return null;
    });
  }

  /** 上传单个文件，返回 {id, name, rel} */
  /**
   * 让内核出计划：预览与执行都以它为准，网页端不再自己算一遍规则。
   * files 只需要 {name, relPath, width, height}。
   */
  function plan(sectionId, files, params) {
    var payload = (files || []).map(function (item) {
      return {
        name: item.name,
        rel: item.relPath || '',
        width: item.width || 0,
        height: item.height || 0
      };
    });
    return jsonPost('api/plan', {
      section: sectionId,
      params: params || {},
      files: payload
    }).then(function (body) {
      return body.plan || [];
    });
  }

  /** 桌面模式：让启动器弹原生「选择文件夹」，拿到路径。 */
  function pickFolder() {
    return fetch(apiUrl('api/pick-folder'), { method: 'POST' })
      .then(readJson).then(function (body) {
        if (body.error) throw new Error(body.error);
        var folder = body.folder || '';
        if (window.ITB && window.ITB.state) {
          window.ITB.state.outputRoot = folder;
        }
        return folder;
      });
  }

  function upload(item) {
    var name = encodeURIComponent(item.name || 'image');
    var rel = encodeURIComponent(item.relPath || '');
    return fetch(apiUrl('api/upload?name=' + name + '&rel=' + rel), {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: item.file
    }).then(readJson).then(function (body) {
      return { id: body.id, name: item.name, rel: item.relPath || '' };
    });
  }

  /** 轮询任务状态直到结束 */
  function pollJob(jobId, total, onProgress, isCancelled) {
    return new Promise(function (resolve, reject) {
      var cancelled = false;

      function tick() {
        if (isCancelled && isCancelled()) {
          cancelled = true;
          fetch(apiUrl('api/job/' + jobId + '/cancel'), { method: 'POST' })
            .catch(function () { /* 取消失败也继续收尾 */ });
          resolve({ cancelled: true, errors: [] });
          return;
        }

        fetch(apiUrl('api/job/' + jobId)).then(readJson).then(function (job) {
          if (job.status === 'running') {
            if (onProgress) {
              var scaled = Math.round(
                total * UPLOAD_SHARE +
                (job.total ? (job.done / job.total) : 0) * total * (1 - UPLOAD_SHARE)
              );
              onProgress(scaled, total, job.label || '处理中…');
            }
            setTimeout(tick, 250);
            return;
          }
          if (job.status === 'cancelled') {
            resolve({ cancelled: true, errors: job.errors || [] });
            return;
          }
          if (job.status === 'error') {
            reject(new Error((job.errors || []).join('\n') || '服务端处理失败'));
            return;
          }
          resolve({
            cancelled: false,
            result: job.result || {},
            errors: job.errors || []
          });
        }, reject);
      }

      tick();
    });
  }

  /**
   * 在本地服务上执行一个分区。
   * @param {string} sectionId  shell | resize | format | pdf
   * @param {Array}  files      文件池条目 {id, file, name, relPath}
   * @param {object} params     分区参数
   * @param {object} options    分区附加选项
   * @param {function} onProgress (done, total, label)
   * @param {function} isCancelled
   * @returns {Promise} 与 exporter 原路径同构的结果
   */
  function runSection(sectionId, files, params, options, onProgress, isCancelled) {
    var total = files.length;
    var uploaded = [];
    var done = 0;

    return files.reduce(function (chain, item) {
      return chain.then(function () {
        if (isCancelled && isCancelled()) throw new Error('cancelled');
        return upload(item).then(function (ref) {
          uploaded.push(ref);
          done++;
          if (onProgress) {
            onProgress(
              Math.round(done / total * total * UPLOAD_SHARE), total,
              '上传 ' + (item.name || '')
            );
          }
        });
      });
    }, Promise.resolve()).then(function () {
      var outputRoot = (window.ITB && window.ITB.state)
        ? (window.ITB.state.outputRoot || '') : '';
      return jsonPost('api/run', {
        section: sectionId,
        params: params || {},
        files: uploaded,
        options: options || {},
        outputRoot: outputRoot
      });
    }).then(function (res) {
      if (!res.job) throw new Error(res.error || '无法启动任务');
      var jobId = res.job;
      return pollJob(jobId, total, onProgress, isCancelled).then(function (out) {
        out.jobId = jobId;
        return out;
      });
    }).then(function (out) {
      if (out.cancelled) {
        return { cancelled: true, kind: 'zip', errors: out.errors || [] };
      }
      var info = out.result || {};
      var kind = info.kind || 'zip';
      return fetch(apiUrl('api/job/' + out.jobId + '/download')).then(function (r) {
        if (!r.ok) throw new Error('下载结果失败');
        return r.blob();
      }).then(function (blob) {
        return {
          cancelled: false,
          kind: kind,
          blob: blob,
          bytes: blob.size,
          entries: info.entries || 0,
          pages: info.pages || 0,
          errors: out.errors || []
        };
      });
    });
  }

  ITB.backend = {
    detect: detect,
    plan: plan,
    pickFolder: pickFolder,
    setBase: function (url) { state.base = url || ''; return state.base; },
    base: function () { return state.base; },
    available: function () { return state.available; },
    info: function () { return state.info; },
    runSection: runSection
  };

  /* 页面加载后自动探测一次：开着本地服务时自动切到内核模式，
     直接双击 index.html 时探测失败，保持纯前端行为 */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', detect);
  } else {
    detect();
  }

})(window.ITB);
