/* ============================================================
   backend-check.js —— 不开浏览器，验证「前端适配层 ↔ Python 后端」

   直接加载 web/js/backend.js（真实前端代码），用 Node 的 fetch 调用
   真实的后端服务，跑通 上传 → 执行 → 下载 全流程。

   用法：
       python imgtoolbox_web.py --port 8788 --no-browser
       node web/tests/backend-check.js http://127.0.0.1:8788
   ============================================================ */

'use strict';

const fs = require('fs');
const path = require('path');

const base = process.argv[2] || 'http://127.0.0.1:8788';

/* 用最小 shim 代替浏览器环境，让 backend.js 原样运行 */
global.window = global;
global.location = { protocol: 'http:' };
global.document = { readyState: 'complete', addEventListener: function () {} };

require(path.join(__dirname, '..', 'js', 'backend.js'));

function makeSample() {
  // 1x1 的 PNG，直接用内置字节，避免依赖 Pillow
  return Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
    'base64'
  );
}

function check(label, condition, detail) {
  const mark = condition ? 'PASS' : 'FAIL';
  console.log(mark + '  ' + label + (detail ? '  — ' + detail : ''));
  if (!condition) process.exitCode = 1;
}

async function main() {
  if (ITB.backend.setBase) ITB.backend.setBase(base);
  const info = await ITB.backend.detect();
  check('探测到本地服务', !!info, info ? ('core ' + info.core) : '未探测到');
  if (!info) return;

  const item = {
    id: 'sample',
    name: 'sample.png',
    relPath: '相册/sample.png',
    file: makeSample()
  };

  const progress = [];
  const result = await ITB.backend.runSection(
    'resize', [item], { mode: 'width', width: 64, allowUpscale: true }, {},
    function (done, total, label) { progress.push(label); },
    function () { return false; }
  );

  check('返回结构与纯前端路径一致',
    result.kind === 'zip' && !!result.blob && result.bytes > 0,
    'kind=' + result.kind + ' bytes=' + result.bytes);
  check('进度事件有回调', progress.length > 0, progress.slice(0, 3).join(' | '));

  const buf = Buffer.from(await result.blob.arrayBuffer());
  check('ZIP 头正确', buf.slice(0, 2).toString() === 'PK', buf.length + ' bytes');
  check('ZIP 里确有产物', buf.length > 200, buf.length + ' bytes');
  check('保留相对目录', buf.includes(Buffer.from('相册/sample.png', 'utf8')));

  const out = path.join(__dirname, '..', '..', '.test-tmp', 'backend-check.zip');
  fs.mkdirSync(path.dirname(out), { recursive: true });
  fs.writeFileSync(out, buf);
  console.log('已写出：' + out);
}

main().catch(function (err) {
  console.error('FAIL  ' + err);
  process.exitCode = 1;
});
